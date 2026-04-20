"""Real PostgreSQL authorization/session boundaries, not mocked authentication."""

import asyncio
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_commands import IDENTITY, TOKEN, request

from aegis_ground.api import create_app
from aegis_ground.commands import CommandStore
from aegis_ground.protocol import Protocol
from aegis_ground.security import COOKIE, SecurityStore
from aegis_ground.security_schema import (
    audit_events,
    command_actors,
    operators,
    sessions,
)
from aegis_ground.storage import Database

ORIGIN = "https://127.0.0.1:8100"
PASSWORD = "test-only-password-12345"


@pytest.fixture
def secured(isolated_database):
    async def seed():
        db = Database(isolated_database)
        try:
            store = SecurityStore(db)
            admin = await store.create_account(
                "admin", PASSWORD, "administrator", bootstrap=True
            )
            raw, _ = await store.login("admin", PASSWORD, None)
            result = {"administrator": admin}
            for role in ("observer", "operator"):
                result[role] = await store.create_account(role, PASSWORD, role, raw=raw)
            return result
        finally:
            await db.close()

    accounts = asyncio.run(seed())
    app = create_app(
        isolated_database.render_as_string(hide_password=False),
        command_token=TOKEN,
        command_origin=ORIGIN,
        operator_origin=ORIGIN,
    )
    with TestClient(
        app, base_url=ORIGIN, headers={"Origin": ORIGIN}, client=("127.0.0.1", 1)
    ) as client:
        yield client, app, accounts, isolated_database


def login(client, role="operator"):
    response = client.post(
        "/api/v1/auth/login",
        json={
            "username": "admin" if role == "administrator" else role,
            "password": PASSWORD,
        },
    )
    assert response.status_code == 200, response.text
    return response


def test_application_factory_requires_authentication_by_default(secured):
    _, _, _, url = secured
    app = create_app(url.render_as_string(hide_password=False))
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 1)) as client:
        assert client.get("/api/v1/spacecraft").status_code == 401
        assert client.get("/api/v1/auth/session").status_code == 401


def test_password_cookie_rotation_logout_and_no_disclosure(secured):
    client, _, _, url = secured
    assert client.get("/api/v1/spacecraft").status_code == 401
    assert (
        client.post(
            "/api/v1/auth/login", json={"username": "operator", "password": "wrong"}
        ).status_code
        == 401
    )
    first = login(client)
    cookie = client.cookies[COOKIE]
    assert all(
        flag in first.headers["set-cookie"].lower()
        for flag in ("secure", "httponly", "samesite=strict", "path=/")
    )
    second = login(client)
    assert cookie != client.cookies[COOKIE]
    second_cookie = client.cookies[COOKIE]
    assert (
        client.get(
            "/api/v1/spacecraft", headers={"Cookie": f"{COOKIE}={cookie}"}
        ).status_code
        == 401
    )
    session = client.get("/api/v1/auth/session").json()
    assert session["csrf"] == second.json()["csrf"]
    assert (
        client.post(
            "/api/v1/auth/logout", headers={"X-AEGIS-CSRF": session["csrf"]}
        ).status_code
        == 200
    )
    client.cookies.set(COOKIE, cookie)
    assert client.get("/api/v1/spacecraft").status_code == 401
    assert (
        client.get(
            "/api/v1/spacecraft", headers={"Cookie": f"{COOKIE}={second_cookie}"}
        ).status_code
        == 401
    )

    async def inspect():
        db = Database(url)
        try:
            async with db.engine.connect() as connection:
                hashes = list(
                    (
                        await connection.execute(select(operators.c.password_hash))
                    ).scalars()
                )
                rows = list((await connection.execute(select(audit_events))).mappings())
                persisted = list(
                    (await connection.execute(select(sessions))).mappings()
                )
            assert all(
                value.startswith("$argon2id$") and PASSWORD not in value
                for value in hashes
            )
            assert PASSWORD not in str(rows) and cookie not in str(rows) + str(
                persisted
            )
            assert {row["event"] for row in rows} >= {
                "login_failed",
                "login_succeeded",
                "logout",
            }
        finally:
            await db.close()

    asyncio.run(inspect())


