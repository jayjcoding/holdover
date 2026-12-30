"""The web process: receives events and serves the pages."""

import asyncio
import logging
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

import httpx
import psycopg
from fastapi import Depends, FastAPI, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from starlette.exceptions import HTTPException

from . import (
    config,
    db,
    gaps,
    incident_pages,
    push,
    receiving,
    sandbox,
    screens,
    setup,
    workspaces,
)
from .access import COOKIE, SafeHeaders, let_in, same_site, templates, visitor
from .limits import MOST_BODY_BYTES, MOST_BYTES_IN_HAND, Limits, Tally
from .screens import WORKER_SILENT_AFTER_S, worker_silent_for
from .vault import Vault

log = logging.getLogger("holdover.web")
HERE = Path(__file__).parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = config.load()
    app.state.settings = settings
    app.state.vault = Vault(settings.app_secret)
    app.state.push_key = push.Signer(settings.app_secret).public
    app.state.pool = db.make_pool(settings.database_url, max_size=db.WEB_CONNECTIONS)
    await app.state.pool.open()
    app.state.client = httpx.AsyncClient(timeout=30, trust_env=False)
    app.state.limits = Limits()
    app.state.tally = Tally(partial(receiving.turned_back, app.state.pool))
    beating = asyncio.create_task(_beat(app.state.pool))
    yield
    beating.cancel()
    await app.state.tally.finish()
    await app.state.client.aclose()
    await app.state.pool.close()


async def _beat(pool: AsyncConnectionPool) -> None:
    """Leaves a mark while we can store events, so that a gap can be admitted to afterwards."""
    while True:
        try:
            await gaps.beat(pool)
        except Exception:
            log.warning("No sign of life could be stored")  # the gap will show it
        await asyncio.sleep(gaps.BEAT_EVERY_S)


DEAD_LINK = (
    "This private link does not open a workspace. Part of it may be missing, or it was replaced"
    " with a new one in Setup. Workspaces that nobody has opened for 60 days are deleted."
)

app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SafeHeaders)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
for part in (screens, incident_pages, setup, sandbox):
    app.include_router(part.router)


@app.exception_handler(HTTPException)
async def explain(request: Request, error: HTTPException):
    """Our own errors as a page with a way back, not a line of JSON."""
    if error.status_code < 400 or "hx-request" in request.headers:
        return PlainTextResponse("", error.status_code, headers=error.headers)
    words = "There is nothing at this address." if error.detail == "Not Found" else error.detail
    return templates.TemplateResponse(
        request, "problem.html", {"words": words}, error.status_code, headers=error.headers
    )


# Receiving


@app.post("/in/{url_key}")
async def receive_event(request: Request, url_key: str):
    limits, tally = request.app.state.limits, request.app.state.tally
    size = 0
    chunks = []
    try:
        async for chunk in request.stream():
            size += len(chunk)
            limits.bytes_in_hand += len(chunk)
            if size > MOST_BODY_BYTES:
                tally.add(url_key, "too_big")
                return _not_taken(f"Larger than {MOST_BODY_BYTES:,} bytes.", 413)
            if limits.bytes_in_hand > MOST_BYTES_IN_HAND:
                return _not_taken("Busy. Send it again.", 503, retry_after_s=30)
            chunks.append(chunk)
        if not (limits.events.allow(url_key) and limits.bytes.allow(url_key, size)):
            tally.add(url_key, "too_fast")
            return _not_taken("Too many at once. Send it again.", 429, retry_after_s=60)
        return await _take(request, url_key, b"".join(chunks))
    finally:
        limits.bytes_in_hand -= size


