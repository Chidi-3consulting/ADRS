"""
SafeData Public Routes — landing, login, register, password reset, logout.

Security integrations:
  - Login brute-force throttling
  - Login attempt recording (success + failure)
  - Password policy enforcement on registration and password reset
  - Session timestamps for timeout enforcement
"""
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Request, Response, Form, Depends, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
import secrets
import hashlib

from app.core.net import client_ip
from app.database import get_db
from app.config import APP_URL, APP_HOST
from app.models import User, Organization, DataCategory, PasswordReset
from app.auth import (
    hash_password, verify_password, DUMMY_PASSWORD_HASH, set_session, clear_session, get_session,
    build_session_data, record_login_attempt, login_throttle_seconds,
    password_policy_error, check_password_history, record_password_history,
)
from app.helpers import (
    SafeData_SUPPORTED_COUNTRIES, detect_visitor_currency, get_country_regulation_labels,
    provision_org_categories, get_framework_badge, totp_verify, consume_recovery_code,
    send_system_email, log_audit, email_password_reset, _escape_html, get_visitor_country,
    is_free_tier_domain,
)

templates_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates")
templates = Jinja2Templates(directory=templates_path)
templates.env.globals['get_framework_badge'] = get_framework_badge
templates.env.globals['unread_notifications_count'] = 0

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def view_landing(request: Request, db: Session = Depends(get_db)):
    session = get_session(request)
    if session and "user_id" in session:
        return RedirectResponse(url="/dashboard", status_code=303)

    from app.core import pricing

    country = get_visitor_country(request)
    if country not in SafeData_SUPPORTED_COUNTRIES:
        country = "US"
    band = pricing.band_for(country)

    return templates.TemplateResponse(request=request, name="landing.html", context={
        "page_title": "SafeData | Data retention and consent withdrawal",
        "wl_name": "SafeData",
        "wl_footer": "3Consulting Limited",
        "country_code": country,
        "country_name": SafeData_SUPPORTED_COUNTRIES[country],
        "countries": sorted(SafeData_SUPPORTED_COUNTRIES.items(), key=lambda kv: kv[1]),
        "quotes": pricing.quotes(country),
        "band": band,
        "band_share": int(pricing.BAND_SHARE[band] * 100),
    })


@router.get("/safedata", response_class=HTMLResponse)
def view_safedata_content(request: Request):
    return templates.TemplateResponse(request=request, name="safedata_content.html", context={
        "page_title": "SafeData | Data retention",
        "page_description": "A practical, accountable approach to information retention and lifecycle governance.",
        "wl_name": "SafeData",
        "wl_footer": "3Consulting Limited",
        "app_url": APP_URL,
    })


@router.get("/login", response_class=HTMLResponse)
def view_login(request: Request):
    session = get_session(request)
    if session and "user_id" in session:
        return RedirectResponse(url="/dashboard", status_code=303)

    # A6: Show session expiry message
    expired = request.query_params.get("expired", "")
    flash_msg = "Your session has expired. Please sign in again." if expired == "1" else None

    return templates.TemplateResponse(request=request, name="login.html", context={
        "page_title": "Sign In | SafeData",
        "wl_name": "SafeData",
        "wl_footer": "3Consulting Limited",
        "flash_error": flash_msg,
    })


