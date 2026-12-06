"""Supervise one local WSL session for the Windows launcher; never install or reset."""

import argparse
import asyncio
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from aegis_ground.config import Settings
from aegis_ground.runtime import environment

ROOT = Path(__file__).resolve().parents[1]
LOG_LIMIT = 5 * 1024 * 1024


class AccountRequired(RuntimeError):
    """An interactive first-run account is needed, not an automatic default."""


class Watchdog:
    def __init__(self, heartbeat):
        self.path = heartbeat
        self.stamp = heartbeat.stat().st_mtime_ns
        self.changed = time.monotonic()

    def check(self):
        stamp = self.path.stat().st_mtime_ns
        now = time.monotonic()
        if stamp != self.stamp:
            self.stamp, self.changed = stamp, now
        if now - self.changed > 15:
            raise RuntimeError("Launcher closed; stopping owned services.")


@contextmanager
def session_lock(path):
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("AEGIS is already open for this checkout.") from exc
        yield


def available(host, port):
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError as exc:
            raise RuntimeError(
                f"Port {port} is already in use. Stop the existing service first."
            ) from exc


def preflight(binary):
    for path in (
        binary,
        ROOT / ".env.commands",
        ROOT / ".local/tls/cert.pem",
        ROOT / ".local/tls/key.pem",
        ROOT / "dashboard/dist/index.html",
    ):
        if not path.is_file():
            raise RuntimeError(f"Missing {path.name}; complete README setup first.")
    if not os.access(binary, os.X_OK):
        raise RuntimeError("Simulator is not executable. Build it inside WSL first.")
    values = environment(ROOT / ".env.commands", {})
    if not values.get("AEGIS_DATABASE_URL") or not values.get("AEGIS_SPACECRAFT_TOKEN"):
        raise RuntimeError("Database and spacecraft credentials are required.")
    settings = Settings.from_environment(values)
    if not re.fullmatch(
        r"[A-Za-z0-9_-]{1,32}", values.get("AEGIS_SPACECRAFT_ID", "AEGIS-SAT-001")
    ):
        raise RuntimeError("Invalid spacecraft identity in .env.commands.")
    # Compose and the ground station must refer to the same configured database.
    base = environment(ROOT / ".env", {})
    if base.get("AEGIS_DATABASE_URL") != values["AEGIS_DATABASE_URL"]:
        raise RuntimeError("Database configuration differs between .env profiles.")
    for port in (settings.api_port, settings.telemetry_port):
        available(settings.bind_host, port)
    # Verify the certificate/key pair before starting any child process.
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(ROOT / ".local/tls/cert.pem", ROOT / ".local/tls/key.pem")
    return values, settings


async def database_state(values):
    from sqlalchemy import func, select
    from sqlalchemy.exc import ProgrammingError

    from aegis_ground.security_schema import operators
    from aegis_ground.storage import Database

    database = Database(values["AEGIS_DATABASE_URL"])
    try:
        async with asyncio.timeout(5):
            if not await database.ready():
                raise RuntimeError("Run the README database migration first.")
            async with database.engine.connect() as connection:
                count = await connection.scalar(
                    select(func.count())
                    .select_from(operators)
                    .where(operators.c.enabled)
                )
            if not count:
                async with database.engine.connect() as connection:
                    existing = await connection.scalar(
                        select(func.count()).select_from(operators)
                    )
                if existing:
                    raise RuntimeError(
                        "All accounts are disabled; use administrator recovery."
                    )
                raise AccountRequired(
                    "Create your administrator account using the README."
                )
            latest = await database.latest(
                values.get("AEGIS_SPACECRAFT_ID", "AEGIS-SAT-001")
            )
            return str(latest["boot_id"]) if latest else None
    except ProgrammingError as exc:
        raise RuntimeError("Run the README database migration first.") from exc
    finally:
        await database.close()


