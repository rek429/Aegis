"""Create the minimal spacecraft, stream and telemetry schema."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_telemetry"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "spacecraft",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("active_boot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "registered_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.clock_timestamp(),
        ),
        sa.Column("last_received_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "stream_offsets",
        sa.Column(
            "spacecraft_id",
            sa.String(32),
            sa.ForeignKey("spacecraft.id"),
            primary_key=True,
        ),
        sa.Column("boot_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "last_telemetry_sequence", sa.BigInteger, nullable=False, server_default="0"
        ),
        sa.Column(
            "last_wire_sequence", sa.BigInteger, nullable=False, server_default="0"
        ),
        sa.Column(
            "last_simulation_time_us", sa.BigInteger, nullable=False, server_default="0"
        ),
    )
    op.create_table(
        "telemetry",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "spacecraft_id",
            sa.String(32),
            sa.ForeignKey("spacecraft.id"),
            nullable=False,
        ),
        sa.Column("boot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("telemetry_sequence", sa.BigInteger, nullable=False),
        sa.Column("wire_sequence", sa.BigInteger, nullable=False),
        sa.Column("simulation_time_us", sa.BigInteger, nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.clock_timestamp(),
        ),
        sa.Column("payload", postgresql.JSONB, nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.UniqueConstraint(
            "spacecraft_id",
            "boot_id",
            "telemetry_sequence",
            name="uq_telemetry_identity",
        ),
        sa.CheckConstraint(
            "telemetry_sequence BETWEEN 1 AND 9007199254740991",
            name="ck_telemetry_sequence",
        ),
        sa.CheckConstraint(
            "wire_sequence BETWEEN 1 AND 9007199254740991", name="ck_wire_sequence"
        ),
        sa.CheckConstraint(
            "simulation_time_us BETWEEN 1 AND 31536000000000", name="ck_simulation_time"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(payload) = 'object'", name="ck_payload_object"
        ),
    )
    op.create_index(
        "ix_telemetry_history", "telemetry", ["spacecraft_id", sa.text("id DESC")]
    )
    op.create_index(
        "ix_telemetry_latest",
        "telemetry",
        ["spacecraft_id", "boot_id", sa.text("telemetry_sequence DESC")],
    )


def downgrade() -> None:
    op.drop_table("telemetry")
    op.drop_table("stream_offsets")
    op.drop_table("spacecraft")
