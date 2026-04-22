"""Isolated real-process restart and PostgreSQL connection-outage experiment."""

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
from psycopg import sql
from sqlalchemy import create_engine, select

from aegis_ground.protocol import Protocol, frame
from aegis_ground.runtime import environment
from aegis_ground.storage import Database, database_url, migrate, telemetry
from check_pipeline import ROOT, free_port, stop


class DatabaseProxy:
    """Bounded local fault injector; closes only experiment-owned DB connections."""

    def __init__(self, host: str, port: int) -> None:
        self.host, self.port = host, port
        self.enabled = True
        self.writers: set[asyncio.StreamWriter] = set()
        self.tasks: set[asyncio.Task] = set()
        self.server: asyncio.Server | None = None

    async def start(self) -> int:
        self.server = await asyncio.start_server(
            self.accept, "127.0.0.1", 0, limit=16384, backlog=16
        )
        return self.server.sockets[0].getsockname()[1]

    def accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if not self.enabled or len(self.tasks) >= 8:
            writer.close()
            return
        task = asyncio.create_task(self.forward(reader, writer))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def forward(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        remote_writer = None
        self.writers.add(writer)
        try:
            remote_reader, remote_writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port, limit=16384), 3
            )
            self.writers.add(remote_writer)

            async def pump(source, target):
                while data := await source.read(8192):
                    target.write(data)
                    await asyncio.wait_for(target.drain(), 3)
                target.close()

            await asyncio.gather(
                pump(reader, remote_writer), pump(remote_reader, writer)
            )
        except (ConnectionError, OSError, TimeoutError):
            pass
        finally:
            for item in (writer, remote_writer):
                if item is not None:
                    item.close()
                    self.writers.discard(item)

    def disconnect(self) -> None:
        self.enabled = False
        for writer in list(self.writers):
            writer.close()

    async def close(self) -> None:
        self.disconnect()
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


