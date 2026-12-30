"""The Setup page: where events come from, where they go, and who has access."""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import alerts, apps, outbound, push
from .access import COOKIE, Workspace, page, same_site

router = APIRouter()
WHERE_TO_PASTE = {
    "stripe": "Developers > Webhooks",
    "shopify": "Settings > Notifications > Webhooks",
    "github": "your repository’s Settings > Webhooks",
}
SECRET_WORDS = {
    "stripe": "Paste the signing secret Stripe shows for this webhook. It starts with whsec_",
    "shopify": "Paste the signing secret shown under Shopify’s list of webhooks",
    "github": "Type the same secret here as in GitHub’s Secret box",
}

Name = Annotated[str, Form(min_length=1, max_length=60)]
Url = Annotated[str, Form(max_length=2000)]
Senders = Annotated[list[int] | None, Form(alias="from")]


async def _setup(
    request: Request, workspace_id: int, status: int = 200, problem: dict | None = None
) -> HTMLResponse:
    async with request.app.state.pool.connection() as conn:
        found = await conn.execute(
            """
            SELECT id, kind, name, url_key, secret IS NOT NULL AS signed, secret_is_ours,
                   refused, last_refused_at
            FROM sources WHERE workspace_id = %s ORDER BY id
            """,
            (workspace_id,),
        )
        sources = await found.fetchall()
        found = await conn.execute(
            """
            SELECT d.id, d.name, d.url, d.timeout_s, d.max_in_flight, d.down_since, d.paused_at,
                   m.destination_id IS NOT NULL AS is_sample,
                   (SELECT count(*) FROM deliveries v WHERE v.destination_id = d.id
                    AND v.state IN ('pending', 'sending')) AS waiting,
                   ARRAY(SELECT source_id FROM routes r WHERE r.destination_id = d.id) AS senders
            FROM destinations d LEFT JOIN sample_apps m ON m.destination_id = d.id
            WHERE d.workspace_id = %s AND d.removed_at IS NULL ORDER BY d.id
            """,
            (workspace_id,),
        )
        rows = await found.fetchall()
        told = await alerts.overview(conn, workspace_id)
    base_url = request.app.state.settings.base_url
    return await page(
        request,
        workspace_id,
        "setup",
        status,
        sources=sources,
        apps=rows,
        most_apps=apps.MOST_APPS,
        base_url=base_url,
        where_to_paste=WHERE_TO_PASTE,
        secret_words=SECRET_WORDS,
        workspace_link=f"{base_url}/w/{request.cookies[COOKIE]}",
        problem=problem or {},
        push_key=request.app.state.push_key,
        **told,
    )


@router.get("/setup", response_class=HTMLResponse)
async def setup(request: Request, workspace_id: Workspace):
    return await _setup(request, workspace_id)


def _done(what: str, part: str) -> RedirectResponse:
    return RedirectResponse(f"/setup?done={what}#{part}", 303)


@router.post("/sources/{source_id}/secret", dependencies=[Depends(same_site)])
async def save_secret(
    request: Request,
    workspace_id: Workspace,
    source_id: int,
    secret: Annotated[str, Form(min_length=1, max_length=500)],
):
    async with request.app.state.pool.connection() as conn:
        await conn.execute(
            """
            UPDATE sources
            SET secret = %s, secret_is_ours = false, refused = 0, last_refused_at = NULL,
                told_refused_at = NULL
            WHERE id = %s AND workspace_id = %s AND kind <> 'generic'
            """,
            (request.app.state.vault.lock(secret.strip()), source_id, workspace_id),
        )
    return _done("secret", "senders")


@router.post("/apps", dependencies=[Depends(same_site)])
async def add_app(
    request: Request, workspace_id: Workspace, name: Name, url: Url, senders: Senders = None
):
    url = url.strip()
    problem = await outbound.problem_with(url, request.app.state.settings.base_url)
    if problem is None:
        async with request.app.state.pool.connection() as conn:
            if await apps.add(conn, workspace_id, name.strip() or "App", url, senders or []):
                return _done("added", "your-apps")
        problem = f"A workspace can have up to {apps.MOST_APPS} apps. Remove one first."
    typed = {"app": "new", "words": problem, "name": name, "url": url, "senders": senders or []}
    return await _setup(request, workspace_id, 422, typed)


