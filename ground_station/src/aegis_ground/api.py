"""Loopback telemetry API with explicitly enabled, capability-guarded commands."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path as FilePath
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from aegis_ground.health import HealthStore
from aegis_ground.storage import Database

Identity = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,32}\z")]


def create_app(
    url: str,
    *,
    command_token: str | None = None,
    command_origin: str = "http://127.0.0.1:8100",
    schema_dir: FilePath = FilePath("protocols/schemas"),
    command_clock: Callable[[], float] = time.monotonic,
    dashboard_dir: FilePath | None = None,
    operator_origin: str | None = "https://127.0.0.1:8100",
    session_seconds: int = 1800,
    fleet_secret: str = "",
    fleet_reserved_id: str = "AEGIS-SAT-001",
) -> FastAPI:
    database = Database(url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await database.close()

    app = FastAPI(title="AEGIS ground station", version="0.1.0", lifespan=lifespan)
    security = None
    if operator_origin is not None:
        from aegis_ground.operator_api import OperatorBoundary
        from aegis_ground.operator_api import router as operator_router
        from aegis_ground.security import SecurityStore

        security = SecurityStore(database, session_seconds)
        app.state.security = security
        app.add_middleware(OperatorBoundary, store=security, origin=operator_origin)
        app.include_router(
            operator_router(security, schema_dir, command_token is not None)
        )
        from aegis_ground.fleet import FleetStore
        from aegis_ground.fleet import router as fleet_router

        app.include_router(
            fleet_router(FleetStore(database, fleet_secret, fleet_reserved_id))
        )
    if command_token is not None:
        from aegis_ground.command_api import router
        from aegis_ground.commands import CommandError

        @app.exception_handler(CommandError)
        async def command_error(_: Request, exc: CommandError) -> JSONResponse:
            return JSONResponse({"detail": str(exc)}, status_code=exc.status)

        app.include_router(
            router(
                database,
                command_token,
                operator_origin or command_origin,
                schema_dir,
                command_clock,
            )
        )

    @app.middleware("http")
    async def bounded_request(request: Request, call_next: Any) -> Any:
        try:
            async with asyncio.timeout(5):
                response = await call_next(request)
                response.headers["Cache-Control"] = "no-store"
                response.headers["X-Content-Type-Options"] = "nosniff"
                return response
        except (TimeoutError, SQLAlchemyError):
            return JSONResponse({"detail": "database_unavailable"}, status_code=503)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(_: Request, __: SQLAlchemyError) -> JSONResponse:
        return JSONResponse({"detail": "database_unavailable"}, status_code=503)

    @app.get("/api/v1/health/live")
    async def live() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/api/v1/health/ready")
    async def ready() -> dict[str, str]:
        if not await database.ready():
            raise HTTPException(503, "schema_not_ready")
        return {"status": "ready"}

    @app.get("/api/v1/spacecraft")
    async def list_spacecraft() -> list[dict[str, Any]]:
        return await database.spacecraft()

    @app.get("/api/v1/spacecraft/{identity}")
    async def get_spacecraft(identity: Identity) -> dict[str, Any]:
        rows = await database.spacecraft(identity)
        if not rows:
            raise HTTPException(404, "spacecraft_not_found")
        return rows[0]

    @app.get("/api/v1/spacecraft/{identity}/latest")
    async def latest(identity: Identity) -> dict[str, Any]:
        reading = await database.latest(identity)
        if reading is None:
            raise HTTPException(404, "telemetry_not_found")
        return reading

    @app.get("/api/v1/spacecraft/{identity}/telemetry")
    async def history(
        identity: Identity,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        before_id: Annotated[
            int | None, Query(gt=0, le=9_223_372_036_854_775_807)
        ] = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> dict[str, Any]:
        if any(value is not None and value.tzinfo is None for value in (start, end)):
            raise HTTPException(422, "time_filter_requires_timezone")
        if start is not None and end is not None and start >= end:
            raise HTTPException(422, "invalid_time_range")
        items = await database.history(identity, limit, before_id, start, end)
        return {
            "items": items,
            "next_before_id": items[-1]["id"] if len(items) == limit else None,
        }

    @app.get("/api/v1/spacecraft/{identity}/alerts")
    async def alert_list(
        identity: Identity, limit: Annotated[int, Query(ge=1, le=100)] = 100
    ) -> list[dict[str, Any]]:
        return await HealthStore(database).list(identity, limit)

    @app.get("/api/v1/alerts/{alert_id}")
    async def alert_detail(alert_id: uuid.UUID) -> dict[str, Any]:
        row = await HealthStore(database).get(alert_id)
        if row is None:
            raise HTTPException(404, "alert_not_found")
        return row

    from aegis_ground.dashboard import router as dashboard_router

    app.include_router(
        dashboard_router(database, operator_origin or command_origin, security)
    )
    if dashboard_dir is not None:
        from fastapi.staticfiles import StaticFiles

        directory = dashboard_dir.resolve(strict=True)
        if not (directory / "index.html").is_file():
            raise ValueError("dashboard_build_required")
        app.mount("/", StaticFiles(directory=directory, html=True), name="dashboard")
    return app