@router.post("/login")
def handle_login(
    response: Response,
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db)
):
    email = email.strip().lower()
    ip = client_ip(request)

    # ── Brute-force throttle check ──
    wait = login_throttle_seconds(db, email, ip)
    if wait > 0:
        return templates.TemplateResponse(request=request, name="login.html", context={
            "page_title": "Sign In | SafeData",
            "wl_name": "SafeData",
            "wl_footer": "3Consulting Limited",
            "flash_error": f"Too many failed attempts. Try again in {wait} seconds."
        })

    user = db.query(User).filter(User.email == email, User.is_active == True).first()
    # SEC: always run bcrypt against a real hash, known user or not, so an
    # unregistered email doesn't come back measurably faster than a wrong
    # password on a real account (DUMMY_PASSWORD_HASH in app/auth.py).
    password_ok = verify_password(password, user.password_hash if user else DUMMY_PASSWORD_HASH)
    if not user or not password_ok:
        # Every failure, known account or not, feeds the brute-force throttle.
        record_login_attempt(db, email, ip, success=False)
        # The audit log is per organisation. An unknown email belongs to none,
        # so it is recorded only in login_attempts above. (Writing it with
        # organization_id=0 violated the foreign key on PostgreSQL and turned
        # every unknown-email login into an HTTP 500.)
        if user is not None:
            log_audit(db, user.organization_id, "login_failed", "user",
                      user.id, None, {"email": email, "ip": ip}, ip)
        return templates.TemplateResponse(request=request, name="login.html", context={
            "page_title": "Sign In | SafeData",
            "wl_name": "SafeData",
            "wl_footer": "3Consulting Limited",
            "flash_error": "Invalid email credentials or inactive account."
        })

    # The organisation may require Microsoft / Google sign-in (Owners keep their password).
    from app.domain.org.sso import password_allowed
    home = db.query(Organization).filter(Organization.id == user.organization_id).first()
    if not password_allowed(db, user.id, home):
        log_audit(db, home.id, "login_refused_sso_required", "user", user.id, None, {"email": email}, ip)
        return templates.TemplateResponse(request=request, name="login.html", context={
            "page_title": "Sign In | SafeData",
            "wl_name": "SafeData",
            "wl_footer": "3Consulting Limited",
            "flash_error": f"{home.name} requires signing in with Microsoft or Google. Use a button below."
        })

    # Record successful attempt
    record_login_attempt(db, email, ip, success=True)

    # Check 2FA
    if user.twofa_enabled:
        redir = RedirectResponse(url="/login/2fa", status_code=303)
        set_session(redir, {"2fa_pending_user": user.id, "auth_method": "password"})
        return redir

    org = db.query(Organization).filter(Organization.id == user.organization_id).first()
    session_data = build_session_data(user, org, extra={"auth_method": "password"})

    # Gap 10: Regenerate CSRF token on login to prevent session fixation
    import secrets as _secrets
    session_data["csrf_token"] = _secrets.token_hex(32)

    user.last_login_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()

    log_audit(db, org.id, "login_success", "user", user.id, user.id, {"email": email, "role": user.role}, ip)

    redir = RedirectResponse(url="/dashboard", status_code=303)
    set_session(redir, session_data, request)
    return redir


@router.get("/login/2fa", response_class=HTMLResponse)
def view_2fa(request: Request):
    session = get_session(request)
    if not session or "2fa_pending_user" not in session:
        return RedirectResponse(url="/login", status_code=303)

    return templates.TemplateResponse(request=request, name="twofa_challenge.html", context={
        "page_title": "Two-Factor Authentication | SafeData",
        "wl_name": "SafeData"
    })


@router.post("/login/2fa")
def handle_2fa(
    response: Response,
    request: Request,
    code: str = Form(...),
    db: Session = Depends(get_db)
):
    session = get_session(request)
    if not session or "2fa_pending_user" not in session:
        return RedirectResponse(url="/login", status_code=303)

    pending_id = session["2fa_pending_user"]
    user = db.query(User).filter(User.id == pending_id, User.is_active == True).first()
    if not user:
        redir = RedirectResponse(url="/login", status_code=303)
        clear_session(redir)
        return redir

    from app.auth import decrypt_totp_secret
    ip = client_ip(request)
    # A six-digit code can be guessed if attempts are free: share the sign-in failure throttle.
    wait = login_throttle_seconds(db, user.email, ip)
    if wait > 0:
        return templates.TemplateResponse(request=request, name="twofa_challenge.html", context={
            "page_title": "Two-Factor Authentication | SafeData",
            "wl_name": "SafeData",
            "error": f"Too many failed attempts. Try again in {wait} seconds."
        })
    ok = False
    if totp_verify(decrypt_totp_secret(user.twofa_secret), code):
        ok = True
    else:
        # Try recovery codes
        import json
        try:
            recovery_list = json.loads(user.twofa_recovery or "[]")
        except Exception:
            recovery_list = []

        remaining = consume_recovery_code(recovery_list, code)
        if remaining is not None:
            user.twofa_recovery = json.dumps(remaining)
            db.commit()
            ok = True

    if ok:
        org = db.query(Organization).filter(Organization.id == user.organization_id).first()
        method = session.get("auth_method", "password")
        session_data = build_session_data(user, org, extra={"auth_method": method})

        # Gap 10: Regenerate CSRF token on 2FA login
        import secrets as _secrets
        session_data["csrf_token"] = _secrets.token_hex(32)

        user.last_login_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()

        ip = client_ip(request)
        log_audit(db, org.id, "2fa_login_success", "user", user.id, user.id, {"email": user.email, "method": method}, ip)

        redir = RedirectResponse(url="/dashboard", status_code=303)
        set_session(redir, session_data, request)
        return redir

    record_login_attempt(db, user.email, ip, success=False)
    return templates.TemplateResponse(request=request, name="twofa_challenge.html", context={
        "page_title": "Two-Factor Authentication | SafeData",
        "wl_name": "SafeData",
        "error": "Invalid verification code or recovery code."
    })


