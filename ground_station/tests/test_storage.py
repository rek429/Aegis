import asyncio
import copy
import json
import os
import uuid
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from psycopg import sql
from sqlalchemy import create_engine, text

from aegis_ground.api import create_app
from aegis_ground.protocol import ProtocolError
from aegis_ground.storage import Database, database_url, metadata, migrate

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = json.loads((ROOT / "protocols/fixtures/valid-messages.json").read_text())[2]


@pytest.mark.parametrize(
    "value",
    [
        "sqlite:///aegis.db",
        "postgresql+psycopg://localhost/postgres",
        "postgresql+psycopg://192.168.1.2/aegis",
        "postgresql+psycopg://localhost/unrelated",
        "postgresql+psycopg://localhost/aegis?options=unsafe",
        "not a url",
    ],
)
def test_rejects_unrelated_remote_or_unsafe_database_configuration(value):
    with pytest.raises(ValueError):
        database_url(value)


@pytest.fixture
def isolated_database():
    source = os.environ.get("AEGIS_TEST_DATABASE_URL")
    if not source:
        pytest.skip(
            "Set AEGIS_TEST_DATABASE_URL to an explicit aegis_test_ database URL"
        )
    url = database_url(source)
    if not url.database.startswith("aegis_test_"):
        pytest.fail("Refusing a non-test database", pytrace=False)
    name = "aegis_test_" + uuid.uuid4().hex
    admin = create_engine(
        url.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        hide_parameters=True,
        connect_args={"connect_timeout": 3},
    )
    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            )
        target = url.set(database=name)
        migrate(target)
        yield target
    finally:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name))
            )
        admin.dispose()


def sample(boot, sequence):
    value = copy.deepcopy(EXAMPLE)
    value["boot_id"] = boot
    value["sequence"] = sequence + 1
    value["payload"]["telemetry_sequence"] = sequence
    value["payload"]["simulation_time_us"] = sequence * 1_000_000
    return value


def test_persistence_deduplication_conflict_and_boot_boundaries(isolated_database):
    async def scenario():
        db = Database(isolated_database)
        identity = "AEGIS-SAT-001"
        first_boot = str(uuid.uuid4())
        try:
            assert await db.ready()
            await db.begin_stream(identity, first_boot)
            assert await db.save(sample(first_boot, 2))
            assert not await db.save(sample(first_boot, 2))
            bad = sample(first_boot, 2)
            bad["payload"]["battery_percent"] = 12
            with pytest.raises(ProtocolError, match="conflicting"):
                await db.save(bad)
            assert await db.save(sample(first_boot, 1))
            regressed = sample(first_boot, 3)
            regressed["payload"]["simulation_time_us"] = 2_000_000
            with pytest.raises(ProtocolError, match="regressed"):
                await db.save(regressed)
            assert (await db.latest(identity))["telemetry_sequence"] == 2
            rows = await db.history(identity, 1)
            assert len(rows) == 1
            assert len(await db.history(identity, 500)) == 2
            assert "fingerprint" not in rows[0]
            new_boot = str(uuid.uuid4())
            await db.begin_stream(identity, new_boot)
            assert await db.latest(identity) is None
            assert await db.save(sample(new_boot, 1))
            with pytest.raises(ProtocolError, match="retired"):
                await db.begin_stream(identity, first_boot)
            assert (await db.latest(identity))["boot_id"] == uuid.UUID(new_boot)
        finally:
            await db.close()

    asyncio.run(scenario())


def test_api_readiness_failure_is_sanitized_and_liveness_is_independent():
    async def scenario():
        app = create_app(
            "postgresql+psycopg://aegis:synthetic-private@127.0.0.1:1/aegis_test_offline"
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app),
                base_url="http://test",
                trust_env=False,
            ) as client,
        ):
            assert (await client.get("/api/v1/health/live")).status_code == 200
            result = await client.get("/api/v1/health/ready")
            assert result.status_code == 503
            assert result.json() == {"detail": "database_unavailable"}
            assert "synthetic-private" not in result.text

    asyncio.run(scenario())


def test_migration_matches_models_and_round_trips_without_affecting_development(
    isolated_database,
):
    engine = create_engine(isolated_database, hide_parameters=True)
    try:
        with engine.connect() as connection:
            assert (
                compare_metadata(MigrationContext.configure(connection), metadata) == []
            )
        config = Config(str(ROOT / "ground_station/alembic.ini"))
        config.attributes["url"] = isolated_database
        command.downgrade(config, "base")
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT count(*) FROM telemetry")) == 0
    finally:
        engine.dispose()


def test_read_api_restarts_preserve_data_and_query_limits(isolated_database):
    async def scenario():
        db = Database(isolated_database)
        boot = str(uuid.uuid4())
        try:
            await db.begin_stream("AEGIS-SAT-001", boot)
            for sequence in range(1, 4):
                await db.save(sample(boot, sequence))
        finally:
            await db.close()
        for _ in range(2):
            app = create_app(isolated_database.render_as_string(hide_password=False))
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://test"
                ) as client,
            ):
                assert (await client.get("/api/v1/health/ready")).status_code == 200
                latest = await client.get("/api/v1/spacecraft/AEGIS-SAT-001/latest")
                assert latest.json()["telemetry_sequence"] == 3
                assert latest.headers["cache-control"] == "no-store"
                page = (
                    await client.get(
                        "/api/v1/spacecraft/AEGIS-SAT-001/telemetry?limit=2"
                    )
                ).json()
                assert len(page["items"]) == 2
                second = (
                    await client.get(
                        f"/api/v1/spacecraft/AEGIS-SAT-001/telemetry?before_id={page['next_before_id']}"
                    )
                ).json()
                assert len(second["items"]) == 1
                assert (
                    await client.get(
                        "/api/v1/spacecraft/AEGIS-SAT-001/telemetry?limit=501"
                    )
                ).status_code == 422
                assert (
                    await client.get("/api/v1/spacecraft/UNKNOWN/latest")
                ).status_code == 404
                assert (
                    await client.post(
                        "/api/v1/spacecraft/AEGIS-SAT-001/commands", json={}
                    )
                ).status_code == 404

    asyncio.run(scenario())
