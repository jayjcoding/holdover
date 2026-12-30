"""The web process: receives events and serves the pages."""

import logging
from contextlib import asynccontextmanager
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
from psycopg_pool import PoolTimeout
from starlette.exceptions import HTTPException

from . import (
    config,
    db,
    incident_pages,
    push,
    receiving,
    sandbox,
    screens,
    setup,
    workspaces,
)
from .access import COOKIE, COOKIE_AGE_S, same_site, templates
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
    app.state.pool = db.make_pool(settings.database_url, max_size=10)
    await app.state.pool.open()
    app.state.client = httpx.AsyncClient(timeout=30, trust_env=False)
    yield
    await app.state.client.aclose()
    await app.state.pool.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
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
    limit = request.app.state.settings.max_body_bytes
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return JSONResponse({"error": f"Larger than {limit} bytes. Not stored."}, 413)
    raw_headers = [(n.decode("latin-1"), v.decode("latin-1")) for n, v in request.headers.raw]
    try:
        stored = await receiving.receive(
            request.app.state.pool, request.app.state.vault, url_key, raw_headers, bytes(body)
        )
    except receiving.UnknownSource:
        return JSONResponse({"error": "No source has this address."}, 404)
    except receiving.BadSignature as refused:
        await receiving.count_refusal(request.app.state.pool, refused.args[0])
        return JSONResponse({"error": "The signature does not match. Not stored."}, 401)
    except (psycopg.OperationalError, PoolTimeout):
        # Never 200 for something we did not keep. Most senders will try again.
        log.exception("Could not store an event")
        return JSONResponse({"error": "Could not store this. Send it again."}, 503)
    return {"id": stored.event_id, "duplicate": stored.duplicate}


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
        return RedirectResponse("/", 303)
    response = RedirectResponse("/", 303, headers={"referrer-policy": "no-referrer"})
    response.set_cookie(
        COOKIE,
        token,
        max_age=COOKIE_AGE_S,
        httponly=True,
        samesite="lax",
        secure=request.app.state.settings.base_url.startswith("https://"),
    )
    return response
