"""Bounded real-HTTPS allocation investigation; isolated database, no production changes."""

import argparse
import asyncio
import gc
import json
import os
import secrets
import signal
import ssl
import subprocess
import sys
import tempfile
import tracemalloc
import uuid
from datetime import UTC, datetime, timedelta
from contextlib import AsyncExitStack
from pathlib import Path

import httpx
from websockets.asyncio.client import connect
from psycopg import sql
from sqlalchemy import create_engine, select, func

from aegis_ground.api import create_app
from aegis_ground.commands import CommandStore, transition, utc
from aegis_ground.protocol import Protocol
from aegis_ground.runtime import environment
from aegis_ground.security import SecurityStore
from aegis_ground.storage import Database, database_url, migrate
from aegis_ground.timing import elapsed_time
from check_pipeline import ROOT, free_port, stop


async def server(port, cert, key, trace):
    import uvicorn

    if trace:
        tracemalloc.start(1)
    app = create_app(
        os.environ["AEGIS_DATABASE_URL"], operator_origin=f"https://127.0.0.1:{port}"
    )

    def sample(collect=False):
        collected = gc.collect() if collect else None
        memory = tracemalloc.get_traced_memory() if trace else (None, None)
        cache = app.state.security.database.engine.sync_engine._compiled_cache
        row = {
            "event": "memory_sample",
            "raw_seconds": elapsed_time(),
            "forced_collection": collect,
            "objects_collected": collected,
            "rss_kib": int(
                next(
                    line.split()[1]
                    for line in Path("/proc/self/status").read_text().splitlines()
                    if line.startswith("VmRSS:")
                )
            ),
            "traced_live_bytes": memory[0],
            "traced_peak_bytes": memory[1],
            "tracer_metadata_bytes": tracemalloc.get_tracemalloc_memory()
            if trace
            else None,
            "gc_stats": gc.get_stats(),
            "gc_count": gc.get_count(),
            "gc_threshold": gc.get_threshold(),
            "compiled_cache_entries": len(cache) if cache is not None else None,
        }
        if trace:
            snapshot = tracemalloc.take_snapshot()
            row["largest_live_allocations"] = [
                {
                    "file": str(stat.traceback[0].filename),
                    "line": stat.traceback[0].lineno,
                    "bytes": stat.size,
                    "count": stat.count,
                }
                for stat in snapshot.statistics("lineno")[:20]
            ]
        print(json.dumps(row), flush=True)

    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGUSR1, sample)
    loop.add_signal_handler(signal.SIGUSR2, sample, True)
    await uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            ssl_certfile=str(cert),
            ssl_keyfile=str(key),
            access_log=False,
            log_level="error",
            limit_concurrency=32,
            timeout_keep_alive=5,
            h11_max_incomplete_event_size=16384,
            server_header=False,
            proxy_headers=False,
            ws_max_size=4096,
            ws_max_queue=1,
        )
    ).serve()


