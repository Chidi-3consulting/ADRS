"""Sign-in sessions.

Before sign-in (CSRF token, a pending two-factor challenge) the state rides in a signed
cookie. After sign-in the cookie holds only a random token; the session lives in
``user_sessions`` under the token's SHA-256, so signing out, deactivating a user or
"sign out other devices" ends it for real. Who the user is (roles, status, verification) is
rebuilt from the database on every request, so a role change applies on the next click.
Any failure to read the session means "signed out", never "keep the old role".
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import timedelta

from itsdangerous import BadSignature, URLSafeSerializer

from app.config import COOKIE_SAMESITE, COOKIE_SECURE, SECRET_KEY, SESSION_ABSOLUTE_TIMEOUT, SESSION_IDLE_TIMEOUT
from app.core.clock import utcnow
from app.core.permissions import LEGACY_ROLE, ROLE_PRIORITY

log = logging.getLogger("safedata.sessions")

AUTH_COOKIE, PRE_COOKIE = "SafeData_session", "SafeData_pre"
_pre = URLSafeSerializer(SECRET_KEY, salt="SafeData-pre-session")

# Rebuilt from the database each request; never stored in the session row.
_CLAIM_KEYS = frozenset(
    {
        "user_id",
        "user_name",
        "email",
        "role",
        "roles",
        "org_id",
        "org_name",
        "org_domain",
        "org_status",
        "country",
        "is_platform_admin",
        "platform_role",
        "must_change_password",
        "twofa_enabled",
        "email_verified",
        "subscription_status",
        "trial_ends_at",
        "billing_mode",
        "billing_state",
        "org_closing",
        "_sid",
    }
)
_TOUCH_EVERY = 60  # seconds between last_seen_at writes

# Tests point this at their own database session (like FastAPI's get_db override).
_provider = None


def _open():
    if _provider is not None:
        return _provider(), False
    from app.database import SessionLocal

    return SessionLocal(), True


def _sid(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def password_fingerprint(password_hash: str) -> str:
    return hashlib.sha256((password_hash or "").encode("utf-8")).hexdigest()[:16]


def live_roles(db, user_id: int, org_id: int) -> list[str]:
    from app.models import Membership

    now = utcnow()
    rows = (
        db.query(Membership)
        .filter(Membership.user_id == user_id, Membership.organization_id == org_id)
        .execution_options(skip_tenant_filter=True)
        .all()
    )
    return sorted({m.role for m in rows if m.expires_at is None or m.expires_at > now})


def claims_for(db, user, org) -> dict:
    from app.core.billing import billing_state
    from app.core.platform import is_platform_staff

    roles = live_roles(db, user.id, org.id)
    top = next((r for r in ROLE_PRIORITY if r in roles), None)
    return {
        "user_id": user.id,
        "user_name": user.name,
        "email": user.email,
        "roles": roles,
        "role": LEGACY_ROLE.get(top, "none"),
        "org_id": org.id,
        "org_name": org.name,
        "org_domain": org.primary_domain,
        "org_status": org.status,
        "country": org.country or "OTHER",
        "is_platform_admin": is_platform_staff(user),
        "platform_role": user.platform_role,
        "must_change_password": bool(user.must_change_password),
        "twofa_enabled": bool(user.twofa_enabled),
        "email_verified": user.email_verified_at is not None,
        "subscription_status": org.subscription_status or "trial",
        "trial_ends_at": org.trial_ends_at.isoformat() if org.trial_ends_at else None,
        "billing_mode": org.billing_mode or "standard",
        "billing_state": billing_state(org, utcnow()),
        "org_closing": org.deletion_requested_at is not None,
    }


def _lookup(token: str, request) -> dict | None:
    from app.models import Organization, User, UserSession

    db, close = _open()
    try:
        row = db.get(UserSession, _sid(token))
        now = utcnow()
        if row is None or row.revoked_at is not None:
            return None
        if (now - row.last_seen_at).total_seconds() > SESSION_IDLE_TIMEOUT or (
            now - row.created_at
        ).total_seconds() > SESSION_ABSOLUTE_TIMEOUT:
            row.revoked_at = now
            db.commit()
            if request is not None:
                request.state.session_expired = True
            return None
        user, org = db.get(User, row.user_id), db.get(Organization, row.organization_id)
        if user is None or not user.is_active or user.deleted_at is not None or org is None:
            return None
        data = dict(row.data or {})
        if data.get("pw_fp") and data["pw_fp"] != password_fingerprint(user.password_hash):
            # The password was changed or reset elsewhere: every older session ends.
            row.revoked_at = now
            db.commit()
            if request is not None:
                request.state.session_expired = True
            return None
        claims = claims_for(db, user, org)
        if claims["role"] == "none" and not claims["is_platform_admin"]:
            return None  # no live membership in this group
        if (
            org.sso_required
            and not str(data.get("auth_method") or "password").startswith("sso:")
            and "owner" not in claims["roles"]
        ):
            # The organisation now requires single sign-on: a password session ends.
            row.revoked_at = now
            db.commit()
            if request is not None:
                request.state.session_expired = True
            return None
        if (now - row.last_seen_at).total_seconds() > _TOUCH_EVERY:
            row.last_seen_at = now
            db.commit()
        return {**data, **claims, "_sid": row.id}
    finally:
        if close:
            db.close()


def load(request) -> dict:
    """The current session (cached for the request). Empty dict = signed out."""
    cached = getattr(request.state, "_sd_session", None)
    if cached is not None:
        return cached
    data: dict = {}
    token = request.cookies.get(AUTH_COOKIE)
    if token:
        try:
            data = _lookup(token, request) or {}
        except Exception:
            log.exception("session lookup failed; treating the request as signed out")
            data = {}
    if not data:
        raw = request.cookies.get(PRE_COOKIE)
        if raw:
            try:
                loaded = _pre.loads(raw)
                data = dict(loaded) if isinstance(loaded, dict) and "user_id" not in loaded else {}
            except BadSignature:
                data = {}
    request.state._sd_session = data
    return data


def _set_cookie(response, name: str, value: str) -> None:
    response.set_cookie(name, value, httponly=True, samesite=COOKIE_SAMESITE, secure=COOKIE_SECURE)


def _payload(data: dict) -> dict:
    return {k: v for k, v in data.items() if k not in _CLAIM_KEYS}


def _persist(db, data: dict, request=None) -> str | None:
    """Update the session row, or create one (returning its new token) at sign-in."""
    from app.models import UserSession

    payload = _payload(data)
    if data.get("_sid"):
        row = db.get(UserSession, data["_sid"])
        if row is not None and row.revoked_at is None and (row.data or {}) != payload:
            row.data = payload
            db.commit()
        return None
    token = secrets.token_urlsafe(32)
    now = utcnow()
    ip = request.client.host if request is not None and request.client else None
    ua = request.headers.get("user-agent", "")[:255] if request is not None else None
    db.add(
        UserSession(
            id=_sid(token),
            user_id=data["user_id"],
            organization_id=data["org_id"],
            data=payload,
            ip_address=ip,
            user_agent=ua,
            created_at=now,
            last_seen_at=now,
        )
    )
    db.commit()
    data["_sid"] = _sid(token)
    return token


def save(response, data: dict, request=None) -> None:
    if "user_id" in data:
        db, close = _open()
        try:
            token = _persist(db, data, request)
        finally:
            if close:
                db.close()
        if token:
            _set_cookie(response, AUTH_COOKIE, token)
            response.delete_cookie(PRE_COOKIE)
    else:
        _set_cookie(response, PRE_COOKIE, _pre.dumps(data))


def clear(response) -> None:
    response.delete_cookie(AUTH_COOKIE)
    response.delete_cookie(PRE_COOKIE)


def revoke(db, sid: str) -> None:
    from app.models import UserSession

    row = db.get(UserSession, sid)
    if row is not None and row.revoked_at is None:
        row.revoked_at = utcnow()
        db.commit()


def revoke_all(db, user_id: int, except_sid: str | None = None) -> int:
    from app.models import UserSession

    q = db.query(UserSession).filter(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
    if except_sid:
        q = q.filter(UserSession.id != except_sid)
    n = q.update({UserSession.revoked_at: utcnow()}, synchronize_session=False)
    db.commit()
    return n


def active_for(db, user_id: int) -> list:
    from app.models import UserSession

    cutoff = utcnow() - timedelta(seconds=SESSION_IDLE_TIMEOUT)
    return (
        db.query(UserSession)
        .filter(UserSession.user_id == user_id, UserSession.revoked_at.is_(None), UserSession.last_seen_at >= cutoff)
        .order_by(UserSession.last_seen_at.desc())
        .all()
    )


def prune(db, older_than_days: int = 30) -> int:
    from app.models import UserSession

    cutoff = utcnow() - timedelta(days=older_than_days)
    n = db.query(UserSession).filter(UserSession.last_seen_at < cutoff).delete(synchronize_session=False)
    db.commit()
    return n


def create_for_test(db, user, org, extra: dict | None = None) -> str:
    data = claims_for(db, user, org)
    data.update(extra or {})
    data["csrf_token"] = secrets.token_hex(32)
    data["pw_fp"] = password_fingerprint(user.password_hash)
    return _persist(db, data)
