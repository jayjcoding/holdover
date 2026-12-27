"""Postgres access: the connection pool and schema migrations."""

from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

MIGRATIONS = Path(__file__).parent / "migrations"
MIGRATION_LOCK = 7_210_431  # any fixed number; stops two processes migrating at once


def make_pool(database_url: str, max_size: int) -> AsyncConnectionPool:
    return AsyncConnectionPool(
        database_url,
        min_size=1,
        max_size=max_size,
        timeout=5,  # better to refuse an event quickly than to leave the sender hanging
        kwargs={"row_factory": dict_row, "prepare_threshold": None},  # safe behind a pooler
        check=AsyncConnectionPool.check_connection,
        open=False,
    )


def migrate(database_url: str) -> list[str]:
    """Apply any new files in migrations/, in name order. Returns the ones applied."""
    applied = []
    with psycopg.connect(database_url) as conn:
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
