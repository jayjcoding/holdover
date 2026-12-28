"""Look at the screens not yet on real data:  uv run python -m design   (http://127.0.0.1:8200)"""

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
        "path": request.url.path.removeprefix(f"/{state}"),
        "places": [("", "Now"), ("/incidents", "Incidents")],
        "needs_you": sum(app["gave_up"] for app in night["apps"]),
        "notice": request.query_params.get("done") and "This is only a preview. Nothing was sent.",
        "Level": impact.Level, **night,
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


@app.get("/{state}/{rest:path}")
def now_real(state: str, rest: str):
    return PlainTextResponse(f"/{rest} now runs on real data. Start it with: python -m holdover")


@app.post("/{state}/{rest:path}")
def pretend(request: Request, state: str, rest: str):
    back = request.headers.get("referer", f"/{state}").split("?")[0]
    return RedirectResponse(f"{back}?done=1", 303)


if __name__ == "__main__":
    uvicorn.run(app, port=8200, log_level="warning")