async def _take(request: Request, url_key: str, body: bytes):
    pool = request.app.state.pool
    raw_headers = [(n.decode("latin-1"), v.decode("latin-1")) for n, v in request.headers.raw]
    try:
        stored = await receiving.receive(pool, request.app.state.vault, url_key, raw_headers, body)
    except receiving.UnknownSource:
        return _not_taken("No source has this address.", 404)
    except receiving.BadSignature as refused:
        await receiving.keep_aside(pool, refused.args[0], raw_headers, body)
        return _not_taken("The signature does not match.", 401)
    except receiving.Full:
        request.app.state.tally.add(url_key, "full")
        return _not_taken("This workspace is full. Send it again.", 429, retry_after_s=3600)
    except (psycopg.Error, PoolTimeout):
        # Never 200 for something we did not keep. Most senders will try again.
        log.exception("Could not store an event")
        return _not_taken("Could not store this. Send it again.", 503, retry_after_s=30)
    return {"id": stored.event_id, "duplicate": stored.duplicate}


def _not_taken(why: str, status: int, retry_after_s: int | None = None) -> JSONResponse:
    headers = {"retry-after": str(retry_after_s)} if retry_after_s else None
    return JSONResponse({"error": why, "stored": False}, status, headers)


@app.get("/in/{url_key}")
async def explain_address(url_key: str):
    return PlainTextResponse("This address receives events by POST. Paste it into the sender.")


# Health


@app.api_route("/alive", methods=["GET", "HEAD"])
async def alive():
    """For the host: is this process up? Deliberately ignores the database."""
    return PlainTextResponse("ok")


@app.api_route("/healthz", methods=["GET", "HEAD"])
async def healthz(request: Request):
    """For the outside pinger: are receiving and delivering both working?"""
    try:
        silent_s = await worker_silent_for(request.app.state.pool)
    except (psycopg.OperationalError, PoolTimeout):
        return JSONResponse({"database": "down", "worker": "unknown"}, 503)
    working = silent_s is not None and silent_s < WORKER_SILENT_AFTER_S
    return JSONResponse(
        {"database": "ok", "worker": "ok" if working else "silent"}, 200 if working else 503
    )


# Front door


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    token = request.cookies.get(COOKIE)
    workspace_id = await workspaces.find(request.app.state.pool, token) if token else None
    if workspace_id is None:
        return templates.TemplateResponse(request, "welcome.html")
    return await screens.home(request, workspace_id)


@app.post("/start", dependencies=[Depends(same_site)])
async def start(request: Request):
    state = request.app.state
    limits = state.limits
    if not (limits.new_workspaces.allow(visitor(request)) and limits.all_new_workspaces.allow("")):
        raise HTTPException(429, "Too many new workspaces at once. Try again in a few minutes.")
    token = await workspaces.create(state.pool, state.vault, state.settings.base_url)
    return RedirectResponse(f"/w/{token}", 303)


@app.get("/sw.js")
async def service_worker():
    """At the top, not under /static, because a browser lets it act only on paths beside it."""
    return FileResponse(HERE / "static/sw.js", headers={"cache-control": "no-cache"})


@app.get("/manifest.webmanifest")
async def manifest(request: Request):
    """What a phone needs to add this to its home screen, which an iPhone asks for before it
    allows notifications. An app added there may not share the browser's cookies, so it opens
    with the private link."""
    token = request.cookies.get(COOKIE)
    known = token and await workspaces.find(request.app.state.pool, token)
    icons = [
        {"src": f"/static/icon-{size}.png", "sizes": f"{size}x{size}", "type": "image/png"}
        for size in (192, 512)
    ]
    return JSONResponse(
        {
            "name": "Holdover",
            "start_url": f"/w/{token}" if known else "/",
            "scope": "/",
            "display": "standalone",
            "background_color": "#f2f5f4",
            "theme_color": "#f2f5f4",
            "icons": icons,
        },
        media_type="application/manifest+json",
        headers={"cache-control": "no-store"},
    )


@app.get("/w/{token}")
async def open_workspace(request: Request, token: str):
    """Swap the secret link for a cookie, so the secret does not stay in the address bar."""
    if await workspaces.find(request.app.state.pool, token) is None:
        raise HTTPException(404, DEAD_LINK)
    response = RedirectResponse("/", 303, headers={"referrer-policy": "no-referrer"})
    let_in(request, response, token)
    return response
