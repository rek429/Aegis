"""Storage recovery budgets, independent freshness and HTTP boundary tests."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from test_storage import sample

from aegis_ground.api import create_app
from aegis_ground.storage import Database


def test_transient_database_retry_budget_and_idempotent_success():
    async def scenario():
        db = Database("postgresql+psycopg://localhost/aegis_test_retry")
        attempts = 0

        async def eventually():
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise OperationalError("synthetic", None, Exception("disconnected"))
            return 42

        try:
            assert await db._retry(eventually) == 42
            assert attempts == 3
            assert db.metrics["retries"] == 2
            attempts = 0

            async def unavailable():
                nonlocal attempts
                attempts += 1
                raise OperationalError("synthetic", None, Exception("disconnected"))

            with pytest.raises(OperationalError):
                await db._retry(unavailable)
            assert attempts == 3
            assert db.metrics["retry_exhausted"] == 1
        finally:
            await db.close()

    asyncio.run(scenario())


def test_retry_does_not_retry_semantic_errors():
    async def scenario():
        db = Database("postgresql+psycopg://localhost/aegis_test_retry")

        async def invalid():
            raise ValueError("semantic_error")

        try:
            with pytest.raises(ValueError):
                await db._retry(invalid)
            assert db.metrics["attempts"] == 1
            assert not db.metrics["retries"]
        finally:
            await db.close()

    asyncio.run(scenario())


def test_freshness_uses_connection_evidence_separate_from_saved_telemetry(
    isolated_database,
):
    async def scenario():
        db = Database(isolated_database)
        boot, collector = str(uuid.uuid4()), str(uuid.uuid4())
        identity = "AEGIS-SAT-001"
        try:
            await db.begin_stream(identity, boot)
            await db.touch(identity, boot, collector, True)
            state = (await db.spacecraft(identity))[0]["freshness"]
            assert state["connection_status"] == "connected"
            assert state["telemetry_status"] == "unavailable"
            await db.save(sample(boot, 1))
            assert (await db.latest(identity))["freshness"][
                "telemetry_status"
            ] == "fresh"
            async with db.engine.begin() as connection:
                await connection.execute(
                    text(
                        "UPDATE spacecraft SET "
                        "last_message_at=clock_timestamp()-interval '6 seconds', "
                        "last_received_at=clock_timestamp()-interval '6 seconds'"
                    )
                )
            state = (await db.spacecraft(identity))[0]["freshness"]
            assert state["connection_status"] == "stale"  # Simulated crashed collector.
            assert state["telemetry_status"] == "stale"
            await db.touch(identity, boot, collector, True)
            state = (await db.spacecraft(identity))[0]["freshness"]
            assert state["connection_status"] == "connected"
            assert (
                state["telemetry_status"] == "stale"
            )  # Heartbeats do not save telemetry.
            await db.touch(identity, boot, str(uuid.uuid4()), False)
            assert (await db.spacecraft(identity))[0][
                "connected"
            ]  # Old owner cannot close it.
            await db.touch(identity, boot, collector, False)
            assert (await db.spacecraft(identity))[0]["freshness"][
                "connection_status"
            ] == "disconnected"
            assert len(await db.history(identity, 500)) == 1
        finally:
            await db.close()

    asyncio.run(scenario())


def test_api_time_filters_registration_health_and_query_errors(isolated_database):
    async def scenario():
        identity, boot = "AEGIS-SAT-001", str(uuid.uuid4())
        db = Database(isolated_database)
        try:
            await db.begin_stream(identity, boot)
            await db.save(sample(boot, 1))
            async with db.engine.begin() as connection:
                await connection.execute(
                    text("UPDATE telemetry SET received_at='2026-11-21T00:00:00Z'")
                )
        finally:
            await db.close()
        app = create_app(
            isolated_database.render_as_string(hide_password=False),
            operator_origin=None,
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://test"
            ) as client,
        ):
            for path in (
                "/api/v1/health/live",
                "/api/v1/health/ready",
                "/api/v1/spacecraft",
                f"/api/v1/spacecraft/{identity}",
            ):
                assert (await client.get(path)).status_code == 200
            assert (await client.get("/api/v1/spacecraft/UNKNOWN")).status_code == 404
            endpoint = f"/api/v1/spacecraft/{identity}/telemetry"
            start = datetime(2026, 11, 21, tzinfo=UTC)
            response = await client.get(
                endpoint,
                params={
                    "start": start.isoformat(),
                    "end": (start + timedelta(seconds=1)).isoformat(),
                },
            )
            assert len(response.json()["items"]) == 1
            response = await client.get(endpoint, params={"end": start.isoformat()})
            assert response.json()["items"] == []  # End is exclusive, start inclusive.
            for params in (
                {"limit": 0},
                {"limit": 501},
                {"before_id": -1},
                {"before_id": 2**64},
                {"before_id": "bad"},
                {"start": "2026-11-21T00:00:00"},
                {"start": start.isoformat(), "end": start.isoformat()},
                {"end": "bad"},
            ):
                assert (await client.get(endpoint, params=params)).status_code == 422
            assert (
                await client.post(f"/api/v1/spacecraft/{identity}/telemetry", json={})
            ).status_code == 405

    asyncio.run(scenario())
