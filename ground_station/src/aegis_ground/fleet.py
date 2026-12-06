"""Administrator-provisioned simulations and telemetry-only external identities."""

import hashlib
import hmac
import math
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from aegis_ground.fleet_schema import controller, profiles
from aegis_ground.security import COOKIE, audit, principal, security_lock
from aegis_ground.storage import Database, spacecraft

MAX_PROFILES = 8
PUBLIC_FIELDS = (
    "id",
    "name",
    "kind",
    "simulation",
    "desired_running",
    "revision",
    "state",
    "error",
    "updated_at",
)


def simulator_token(secret: str, identity: str) -> str:
    return hmac.new(
        secret.encode(), ("aegis-simulator-v1:" + identity).encode(), hashlib.sha256
    ).hexdigest()


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def validate_profile(value: dict[str, Any]) -> dict[str, Any]:
    kind = value.get("kind")
    expected = {"id", "name", "kind"} | (
        {"simulation"} if kind == "simulated" else set()
    )
    if kind not in ("simulated", "external") or set(value) != expected:
        raise HTTPException(422, "invalid_profile_fields")
    identity, name = value["id"], value["name"]
    if not isinstance(identity, str) or not re.fullmatch(
        r"[A-Za-z0-9_-]{1,32}", identity
    ):
        raise HTTPException(422, "invalid_spacecraft_id")
    if (
        not isinstance(name, str)
        or not 1 <= len(name.strip()) <= 64
        or any(ord(c) < 32 for c in name)
    ):
        raise HTTPException(422, "invalid_spacecraft_name")
    simulation = value.get("simulation", {})
    if kind == "simulated":
        if not isinstance(simulation, dict) or set(simulation) != {
            "battery_percent",
            "temperature_c",
            "altitude_km",
            "mode",
        }:
            raise HTTPException(422, "invalid_simulation_fields")
        for key, low, high in (
            ("battery_percent", 0, 100),
            ("temperature_c", -100, 150),
            ("altitude_km", 100, 2000),
        ):
            number = simulation[key]
            if (
                type(number) not in (int, float)
                or not low <= number <= high
                or not math.isfinite(number)
            ):
                raise HTTPException(422, "invalid_simulation_range")
        if simulation["mode"] not in ("safe", "nominal", "science"):
            raise HTTPException(422, "invalid_simulation_mode")
        battery, temperature = (
            simulation["battery_percent"],
            simulation["temperature_c"],
        )
        if simulation["mode"] == "nominal" and (
            battery < 20 or not -10 <= temperature <= 60
        ):
            raise HTTPException(
                422, "Nominal mode needs battery >=20% and temperature -10..60 C."
            )
        if simulation["mode"] == "science" and (
            battery < 30 or not 0 <= temperature <= 50
        ):
            raise HTTPException(
                422, "Science mode needs battery >=30% and temperature 0..50 C."
            )
    return {
        "id": identity,
        "name": name.strip(),
        "kind": kind,
        "simulation": simulation,
    }


