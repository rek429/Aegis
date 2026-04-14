"""Add operator identity, server sessions, bounded throttles and durable audit."""

from alembic import op

revision = "0005_operators"
down_revision = "0004_alerts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Frozen DDL: later application metadata changes must not alter this revision.
    op.execute("""
        CREATE TABLE operators (
            id UUID PRIMARY KEY,
            username VARCHAR(32) NOT NULL UNIQUE,
            password_hash VARCHAR(256) NOT NULL,
            role VARCHAR(16) NOT NULL,
            enabled BOOLEAN DEFAULT true NOT NULL,
            CONSTRAINT ck_operator_role
                CHECK (role IN ('observer','operator','administrator'))
        )
    """)
    op.execute("""
        CREATE TABLE operator_sessions (
            digest VARCHAR(64) PRIMARY KEY,
            operator_id UUID NOT NULL REFERENCES operators(id),
            csrf_digest VARCHAR(64) NOT NULL,
            created_at TIMESTAMPTZ DEFAULT clock_timestamp() NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            revoked BOOLEAN DEFAULT false NOT NULL
        )
    """)
    op.create_index("ix_operator_sessions_user", "operator_sessions", ["operator_id"])
    op.create_index("ix_operator_sessions_expiry", "operator_sessions", ["expires_at"])
    op.execute("""
        CREATE TABLE security_audit (
            id BIGSERIAL PRIMARY KEY,
            actor_id UUID REFERENCES operators(id),
            event VARCHAR(40) NOT NULL,
            target VARCHAR(64) NOT NULL,
            outcome VARCHAR(40) NOT NULL,
            recorded_at TIMESTAMPTZ DEFAULT clock_timestamp() NOT NULL
        )
    """)
    op.execute("CREATE INDEX ix_security_audit_history ON security_audit (id DESC)")
    op.execute("""
        CREATE TABLE security_throttle (
            key VARCHAR(64) PRIMARY KEY,
            window_at TIMESTAMPTZ NOT NULL,
            count BIGINT NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE command_actors (
            command_id UUID PRIMARY KEY REFERENCES commands(command_id),
            operator_id UUID NOT NULL REFERENCES operators(id)
        )
    """)


def downgrade() -> None:
    for table in (
        "command_actors",
        "security_throttle",
        "security_audit",
        "operator_sessions",
        "operators",
    ):
        op.drop_table(table)
