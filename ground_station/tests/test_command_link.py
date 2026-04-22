"""Real C++ command execution under ACK, TCP, collector, boot and DB failures."""

import asyncio
import json
import os
import secrets
from pathlib import Path

import httpx
import pytest
from test_commands import IDENTITY, ORIGIN, TOKEN, request

from aegis_ground.api import create_app
from aegis_ground.collector import Collector
from aegis_ground.commands import CommandStore
from aegis_ground.protocol import Protocol, frame, read_frame
from aegis_ground.storage import Database

ROOT = Path(__file__).resolve().parents[2]
BINARY = os.environ.get("AEGIS_SIMULATOR_BINARY")


class FrameProxy:
    def __init__(self, target):
        self.target = target
        self.drop = None
        self.dropped = 0
        self.delay_applied = 0
        self.delayed = False
        self.accepted = asyncio.Event()
        self.writers = set()
        self.tasks = set()

    async def start(self):
        self.server = await asyncio.start_server(
            self.accept, "127.0.0.1", 0, limit=16388, backlog=8
        )
        return self.server.sockets[0].getsockname()[1]

    def accept(self, reader, writer):
        if len(self.tasks) >= 8:
            writer.close()
            return
        task = asyncio.create_task(self.forward(reader, writer))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def forward(self, reader, writer):
        remote_writer = None
        self.writers.add(writer)
        try:
            remote_reader, remote_writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", self.target, limit=16388), 2
            )
            self.writers.add(remote_writer)

            async def pump(source, destination, spacecraft):
                while True:
                    raw = await read_frame(
                        source, asyncio.get_running_loop().time() + 10
                    )
                    message = json.loads(raw)
                    if spacecraft and message["message_type"] == "command_ack":
                        status = message["payload"]["status"]
                        if status == "accepted":
                            self.accepted.set()
                        drop = (
                            (self.drop == "accepted" and status == "accepted")
                            or (self.drop == "all")
                            or (self.drop == "applied" and status == "applied")
                            or (
                                self.drop == "applied_once"
                                and status == "applied"
                                and self.dropped == 0
                            )
                        )
                        if drop:
                            self.dropped += 1
                            continue
                        if (
                            status == "applied"
                            and self.delay_applied
                            and not self.delayed
                        ):
                            self.delayed = True
                            await asyncio.sleep(self.delay_applied)
                    destination.write(frame(raw))
                    await asyncio.wait_for(destination.drain(), 3)

            await asyncio.gather(
                pump(reader, remote_writer, True), pump(remote_reader, writer, False)
            )
        except (OSError, ConnectionError, TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            for item in (writer, remote_writer):
                if item is not None:
                    item.close()
                    self.writers.discard(item)

    def disconnect(self):
        for writer in list(self.writers):
            writer.close()

    async def close(self):
        self.server.close()
        self.disconnect()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.server.wait_closed()


class Rig:
    async def start(self, url, monkeypatch, db_proxy=False):
        if not BINARY:
            pytest.skip("Set Linux simulator binary for command fault tests")
        self.observer = Database(url)
        self.database_proxy = None
        if db_proxy:
            monkeypatch.syspath_prepend(str(ROOT / "scripts"))
            from check_recovery_pipeline import DatabaseProxy

            self.database_proxy = DatabaseProxy(url.host, url.port or 5432)
            port = await self.database_proxy.start()
            target = url.set(host="127.0.0.1", port=port)
        else:
            target = url
        self.db = Database(target)
        self.protocol = Protocol(ROOT / "protocols/schemas")
        self.store = CommandStore(self.db, self.protocol)
        self.secret = secrets.token_hex(32)
        self.collector = Collector(
            self.protocol, {IDENTITY: self.secret}, self.db, command_store=self.store
        )
        self.collector_port = await self.collector.start(port=0)
        self.proxy = FrameProxy(self.collector_port)
        self.port = await self.proxy.start()
        self.children = []
        self.readers = []
        self.process = await self.spawn()
        self.app = create_app(
            target.render_as_string(hide_password=False),
            command_token=TOKEN,
            operator_origin=None,
        )
        self.lifespan = self.app.router.lifespan_context(self.app)
        await self.lifespan.__aenter__()
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app),
            base_url=ORIGIN,
            headers={"X-AEGIS-Command-Token": TOKEN},
        )
        try:
            await self.wait(
                lambda: self.observer.latest(IDENTITY), lambda row: row is not None
            )
        except BaseException:
            await self.close()
            raise
        self.boot = str((await self.observer.latest(IDENTITY))["boot_id"])
        return self

    async def spawn(self):
        process = await asyncio.create_subprocess_exec(
            BINARY,
            "--stream",
            "--port",
            str(self.port),
            "--samples",
            "0",
            "--telemetry-hz",
            "10",
            "--enable-commands",
            cwd=ROOT,
            env=dict(os.environ, AEGIS_SPACECRAFT_TOKEN=self.secret),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        self.children.append(process)

        async def drain():
            async for line in process.stderr:
                if len(line) > 4096:
                    raise RuntimeError("oversized_diagnostic")

        self.readers.append(asyncio.create_task(drain()))
        return process

    async def wait(self, getter, condition, timeout=15):
        async with asyncio.timeout(timeout):
            while True:
                value = await getter()
                if condition(value):
                    return value
                await asyncio.sleep(0.025)

    async def submit(self, name="set_mode", arguments=None, lifetime=None):
        body = await request(
            self.observer,
            self.boot,
            name,
            {"mode": "safe"} if arguments is None and name == "set_mode" else arguments,
        )
        if lifetime is not None:
            from datetime import datetime, timedelta

            from aegis_ground.commands import utc

            body["expires_at"] = utc(
                datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00"))
                - timedelta(seconds=40 - lifetime)
            )
        response = await self.http.post(
            f"/api/v1/spacecraft/{IDENTITY}/commands", json=body
        )
        assert response.status_code == 201
        return body["command_id"]

    async def status(self, command_id):
        # Observer reads durable state even while the proxied application DB is offline.
        store = CommandStore(self.observer, self.protocol)
        return await store.get(command_id)

    async def result(self, command_id, expected="applied", timeout=15):
        return await self.wait(
            lambda: self.status(command_id),
            lambda row: row["status"] == expected,
            timeout,
        )

    async def close(self):
        for process in self.children:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 3)
                except TimeoutError:
                    process.kill()
                    await process.wait()
        await asyncio.gather(*self.readers, return_exceptions=True)
        await self.http.aclose()
        await self.lifespan.__aexit__(None, None, None)
        await self.collector.close()
        await self.proxy.close()
        await self.db.close()
        if self.database_proxy:
            await self.database_proxy.close()
        await self.observer.close()


