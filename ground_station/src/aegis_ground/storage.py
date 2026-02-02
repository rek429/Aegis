"""Minimal durable telemetry store with transactional boot/state boundaries."""

import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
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
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aegis_ground.protocol import Checkpoint, Message, ProtocolError, canonical_digest

metadata = MetaData()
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
    def __init__(self, value: str | URL) -> None:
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
            return revision == "0001_telemetry"

    async def begin_stream(self, identity: str, boot_id: str) -> Checkpoint:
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
        identity = message["spacecraft_id"]
        boot = uuid.UUID(message["boot_id"])
        payload = message["payload"]
        sequence = payload["telemetry_sequence"]
        fingerprint = canonical_digest(payload)
        async with self.engine.begin() as connection:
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
                    .values(last_received_at=received)
                )
            return True

    async def spacecraft(self, identity: str | None = None) -> list[Message]:
        query = select(spacecraft).order_by(spacecraft.c.id).limit(16)
        if identity is not None:
            query = query.where(spacecraft.c.id == identity)
        async with self.engine.connect() as connection:
            return [dict(row) for row in (await connection.execute(query)).mappings()]

    async def latest(self, identity: str) -> Message | None:
        query = (
            select(telemetry)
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
            return _reading(dict(row)) if row is not None else None

    async def history(
        self, identity: str, limit: int, before: int | None = None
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
        async with self.engine.connect() as connection:
            return [
                _reading(dict(row))
                for row in (await connection.execute(query)).mappings()
            ]


def _reading(row: dict[str, Any]) -> Message:
    return {key: value for key, value in row.items() if key != "fingerprint"}
