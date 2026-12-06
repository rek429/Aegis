"""Database authorization, telemetry-only identities, and simulator ownership."""

import asyncio
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import func, insert, select, update
from starlette.testclient import TestClient
from test_commands import request
from test_security import ORIGIN, login
from test_security import secured as secured  # noqa: F401

from aegis_ground.api import create_app
from aegis_ground.collector import Collector
from aegis_ground.commands import CommandError, CommandStore
from aegis_ground.fleet import (
    FleetStore,
    simulator_token,
    token_digest,
    validate_profile,
)
from aegis_ground.fleet_schema import profiles
from aegis_ground.fleet_worker import FleetWorker
from aegis_ground.protocol import Protocol, frame, read_frame
from aegis_ground.storage import Database

ROOT = Path(__file__).resolve().parents[2]
SECRET = "synthetic-test-only-fleet-secret-0000000000"
SIMULATION = {
    "battery_percent": 42,
    "temperature_c": 18,
    "altitude_km": 550,
    "mode": "safe",
}


@pytest.fixture
def fleet_client(secured):  # noqa: F811
    _, _, _, url = secured
    app = create_app(url.render_as_string(hide_password=False), fleet_secret=SECRET)
    with TestClient(
        app, base_url=ORIGIN, headers={"Origin": ORIGIN}, client=("127.0.0.1", 1)
    ) as client:
        yield client, url


def admin(client):
    login(client, "administrator")
    return {"X-AEGIS-CSRF": client.get("/api/v1/auth/session").json()["csrf"]}


def registration(identity="MY-SAT", kind="simulated"):
    return {
        "id": identity,
        "name": "My spacecraft",
        "kind": kind,
        **({"simulation": dict(SIMULATION)} if kind == "simulated" else {}),
    }


def test_registration_is_admin_only_and_requires_csrf(fleet_client):
    client, _ = fleet_client
    assert client.get("/api/v1/fleet").status_code == 401
    for role in ("observer", "operator"):
        login(client, role)
        csrf = client.get("/api/v1/auth/session").json()["csrf"]
        assert (
            client.post(
                "/api/v1/fleet", json=registration(), headers={"X-AEGIS-CSRF": csrf}
            ).status_code
            == 403
        )
    headers = admin(client)
    assert client.post("/api/v1/fleet", json=registration()).status_code == 403
    assert (
        client.post("/api/v1/fleet", json=registration(), headers=headers).status_code
        == 201
    )
    listing = client.get("/api/v1/fleet").json()
    assert listing["profiles"][0]["id"] == "MY-SAT"
    assert not listing["controller_online"]
    assert "token" not in str(listing)
    assert (
        client.post("/api/v1/fleet/MY-SAT/start", json={}, headers=headers).status_code
        == 503
    )
    assert (
        client.post("/api/v1/fleet/MY-SAT/stop", json={}, headers=headers).status_code
        == 200
    )


@pytest.mark.parametrize(
    "change",
    [
        {"kind": []},
        {"id": "../bad"},
        {"id": "AEGIS-SAT-001"},
        {"name": "bad\nname"},
        {"simulation": {**SIMULATION, "battery_percent": True}},
        {"simulation": {**SIMULATION, "altitude_km": 99}},
        {"simulation": {**SIMULATION, "temperature_c": 151}},
        {"simulation": {**SIMULATION, "mode": "unknown"}},
        {"simulation": {**SIMULATION, "executable": "/bin/sh"}},
    ],
)
def test_bad_profiles_are_rejected(fleet_client, change):
    client, _ = fleet_client
    headers = admin(client)
    result = client.post(
        "/api/v1/fleet", json={**registration(), **change}, headers=headers
    )
    assert result.status_code in (409, 422)


def test_very_large_integer_is_validation_error():
    from fastapi import HTTPException

    value = registration()
    value["simulation"]["battery_percent"] = 10**1000
    with pytest.raises(HTTPException) as error:
        validate_profile(value)
    assert error.value.status_code == 422


@pytest.mark.parametrize(
    "mode,battery,temperature",
    [
        ("nominal", 10, 20),
        ("nominal", 80, 80),
        ("science", 25, 20),
        ("science", 80, -5),
    ],
)
def test_starting_mode_guards_match_cpp(mode, battery, temperature):
    from fastapi import HTTPException

    value = registration()
    value["simulation"].update(
        mode=mode, battery_percent=battery, temperature_c=temperature
    )
    with pytest.raises(HTTPException) as error:
        validate_profile(value)
    assert error.value.status_code == 422


