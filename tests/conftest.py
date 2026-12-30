from __future__ import annotations

import os
import re
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest
from psycopg.conninfo import make_conninfo

from storage.queries import ReadStorage
from storage.writers import Storage
from web import create_app

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


@pytest.fixture
def app(monkeypatch):
    """The site on generated data."""
    monkeypatch.setenv("OVERSEER_MOCK", "1")
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret")
    monkeypatch.delenv("OVERSEER_PROXY_HOPS", raising=False)
    monkeypatch.delenv("OVERSEER_SECURE_COOKIES", raising=False)
    app = create_app()
    app.config["TESTING"] = True
    return app


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
async def database():
    """A connection to an empty schema of its own, dropped afterwards."""
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("TEST_DATABASE_URL is required for the database tests")
    schema = f"test_{uuid4().hex}"
    connection = await asyncpg.connect(dsn, server_settings={"search_path": schema})
    await connection.execute(f"CREATE SCHEMA {schema}")
    yield connection
    await connection.execute(f"DROP SCHEMA {schema} CASCADE")
    await connection.close()


@pytest.fixture
def storage(database):
    """The scheduler's writer, on that connection."""
    storage = Storage("")
    storage._pool = database
    return storage


@pytest.fixture
async def ready_made(database):
    """That connection on TimescaleDB, for what it keeps ready made: `add` makes a table
    as one migration does and runs a second one on it, and `store` reads as the site does."""
    if not await database.fetchval("SELECT count(*) FROM pg_extension WHERE extname = 'timescaledb'"):
        pytest.skip("needs TimescaleDB")
    path = f"{await database.fetchval('SELECT current_schema')},public"
    await database.execute(f"SET search_path TO {path}")

    async def add(table: str, made_by: str, migration: str) -> None:
        [create] = re.findall(rf"^CREATE TABLE IF NOT EXISTS {table} .*?^\);", (MIGRATIONS / made_by).read_text(), re.S | re.M)
        await database.execute(f"{create} SELECT create_hypertable('{table}', 'ts');")
        for statement in (MIGRATIONS / migration).read_text().split(";"):
            if statement.strip():
                await database.execute(statement)

    store = ReadStorage(make_conninfo(os.environ["TEST_DATABASE_URL"], options=f"-csearch_path={path}"), max_size=1)
    yield SimpleNamespace(add=add, store=store)
    store._pool.close()
