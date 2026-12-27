"""Settings, read once from the environment."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    app_secret: str
    base_url: str
    port: int
    max_body_bytes: int = 25 * 1024 * 1024  # GitHub's own cap


def load() -> Settings:
    port = int(os.environ.get("PORT", "8000"))
    base_url = (
        os.environ.get("BASE_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")  # set by Render
        or f"http://127.0.0.1:{port}"
    )
    missing = [name for name in ("DATABASE_URL", "APP_SECRET") if not os.environ.get(name)]
    if missing:
        raise SystemExit(f"Set {' and '.join(missing)} first. See README.md.")
    return Settings(
        database_url=os.environ["DATABASE_URL"],
        app_secret=os.environ["APP_SECRET"],
        base_url=base_url.rstrip("/"),
        port=port,
    )
