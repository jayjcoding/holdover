import asyncio
import shutil
import uuid

import psycopg
import pytest
from conftest import SERVER

from holdover import db, delivery


def test_two_versions_fit_in_the_database_during_a_deploy():
    one_version = db.WEB_CONNECTIONS + db.WORKER_CONNECTIONS
    assert 2 * one_version + 1 <= db.MOST_CONNECTIONS


def test_the_worker_does_not_send_the_same_long_query_over_and_over(database_url):
    """It looks for work every second, and the free server was stopped for sending too much."""

    async def body():
        async with db.make_pool(database_url, 1, remember_queries=True) as pool:
            for _ in range(4):
                await delivery.claim(pool, 1)
            async with pool.connection() as conn:
                known = await conn.execute("SELECT statement FROM pg_prepared_statements")
                return [row["statement"] for row in await known.fetchall()]

    assert any("waiting AS" in statement for statement in asyncio.run(body()))


def test_starting_waits_for_a_busy_database(database_url, monkeypatch):
    waits, connect = [], psycopg.connect

    def busy_twice(url):
        if len(waits) < 2:
            raise psycopg.OperationalError("max clients reached in session mode")
        return connect(url)

    monkeypatch.setattr(db.time, "sleep", waits.append)
    monkeypatch.setattr(db.psycopg, "connect", busy_twice)
    assert db.migrate(database_url) == []
    assert waits == [1, 2]


def test_starting_gives_up_in_the_end(monkeypatch):
    def never(url):
        raise psycopg.OperationalError("nobody there")

    monkeypatch.setattr(db, "KEEP_TRYING_S", 0)
    monkeypatch.setattr(db.psycopg, "connect", never)
    with pytest.raises(psycopg.OperationalError):
        db.migrate("postgresql://nowhere")


@pytest.fixture
def old_database(tmp_path, monkeypatch):
    """A database from before migration 006, and a way to bring it up to date."""
    schema = f"test_{uuid.uuid4().hex[:12]}"
    url = f"{SERVER}?options=-csearch_path%3D{schema}"
    for path in db.MIGRATIONS.glob("*.sql"):
        if path.name < "006":
            shutil.copy(path, tmp_path)
    with psycopg.connect(SERVER, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
        with monkeypatch.context() as earlier:
            earlier.setattr(db, "MIGRATIONS", tmp_path)
            db.migrate(url)
        yield url
        conn.execute(f"DROP SCHEMA {schema} CASCADE")


def test_upgrading_never_lets_an_app_get_more_than_its_limit(old_database):
    # (limit, temporary limit while easing back in) before and after
    cases = {
        "normal": ((5, None), (5, None)),
        "easing in": ((5, 3), (5, 3)),
        "above the new limit": ((50, None), (10, None)),
        "above it, easing in": ((50, 4), (10, 4)),
        "easing in above it": ((50, 20), (10, None)),
    }
    with psycopg.connect(old_database, autocommit=True) as conn:
        conn.execute("INSERT INTO workspaces (token_hash) VALUES ('x')")
        for name, (before, _) in cases.items():
            conn.execute(
                "INSERT INTO destinations (workspace_id, name, url, max_in_flight, slots_now)"
                " SELECT id, %s, 'https://shop.example.com', %s, %s FROM workspaces",
                (name, *before),
            )
        db.migrate(old_database)
        after = conn.execute("SELECT name, max_in_flight, slots_now FROM destinations").fetchall()
    assert {name: tuple(slots) for name, *slots in after} == {n: c[1] for n, c in cases.items()}
