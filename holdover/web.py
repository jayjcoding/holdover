"""The web process: receives events and serves the pages."""

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import httpx
import psycopg
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg_pool import PoolTimeout

from . import config, db, receiving, samples, senders, workspaces
from .vault import Vault

log = logging.getLogger("holdover.web")

HERE = Path(__file__).parent
COOKIE = "holdover"
COOKIE_AGE_S = 60 * 60 * 24 * 60
WORKER_SILENT_AFTER_S = 30
SLOW_ANSWER_S = 15  # longer than the 10 seconds we wait
SAMPLE_MODES = {"works": 200, "fails": 500, "slow": 200}
MODE_WORDS = {"works": "Works", "fails": "Fails", "slow": "Too slow"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = config.load()
    app.state.settings = settings
    app.state.vault = Vault(settings.app_secret)
    app.state.pool = db.make_pool(settings.database_url, max_size=10)
    await app.state.pool.open()
    app.state.client = httpx.AsyncClient(timeout=30, trust_env=False)
    yield
    await app.state.client.aclose()
    await app.state.pool.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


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
    except receiving.BadSignature:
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
        silent_s = await _worker_silent_for(request.app.state.pool)
    except (psycopg.OperationalError, PoolTimeout):
        return JSONResponse({"database": "down", "worker": "unknown"}, 503)
    working = silent_s is not None and silent_s < WORKER_SILENT_AFTER_S
    return JSONResponse(
        {"database": "ok", "worker": "ok" if working else "silent"}, 200 if working else 503
    )


async def _worker_silent_for(pool) -> float | None:
    async with pool.connection() as conn:
        beat = await conn.execute(
            "SELECT extract(epoch FROM now() - seen_at)::float AS s"
            " FROM heartbeats WHERE name = 'worker'"
        )
        row = await beat.fetchone()
        return row["s"] if row else None


# Workspace access


async def workspace(request: Request) -> int:
    token = request.cookies.get(COOKIE)
    found = await workspaces.find(request.app.state.pool, token) if token else None
    if found is None:
        # htmx would follow a plain redirect and paste the front page into this one.
        by_htmx = "hx-request" in request.headers
        raise HTTPException(
            401 if by_htmx else 303, headers={"hx-redirect" if by_htmx else "location": "/"}
        )
    return found


async def same_site(request: Request) -> None:
    """Refuse form posts made from other websites."""
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "This form was sent from another site.")


Workspace = Annotated[int, Depends(workspace)]


@app.post("/start", dependencies=[Depends(same_site)])
async def start(request: Request):
    state = request.app.state
    token = await workspaces.create(state.pool, state.vault, state.settings.base_url)
    return RedirectResponse(f"/w/{token}", 303)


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


# Pages


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    token = request.cookies.get(COOKIE)
    workspace_id = await workspaces.find(request.app.state.pool, token) if token else None
    if workspace_id is None:
        return templates.TemplateResponse(request, "welcome.html")
    context = await _now(request.app.state.pool, workspace_id)
    link = f"{request.app.state.settings.base_url}/w/{token}"
    return templates.TemplateResponse(request, "now.html", {**context, "workspace_link": link})


@app.get("/now", response_class=HTMLResponse)
async def now_fragment(request: Request, workspace_id: Workspace):
    context = await _now(request.app.state.pool, workspace_id)
    return templates.TemplateResponse(request, "_live.html", context)


