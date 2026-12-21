"""Single sign-on pages: start at Microsoft/Google, come back, and connect or disconnect accounts.

One short-lived signed cookie carries the state, nonce and PKCE verifier between the start
and the callback; it is deleted on the way back so a callback cannot be replayed."""
import dataclasses
import hmac
import logging
import os
import secrets
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from app.auth import build_session_data, get_session, hash_password, set_session
from app.config import APP_URL, COOKIE_SECURE, SECRET_KEY
from app.core import legal, oidc
from app.core.clock import utcnow
from app.core.permissions import LEGACY_ROLE
from app.database import get_db
from app.domain.org import invitations as inv
from app.domain.org import sso
from app.helpers import log_audit
from app.models import Organization, User, UserIdentity

log = logging.getLogger("safedata.sso")
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                   "templates"))
router = APIRouter()

COOKIE = "SafeData_sso"
MAX_AGE = 600  # seconds to complete the sign-in at the provider
_ser = URLSafeTimedSerializer(SECRET_KEY, salt="SafeData-sso")


def _ip(request: Request):
    return request.client.host if request.client else None


def _redirect_uri(name: str) -> str:
    return f"{APP_URL}/sso/{name}/callback"


def _login_error(request: Request, message: str, status: int = 200):
    resp = templates.TemplateResponse(request=request, name="login.html", status_code=status, context={
        "page_title": "Sign In | SafeData", "wl_name": "SafeData", "wl_footer": "3Consulting Limited",
        "flash_error": message})
    resp.delete_cookie(COOKIE, path="/sso/")
    return resp


@router.get("/sso/{name}/start")
def start(name: str, request: Request, purpose: str = "login", token: str = "", terms: str = "",
          db: Session = Depends(get_db)):
    p = oidc.provider(name)
    if p is None:
        raise HTTPException(status_code=404, detail="Not found")
    data = {"p": name, "purpose": purpose, "state": secrets.token_urlsafe(32), "nonce": secrets.token_urlsafe(32),
            "verifier": secrets.token_urlsafe(64)}
    hint = None
    if purpose == "invite":
        found = inv.find(db, token)
        if found is None:
            return _login_error(request, "This invitation is no longer valid. Ask for a new one.", 400)
        if terms != legal.LEGAL_VERSION:  # accepted on the invitation page (team.handle_accept_invite)
            return RedirectResponse(url=f"/invite/accept?token={quote(token)}&error=terms", status_code=303)
        data["invite"], data["terms"], hint = token, terms, found.email
    elif purpose == "link":
        session = get_session(request)
        if not session or "user_id" not in session:
            return RedirectResponse(url="/login", status_code=303)
        data["uid"], data["sid"] = session["user_id"], session.get("_sid")
    elif purpose != "login":
        raise HTTPException(status_code=400, detail="Unknown sign-in purpose")
    url = oidc.authorization_url(p, state=data["state"], nonce=data["nonce"], verifier=data["verifier"],
                                 redirect_uri=_redirect_uri(name), login_hint=hint)
    resp = RedirectResponse(url=url, status_code=303)
    resp.set_cookie(COOKIE, _ser.dumps(data), max_age=MAX_AGE, httponly=True, samesite="lax", secure=COOKIE_SECURE,
                    path="/sso/")
    return resp


def finish_sign_in(request: Request, db: Session, user: User, method: str):
    """Signed in by SSO: same checks and session as a password sign-in (2FA still applies)."""
    if not user.is_active or user.deleted_at is not None:
        return _login_error(request, "This account is disabled. Ask your administrator.")
    if user.twofa_enabled:
        redir = RedirectResponse(url="/login/2fa", status_code=303)
        set_session(redir, {"2fa_pending_user": user.id, "auth_method": method})
        redir.delete_cookie(COOKIE, path="/sso/")
        return redir
    org = db.get(Organization, user.organization_id)
    session_data = build_session_data(user, org, extra={"auth_method": method})
    user.last_login_at = utcnow()
    db.commit()
    log_audit(db, org.id, "login_success", "user", user.id, user.id, {"email": user.email, "method": method},
              _ip(request))
    redir = RedirectResponse(url="/dashboard", status_code=303)
    set_session(redir, session_data, request)
    redir.delete_cookie(COOKIE, path="/sso/")
    return redir


