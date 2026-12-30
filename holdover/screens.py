"""The pages for looking at events and sending them again."""

from typing import Annotated
from urllib.parse import quote, urlencode
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from . import alerts, apps, cleaning, gaps, history, incidents, recovery, timeline
from .access import Workspace, page, same_site, templates
from .history import Filter

router = APIRouter()
WORKER_SILENT_AFTER_S = 30
MOST_FOR_ONE_CUSTOMER = 200
NO_EVENT = "There is no event with this ID here. Old events are deleted, as Setup explains."


async def worker_silent_for(pool) -> float | None:
    async with pool.connection() as conn:
        beat = await conn.execute(
            "SELECT extract(epoch FROM now() - seen_at)::float AS s"
            " FROM heartbeats WHERE name = 'worker'"
        )
        row = await beat.fetchone()
        return row["s"] if row else None


# Now


async def now_context(pool, workspace_id: int) -> dict:
    async with pool.connection() as conn:
        found = await conn.execute(
            """
            SELECT d.id, d.name, d.down_since, d.paused_at, d.slots_now,
                   d.limited_until > now() AS limited,
                   (SELECT i.id FROM incidents i
                    WHERE i.destination_id = d.id AND i.back_at IS NULL) AS incident_id,
                   greatest(0, ceil(extract(epoch FROM d.next_check_at - now())))::int
                       AS check_in_s,
                   count(v.id) FILTER (WHERE v.state = 'delivered') AS delivered,
                   count(v.id) FILTER (WHERE v.state IN ('pending', 'sending')) AS waiting,
                   count(v.id) FILTER (WHERE v.state = 'pending' AND v.tries > 0) AS retrying,
                   count(v.id) FILTER (WHERE v.state = 'gave_up') AS gave_up
            FROM destinations d LEFT JOIN deliveries v ON v.destination_id = d.id
            WHERE d.workspace_id = %s AND d.removed_at IS NULL
            GROUP BY d.id ORDER BY d.id
            """,
            (workspace_id,),
        )
        rows = await found.fetchall()
        counts = await history.counts(conn, workspace_id, Filter())
        latest = await history.events(conn, workspace_id, Filter(), limit=8)
        incident = await incidents.news(conn, workspace_id)
        found = await conn.execute("SELECT now() AS now")
        now = (await found.fetchone())["now"]
        lanes = await timeline.draw(
            conn,
            workspace_id,
            now,
            *((incident["began_at"], incident["back_at"]) if incident else ()),
        )
        found = await conn.execute(
            "SELECT name, refused FROM sources WHERE workspace_id = %s AND refused > 0 ORDER BY id",
            (workspace_id,),
        )
        refusing = await found.fetchall()
        channels = (await alerts.overview(conn, workspace_id))["channels"]
        found = await conn.execute(
            "SELECT full_since FROM workspaces WHERE id = %s", (workspace_id,)
        )
        full = (await found.fetchone())["full_since"] is not None
        away = await gaps.recent(conn, workspace_id)
    silent_s = await worker_silent_for(pool)
    return {
        "apps": rows,
        "counts": counts,
        "events": latest,
        "incident": incident,
        "lanes": lanes,
        "refusing": refusing,
        "channels": channels,
        "full": full,
        "away": away,
        "most_sent": cleaning.MOST_SENT_A_DAY,
        "worker_silent": silent_s is None or silent_s > WORKER_SILENT_AFTER_S,
    }


async def home(request: Request, workspace_id: int) -> HTMLResponse:
    context = await now_context(request.app.state.pool, workspace_id)
    return await page(request, workspace_id, "home", **context)


@router.get("/now", response_class=HTMLResponse)
async def now_fragment(request: Request, workspace_id: Workspace):
    context = await now_context(request.app.state.pool, workspace_id)
    return templates.TemplateResponse(request, "pages/_home.html", context)


@router.post("/apps/{app_id}/check", dependencies=[Depends(same_site)])
async def check_now(
    request: Request,
    workspace_id: Workspace,
    app_id: int,
    from_incident: Annotated[int | None, Form()] = None,
):
    await apps.check_now(request.app.state.pool, workspace_id, app_id)
    if from_incident:
        return RedirectResponse(f"/incidents/{from_incident}", 303)
    return await now_fragment(request, workspace_id)


# Events


def _number(value: str) -> int | None:
    """Empty choices arrive as empty text. Anything else we cannot use is ignored."""
    return int(value) if value.isascii() and value.isdigit() and len(value) < 19 else None


def _filter(q: str = "", status: str = "", app: str = "", source: str = "") -> Filter:
    known = status if status in history.STATUS else ""
    return Filter(q.strip()[:200], known, _number(app), _number(source))