async def _now(pool, workspace_id: int) -> dict:
    async with pool.connection() as conn:
        apps = await conn.execute(
            """
            SELECT d.id, d.name, m.mode, d.down_since, d.slots_now,
                   greatest(0, ceil(extract(epoch FROM d.next_check_at - now())))::int
                       AS check_in_s,
                   count(v.id) FILTER (WHERE v.state = 'delivered') AS delivered,
                   count(v.id) FILTER (WHERE v.state IN ('pending', 'sending')) AS waiting,
                   count(v.id) FILTER (WHERE v.state = 'pending' AND v.tries > 0) AS retrying,
                   count(v.id) FILTER (WHERE v.state = 'gave_up') AS gave_up
            FROM destinations d
            LEFT JOIN sample_apps m ON m.destination_id = d.id
            LEFT JOIN deliveries v ON v.destination_id = d.id
            WHERE d.workspace_id = %s
            GROUP BY d.id, m.mode ORDER BY d.id
            """,
            (workspace_id,),
        )
        apps = await apps.fetchall()
        events = await conn.execute(
            """
            SELECT e.id, e.type, e.received_at, e.times_received, s.name AS source,
                   (SELECT json_agg(json_build_object(
                        'app', d.name, 'state', v.state, 'requests', v.attempts_made,
                        'app_is_down', d.down_since IS NOT NULL,
                        'outcome', last.outcome, 'status', last.status) ORDER BY d.id)
                    FROM deliveries v
                    JOIN destinations d ON d.id = v.destination_id
                    LEFT JOIN LATERAL (
                        SELECT outcome, status FROM attempts a
                        WHERE a.delivery_id = v.id AND a.finished_at IS NOT NULL
                        ORDER BY a.id DESC LIMIT 1
                    ) last ON true
                    WHERE v.event_id = e.id) AS deliveries
            FROM events e JOIN sources s ON s.id = e.source_id
            WHERE e.workspace_id = %s
            ORDER BY e.id DESC LIMIT 25
            """,
            (workspace_id,),
        )
        events = await events.fetchall()
        total = await conn.execute(
            "SELECT count(*) AS n FROM events WHERE workspace_id = %s", (workspace_id,)
        )
        total = (await total.fetchone())["n"]
    silent_s = await _worker_silent_for(pool)
    return {
        "apps": apps,
        "events": events,
        "total": total,
        "worker_silent": silent_s is None or silent_s > WORKER_SILENT_AFTER_S,
        "mode_words": MODE_WORDS,
        "sources": [
            ("stripe", "Stripe payment"),
            ("shopify", "Shopify order"),
            ("github", "GitHub push"),
        ],
    }


@app.post("/apps/{destination_id}/check", dependencies=[Depends(same_site)])
async def check_now(request: Request, workspace_id: Workspace, destination_id: int):
    """Look at an app that is down straight away, instead of at the next regular check."""
    async with request.app.state.pool.connection() as conn:
        await conn.execute(
            "UPDATE destinations SET next_check_at = now()"
            " WHERE id = %s AND workspace_id = %s AND down_since IS NOT NULL",
            (destination_id, workspace_id),
        )
    return await now_fragment(request, workspace_id)


# Sandbox


@app.post("/try/send", dependencies=[Depends(same_site)])
async def send_samples(
    request: Request,
    workspace_id: Workspace,
    kind: Annotated[str, Form(pattern="^(stripe|shopify|github)$")],
    count: Annotated[int, Form(ge=1, le=100)] = 1,
):
    """Sign made-up events and post them to our own public address, like a real sender."""
    state = request.app.state
    async with state.pool.connection() as conn:
        found = await conn.execute(
            "SELECT url_key, secret FROM sources WHERE workspace_id = %s AND kind = %s LIMIT 1",
            (workspace_id, kind),
        )
        source = await found.fetchone()
    secret = state.vault.unlock(source["secret"])
    turns = asyncio.Semaphore(10)

    async def post_one() -> bool:
        headers, body = samples.build(kind)
        headers |= senders.sign(kind, secret, body)
        async with turns:
            try:
                answer = await state.client.post(
                    f"{state.settings.base_url}/in/{source['url_key']}",
                    content=body,
                    headers=headers,
                )
            except httpx.HTTPError:
                return False
            return answer.status_code == 200

    accepted = sum(await asyncio.gather(*(post_one() for _ in range(count))))
    return templates.TemplateResponse(request, "_sent.html", {"sent": count, "accepted": accepted})


@app.post("/try/apps/{destination_id}", dependencies=[Depends(same_site)])
async def set_sample_mode(
    request: Request,
    workspace_id: Workspace,
    destination_id: int,
    mode: Annotated[str, Form(pattern="^(works|fails|slow)$")],
):
    async with request.app.state.pool.connection() as conn:
        await conn.execute(
            """
            UPDATE sample_apps m SET mode = %s FROM destinations d
            WHERE d.id = m.destination_id AND d.id = %s AND d.workspace_id = %s
            """,
            (mode, destination_id, workspace_id),
        )
    return await now_fragment(request, workspace_id)


@app.post("/sample-app/{url_key}")
async def sample_app(request: Request, url_key: str):
    """Plays the part of Riya's app, behaving as it has been told to."""
    async with request.app.state.pool.connection() as conn:
        found = await conn.execute(
            "SELECT destination_id, mode FROM sample_apps WHERE url_key = %s", (url_key,)
        )
        app_row = await found.fetchone()
        if app_row is None:
            return PlainTextResponse("No sample app here.", 404)
        status = SAMPLE_MODES[app_row["mode"]]
        await conn.execute(
            "INSERT INTO sample_receipts (destination_id, event_id, answered) VALUES (%s, %s, %s)",
            (app_row["destination_id"], request.headers.get("holdover-event-id"), status),
        )
    if app_row["mode"] == "slow":
        await asyncio.sleep(SLOW_ANSWER_S)
    return PlainTextResponse("Thanks" if status == 200 else "Something broke in here", status)