@router.get("/forgot_password", response_class=HTMLResponse)
def view_forgot_password(request: Request):
    return templates.TemplateResponse(request=request, name="forgot_password.html", context={
        "page_title": "Forgot Password | SafeData",
        "wl_name": "SafeData"
    })


@router.post("/forgot_password")
def handle_forgot_password(
    request: Request,
    email: str = Form(...),
    db: Session = Depends(get_db)
):
    email = email.strip().lower()
    user = db.query(User).filter(User.email == email, User.is_active == True).first()
    # At most 3 reset e-mails per address per hour, so the form cannot be used to flood a mailbox.
    recent = db.query(PasswordReset).filter(
        PasswordReset.email == email,
        PasswordReset.token_hash.notlike("ev\\_%", escape="\\"),
        PasswordReset.expires_at > datetime.utcnow() + timedelta(minutes=0),
    ).count() if user else 0
    if user and recent < 3:
        raw_token = secrets.token_hex(32)
        token_hash = hashlib.sha256(raw_token.encode('utf-8')).hexdigest()

        reset_row = PasswordReset(
            email=email,
            token_hash=token_hash,
            expires_at=datetime.utcnow() + timedelta(hours=1),
            used=False
        )
        db.add(reset_row)
        db.commit()

        # Built from the configured address, never from the Host header the caller sent.
        from urllib.parse import quote
        reset_link = f"{APP_URL}/reset_password?email={quote(email)}&token={raw_token}"
        subject, html = email_password_reset(user.name, reset_link)
        send_system_email(db, email, subject, html)

    return templates.TemplateResponse(request=request, name="forgot_password.html", context={
        "page_title": "Forgot Password | SafeData",
        "wl_name": "SafeData",
        "done": True
    })


@router.get("/reset_password", response_class=HTMLResponse)
def view_reset_password(
    request: Request,
    email: str = "",
    token: str = "",
    db: Session = Depends(get_db)
):
    token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
    reset = db.query(PasswordReset).filter(
        PasswordReset.email == email,
        PasswordReset.token_hash == token_hash,
        PasswordReset.used == False,
        PasswordReset.expires_at > datetime.utcnow()
    ).first()

    return templates.TemplateResponse(request=request, name="reset_password.html", context={
        "page_title": "Set New Password | SafeData",
        "wl_name": "SafeData",
        "valid_token": bool(reset),
        "email": email,
        "token": token
    })


@router.post("/reset_password")
def handle_reset_password(
    request: Request,
    email: str = Form(...),
    token: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    db: Session = Depends(get_db)
):
    token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
    reset = db.query(PasswordReset).filter(
        PasswordReset.email == email,
        PasswordReset.token_hash == token_hash,
        PasswordReset.used == False,
        PasswordReset.expires_at > datetime.utcnow()
    ).first()

    if not reset:
        return templates.TemplateResponse(request=request, name="reset_password.html", context={
            "page_title": "Set New Password | SafeData",
            "wl_name": "SafeData",
            "valid_token": False
        })

    if password != password_confirm:
        return templates.TemplateResponse(request=request, name="reset_password.html", context={
            "page_title": "Set New Password | SafeData",
            "wl_name": "SafeData",
            "valid_token": True,
            "email": email,
            "token": token,
            "error": "Passwords do not match."
        })

    # ── Password policy enforcement ──
    policy_err = password_policy_error(password)
    if policy_err:
        return templates.TemplateResponse(request=request, name="reset_password.html", context={
            "page_title": "Set New Password | SafeData",
            "wl_name": "SafeData",
            "valid_token": True,
            "email": email,
            "token": token,
            "error": policy_err,
        })

    user = db.query(User).filter(User.email == email, User.is_active == True).first()
    if user:
        # Gap 3: Check password history before allowing reset
        if check_password_history(db, user.id, password):
            return templates.TemplateResponse(request=request, name="reset_password.html", context={
                "page_title": "Set New Password | SafeData",
                "wl_name": "SafeData",
                "valid_token": True,
                "email": email,
                "token": token,
                "error": "You cannot reuse a recent password. Please choose a different one.",
            })

        new_hash = hash_password(password)
        user.password_hash = new_hash
        user.must_change_password = False  # Clear enforcement flag
        reset.used = True
        db.commit()

        # Gap 3: Record in password history
        record_password_history(db, user.id, new_hash)

        ip = client_ip(request)
        log_audit(db, user.organization_id, "password_reset_completed", "user", user.id, user.id, {"email": email}, ip)

    return templates.TemplateResponse(request=request, name="reset_password.html", context={
        "page_title": "Set New Password | SafeData",
        "wl_name": "SafeData",
        "ok": True
    })


