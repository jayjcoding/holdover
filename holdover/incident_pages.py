"""The pages about outages: what happened, who was affected, and sending what was lost."""

import csv
import io
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from . import incidents, recovery, timeline
from .access import Workspace, page, templates
from .impact import Level

router = APIRouter()
MOST_PEOPLE_SHOWN = 200


async def _one(pool, workspace_id: int, incident_id: int) -> dict:
    async with pool.connection() as conn:
        incident = await incidents.one(conn, workspace_id, incident_id)
        if incident is None:
            raise HTTPException(404, "There is no incident with this ID in your workspace.")
        lanes = await timeline.draw(
            conn, workspace_id, incident["now"], incident["began_at"], incident["back_at"],
            incident["destination_id"],
        )  # fmt: skip
    shown = incident["affected"][:MOST_PEOPLE_SHOWN]
    return {
        "incident": incident,
        "lanes": lanes,
        "unsettled": [person for person in shown if person.worst.is_open],
        "settled": [person for person in shown if not person.worst.is_open],
        "not_shown": len(incident["affected"]) - len(shown),
        "was": incidents.was,
        "Level": Level,
        "once": uuid4(),
    }


@router.get("/incidents", response_class=HTMLResponse)
async def list_incidents(request: Request, workspace_id: Workspace):
    async with request.app.state.pool.connection() as conn:
        found = await incidents.listed(conn, workspace_id)
    return await page(
        request, workspace_id, "incidents", incidents=found, most=incidents.MOST_LISTED
    )


@router.get("/incidents/{incident_id}.csv")
async def affected_csv(request: Request, workspace_id: Workspace, incident_id: int):
    async with request.app.state.pool.connection() as conn:
        incident = await incidents.one(conn, workspace_id, incident_id)
    if incident is None:
        raise HTTPException(404, "There is no incident with this ID in your workspace.")
    out = io.StringIO()
    write = csv.writer(out).writerow
    write(["level", "why", "name", "email", "event", "order", "amount", "received_utc",
           "arrived_utc", "app", "event_id"])  # fmt: skip
    for person in incident["affected"]:
        for rating in person.ratings:
            event, leg = incident["events"][rating.leg.event_id], rating.leg
            cells = [
                rating.level.word, rating.reason, event["customer"]["name"], person.customer,
                event["type"], event["order"], event["amount"], _utc(leg.received_at),
                _utc(leg.arrived_at), leg.app, leg.event_id,
            ]  # fmt: skip
            write([_plain(cell) for cell in cells])
    return Response(
        "\ufeff" + out.getvalue(),  # without this mark Excel garbles names such as Søren
        media_type="text/csv; charset=utf-8",
        headers={"content-disposition": f'attachment; filename="incident-{incident_id}.csv"'},
    )


def _utc(at) -> str:
    return at.strftime("%Y-%m-%d %H:%M:%S") if at else ""


def _plain(cell) -> str:
    """Names come from strangers, and a spreadsheet would run one that looks like a formula."""
    text = "" if cell is None else str(cell)
    return f"'{text}" if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


@router.get("/incidents/{incident_id}", response_class=HTMLResponse)
async def one_incident(
    request: Request, workspace_id: Workspace, incident_id: int, recovery_id: int | None = None
):
    context = await _one(request.app.state.pool, workspace_id, incident_id)
    progress = None
    if recovery_id:
        async with request.app.state.pool.connection() as conn:
            progress = await recovery.progress(conn, workspace_id, recovery_id)
    return await page(request, workspace_id, "incident", recovery=progress, **context)


@router.get("/incidents/{incident_id}/now", response_class=HTMLResponse)
async def incident_fragment(request: Request, workspace_id: Workspace, incident_id: int):
    context = await _one(request.app.state.pool, workspace_id, incident_id)
    return templates.TemplateResponse(request, "pages/_incident.html", context)
