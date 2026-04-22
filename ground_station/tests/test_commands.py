import asyncio
import copy
import uuid
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, insert, select, text, update

from aegis_ground.api import create_app
from aegis_ground.command_api import enabled
from aegis_ground.commands import CommandError, CommandStore, transition, utc
from aegis_ground.protocol import Protocol, ProtocolError
from aegis_ground.storage import Database, commands

ROOT = Path(__file__).resolve().parents[2]
IDENTITY = "AEGIS-SAT-001"
TOKEN = "synthetic-local-operator-token-0000000000000"
ORIGIN = "http://127.0.0.1:8100"


async def setup(url):
    db = Database(url)
    boot, owner = str(uuid.uuid4()), str(uuid.uuid4())
    await db.begin_stream(IDENTITY, boot)
    return db, CommandStore(db, Protocol(ROOT / "protocols/schemas")), boot, owner


async def request(db, boot, name="request_status", arguments=None):
    async with db.engine.connect() as connection:
        now = await connection.scalar(select(func.clock_timestamp()))
    return {
        "command_id": str(uuid.uuid4()),
        "target_boot_id": boot,
        "expires_at": utc(now + timedelta(seconds=40)),
        "name": name,
        "arguments": {} if arguments is None else arguments,
    }


def ack(protocol, boot, command_id, status, result=None, reason=None):
    if status == "applied":
        result = {
            "simulation_time_us": 100000,
            "applied_at_simulation_time_us": 100000,
            "physics_step_us": 100000,
            "applied_commands": 1,
            "mode": "nominal",
            "telemetry_rate_hz": 1,
            "battery_percent": 80,
            "temperature_c": 20,
            **(result or {}),
        }
    return protocol.decode(
        protocol.encode(
            {
                "protocol_version": 1,
                "message_type": "command_ack",
                "spacecraft_id": IDENTITY,
                "source": "spacecraft",
                "boot_id": boot,
                "sequence": 2,
                "sent_at": "2026-11-22T00:00:00Z",
                "payload": {
                    "command_id": command_id,
                    "spacecraft_boot_id": boot,
                    "status": status,
                    "reason_code": reason,
                    "result": result,
                },
            }
        )
    )


def test_durable_lifecycle_idempotency_and_attempt_before_io(isolated_database):
    async def scenario():
        db, store, boot, owner = await setup(isolated_database)
        try:
            body = await request(db, boot, "set_mode", {"mode": "safe"})
            created = await store.submit(IDENTITY, body)
            assert created["status"] == "queued" and created["attempt_count"] == 0
            assert created["created_at"] < created["expires_at"]
            attempt = await store.claim(IDENTITY, boot, owner)
            row = await store.get(body["command_id"])
            assert row["status"] == "sent" and row["result"] is None
            assert row["attempts"][0]["socket_written_at"] is None
            assert [e["to_status"] for e in row["events"]] == ["queued", "sent"]
            assert await store.authorized(attempt["attempt_id"], IDENTITY, boot, owner)
            await store.written(attempt["attempt_id"], 3)
            await store.acknowledge(
                IDENTITY,
                boot,
                ack(store.protocol, boot, body["command_id"], "accepted"),
            )
            assert (await store.get(body["command_id"]))["status"] == "accepted"
            applied = ack(
                store.protocol, boot, body["command_id"], "applied", {"mode": "safe"}
            )
            await store.acknowledge(IDENTITY, boot, applied)
            await store.acknowledge(IDENTITY, boot, applied)
            final = await store.get(body["command_id"])
            assert final["status"] == "applied" and final["result"]["mode"] == "safe"
            assert len(final["events"]) == 4
            assert final["attempts"][0]["wire_sequence"] == 3
            assert (await store.submit(IDENTITY, body))["id"] == created["id"]
            conflict = copy.deepcopy(body)
            conflict["arguments"]["mode"] = "science"
            with pytest.raises(CommandError, match="conflicting"):
                await store.submit(IDENTITY, conflict)
            changed = ack(
                store.protocol, boot, body["command_id"], "applied", {"mode": "science"}
            )
            with pytest.raises(ProtocolError, match="conflicting"):
                await store.acknowledge(IDENTITY, boot, changed)
            async with db.engine.begin() as connection:
                now = await connection.scalar(select(func.clock_timestamp()))
                with pytest.raises(CommandError, match="transition"):
                    await transition(connection, final, "queued", now)
        finally:
            await db.close()

    asyncio.run(scenario())


