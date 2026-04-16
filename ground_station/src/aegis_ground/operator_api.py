"""Same-origin HTTPS operator sessions; no browser command capability tokens."""

import hmac
import ipaddress
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import select
from starlette.types import ASGIApp, Receive, Scope, Send

from aegis_ground.commands import CommandError, CommandStore
from aegis_ground.protocol import Protocol, ProtocolError, strict_json
from aegis_ground.security import COOKIE, SecurityStore, csrf, digest
from aegis_ground.security_schema import audit_events, operators


async def body(request: Request) -> dict[str, Any]:
    if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
        raise HTTPException(415, "json_required")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 4096:
            raise HTTPException(413, "body_too_large")
        raw.extend(chunk)
    try:
        result = strict_json(bytes(raw))
    except ProtocolError as exc:
        raise HTTPException(422, "invalid_json") from exc
    if not isinstance(result, dict):
        raise HTTPException(422, "object_required")
    return result


class OperatorBoundary:
    def __init__(self, app: ASGIApp, store: SecurityStore, origin: str) -> None:
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "https"
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.username
        ):
            raise ValueError("operator_origin_requires_https")
        if (
            parsed.hostname != "localhost"
            and not ipaddress.ip_address(parsed.hostname or "").is_loopback
        ):
            raise ValueError("operator_origin_requires_loopback")
        self.app, self.store, self.origin, self.host = app, store, origin, parsed.netloc

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        actor = None
        try:
            if (
                request.url.scheme != "https"
                or request.headers.get("host") != self.host
            ):
                raise HTTPException(403, "host_or_transport_not_allowed")
            try:
                local = (
                    request.client is not None
                    and ipaddress.ip_address(request.client.host).is_loopback
                )
            except ValueError:
                local = False
            if not local:
                raise HTTPException(403, "local_client_required")
            if request.headers.get("origin") not in (None, self.origin):
                raise HTTPException(403, "origin_not_allowed")
            if request.url.path.startswith("/api/"):
                if request.url.path not in {
                    "/api/v1/auth/login",
                    "/api/v1/health/live",
                }:
                    current = await self.store.authenticate(request.cookies.get(COOKIE))
                    scope.setdefault("state", {})["operator"] = current
                    actor = current["id"]
                if request.method not in ("GET", "HEAD", "OPTIONS"):
                    if request.headers.get("origin") != self.origin:
                        raise HTTPException(403, "origin_required")
                    if actor is not None and not hmac.compare_digest(
                        digest(request.headers.get("x-aegis-csrf", "")),
                        current["csrf_digest"],
                    ):
                        raise HTTPException(403, "csrf_required")
                    if (
                        actor is not None
                        and request.url.path not in {"/api/v1/auth/logout"}
                        and current["role"] == "observer"
                    ):
                        raise HTTPException(403, "operator_required")
        except HTTPException as exc:
            await self.store.record(actor, "request_rejected", "api", str(exc.detail))
            await JSONResponse({"detail": exc.detail}, status_code=exc.status_code)(
                scope, receive, send
            )
            return

        async def headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                if request.url.path.startswith("/api/") and (
                    message["status"] >= 400
                    or request.method not in {"GET", "HEAD", "OPTIONS"}
                ):
                    await self.store.record(
                        actor, "api_outcome", "api", "http_" + str(message["status"])
                    )
                message.setdefault("headers", []).extend(
                    [
                        (b"cache-control", b"no-store"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"referrer-policy", b"no-referrer"),
                        (
                            b"content-security-policy",
                            b"default-src 'self'; script-src 'self'; "
                            b"style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                            b"img-src 'self' data:; object-src 'none'; "
                            b"base-uri 'none'; frame-ancestors 'none'; "
                            b"form-action 'self'",
                        ),
                    ]
                )
            await send(message)

        await self.app(scope, receive, headers)


