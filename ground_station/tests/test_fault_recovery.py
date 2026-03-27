"""Real simulator boots and PostgreSQL transport interruptions with durable alerts."""

import asyncio
import os
import secrets
from pathlib import Path

import pytest
from test_health import sample

from aegis_ground.collector import Collector
from aegis_ground.health import HealthStore
from aegis_ground.protocol import Protocol
from aegis_ground.storage import Database

ROOT = Path(__file__).resolve().parents[2]


def test_generation_failure_has_bounded_finite_run_and_explicit_loss_count(tmp_path):
    import json

    binary = os.environ.get("AEGIS_SIMULATOR_BINARY")
    if not binary:
        pytest.skip("Set Linux simulator binary")
    fault = tmp_path / "generation.faults"
    fault.write_text("telemetry_generation 0 10000000 1\n")

    async def scenario():
        secret = secrets.token_hex(32)
        collector = Collector(
            Protocol(ROOT / "protocols/schemas"), {"AEGIS-SAT-001": secret}
        )
        port = await collector.start(port=0)
        child = None
        try:
            child = await asyncio.create_subprocess_exec(
                binary,
                "--stream",
                "--port",
                str(port),
                "--telemetry-hz",
                "10",
                "--samples",
                "2",
                "--faults",
                str(fault),
                cwd=ROOT,
                env={
                    "AEGIS_SPACECRAFT_TOKEN": secret,
                    "PATH": os.environ.get("PATH", ""),
                },
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, raw = await asyncio.wait_for(child.communicate(), 12)
            assert child.returncode == 0
            completion = next(
                event
                for line in raw.splitlines()
                if (event := json.loads(line))["event"] == "stream_complete"
            )
            assert completion["generated"] == completion["generation_suppressed"] == 2
            assert completion["frames_sent"] == completion["dropped_telemetry"] == 0
        finally:
            if child is not None and child.returncode is None:
                child.kill()
                await child.wait()
            await collector.close()

    asyncio.run(scenario())


def test_depletion_replay_resolves_only_after_energy_recovers(isolated_database):
    import json
    import subprocess
    import uuid

    binary = os.environ.get("AEGIS_SIMULATOR_BINARY")
    if not binary:
        pytest.skip("Set Linux simulator binary")
    result = subprocess.run(
        [
            binary,
            "--simulate",
            "--config",
            "simulator/scenarios/depletion.conf",
            "--faults",
            "simulator/scenarios/depletion.faults",
            "--steps",
            "400",
        ],
        cwd=ROOT,
        capture_output=True,
        timeout=15,
        check=True,
    )
    readings = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(readings) == 200

    async def scenario():
        db = Database(isolated_database)
        store = HealthStore(db)
        boot = str(uuid.uuid4())
        protocol = Protocol(ROOT / "protocols/schemas")
        try:
            await db.begin_stream("AEGIS-SAT-001", boot)
            for reading in readings:
                identity = reading.pop("spacecraft_id")
                message = sample(boot, reading["telemetry_sequence"])
                message.update(spacecraft_id=identity, payload=reading)
                protocol.encode(message)
                await db.save(message)
                if reading["simulation_time_us"] == 20_000_000:
                    low = next(
                        row
                        for row in await store.list(identity)
                        if row["fault_type"] == "low_battery"
                    )
                    assert low["status"] == "active" and low["severity"] == "critical"
                    assert reading["battery_percent"] < 10
            low = next(
                row
                for row in await store.list("AEGIS-SAT-001")
                if row["fault_type"] == "low_battery"
            )
            assert low["status"] == "resolved"
            assert low["recovery"]["measurement"]["battery_percent"] >= 25
            assert low["recovery"]["simulation_time_us"] > 22_000_000
        finally:
            await db.close()

    asyncio.run(scenario())


def test_real_simulator_restart_keeps_alert_until_new_boot_recovery(
    isolated_database, tmp_path
):
    binary = os.environ.get("AEGIS_SIMULATOR_BINARY")
    if not binary:
        pytest.skip("Set Linux simulator binary")
    faults = tmp_path / "persistent.faults"
    faults.write_text("solar_failure 0 60000000 1\n")

    async def scenario():
        db = Database(isolated_database)
        store = HealthStore(db)
        secret = secrets.token_hex(32)
        collector = Collector(
            Protocol(ROOT / "protocols/schemas"), {"AEGIS-SAT-001": secret}, db
        )
        port = await collector.start(port=0)
        children = []

        async def spawn(extra):
            process = await asyncio.create_subprocess_exec(
                binary,
                "--stream",
                "--port",
                str(port),
                "--telemetry-hz",
                "10",
                *extra,
                cwd=ROOT,
                env={
                    key: value
                    for key, value in dict(
                        os.environ, AEGIS_SPACECRAFT_TOKEN=secret
                    ).items()
                    if not key.startswith("AEGIS_") or key == "AEGIS_SPACECRAFT_TOKEN"
                },
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            children.append(process)
            return process

        try:
            first = await spawn(["--faults", str(faults)])
            async with asyncio.timeout(12):
                while not (rows := await store.list("AEGIS-SAT-001")):
                    await asyncio.sleep(0.05)
            old = rows[0]
            assert (
                old["fault_type"] == "solar_malfunction" and old["status"] == "active"
            )
            first.kill()
            await first.wait()
            assert (await store.get(old["id"]))["status"] == "active"
            # The healthy profile explicitly reports subsystem recovery.
            healthy = tmp_path / "healthy.faults"
            healthy.write_text("solar_failure 60000000 1000000 1\n")
            await spawn(["--faults", str(healthy)])
            async with asyncio.timeout(12):
                while (recovered := await store.get(old["id"]))["status"] != "resolved":
                    await asyncio.sleep(0.05)
            assert recovered["recovery"]["boot_id"] != str(old["boot_id"])
            assert recovered["recovery"]["measurement"] == {"healthy": True}
        finally:
            for process in children:
                if process.returncode is None:
                    process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), 3)
                    except TimeoutError:
                        process.kill()
                        await process.wait()
            await collector.close()
            await db.close()

    asyncio.run(scenario())


def test_real_database_outage_cannot_record_false_recovery(
    isolated_database, monkeypatch
):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from check_recovery_pipeline import DatabaseProxy

    async def scenario():
        import uuid

        from sqlalchemy.exc import SQLAlchemyError

        proxy = DatabaseProxy(isolated_database.host, isolated_database.port or 5432)
        port = await proxy.start()
        db = Database(isolated_database.set(host="127.0.0.1", port=port))
        observer = Database(isolated_database)
        boot = str(uuid.uuid4())
        try:
            await db.begin_stream("AEGIS-SAT-001", boot)
            await db.save(sample(boot, 1, temperature_c=80))
            alert = (await HealthStore(observer).list("AEGIS-SAT-001"))[0]
            proxy.disconnect()
            with pytest.raises((SQLAlchemyError, TimeoutError, OSError)):
                await db.save(sample(boot, 2))
            assert (await HealthStore(observer).get(alert["id"]))["status"] == "active"
            proxy.enabled = True
            await db.save(sample(boot, 2))
            assert (await HealthStore(observer).get(alert["id"]))[
                "status"
            ] == "resolved"
            assert db.metrics["retries"] > 0
        finally:
            await db.close()
            await observer.close()
            await proxy.close()

    asyncio.run(scenario())
