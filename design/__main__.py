"""Look at every screen with made-up data:  uv run python -m design   (http://127.0.0.1:8200)"""

from datetime import timedelta
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from holdover import impact

from . import data

ROOT = Path(__file__).parent.parent / "holdover"
app = FastAPI(docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
templates = Jinja2Templates(directory=ROOT / "templates")


def show(request: Request, state: str, template: str, **more) -> HTMLResponse:
    night = data.build(state)
    context = {
        "base": f"/{state}", "preview": data.STATES, "preview_state": state,
        "path": request.url.path.removeprefix(f"/{state}"), "query": request.url.query,
        "done": request.query_params.get("done"), "Level": impact.Level, **night,
    }  # fmt: skip
    return templates.TemplateResponse(request, f"pages/{template}.html", context | more)


@app.get("/")
def start():
    return RedirectResponse("/during")


@app.get("/{state}")
@app.get("/{state}/")
def now(request: Request, state: str):
    return show(request, state, "now")


@app.get("/{state}/incidents")
def incidents(request: Request, state: str):
    return show(request, state, "incidents")


@app.get("/{state}/incidents/{number}.csv")
def affected_csv(state: str, number: int):
    incident = data.build(state)["incidents"][0]
    rows = ["level,email,reason"]
    rows += [f'{p.level.word},{p.customer},"{p.worst.reason}"' for p in incident["people"]]
    return PlainTextResponse("\n".join(rows), media_type="text/csv")


@app.get("/{state}/incidents/{number}")
def incident(request: Request, state: str, number: int):
    found = next((i for i in data.build(state)["incidents"] if i["id"] == number), None)
    if found is None or found.get("short"):
        return RedirectResponse(f"/{state}/incidents")
    return show(request, state, "incident", incident=found)


@app.get("/{state}/events")
def events(request: Request, state: str, q: str = "", status: str = "", app: str = "",
           source: str = "", page: int = 1):  # fmt: skip
    found = [e for e in data.build(state)["events"] if matches(e, q, app, source)]
    counts = {s: sum(has(e, s, app) for e in found) for s in ("gave_up", "held", "delivered")}
    total, found = len(found), [e for e in found if not status or has(e, status, app)]
    return show(
        request, state, "events", found=found[(page - 1) * 25 : page * 25], matching=len(found),
        total=total, counts=counts, page=page, filters={"q": q, "status": status, "app": app,
                                                        "source": source},
    )  # fmt: skip


def has(event, status, app) -> bool:
    legs = [leg for leg in event["legs"] if not app or leg["app"] == app]
    if status == "delivered":
        return all(leg["state"] == "delivered" for leg in legs)
    return any(leg["state"] == status for leg in legs)


def matches(event, q, app, source) -> bool:
    person = event["customer"] or {"name": "", "email": ""}
    text = f"{event['id']} {event['type']} #{event['order']} {person['name']} {person['email']}"
    return q.strip().lower() in text.lower() and source in ("", event["source"])


@app.get("/{state}/events/{number}")
def event(request: Request, state: str, number: int):
    found = next((e for e in data.build(state)["events"] if e["id"] == number), None)
    if found is None:
        return RedirectResponse(f"/{state}/events")
    return show(request, state, "event", event=found)


@app.get("/{state}/find")
def find(request: Request, state: str, q: str = ""):
    """One box for everything: an event ID opens the event, one person opens their page."""
    q = q.strip()
    night = data.build(state)
    if any(str(e["id"]) == q for e in night["events"]):
        return RedirectResponse(f"/{state}/events/{q}")
    people = {e["customer"]["email"] for e in night["events"]
              if e["customer"] and matches(e, q, "", "")}  # fmt: skip
    if q and len(people) == 1:
        return RedirectResponse(f"/{state}/customers/{people.pop()}")
    return RedirectResponse(f"/{state}/events?q={q}")


@app.get("/{state}/customers/{email}")
def customer(request: Request, state: str, email: str):
    night = data.build(state)
    theirs = [e for e in night["events"] if e["customer"] and e["customer"]["email"] == email]
    if not theirs:
        return RedirectResponse(f"/{state}/events?q={email}")
    legs = [data.as_impact(e, app) for e in theirs for app in data.APPS]
    people, _ = impact.affected(legs, night["now"])
    late = timedelta(minutes=1)
    trouble = [r for r in people[0].ratings
               if r.is_open or r.leg.arrived_at - r.leg.received_at > late]  # fmt: skip
    return show(request, state, "customer", person=theirs[0]["customer"], theirs=theirs,
                trouble=trouble, by_id={e["id"]: e for e in theirs})  # fmt: skip


@app.get("/{state}/setup")
def setup(request: Request, state: str):
    return show(request, state, "setup", sources=data.SOURCES)


@app.get("/{state}/try")
def try_it(request: Request, state: str):
    return show(request, state, "try")


@app.post("/{state}/{rest:path}")
def pretend(request: Request, state: str, rest: str):
    back = request.headers.get("referer", f"/{state}").split("?")[0]
    return RedirectResponse(f"{back}?done=1", 303)


if __name__ == "__main__":
    uvicorn.run(app, port=8200, log_level="warning")
