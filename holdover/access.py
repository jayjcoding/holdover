"""Who may see a workspace, and the pieces every page shares."""

from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from . import workspaces

COOKIE = "holdover"
COOKIE_AGE_S = 60 * 60 * 24 * 60

PLACES = [
    ("", "Now"),
    ("/incidents", "Incidents"),
    ("/events", "Events"),
    ("/setup", "Setup"),
    ("/try", "Try it"),
]
NOTICES = {
    "saved": "Saved.",
    "added": "App added. It gets every new event from the senders you ticked.",
    "removed": "App removed. The history of what it received is kept.",
    "paused": "Paused. Its events will be held here until you resume.",
    "resumed": "Resumed. Everything held for it is on its way.",
    "secret": "Secret saved. Events signed with it will be accepted from now on.",
    "discarded": "Discarded.",
    "left": "Left unsent. They no longer count as needing you.",
    "new-link": "This is your new private link. The old one no longer opens anything.",
    "alert-on": "Alerts are on. A first one is on its way to it.",
    "alert-test": "A test alert is on its way. It can take a few seconds.",
    "alert-off": "Removed. It gets no more alerts.",
}

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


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


def let_in(request: Request, response: Response, token: str) -> None:
    response.set_cookie(
        COOKIE,
        token,
        max_age=COOKIE_AGE_S,
        httponly=True,
        samesite="lax",
        secure=request.app.state.settings.base_url.startswith("https://"),
    )


def visitor(request: Request) -> str:
    """Who is asking, as far as limits go. Cloudflare, in front of Render, sets the header and
    overwrites any that a visitor sends. X-Forwarded-For could be made up."""
    return request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else ""
    )


class SafeHeaders:
    """Second line of defence, should a stranger's text ever get into a page as markup."""

    RULES = "; ".join([
        "default-src 'self'",
        "script-src 'self' 'unsafe-eval'",  # htmx builds the conditions in hx-trigger this way
        "style-src 'self' 'unsafe-inline'",  # bars and gaps on the line are placed inline
        "object-src 'none'", "base-uri 'none'", "form-action 'self'", "frame-ancestors 'none'",
    ])  # fmt: skip
    HEADERS = [
        (b"content-security-policy", RULES.encode()),
        (b"x-content-type-options", b"nosniff"),
    ]

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message["headers"], *self.HEADERS]
            await send(message)

        await self.app(scope, receive, send_with_headers if scope["type"] == "http" else send)


async def same_site(request: Request) -> None:
    """Refuse form posts made from other websites."""
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "This form was sent from another site.")


Workspace = Annotated[int, Depends(workspace)]


async def page(
    request: Request, workspace_id: int, template: str, status: int = 200, **context
) -> HTMLResponse:
    """A full page, with the menu and its count of events that need a person."""
    async with request.app.state.pool.connection() as conn:
        found = await conn.execute(
            """
            SELECT count(DISTINCT v.event_id) AS n
            FROM deliveries v JOIN destinations d ON d.id = v.destination_id
            WHERE d.workspace_id = %s AND d.removed_at IS NULL AND v.state = 'gave_up'
            """,
            (workspace_id,),
        )
        needs_you = (await found.fetchone())["n"]
    done = request.query_params.get("done", "")
    let_in_later = request.query_params.get("found", "")
    notice = NOTICES.get(done)
    if done == "secret" and let_in_later.isascii() and let_in_later.isdigit():
        n = int(let_in_later[:6])
        them = (
            "1 refused event matches it and is"
            if n == 1
            else f"{n:,} refused events match it and are"
        )
        notice = f"Secret saved. {them} now in Events."
    shared = {
        "path": request.url.path,
        "places": PLACES,
        "needs_you": needs_you,
        "notice": notice,
    }
    # Not kept by the browser: going back must show what is true now, with fresh one-time keys.
    headers = {"cache-control": "no-store"}
    return templates.TemplateResponse(
        request, f"pages/{template}.html", shared | context, status, headers
    )