def router(store: SecurityStore, schema_dir: Path, commands_enabled: bool) -> APIRouter:
    routes = APIRouter(tags=["operators"])
    command_store = CommandStore(store.database, Protocol(schema_dir))

    async def role(request: Request, allowed: set[str]) -> dict[str, Any]:
        current = request.state.operator
        if current["role"] not in allowed:
            await store.record(
                current["id"], "permission_denied", "api", "role_required"
            )
            raise HTTPException(403, "role_required")
        return dict(current)

    @routes.post("/api/v1/auth/login")
    async def login(request: Request) -> JSONResponse:
        value = await body(request)
        if (
            set(value) != {"username", "password"}
            or not all(isinstance(v, str) for v in value.values())
            or not 1 <= len(value["username"]) <= 32
            or not 1 <= len(value["password"]) <= 128
        ):
            raise HTTPException(422, "invalid_login_fields")
        raw, current = await store.login(
            value["username"], value["password"], request.cookies.get(COOKIE)
        )
        response = JSONResponse(jsonable_encoder(current))
        response.set_cookie(
            COOKIE,
            raw,
            max_age=store.session_seconds,
            secure=True,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return response

    @routes.get("/api/v1/auth/session")
    async def session(request: Request) -> dict[str, Any]:
        current = request.state.operator
        return {
            key: current[key] for key in ("id", "username", "role", "expires_at")
        } | {"csrf": csrf(request.cookies[COOKIE])}

    @routes.post("/api/v1/auth/logout")
    async def logout(request: Request) -> JSONResponse:
        await store.logout(request.cookies[COOKIE])
        response = JSONResponse({"status": "logged_out"})
        response.delete_cookie(
            COOKIE, secure=True, httponly=True, samesite="strict", path="/"
        )
        return response

    @routes.get("/api/v1/admin/accounts")
    async def accounts(request: Request) -> list[dict[str, Any]]:
        await role(request, {"administrator"})
        async with store.database.engine.connect() as connection:
            return [
                dict(row)
                for row in (
                    await connection.execute(
                        select(
                            operators.c.id,
                            operators.c.username,
                            operators.c.role,
                            operators.c.enabled,
                        )
                        .order_by(operators.c.username)
                        .limit(32)
                    )
                ).mappings()
            ]

    @routes.post("/api/v1/admin/accounts", status_code=201)
    async def create_account(request: Request) -> dict[str, Any]:
        await role(request, {"administrator"})
        value = await body(request)
        if set(value) != {"username", "password", "role"} or not all(
            isinstance(v, str) for v in value.values()
        ):
            raise HTTPException(422, "invalid_account_fields")
        return await store.create_account(
            value["username"],
            value["password"],
            value["role"],
            raw=request.cookies[COOKIE],
        )

    @routes.patch("/api/v1/admin/accounts/{identity}")
    async def change_account(identity: uuid.UUID, request: Request) -> dict[str, str]:
        await role(request, {"administrator"})
        await store.change_account(
            request.cookies[COOKIE], identity, await body(request)
        )
        return {"status": "updated", "sessions": "revoked"}

    @routes.get("/api/v1/admin/audit")
    async def audit_history(
        request: Request, before_id: int | None = None
    ) -> dict[str, Any]:
        await role(request, {"administrator"})
        if before_id is not None and not 0 < before_id <= 9_223_372_036_854_775_807:
            raise HTTPException(422, "invalid_cursor")
        query = select(audit_events).order_by(audit_events.c.id.desc()).limit(100)
        if before_id is not None:
            query = query.where(audit_events.c.id < before_id)
        async with store.database.engine.connect() as connection:
            rows = [dict(row) for row in (await connection.execute(query)).mappings()]
        return {
            "items": rows,
            "next_before_id": rows[-1]["id"] if len(rows) == 100 else None,
        }

    @routes.post("/api/v1/operator/spacecraft/{identity}/commands", status_code=201)
    async def submit(identity: str, request: Request) -> dict[str, Any]:
        current = await role(request, {"operator", "administrator"})
        if not commands_enabled:
            raise HTTPException(403, "commands_not_enabled")
        value = await body(request)
        try:
            return await command_store.submit(
                identity, value, operator_session=request.cookies[COOKIE]
            )
        except (CommandError, HTTPException) as exc:
            await store.record(
                current["id"],
                "command_rejected",
                "spacecraft",
                str(exc)[:40]
                if isinstance(exc, CommandError)
                else "authorization_failed",
            )
            raise

    return routes
