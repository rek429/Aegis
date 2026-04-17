"""Bounded local read projections; live snapshots never confer command authority."""

import asyncio
import ipaddress
import re
import uuid
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query, WebSocket
from fastapi.encoders import jsonable_encoder
from sqlalchemy import Select, func, select

from aegis_ground.security import COOKIE, SecurityStore
from aegis_ground.storage import (
    Database,
    _freshness,
    _reading,
    alerts,
    command_events,
    commands,
    spacecraft,
    telemetry,
)


def activity_query(identity: str, limit: int) -> Select[Any]:
    columns = [
        commands.c[key]
        for key in (
            "command_id",
            "spacecraft_id",
            "target_boot_id",
            "name",
            "arguments",
            "created_at",
            "expires_at",
            "status",
            "status_at",
            "reason_code",
            "result",
            "attempt_count",
            "late_result",
        )
    ]
    return (
        select(*columns)
        .where(commands.c.spacecraft_id == identity)
        .order_by(commands.c.id.desc())
        .limit(limit)
    )


class SnapshotReader:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def read(self, identity: str) -> dict[str, Any]:
        # One MVCC snapshot prevents mixed boot/health versions across these views.
        async with self.database.engine.connect() as connection:
            connection = await connection.execution_options(
                isolation_level="REPEATABLE READ"
            )
            async with connection.begin():
                craft = (
                    (
                        await connection.execute(
                            select(
                                spacecraft, func.clock_timestamp().label("observed_at")
                            )
                            .where(spacecraft.c.id == identity)
                            .limit(1)
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                reading = (
                    (
                        await connection.execute(
                            select(
                                telemetry,
                                spacecraft.c.connected,
                                spacecraft.c.last_message_at,
                                func.clock_timestamp().label("observed_at"),
                            )
                            .join(
                                spacecraft, telemetry.c.spacecraft_id == spacecraft.c.id
                            )
                            .where(
                                spacecraft.c.id == identity,
                                telemetry.c.boot_id == spacecraft.c.active_boot_id,
                            )
                            .order_by(telemetry.c.telemetry_sequence.desc())
                            .limit(1)
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                fault_rows = (
                    (
                        await connection.execute(
                            select(alerts)
                            .where(alerts.c.spacecraft_id == identity)
                            .order_by(
                                (alerts.c.status == "resolved").asc(),
                                (alerts.c.severity == "critical").desc(),
                                alerts.c.detected_at.desc(),
                            )
                            .limit(100)
                        )
                    )
                    .mappings()
                    .all()
                )
                activity = (
                    (await connection.execute(activity_query(identity, 20)))
                    .mappings()
                    .all()
                )
                return {
                    "kind": "snapshot",
                    "spacecraft": _freshness(dict(craft)) if craft else None,
                    "latest": _freshness(_reading(dict(reading))) if reading else None,
                    "alerts": [dict(row) for row in fault_rows],
                    "commands": [dict(row) for row in activity],
                }


def router(
    database: Database, origin: str, security: SecurityStore | None = None
) -> APIRouter:
    routes = APIRouter(tags=["dashboard read only"])
    clients: set[WebSocket] = set()
    authority = urlsplit(origin).netloc

    async def activity(identity: str, limit: int = 20) -> list[dict[str, Any]]:
        async with database.engine.connect() as connection:
            return [
                dict(row)
                for row in (
                    await connection.execute(activity_query(identity, limit))
                ).mappings()
            ]

    @routes.get("/api/v1/spacecraft/{identity}/command-activity")
    async def command_activity(
        identity: str, limit: int = Query(20, ge=1, le=100)
    ) -> list[dict[str, Any]]:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", identity):
            raise HTTPException(422, "invalid_identity")
        return await activity(identity, limit)

    @routes.get("/api/v1/command-activity/{command_id}")
    async def command_detail(command_id: uuid.UUID) -> dict[str, Any]:
        async with database.engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        select(commands).where(commands.c.command_id == command_id)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise HTTPException(404, "command_not_found")
            result = {
                key: value
                for key, value in row.items()
                if key not in {"fingerprint", "owner_boot_id"}
            }
            result["events"] = [
                dict(event)
                for event in (
                    await connection.execute(
                        select(command_events)
                        .where(command_events.c.command_id == command_id)
                        .order_by(command_events.c.id.desc())
                        .limit(32)
                    )
                ).mappings()
            ]
            return result

    @routes.websocket("/api/v1/live/{identity}")
    async def live(socket: WebSocket, identity: str) -> None:
        try:
            local = (
                socket.client is not None
                and ipaddress.ip_address(socket.client.host).is_loopback
            )
        except ValueError:
            local = False
        if (
            not local
            or socket.headers.get("host") != authority
            or socket.headers.get("origin") != origin
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", identity)
            or len(clients) >= 4
        ):
            await socket.close(code=1008)
            return
        clients.add(socket)
        try:
            if security is not None:
                try:
                    if socket.url.scheme != "wss":
                        raise HTTPException(403, "secure_transport_required")
                    await security.authenticate(socket.cookies.get(COOKIE))
                except HTTPException:
                    await socket.close(code=1008)
                    return
            await socket.accept()
            while True:
                try:
                    async with asyncio.timeout(5):
                        if security is not None:
                            try:
                                await security.authenticate(socket.cookies.get(COOKIE))
                            except HTTPException:
                                await security.record(
                                    None,
                                    "websocket_revoked",
                                    "connection",
                                    "session_invalid",
                                )
                                await socket.close(
                                    code=1008, reason="session_expired_or_revoked"
                                )
                                return
                        snapshot = await SnapshotReader(database).read(identity)
                    async with asyncio.timeout(1):
                        await socket.send_json(jsonable_encoder(snapshot))
                except Exception:
                    try:
                        await socket.close(code=1013)
                    except RuntimeError:
                        pass  # The peer may already have completed its close handshake.
                    return
                # No reader/backlog or ingestion coupling: replaceable snapshots only.
                await asyncio.sleep(2)
        finally:
            clients.discard(socket)

    return routes
