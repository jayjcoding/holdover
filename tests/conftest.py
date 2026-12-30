"""Tests run against a real Postgres, in a schema of their own that is dropped afterwards."""

import asyncio
import os
import uuid

import httpx
import psycopg
import pytest

from holdover import db, web, workspaces
from holdover.vault import Vault

SERVER = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://postgres:holdover@127.0.0.1:55432/holdover"
)
APP_SECRET = "test-secret"


@pytest.fixture(scope="session")
def database_url():
    schema = f"test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(SERVER, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
        url = f"{SERVER}?options=-csearch_path%3D{schema}"
        db.migrate(url)
        yield url
        conn.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture
def run(database_url, monkeypatch):
    """Run an async test body with the web app started and a fresh workspace."""
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("APP_SECRET", APP_SECRET)
    monkeypatch.setenv("BASE_URL", "http://holdover.test")

    def runner(body):
        async def wrapped():
            async with web.lifespan(web.app):
                transport = httpx.ASGITransport(app=web.app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://holdover.test"
                ) as client:
                    space = await Space.create(web.app.state.pool, client)
                    await body(space)

        asyncio.run(wrapped())

    return runner


class Space:
    """One workspace, with shortcuts for looking inside it."""

    @classmethod
    async def create(cls, pool, client):
        self = cls()
        self.pool, self.client, self.vault = pool, client, Vault(APP_SECRET)
        self.token = await workspaces.create(pool, self.vault, "http://holdover.test")
        self.id = await workspaces.find(pool, self.token)
        rows = await self.rows(
            "SELECT * FROM sources WHERE workspace_id = %s AND NOT is_sample", self.id
        )
        self.sources = {row["kind"]: row for row in rows}
        rows = await self.rows("SELECT * FROM destinations WHERE workspace_id = %s", self.id)
        self.apps = {row["name"]: row["id"] for row in rows}
        return self

    def address(self, kind):
        return f"/in/{self.sources[kind]['url_key']}"

    def secret(self, kind):
        return self.vault.unlock(self.sources[kind]["secret"])

    async def rows(self, query, *values):
        async with self.pool.connection() as conn:
            result = await conn.execute(query, values)
            return await result.fetchall() if result.description else []

    async def count_events(self):
        rows = await self.rows("SELECT count(*) AS n FROM events WHERE workspace_id = %s", self.id)
        return rows[0]["n"]

    async def deliveries(self, app):
        return await self.rows(
            "SELECT * FROM deliveries WHERE destination_id = %s ORDER BY id", self.apps[app]
        )