@router.get("/sso/{name}/callback", response_class=HTMLResponse)
def callback(name: str, request: Request, code: str = "", state: str = "", error: str = "",
             db: Session = Depends(get_db)):
    p = oidc.provider(name)
    if p is None:
        raise HTTPException(status_code=404, detail="Not found")
    if error:
        return _login_error(request, f"Sign-in with {p.label} was cancelled.")
    try:
        data = _ser.loads(request.cookies.get(COOKIE, ""), max_age=MAX_AGE)
    except BadSignature:
        return _login_error(request, "This sign-in took too long or was already used. Please start again.", 400)
    if data.get("p") != name or not hmac.compare_digest(str(data.get("state", "")), state):
        return _login_error(request, "This sign-in could not be verified. Please start again.", 400)
    try:
        ident = oidc.complete(p, code, data["verifier"], _redirect_uri(name), data["nonce"])
    except oidc.OIDCError as e:
        log.warning("SSO sign-in failed: %s", e)
        return _login_error(request, f"Sign-in with {p.label} could not be completed. Please try again.")
    ident = dataclasses.replace(ident, email=ident.email.strip().lower())
    method = f"sso:{name}"
    if data["purpose"] == "invite":
        return _accept_invite(request, db, p, ident, data.get("invite", ""), method, data.get("terms", ""))
    if data["purpose"] == "link":
        return _link(request, db, p, ident, data)
    user, problem = sso.user_for_sign_in(db, ident)
    if problem == "no_account":
        return _login_error(request, f"There is no SafeData account for {ident.email}. SafeData accounts are by "
                                     "invitation: ask your administrator to invite you.")
    if problem == "not_vouched":
        return _login_error(request, f"{p.label} did not confirm that {ident.email} is yours. Sign in with your "
                                     f"password once and connect {p.label} from your profile, or ask your "
                                     "administrator to register your organisation's Microsoft tenant.")
    return finish_sign_in(request, db, user, method)


def _accept_invite(request, db, p, ident, token, method, terms=""):
    found = inv.find(db, token)
    if found is None:
        return _login_error(request, "This invitation is no longer valid. Ask for a new one.")
    if terms != legal.LEGAL_VERSION:
        return _login_error(request, "Open the invitation again and accept the Terms of Service to join.")
    if ident.email != found.email.lower():
        return _login_error(request, f"You signed in to {p.label} as {ident.email}, but the invitation is for "
                                     f"{found.email}. Sign in with that account instead.")
    if not sso.vouched(db, ident, org_id=found.organization_id):
        return _login_error(request, f"{p.label} did not confirm that {ident.email} is yours. Accept the "
                                     "invitation with a password instead.")
    owner = sso.linked_user(db, ident)
    user = db.query(User).filter(User.email == found.email, User.deleted_at.is_(None)).first()
    if owner is not None and (user is None or owner.id != user.id):
        return _login_error(request, f"This {p.label} account is already connected to another SafeData user.")
    if user is None:
        user = User(organization_id=found.organization_id, name=found.name, email=found.email,
                    password_hash=hash_password(secrets.token_urlsafe(32)),  # nobody knows it; reset sets one
                    role=LEGACY_ROLE[found.role], is_active=True, email_verified_at=utcnow())
        db.add(user)
        db.commit()
    elif not user.is_active:
        return _login_error(request, "This account is disabled. Ask your administrator.")
    sso.link(db, user, ident)
    legal.record_acceptance(user)
    db.commit()
    inv.accept(db, found, user.id)
    log_audit(db, found.organization_id, "invitation_accepted", "user", user.id, user.id,
              {"email": found.email, "role": found.role, "scope": f"{found.scope_type}:{found.scope_id}",
               "method": method, "terms_version": legal.LEGAL_VERSION}, _ip(request))
    return finish_sign_in(request, db, user, method)