# Sign-up limits: a bot cannot create workspaces or send verification mail without end. The
# domain limit holds even when the visitor's address cannot be trusted (app/core/net.py).
REGISTER_PER_IP_PER_HOUR = int(os.environ.get("REGISTER_PER_IP_PER_HOUR", "5"))
REGISTER_PER_DOMAIN_PER_DAY = int(os.environ.get("REGISTER_PER_DOMAIN_PER_DAY", "3"))
VERIFICATION_EMAILS_PER_HOUR = 3


def _registration_limited(db: Session, ip: str, domain: str) -> bool:
    from app.core.clock import utcnow
    from app.models import AuditLog
    now = utcnow()
    by_ip = db.query(AuditLog).filter(
        AuditLog.action == "user_registered", AuditLog.ip_address == ip,
        AuditLog.created_at >= now - timedelta(hours=1),
    ).execution_options(skip_tenant_filter=True).count()
    by_domain = db.query(Organization).filter(
        Organization.primary_domain == domain, Organization.created_at >= now - timedelta(days=1),
    ).execution_options(skip_tenant_filter=True).count()
    return by_ip >= REGISTER_PER_IP_PER_HOUR or by_domain >= REGISTER_PER_DOMAIN_PER_DAY


@router.get("/register", response_class=HTMLResponse)
def view_register(request: Request):
    session = get_session(request)
    if session and "user_id" in session:
        return RedirectResponse(url="/dashboard", status_code=303)

    return templates.TemplateResponse(request=request, name="register.html", context={
        "page_title": "Start Free Trial | SafeData",
        "countries": SafeData_SUPPORTED_COUNTRIES,
        "wl_name": "SafeData",
        "wl_footer": "3Consulting Limited"
    })


