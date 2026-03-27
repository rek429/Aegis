"""Disposable PostgreSQL fixtures shared by persistence and recovery tests."""

import os
import time
import uuid

import pytest
from psycopg import sql
from psycopg.errors import ObjectInUse
from sqlalchemy import create_engine

from aegis_ground.storage import database_url, migrate


@pytest.fixture
def isolated_database():
    source = os.environ.get("AEGIS_TEST_DATABASE_URL")
    if not source:
        pytest.skip(
            "Set AEGIS_TEST_DATABASE_URL to an explicit aegis_test_ database URL"
        )
    url = database_url(source)
    if not url.database.startswith("aegis_test_"):
        pytest.fail("Refusing a non-test database", pytrace=False)
    name = "aegis_test_" + uuid.uuid4().hex
    admin = create_engine(
        url.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        hide_parameters=True,
        connect_args={"connect_timeout": 3},
    )
    try:
        with admin.connect() as connection:
            connection.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            )
        target = url.set(database=name)
        migrate(target)
        yield target
    finally:
        try:
            # Closed client sockets can remain visible briefly on the server.
            # Retry only this fixture-owned random database; never force sessions off.
            deadline = time.monotonic() + 3
            while True:
                try:
                    with admin.connect() as connection:
                        connection.connection.driver_connection.execute(
                            sql.SQL("DROP DATABASE IF EXISTS {}").format(
                                sql.Identifier(name)
                            )
                        )
                    break
                except ObjectInUse:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
        finally:
            admin.dispose()
