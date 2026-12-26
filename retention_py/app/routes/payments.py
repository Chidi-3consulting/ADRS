"""Flutterwave's webhook. Public (no session) and outside CSRF (under /webhooks/): it is checked by
the verif-hash header, and the payment itself is checked with Flutterwave's API before anything
is recorded (app/core/payments.py)."""

import os

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core import flutterwave, payments
from app.database import get_db

router = APIRouter()


@router.post("/webhooks/flutterwave")
async def flutterwave_webhook(request: Request, db: Session = Depends(get_db)):
    if not flutterwave.configured() or not (os.environ.get("FLUTTERWAVE_WEBHOOK_HASH") or "").strip():
        return JSONResponse({"detail": "Not found"}, status_code=404)
    if not flutterwave.webhook_hash_ok(request.headers.get("verif-hash")):
        return JSONResponse({"error": "not allowed"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = None
    data = body.get("data") if isinstance(body, dict) else None
    transaction_id = str(data.get("id") or "") if isinstance(data, dict) else ""
    if not transaction_id.isdigit():
        return JSONResponse({"ok": True, "ignored": "no transaction"})
    result = payments.record(db, transaction_id)
    if result.outcome == "error":
        return JSONResponse({"error": "try again"}, status_code=503)  # Flutterwave retries
    return JSONResponse({"ok": True})
