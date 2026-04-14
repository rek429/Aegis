"""Additive local operator tables; never persist bearer/session plaintext."""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    String,
    Table,
    func,
)
from sqlalchemy.dialects.postgresql import UUID

from aegis_ground.storage import metadata

operators = Table(
    "operators",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("username", String(32), nullable=False, unique=True),
    Column("password_hash", String(256), nullable=False),
    Column("role", String(16), nullable=False),
    Column("enabled", Boolean, nullable=False, server_default="true"),
    CheckConstraint(
        "role IN ('observer','operator','administrator')", name="ck_operator_role"
    ),
)
sessions = Table(
    "operator_sessions",
    metadata,
    Column("digest", String(64), primary_key=True),
    Column(
        "operator_id", UUID(as_uuid=True), ForeignKey("operators.id"), nullable=False
    ),
    Column("csrf_digest", String(64), nullable=False),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("revoked", Boolean, nullable=False, server_default="false"),
)
Index("ix_operator_sessions_user", sessions.c.operator_id)
Index("ix_operator_sessions_expiry", sessions.c.expires_at)
audit_events = Table(
    "security_audit",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("actor_id", UUID(as_uuid=True), ForeignKey("operators.id")),
    Column("event", String(40), nullable=False),
    Column("target", String(64), nullable=False),
    Column("outcome", String(40), nullable=False),
    Column(
        "recorded_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
)
Index("ix_security_audit_history", audit_events.c.id.desc())
throttle = Table(
    "security_throttle",
    metadata,
    Column("key", String(64), primary_key=True),
    Column("window_at", DateTime(timezone=True), nullable=False),
    Column("count", BigInteger, nullable=False),
)
command_actors = Table(
    "command_actors",
    metadata,
    Column(
        "command_id",
        UUID(as_uuid=True),
        ForeignKey("commands.command_id"),
        primary_key=True,
    ),
    Column(
        "operator_id", UUID(as_uuid=True), ForeignKey("operators.id"), nullable=False
    ),
)