def _query(wanted: Filter, **more) -> str:
    fields = {"q": wanted.q, "status": wanted.status, "app": wanted.app, "source": wanted.source}
    return urlencode({name: value for name, value in (fields | more).items() if value})


Wanted = Annotated[Filter, Depends(_filter)]


@router.get("/events", response_class=HTMLResponse)
async def list_events(
    request: Request, workspace_id: Workspace, wanted: Wanted, before: str = "", recovery: str = ""
):
    async with request.app.state.pool.connection() as conn:
        found = await history.events(
            conn, workspace_id, wanted, _number(before), limit=history.PAGE + 1
        )
        counts = await history.counts(conn, workspace_id, wanted)
        choices = await conn.execute(
            "SELECT id, name FROM destinations WHERE workspace_id = %s AND removed_at IS NULL"
            " ORDER BY id",
            (workspace_id,),
        )
        app_choices = await choices.fetchall()
        choices = await conn.execute(
            "SELECT id, name FROM sources WHERE workspace_id = %s ORDER BY id", (workspace_id,)
        )
        source_choices = await choices.fetchall()
        progress = await _progress(conn, workspace_id, recovery)
    more = len(found) > history.PAGE
    found = found[: history.PAGE]
    return await page(
        request,
        workspace_id,
        "events",
        found=found,
        counts=counts,
        matching=counts[wanted.status] if wanted.status else counts["total"],
        apps=app_choices,
        sources=source_choices,
        filters=wanted,
        app_name=next((a["name"] for a in app_choices if a["id"] == wanted.app), None),
        link=lambda **changed: "/events?" + _query(wanted, **changed),
        older=found[-1]["id"] if more else None,
        first_page=not _number(before),
        once=uuid4(),
        recovery=progress,
    )


@router.get("/events/newer", response_class=HTMLResponse)
async def newer_events(request: Request, workspace_id: Workspace, wanted: Wanted, after: int):
    """A quiet "3 new events" link, so that rows never move under somebody's finger."""
    async with request.app.state.pool.connection() as conn:
        count = await history.newer(conn, workspace_id, wanted, after)
    if not count:
        return HTMLResponse("")
    words = "1 new event" if count == 1 else f"{count:,} new events"
    link = "/events?" + _query(wanted).replace("&", "&amp;")
    return HTMLResponse(f'<a href="{link}">Show {words}</a>')


@router.get("/find")
async def find(request: Request, workspace_id: Workspace, q: str = ""):
    q = q.strip()[:200]
    async with request.app.state.pool.connection() as conn:
        place = await history.find(conn, workspace_id, q) if q else ""
    return RedirectResponse(quote(place, safe="/@+") or f"/events?{urlencode({'q': q})}", 303)


async def _event_or_404(conn, workspace_id: int, event_id: int) -> dict:
    found = await history.event(conn, workspace_id, event_id)
    if found is None:
        raise HTTPException(404, NO_EVENT)
    return found


@router.get("/events/{event_id}", response_class=HTMLResponse)
async def one_event(
    request: Request, workspace_id: Workspace, event_id: int, recovery: str = ""
):  # fmt: skip
    async with request.app.state.pool.connection() as conn:
        found = await _event_or_404(conn, workspace_id, event_id)
        progress = await _progress(conn, workspace_id, recovery)
    return await page(
        request, workspace_id, "event", event=found, once=uuid4(), recovery=progress
    )  # fmt: skip


@router.get("/events/{event_id}/journeys", response_class=HTMLResponse)
async def event_journeys(request: Request, workspace_id: Workspace, event_id: int):
    async with request.app.state.pool.connection() as conn:
        found = await _event_or_404(conn, workspace_id, event_id)
    return templates.TemplateResponse(
        request, "pages/_journeys.html", {"event": found}
    )  # fmt: skip


@router.get("/events/{event_id}/body")
async def exact_body(request: Request, workspace_id: Workspace, event_id: int):
    async with request.app.state.pool.connection() as conn:
        found = await conn.execute(
            "SELECT body FROM events WHERE id = %s AND workspace_id = %s", (event_id, workspace_id)
        )
        row = await found.fetchone()
    if row is None:
        raise HTTPException(404, NO_EVENT)
    # Always a download. A body is a stranger's data and must never run as a page of ours.
    return Response(
        bytes(row["body"]),
        media_type="application/octet-stream",
        headers={
            "content-disposition": f'attachment; filename="event-{event_id}.txt"',
        },
    )