@pytest.mark.parametrize("lost", ["accepted", "applied_once", "all"])
def test_lost_acknowledgments_never_infer_success_or_execute_twice(
    isolated_database, monkeypatch, lost
):
    async def scenario():
        rig = await Rig().start(isolated_database, monkeypatch)
        try:
            rig.proxy.drop = lost
            command_id = await rig.submit()
            row = await rig.result(
                command_id, "unknown" if lost == "all" else "applied"
            )
            native = await rig.wait(
                lambda: rig.observer.latest(IDENTITY),
                lambda value: value["payload"]["mode"] == "safe",
            )
            assert native["payload"]["load_power_w"] == 8
            assert rig.proxy.dropped > 0
            if lost == "all":
                assert row["result"] is None and row["attempt_count"] == 3
                await asyncio.sleep(0.25)
                assert (await rig.status(command_id))["attempt_count"] == 3
            else:
                assert row["result"]["applied_commands"] == 1
                assert (2 if lost == "applied_once" else 1) <= row["attempt_count"] <= 3
                states = [event["to_status"] for event in row["events"]]
                if lost == "accepted":
                    assert "accepted" not in states
            rig.proxy.drop = None
            diagnostic = await rig.submit("request_diagnostics", {})
            assert (await rig.result(diagnostic))["result"]["applied_commands"] == 2
        finally:
            await rig.close()

    asyncio.run(scenario())