async def experiment(binary: Path, env_file: Path) -> dict:
    values = environment(env_file)
    source = database_url(values["AEGIS_DATABASE_URL"])
    name = "aegis_test_" + uuid.uuid4().hex
    target = source.set(database=name)
    admin = create_engine(
        source.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        hide_parameters=True,
        connect_args={"connect_timeout": 3},
    )
    proxy = DatabaseProxy(source.host, source.port or 5432)
    db = Database(target)
    processes: list[asyncio.subprocess.Process] = []
    readers: list[asyncio.Task] = []
    events: list[dict] = []
    summaries: list[dict] = []
    ready = asyncio.Event()
    port, api_port = free_port(), free_port()
    while port == api_port:
        api_port = free_port()
    created = False
    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            )
        created = True
        migrate(target)
        proxy_port = await proxy.start()
        child_env = dict(os.environ, **values)
        child_env.update(
            AEGIS_DATABASE_URL=target.set(
                host="127.0.0.1", port=proxy_port
            ).render_as_string(hide_password=False),
            AEGIS_TELEMETRY_PORT=str(port),
            AEGIS_API_PORT=str(api_port),
        )

        async def spawn(*args: str):
            process = await asyncio.create_subprocess_exec(
                *args,
                cwd=ROOT,
                env=child_env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            processes.append(process)

            async def drain():
                async for line in process.stderr:
                    if len(line) > 4096:
                        raise RuntimeError("diagnostic_bound")
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get("event") == "collector_ready":
                        ready.set()
                    if event.get("event") in ("collector_stopped", "stream_complete"):
                        summaries.append(event)
                    if len(events) < 2048:
                        events.append(event)

            readers.append(asyncio.create_task(drain()))
            return process

        async def collector():
            ready.clear()
            result = await spawn(sys.executable, "-m", "aegis_ground", "--collect")
            await asyncio.wait_for(ready.wait(), 30)
            return result

        async def wait_sequence(sequence):
            async with asyncio.timeout(15):
                while True:
                    current = await db.latest("AEGIS-SAT-001")
                    if current and current["telemetry_sequence"] >= sequence:
                        return current
                    await asyncio.sleep(0.05)

        col = await collector()
        api = await spawn(
            sys.executable, "-m", "aegis_ground", "--api", "--test-read-api"
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{api_port}", timeout=5, trust_env=False
        ) as http:

            async def api_ready():
                async with asyncio.timeout(30):
                    while True:
                        try:
                            if (
                                await http.get("/api/v1/health/ready")
                            ).status_code == 200:
                                return
                        except httpx.TransportError:
                            pass
                        await asyncio.sleep(0.05)

            await api_ready()
            sender = await spawn(
                str(binary),
                "--stream",
                "--port",
                str(port),
                "--samples",
                "320",
                "--telemetry-hz",
                "10",
                "--queue-capacity",
                "2",
            )
            first = await wait_sequence(10)
            first_boot = str(first["boot_id"])
            await stop(api)
            await spawn(
                sys.executable, "-m", "aegis_ground", "--api", "--test-read-api"
            )
            await api_ready()
            if (await http.get("/api/v1/spacecraft/AEGIS-SAT-001/latest")).json()[
                "telemetry_sequence"
            ] < 10:
                raise RuntimeError("api_restart_regressed_data")
            await wait_sequence(20)
            before_crash = (await db.latest("AEGIS-SAT-001"))["telemetry_sequence"]
            col.kill()  # Exercise stale ownership evidence and cold durable checkpoint.
            await col.wait()
            await collector()
            after_restart = await wait_sequence(before_crash + 5)
            if str(after_restart["boot_id"]) != first_boot:
                raise RuntimeError("collector_restart_changed_spacecraft_boot")
            before_outage = after_restart["telemetry_sequence"]
            offline_start = time.monotonic()
            proxy.disconnect()
            unavailable = await http.get("/api/v1/health/ready")
            if unavailable.status_code != 503 or "password" in unavailable.text.lower():
                raise RuntimeError("outage_health_not_sanitized")
            if (await http.get("/api/v1/health/live")).status_code != 200:
                raise RuntimeError("liveness_requires_database")
            await asyncio.sleep(max(0, 18 - (time.monotonic() - offline_start)))
            offline_seconds = time.monotonic() - offline_start
            proxy.enabled = True
            recovered_at = datetime.now(UTC)
            recovery_start = time.monotonic()
            async with asyncio.timeout(15):
                while True:
                    fresh = await db.latest("AEGIS-SAT-001")
                    if (
                        fresh
                        and fresh["sent_at"] >= recovered_at
                        and fresh["telemetry_sequence"] > before_outage
                    ):
                        break
                    await asyncio.sleep(0.05)
            recovery_seconds = time.monotonic() - recovery_start
            await api_ready()
            await asyncio.wait_for(sender.wait(), 20)
            if sender.returncode:
                raise RuntimeError("sender_failed_recovery")
            await wait_sequence(320)
            async with db.engine.connect() as connection:
                old_rows = [
                    dict(row)
                    for row in (
                        await connection.execute(
                            select(telemetry).order_by(telemetry.c.telemetry_sequence)
                        )
                    ).mappings()
                ]
            sequences = [row["telemetry_sequence"] for row in old_rows]
            if len(set(sequences)) != len(sequences) or sequences[-1] != 320:
                raise RuntimeError("outage_store_inconsistent")
            second = await spawn(
                str(binary),
                "--stream",
                "--port",
                str(port),
                "--samples",
                "10",
                "--telemetry-hz",
                "10",
            )
            await asyncio.wait_for(second.wait(), 15)
            async with asyncio.timeout(10):
                while True:
                    newest = await db.latest("AEGIS-SAT-001")
                    if (
                        newest
                        and str(newest["boot_id"]) != first_boot
                        and newest["telemetry_sequence"] == 10
                    ):
                        break
                    await asyncio.sleep(0.05)
            # Replay a real model payload under a fresh wire sequence, then send
            # older telemetry. Neither may add a row or replace latest state.
            async with asyncio.timeout(5):
                while (await db.spacecraft("AEGIS-SAT-001"))[0]["connected"]:
                    await asyncio.sleep(0.05)
            protocol = Protocol(ROOT / "protocols/schemas")
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            fixture = json.loads(
                (ROOT / "protocols/fixtures/valid-messages.json").read_text()
            )[0]
            fixture.update(
                boot_id=str(newest["boot_id"]),
                sequence=1000,
                sent_at=datetime.now(UTC)
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z"),
            )
            fixture["payload"]["token"] = values["AEGIS_SPACECRAFT_TOKEN"]
            writer.write(frame(protocol.encode(fixture)))
            await writer.drain()
            from aegis_ground.protocol import read_frame

            await read_frame(reader, asyncio.get_running_loop().time() + 5)
            packet = {
                **fixture,
                "message_type": "telemetry",
                "sequence": 1001,
                "payload": newest["payload"],
            }
            writer.write(frame(protocol.encode(packet)))
            await writer.drain()
            packet["sequence"] = 999  # Decreasing wire sequence, not a telemetry gap.
            packet["payload"] = dict(
                newest["payload"], telemetry_sequence=9, simulation_time_us=900000
            )
            writer.write(frame(protocol.encode(packet)))
            await writer.drain()
            await asyncio.wait_for(reader.read(), 7)
            writer.close()
            await writer.wait_closed()
            if (await db.latest("AEGIS-SAT-001"))["telemetry_sequence"] != 10:
                raise RuntimeError("replay_regressed_latest")
            all_rows = await db.history("AEGIS-SAT-001", 500)
            if len(all_rows) != len(old_rows) + 10:
                raise RuntimeError("duplicate_added_rows_or_restart_lost_records")
            preserved = {row["id"]: row for row in all_rows}
            for previous in old_rows:
                if preserved[previous["id"]]["payload"] != previous["payload"]:
                    raise RuntimeError("restart_changed_existing_payload")
            for boot, count in ((first_boot, 320), (str(newest["boot_id"]), 10)):
                replay = await asyncio.create_subprocess_exec(
                    str(binary),
                    "--simulate",
                    "--steps",
                    str(count),
                    "--telemetry-hz",
                    "10",
                    cwd=ROOT,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                processes.append(replay)
                raw, _ = await asyncio.wait_for(replay.communicate(), 5)
                expected = [json.loads(line) for line in raw.splitlines()]
                if replay.returncode or len(expected) != count:
                    raise RuntimeError("recovery_model_replay_failed")
                for row in all_rows:
                    if str(row["boot_id"]) == boot:
                        reference = expected[row["telemetry_sequence"] - 1].copy()
                        del reference["spacecraft_id"]
                        if row["payload"] != reference:
                            raise RuntimeError("recovery_payload_differs_from_model")
        for process in reversed(processes):
            await stop(process)
        await asyncio.gather(*readers)
        senders = [event for event in summaries if event["event"] == "stream_complete"]
        if (
            len(senders) != 2
            or senders[0]["queue_high_water"] > 2
            or not senders[0]["dropped_telemetry"]
        ):
            raise RuntimeError("bounded_outage_overflow_not_demonstrated")
        return {
            "outage_seconds": offline_seconds,
            "fresh_durable_recovery_seconds": recovery_seconds,
            "generated": sum(event["generated"] for event in senders),
            "transmitted_local_socket": sum(event["frames_sent"] for event in senders),
            "persisted": len(all_rows),
            "missing_generated_ids": 330 - len(all_rows),
            "first_boot_missing_sequences": sorted(set(range(1, 321)) - set(sequences)),
            "sender_summaries": senders,
            "collector_summaries": [
                event for event in summaries if event["event"] == "collector_stopped"
            ],
            "observed_validated_saved_events": sum(
                event.get("event") == "telemetry_received" for event in events
            ),
            "observed_storage_rejections": sum(
                event.get("reason") == "storage_unavailable" for event in events
            ),
            "crashed_collector_final_counters": "unobservable; killed process has no final summary",
            "injected_replay_telemetry_frames": 2,
            "model_payloads_verified": len(all_rows),
            "api_restart": "preserved records",
            "collector_restart": "preserved boot and durable records",
            "sequence_before_collector_crash": before_crash,
            "sequence_observed_after_collector_restart": after_restart[
                "telemetry_sequence"
            ],
            "simulator_restart": "new boot; previous history preserved",
            "duplicate_and_out_of_order": "rejected without added rows or latest regression",
            "fault_scope": "only experiment-owned PostgreSQL TCP connections via bounded local proxy; server and development database untouched",
        }
    finally:
        for process in reversed(processes):
            await stop(process)
        await asyncio.gather(*readers, return_exceptions=True)
        await db.close()
        await proxy.close()
        if created:
            with admin.connect() as connection:
                connection.connection.driver_connection.execute(
                    sql.SQL("DROP DATABASE {}").format(sql.Identifier(name))
                )
        admin.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output_already_exists")
    result = asyncio.run(
        asyncio.wait_for(
            experiment(args.binary.resolve(strict=True), args.env_file), 120
        )
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2)
    print(
        json.dumps(
            {
                key: result[key]
                for key in (
                    "generated",
                    "persisted",
                    "missing_generated_ids",
                    "outage_seconds",
                    "fresh_durable_recovery_seconds",
                )
            }
        )
    )


if __name__ == "__main__":
    main()
