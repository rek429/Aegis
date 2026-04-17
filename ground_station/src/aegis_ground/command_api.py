"""Explicit opt-in local command API with capability, Host and Origin checks."""

import copy
import hmac
import ipaddress
import re
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
)
from fastapi import (
    Path as ApiPath,
)

from aegis_ground.commands import CommandStore
from aegis_ground.protocol import Protocol, ProtocolError, strict_json
from aegis_ground.storage import Database

Identity = Annotated[str, ApiPath(pattern=r"^[A-Za-z0-9_-]{1,32}\z")]
CommandID = Annotated[
    str,
    ApiPath(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\z"
    ),
]


def enabled(values: Mapping[str, str]) -> bool:
    flag = values.get("AEGIS_ENABLE_COMMANDS", "0")
    if flag not in ("0", "1"):
        raise ValueError("invalid_command_opt_in")
    if flag == "1":
        token = values.get("AEGIS_COMMAND_TOKEN", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
            raise ValueError("invalid_command_capability")
        if token == values.get("AEGIS_SPACECRAFT_TOKEN"):
            raise ValueError("command_and_spacecraft_tokens_must_differ")
    return flag == "1"


def router(
    database: Database,
    token: str,
    origin: str,
    schema_dir: Path,
    clock: Callable[[], float] = time.monotonic,
) -> APIRouter:
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        raise ValueError("invalid_command_capability")
    parsed = urlsplit(origin)
    local = parsed.hostname == "localhost"
    if not local:
        try:
            local = ipaddress.ip_address(parsed.hostname or "").is_loopback
        except ValueError:
            local = False
    if (
        not local
        or parsed.scheme not in {"http", "https"}
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username
    ):
        raise ValueError("command_origin_requires_local_http_origin")
    store = CommandStore(database, Protocol(schema_dir))
    submissions: deque[float] = deque(maxlen=8)

    async def guard(
        request: Request,
        capability: Annotated[str | None, Header(alias="X-AEGIS-Command-Token")] = None,
    ) -> None:
        try:
            if (
                request.client is None
                or not ipaddress.ip_address(request.client.host).is_loopback
            ):
                raise HTTPException(403, "commands_require_local_client")
        except ValueError as exc:
            raise HTTPException(403, "commands_require_local_client") from exc
        if request.headers.get("host") != parsed.netloc:
            raise HTTPException(403, "command_host_not_allowed")
        if request.headers.get("origin") not in (None, origin):
            raise HTTPException(403, "command_origin_not_allowed")
        if capability is None or not hmac.compare_digest(
            capability.encode(), token.encode()
        ):
            raise HTTPException(401, "command_capability_required")

    routes = APIRouter(dependencies=[Depends(guard)], tags=["local commands"])
    request_schema = copy.deepcopy(
        store.protocol.schemas["command.v1.json"]["allOf"][1]["properties"]["payload"]
    )
    request_schema["properties"].pop("created_at", None)

    @routes.post(
        "/api/v1/spacecraft/{identity}/commands",
        status_code=201,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": request_schema}},
            }
        },
    )
    async def submit(identity: Identity, request: Request) -> dict[str, Any]:
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            raise HTTPException(415, "commands_require_json")
        now = clock()
        while submissions and submissions[0] <= now - 1:
            submissions.popleft()
        if len(submissions) >= 8:
            raise HTTPException(429, "command_submission_rate_exceeded")
        submissions.append(now)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4096:
                raise HTTPException(413, "command_body_too_large")
            body.extend(chunk)
        try:
            value = strict_json(bytes(body))
        except ProtocolError as exc:
            raise HTTPException(422, "invalid_command_json") from exc
        return await store.submit(
            identity,
            value,
            operator_session=request.cookies.get("__Host-aegis-session")
            if hasattr(request.state, "operator")
            else None,
        )

    @routes.get("/api/v1/commands/{command_id}")
    async def get(command_id: CommandID) -> dict[str, Any]:
        row = await store.get(command_id)
        if row is None:
            raise HTTPException(404, "command_not_found")
        return row

    @routes.get("/api/v1/spacecraft/{identity}/commands")
    async def history(
        identity: Identity,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        before_id: Annotated[
            int | None, Query(gt=0, le=9_223_372_036_854_775_807)
        ] = None,
    ) -> dict[str, Any]:
        rows = await store.list(identity, limit, before_id)
        return {
            "items": rows,
            "next_before_id": rows[-1]["id"] if len(rows) == limit else None,
        }

    @routes.post("/api/v1/alerts/{alert_id}/acknowledge")
    async def acknowledge_alert(
        alert_id: uuid.UUID, command_id: uuid.UUID | None = None
    ) -> dict[str, str]:
        from aegis_ground.health import HealthStore

        try:
            found = await HealthStore(database).acknowledge(alert_id, command_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not found:
            raise HTTPException(404, "alert_not_found")
        return {"status": "recorded", "effect": "acknowledgment_only"}

    return routes