@router.post("/apps/{app_id}", dependencies=[Depends(same_site)])
async def save_app(
    request: Request,
    workspace_id: Workspace,
    app_id: int,
    name: Name,
    timeout_s: Annotated[int, Form(ge=1, le=30)],
    slots: Annotated[int, Form(ge=1, le=50)],
    url: Url = "",
    senders: Senders = None,
):
    async with request.app.state.pool.connection() as conn:
        found = await conn.execute(
            "SELECT url FROM destinations"
            " WHERE id = %s AND workspace_id = %s AND removed_at IS NULL",
            (app_id, workspace_id),
        )
        current = await found.fetchone()
    if current is None:
        raise HTTPException(404, "There is no such app in your workspace.")
    url = url.strip() or current["url"]
    if url != current["url"]:
        problem = await outbound.problem_with(url, request.app.state.settings.base_url)
        if problem:
            typed = {"app": app_id, "words": problem, "name": name, "url": url}
            return await _setup(request, workspace_id, 422, typed)
    async with request.app.state.pool.connection() as conn:
        await apps.change(
            conn,
            workspace_id,
            app_id,
            name=name.strip() or "App",
            url=url,
            timeout_s=timeout_s,
            max_in_flight=slots,
            source_ids=senders or [],
        )
    return _done("saved", "your-apps")


@router.post("/apps/{app_id}/pause", dependencies=[Depends(same_site)])
async def pause_app(request: Request, workspace_id: Workspace, app_id: int):
    async with request.app.state.pool.connection() as conn:
        await apps.pause(conn, workspace_id, app_id)
    return _done("paused", "your-apps")


@router.post("/apps/{app_id}/resume", dependencies=[Depends(same_site)])
async def resume_app(request: Request, workspace_id: Workspace, app_id: int):
    async with request.app.state.pool.connection() as conn:
        await apps.resume(conn, workspace_id, app_id)
    return _done("resumed", "your-apps")


@router.post("/apps/{app_id}/remove", dependencies=[Depends(same_site)])
async def remove_app(request: Request, workspace_id: Workspace, app_id: int):
    async with request.app.state.pool.connection() as conn:
        await apps.remove(conn, workspace_id, app_id)
    return _done("removed", "your-apps")


# Alerts


@router.post("/alerts/browser", dependencies=[Depends(same_site)])
async def alert_browser(
    request: Request,
    workspace_id: Workspace,
    endpoint: Url,
    p256dh: Annotated[str, Form(max_length=200)],
    auth: Annotated[str, Form(max_length=100)],
):
    if not push.is_push_service(endpoint) or not push.is_usable(p256dh, auth):
        raise HTTPException(422, "We do not know this browser’s notification service.")
    name = alerts.browser_name(request.headers.get("user-agent", ""))
    address = {"url": endpoint, "p256dh": p256dh, "auth": auth}
    return await _add_channel(request, workspace_id, "push", name, address)


@router.post("/alerts/webhook", dependencies=[Depends(same_site)])
async def alert_webhook(request: Request, workspace_id: Workspace, url: Url):
    url = url.strip()
    problem = await alerts.webhook_problem(url, request.app.state.settings.base_url)
    if problem:
        typed = {"app": "webhook", "words": problem, "url": url}
        return await _setup(request, workspace_id, 422, typed)
    name = alerts.webhook_name(url)
    return await _add_channel(request, workspace_id, "webhook", name, {"url": url})


async def _add_channel(request: Request, workspace_id: int, kind: str, name: str, address: dict):
    state = request.app.state
    async with state.pool.connection() as conn:
        added = await alerts.add_channel(conn, state.vault, workspace_id, kind, name, address)
    if not added:
        words = f"Alerts can go to up to {alerts.MOST_CHANNELS} places. Remove one first."
        return await _setup(
            request, workspace_id, 422, {"app": "webhook", "words": words, "url": ""}
        )
    return _done("alert-on", "alerts")


@router.post("/alerts/{channel_id}/test", dependencies=[Depends(same_site)])
async def alert_test(request: Request, workspace_id: Workspace, channel_id: int):
    async with request.app.state.pool.connection() as conn:
        await alerts.test_channel(conn, workspace_id, channel_id)
    return _done("alert-test", "alerts")


@router.post("/alerts/{channel_id}/remove", dependencies=[Depends(same_site)])
async def alert_remove(request: Request, workspace_id: Workspace, channel_id: int):
    async with request.app.state.pool.connection() as conn:
        await alerts.remove_channel(conn, workspace_id, channel_id)
    return _done("alert-off", "alerts")
