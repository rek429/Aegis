"""Independent collector process with bounded structured diagnostic logging."""

import asyncio
import json
import queue
import signal
import sys
import threading
from collections.abc import Mapping
from pathlib import Path

from aegis_ground.collector import Collector, MemorySink, Sink
from aegis_ground.command_api import enabled
from aegis_ground.commands import CommandStore
from aegis_ground.config import Settings
from aegis_ground.health import HealthStore
from aegis_ground.health_rules import HealthConfig
from aegis_ground.protocol import Message, Protocol, strict_json
from aegis_ground.storage import Database


class StructuredLog:
    def __init__(self) -> None:
        self.queue: queue.Queue[str | None] = queue.Queue(maxsize=128)
        self.dropped = 0
        self.thread = threading.Thread(target=self._write, daemon=True)
        self.thread.start()

    def emit(self, event: Message) -> None:
        try:
            self.queue.put_nowait(json.dumps(event, separators=(",", ":")))
        except queue.Full:
            self.dropped += 1

    def _write(self) -> None:
        while (line := self.queue.get()) is not None:
            try:
                sys.stderr.write(line + "\n")
                sys.stderr.flush()
            except (OSError, ValueError):
                return

    def close(self) -> None:
        if self.queue.full():
            try:
                self.queue.get_nowait()
            except queue.Empty:
                pass
        self.queue.put_nowait(None)
        # A stalled diagnostic consumer cannot indefinitely block shutdown.
        self.thread.join(timeout=1)


async def run_collector(
    values: Mapping[str, str],
    schema_dir: Path,
    health_config: HealthConfig | None = None,
    credentials_file: Path | None = None,
) -> None:
    settings = Settings.from_environment(values)
    controls = enabled(values)
    if controls and not values.get("AEGIS_DATABASE_URL"):
        raise ValueError("commands_require_durable_database")
    token = values.get("AEGIS_SPACECRAFT_TOKEN", "")
    identity = values.get("AEGIS_SPACECRAFT_ID", "AEGIS-SAT-001")
    credentials = {identity: token}
    if credentials_file is not None:
        with credentials_file.open("rb") as file:
            credentials = strict_json(file.read(16385))
        if not 1 <= len(credentials) <= 16 or not all(
            isinstance(value, str) for value in credentials.values()
        ):
            raise ValueError("invalid_spacecraft_credentials")
    collector = Collector(Protocol(schema_dir), credentials, MemorySink())
    database = (
        Database(values["AEGIS_DATABASE_URL"], health_config)
        if values.get("AEGIS_DATABASE_URL")
        else None
    )
    if database is not None:
        try:
            if not await database.ready():
                raise ValueError("schema_not_ready")
        except BaseException:
            await database.close()
            raise
    sink: Sink = database if database is not None else MemorySink()
    collector.sink = sink
    if database is not None:
        collector.health_store = HealthStore(database)
        from aegis_ground.fleet import FleetStore

        collector.authenticator = FleetStore(database).authenticate
    if controls:
        assert database is not None
        collector.command_store = CommandStore(database, collector.protocol)
    log = StructuredLog()
    collector.emit = lambda event: log.emit(
        {**event, "storage": "postgres" if database else "memory"}
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(name, stop.set)
        except NotImplementedError:
            pass  # Windows Ctrl-C is handled by asyncio.Runner.
    try:
        await collector.start(settings.bind_host, settings.telemetry_port)
        await stop.wait()
    finally:
        await collector.close()
        if database is not None:
            await database.close()
        log.emit(
            {
                "event": "collector_stopped",
                "metrics": dict(collector.metrics),
                "storage_metrics": dict(database.metrics) if database else {},
                "diagnostic_drops": log.dropped,
            }
        )
        log.close()