def test_three_attempts_then_unknown_and_late_application(isolated_database):
    async def scenario():
        db, store, boot, owner = await setup(isolated_database)
        try:
            body = await request(db, boot)
            await store.submit(IDENTITY, body)
            for ordinal in range(1, 4):
                assert await store.claim(IDENTITY, boot, owner)
                row = await store.get(body["command_id"])
                assert row["attempt_count"] == ordinal
                async with db.engine.begin() as connection:
                    await connection.execute(
                        update(commands).values(
                            next_attempt_at=func.clock_timestamp()
                            - text("interval '1 second'")
                        )
                    )
            assert await store.claim(IDENTITY, boot, owner) is None
            async with db.engine.begin() as connection:
                await connection.execute(
                    update(commands).values(
                        outcome_deadline=func.clock_timestamp()
                        - text("interval '1 second'")
                    )
                )
            await store.maintain(owner)
            assert (await store.get(body["command_id"]))["status"] == "unknown"
            await store.acknowledge(
                IDENTITY,
                boot,
                ack(store.protocol, boot, body["command_id"], "accepted"),
            )
            assert (await store.get(body["command_id"]))["status"] == "unknown"
            assert await store.claim(IDENTITY, boot, owner) is None
            await store.acknowledge(
                IDENTITY,
                boot,
                ack(
                    store.protocol,
                    boot,
                    body["command_id"],
                    "applied",
                    {"mode": "nominal"},
                ),
            )
            row = await store.get(body["command_id"])
            assert row["status"] == "applied" and row["late_result"]
        finally:
            await db.close()

    asyncio.run(scenario())


def test_collector_and_simulator_restart_never_replay_uncertain_commands(
    isolated_database,
):
    async def scenario():
        db, store, boot, owner = await setup(isolated_database)
        try:
            sent, accepted, queued = [await request(db, boot) for _ in range(3)]
            for body in (sent, accepted, queued):
                await store.submit(IDENTITY, body)
            await store.claim(IDENTITY, boot, owner)
            await store.claim(IDENTITY, boot, owner)
            await store.acknowledge(
                IDENTITY,
                boot,
                ack(store.protocol, boot, accepted["command_id"], "accepted"),
            )
            replacement = str(uuid.uuid4())
            await store.maintain(replacement)
            for body in (sent, accepted):
                assert (await store.get(body["command_id"]))["status"] == "unknown"
            assert (await store.get(queued["command_id"]))["status"] == "queued"
            new_boot = str(uuid.uuid4())
            await db.begin_stream(IDENTITY, new_boot)
            await store.maintain(replacement)
            assert (await store.get(queued["command_id"]))["status"] == "rejected"
            assert await store.claim(IDENTITY, new_boot, replacement) is None
            with pytest.raises(CommandError, match="target_boot"):
                await store.submit(IDENTITY, await request(db, boot))
        finally:
            await db.close()

    asyncio.run(scenario())


def test_expiry_distinguishes_never_sent_from_accepted_uncertainty(isolated_database):
    async def scenario():
        db, store, boot, owner = await setup(isolated_database)
        try:
            sent, queued = [await request(db, boot) for _ in range(2)]
            await store.submit(IDENTITY, sent)
            await store.submit(IDENTITY, queued)
            await store.claim(IDENTITY, boot, owner)
            await store.acknowledge(
                IDENTITY,
                boot,
                ack(store.protocol, boot, sent["command_id"], "accepted"),
            )
            async with db.engine.begin() as connection:
                await connection.execute(
                    update(commands).values(
                        created_at=func.clock_timestamp()
                        - text("interval '30 seconds'"),
                        expires_at=func.clock_timestamp() - text("interval '1 second'"),
                        outcome_deadline=func.clock_timestamp()
                        - text("interval '1 second'"),
                    )
                )
            await store.maintain(owner)
            assert (await store.get(queued["command_id"]))["status"] == "timed_out"
            assert (await store.get(sent["command_id"]))["status"] == "unknown"
            await store.acknowledge(
                IDENTITY,
                boot,
                ack(
                    store.protocol,
                    boot,
                    sent["command_id"],
                    "rejected",
                    reason="expired",
                ),
            )
            assert (await store.get(sent["command_id"]))["late_result"]
        finally:
            await db.close()

    asyncio.run(scenario())


