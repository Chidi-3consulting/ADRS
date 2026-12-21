"""The public status page: GET /status and GET /status.json, no sign-in.

What it shows is measured, never typed in, at most once every CHECK_SECONDS per process:

    Sign-in, the app and the API    the database answers (every page and API call reads it)
    Notices, emails and disposal    the worker has started a job within WORKER_STALE_MINUTES
    calls                           (its email job runs every minute; see app/worker/jobs.py)

The page cannot report its own outage: when SafeData is down this page is down too, and it says
so. An outside monitor can watch /status.json: 200 while every part works, 503 otherwise.
Nothing here names an organisation, a user or an error message.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import timedelta

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import func, text

from app.core.clock import utcnow
from app.database import SessionLocal
from app.models import JobRun
from app.routes.site import _page

router = APIRouter()

CHECK_SECONDS = 30
WORKER_STALE_MINUTES = 15

OPERATIONAL = "operational"
DOWN = "down"
LABELS = {OPERATIONAL: "Working", DOWN: "Not working"}
SUMMARY = {OPERATIONAL: "Everything is working.", DOWN: "Part of SafeData is not working."}


def database_answers() -> bool:
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1"))
        return True
    finally:
        db.close()


def worker_is_running() -> bool:
    db = SessionLocal()
    try:
        last = db.query(func.max(JobRun.started_at)).scalar()
    finally:
        db.close()
    return last is not None and utcnow() - last <= timedelta(minutes=WORKER_STALE_MINUTES)


def measure(db_ok: Callable[[], bool], worker_ok: Callable[[], bool]) -> dict:
    """One reading of every part. A check that raises counts as not working."""
    try:
        database = bool(db_ok())
    except Exception:
        database = False
    try:
        worker = database and bool(worker_ok())
    except Exception:
        worker = False
    parts = [
        {
            "key": "app",
            "name": "Sign-in, the app and the API",
            "state": OPERATIONAL if database else DOWN,
            "note": "" if database else "Pages and API calls cannot reach your register right now.",
        },
        {
            "key": "worker",
            "name": "Notices, emails and disposal calls",
            "state": OPERATIONAL if worker else DOWN,
            "note": ""
            if worker
            else (
                "Retention notices, emails and calls to your systems are delayed. "
                "Nothing is lost: they go out when this part is back."
            ),
        },
    ]
    for p in parts:
        p["label"] = LABELS[p["state"]]
    overall = DOWN if any(p["state"] == DOWN for p in parts) else OPERATIONAL
    return {
        "status": overall,
        "summary": SUMMARY[overall],
        "components": parts,
        "checked_at": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


class _Cache:
    def __init__(self):
        self.lock = threading.Lock()
        self.at = 0.0
        self.data = None

    def get(self, read: Callable[[], dict]) -> dict:
        with self.lock:
            if self.data is not None and time.monotonic() - self.at < CHECK_SECONDS:
                return self.data
        data = read()
        with self.lock:
            self.data, self.at = data, time.monotonic()
        return data


_cache = _Cache()
# Tests replace these two.
checks = {"db": database_answers, "worker": worker_is_running}


def reading() -> dict:
    return _cache.get(lambda: measure(checks["db"], checks["worker"]))


def reset_cache() -> None:
    with _cache.lock:
        _cache.data, _cache.at = None, 0.0


@router.get("/status", response_class=HTMLResponse)
def status_page(request: Request):
    data = reading()
    checked = data["checked_at"].replace("T", " ").replace("Z", " UTC")
    response = _page(
        request, "site/status.html", "Is SafeData working?", status=data, checked=checked, check_seconds=CHECK_SECONDS
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/status.json")
def status_json():
    data = reading()
    body = {
        "status": data["status"],
        "checked_at": data["checked_at"],
        "components": [{"key": p["key"], "name": p["name"], "status": p["state"]} for p in data["components"]],
    }
    return JSONResponse(
        body, status_code=200 if data["status"] == OPERATIONAL else 503, headers={"Cache-Control": "no-store"}
    )
