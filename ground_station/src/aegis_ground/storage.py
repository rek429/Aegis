"""Minimal durable telemetry store with transactional boot/state boundaries."""

import asyncio
import re
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    func,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID, insert
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aegis_ground.health_rules import HealthConfig
from aegis_ground.protocol import Checkpoint, Message, ProtocolError, canonical_digest
from aegis_ground.timing import elapsed_time

metadata = MetaData()
T = TypeVar("T")
save_timing: ContextVar[dict[str, float] | None] = ContextVar(
    "save_timing", default=None
)
spacecraft = Table(
    "spacecraft",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("active_boot_id", UUID(as_uuid=True), nullable=False),
    Column(
        "registered_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
    Column("last_received_at", DateTime(timezone=True)),
    Column("connected", Boolean, nullable=False, server_default="false"),
    Column("collector_boot_id", UUID(as_uuid=True)),
    Column("last_message_at", DateTime(timezone=True)),
)
streams = Table(
    "stream_offsets",
    metadata,
    Column("spacecraft_id", String(32), ForeignKey("spacecraft.id"), primary_key=True),
    Column("boot_id", UUID(as_uuid=True), primary_key=True),
    Column("last_telemetry_sequence", BigInteger, nullable=False, server_default="0"),
    Column("last_wire_sequence", BigInteger, nullable=False, server_default="0"),
    Column("last_simulation_time_us", BigInteger, nullable=False, server_default="0"),
)
telemetry = Table(
    "telemetry",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("spacecraft_id", String(32), ForeignKey("spacecraft.id"), nullable=False),
    Column("boot_id", UUID(as_uuid=True), nullable=False),
    Column("telemetry_sequence", BigInteger, nullable=False),
    Column("wire_sequence", BigInteger, nullable=False),
    Column("simulation_time_us", BigInteger, nullable=False),
    Column("sent_at", DateTime(timezone=True), nullable=False),
    Column(
        "received_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
    Column("payload", JSONB, nullable=False),
    Column("fingerprint", String(64), nullable=False),
    UniqueConstraint(
        "spacecraft_id", "boot_id", "telemetry_sequence", name="uq_telemetry_identity"
    ),
    CheckConstraint(
        "telemetry_sequence BETWEEN 1 AND 9007199254740991",
        name="ck_telemetry_sequence",
    ),
    CheckConstraint(
        "wire_sequence BETWEEN 1 AND 9007199254740991", name="ck_wire_sequence"
    ),
    CheckConstraint(
        "simulation_time_us BETWEEN 1 AND 31536000000000", name="ck_simulation_time"
    ),
    CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_payload_object"),
)
Index("ix_telemetry_history", telemetry.c.spacecraft_id, telemetry.c.id.desc())
Index(
    "ix_telemetry_latest",
    telemetry.c.spacecraft_id,
    telemetry.c.boot_id,
    telemetry.c.telemetry_sequence.desc(),
)

commands = Table(
    "commands",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("command_id", UUID(as_uuid=True), nullable=False, unique=True),
    Column("spacecraft_id", String(32), ForeignKey("spacecraft.id"), nullable=False),
    Column("target_boot_id", UUID(as_uuid=True), nullable=False),
    Column("name", String(32), nullable=False),
    Column("arguments", JSONB, nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("status", String(16), nullable=False),
    Column("status_at", DateTime(timezone=True), nullable=False),
    Column("reason_code", String(64)),
    Column("result", JSONB),
    Column("owner_boot_id", UUID(as_uuid=True)),
    Column("attempt_count", Integer, nullable=False, server_default="0"),
    Column("first_sent_at", DateTime(timezone=True)),
    Column("next_attempt_at", DateTime(timezone=True)),
    Column("outcome_deadline", DateTime(timezone=True)),
    Column("late_result", Boolean, nullable=False, server_default="false"),
    CheckConstraint(
        "status IN ('queued','sent','accepted','applied',"
        "'rejected','timed_out','unknown')",
        name="ck_command_status",
    ),
    CheckConstraint("attempt_count BETWEEN 0 AND 3", name="ck_command_attempts"),
    CheckConstraint(
        "expires_at > created_at AND expires_at <= created_at + interval '60 seconds'",
        name="ck_command_lifetime",
    ),
    CheckConstraint("jsonb_typeof(arguments) = 'object'", name="ck_command_arguments"),
)
Index(
    "ix_commands_dispatch", commands.c.spacecraft_id, commands.c.status, commands.c.id
)
command_attempts = Table(
    "command_attempts",
    metadata,
    Column("attempt_id", UUID(as_uuid=True), primary_key=True),
    Column(
        "command_id",
        UUID(as_uuid=True),
        ForeignKey("commands.command_id"),
        nullable=False,
    ),
    Column("ordinal", Integer, nullable=False),
    Column("collector_boot_id", UUID(as_uuid=True), nullable=False),
    Column("prepared_at", DateTime(timezone=True), nullable=False),
    Column("socket_written_at", DateTime(timezone=True)),
    Column("wire_sequence", BigInteger),
    UniqueConstraint("command_id", "ordinal", name="uq_command_attempt_ordinal"),
    CheckConstraint("ordinal BETWEEN 1 AND 3", name="ck_attempt_ordinal"),
)
command_events = Table(
    "command_events",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column(
        "command_id",
        UUID(as_uuid=True),
        ForeignKey("commands.command_id"),
        nullable=False,
    ),
    Column("from_status", String(16)),
    Column("to_status", String(16), nullable=False),
    Column("reason_code", String(64)),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("details", JSONB, nullable=False),
)
Index("ix_command_events_identity", command_events.c.command_id, command_events.c.id)


alerts = Table(
    "alerts",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("spacecraft_id", String(32), ForeignKey("spacecraft.id"), nullable=False),
    Column("fault_type", String(40), nullable=False),
    Column("subsystem", String(24), nullable=False),
    Column("severity", String(10), nullable=False),
    Column("status", String(16), nullable=False),
    Column("detected_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("resolved_at", DateTime(timezone=True)),
    Column("boot_id", UUID(as_uuid=True), nullable=False),
    Column("evidence", JSONB, nullable=False),
    Column("recovery", JSONB),
    CheckConstraint(
        "status IN ('active','acknowledged','resolved')", name="ck_alert_status"
    ),
    CheckConstraint("severity IN ('warning','critical')", name="ck_alert_severity"),
)
Index(
    "uq_alert_open",
    alerts.c.spacecraft_id,
    alerts.c.fault_type,
    unique=True,
    postgresql_where=text("status <> 'resolved'"),
)
Index("ix_alert_history", alerts.c.spacecraft_id, alerts.c.detected_at.desc())
alert_events = Table(
    "alert_events",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("alert_id", UUID(as_uuid=True), ForeignKey("alerts.id"), nullable=False),
    Column("state", String(16), nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("evidence", JSONB, nullable=False),
    Column("command_id", UUID(as_uuid=True), ForeignKey("commands.command_id")),
)
Index("ix_alert_events", alert_events.c.alert_id, alert_events.c.id)


def database_url(value: str | URL) -> URL:
    try:
        url = make_url(value)
    except Exception as exc:
        raise ValueError("invalid_database_url") from exc
    if (
        url.drivername != "postgresql+psycopg"
        or url.host not in {"127.0.0.1", "::1", "localhost"}
        or not url.database
        or not re.fullmatch(r"aegis(?:_test_[a-z0-9_]{1,48})?", url.database)
        or url.query
    ):
        raise ValueError("database_must_be_local_and_aegis_scoped")
    return url


def migrate(value: str | URL) -> None:
    url = database_url(value)
    root = Path(__file__).resolve().parents[2]
    config = AlembicConfig(str(root / "alembic.ini"))
    config.attributes["url"] = url
    command.upgrade(config, "head")


class Database:
    def __init__(
        self, value: str | URL, health_config: HealthConfig | None = None
    ) -> None:
        self.health_config = health_config or HealthConfig()
        self.metrics: Counter[str] = Counter()
        self.engine: AsyncEngine = create_async_engine(
            database_url(value),
            pool_size=2,
            max_overflow=0,
            pool_timeout=2,
            pool_pre_ping=True,
            hide_parameters=True,
            connect_args={
                "connect_timeout": 3,
                "options": (
                    "-c statement_timeout=3000 -c lock_timeout=1000 -c timezone=UTC"
                ),
            },
        )

    async def close(self) -> None:
        await self.engine.dispose()

    async def ready(self) -> bool:
        async with self.engine.connect() as connection:
            revision = await connection.scalar(
                text("SELECT version_num FROM alembic_version")
            )
            return revision == "0005_operators"

    async def _retry(self, operation: Callable[[], Awaitable[T]]) -> T:
        # Every operation is transactional/idempotent, including uncertain commit
        # outcomes. This budget fits inside the collector's five-second sink bound.
        for attempt in range(3):
            self.metrics["attempts"] += 1
            try:
                async with asyncio.timeout(1.25):
                    return await operation()
            except (OperationalError, InterfaceError, TimeoutError):
                if attempt == 2:
                    self.metrics["retry_exhausted"] += 1
                    raise
                self.metrics["retries"] += 1
                await asyncio.sleep(0.1 * 2**attempt)
        raise AssertionError("unreachable")

    async def begin_stream(self, identity: str, boot_id: str) -> Checkpoint:
        return await self._retry(lambda: self._begin_stream(identity, boot_id))

    async def _begin_stream(self, identity: str, boot_id: str) -> Checkpoint:
        boot = uuid.UUID(boot_id)
        async with self.engine.begin() as connection:
            await connection.execute(
                insert(spacecraft)
                .values(id=identity, active_boot_id=boot)
                .on_conflict_do_nothing(index_elements=[spacecraft.c.id])
            )
            active = await connection.scalar(
                select(spacecraft.c.active_boot_id)
                .where(spacecraft.c.id == identity)
                .with_for_update()
            )
            existing = await connection.scalar(
                select(streams.c.boot_id).where(
                    streams.c.spacecraft_id == identity, streams.c.boot_id == boot
                )
            )
            if active != boot and existing is not None:
                raise ProtocolError("retired_boot")
            if active != boot:
                await connection.execute(
                    update(spacecraft)
                    .where(spacecraft.c.id == identity)
                    .values(active_boot_id=boot, last_received_at=None)
                )
            await connection.execute(
                insert(streams)
                .values(spacecraft_id=identity, boot_id=boot)
                .on_conflict_do_nothing()
            )
            row = (
                (
                    await connection.execute(
                        select(streams).where(
                            streams.c.spacecraft_id == identity,
                            streams.c.boot_id == boot,
                        )
                    )
                )
                .mappings()
                .one()
            )
            return (
                int(row["last_wire_sequence"]),
                int(row["last_telemetry_sequence"]),
                int(row["last_simulation_time_us"]),
            )

    async def save(self, message: Message) -> bool:
        return await self._retry(lambda: self._save(message))

    async def _save(self, message: Message) -> bool:
        identity = message["spacecraft_id"]
        boot = uuid.UUID(message["boot_id"])
        payload = message["payload"]
        sequence = payload["telemetry_sequence"]
        fingerprint = canonical_digest(payload)
        async with self._measured_save_transaction() as connection:
            active = await connection.scalar(
                select(spacecraft.c.active_boot_id)
                .where(spacecraft.c.id == identity)
                .with_for_update()
            )
            if active != boot:
                raise ProtocolError("inactive_boot")
            offset = (
                (
                    await connection.execute(
                        select(streams)
                        .where(
                            streams.c.spacecraft_id == identity,
                            streams.c.boot_id == boot,
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            result = await connection.execute(
                insert(telemetry)
                .values(
                    spacecraft_id=identity,
                    boot_id=boot,
                    telemetry_sequence=sequence,
                    wire_sequence=message["sequence"],
                    simulation_time_us=payload["simulation_time_us"],
                    sent_at=datetime.fromisoformat(
                        message["sent_at"].replace("Z", "+00:00")
                    ),
                    payload=payload,
                    fingerprint=fingerprint,
                )
                .on_conflict_do_nothing(constraint="uq_telemetry_identity")
                .returning(telemetry.c.received_at)
            )
            received = result.scalar_one_or_none()
            if received is None:
                previous = await connection.scalar(
                    select(telemetry.c.fingerprint).where(
                        telemetry.c.spacecraft_id == identity,
                        telemetry.c.boot_id == boot,
                        telemetry.c.telemetry_sequence == sequence,
                    )
                )
                if previous != fingerprint:
                    raise ProtocolError("conflicting_telemetry")
                return False
            if sequence > offset["last_telemetry_sequence"]:
                if payload["simulation_time_us"] <= offset["last_simulation_time_us"]:
                    raise ProtocolError("simulation_time_regressed")
                await connection.execute(
                    update(streams)
                    .where(
                        streams.c.spacecraft_id == identity, streams.c.boot_id == boot
                    )
                    .values(
                        last_telemetry_sequence=sequence,
                        last_wire_sequence=message["sequence"],
                        last_simulation_time_us=payload["simulation_time_us"],
                    )
                )
                await connection.execute(
                    update(spacecraft)
                    .where(spacecraft.c.id == identity)
                    .values(last_received_at=received, last_message_at=received)
                )
                from aegis_ground.health import evaluate_reading

                await evaluate_reading(
                    connection,
                    message,
                    received,
                    self.health_config,
                    offset["last_telemetry_sequence"],
                )
            return True

    @asynccontextmanager
    async def _measured_save_transaction(self) -> AsyncIterator[Any]:
        save_timing.set(None)
        entered = elapsed_time()
        async with self.engine.begin() as connection:
            transaction_started = elapsed_time()
            yield connection
        committed = elapsed_time()
        save_timing.set(
            {
                "checkout_seconds": transaction_started - entered,
                "transaction_seconds": committed - transaction_started,
            }
        )

    async def touch(
        self, identity: str, boot_id: str, collector_boot: str, connected: bool
    ) -> None:
        async def operation() -> None:
            query = update(spacecraft).where(
                spacecraft.c.id == identity,
                spacecraft.c.active_boot_id == uuid.UUID(boot_id),
            )
            if not connected:
                query = query.where(
                    spacecraft.c.collector_boot_id == uuid.UUID(collector_boot)
                )
            values: dict[str, Any] = {
                "connected": connected,
                "collector_boot_id": uuid.UUID(collector_boot),
            }
            if connected:
                values["last_message_at"] = func.clock_timestamp()
            async with self.engine.begin() as connection:
                await connection.execute(query.values(**values))

        await self._retry(operation)

    async def spacecraft(self, identity: str | None = None) -> list[Message]:
        query = select(spacecraft, func.clock_timestamp().label("observed_at"))
        query = query.order_by(spacecraft.c.id).limit(16)
        if identity is not None:
            query = query.where(spacecraft.c.id == identity)
        async with self.engine.connect() as connection:
            return [
                _freshness(dict(row))
                for row in (await connection.execute(query)).mappings()
            ]

    async def latest(self, identity: str) -> Message | None:
        query = (
            select(
                telemetry,
                spacecraft.c.connected,
                spacecraft.c.last_message_at,
                func.clock_timestamp().label("observed_at"),
            )
            .join(spacecraft, telemetry.c.spacecraft_id == spacecraft.c.id)
            .where(
                spacecraft.c.id == identity,
                telemetry.c.boot_id == spacecraft.c.active_boot_id,
            )
            .order_by(telemetry.c.telemetry_sequence.desc())
            .limit(1)
        )
        async with self.engine.connect() as connection:
            row = (await connection.execute(query)).mappings().one_or_none()
            return _freshness(_reading(dict(row))) if row is not None else None

    async def history(
        self,
        identity: str,
        limit: int,
        before: int | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[Message]:
        if not 1 <= limit <= 500 or (before is not None and before <= 0):
            raise ValueError("invalid_query_bounds")
        query = (
            select(telemetry)
            .where(telemetry.c.spacecraft_id == identity)
            .order_by(telemetry.c.id.desc())
            .limit(limit)
        )
        if before is not None:
            query = query.where(telemetry.c.id < before)
        if start is not None:
            query = query.where(telemetry.c.received_at >= start)
        if end is not None:
            query = query.where(telemetry.c.received_at < end)
        async with self.engine.connect() as connection:
            return [
                _reading(dict(row))
                for row in (await connection.execute(query)).mappings()
            ]


def _reading(row: dict[str, Any]) -> Message:
    return {key: value for key, value in row.items() if key != "fingerprint"}


def _freshness(row: Message) -> Message:
    now = row.pop("observed_at")
    last_message = row.get("last_message_at")
    received = row.get("last_received_at", row.get("received_at"))
    age = max(0.0, (now - received).total_seconds()) if received else None
    live_age = max(0.0, (now - last_message).total_seconds()) if last_message else None
    row["freshness"] = {
        "observed_at": now,
        "telemetry_age_seconds": age,
        "connection_age_seconds": live_age,
        "connection_status": (
            "connected"
            if row["connected"] and live_age is not None and live_age < 5
            else "stale"
            if row["connected"]
            else "disconnected"
        ),
        "telemetry_status": "unavailable"
        if age is None
        else "fresh"
        if age < 5
        else "stale",
    }
    return row
