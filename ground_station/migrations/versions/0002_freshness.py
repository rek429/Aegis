"""Persist connection evidence separately from last durable telemetry."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002_freshness"
down_revision = "0001_telemetry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "spacecraft",
        sa.Column("connected", sa.Boolean, nullable=False, server_default="false"),
    )
    op.add_column(
        "spacecraft", sa.Column("collector_boot_id", postgresql.UUID(as_uuid=True))
    )
    op.add_column(
        "spacecraft", sa.Column("last_message_at", sa.DateTime(timezone=True))
    )


def downgrade() -> None:
    for name in ("last_message_at", "collector_boot_id", "connected"):
        op.drop_column("spacecraft", name)
