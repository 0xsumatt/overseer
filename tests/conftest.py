from __future__ import annotations

import os
from uuid import uuid4

import asyncpg
import pytest

from storage.writers import Storage
from web import create_app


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
