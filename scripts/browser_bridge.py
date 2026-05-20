"""Native host timing with an isolated loopback-only Linux Playwright server."""

import asyncio
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def native_path(path: Path) -> str:
    return subprocess.check_output(
        ["wslpath", "-w", str(path.resolve())], text=True, timeout=3
    ).strip()


@dataclass
class BrowserServer:
    process: asyncio.subprocess.Process
    endpoint: str
    drain: asyncio.Task[None]
    diagnostics: list[str]

    async def close(self) -> None:
        if self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 3)
            except TimeoutError:
                self.process.kill()
                await asyncio.wait_for(self.process.wait(), 3)
        await self.drain


async def start_server(node: str, seconds: int) -> BrowserServer:
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("AEGIS_")
    }
    process = await asyncio.create_subprocess_exec(
        node,
        str(ROOT / "dashboard/browser/server.mjs"),
        str(seconds),
        cwd=ROOT,
        env=environment,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    diagnostics: list[str] = []

    async def drain() -> None:
        assert process.stderr is not None
        async for line in process.stderr:
            diagnostics.append(line.decode(errors="replace")[:1000])
            diagnostics[:] = diagnostics[-12:]

    task = asyncio.create_task(drain())
    try:
        assert process.stdout is not None
        line = await asyncio.wait_for(process.stdout.readline(), 20)
        if len(line) > 4096:
            raise RuntimeError("browser_server_ready_bound")
        value = json.loads(line)
        if value["event"] != "browser_server_ready" or not value["endpoint"].startswith(
            "ws://127.0.0.1:"
        ):
            raise RuntimeError("browser_server_not_loopback")
        return BrowserServer(process, value["endpoint"], task, diagnostics)
    except BaseException:
        await BrowserServer(process, "", task, diagnostics).close()
        raise


def worker_command(
    node: str, host_node: str | None, script: Path, origin: str, output: Path
) -> list[str]:
    if host_node:
        return [host_node, native_path(script), origin, native_path(output)]
    return [node, str(script), origin, str(output.resolve())]
