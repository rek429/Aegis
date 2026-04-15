"""PostgreSQL-backed local operator authority and bounded password work."""

import asyncio
import hashlib
import re
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import HTTPException
from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from aegis_ground.security_schema import (
    audit_events,
    operators,
    sessions,
    throttle,
)
from aegis_ground.storage import Database

COOKIE = "__Host-aegis-session"
ROLES = {"observer", "operator", "administrator"}
USERNAME = re.compile(r"[a-z][a-z0-9_-]{2,31}")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def csrf(raw: str) -> str:
    return digest("csrf:" + raw)


async def security_lock(connection: AsyncConnection) -> None:
    await connection.execute(text("SELECT pg_advisory_xact_lock(41507108)"))


async def audit(
    connection: AsyncConnection,
    actor: uuid.UUID | None,
    event: str,
    target: str,
    outcome: str,
) -> None:
    await connection.execute(
        insert(audit_events).values(
            actor_id=actor,
            event=event,
            target=target[:64],
            outcome=outcome,
        )
    )


async def principal(connection: AsyncConnection, raw: str | None) -> dict[str, Any]:
    if raw is None or not re.fullmatch(r"[A-Za-z0-9_-]{43}", raw):
        raise HTTPException(401, "session_required")
    row = (
        (
            await connection.execute(
                select(
                    operators.c.id,
                    operators.c.username,
                    operators.c.role,
                    sessions.c.csrf_digest,
                    sessions.c.expires_at,
                )
                .join(sessions, sessions.c.operator_id == operators.c.id)
                .where(
                    sessions.c.digest == digest(raw),
                    sessions.c.revoked.is_(False),
                    sessions.c.expires_at > func.clock_timestamp(),
                    operators.c.enabled.is_(True),
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(401, "session_expired_or_revoked")
    return dict(row)


async def rate(
    connection: AsyncConnection, key: str, maximum: int, seconds: int
) -> bool:
    # Caller holds the database-wide security advisory lock. Persist across restarts.
    now = await connection.scalar(select(func.clock_timestamp()))
    assert isinstance(now, datetime)
    row = (
        (await connection.execute(select(throttle).where(throttle.c.key == key)))
        .mappings()
        .one_or_none()
    )
    if row is None:
        await connection.execute(
            insert(throttle).values(key=key, window_at=now, count=1)
        )
        return True
    if row["window_at"] <= now - timedelta(seconds=seconds):
        await connection.execute(
            update(throttle).where(throttle.c.key == key).values(window_at=now, count=1)
        )
        return True
    if row["count"] >= maximum:
        return False
    await connection.execute(
        update(throttle).where(throttle.c.key == key).values(count=row["count"] + 1)
    )
    return True


class SecurityStore:
    def __init__(self, database: Database, session_seconds: int = 1800) -> None:
        if not 1 <= session_seconds <= 1800:
            raise ValueError("invalid_session_lifetime")
        self.database = database
        self.session_seconds = session_seconds
        self.hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=1)
        self._hashing = 0
        self._dummy: str | None = None

    async def password_work(
        self, password: str, encoded: str | None = None
    ) -> str | bool:
        if self._hashing >= 2:
            raise HTTPException(429, "password_work_busy")
        self._hashing += 1

        def work() -> str | bool:
            if encoded is None:
                return self.hasher.hash(password)
            try:
                return self.hasher.verify(encoded, password)
            except (VerificationError, InvalidHashError):
                return False

        task = asyncio.create_task(asyncio.to_thread(work))

        def completed(done: asyncio.Task[str | bool]) -> None:
            self._hashing -= 1
            if not done.cancelled():
                done.exception()

        task.add_done_callback(completed)
        return await asyncio.shield(task)

    async def authenticate(self, raw: str | None) -> dict[str, Any]:
        async with self.database.engine.connect() as connection:
            return await principal(connection, raw)

    async def record(
        self, actor: uuid.UUID | None, event: str, target: str, outcome: str
    ) -> None:
        async with self.database.engine.begin() as connection:
            await audit(connection, actor, event, target, outcome)

    async def create_account(
        self,
        username: str,
        password: str,
        role: str,
        *,
        bootstrap: bool = False,
        raw: str | None = None,
    ) -> dict[str, Any]:
        if (
            not USERNAME.fullmatch(username)
            or role not in ROLES
            or not 12 <= len(password) <= 128
        ):
            raise HTTPException(422, "invalid_account_fields")
        hashed = await self.password_work(password)
        async with self.database.engine.begin() as connection:
            await security_lock(connection)
            total = await connection.scalar(select(func.count()).select_from(operators))
            actor = None
            if bootstrap:
                if total != 0 or role != "administrator":
                    raise HTTPException(409, "administrator_already_initialized")
            else:
                current = await principal(connection, raw)
                if current["role"] != "administrator":
                    raise HTTPException(403, "administrator_required")
                actor = current["id"]
            if int(total or 0) >= 32:
                raise HTTPException(409, "account_limit_reached")
            if await connection.scalar(
                select(operators.c.id).where(operators.c.username == username)
            ):
                raise HTTPException(409, "username_unavailable")
            identity = uuid.uuid4()
            await connection.execute(
                insert(operators).values(
                    id=identity, username=username, password_hash=hashed, role=role
                )
            )
            await audit(connection, actor, "account_created", str(identity), role)
            return {"id": identity, "username": username, "role": role, "enabled": True}

    async def login(
        self, username: str, password: str, previous: str | None
    ) -> tuple[str, dict[str, Any]]:
        async with self.database.engine.begin() as connection:
            await security_lock(connection)
            allowed = await rate(connection, "login", 10, 60)
            if not allowed:
                await audit(connection, None, "login_rejected", "local", "rate_limited")
        if not allowed:
            raise HTTPException(429, "login_rate_exceeded")
        async with self.database.engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        select(operators).where(operators.c.username == username)
                    )
                )
                .mappings()
                .one_or_none()
            )
        if self._dummy is None:
            self._dummy = str(await self.password_work(secrets.token_urlsafe(32)))
        valid = await self.password_work(
            password, row["password_hash"] if row else self._dummy
        )
        if not valid or row is None or not row["enabled"]:
            await self.record(None, "login_failed", "local", "invalid_credentials")
            raise HTTPException(401, "invalid_credentials")
        raw = secrets.token_urlsafe(32)
        replacement = None
        if self.hasher.check_needs_rehash(row["password_hash"]):
            replacement = await self.password_work(password)
        async with self.database.engine.begin() as connection:
            await security_lock(connection)
            current = (
                (
                    await connection.execute(
                        select(operators).where(operators.c.id == row["id"])
                    )
                )
                .mappings()
                .one()
            )
            if (
                not current["enabled"]
                or current["password_hash"] != row["password_hash"]
            ):
                raise HTTPException(401, "invalid_credentials")
            now = await connection.scalar(select(func.clock_timestamp()))
            assert isinstance(now, datetime)
            await connection.execute(
                delete(sessions).where(sessions.c.expires_at <= now)
            )
            if previous:
                await connection.execute(
                    update(sessions)
                    .where(sessions.c.digest == digest(previous))
                    .values(revoked=True)
                )
                await audit(
                    connection,
                    row["id"],
                    "session_rotated",
                    "session",
                    "previous_revoked",
                )
            # Retain at most eight sessions per account, including this new session.
            existing: list[str] = list(
                (
                    await connection.execute(
                        select(sessions.c.digest)
                        .where(sessions.c.operator_id == row["id"])
                        .order_by(sessions.c.created_at.desc())
                    )
                ).scalars()
            )
            if len(existing) >= 8:
                await connection.execute(
                    delete(sessions).where(sessions.c.digest.in_(existing[7:]))
                )
            expires = now + timedelta(seconds=self.session_seconds)
            await connection.execute(
                insert(sessions).values(
                    digest=digest(raw),
                    operator_id=row["id"],
                    csrf_digest=digest(csrf(raw)),
                    expires_at=expires,
                )
            )
            if replacement is not None:
                await connection.execute(
                    update(operators)
                    .where(operators.c.id == row["id"])
                    .values(password_hash=replacement)
                )
            await audit(connection, row["id"], "login_succeeded", "session", "created")
        return raw, {
            "id": row["id"],
            "username": row["username"],
            "role": row["role"],
            "expires_at": expires,
            "csrf": csrf(raw),
        }

    async def logout(self, raw: str) -> None:
        async with self.database.engine.begin() as connection:
            await security_lock(connection)
            current = await principal(connection, raw)
            await connection.execute(
                update(sessions)
                .where(sessions.c.digest == digest(raw))
                .values(revoked=True)
            )
            await audit(connection, current["id"], "logout", "session", "revoked")

    async def change_account(
        self, raw: str, identity: uuid.UUID, values: dict[str, Any]
    ) -> None:
        if not values or not values.keys() <= {"role", "enabled", "password"}:
            raise HTTPException(422, "invalid_account_fields")
        updates = dict(values)
        if "role" in values and (
            not isinstance(values["role"], str) or values["role"] not in ROLES
        ):
            raise HTTPException(422, "invalid_role")
        if "enabled" in values and type(values["enabled"]) is not bool:
            raise HTTPException(422, "invalid_enabled")
        if "password" in values:
            if (
                not isinstance(values["password"], str)
                or not 12 <= len(values["password"]) <= 128
            ):
                raise HTTPException(422, "invalid_password_length")
            updates["password_hash"] = await self.password_work(updates.pop("password"))
        async with self.database.engine.begin() as connection:
            await security_lock(connection)
            current = await principal(connection, raw)
            if current["role"] != "administrator" or current["id"] == identity:
                raise HTTPException(403, "cannot_administer_self_or_insufficient_role")
            result = await connection.execute(
                update(operators).where(operators.c.id == identity).values(**updates)
            )
            if result.rowcount != 1:
                raise HTTPException(404, "account_not_found")
            await connection.execute(
                update(sessions)
                .where(sessions.c.operator_id == identity)
                .values(revoked=True)
            )
            await audit(
                connection,
                current["id"],
                "account_changed",
                str(identity),
                "sessions_revoked",
            )
            if "role" in values:
                await audit(
                    connection,
                    current["id"],
                    "role_assigned",
                    str(identity),
                    values["role"],
                )
            if "password" in values:
                await audit(
                    connection,
                    current["id"],
                    "password_changed",
                    str(identity),
                    "sessions_revoked",
                )
