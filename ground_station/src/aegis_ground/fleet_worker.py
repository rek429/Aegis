"""Launcher-owned, bounded local simulator processes; no shell or hardware uplink."""

import argparse
import asyncio
import os
import signal
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from aegis_ground.config import Settings
from aegis_ground.fleet import MAX_PROFILES, simulator_token
from aegis_ground.fleet_schema import controller, profiles
from aegis_ground.runtime import environment
from aegis_ground.storage import Database

LOG_LIMIT = 5 * 1024 * 1024


def simulation_config(profile: dict[str, Any]) -> str:
    model = profile["simulation"]
    return (
        f"spacecraft_id={profile['id']}\n"
        f"battery.initial_percent={model['battery_percent']}\n"
        f"thermal.initial_k={model['temperature_c'] + 273.15}\n"
        f"orbit.altitude_km={model['altitude_km']}\n"
        f"mode={model['mode']}\n"
        "telemetry_hz=5\n"
    )


@dataclass
class Running:
    process: subprocess.Popen[bytes]
    log: BinaryIO
    path: Path


class FleetWorker:
    def __init__(
        self,
        database: Database,
        values: dict[str, str],
        binary: Path,
        root: Path,
        output: Path,
    ) -> None:
        self.database, self.values = database, values
        self.binary, self.root, self.output = binary, root, output
        self.owner = str(uuid.uuid4())
        self.running: dict[str, Running] = {}

    async def stop(self, identity: str) -> None:
        child = self.running.pop(identity, None)
        if child is None:
            return
        try:
            if child.process.poll() is None:
                child.process.terminate()
            try:
                await asyncio.to_thread(child.process.wait, timeout=3)
            except subprocess.TimeoutExpired:
                child.process.kill()
                await asyncio.to_thread(child.process.wait, timeout=2)
        finally:
            child.log.close()

    def start(self, profile: dict[str, Any]) -> None:
        identity = profile["id"]
        if identity in self.running or len(self.running) >= MAX_PROFILES:
            raise RuntimeError("simulator_process_limit")
        config = self.output / f"{identity}.conf"
        config.write_text(simulation_config(profile), encoding="utf-8")
        path = self.output / f"{identity}.log"
        log = path.open("wb")
        settings = Settings.from_environment(self.values)
        command = [
            str(self.binary),
            "--stream",
            "--host",
            settings.bind_host,
            "--port",
            str(settings.telemetry_port),
            "--config",
            str(config),
            "--schemas",
            str(self.root / "protocols/schemas"),
        ]
        if self.values.get("AEGIS_ENABLE_COMMANDS") == "1":
            command.append("--enable-commands")
        child_env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("AEGIS_")
        }
        child_env["AEGIS_SPACECRAFT_TOKEN"] = simulator_token(
            self.values["AEGIS_SPACECRAFT_TOKEN"], identity
        )
        try:
            process = subprocess.Popen(
                command,
                cwd=self.root,
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        except BaseException:
            log.close()
            raise
        # Children share this worker's launcher-owned process group. If this
        # worker crashes, the desktop supervisor can still terminate the group.
        self.running[identity] = Running(process, log, path)

    async def observed(
        self, profile: dict[str, Any], state: str, error: str | None = None
    ) -> None:
        async with self.database.engine.begin() as connection:
            await connection.execute(
                update(profiles)
                .where(
                    profiles.c.id == profile["id"],
                    profiles.c.revision == profile["revision"],
                )
                .values(
                    state=state,
                    error=error,
                    owner=self.owner,
                    updated_at=func.clock_timestamp(),
                )
            )

    async def tick(self) -> None:
        async with self.database.engine.begin() as connection:
            await connection.execute(
                insert(controller)
                .values(id=1, owner=self.owner, heartbeat_at=func.clock_timestamp())
                .on_conflict_do_update(
                    index_elements=[controller.c.id],
                    set_={"owner": self.owner, "heartbeat_at": func.clock_timestamp()},
                )
            )
            rows = [
                dict(row)
                for row in (
                    await connection.execute(
                        select(profiles)
                        .where(profiles.c.kind == "simulated")
                        .limit(MAX_PROFILES)
                    )
                ).mappings()
            ]
        for profile in rows:
            identity = profile["id"]
            child = self.running.get(identity)
            if child is not None and (
                child.process.poll() is not None
                or child.path.stat().st_size >= LOG_LIMIT
            ):
                error = (
                    "simulator_exited"
                    if child.process.poll() is not None
                    else "session_log_limit"
                )
                await self.stop(identity)
                await self.observed(profile, "error", error)
                continue
            if not profile["desired_running"]:
                await self.stop(identity)
                if profile["state"] != "stopped":
                    await self.observed(profile, "stopped")
            elif profile["state"] != "error":
                if child is None:
                    try:
                        self.start(profile)
                    except (OSError, RuntimeError):
                        await self.observed(profile, "error", "simulator_start_failed")
                        continue
                if profile["state"] != "running" or profile["owner"] != self.owner:
                    await self.observed(profile, "running")

    async def run(self, stop: asyncio.Event) -> None:
        self.output.mkdir(parents=True, exist_ok=True)
        try:
            async with self.database.engine.connect() as lock:
                acquired = await lock.scalar(
                    text("SELECT pg_try_advisory_lock(41507109)")
                )
                if not acquired:
                    raise RuntimeError("fleet_controller_already_running")
                await lock.commit()
                try:
                    while not stop.is_set():
                        # Never reconnect/retry and assume ownership survived a
                        # lost lock connection. Any failure stops owned children.
                        await lock.execute(text("SELECT 1"))
                        await lock.commit()
                        await self.tick()
                        try:
                            await asyncio.wait_for(stop.wait(), 1)
                        except TimeoutError:
                            pass
                finally:
                    await asyncio.gather(
                        *(self.stop(identity) for identity in list(self.running))
                    )
                    async with self.database.engine.begin() as connection:
                        await connection.execute(
                            update(profiles)
                            .where(
                                profiles.c.owner == self.owner,
                                profiles.c.state != "error",
                            )
                            .values(state="stopped", updated_at=func.clock_timestamp())
                        )
                        await connection.execute(
                            controller.delete().where(controller.c.owner == self.owner)
                        )
        finally:
            await asyncio.gather(
                *(self.stop(identity) for identity in list(self.running))
            )
            await self.database.close()


async def run(args: argparse.Namespace) -> None:
    values = environment(args.env_file, {})
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    worker = FleetWorker(
        Database(values["AEGIS_DATABASE_URL"]),
        values,
        args.binary.resolve(strict=True),
        Path.cwd(),
        args.output.resolve(),
    )
    await worker.run(stop)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    try:
        asyncio.run(run(parser.parse_args()))
    except Exception:
        # Database/driver exception strings may contain private connection data.
        raise SystemExit(
            "Fleet controller failed; check database availability "
            "and launcher ownership."
        ) from None


if __name__ == "__main__":
    main()