def test_unsolicited_wrong_boot_and_inconsistent_acknowledgments(isolated_database):
    async def scenario():
        db, store, boot, owner = await setup(isolated_database)
        try:
            body = await request(db, boot)
            await store.submit(IDENTITY, body)
            with pytest.raises(ProtocolError, match="unsolicited"):
                await store.acknowledge(
                    IDENTITY,
                    boot,
                    ack(store.protocol, boot, body["command_id"], "applied", {}),
                )
            await store.claim(IDENTITY, boot, owner)
            other = str(uuid.uuid4())
            with pytest.raises(ProtocolError, match="identity"):
                await store.acknowledge(
                    IDENTITY,
                    other,
                    ack(store.protocol, other, body["command_id"], "applied", {}),
                )
            invalid = ack(store.protocol, boot, body["command_id"], "accepted")
            invalid["payload"]["result"] = {"mode": "safe"}
            with pytest.raises(ProtocolError):
                store.protocol.encode(invalid)
        finally:
            await db.close()

    asyncio.run(scenario())


def test_pending_queue_capacity_and_bounded_command_history(isolated_database):
    async def scenario():
        db, store, boot, _ = await setup(isolated_database)
        try:
            for _ in range(64):
                await store.submit(IDENTITY, await request(db, boot))
            with pytest.raises(CommandError) as caught:
                await store.submit(IDENTITY, await request(db, boot))
            assert caught.value.status == 429
            page = await store.list(IDENTITY, 10, None)
            second = await store.list(IDENTITY, 10, page[-1]["id"])
            assert len(page) == len(second) == 10
            assert not ({row["id"] for row in page} & {row["id"] for row in second})
        finally:
            await db.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["wrong_mode", "missing_boundary", "zero_step"])
def test_unverifiable_applied_ack_does_not_claim_success(isolated_database, fault):
    async def scenario():
        db, store, boot, owner = await setup(isolated_database)
        try:
            body = await request(db, boot, "set_mode", {"mode": "safe"})
            await store.submit(IDENTITY, body)
            await store.claim(IDENTITY, boot, owner)
            value = ack(
                store.protocol, boot, body["command_id"], "applied", {"mode": "safe"}
            )
            if fault == "wrong_mode":
                value["payload"]["result"]["mode"] = "science"
            if fault == "missing_boundary":
                value["payload"]["result"].pop("applied_at_simulation_time_us")
            if fault == "zero_step":
                value["payload"]["result"]["physics_step_us"] = 0
            with pytest.raises(ProtocolError):
                await store.acknowledge(IDENTITY, boot, value)
            assert (await store.get(body["command_id"]))["status"] == "sent"
        finally:
            await db.close()

    asyncio.run(scenario())


def test_global_admission_bound_and_expiration_of_unprovisioned_craft(
    isolated_database,
):
    async def scenario():
        db, store, boot, owner = await setup(isolated_database)
        try:
            others = [f"PREVIOUSLY-PROVISIONED-{index}" for index in range(4)]
            for other in others:
                await db.begin_stream(other, boot)
            async with db.engine.begin() as connection:
                now = await connection.scalar(select(func.clock_timestamp()))
                rows = [
                    dict(
                        command_id=uuid.uuid4(),
                        spacecraft_id=others[index // 64],
                        target_boot_id=uuid.UUID(boot),
                        name="request_status",
                        arguments={},
                        fingerprint="0" * 64,
                        created_at=now,
                        expires_at=now + timedelta(seconds=40),
                        status="queued",
                        status_at=now,
                    )
                    for index in range(256)
                ]
                await connection.execute(insert(commands), rows)
            with pytest.raises(CommandError) as caught:
                await store.submit(IDENTITY, await request(db, boot))
            assert caught.value.status == 429
            async with db.engine.begin() as connection:
                await connection.execute(
                    update(commands).values(
                        created_at=func.clock_timestamp()
                        - text("interval '30 seconds'"),
                        expires_at=func.clock_timestamp() - text("interval '1 second'"),
                    )
                )
            await store.maintain(owner)
            async with db.engine.connect() as connection:
                assert (
                    await connection.scalar(
                        select(func.count())
                        .select_from(commands)
                        .where(commands.c.status == "timed_out")
                    )
                    == 16
                )
                assert (
                    await connection.scalar(
                        select(func.count())
                        .select_from(commands)
                        .where(commands.c.status == "queued")
                    )
                    == 240
                )
        finally:
            await db.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "changes",
    [
        {"AEGIS_ENABLE_COMMANDS": "yes"},
        {"AEGIS_ENABLE_COMMANDS": "1", "AEGIS_COMMAND_TOKEN": "short"},
        {
            "AEGIS_ENABLE_COMMANDS": "1",
            "AEGIS_COMMAND_TOKEN": TOKEN,
            "AEGIS_SPACECRAFT_TOKEN": TOKEN,
        },
    ],
)
def test_opt_in_requires_independent_local_capability(changes):
    with pytest.raises(ValueError):
        enabled(changes)


