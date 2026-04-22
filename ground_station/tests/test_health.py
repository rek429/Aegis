import asyncio
import copy
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, update

from aegis_ground.api import create_app
from aegis_ground.health import HealthStore
from aegis_ground.health_rules import HealthConfig, evaluate, load_config
from aegis_ground.storage import Database, alert_events, spacecraft

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = json.loads((ROOT / "protocols/fixtures/valid-messages.json").read_text())[2]


def sample(boot, sequence, **changes):
    message = copy.deepcopy(EXAMPLE)
    message["boot_id"] = boot
    message["sequence"] = sequence + 1
    message["payload"].update(
        {
            "telemetry_sequence": sequence,
            "simulation_time_us": sequence * 1_000_000,
            "battery_percent": 80,
            "bus_voltage_v": 12,
            "temperature_c": 20,
            "unserved_power_w": 0,
            **changes,
        }
    )
    return message


@pytest.mark.parametrize(
    "field,value,kind,severity",
    [
        ("battery_percent", 20, "low_battery", "warning"),
        ("battery_percent", 10, "low_battery", "critical"),
        ("battery_percent", 25, "low_battery", None),
        ("bus_voltage_v", 10.5, "low_voltage", "warning"),
        ("bus_voltage_v", 9.5, "low_voltage", "critical"),
        ("temperature_c", 55, "hot_temperature", "warning"),
        ("temperature_c", 70, "hot_temperature", "critical"),
        ("temperature_c", 50, "hot_temperature", None),
        ("temperature_c", -10, "cold_temperature", "warning"),
        ("temperature_c", -20, "cold_temperature", "critical"),
        ("unserved_power_w", 1, "power_deficit", "warning"),
        ("unserved_power_w", 1.01, "power_deficit", "critical"),
    ],
)
def test_threshold_boundaries(field, value, kind, severity):
    payload = sample(str(uuid.uuid4()), 1)["payload"]
    payload[field] = value
    assert evaluate(payload, HealthConfig())[kind].severity == severity


def test_hysteresis_invalid_sensor_and_absent_subsystem_are_not_recovery():
    payload = sample(str(uuid.uuid4()), 1)["payload"]
    payload.update(
        battery_percent=22, temperature_c=52, sensor_validity={"temperature": False}
    )
    findings = evaluate(payload, HealthConfig())
    assert "low_battery" not in findings
    assert "hot_temperature" not in findings
    assert "solar_malfunction" not in findings
    assert findings["sensor_invalid"].severity == "warning"


@pytest.mark.parametrize(
    "changes",
    [
        {"battery_warning": 5},
        {"hot_critical": 30},
        {"stale_warning_s": 0},
        {"hot_warning": float("nan")},
        {"voltage_recovery": 50},
    ],
)
def test_invalid_threshold_configuration(changes):
    with pytest.raises(ValueError):
        HealthConfig(**changes)


def test_bounded_strict_configuration_file(tmp_path):
    path = tmp_path / "health.json"
    path.write_text('{"hot_warning":56}')
    assert load_config(str(path)).hot_warning == 56
    for invalid in (
        '{"unknown":1}',
        '{"hot_warning":true}',
        " " * 4097,
        '{"hot_warning":55,"hot_warning":56}',
    ):
        path.write_text(invalid)
        with pytest.raises(ValueError):
            load_config(str(path))


def test_sequence_loss_is_durable_even_when_buffered_data_stays_fresh(
    isolated_database,
):
    async def scenario():
        db = Database(isolated_database)
        store = HealthStore(db)
        boot = str(uuid.uuid4())
        try:
            await db.begin_stream("AEGIS-SAT-001", boot)
            await db.save(sample(boot, 1))
            await db.save(sample(boot, 4))
            gap = (await store.list("AEGIS-SAT-001"))[0]
            assert gap["fault_type"] == "telemetry_gap"
            assert gap["subsystem"] == "communication" and gap["status"] == "active"
            assert gap["evidence"]["measurement"]["missing_count"] == 2
            assert gap["evidence"]["measurement"]["missing_from"] == 2
            assert gap["evidence"]["measurement"]["missing_through"] == 3
            assert not await db.save(sample(boot, 4))
            await db.save(sample(boot, 2))  # Older arrival cannot erase loss evidence.
            assert (await store.get(gap["id"]))["status"] == "active"
            contiguous = sample(boot, 5)
            contiguous["sequence"] = 1000  # Heartbeat/ACK wire counters are separate.
            await db.save(contiguous)
            recovered = await store.get(gap["id"])
            assert recovered["status"] == "resolved"
            assert recovered["recovery"]["measurement"]["recovery_means"] == (
                "contiguous_flow_only_not_restored_history"
            )
            assert len(recovered["events"]) == 2
            assert (
                recovered["events"][-1]["evidence"]["measurement"]["missing_count"] == 2
            )
        finally:
            await db.close()

    asyncio.run(scenario())


