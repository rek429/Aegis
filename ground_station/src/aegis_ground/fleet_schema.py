"""Local spacecraft profiles, separate from observed telemetry and boot state."""

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Integer,
    String,
    Table,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB

from aegis_ground.storage import metadata

profiles = Table(
    "spacecraft_profiles",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("name", String(64), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("simulation", JSONB, nullable=False),
    Column("token_digest", String(64), nullable=False),
    Column("desired_running", Boolean, nullable=False, server_default="false"),
    Column("revision", BigInteger, nullable=False, server_default="0"),
    Column("state", String(16), nullable=False, server_default="stopped"),
    Column("error", String(64), nullable=True),
    Column("owner", String(36), nullable=True),
    Column(
        "updated_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
)
controller = Table(
    "fleet_controller",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("owner", String(36), nullable=False),
    Column("heartbeat_at", DateTime(timezone=True), nullable=False),
)