@pytest.mark.parametrize(
    "case,status",
    [
        ("missing", 401),
        ("wrong_token", 401),
        ("origin", 403),
        ("host", 403),
        ("remote", 403),
        ("content_type", 415),
        ("oversize", 413),
        ("duplicate_keys", 422),
        ("boolean", 422),
        ("unsupported", 422),
        ("extra", 422),
    ],
)
def test_command_api_security_and_input_boundaries(isolated_database, case, status):
    async def scenario():
        db, _, boot, _ = await setup(isolated_database)
        try:
            body = await request(db, boot)
            app = create_app(
                isolated_database.render_as_string(hide_password=False),
                command_token=TOKEN,
                command_origin=ORIGIN,
                operator_origin=None,
            )
            headers = {
                "X-AEGIS-Command-Token": TOKEN,
                "Origin": ORIGIN,
                "Content-Type": "application/json",
            }
            if case == "missing":
                headers.pop("X-AEGIS-Command-Token")
            if case == "wrong_token":
                headers["X-AEGIS-Command-Token"] = "invalid"
            if case == "origin":
                headers["Origin"] = "http://untrusted.invalid"
            if case == "host":
                headers["Host"] = "untrusted.invalid"
            if case == "content_type":
                headers["Content-Type"] = "text/plain"
            if case == "boolean":
                body.update(name="set_telemetry_rate", arguments={"hz": True})
            if case == "unsupported":
                body["name"] = "shell"
            if case == "extra":
                body["shell"] = "forbidden"
            transport = httpx.ASGITransport(
                app, client=("192.0.2.1" if case == "remote" else "127.0.0.1", 1234)
            )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client,
            ):
                kwargs = {"json": body}
                if case == "oversize":
                    kwargs = {"content": b" " * 4097}
                if case == "duplicate_keys":
                    kwargs = {"content": b'{"name":"x","name":"y"}'}
                result = await client.post(
                    f"/api/v1/spacecraft/{IDENTITY}/commands", headers=headers, **kwargs
                )
                assert result.status_code == status
                assert TOKEN not in result.text
            async with db.engine.connect() as connection:
                assert (
                    await connection.scalar(select(func.count()).select_from(commands))
                    == 0
                )
        finally:
            await db.close()

    asyncio.run(scenario())


def test_command_api_submission_idempotency_status_and_rate_limit(isolated_database):
    async def scenario():
        db, _, boot, _ = await setup(isolated_database)
        try:
            body = await request(db, boot)
            clock = [1.0]
            app = create_app(
                isolated_database.render_as_string(hide_password=False),
                command_token=TOKEN,
                command_clock=lambda: clock[0],
                operator_origin=None,
            )
            headers = {"X-AEGIS-Command-Token": TOKEN}
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url=ORIGIN, headers=headers
                ) as client,
            ):
                endpoint = f"/api/v1/spacecraft/{IDENTITY}/commands"
                first = await client.post(endpoint, json=body)
                assert first.status_code == 201
                assert first.json()["status"] == "queued"
                assert (await client.post(endpoint, json=body)).json()[
                    "id"
                ] == first.json()["id"]
                detail = await client.get(f"/api/v1/commands/{body['command_id']}")
                assert detail.status_code == 200 and len(detail.json()["events"]) == 1
                assert (await client.get(endpoint + "?limit=101")).status_code == 422
                assert (
                    await client.get(f"/api/v1/commands/{uuid.uuid4()}")
                ).status_code == 404
                statuses = [
                    (await client.post(endpoint, json=body)).status_code
                    for _ in range(9)
                ]
                assert 429 in statuses
                clock[0] = 2.01
                assert (await client.post(endpoint, json=body)).status_code == 201
        finally:
            await db.close()

    asyncio.run(scenario())
