"""Private workspaces. Each starts with three senders and two sample apps, ready to try."""

from psycopg_pool import AsyncConnectionPool

from .vault import Vault, hash_token, new_token

SOURCES = [("stripe", "Stripe"), ("shopify", "Shopify"), ("github", "GitHub")]
UNSIGNED_SOURCE = ("generic", "Anything else")
SAMPLE_APPS = ["Storefront", "Ledger"]


async def create(pool: AsyncConnectionPool, vault: Vault, base_url: str) -> str:
    """Set up a workspace and return the token that opens it. Only its hash is stored."""
    token = new_token()
    async with pool.connection() as conn:
        made = await conn.execute(
            "INSERT INTO workspaces (token_hash) VALUES (%s) RETURNING id", (hash_token(token),)
        )
        workspace_id = (await made.fetchone())["id"]
        for kind, name in [*SOURCES, UNSIGNED_SOURCE]:
            secret = None if kind == "generic" else vault.lock("whsec_" + new_token())
            await conn.execute(
                "INSERT INTO sources (workspace_id, kind, name, url_key, secret)"
                " VALUES (%s, %s, %s, %s, %s)",
                (workspace_id, kind, name, new_token(), secret),
            )
        for name in SAMPLE_APPS:
            key = new_token()
            app = await conn.execute(
                "INSERT INTO destinations (workspace_id, name, url)"
                " VALUES (%s, %s, %s) RETURNING id",
                (workspace_id, name, f"{base_url}/sample-app/{key}"),
            )
            await conn.execute(
                "INSERT INTO sample_apps (destination_id, url_key) VALUES (%s, %s)",
                ((await app.fetchone())["id"], key),
            )
        await conn.execute(
            """
            INSERT INTO routes (source_id, destination_id)
            SELECT s.id, d.id FROM sources s JOIN destinations d USING (workspace_id)
            WHERE workspace_id = %s
            """,
            (workspace_id,),
        )
    return token


async def find(pool: AsyncConnectionPool, token: str) -> int | None:
    async with pool.connection() as conn:
        found = await conn.execute(
            "SELECT id FROM workspaces WHERE token_hash = %s", (hash_token(token),)
        )
        row = await found.fetchone()
        return row["id"] if row else None