@router.post("/register")
def handle_register(
    response: Response,
    request: Request,
    org_name: str = Form(...),
    domain: str = Form(...),
    user_name: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    country: str = Form(...),
    accept_terms: str = Form(""),
    db: Session = Depends(get_db)
):
    import re

    from app.core.legal import LEGAL_VERSION

    # Normalise inputs
    org_name = org_name.strip()
    domain = domain.strip().lower()
    user_name = user_name.strip()
    email = email.strip().lower()

    # Strip leading http(s):// or www. from domain input (common user mistake)
    domain = re.sub(r'^https?://', '', domain)
    domain = re.sub(r'^www\.', '', domain)
    domain = domain.rstrip('/')

    # Helper: return to form with error + retained values
    def _error(msg: str, status_code: int = 200):
        return templates.TemplateResponse(request=request, name="register.html", status_code=status_code, context={
            "page_title": "Start Free Trial | SafeData",
            "countries": SafeData_SUPPORTED_COUNTRIES,
            "wl_name": "SafeData",
            "wl_footer": "3Consulting Limited",
            "flash_error": msg,
            "form_org_name": org_name,
            "form_domain": domain,
            "form_user_name": user_name,
            "form_email": email,
            "form_country": country,
        })

    ip = client_ip(request)
    if _registration_limited(db, ip, domain):
        return _error("Too many sign-ups from here in a short time. Please try again in an hour, "
                      "or contact support@safedata.3consult-ng.com.", status_code=429)

    if accept_terms not in ("1", "on", "true"):
        return _error("Please accept the Terms of Service and the Data Processing Agreement to continue.")

    # ── Domain format validation ──
    # Supports any valid TLD: .com, .co.uk, .org, .ng, .io, .tech, .edu, etc.
    # Pattern: one or more labels separated by dots, each label is 1-63 alphanum/hyphens,
    # and the TLD must be at least 2 chars (letters only).
    domain_regex = r'^(?!-)[a-z0-9-]{1,63}(?<!-)(\.[a-z0-9-]{1,63})*\.[a-z]{2,}$'
    if not re.match(domain_regex, domain):
        return _error(
            "Invalid domain format. Enter your company domain without http:// "
            "(e.g. company.com, firm.co.uk, org.ng)."
        )

    # ── Password confirmation ──
    if password != password_confirm:
        return _error("Passwords do not match. Please re-enter.")

    # ── Password policy enforcement ──
    policy_err = password_policy_error(password)
    if policy_err:
        return _error(policy_err)

    # ── Email must belong to the declared domain ──
    email_domain = email.split("@")[-1] if "@" in email else ""
    if email_domain != domain:
        return _error(
            f"Your email must use the domain you registered ({domain}). "
            f"Got @{email_domain} instead."
        )

    # ── Uniqueness checks ──
    # Only a domain some organisation has *proved* it owns blocks a sign-up; an unverified
    # earlier sign-up never locks the real company out.
    from app.domain.org.domains import verified_owner
    if verified_owner(db, domain) is not None:
        return _error(f"An organisation using {domain} already uses SafeData. "
                      "Ask your SafeData administrator to invite you.")
    if db.query(User).filter(User.email == email).first():
        return _error("This email address is already registered.")

    # ── Create organisation ──
    now_utc = datetime.utcnow()
    is_3consult = is_free_tier_domain(domain)
    org = Organization(
        name=org_name,
        slug=_unique_slug(db, org_name),
        primary_domain=domain,
        country=country,
        tier="enterprise" if is_3consult else "core",
        status="active" if is_3consult else "trial",
        subscription_status="active" if is_3consult else "trial",
        trial_ends_at=None if is_3consult else (now_utc + timedelta(days=14)),
    )
    db.add(org)
    db.commit()
    db.refresh(org)
    from app.domain.org.structure import create_default_entity
    create_default_entity(db, org)

    provision_org_categories(db, org.id, country)

    pwd = hash_password(password)
    user = User(
        organization_id=org.id,
        name=user_name,
        email=email,
        password_hash=pwd,
        role="admin",
        is_active=True,
        email_verified_at=None,  # confirmed by the emailed link before anything else opens
        terms_version=LEGAL_VERSION,
        terms_accepted_at=datetime.utcnow(),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    from app.domain.org.memberships import grant
    grant(db, user.id, org.id, "owner")

    record_login_attempt(db, email, ip, success=True)
    log_audit(db, org.id, "user_registered", "user", user.id, user.id, {"email": email}, ip)

    # Gap 3: Record initial password in history
    record_password_history(db, user.id, pwd)

    # Confirm the address first; the welcome email follows the confirmation.
    _send_verification(db, user)

    session_data = build_session_data(user, org)

    redir = RedirectResponse(url="/verify_email", status_code=303)
    set_session(redir, session_data, request)
    return redir


def _unique_slug(db: Session, name: str) -> str:
    import re as _re
    base = _re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:44] or "org"
    slug, n = base, 1
    while db.query(Organization.id).filter(Organization.slug == slug).first() is not None:
        n += 1
        slug = f"{base}-{n}"
    return slug


def _send_verification(db: Session, user) -> None:
    from app.auth import issue_email_verification_token
    from app.helpers import email_verification, send_system_email
    raw_token = issue_email_verification_token(db, user.id)
    if raw_token:
        subject, html = email_verification(user.name, f"{APP_URL}/verify_email?token={raw_token}")
        send_system_email(db, user.email, subject, html)


def _send_welcome(to: str, name: str, org: str) -> None:
    from app.helpers import email_layout, send_system_email
    body = (
        f"<p>Hello {_escape_html(name)},</p>"
        f"<p>Your organisation {_escape_html(org)} is registered on SafeData.</p>"
        "<ol><li>Sign in and review your data categories.</li>"
        "<li>Add your team under Team and role access.</li>"
        "<li>Connect your forms so records arrive on their own, or import a CSV.</li></ol>"
        "<p>Your 14 day free trial has started. Reply to this email if you need help.</p>"
        f'<p><a href="{_escape_html(APP_URL)}">{_escape_html(APP_HOST)}</a></p>'
    )
    send_system_email(None, to, f"Welcome to SafeData, {org[:80]}", email_layout("Welcome to SafeData", body))


