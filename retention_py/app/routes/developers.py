"""The public API reference: GET /developers, no sign-in.

The interactive docs and the raw API description stay off in production (main.api_doc_urls), so
the full route list is not handed to anyone who asks. This page is the written reference for the
calls a customer's systems make. Every limit on it is read from the code that enforces it.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

from app.routes import api_v1
from app.routes.site import _page

router = APIRouter()

# The permissions a key can be given (integrations_routes.handle_create_key accepts these).
PERMISSIONS = (
    ("ingest", "Add records, one at a time or in batches."),
    ("consent", "Send a consent withdrawal for a record."),
    ("terminate", "Say a relationship has ended, which starts the clock on records kept until then."),
    ("read", "Read a record's status, your categories, your dashboard figures and the audit check."),
    ("dispose", "Confirm that your system deleted a record. Never given unless you tick it."),
)

# The disposal kit customers download from the page. Only these files are served.
KIT_DIR = Path(__file__).resolve().parents[2] / "disposal_kit"
KIT_FILES = {
    "README.md": "README.md",
    "safedata_disposal.py": "python/safedata_disposal.py",
    "example_server.py": "python/example_server.py",
    "safedata-disposal.js": "node/safedata-disposal.js",
    "example-server.js": "node/example-server.js",
}
# Disposal calls (app.enterprise.process_disposal_dispatches and app.worker.jobs "dispatch").
DISPOSAL_TIMEOUT_SECONDS = 20
DISPOSAL_TRIES_DEFAULT = 3
DISPOSAL_RETRY_MINUTES = 10

RATE_LIMIT_DEFAULT = 60
RATE_LIMIT_RANGE = (1, 6000)


@router.get("/developers", response_class=HTMLResponse)
def developers(request: Request):
    return _page(
        request,
        "site/developers.html",
        "API reference",
        permissions=PERMISSIONS,
        max_batch=api_v1.MAX_BATCH_SIZE,
        max_ref=api_v1.MAX_REF_LEN,
        max_text=api_v1.MAX_TEXT_LEN,
        earliest=api_v1.EARLIEST_DATE.isoformat(),
        failed_auth_per_min=api_v1.FAILED_AUTH_PER_MIN,
        rate_default=RATE_LIMIT_DEFAULT,
        rate_range=RATE_LIMIT_RANGE,
        kit_files=KIT_FILES,
        disposal_timeout=DISPOSAL_TIMEOUT_SECONDS,
        disposal_tries=DISPOSAL_TRIES_DEFAULT,
        disposal_retry_minutes=DISPOSAL_RETRY_MINUTES,
    )


@router.get("/developers/kit/{name}")
def disposal_kit_file(name: str):
    """One file of the disposal kit, as a download. Names outside KIT_FILES are 404."""
    rel = KIT_FILES.get(name)
    if rel is None or not (KIT_DIR / rel).is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(KIT_DIR / rel, media_type="text/plain; charset=utf-8", filename=name)
