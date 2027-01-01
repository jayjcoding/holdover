"""Postgres access: the connection pool and schema migrations."""

import logging
import time
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

log = logging.getLogger("holdover.db")

# Supabase's free plan allows 15 connections. During a deploy the old and the new version run side
# by side, so both sets have to fit, with one to spare for migrating.
MOST_CONNECTIONS = 15
WEB_CONNECTIONS = 4
WORKER_CONNECTIONS = 3
CLOSE_IDLE_AFTER_S = 60
KEEP_TRYING_S = 90  # to reach the database when starting

MIGRATIONS = Path(__file__).parent / "migrations"
MIGRATION_LOCK = 7_210_431  # any fixed number; stops two processes migrating at once


def make_pool(
    database_url: str, max_size: int, remember_queries: bool = False
) -> AsyncConnectionPool:
    """`remember_queries` sends the text of a repeated query once per connection, then only its
    name. The worker asks for work twice a second, and sending 4 KB each time would use up the
    5 GB a month that a free server may send. It needs a pooler in session mode."""
    return AsyncConnectionPool(
        database_url,
        min_size=1,
        max_size=max_size,
        max_idle=CLOSE_IDLE_AFTER_S,
        timeout=5,  # better to refuse an event quickly than to leave the sender hanging
        kwargs={"row_factory": dict_row, "prepare_threshold": 2 if remember_queries else None},
        check=AsyncConnectionPool.check_connection,
        open=False,
    )


def migrate(database_url: str) -> list[str]:
    """Apply any new files in migrations/, in name order. Returns the ones applied."""
    applied = []
    with _connect(database_url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS migrations"
            " (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {row[0] for row in conn.execute("SELECT name FROM migrations")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name not in done:
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO migrations (name) VALUES (%s)", (path.name,))
                applied.append(path.name)
    return applied


def _connect(database_url: str) -> psycopg.Connection:
    """The version we are replacing may still hold every connection, so do not give up at once."""
    give_up_at, wait = time.monotonic() + KEEP_TRYING_S, 1
    while True:
        try:
            return psycopg.connect(database_url)
        except psycopg.OperationalError as error:
            if time.monotonic() + wait > give_up_at:
                raise
            log.warning("No database yet, trying again in %ss: %s", wait, _last_line(error))
            time.sleep(wait)
            wait = min(10, wait * 2)


def _last_line(error: Exception) -> str:
    return (str(error).strip().splitlines() or [type(error).__name__])[-1]