@pytest.mark.parametrize("role", ["observer", "operator", "administrator"])
def test_complete_role_matrix(secured, role):
    client, _, accounts, url = secured
    authenticated = login(client, role).json()
    headers = {"X-AEGIS-CSRF": authenticated["csrf"]}
    for path in (
        "/api/v1/spacecraft",
        f"/api/v1/spacecraft/{IDENTITY}/telemetry",
        f"/api/v1/spacecraft/{IDENTITY}/alerts",
        f"/api/v1/spacecraft/{IDENTITY}/command-activity",
    ):
        assert client.get(path).status_code == 200
    expected = 200 if role == "administrator" else 403
    assert client.get("/api/v1/admin/accounts").status_code == expected
    assert client.get("/api/v1/admin/audit").status_code == expected
    assert client.post(
        "/api/v1/admin/accounts",
        json={"username": "another", "password": PASSWORD, "role": "observer"},
        headers=headers,
    ).status_code == (201 if role == "administrator" else 403)
    # Authorized roles reach validation; observer is rejected before command admission.
    assert client.post(
        f"/api/v1/operator/spacecraft/{IDENTITY}/commands", json={}, headers=headers
    ).status_code == (403 if role == "observer" else 422)
    assert (
        client.patch(
            f"/api/v1/admin/accounts/{accounts[role]['id']}",
            json={"role": "administrator"},
            headers=headers,
        ).status_code
        == 403
    )
    # Private command endpoint still needs the separate capability.
    assert client.post(
        f"/api/v1/spacecraft/{IDENTITY}/commands", json={}, headers=headers
    ).status_code in {401, 403}

    async def valid_request():
        db = Database(url)
        try:
            boot = str(uuid.uuid4())
            await db.begin_stream(IDENTITY, boot)
            return await request(db, boot)
        finally:
            await db.close()

    value = asyncio.run(valid_request())
    assert client.post(
        f"/api/v1/operator/spacecraft/{IDENTITY}/commands", json=value, headers=headers
    ).status_code == (403 if role == "observer" else 201)


def test_csrf_origin_host_body_and_login_limits(secured):
    client, _, _, _ = secured
    token = login(client).json()["csrf"]
    assert client.post("/api/v1/auth/logout").status_code == 403
    assert (
        client.post(
            "/api/v1/auth/logout",
            headers={"Origin": "https://evil.test", "X-AEGIS-CSRF": token},
        ).status_code
        == 403
    )
    assert (
        client.get("/api/v1/spacecraft", headers={"Host": "evil.test"}).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/auth/login",
            content=b"x" * 4097,
            headers={"Content-Type": "application/json"},
        ).status_code
        == 413
    )
    assert (
        client.post(
            "/api/v1/auth/login",
            content='{"username":"x","username":"y"}',
            headers={"Content-Type": "application/json"},
        ).status_code
        == 422
    )
    outcomes = [
        client.post(
            "/api/v1/auth/login", json={"username": "operator", "password": "wrong"}
        ).status_code
        for _ in range(11)
    ]
    assert outcomes[-1] == 429 and 401 in outcomes


def test_account_revocation_and_api_restart_preserve_authority(secured):
    client, _, accounts, url = secured
    login(client)
    raw = client.cookies[COOKIE]
    # A fresh API instance uses the same persisted session, not process memory.
    other_app = create_app(
        url.render_as_string(hide_password=False), operator_origin=ORIGIN
    )
    with TestClient(
        other_app,
        base_url=ORIGIN,
        headers={"Origin": ORIGIN, "Cookie": f"{COOKIE}={raw}"},
        client=("127.0.0.1", 1),
    ) as other:
        assert other.get("/api/v1/auth/session").status_code == 200
        admin = login(client, "administrator").json()
        assert (
            client.patch(
                f"/api/v1/admin/accounts/{accounts['operator']['id']}",
                json={"role": "observer"},
                headers={"X-AEGIS-CSRF": admin["csrf"]},
            ).status_code
            == 200
        )
        assert other.get("/api/v1/auth/session").status_code == 401


def test_websocket_revocation_and_unauthenticated_rejection(secured):
    client, _, _, url = secured
    endpoint = f"wss://127.0.0.1:8100/api/v1/live/{IDENTITY}"
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(endpoint):
        pass
    authenticated = login(client).json()
    with client.websocket_connect(endpoint) as socket:
        assert socket.receive_json()["kind"] == "snapshot"
        assert (
            client.post(
                "/api/v1/auth/logout", headers={"X-AEGIS-CSRF": authenticated["csrf"]}
            ).status_code
            == 200
        )
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()