async def run(args):
    if args.output.exists():
        raise ValueError("output_already_exists")
    args.output.mkdir(parents=True)
    source = database_url(environment(ROOT / ".env")["AEGIS_DATABASE_URL"])
    name = "aegis_test_" + uuid.uuid4().hex
    target = source.set(database=name)
    admin = create_engine(
        source.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        hide_parameters=True,
        connect_args={"connect_timeout": 3},
    )
    database = Database(target)
    child = None
    created = False
    samples = []
    socket_counts = [0] * args.websocket_clients
    report = {"completed": False, "trace_enabled": args.trace, "samples": samples}
    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            )
        created = True
        migrate(target)
        payload = json.loads(
            subprocess.check_output(
                [str(args.binary), "--simulate", "--steps", "10"], text=True, timeout=10
            ).splitlines()[-1]
        )
        identity, boot = payload.pop("spacecraft_id"), str(uuid.uuid4())
        await database.begin_stream(identity, boot)
        await database.save(
            {
                "protocol_version": 1,
                "message_type": "telemetry",
                "source": "spacecraft",
                "spacecraft_id": identity,
                "boot_id": boot,
                "sequence": 2,
                "sent_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "payload": payload,
            }
        )
        # Explicit synthetic terminal-history fixture, never execution evidence.
        store = CommandStore(database, Protocol(ROOT / "protocols/schemas"))
        for _ in range(args.command_history):
            async with database.engine.connect() as connection:
                now = await connection.scalar(select(func.clock_timestamp()))
            row = await store.submit(
                identity,
                {
                    "command_id": str(uuid.uuid4()),
                    "target_boot_id": boot,
                    "expires_at": utc(now + timedelta(seconds=40)),
                    "name": "request_status",
                    "arguments": {},
                },
            )
            async with database.engine.begin() as connection:
                await transition(
                    connection, row, "timed_out", now, "memory_profile_fixture"
                )
        password = secrets.token_urlsafe(24)
        await SecurityStore(database).create_account(
            "profile", password, "administrator", bootstrap=True
        )
        port = free_port()
        origin = f"https://127.0.0.1:{port}"
        with tempfile.TemporaryDirectory(prefix="aegis-memory-") as folder:
            cert, key = Path(folder) / "cert.pem", Path(folder) / "key.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-days",
                    "1",
                    "-subj",
                    "/CN=localhost",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
            )
            key.chmod(0o600)
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                __file__,
                "--server",
                str(port),
                "--cert",
                str(cert),
                "--key",
                str(key),
                *(["--trace"] if args.trace else []),
                env=dict(
                    os.environ,
                    AEGIS_DATABASE_URL=target.render_as_string(hide_password=False),
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )

            async def mark(requests, collect=False):
                child.send_signal(signal.SIGUSR2 if collect else signal.SIGUSR1)
                line = await asyncio.wait_for(child.stdout.readline(), 20)
                if len(line) > 32768:
                    raise RuntimeError("memory_sample_bound")
                row = json.loads(line)
                row["requests_after_warmup"] = requests
                row["websocket_snapshots"] = sum(socket_counts)
                samples.append(row)
                print(
                    json.dumps(
                        {
                            key: row[key]
                            for key in (
                                "requests_after_warmup",
                                "rss_kib",
                                "traced_live_bytes",
                                "forced_collection",
                            )
                        }
                    ),
                    flush=True,
                )

            async with httpx.AsyncClient(
                base_url=origin,
                verify=False,
                trust_env=False,
                timeout=5,
                headers={"Origin": origin},
            ) as client:
                async with asyncio.timeout(25):
                    while True:
                        if child.returncode is not None:
                            raise RuntimeError("memory_server_exited")
                        try:
                            if (
                                await client.get("/api/v1/auth/session")
                            ).status_code == 401:
                                break
                        except httpx.TransportError:
                            pass
                        await asyncio.sleep(0.1)
                response = await client.post(
                    "/api/v1/auth/login",
                    json={"username": "profile", "password": password},
                )
                response.raise_for_status()

                async def read():
                    response = await client.get(f"/api/v1/spacecraft/{identity}/latest")
                    response.raise_for_status()
                    if (
                        response.json()["telemetry_sequence"]
                        != payload["telemetry_sequence"]
                    ):
                        raise RuntimeError("frozen_dataset_changed")

                for _ in range(100):
                    await read()
                async with AsyncExitStack() as stack:
                    context = ssl.create_default_context()
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                    sockets = [
                        await stack.enter_async_context(
                            connect(
                                f"wss://127.0.0.1:{port}/api/v1/live/{identity}",
                                origin=origin,
                                additional_headers={
                                    "Cookie": "; ".join(
                                        f"{key}={value}"
                                        for key, value in client.cookies.items()
                                    )
                                },
                                ssl=context,
                                max_size=262144,
                                max_queue=1,
                                open_timeout=10,
                                close_timeout=3,
                            )
                        )
                        for _ in socket_counts
                    ]
                    for socket in sockets:
                        first = json.loads(await asyncio.wait_for(socket.recv(), 10))
                        if (
                            first["latest"]["telemetry_sequence"]
                            != payload["telemetry_sequence"]
                        ):
                            raise RuntimeError("websocket_dataset_changed")
                    await mark(0, args.collect_baseline)

                    async def consume(index, socket):
                        for _ in range(args.websocket_snapshots):
                            value = json.loads(
                                await asyncio.wait_for(socket.recv(), 10)
                            )
                            if (
                                value["latest"]["telemetry_sequence"]
                                != payload["telemetry_sequence"]
                            ):
                                raise RuntimeError("websocket_dataset_changed")
                            socket_counts[index] += 1

                    consumers = [
                        asyncio.create_task(consume(index, socket))
                        for index, socket in enumerate(sockets)
                    ]
                    try:
                        for batch in range(args.requests // 500):
                            for _ in range(500):
                                await read()
                            await mark((batch + 1) * 500)
                        while any(not task.done() for task in consumers):
                            await asyncio.wait(
                                consumers, timeout=10, return_when=asyncio.ALL_COMPLETED
                            )
                            await mark(args.requests)
                        await asyncio.gather(*consumers)
                    finally:
                        for task in consumers:
                            task.cancel()
                        await asyncio.gather(*consumers, return_exceptions=True)
                await mark(args.requests, True)
                for _ in range(500):
                    await read()
                await mark(args.requests + 500, True)
                report.update(
                    completed=True,
                    dataset_readings=1,
                    authenticated_https_reads=100 + args.requests + 500,
                    websocket_clients=args.websocket_clients,
                    synthetic_terminal_commands=args.command_history,
                    authenticated_websocket_snapshots=sum(socket_counts),
                )
    finally:
        if child is not None:
            await stop(child)
        await database.close()
        if created:
            with admin.connect() as connection:
                connection.connection.driver_connection.execute(
                    sql.SQL("DROP DATABASE {}").format(sql.Identifier(name))
                )
        admin.dispose()
        report["cleanup_complete"] = child is None or child.returncode is not None
        (args.output / "report.json").write_text(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=int)
    parser.add_argument("--cert", type=Path)
    parser.add_argument("--key", type=Path)
    parser.add_argument("--trace", action="store_true")
    parser.add_argument(
        "--collect-baseline",
        action="store_true",
        help="Explicit comparison only; default preserves production GC startup state",
    )
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--requests", type=int, default=5000)
    parser.add_argument("--command-history", type=int, choices=(0, 20), default=0)
    parser.add_argument("--websocket-clients", type=int, choices=(0, 1, 4), default=0)
    parser.add_argument(
        "--websocket-snapshots", type=int, choices=range(1, 201), default=120
    )
    args = parser.parse_args()
    if args.server:
        asyncio.run(server(args.server, args.cert, args.key, args.trace))
    else:
        if (
            args.output is None
            or args.binary is None
            or not 500 <= args.requests <= 10000
            or args.requests % 500
        ):
            parser.error(
                "provide output, binary, and 500..10000 requests in batches of 500"
            )

        async def bounded():
            async with asyncio.timeout(900):
                await run(args)

        asyncio.run(bounded())


if __name__ == "__main__":
    main()