@router.get("/domains/verify", response_class=HTMLResponse)
def confirm_domain_by_email(request: Request, token: str = "", db: Session = Depends(get_db)):
    """The link mailed to admin@/postmaster@ a claimed domain. Works without signing in."""
    from app.domain.org.domains import verify_email_token as verify_domain_token
    row = verify_domain_token(db, token)
    if row is not None:
        log_audit(db, row.organization_id, "domain_verified", "entity_domain", row.id, None,
                  {"domain": row.domain, "method": "email"}, client_ip(request))
    msg = (f"Thank you. {row.domain} is now verified for its organisation on SafeData." if row is not None
           else "This link is not valid any more. Ask your SafeData administrator to send a new one.")
    return HTMLResponse(f"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Domain confirmation</title></head>"
                        f"<body style=\"font-family:Arial,sans-serif;max-width:560px;margin:4rem auto;padding:0 1rem\">"
                        f"<h1 style=\"font-size:1.3rem\">Domain confirmation</h1><p>{_escape_html(msg)}</p></body></html>",
                        status_code=200 if row is not None else 400)


@router.get("/logout")
def handle_logout(request: Request, response: Response, db: Session = Depends(get_db)):
    session = get_session(request)
    if session and "user_id" in session:
        ip = client_ip(request)
        log_audit(db, session.get("org_id", 1), "user_logout", "user", session["user_id"], session["user_id"], {"name": session.get("user_name")}, ip)
        if session.get("_sid"):
            from app.core.sessions import revoke
            revoke(db, session["_sid"])
    redir = RedirectResponse(url="/", status_code=303)
    clear_session(redir)
    return redir


# ═══════════════════════════════════════════════════════════════════════════
#   Email Verification (Gap 2
# ═══════════════════════════════════════════════════════════════════════════

@router.get("/verify_email", response_class=HTMLResponse)
def view_verify_email(request: Request, token: str = "", db: Session = Depends(get_db)):
    session = get_session(request)

    # If token provided, verify it immediately
    if token:
        import hashlib as _hashlib
        from app.auth import verify_email_token
        from app.models import Membership, PasswordReset
        pending = db.query(PasswordReset).filter(
            PasswordReset.token_hash == "ev_" + _hashlib.sha256(token.encode("utf-8")).hexdigest(),
            PasswordReset.used == False,  # noqa: E712
        ).first()
        success = verify_email_token(db, token)
        if success and pending is not None:
            # Whoever started a new organisation gets the welcome email once their address is confirmed.
            u = db.query(User).filter(User.email == pending.email).first()
            if u is not None and db.query(Membership).filter_by(
                    user_id=u.id, organization_id=u.organization_id, role="owner").first() is not None:
                org_row = db.get(Organization, u.organization_id)
                import threading
                threading.Thread(target=_send_welcome, args=(u.email, u.name, org_row.name if org_row else ""),
                                 daemon=True).start()
        return templates.TemplateResponse(request=request, name="verify_email.html", context={
            "page_title": "Email Verification | SafeData",
            "wl_name": "SafeData",
            "wl_footer": "3Consulting Limited",
            "verified": success,
            "token_provided": True,
            "session": session,
        })

    return templates.TemplateResponse(request=request, name="verify_email.html", context={
        "page_title": "Verify Your Email | SafeData",
        "wl_name": "SafeData",
        "wl_footer": "3Consulting Limited",
        "verified": False,
        "token_provided": False,
        "session": session,
    })


@router.post("/verify_email/resend", response_class=HTMLResponse)
def resend_verification(request: Request, db: Session = Depends(get_db)):
    """Resend verification email to the currently logged-in user."""
    session = get_session(request)
    if not session or "user_id" not in session:
        return RedirectResponse(url="/login", status_code=303)

    from app.auth import issue_email_verification_token
    from app.helpers import email_verification, send_system_email
    from app.models import User

    user = db.query(User).filter(User.id == session["user_id"]).first()
    if user and not user.email_verified_at:
        from app.core.clock import utcnow
        recent = db.query(PasswordReset).filter(
            PasswordReset.email == user.email,
            PasswordReset.token_hash.like("ev\\_%", escape="\\"),
            PasswordReset.created_at >= utcnow() - timedelta(hours=1),
        ).count()
        if recent >= VERIFICATION_EMAILS_PER_HOUR:
            return RedirectResponse(url="/verify_email?resent=wait", status_code=303)
        raw_token = issue_email_verification_token(db, user.id)
        if raw_token:
            verify_link = f"{APP_URL}/verify_email?token={raw_token}"
            subject, html = email_verification(user.name, verify_link)
            send_system_email(db, user.email, subject, html)

    return RedirectResponse(url="/verify_email?resent=1", status_code=303)