def test_expiry_duplicate_ownership_and_atomic_command_audit(secured):
    client, _, _, url = secured

    async def scenario():
        db = Database(url)
        try:
            store = SecurityStore(db, 1)
            raw, _ = await store.login("operator", PASSWORD, None)
            boot = str(uuid.uuid4())
            await db.begin_stream(IDENTITY, boot)
            value = await request(db, boot)
            commands = CommandStore(db, Protocol(Path("protocols/schemas")))
            first = await commands.submit(IDENTITY, value, operator_session=raw)
            second = await commands.submit(IDENTITY, value, operator_session=raw)
            assert first["command_id"] == second["command_id"]
            async with db.engine.connect() as connection:
                assert (
                    await connection.scalar(
                        select(func.count()).select_from(command_actors)
                    )
                    == 1
                )
                assert (
                    await connection.scalar(
                        select(func.count())
                        .select_from(audit_events)
                        .where(audit_events.c.event == "command_submitted")
                    )
                    == 1
                )
            other, _ = await SecurityStore(db).login("admin", PASSWORD, None)
            with pytest.raises(HTTPException, match="command_owned"):
                await commands.submit(IDENTITY, value, operator_session=other)
            await asyncio.sleep(1.05)
            with pytest.raises(HTTPException, match="session_expired"):
                await store.authenticate(raw)
            with pytest.raises(HTTPException, match="session_expired"):
                await commands.submit(IDENTITY, value, operator_session=raw)
        finally:
            await db.close()

    asyncio.run(scenario())


def test_session_expires_between_http_guard_and_command_admission(secured, monkeypatch):
    client, _, _, url = secured
    authenticated = login(client).json()
    original = CommandStore.submit

    async def expire_then_submit(self, identity, value, **kwargs):
        async with self.database.engine.begin() as connection:
            await connection.execute(
                update(sessions).values(expires_at=func.clock_timestamp())
            )
        return await original(self, identity, value, **kwargs)

    monkeypatch.setattr(CommandStore, "submit", expire_then_submit)
    response = client.post(
        f"/api/v1/operator/spacecraft/{IDENTITY}/commands",
        json={"command_id": "ignored_before_validation"},
        headers={"X-AEGIS-CSRF": authenticated["csrf"]},
    )

    # A fully valid request must be rejected at admission after expiry.
    async def valid():
        db = Database(url)
        try:
            boot = str(uuid.uuid4())
            await db.begin_stream(IDENTITY, boot)
            return await request(db, boot)
        finally:
            await db.close()

    assert response.status_code == 422
    authenticated = login(client).json()
    response = client.post(
        f"/api/v1/operator/spacecraft/{IDENTITY}/commands",
        json=asyncio.run(valid()),
        headers={"X-AEGIS-CSRF": authenticated["csrf"]},
    )
    assert response.status_code == 401


def test_websocket_expiry_and_database_failure_fail_closed(secured, monkeypatch):
    from sqlalchemy.exc import OperationalError

    client, _, _, url = secured
    login(client)
    with client.websocket_connect(
        f"wss://127.0.0.1:8100/api/v1/live/{IDENTITY}"
    ) as socket:
        socket.receive_json()

        async def expire():
            db = Database(url)
            try:
                async with db.engine.begin() as connection:
                    await connection.execute(
                        update(sessions).values(expires_at=func.clock_timestamp())
                    )
            finally:
                await db.close()

        asyncio.run(expire())
        with pytest.raises(WebSocketDisconnect):
            for _ in range(3):
                socket.receive_json()

    async def unavailable(self, raw):
        raise OperationalError(
            "sensitive_database_detail", {}, Exception("unavailable")
        )

    monkeypatch.setattr(SecurityStore, "authenticate", unavailable)
    response = client.get("/api/v1/spacecraft")
    assert response.status_code == 503
    assert "sensitive_database_detail" not in response.text
    assert client.get("/api/v1/health/live").status_code == 200


def test_bootstrap_refusal_command_rate_and_persistent_login_throttle(secured):
    _, _, _, url = secured

    async def scenario():
        db = Database(url)
        try:
            store = SecurityStore(db)
            with pytest.raises(HTTPException, match="already_initialized"):
                await store.create_account(
                    "second_admin", PASSWORD, "administrator", bootstrap=True
                )
            raw, _ = await store.login("operator", PASSWORD, None)
            boot = str(uuid.uuid4())
            await db.begin_stream(IDENTITY, boot)
            value = await request(db, boot)
            commands = CommandStore(db, Protocol(Path("protocols/schemas")))
            for _ in range(8):
                await commands.submit(IDENTITY, value, operator_session=raw)
            with pytest.raises(HTTPException, match="command_rate"):
                await commands.submit(IDENTITY, value, operator_session=raw)
            for _ in range(10):
                with pytest.raises(HTTPException):
                    await store.login("operator", "wrong", None)
            # A new service object must not reset the PostgreSQL throttle.
            with pytest.raises(HTTPException, match="login_rate"):
                await SecurityStore(db).login("operator", PASSWORD, None)
        finally:
            await db.close()

    asyncio.run(scenario())
