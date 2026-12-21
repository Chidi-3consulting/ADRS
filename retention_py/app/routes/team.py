"""Team: who belongs to this group, with which role and where, and invitations.

Everyone joins by invitation, never with a password an admin chose. A role is held at a scope
(the whole group, one company, one department) and may end on a date. People from another
group (consultants, external auditors) appear here as guests: their roles can be removed, but
only their own group can deactivate their account."""
import os
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.auth import get_session, hash_password, password_policy_error, verify_password
from app.config import APP_URL
from app.core import limits
from app.core.clock import utcnow
from app.core.context import Ctx, require, tenant_context
from app.core.permissions import LEGACY_ROLE, ROLE_LABELS, ROLES
from app.database import get_db
from app.domain.org import invitations as inv
from app.helpers import get_country_regulation_labels, get_framework_badge, log_audit, send_system_email
from app.models import Entity, Membership, OrganizationInvitation, Unit, User

templates = Jinja2Templates(directory=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                   "templates"))
templates.env.globals["get_framework_badge"] = get_framework_badge

router = APIRouter(dependencies=[Depends(tenant_context)])


def _ip(request: Request):
    return request.client.host if request.client else None


def _members(db: Session, org_id: int) -> tuple[list[User], dict[int, list[Membership]]]:
    rows = (db.query(Membership).filter(Membership.organization_id == org_id)
            .execution_options(skip_tenant_filter=True).order_by(Membership.id).all())
    by_user: dict[int, list[Membership]] = {}
    for m in rows:
        by_user.setdefault(m.user_id, []).append(m)
    users = (db.query(User).filter(User.deleted_at.is_(None))
             .filter((User.organization_id == org_id) | User.id.in_(list(by_user) or [0]))
             .order_by(User.id).all())
    return users, by_user


def _member_or_404(db: Session, org_id: int, uid: int) -> User:
    user = db.get(User, uid)
    if user is None or user.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Not found")
    if user.organization_id != org_id and not (
            db.query(Membership).filter_by(user_id=uid, organization_id=org_id)
            .execution_options(skip_tenant_filter=True).first()):
        raise HTTPException(status_code=404, detail="Not found")
    return user


def _holds_owner(db: Session, user_id: int, org_id: int) -> bool:
    now = utcnow()
    return any(m.expires_at is None or m.expires_at > now for m in
               db.query(Membership).filter_by(user_id=user_id, organization_id=org_id, role="owner")
               .execution_options(skip_tenant_filter=True).all())


@router.get("/users", response_class=HTMLResponse)
def view_users(request: Request, db: Session = Depends(get_db), ctx: Ctx = Depends(require("users.manage"))):
    session = get_session(request)
    org_id = ctx.org_id
    users, by_user = _members(db, org_id)
    now = utcnow()
    entities = db.query(Entity).filter(Entity.organization_id == org_id).order_by(Entity.name).all()
    units = db.query(Unit).filter(Unit.organization_id == org_id).order_by(Unit.name).all()
    entity_name = {e.id: e.name for e in entities}
    scopes = []
    if inv.may_grant(ctx, "viewer", "group", org_id):
        scopes.append(("group", "Whole group"))
    scopes += [(f"entity:{e.id}", e.name) for e in entities if inv.may_grant(ctx, "viewer", "entity", e.id)]
    scopes += [(f"unit:{u.id}", f"{entity_name.get(u.entity_id, '')} / {u.name}") for u in units
               if inv.may_grant(ctx, "viewer", "unit", u.id)]
    is_owner = any(r == "owner" and st == "group" for r, st, _ in ctx.memberships)
    roles = [(r, ROLE_LABELS[r]) for r in ROLES if r != "owner" or is_owner]
    pending = (db.query(OrganizationInvitation)
               .filter(OrganizationInvitation.organization_id == org_id, OrganizationInvitation.accepted_at.is_(None),
                       OrganizationInvitation.revoked_at.is_(None), OrganizationInvitation.expires_at > now)
               .order_by(OrganizationInvitation.id.desc()).all())
    labels = get_country_regulation_labels(session.get("country", "OTHER"))
    return templates.TemplateResponse(request=request, name="users.html", context={
        "user_name": session["user_name"], "user_role": session["role"], "org_name": session["org_name"],
        "org_status": session["org_status"], "org_domain": session["org_domain"], "law_label": labels["law"],
        "page_title": "Team", "active_nav": "users",
        "users": users, "by_user": by_user, "org_id": org_id, "now": now, "me": ctx.user_id,
        "scope_label": lambda m: inv.scope_label(db, m.scope_type, m.scope_id),
        "may_remove": lambda m: inv.may_grant(ctx, m.role, m.scope_type, m.scope_id),
        "role_labels": ROLE_LABELS, "roles": roles, "scopes": scopes, "pending": pending,
        "describe": lambda i: inv.describe(db, i.role, i.scope_type, i.scope_id),
        # stored end is the first moment without access; people think in the last day with it
        "last_day": lambda dt: (dt - timedelta(days=1)).strftime("%d %b %Y"),
    })


