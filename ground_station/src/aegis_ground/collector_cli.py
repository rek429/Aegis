"""Independent collector process with bounded structured diagnostic logging."""

import asyncio
import json
import logging
import logging.handlers
import queue
import signal
import sys
from collections.abc import Mapping
from pathlib import Path

from aegis_ground.collector import Collector, MemorySink, Sink
from aegis_ground.config import Settings
from aegis_ground.protocol import Protocol


class BoundedLogHandler(logging.handlers.QueueHandler):
    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            pass  # Diagnostic loss must not block telemetry ingestion.


async def run_collector(values: Mapping[str, str], schema_dir: Path) -> None:
    settings = Settings.from_environment(values)
    token = values.get("AEGIS_SPACECRAFT_TOKEN", "")
    identity = values.get("AEGIS_SPACECRAFT_ID", "AEGIS-SAT-001")
    sink: Sink = MemorySink()
    collector = Collector(Protocol(schema_dir), {identity: token}, sink)
    log_queue: queue.Queue[logging.LogRecord] = queue.Queue(maxsize=128)
    logger = logging.getLogger("aegis.collector")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = BoundedLogHandler(log_queue)
    logger.addHandler(handler)
    output = logging.StreamHandler(sys.stderr)
    output.setFormatter(logging.Formatter("%(message)s"))
    listener = logging.handlers.QueueListener(log_queue, output)
    listener.start()
    collector.emit = lambda event: logger.info(json.dumps(event, separators=(",", ":")))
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
        logger.info(
            json.dumps(
                {"event": "collector_stopped", "metrics": dict(collector.metrics)}
            )
        )
        logger.removeHandler(handler)
        # QueueListener's sentinel is nonblocking; make room if diagnostics saturated.
        if log_queue.full():
            try:
                log_queue.get_nowait()
            except queue.Empty:
                pass
        listener.stop()
