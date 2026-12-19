"""Two-factor sign-in, set up by each person from their own profile.

Anyone can turn it on. Turning it off needs a current authenticator code (or a recovery code),
so a stolen session alone cannot remove it, and is refused while the person's role requires it
(app/core/twofa_policy.py)."""

import json

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.auth import decrypt_totp_secret, encrypt_totp_secret, get_session, set_session
from app.core import twofa_policy
from app.database import get_db
from app.helpers import (
    consume_recovery_code,
    generate_recovery_codes,
    get_country_regulation_labels,
    log_audit,
    totp_generate_secret,
    totp_uri,
    totp_verify,
)
from app.models import User
from app.routes.app_pages import _ctx, templates

router = APIRouter()

SETUP_KEY = "2fa_setup_secret"
CODES_KEY = "new_recovery_codes"


def _ip(request: Request):
    return request.client.host if request.client else None


def _signed_in(request: Request, db: Session):
    session = get_session(request)
    if not session or "user_id" not in session:
        return session, None
    return session, db.get(User, session["user_id"])


@router.get("/profile/2fa", response_class=HTMLResponse)
def view_twofa(request: Request, db: Session = Depends(get_db)):
    session, user = _signed_in(request, db)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)
    extra = {
        "page_title": "Two-factor sign-in",
        "active_nav": "profile",
        "user": user,
        "required": twofa_policy.role_requires(session.get("roles")),
        "new_recovery": session.pop(CODES_KEY, None),
        "setup_secret": None,
        "totp_uri": None,
    }
    if not user.twofa_enabled:
        secret = session.get(SETUP_KEY) or totp_generate_secret()
        session[SETUP_KEY] = secret
        extra["setup_secret"] = secret
        extra["totp_uri"] = totp_uri(secret, user.email, "SafeData")
    labels = get_country_regulation_labels(session.get("country", "OTHER"))
    response = templates.TemplateResponse(request=request, name="twofa.html", context=_ctx(session, labels, extra))
    set_session(response, session, request)
    return response


@router.post("/profile/2fa/enable")
def enable_twofa(request: Request, code: str = Form(""), db: Session = Depends(get_db)):
    session, user = _signed_in(request, db)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)
    if user.twofa_enabled:
        return RedirectResponse(url="/profile/2fa", status_code=303)
    secret = session.get(SETUP_KEY, "")
    if not secret or not totp_verify(secret, code):
        return RedirectResponse(url="/profile/2fa?error=code", status_code=303)
    codes = generate_recovery_codes(8)
    user.twofa_enabled = True
    user.twofa_secret = encrypt_totp_secret(secret)
    user.twofa_recovery = json.dumps(codes["hashed"])
    db.commit()
    log_audit(db, session["org_id"], "twofa_enabled", "user", user.id, user.id, {}, _ip(request))
    session.pop(SETUP_KEY, None)
    session[CODES_KEY] = codes["plain"]
    response = RedirectResponse(url="/profile/2fa?enabled=1", status_code=303)
    set_session(response, session, request)
    return response


@router.post("/profile/2fa/disable")
def disable_twofa(request: Request, code: str = Form(""), db: Session = Depends(get_db)):
    session, user = _signed_in(request, db)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)
    if not user.twofa_enabled:
        return RedirectResponse(url="/profile/2fa", status_code=303)
    if twofa_policy.role_requires(session.get("roles")):
        return RedirectResponse(url="/profile/2fa?error=required", status_code=303)
    ok = totp_verify(decrypt_totp_secret(user.twofa_secret), code)
    if not ok and user.twofa_recovery:
        hashed = json.loads(user.twofa_recovery) if isinstance(user.twofa_recovery, str) else user.twofa_recovery
        ok = consume_recovery_code(hashed or [], code) is not None
    if not ok:
        return RedirectResponse(url="/profile/2fa?error=code", status_code=303)
    user.twofa_enabled, user.twofa_secret, user.twofa_recovery = False, None, None
    db.commit()
    log_audit(db, session["org_id"], "twofa_disabled", "user", user.id, user.id, {}, _ip(request))
    return RedirectResponse(url="/profile/2fa?disabled=1", status_code=303)
