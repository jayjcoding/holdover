"""Try it: made-up events, and sample apps that behave as they are told to."""

import asyncio
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from . import samples, senders, workspaces
from .access import Workspace, page, same_site, templates
from .vault import Unreadable

router = APIRouter()
SLOW_ANSWER_S = 15  # longer than the 10 seconds we wait
NAP_S = 120
MODES = {
    "works": ("Works", 200, "Thanks"),
    "fails": ("Fails", 500, "Something broke in here"),
    "slow": ("Too slow", 200, "Thanks"),
    "refuses": ("Turns events away", 422, '{"error":"missing field: order_ref"}'),
    "nap": ("Down for 2 minutes", 503, "Back soon"),
}
KINDS = {
    "mixed": "A mix",
    "stripe": "Stripe payments",
    "shopify": "Shopify orders",
    "github": "GitHub pushes",
}
# A nap ends by itself. Nothing has to happen at that moment for it to be over.
MODE_NOW = "CASE WHEN m.mode = 'nap' AND m.works_again_at <= now() THEN 'works' ELSE m.mode END"


async def _apps(pool, workspace_id: int) -> dict:
    async with pool.connection() as conn:
        found = await conn.execute(
            f"""
            SELECT d.id, d.name, {MODE_NOW} AS mode, m.works_again_at, d.down_since, d.paused_at,
                   seen.requests, seen.accepted, seen.repeated,
                   (SELECT count(*) FROM deliveries v WHERE v.destination_id = d.id
                    AND v.first_delivered_at IS NOT NULL) AS we_say
            FROM destinations d
            LEFT JOIN sample_apps m ON m.destination_id = d.id
            LEFT JOIN LATERAL (
                SELECT coalesce(sum(times), 0)::int AS requests,
                       count(*) FILTER (WHERE ok > 0) AS accepted,
                       count(*) FILTER (WHERE ok > 1) AS repeated
                FROM (SELECT count(*) AS times, count(*) FILTER (WHERE answered = 200) AS ok
                      FROM sample_receipts WHERE destination_id = d.id GROUP BY event_id) by_event
            ) seen ON true
            WHERE d.workspace_id = %s AND d.removed_at IS NULL ORDER BY d.id
            """,
            (workspace_id,),
        )
        rows = await found.fetchall()
    return {
        "samples": [row for row in rows if row["mode"]],
        "others": [row["name"] for row in rows if not row["mode"]],
        "modes": {mode: words for mode, (words, _, _) in MODES.items()},
        "kinds": KINDS,
    }


@router.get("/try", response_class=HTMLResponse)
async def try_it(request: Request, workspace_id: Workspace):
    context = await _apps(request.app.state.pool, workspace_id)
    return await page(request, workspace_id, "try", **context)


@router.get("/try/received", response_class=HTMLResponse)
async def received(request: Request, workspace_id: Workspace):
    context = await _apps(request.app.state.pool, workspace_id)
    return templates.TemplateResponse(request, "pages/_received.html", context)


@router.post("/try/send", dependencies=[Depends(same_site)])
async def send_samples(
    request: Request,
    workspace_id: Workspace,
    kind: Annotated[str, Form(pattern="^(mixed|stripe|shopify|github)$")],
    count: Annotated[int, Form(ge=1, le=100)] = 1,
):
    """Sign made-up events and post them to our own public address, like a real sender."""
    state = request.app.state
    async with state.pool.connection() as conn:
        await workspaces.add_sample_senders(conn, state.vault, workspace_id)
        found = await conn.execute(
            "SELECT kind, url_key, secret FROM sources WHERE workspace_id = %s AND is_sample",
            (workspace_id,),
        )
        rows = {row["kind"]: row for row in await found.fetchall()}
    turns = asyncio.Semaphore(10)

    async def post_one(sample: samples.Sample) -> bool:
        source = rows[sample.kind]
        try:
            secret = state.vault.unlock(source["secret"])
        except Unreadable:
            return False
        async with turns:
            try:
                answer = await state.client.post(
                    f"{state.settings.base_url}/in/{source['url_key']}",
                    content=sample.body,
                    headers=sample.headers | senders.sign(sample.kind, secret, sample.body),
                )
            except httpx.HTTPError:
                return False
            return answer.status_code == 200

    accepted = sum(await asyncio.gather(*map(post_one, samples.build(kind, count))))
    return templates.TemplateResponse(
        request, "pages/_sent.html", {"sent": count, "accepted": accepted}
    )


@router.post("/try/apps/{app_id}", dependencies=[Depends(same_site)])
async def set_mode(
    request: Request,
    workspace_id: Workspace,
    app_id: int,
    mode: Annotated[str, Form(pattern="^(works|fails|slow|refuses|nap)$")],
):
    async with request.app.state.pool.connection() as conn:
        await conn.execute(
            """
            UPDATE sample_apps m
            SET mode = %s, works_again_at = now() + make_interval(secs => %s)
            FROM destinations d
            WHERE d.id = m.destination_id AND d.id = %s AND d.workspace_id = %s
            """,
            (mode, NAP_S, app_id, workspace_id),
        )
    return await received(request, workspace_id)


@router.post("/sample-app/{url_key}")
async def sample_app(request: Request, url_key: str):
    """Plays the part of Riya's app, behaving as it has been told to."""
    async with request.app.state.pool.connection() as conn:
        found = await conn.execute(
            f"SELECT m.destination_id, {MODE_NOW} AS mode FROM sample_apps m WHERE m.url_key = %s",
            (url_key,),
        )
        row = await found.fetchone()
        if row is None:
            return PlainTextResponse("No sample app here.", 404)
        _, status, words = MODES[row["mode"]]
        await conn.execute(
            "INSERT INTO sample_receipts (destination_id, event_id, answered) VALUES (%s, %s, %s)",
            (row["destination_id"], request.headers.get("holdover-event-id"), status),
        )
    if row["mode"] == "slow":
        await asyncio.sleep(SLOW_ANSWER_S)
    return PlainTextResponse(words, status)
