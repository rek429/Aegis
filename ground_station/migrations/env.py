"""Explicit migration entry point; no credentials are stored in alembic.ini."""

from alembic import context
from sqlalchemy import create_engine

from aegis_ground.storage import metadata

url = context.config.attributes.get("url")
if url is None:
    raise ValueError(
        "Use python -m aegis_ground --migrate with explicit local configuration"
    )

engine = create_engine(
    url,
    hide_parameters=True,
    connect_args={
        "connect_timeout": 3,
        "options": "-c statement_timeout=10000 -c lock_timeout=1000",
    },
)
try:
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=metadata)
        with context.begin_transaction():
            context.run_migrations()
finally:
    engine.dispose()