@pytest.mark.parametrize(
    "mode,battery,temperature",
    [
        ("nominal", 20, -10),
        ("nominal", 20, 60),
        ("science", 30, 0),
        ("science", 30, 50),
        ("safe", 0, -100),
        ("safe", 0, 150),
    ],
)
def test_valid_initial_mode_boundaries(mode, battery, temperature):
    value = registration()
    value["simulation"].update(
        mode=mode, battery_percent=battery, temperature_c=temperature
    )
    assert validate_profile(value)["simulation"] == value["simulation"]


def test_upgrade_preserves_existing_telemetry_and_accounts(isolated_database):
    from alembic import command
    from alembic.config import Config
    from test_collector import message

    from aegis_ground.security import SecurityStore
    from aegis_ground.security_schema import operators
    from aegis_ground.storage import migrate, telemetry

    config = Config(str(ROOT / "ground_station/alembic.ini"))
    config.attributes["url"] = isolated_database
    command.downgrade(config, "0005_operators")

    async def seed():
        db = Database(isolated_database)
        try:
            await SecurityStore(db).create_account(
                "existing_admin",
                "synthetic-old-account-password",
                "administrator",
                bootstrap=True,
            )
            boot = str(uuid.uuid4())
            await db.begin_stream("AEGIS-SAT-001", boot)
            assert await db.save(message("telemetry", 2, boot, 1))
            async with db.engine.connect() as connection:
                return (
                    (await connection.execute(select(operators))).all(),
                    (await connection.execute(select(telemetry))).all(),
                )
        finally:
            await db.close()

    before = asyncio.run(seed())
    migrate(isolated_database)

    async def verify():
        db = Database(isolated_database)
        try:
            assert await db.ready()
            async with db.engine.connect() as connection:
                after = (
                    (await connection.execute(select(operators))).all(),
                    (await connection.execute(select(telemetry))).all(),
                )
                assert (
                    await connection.scalar(select(func.count()).select_from(profiles))
                    == 0
                )
            assert after == before
        finally:
            await db.close()

    asyncio.run(verify())


def test_profile_limit_duplicate_and_one_time_external_credential(fleet_client):
    client, url = fleet_client
    headers = admin(client)
    created = client.post(
        "/api/v1/fleet", json=registration("OWN-SAT", "external"), headers=headers
    )
    assert created.status_code == 201
    token = created.json()["spacecraft_token"]
    assert len(token) >= 32
    assert (
        client.post("/api/v1/fleet/OWN-SAT/start", json={}, headers=headers).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/fleet", json=registration("OWN-SAT"), headers=headers
        ).status_code
        == 409
    )
    for index in range(7):
        assert (
            client.post(
                "/api/v1/fleet", json=registration(f"SIM-{index}"), headers=headers
            ).status_code
            == 201
        )
    assert (
        client.post(
            "/api/v1/fleet", json=registration("OVER-LIMIT"), headers=headers
        ).status_code
        == 409
    )
    assert token not in client.get("/api/v1/fleet").text

    async def verify():
        db = Database(url)
        try:
            store = FleetStore(db)
            assert await store.authenticate("OWN-SAT", token) == (True, False)
            assert await store.authenticate("OWN-SAT", "wrong") == (False, False)
            assert await store.authenticate("UNREGISTERED", token) is None
            async with db.engine.connect() as connection:
                digest = await connection.scalar(
                    select(profiles.c.token_digest).where(profiles.c.id == "OWN-SAT")
                )
            assert digest == token_digest(token) and digest != token
            boot = str(uuid.uuid4())
            await db.begin_stream("OWN-SAT", boot)
            commands = CommandStore(db, Protocol(ROOT / "protocols/schemas"))
            with pytest.raises(CommandError, match="telemetry_only"):
                await commands.submit("OWN-SAT", await request(db, boot))
            assert await commands.claim("OWN-SAT", boot, str(uuid.uuid4())) is None
        finally:
            await db.close()

    asyncio.run(verify())