def _parse(db: Session, ctx: Ctx, role: str, scope: str, access_until: str):
    """-> (scope_type, scope_id, expires_at) or raises InviteError / 403."""
    scope_type, scope_id = inv.parse_scope(db, ctx.org_id, scope)
    inv.check_role(role, scope_type)
    expires_at = inv.parse_until(access_until)
    if not inv.may_grant(ctx, role, scope_type, scope_id):
        raise HTTPException(status_code=403, detail="You cannot grant that role there")
    return scope_type, scope_id, expires_at


# Invitation limits: a stolen admin session or a careless script cannot use SafeData to send
# invitation mail without end, or flood one person's inbox.
INVITES_PER_GROUP_PER_HOUR = int(os.environ.get("INVITES_PER_GROUP_PER_HOUR", "30"))
INVITES_PER_ADDRESS_PER_DAY = 3


def _invites_limited(db: Session, org_id: int, email: str) -> bool:
    now = utcnow()
    by_group = db.query(OrganizationInvitation).filter(
        OrganizationInvitation.organization_id == org_id,
        OrganizationInvitation.created_at >= now - timedelta(hours=1),
    ).execution_options(skip_tenant_filter=True).count()
    by_address = db.query(OrganizationInvitation).filter(
        OrganizationInvitation.email == email,
        OrganizationInvitation.created_at >= now - timedelta(days=1),
    ).execution_options(skip_tenant_filter=True).count()
    return by_group >= INVITES_PER_GROUP_PER_HOUR or by_address >= INVITES_PER_ADDRESS_PER_DAY


@router.post("/users/invite")
def invite_user(request: Request, email: str = Form(...), name: str = Form(...), role: str = Form("viewer"),
                scope: str = Form("group"), access_until: str = Form(""), next: str = Form(""),
                db: Session = Depends(get_db), ctx: Ctx = Depends(require("users.manage"))):
    session = get_session(request)
    back = "/getting-started" if next == "/getting-started" else "/users"  # the guided setup invites from its own page
    email, name = email.strip().lower(), name.strip()
    if not name or "@" not in email or role not in ROLES:
        return RedirectResponse(url=f"{back}?error=invalid_input", status_code=303)
    try:
        scope_type, scope_id, expires_at = _parse(db, ctx, role, scope, access_until)
    except inv.InviteError as e:
        return RedirectResponse(url=f"{back}?error={e.code}", status_code=303)
    existing = db.query(User).filter(User.email == email).first()
    if existing is not None:
        from app.core.sessions import live_roles
        if live_roles(db, existing.id, ctx.org_id):
            return RedirectResponse(url=f"{back}?error=already_member", status_code=303)
    if _invites_limited(db, ctx.org_id, email):
        return RedirectResponse(url=f"{back}?error=too_many_invites", status_code=303)
    # A new invitation to an address with one waiting replaces it, so it takes no new seat.
    waiting = (db.query(OrganizationInvitation)
               .filter(OrganizationInvitation.organization_id == ctx.org_id, OrganizationInvitation.email == email,
                       OrganizationInvitation.accepted_at.is_(None), OrganizationInvitation.revoked_at.is_(None),
                       OrganizationInvitation.expires_at > utcnow())
               .execution_options(skip_tenant_filter=True).count())
    if limits.refusal(db, ctx.org_id, "users", adding=0 if waiting else 1):
        return RedirectResponse(url=f"{back}?error=plan_users", status_code=303)
    invitation, raw = inv.create(db, org_id=ctx.org_id, email=email, name=name, role=role, scope_type=scope_type,
                                 scope_id=scope_id, access_expires_at=expires_at, by=ctx.user_id)
    # Built from the configured address, never from the Host header the caller sent.
    from app.helpers import email_team_invite
    subject, html = email_team_invite(name, session["org_name"], inv.describe(db, role, scope_type, scope_id),
                                      f"{APP_URL}/invite/accept?token={raw}")
    send_system_email(db, email, subject, html)
    log_audit(db, ctx.org_id, "user_invited", "user", existing.id if existing else None, ctx.user_id,
              {"email": email, "role": role, "scope": f"{scope_type}:{scope_id}",
               "access_until": access_until or None, "existing_account": existing is not None}, _ip(request))
    return RedirectResponse(url=f"{back}?invited=1", status_code=303)