def test_alert_lifecycle_deduplication_restart_ordering_and_invalid_recovery(
    isolated_database,
):
    async def scenario():
        db = Database(isolated_database)
        store = HealthStore(db)
        boot = str(uuid.uuid4())
        identity = "AEGIS-SAT-001"
        try:
            await db.begin_stream(identity, boot)
            bad = sample(
                boot,
                2,
                temperature_c=80,
                subsystem_status={"solar": False, "thermal": True},
            )
            assert await db.save(bad)
            assert not await db.save(bad)
            rows = await store.list(identity)
            assert len(rows) == 2
            hot = next(row for row in rows if row["fault_type"] == "hot_temperature")
            assert await store.acknowledge(hot["id"])
            assert await store.acknowledge(hot["id"])
            # Older good data is stored for history but must not resolve newer faults.
            await db.save(sample(boot, 1))
            assert (await store.get(hot["id"]))["status"] == "acknowledged"
            await db.save(sample(boot, 3, sensor_validity={"temperature": False}))
            assert (await store.get(hot["id"]))["status"] == "acknowledged"
            new_boot = str(uuid.uuid4())
            await db.begin_stream(identity, new_boot)
            assert (await store.get(hot["id"]))["status"] == "acknowledged"
            await db.save(sample(new_boot, 1, temperature_c=52))  # hysteresis band
            assert (await store.get(hot["id"]))["status"] == "acknowledged"
            await db.save(
                sample(new_boot, 2, subsystem_status={"solar": True, "thermal": True})
            )
            recovered = await store.get(hot["id"])
            assert recovered["status"] == "resolved"
            assert recovered["recovery"]["boot_id"] == new_boot
            assert len(recovered["events"]) == 3
            assert all(
                row["status"] == "resolved" for row in await store.list(identity)
            )
            await db.save(sample(new_boot, 3, temperature_c=80))
            assert len(await store.list(identity)) == 4  # new episode, old retained
        finally:
            await db.close()

    asyncio.run(scenario())


def test_staleness_is_not_a_physical_failure_and_requires_fresh_evidence(
    isolated_database,
):
    async def scenario():
        db = Database(isolated_database)
        store = HealthStore(db)
        identity, boot = "AEGIS-SAT-001", str(uuid.uuid4())
        try:
            await db.begin_stream(identity, boot)
            await db.save(sample(boot, 1))
            past = datetime.now(UTC) - timedelta(seconds=6)
            async with db.engine.begin() as connection:
                await connection.execute(
                    update(spacecraft).values(
                        last_received_at=past, last_message_at=past
                    )
                )
            await store.maintain([identity])
            await store.maintain([identity])
            rows = await store.list(identity)
            assert {row["fault_type"] for row in rows} == {
                "communication_stale",
                "telemetry_stale",
            }
            assert all(row["severity"] == "critical" for row in rows)
            await db.touch(identity, boot, str(uuid.uuid4()), True)
            await store.maintain([identity])
            rows = await store.list(identity)
            assert (
                next(row for row in rows if row["fault_type"] == "telemetry_stale")[
                    "status"
                ]
                == "active"
            )
            await db.save(sample(boot, 2))
            assert all(
                row["status"] == "resolved" for row in await store.list(identity)
            )
        finally:
            await db.close()

    asyncio.run(scenario())


def test_telemetry_and_alert_are_atomic_when_rule_persistence_fails(
    isolated_database, monkeypatch
):
    async def scenario():
        import aegis_ground.health as health

        db = Database(isolated_database)
        boot = str(uuid.uuid4())
        await db.begin_stream("AEGIS-SAT-001", boot)
        original = health.evaluate_reading

        async def fail(*args):
            raise RuntimeError("injected_health_storage_failure")

        try:
            monkeypatch.setattr(health, "evaluate_reading", fail)
            with pytest.raises(RuntimeError):
                await db.save(sample(boot, 1, temperature_c=80))
            assert await db.latest("AEGIS-SAT-001") is None
            monkeypatch.setattr(health, "evaluate_reading", original)
            await db.save(sample(boot, 1, temperature_c=80))
            assert len(await HealthStore(db).list("AEGIS-SAT-001")) == 1
        finally:
            await db.close()

    asyncio.run(scenario())


def test_alert_api_guard_acknowledgment_does_not_clear_active_fault(isolated_database):
    async def scenario():
        db = Database(isolated_database)
        boot = str(uuid.uuid4())
        await db.begin_stream("AEGIS-SAT-001", boot)
        await db.save(sample(boot, 1, temperature_c=80))
        token = "operator_test_" + "x" * 32
        app = create_app(
            isolated_database.render_as_string(hide_password=False),
            command_token=token,
            operator_origin=None,
        )
        try:
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1)),
                    base_url="http://127.0.0.1:8100",
                ) as client,
            ):
                row = (
                    await client.get("/api/v1/spacecraft/AEGIS-SAT-001/alerts")
                ).json()[0]
                path = f"/api/v1/alerts/{row['id']}/acknowledge"
                assert (await client.post(path)).status_code == 401
                headers = {
                    "X-AEGIS-Command-Token": token,
                    "Origin": "http://foreign.test",
                }
                assert (await client.post(path, headers=headers)).status_code == 403
                headers.pop("Origin")
                assert (
                    await client.post(
                        path + "?command_id=" + str(uuid.uuid4()), headers=headers
                    )
                ).status_code == 422
                assert (await client.post(path, headers=headers)).status_code == 200
                detail = (await client.get(f"/api/v1/alerts/{row['id']}")).json()
                assert detail["status"] == "acknowledged" and detail["recovery"] is None
                assert detail["events"][0]["evidence"]["proves_recovery"] is False
                async with db.engine.connect() as connection:
                    assert (
                        len((await connection.execute(select(alert_events))).all()) == 2
                    )
        finally:
            await db.close()

    asyncio.run(scenario())
