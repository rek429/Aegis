"""Add durable health alerts and lifecycle evidence; preserve telemetry and commands."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0004_alerts"
down_revision = "0003_commands"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "alerts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "spacecraft_id",
            sa.String(32),
            sa.ForeignKey("spacecraft.id"),
            nullable=False,
        ),
        sa.Column("fault_type", sa.String(40), nullable=False),
        sa.Column("subsystem", sa.String(24), nullable=False),
        sa.Column("severity", sa.String(10), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("boot_id", UUID(as_uuid=True), nullable=False),
        sa.Column("evidence", JSONB, nullable=False),
        sa.Column("recovery", JSONB),
        sa.CheckConstraint(
            "status IN ('active','acknowledged','resolved')", name="ck_alert_status"
        ),
        sa.CheckConstraint(
            "severity IN ('warning','critical')", name="ck_alert_severity"
        ),
    )
    op.create_index(
        "uq_alert_open",
        "alerts",
        ["spacecraft_id", "fault_type"],
        unique=True,
        postgresql_where=sa.text("status <> 'resolved'"),
    )
    op.create_index(
        "ix_alert_history", "alerts", ["spacecraft_id", sa.text("detected_at DESC")]
    )
    op.create_table(
        "alert_events",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "alert_id", UUID(as_uuid=True), sa.ForeignKey("alerts.id"), nullable=False
        ),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence", JSONB, nullable=False),
        sa.Column(
            "command_id", UUID(as_uuid=True), sa.ForeignKey("commands.command_id")
        ),
    )
    op.create_index("ix_alert_events", "alert_events", ["alert_id", "id"])


def downgrade() -> None:
    op.drop_table("alert_events")
    op.drop_table("alerts")
