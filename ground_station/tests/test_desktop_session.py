"""The launcher must own its children, refuse duplicates, and clean up failures."""

import os
import signal
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import desktop_session as desktop  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="WSL supervisor")


def test_watchdog_uses_elapsed_time_instead_of_host_clock(tmp_path, monkeypatch):
    heartbeat = tmp_path / "heartbeat"
    heartbeat.touch()
    now = [100.0]
    monkeypatch.setattr(desktop.time, "monotonic", lambda: now[0])
    watchdog = desktop.Watchdog(heartbeat)
    # A Windows clock jump changes the marker, but never determines elapsed time.
    os.utime(heartbeat, (1_000_000_000, 1_000_000_000))
    now[0] += 10
    watchdog.check()
    now[0] += 14
    watchdog.check()
    now[0] += 2
    with pytest.raises(RuntimeError, match="Launcher closed"):
        watchdog.check()


def test_missing_schema_gives_migration_guidance_without_credentials(monkeypatch):
    import asyncio

    from sqlalchemy.exc import ProgrammingError

    closed = []

    class MissingSchema:
        async def ready(self):
            raise ProgrammingError(
                "SELECT version_num", {}, Exception("private detail")
            )

        async def close(self):
            closed.append(True)

    monkeypatch.setattr("aegis_ground.storage.Database", lambda _: MissingSchema())
    with pytest.raises(RuntimeError, match="README database migration") as error:
        asyncio.run(desktop.database_state({"AEGIS_DATABASE_URL": "unused"}))
    assert "private detail" not in str(error.value)
    assert closed == [True]


def test_duplicate_session_cannot_acquire_lock(tmp_path):
    with desktop.session_lock(tmp_path / "session.lock"):
        with pytest.raises(RuntimeError, match="already open"):
            with desktop.session_lock(tmp_path / "session.lock"):
                pytest.fail("duplicate lock accepted")
    with desktop.session_lock(tmp_path / "session.lock"):
        pass


def test_occupied_port_is_rejected_without_closing_owner():
    with socket.socket() as owner:
        owner.bind(("127.0.0.1", 0))
        owner.listen()
        with pytest.raises(RuntimeError, match="already in use"):
            desktop.available("127.0.0.1", owner.getsockname()[1])
        assert owner.fileno() >= 0


def test_port_check_accepts_a_recently_closed_connection():
    with socket.socket() as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        server.listen()
        with socket.create_connection(("127.0.0.1", port)) as client:
            connection, _ = server.accept()
            connection.close()
            assert client.recv(1) == b""
    desktop.available("127.0.0.1", port)


def test_cleanup_signals_group_even_when_wrapper_exited(monkeypatch):
    signals = []
    monkeypatch.setattr(
        desktop.os, "killpg", lambda pid, sig: signals.append((pid, sig))
    )
    exited_wrapper = SimpleNamespace(pid=12345, poll=lambda: 0, wait=lambda **_: 0)
    desktop.stop_children([exited_wrapper])
    assert signals == [(12345, signal.SIGTERM), (12345, signal.SIGKILL)]


def test_stop_children_terminates_owned_group_not_unrelated_process():
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    owned = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    try:
        desktop.stop_children([owned])
        assert owned.poll() is not None
        assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=5)
        if owned.poll() is None:
            os.killpg(owned.pid, signal.SIGKILL)
            owned.wait(timeout=5)


@pytest.mark.parametrize("failure", ["watchdog", "service_exit", "log_limit", "stop"])
def test_startup_failure_or_stop_cleans_up_owned_children(
    tmp_path, monkeypatch, failure
):
    run = tmp_path / "session"
    run.mkdir()
    heartbeat = run / "heartbeat"
    heartbeat.touch()
    if failure == "watchdog":
        ticks = iter(range(0, 1000, 20))
        monkeypatch.setattr(desktop.time, "monotonic", lambda: next(ticks))
    if failure == "stop":
        (run / "stop").touch()
    monkeypatch.setattr(desktop, "ROOT", tmp_path)
    monkeypatch.setattr(
        desktop,
        "preflight",
        lambda _: ({}, SimpleNamespace(bind_host="127.0.0.1", api_port=8100)),
    )

    async def state(_):
        return None

    monkeypatch.setattr(desktop, "database_state", state)
    monkeypatch.setattr(desktop.ssl, "create_default_context", lambda **_: None)
    children = []

    def spawn(*args, **kwargs):
        child = SimpleNamespace(poll=lambda: 1 if failure == "service_exit" else None)
        children.append(child)
        if failure == "log_limit":
            (run / "collector.log").write_bytes(b"oversized")
        return child

    monkeypatch.setattr(desktop.subprocess, "Popen", spawn)
    monkeypatch.setattr(desktop, "LOG_LIMIT", 1)
    stopped = []
    monkeypatch.setattr(desktop, "stop_children", lambda values: stopped.extend(values))
    if failure == "stop":
        desktop.supervise(tmp_path / "binary", run)
    else:
        with pytest.raises(RuntimeError):
            desktop.supervise(tmp_path / "binary", run)
    assert stopped == children
    assert len(children) == 1
    assert not (run / "ready.json").exists()


def test_ready_requires_new_boot_and_preserves_identity(tmp_path, monkeypatch):
    run = tmp_path / "session"
    run.mkdir()
    (run / "heartbeat").touch()
    values = {"AEGIS_SPACECRAFT_ID": "MY-SAT", "AEGIS_ENABLE_COMMANDS": "1"}
    settings = SimpleNamespace(
        bind_host="127.0.0.1", api_port=8100, telemetry_port=9100
    )
    monkeypatch.setattr(desktop, "ROOT", tmp_path)
    monkeypatch.setattr(desktop, "preflight", lambda _: (values, settings))
    states = iter(["old-boot", "old-boot", "new-boot"])

    async def state(_):
        return next(states)

    monkeypatch.setattr(desktop, "database_state", state)
    monkeypatch.setattr(desktop.ssl, "create_default_context", lambda **_: None)
    from contextlib import nullcontext

    monkeypatch.setattr(
        desktop.socket, "create_connection", lambda *a, **kw: nullcontext()
    )
    response = SimpleNamespace(status=200)
    monkeypatch.setattr(
        desktop.urllib.request,
        "build_opener",
        lambda *a: SimpleNamespace(open=lambda *a, **kw: nullcontext(response)),
    )
    commands = []

    def spawn(command, **kwargs):
        commands.append(command)
        assert kwargs["start_new_session"]
        assert not any(key.startswith("AEGIS_") for key in kwargs["env"])
        return SimpleNamespace(poll=lambda: None)

    monkeypatch.setenv(
        "AEGIS_DATABASE_URL", "inherited-value-must-not-override-profile"
    )
    monkeypatch.setattr(desktop.subprocess, "Popen", spawn)
    cleaned = []
    monkeypatch.setattr(
        desktop, "stop_children", lambda children: cleaned.extend(children)
    )

    def advance(_):
        if (run / "ready.json").exists():
            assert len(commands) == 3
            (run / "stop").touch()

    monkeypatch.setattr(desktop.time, "sleep", advance)
    desktop.supervise(tmp_path / "binary", run)
    assert len(cleaned) == 3
    assert "--enable-commands" in commands[-1]
    assert (run / "simulator.conf").read_text() == "spacecraft_id=MY-SAT\n"
    assert not (run / "ready.json").exists()
