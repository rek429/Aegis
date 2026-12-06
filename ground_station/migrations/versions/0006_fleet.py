"""Add spacecraft registration without changing existing telemetry or operators."""

from alembic import op

revision = "0006_fleet"
down_revision = "0005_operators"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE spacecraft_profiles (
            id VARCHAR(32) PRIMARY KEY,
            name VARCHAR(64) NOT NULL,
            kind VARCHAR(16) NOT NULL CHECK (kind IN ('simulated', 'external')),
            simulation JSONB NOT NULL,
            token_digest VARCHAR(64) NOT NULL,
            desired_running BOOLEAN DEFAULT false NOT NULL,
            revision BIGINT DEFAULT 0 NOT NULL CHECK (revision >= 0),
            state VARCHAR(16) DEFAULT 'stopped' NOT NULL
                CHECK (state IN
                    ('stopped','starting','running','stopping','error','external')),
            error VARCHAR(64),
            owner VARCHAR(36),
            updated_at TIMESTAMPTZ DEFAULT clock_timestamp() NOT NULL,
            CHECK (kind = 'simulated' OR
                (desired_running = false AND simulation = '{}'::jsonb))
        )
    """)
    op.execute("""
        CREATE TABLE fleet_controller (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            owner VARCHAR(36) NOT NULL,
            heartbeat_at TIMESTAMPTZ NOT NULL
        )
    """)


def downgrade() -> None:
    op.drop_table("fleet_controller")
    op.drop_table("spacecraft_profiles")
