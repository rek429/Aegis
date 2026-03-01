"""Add durable command intents, potentially-sent attempts and transition evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0003_commands"
down_revision = "0002_freshness"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "commands",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("command_id", UUID(as_uuid=True), nullable=False, unique=True),
        sa.Column(
            "spacecraft_id",
            sa.String(32),
            sa.ForeignKey("spacecraft.id"),
            nullable=False,
        ),
        sa.Column("target_boot_id", UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(32), nullable=False),
        sa.Column("arguments", JSONB, nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("status_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason_code", sa.String(64)),
        sa.Column("result", JSONB),
        sa.Column("owner_boot_id", UUID(as_uuid=True)),
        sa.Column("attempt_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("first_sent_at", sa.DateTime(timezone=True)),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("outcome_deadline", sa.DateTime(timezone=True)),
        sa.Column("late_result", sa.Boolean, nullable=False, server_default="false"),
        sa.CheckConstraint(
            "status IN ('queued','sent','accepted','applied',"
            "'rejected','timed_out','unknown')",
            name="ck_command_status",
        ),
        sa.CheckConstraint("attempt_count BETWEEN 0 AND 3", name="ck_command_attempts"),
        sa.CheckConstraint(
            "expires_at > created_at AND "
            "expires_at <= created_at + interval '60 seconds'",
            name="ck_command_lifetime",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(arguments) = 'object'", name="ck_command_arguments"
        ),
    )
    op.create_index(
        "ix_commands_dispatch", "commands", ["spacecraft_id", "status", "id"]
    )
    op.create_table(
        "command_attempts",
        sa.Column("attempt_id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "command_id",
            UUID(as_uuid=True),
            sa.ForeignKey("commands.command_id"),
            nullable=False,
        ),
        sa.Column("ordinal", sa.Integer, nullable=False),
        sa.Column("collector_boot_id", UUID(as_uuid=True), nullable=False),
        sa.Column("prepared_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("socket_written_at", sa.DateTime(timezone=True)),
        sa.Column("wire_sequence", sa.BigInteger),
        sa.UniqueConstraint("command_id", "ordinal", name="uq_command_attempt_ordinal"),
        sa.CheckConstraint("ordinal BETWEEN 1 AND 3", name="ck_attempt_ordinal"),
    )
    op.create_table(
        "command_events",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "command_id",
            UUID(as_uuid=True),
            sa.ForeignKey("commands.command_id"),
            nullable=False,
        ),
        sa.Column("from_status", sa.String(16)),
        sa.Column("to_status", sa.String(16), nullable=False),
        sa.Column("reason_code", sa.String(64)),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("details", JSONB, nullable=False),
    )
    op.create_index(
        "ix_command_events_identity", "command_events", ["command_id", "id"]
    )


def downgrade() -> None:
    for table in ("command_events", "command_attempts", "commands"):
        op.drop_table(table)