@router.post("/users/invitations/{iid}/revoke")
def revoke_invitation(iid: int, request: Request, db: Session = Depends(get_db),
                      ctx: Ctx = Depends(require("users.manage"))):
    row = db.query(OrganizationInvitation).filter(OrganizationInvitation.id == iid,
                                                  OrganizationInvitation.organization_id == ctx.org_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Not found")
    if not inv.may_grant(ctx, row.role, row.scope_type, row.scope_id or ctx.org_id):
        raise HTTPException(status_code=403, detail="Permission denied")
    row.revoked_at = utcnow()
    db.commit()
    log_audit(db, ctx.org_id, "invitation_revoked", "user", None, ctx.user_id, {"email": row.email}, _ip(request))
    return RedirectResponse(url="/users", status_code=303)


@router.post("/users/{uid}/roles")
def add_role(uid: int, request: Request, role: str = Form(...), scope: str = Form("group"),
             access_until: str = Form(""), db: Session = Depends(get_db),
             ctx: Ctx = Depends(require("users.manage"))):
    user = _member_or_404(db, ctx.org_id, uid)
    if role not in ROLES:
        return RedirectResponse(url="/users?error=invalid_input", status_code=303)
    try:
        scope_type, scope_id, expires_at = _parse(db, ctx, role, scope, access_until)
    except inv.InviteError as e:
        return RedirectResponse(url=f"/users?error={e.code}", status_code=303)
    from app.domain.org.memberships import grant
    grant(db, user.id, ctx.org_id, role, scope_type=scope_type,
          scope_id=scope_id if scope_type != "group" else None, expires_at=expires_at, by=ctx.user_id)
    log_audit(db, ctx.org_id, "role_granted", "user", user.id, ctx.user_id,
              {"role": role, "scope": f"{scope_type}:{scope_id}", "access_until": access_until or None}, _ip(request))
    return RedirectResponse(url="/users", status_code=303)


@router.post("/users/memberships/{mid}/remove")
def remove_role(mid: int, request: Request, db: Session = Depends(get_db),
                ctx: Ctx = Depends(require("users.manage"))):
    m = (db.query(Membership).filter(Membership.id == mid, Membership.organization_id == ctx.org_id)
         .execution_options(skip_tenant_filter=True).first())
    if m is None:
        raise HTTPException(status_code=404, detail="Not found")
    if not inv.may_grant(ctx, m.role, m.scope_type, m.scope_id):
        raise HTTPException(status_code=403, detail="Permission denied")
    if inv.is_last_owner(db, m):
        return RedirectResponse(url="/users?error=last_owner", status_code=303)
    details = {"role": m.role, "scope": f"{m.scope_type}:{m.scope_id}"}
    user_id = m.user_id
    db.delete(m)
    db.commit()
    log_audit(db, ctx.org_id, "role_removed", "user", user_id, ctx.user_id, details, _ip(request))
    return RedirectResponse(url="/users", status_code=303)


@router.post("/users/{uid}/toggle")
def toggle_user(uid: int, request: Request, db: Session = Depends(get_db),
                ctx: Ctx = Depends(require("users.manage"))):
    """Disable or re-enable an account whose home is this group (a guest's roles are removed instead)."""
    user = db.get(User, uid)
    if user is None or user.deleted_at is not None or user.organization_id != ctx.org_id:
        raise HTTPException(status_code=404, detail="Not found")
    if not inv.may_grant(ctx, "viewer", "group", ctx.org_id):
        raise HTTPException(status_code=403, detail="Only a group administrator can disable accounts")
    if _holds_owner(db, user.id, ctx.org_id) and not inv.may_grant(ctx, "owner", "group", ctx.org_id):
        raise HTTPException(status_code=403, detail="Only an Owner can disable an Owner")
    if user.id != ctx.user_id:
        user.is_active = not user.is_active
        db.commit()
        if not user.is_active:
            from app.core.sessions import revoke_all
            revoke_all(db, user.id)
        log_audit(db, ctx.org_id, "user_activated" if user.is_active else "user_deactivated", "user", user.id,
                  ctx.user_id, {"email": user.email}, _ip(request))
    return RedirectResponse(url="/users", status_code=303)


# ── Accepting an invitation (public: the link in the email) ──────────────────────────

def _invite_for(db: Session, token: str):
    found = inv.find(db, token)
    if found is None:
        return None, None
    return found, db.query(User).filter(User.email == found.email, User.deleted_at.is_(None)).first()


@router.get("/invite/accept", response_class=HTMLResponse)
def view_accept_invite(request: Request, token: str = "", db: Session = Depends(get_db)):
    found, existing = _invite_for(db, token)
    from app.models import Organization
    return templates.TemplateResponse(request=request, name="invite_accept.html", context={
        "page_title": "Accept invitation",
        "valid_invite": found is not None,
        "invite": found,
        "existing_user": existing is not None,
        "org_name": db.get(Organization, found.organization_id).name if found else "",
        "grant": inv.describe(db, found.role, found.scope_type, found.scope_id) if found else "",
        "last_day": ((found.access_expires_at - timedelta(days=1)).strftime("%d %b %Y")
                     if found and found.access_expires_at else ""),
        "token": token,
    })


@router.post("/invite/accept")
def handle_accept_invite(request: Request, token: str = Form(...), password: str = Form(""),
                         password_confirm: str = Form(""), accept_terms: str = Form(""), sso: str = Form(""),
                         db: Session = Depends(get_db)):
    from urllib.parse import quote

    from app.core import legal, oidc
    back = f"/invite/accept?token={quote(token)}"
    found, existing = _invite_for(db, token)
    if found is None:
        return RedirectResponse(url=f"{back}&error=invalid", status_code=303)
    # Everyone who joins accepts the Terms of Service themselves, as the person who signed the
    # organisation up did; the version and time are kept on their account.
    if accept_terms not in ("1", "on", "true"):
        return RedirectResponse(url=f"{back}&error=terms", status_code=303)
    if sso:
        # Joining with Microsoft or Google: the terms were accepted here, so the sign-in that
        # follows carries the version accepted (app/routes/sso.py records it).
        if oidc.provider(sso) is None:
            return RedirectResponse(url=f"{back}&error=invalid", status_code=303)
        return RedirectResponse(url=f"/sso/{quote(sso)}/start?purpose=invite&token={quote(token)}"
                                    f"&terms={quote(legal.LEGAL_VERSION)}", status_code=303)
    if not password:
        return RedirectResponse(url=f"{back}&error=invalid", status_code=303)
    if existing is not None:
        # Already uses SafeData (another group): proves it is them with their own password.
        if not existing.is_active or not verify_password(password, existing.password_hash):
            return RedirectResponse(url=f"{back}&error=invalid", status_code=303)
        user = existing
    else:
        if password != password_confirm:
            return RedirectResponse(url=f"{back}&error=invalid", status_code=303)
        if password_policy_error(password, found.email, found.name):
            return RedirectResponse(url=f"{back}&error=weak_password", status_code=303)
        user = User(organization_id=found.organization_id, name=found.name, email=found.email,
                    password_hash=hash_password(password), role=LEGACY_ROLE[found.role], is_active=True,
                    email_verified_at=utcnow())  # they clicked the link sent to this address
        db.add(user)
    legal.record_acceptance(user)
    db.commit()
    inv.accept(db, found, user.id)
    log_audit(db, found.organization_id, "invitation_accepted", "user", user.id, user.id,
              {"email": found.email, "role": found.role, "scope": f"{found.scope_type}:{found.scope_id}",
               "existing_account": existing is not None, "terms_version": legal.LEGAL_VERSION}, _ip(request))
    return RedirectResponse(url="/login?accepted=1", status_code=303)