def test_external_handshake_never_negotiates_commands(isolated_database):
    async def scenario():
        from test_collector import message

        db = Database(isolated_database)
        protocol = Protocol(ROOT / "protocols/schemas")
        token = "synthetic-adapter-token-0000000000000000"
        async with db.engine.begin() as connection:
            await connection.execute(
                insert(profiles).values(
                    id="OWN-SAT",
                    name="External",
                    kind="external",
                    simulation={},
                    token_digest=token_digest(token),
                    state="external",
                )
            )
        collector = Collector(
            protocol,
            {"LEGACY": SECRET},
            db,
            authenticator=FleetStore(db).authenticate,
            command_store=CommandStore(db, protocol),
        )
        port = await collector.start(port=0)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            boot = str(uuid.uuid4())
            hello = message("hello", 1, boot)
            hello["spacecraft_id"] = "OWN-SAT"
            hello["payload"]["token"] = token
            hello["payload"]["capabilities"].append("commands-v1")
            writer.write(frame(protocol.encode(hello)))
            await writer.drain()
            ack = protocol.decode(
                await read_frame(reader, asyncio.get_running_loop().time() + 2)
            )
            assert "commands-v1" not in ack["payload"]["capabilities"]
            telemetry = message("telemetry", 2, boot, 1)
            telemetry["spacecraft_id"] = "OWN-SAT"
            writer.write(frame(protocol.encode(telemetry)))
            await writer.drain()
            async with asyncio.timeout(5):
                while await db.latest("OWN-SAT") is None:
                    await asyncio.sleep(0.05)
            writer.close()
            await writer.wait_closed()
        finally:
            await collector.close()
            await db.close()

    asyncio.run(scenario())


def test_real_managed_simulator_start_stop_restart_and_single_owner(
    isolated_database, tmp_path
):
    binary = os.environ.get("AEGIS_SIMULATOR_BINARY")
    if not binary:
        pytest.skip("Set AEGIS_SIMULATOR_BINARY for real managed simulation")

    async def scenario():
        db = Database(isolated_database)
        profile = registration("MANAGED-SAT")
        values = {
            "AEGIS_SPACECRAFT_TOKEN": SECRET,
            "AEGIS_BIND_HOST": "127.0.0.1",
            "AEGIS_API_PORT": "18101",
        }
        async with db.engine.begin() as connection:
            await connection.execute(
                insert(profiles).values(
                    **profile,
                    token_digest=token_digest(simulator_token(SECRET, profile["id"])),
                    desired_running=True,
                    state="starting",
                )
            )
        protocol = Protocol(ROOT / "protocols/schemas")
        collector = Collector(
            protocol, {"LEGACY": SECRET}, db, authenticator=FleetStore(db).authenticate
        )
        values["AEGIS_TELEMETRY_PORT"] = str(await collector.start(port=0))
        worker_db = Database(isolated_database)
        worker = FleetWorker(worker_db, values, Path(binary), ROOT, tmp_path)
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))

        async def latest_new(previous=None):
            async with asyncio.timeout(15):
                while True:
                    if task.done():
                        await task
                    reading = await db.latest("MANAGED-SAT")
                    if reading and str(reading["boot_id"]) != previous:
                        return reading
                    await asyncio.sleep(0.05)

        try:
            first = await latest_new()
            assert abs(first["payload"]["battery_percent"] - 42) < 1
            assert abs(first["payload"]["altitude_km"] - 550) < 1
            competitor = FleetWorker(
                Database(isolated_database),
                values,
                Path(binary),
                ROOT,
                tmp_path / "competitor",
            )
            with pytest.raises(RuntimeError, match="already_running"):
                await competitor.run(asyncio.Event())
            async with db.engine.begin() as connection:
                await connection.execute(
                    update(profiles)
                    .where(profiles.c.id == "MANAGED-SAT")
                    .values(
                        desired_running=False,
                        revision=profiles.c.revision + 1,
                        state="stopping",
                    )
                )
            async with asyncio.timeout(10):
                while worker.running:
                    await asyncio.sleep(0.05)
            async with db.engine.begin() as connection:
                await connection.execute(
                    update(profiles)
                    .where(profiles.c.id == "MANAGED-SAT")
                    .values(
                        desired_running=True,
                        revision=profiles.c.revision + 1,
                        state="starting",
                    )
                )
            second = await latest_new(str(first["boot_id"]))
            assert second["boot_id"] != first["boot_id"]
        finally:
            stop.set()
            await task
            assert not worker.running
            await collector.close()
            await db.close()

    asyncio.run(scenario())