class FleetStore:
    def __init__(
        self, database: Database, secret: str = "", reserved_id: str = "AEGIS-SAT-001"
    ) -> None:
        self.database, self.secret, self.reserved_id = database, secret, reserved_id

    @asynccontextmanager
    async def mutation(
        self, session: str
    ) -> AsyncIterator[tuple[AsyncConnection, dict[str, Any]]]:
        async with self.database.engine.begin() as connection:
            await security_lock(connection)
            actor = await principal(connection, session)
            if actor["role"] != "administrator":
                raise HTTPException(403, "administrator_required")
            await connection.execute(text("SELECT pg_advisory_xact_lock(41507110)"))
            yield connection, actor

    async def listing(self) -> dict[str, Any]:
        async with self.database.engine.connect() as connection:
            now = await connection.scalar(select(func.clock_timestamp()))
            heartbeat = await connection.scalar(
                select(controller.c.heartbeat_at).where(controller.c.id == 1)
            )
            online = heartbeat is not None and now - heartbeat < timedelta(seconds=5)
            rows = (
                (
                    await connection.execute(
                        select(*(profiles.c[key] for key in PUBLIC_FIELDS))
                        .order_by(profiles.c.id)
                        .limit(MAX_PROFILES)
                    )
                )
                .mappings()
                .all()
            )
        return {
            "controller_online": online,
            "capacity": MAX_PROFILES,
            "profiles": [dict(row) for row in rows],
        }

    async def create(self, value: dict[str, Any], session: str) -> dict[str, Any]:
        row = validate_profile(value)
        if not self.secret:
            raise HTTPException(503, "spacecraft_management_not_configured")
        token = (
            simulator_token(self.secret, row["id"])
            if row["kind"] == "simulated"
            else secrets.token_urlsafe(32)
        )
        async with self.mutation(session) as (connection, actor):
            count = await connection.scalar(select(func.count()).select_from(profiles))
            if (count or 0) >= MAX_PROFILES:
                raise HTTPException(409, "spacecraft_profile_limit")
            exists = await connection.scalar(
                select(profiles.c.id).where(profiles.c.id == row["id"])
            )
            observed = await connection.scalar(
                select(spacecraft.c.id).where(spacecraft.c.id == row["id"])
            )
            if exists or observed or row["id"] == self.reserved_id:
                raise HTTPException(409, "spacecraft_id_in_use")
            await connection.execute(
                insert(profiles).values(
                    **row,
                    token_digest=token_digest(token),
                    state="external" if row["kind"] == "external" else "stopped",
                )
            )
            await audit(
                connection, actor["id"], "spacecraft_registered", row["id"], row["kind"]
            )
        return {
            **row,
            **({"spacecraft_token": token} if row["kind"] == "external" else {}),
        }

    async def request_running(
        self, identity: str, running: bool, session: str
    ) -> dict[str, Any]:
        async with self.mutation(session) as (connection, actor):
            profile = (
                (
                    await connection.execute(
                        select(profiles)
                        .where(profiles.c.id == identity)
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if profile is None:
                raise HTTPException(404, "spacecraft_profile_not_found")
            if profile["kind"] != "simulated":
                raise HTTPException(403, "external_spacecraft_telemetry_only")
            if running:
                now = await connection.scalar(select(func.clock_timestamp()))
                heartbeat = await connection.scalar(
                    select(controller.c.heartbeat_at).where(controller.c.id == 1)
                )
                if heartbeat is None or now - heartbeat >= timedelta(seconds=5):
                    raise HTTPException(
                        503, "open_windows_launcher_to_start_simulations"
                    )
            await connection.execute(
                update(profiles)
                .where(profiles.c.id == identity)
                .values(
                    desired_running=running,
                    revision=profiles.c.revision + 1,
                    state="starting" if running else "stopping",
                    error=None,
                    updated_at=func.clock_timestamp(),
                )
            )
            await audit(
                connection,
                actor["id"],
                "simulation_start" if running else "simulation_stop",
                identity,
                "requested",
            )
        return {"id": identity, "desired_running": running, "status": "requested"}

    async def authenticate(self, identity: str, token: str) -> tuple[bool, bool] | None:
        async with self.database.engine.connect() as connection:
            row = (
                await connection.execute(
                    select(profiles.c.token_digest, profiles.c.kind).where(
                        profiles.c.id == identity
                    )
                )
            ).one_or_none()
        if row is None:
            return None
        return hmac.compare_digest(
            row.token_digest, token_digest(token)
        ), row.kind == "simulated"


def router(store: FleetStore) -> APIRouter:
    from aegis_ground.operator_api import body

    routes = APIRouter(tags=["spacecraft"])

    @routes.get("/api/v1/fleet")
    async def listing() -> dict[str, Any]:
        return await store.listing()

    @routes.post("/api/v1/fleet", status_code=201)
    async def create(request: Request) -> dict[str, Any]:
        return await store.create(await body(request), request.cookies[COOKIE])

    @routes.post("/api/v1/fleet/{identity}/{operation}")
    async def operation(
        identity: str, operation: str, request: Request
    ) -> dict[str, Any]:
        if operation not in {"start", "stop"} or await body(request) != {}:
            raise HTTPException(422, "invalid_simulation_operation")
        return await store.request_running(
            identity, operation == "start", request.cookies[COOKIE]
        )

    return routes
