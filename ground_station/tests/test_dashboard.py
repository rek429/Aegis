import asyncio
import contextlib
import uuid

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_commands import IDENTITY, ORIGIN, TOKEN, request

from aegis_ground.api import create_app
from aegis_ground.commands import CommandStore
from aegis_ground.dashboard import SnapshotReader
from aegis_ground.protocol import Protocol
from aegis_ground.storage import Database


def test_read_projection_does_not_grant_command_authority(isolated_database):
    from pathlib import Path

    async def seeded():
        db = Database(isolated_database)
        try:
            boot = str(uuid.uuid4())
            await db.begin_stream(IDENTITY, boot)
            return await CommandStore(db, Protocol(Path("protocols/schemas"))).submit(
                IDENTITY, await request(db, boot)
            )
        finally:
            await db.close()

    row = asyncio.run(seeded())
    app = create_app(
        isolated_database.render_as_string(hide_password=False),
        command_token=TOKEN,
        operator_origin=None,
    )
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 1)) as client:
        activity = client.get(f"/api/v1/spacecraft/{IDENTITY}/command-activity").json()
        assert activity[0]["command_id"] == str(row["command_id"])
        assert activity[0]["status"] == "queued" and activity[0]["result"] is None
        assert (
            TOKEN
            not in client.get(f"/api/v1/command-activity/{row['command_id']}").text
        )
        assert client.get(f"/api/v1/commands/{row['command_id']}").status_code == 401
        assert (
            client.post(
                f"/api/v1/spacecraft/{IDENTITY}/command-activity", json={}
            ).status_code
            == 405
        )
        assert (
            client.get(
                f"/api/v1/spacecraft/{IDENTITY}/command-activity?limit=101"
            ).status_code
            == 422
        )


@pytest.mark.parametrize(
    "origin,host",
    [
        ("http://foreign.test", "127.0.0.1:8100"),
        (ORIGIN, "foreign.test"),
        (None, "127.0.0.1:8100"),
    ],
)
def test_live_origin_and_host_guards(isolated_database, origin, host):
    app = create_app(
        isolated_database.render_as_string(hide_password=False), operator_origin=None
    )
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 1)) as client:
        headers = {"host": host}
        if origin:
            headers["origin"] = origin
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect(
                f"ws://127.0.0.1:8100/api/v1/live/{IDENTITY}", headers=headers
            ),
        ):
            pass


def test_live_client_bound_disconnect_and_reconnect(isolated_database):
    app = create_app(
        isolated_database.render_as_string(hide_password=False), operator_origin=None
    )
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 1)) as client:
        with contextlib.ExitStack() as stack:
            sockets = [
                stack.enter_context(
                    client.websocket_connect(
                        f"ws://127.0.0.1:8100/api/v1/live/{IDENTITY}",
                        headers={"origin": ORIGIN},
                    )
                )
                for _ in range(4)
            ]
            data = sockets[0].receive_json()
            assert data == {
                "kind": "snapshot",
                "spacecraft": None,
                "latest": None,
                "alerts": [],
                "commands": [],
            }
            with (
                pytest.raises(WebSocketDisconnect),
                client.websocket_connect(
                    f"ws://127.0.0.1:8100/api/v1/live/{IDENTITY}",
                    headers={"origin": ORIGIN},
                ),
            ):
                pass
        with client.websocket_connect(
            f"ws://127.0.0.1:8100/api/v1/live/{IDENTITY}", headers={"origin": ORIGIN}
        ) as socket:
            assert socket.receive_json()["kind"] == "snapshot"


def test_static_dashboard_and_database_failure_channel(
    isolated_database, tmp_path, monkeypatch
):
    (tmp_path / "index.html").write_text("<title>AEGIS test build</title>")
    app = create_app(
        isolated_database.render_as_string(hide_password=False),
        dashboard_dir=tmp_path,
        operator_origin=None,
    )
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 1)) as client:
        assert "AEGIS test build" in client.get("/").text

        async def fail(*args):
            raise RuntimeError("synthetic_database_failure")

        with monkeypatch.context() as patch:
            patch.setattr(SnapshotReader, "read", fail)
            with client.websocket_connect(
                f"ws://127.0.0.1:8100/api/v1/live/{IDENTITY}",
                headers={"origin": ORIGIN},
            ) as socket:
                with pytest.raises(WebSocketDisconnect) as caught:
                    socket.receive_json()
                assert caught.value.code == 1013
        with client.websocket_connect(
            f"ws://127.0.0.1:8100/api/v1/live/{IDENTITY}", headers={"origin": ORIGIN}
        ) as socket:
            assert socket.receive_json()["latest"] is None


def test_snapshot_uses_one_boot_version_during_concurrent_restart(
    isolated_database, monkeypatch
):
    from sqlalchemy.ext.asyncio import AsyncConnection
    from test_health import sample

    async def scenario():
        reader_db, writer_db = Database(isolated_database), Database(isolated_database)
        original = AsyncConnection.execute
        first, second = str(uuid.uuid4()), str(uuid.uuid4())
        try:
            await writer_db.begin_stream(IDENTITY, first)
            await writer_db.save(sample(first, 1))
            restarted = False

            async def interleave(connection, statement, *args, **kwargs):
                nonlocal restarted
                result = await original(connection, statement, *args, **kwargs)
                if connection.engine is reader_db.engine and not restarted:
                    restarted = True
                    await writer_db.begin_stream(IDENTITY, second)
                    await writer_db.save(sample(second, 1))
                return result

            monkeypatch.setattr(AsyncConnection, "execute", interleave)
            snapshot = await SnapshotReader(reader_db).read(IDENTITY)
            assert restarted
            assert str(snapshot["spacecraft"]["active_boot_id"]) == first
            assert str(snapshot["latest"]["boot_id"]) == first
            assert str((await writer_db.latest(IDENTITY))["boot_id"]) == second
        finally:
            await reader_db.close()
            await writer_db.close()

    asyncio.run(scenario())


def test_shutdown_quiesces_dispatch_before_slow_maintenance_cleanup():
    from pathlib import Path

    from aegis_ground.collector import Collector

    async def scenario():
        class Store:
            claims = 0
            entered = asyncio.Event()

            async def maintain(self, *args):
                self.entered.set()
                try:
                    await asyncio.sleep(100)
                finally:
                    await asyncio.sleep(0.25)

            async def claim(self, *args):
                self.claims += 1
                return None

        class Writer:
            def close(self):
                pass

        store = Store()
        collector = Collector(
            Protocol(Path("protocols/schemas")), {IDENTITY: TOKEN}, command_store=store
        )
        await collector.start(port=0)
        task = asyncio.create_task(
            collector._dispatch(IDENTITY, "boot", Writer(), asyncio.Lock())
        )
        collector._dispatch_tasks.add(task)
        try:
            await store.entered.wait()
            await asyncio.sleep(0.01)
            before = store.claims
            closing = asyncio.create_task(collector.close())
            await asyncio.sleep(0.15)
            assert store.claims == before
            await closing
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await collector.close()

    asyncio.run(scenario())