@router.get("/customers/{email}", response_class=HTMLResponse)
async def customer(request: Request, workspace_id: Workspace, email: str):
    async with request.app.state.pool.connection() as conn:
        found = await conn.execute(
            "SELECT id, now() AS now FROM events WHERE workspace_id = %s AND customer_email = %s"
            " ORDER BY id DESC LIMIT 1",
            (workspace_id, email.lower().replace("\x00", "")),
        )
        latest = await found.fetchone()
        if latest is None:
            return RedirectResponse(f"/events?{urlencode({'q': email})}", 303)
        theirs = await history.events(
            conn, workspace_id, Filter(email), limit=MOST_FOR_ONE_CUSTOMER
        )
    theirs = [e for e in theirs if e["customer"] and e["customer"]["email"] == email.lower()]
    names = [e["customer"]["name"] for e in theirs if e["customer"]["name"] != email.lower()]
    return await page(
        request,
        workspace_id,
        "customer",
        person={"email": email.lower(), "name": names[0] if names else email.lower()},
        theirs=theirs,
        trouble=history.trouble(theirs, latest["now"]),
        by_id={e["id"]: e for e in theirs},
        now=latest["now"],
        most=MOST_FOR_ONE_CUSTOMER,
        unsent=sum(map(history.unsent, theirs)),
    )


# Sending again


async def _progress(conn, workspace_id: int, recovery_id: str) -> dict | None:
    number = _number(recovery_id)
    return await recovery.progress(conn, workspace_id, number) if number else None


@router.post("/recover", dependencies=[Depends(same_site)])
async def send_again(
    request: Request,
    workspace_id: Workspace,
    once: Annotated[UUID, Form()],
    event: Annotated[list[int] | None, Form()] = None,
    matching: Annotated[bool, Form()] = False,  # everything the filter matched
    up_to: Annotated[int, Form()] = 0,
    to: Annotated[str, Form(pattern="^(missing|every)$")] = "missing",
    q: Annotated[str, Form()] = "",
    status: Annotated[str, Form()] = "",
    app: Annotated[str, Form()] = "",
    source: Annotated[str, Form()] = "",
    from_event: Annotated[bool, Form()] = False,  # pressed on an event's own page
    incident: Annotated[int | None, Form()] = None,  # everything stuck in one outage
):
    wanted = _filter(q, status, app, source)
    async with request.app.state.pool.connection() as conn:
        only_app = wanted.app
        if incident:
            only_app, chosen = await incidents.stuck(conn, workspace_id, incident)
        elif matching:
            chosen = await history.ids(conn, workspace_id, wanted, up_to)
        else:
            chosen = event or []
        number = await recovery.send_again(
            conn, workspace_id, once, chosen, only_app, to_every_app=to == "every"
        )
    if incident:
        return RedirectResponse(f"/incidents/{incident}?recovery_id={number}", 303)
    if from_event and len(chosen) == 1:
        return RedirectResponse(f"/events/{chosen[0]}?recovery={number}", 303)
    return RedirectResponse("/events?" + _query(wanted, recovery=number), 303)


@router.post("/leave", dependencies=[Depends(same_site)])
async def leave_unsent(
    request: Request,
    workspace_id: Workspace,
    event: Annotated[list[int] | None, Form()] = None,
    matching: Annotated[bool, Form()] = False,
    up_to: Annotated[int, Form()] = 0,
    q: Annotated[str, Form()] = "",
    status: Annotated[str, Form()] = "",
    app: Annotated[str, Form()] = "",
    source: Annotated[str, Form()] = "",
    from_event: Annotated[bool, Form()] = False,
):
    """She has looked, and does not want them sent."""
    wanted = _filter(q, status, app, source)
    async with request.app.state.pool.connection() as conn:
        chosen = await history.ids(conn, workspace_id, wanted, up_to) if matching else event or []
        await recovery.leave(conn, workspace_id, chosen, wanted.app)
    if from_event and len(chosen) == 1:
        return RedirectResponse(f"/events/{chosen[0]}?done=left", 303)
    return RedirectResponse("/events?" + _query(wanted, done="left"), 303)


@router.get("/recoveries/{recovery_id}", response_class=HTMLResponse)
async def recovery_progress(request: Request, workspace_id: Workspace, recovery_id: str):
    async with request.app.state.pool.connection() as conn:
        progress = await _progress(conn, workspace_id, recovery_id)
    if progress is None:
        return PlainTextResponse("", 404)
    # Once it is over, the counts and rows around the notice are out of date too.
    headers = {} if progress["to_go"] else {"hx-refresh": "true"}
    return templates.TemplateResponse(
        request, "pages/_recovery.html", {"recovery": progress}, headers=headers
    )


@router.post("/recoveries/{recovery_id}/stop", dependencies=[Depends(same_site)])
async def stop_recovery(request: Request, workspace_id: Workspace, recovery_id: int):
    async with request.app.state.pool.connection() as conn:
        await recovery.stop(conn, workspace_id, recovery_id)
    return await recovery_progress(request, workspace_id, str(recovery_id))