def stop_children(children):
    # Signal all groups together, then bound the entire grace period to 8 seconds.
    for child in children:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 8
    for child in children:
        try:
            child.wait(timeout=max(0.01, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait(timeout=2)
    # A wrapper can exit before its simulator. Its process group still belongs
    # to this session, even after the group's leader has been reaped.
    for child in children:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def supervise(binary, run):
    children = []
    logs = []
    watchdog = Watchdog(run / "heartbeat")
    values, settings = preflight(binary)
    previous_boot = asyncio.run(database_state(values))
    host = (
        f"[{settings.bind_host}]" if ":" in settings.bind_host else settings.bind_host
    )
    url = f"https://{host}:{settings.api_port}"
    context = ssl.create_default_context(cafile=str(ROOT / ".local/tls/cert.pem"))
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
    )
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("AEGIS_")}

    def start(name, command):
        path = run / f"{name}.log"
        log = path.open("wb")
        logs.append((path, log))
        children.append(
            subprocess.Popen(
                command,
                cwd=ROOT,
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        )

    def check():
        if (run / "stop").exists():
            return False
        watchdog.check()
        if any(child.poll() is not None for child in children):
            raise RuntimeError("A service exited; see this session's logs.")
        if any(path.stat().st_size >= LOG_LIMIT for path, _ in logs):
            raise RuntimeError("Session log reached 5 MiB; restart to continue.")
        return True

    def wait_for(predicate, description):
        deadline = time.monotonic() + 60
        while check():
            if predicate():
                return True
            if time.monotonic() > deadline:
                raise RuntimeError(f"Timed out waiting for {description}.")
            time.sleep(0.5)
        return False

    def collector_ready():
        try:
            with socket.create_connection(
                (settings.bind_host, settings.telemetry_port), timeout=0.5
            ):
                return True
        except OSError:
            return False

    def api_ready():
        try:
            with opener.open(url + "/api/v1/health/live", timeout=1) as response:
                return response.status == 200
        except (OSError, ValueError):
            return False

    def telemetry_ready():
        return asyncio.run(database_state(values)) not in (None, previous_boot)

    try:
        common = [sys.executable, "-m", "aegis_ground"]
        profile = ["--env-file", ".env.commands"]
        start("collector", common + ["--collect"] + profile)
        if not wait_for(collector_ready, "the collector"):
            return
        start(
            "api",
            common
            + ["--api"]
            + profile
            + [
                "--dashboard-dir",
                "dashboard/dist",
                "--tls-cert",
                ".local/tls/cert.pem",
                "--tls-key",
                ".local/tls/key.pem",
            ],
        )
        if not wait_for(api_ready, "HTTPS (check certificate validity and hostname)"):
            return
        start(
            "fleet",
            [
                sys.executable,
                "-m",
                "aegis_ground.fleet_worker",
                *profile,
                "--binary",
                str(binary),
                "--output",
                str(run / "fleet"),
            ],
        )
        command = [
            sys.executable,
            "scripts/run_simulator.py",
            "--binary",
            str(binary),
            *profile,
            "--",
            "--telemetry-hz",
            "5",
        ]
        simulation_config = run / "simulator.conf"
        simulation_config.write_text(
            "spacecraft_id="
            + values.get("AEGIS_SPACECRAFT_ID", "AEGIS-SAT-001")
            + "\n",
            encoding="utf-8",
        )
        command += ["--config", str(simulation_config)]
        if values.get("AEGIS_ENABLE_COMMANDS") == "1":
            command.append("--enable-commands")
        start("simulator", command)
        if not wait_for(telemetry_ready, "new simulator telemetry in PostgreSQL"):
            return
        temporary = run / "ready.tmp"
        temporary.write_text(json.dumps({"url": url}), encoding="utf-8")
        temporary.replace(run / "ready.json")
        print("Services ready; new simulator telemetry is stored.", flush=True)
        while check():
            time.sleep(0.5)
    finally:
        stop_children(children)
        for _, log in logs:
            log.close()
        (run / "ready.json").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--check-database", action="store_true")
    args = parser.parse_args()
    os.chdir(ROOT)
    binary = args.binary.resolve()

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    try:
        with session_lock(ROOT / ".local/launcher/session.lock"):
            if args.check_database:
                values, _ = preflight(binary)
                asyncio.run(database_state(values))
                print("Database and login account checked.")
            elif args.check:
                preflight(binary)
                print("WSL prerequisites checked.")
            else:
                if args.run_dir is None:
                    parser.error("--run-dir is required")
                run = args.run_dir.resolve(strict=True)
                run.relative_to(ROOT / ".local/launcher")
                supervise(binary, run)
    except KeyboardInterrupt:
        return 0
    except AccountRequired as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 3
    except Exception as exc:
        # Do not print database exceptions: connection URLs may contain credentials.
        message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        print(f"AEGIS startup failed: {message}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