def _link(request, db, p, ident, data):
    session = get_session(request)
    if not session or session.get("user_id") != data.get("uid") or session.get("_sid") != data.get("sid"):
        return RedirectResponse(url="/login", status_code=303)
    user = db.get(User, session["user_id"])
    try:
        sso.link(db, user, ident)
    except sso.IdentityTaken:
        resp = RedirectResponse(url="/profile?sso_error=already#signin", status_code=303)
        resp.delete_cookie(COOKIE, path="/sso/")
        return resp
    log_audit(db, session["org_id"], "sso_identity_linked", "user", user.id, user.id,
              {"provider": p.name, "email": ident.email}, _ip(request))
    resp = RedirectResponse(url="/profile?linked=1#signin", status_code=303)
    resp.delete_cookie(COOKIE, path="/sso/")
    return resp


@router.post("/profile/identities/{iid}/remove")
def remove_identity(iid: int, request: Request, db: Session = Depends(get_db)):
    session = get_session(request)
    if not session or "user_id" not in session:
        return RedirectResponse(url="/login", status_code=303)
    row = db.query(UserIdentity).filter_by(id=iid, user_id=session["user_id"]).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Not found")
    others = db.query(UserIdentity).filter(UserIdentity.user_id == row.user_id, UserIdentity.id != row.id).count()
    if not others and not sso.password_allowed(db, row.user_id, db.get(Organization, session["org_id"])):
        return RedirectResponse(url="/profile?sso_error=required#signin", status_code=303)
    details = {"provider": row.provider, "email": row.email}
    db.delete(row)
    db.commit()
    log_audit(db, session["org_id"], "sso_identity_removed", "user", session["user_id"], session["user_id"],
              details, _ip(request))
    return RedirectResponse(url="/profile#signin", status_code=303)


# ── The organisation's policy (Owners and group Administrators) ─────────────────────────

from app.core.context import Ctx, require, tenant_context  # noqa: E402

admin_router = APIRouter(dependencies=[Depends(tenant_context)])


def _group_admin(ctx: Ctx) -> None:
    if not any(r in ("owner", "admin") and st == "group" for r, st, _ in ctx.memberships):
        raise HTTPException(status_code=403, detail="Only the group's Owners and Administrators can change this")


@admin_router.get("/settings/sso", response_class=HTMLResponse)
def view_sso_settings(request: Request, db: Session = Depends(get_db),
                      ctx: Ctx = Depends(require("settings.manage"))):
    _group_admin(ctx)
    session = get_session(request)
    org = db.get(Organization, ctx.org_id)
    return templates.TemplateResponse(request=request, name="sso_settings.html", context={
        "page_title": "Single sign-on", "active_nav": "sso",
        "user_name": session["user_name"], "user_role": session["role"], "org_name": session["org_name"],
        "org_status": session["org_status"], "org_domain": session["org_domain"], "law_label": "",
        "org": org, "tenant_text": "\n".join(org.entra_tenant_ids or []),
        "providers": oidc.enabled_providers(), "app_url": APP_URL,
    })


@admin_router.post("/settings/sso")
def save_sso_settings(request: Request, entra_tenant_ids: str = Form(""), sso_required: str = Form(""),
                      db: Session = Depends(get_db), ctx: Ctx = Depends(require("settings.manage"))):
    _group_admin(ctx)
    raw = [t.strip().lower() for t in entra_tenant_ids.replace(",", "\n").splitlines() if t.strip()]
    if any(not oidc.is_guid(t) or t == oidc.CONSUMER_TENANT for t in raw):
        return RedirectResponse(url="/settings/sso?error=invalid_tenant", status_code=303)
    required = sso_required in ("1", "on", "true")
    if required and not oidc.enabled_providers():
        return RedirectResponse(url="/settings/sso?error=no_providers", status_code=303)
    org = db.get(Organization, ctx.org_id)
    before = {"entra_tenant_ids": org.entra_tenant_ids or [], "sso_required": bool(org.sso_required)}
    org.entra_tenant_ids = list(dict.fromkeys(raw)) or None
    org.sso_required = required
    db.commit()
    log_audit(db, ctx.org_id, "sso_settings_changed", "organization", ctx.org_id, ctx.user_id,
              {"before": before, "after": {"entra_tenant_ids": org.entra_tenant_ids or [],
                                           "sso_required": required}}, _ip(request))
    return RedirectResponse(url="/settings/sso?saved=1", status_code=303)