def test_late_terminal_ack_reconciles_unknown_with_original_boot_evidence(
    isolated_database, monkeypatch
):
    async def scenario():
        rig = await Rig().start(isolated_database, monkeypatch)
        try:
            rig.proxy.delay_applied = 4
            command_id = await rig.submit(lifetime=3)
            await rig.result(command_id, "unknown", timeout=6)
            row = await rig.result(command_id)
            assert row["late_result"] and row["result"]["applied_commands"] == 1
            assert [e["to_status"] for e in row["events"]][-2:] == [
                "unknown",
                "applied",
            ]
        finally:
            await rig.close()

    asyncio.run(scenario())


def test_tcp_disconnect_reconnect_uses_same_boot_and_deduplicated_result(
    isolated_database, monkeypatch
):
    async def scenario():
        rig = await Rig().start(isolated_database, monkeypatch)
        try:
            rig.proxy.drop = "applied_once"
            command_id = await rig.submit()
            await asyncio.wait_for(rig.proxy.accepted.wait(), 3)
            rig.proxy.disconnect()
            row = await rig.result(command_id)
            assert str(row["target_boot_id"]) == rig.boot
            assert row["result"]["applied_commands"] == 1
            assert row["attempt_count"] <= 3
        finally:
            await rig.close()

    asyncio.run(scenario())


def test_simulator_restart_does_not_reissue_old_boot_command(
    isolated_database, monkeypatch
):
    async def scenario():
        rig = await Rig().start(isolated_database, monkeypatch)
        try:
            rig.proxy.drop = "applied"
            command_id = await rig.submit()
            await rig.result(command_id, "accepted")
            rig.process.kill()
            await rig.process.wait()
            rig.process = await rig.spawn()
            await rig.wait(
                lambda: rig.observer.latest(IDENTITY),
                lambda row: row is not None and str(row["boot_id"]) != rig.boot,
            )
            row = await rig.result(command_id, "unknown")
            await asyncio.sleep(0.3)
            assert (await rig.status(command_id))["attempt_count"] == row[
                "attempt_count"
            ]
            assert (await rig.observer.latest(IDENTITY))["payload"]["mode"] == "nominal"
        finally:
            await rig.close()

    asyncio.run(scenario())


def test_collector_restart_preserves_uncertainty_without_ack(
    isolated_database, monkeypatch
):
    async def scenario():
        rig = await Rig().start(isolated_database, monkeypatch)
        try:
            rig.proxy.drop = "applied"
            command_id = await rig.submit()
            before = await rig.result(command_id, "accepted")
            await rig.collector.close()
            rig.collector = Collector(
                rig.protocol, {IDENTITY: rig.secret}, rig.db, command_store=rig.store
            )
            await rig.collector.start(port=rig.collector_port)
            row = await rig.result(command_id, "unknown")
            assert (
                row["result"] is None
                and row["attempt_count"] == before["attempt_count"]
            )
        finally:
            await rig.close()

    asyncio.run(scenario())


def test_database_interruption_keeps_outcomes_evidence_based_and_resumes_dispatch(
    isolated_database, monkeypatch
):
    async def scenario():
        rig = await Rig().start(isolated_database, monkeypatch, db_proxy=True)
        try:
            rig.proxy.drop = "applied"
            command_id = await rig.submit()
            await rig.result(command_id, "accepted")
            rig.database_proxy.disconnect()
            await asyncio.sleep(1)
            assert (await rig.status(command_id))["status"] != "applied"
            rig.database_proxy.enabled = True
            rig.proxy.drop = None
            await rig.wait(
                lambda: rig.status(command_id),
                lambda row: row["status"] in ("unknown", "applied"),
            )
            row = await rig.status(command_id)
            if row["status"] == "applied":
                assert row["result"]["mode"] == "safe"
            followup = await rig.submit("request_status", {})
            assert (await rig.result(followup))["result"]["mode"] == "safe"
        finally:
            await rig.close()

    asyncio.run(scenario())
