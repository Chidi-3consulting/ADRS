"""Inviting people to a role at a scope, and what an admin may grant.

An invitation names one role, where it applies (the whole group, one company or one
department) and, optionally, the last day of access. Accepting it creates a membership.
Someone who already has a SafeData account (a consultant from another group) accepts with
their own password, keeps their home group and gains this one."""
from __future__ import annotations

import hashlib
import secrets
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from app.core.clock import business_today, utcnow
from app.core.permissions import ROLE_LABELS, ROLES, role_has
from app.models import Entity, Membership, OrganizationInvitation, Unit

INVITE_DAYS = 7


class InviteError(ValueError):
    """code is shown to the admin as ?error=<code>."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def parse_scope(db: Session, org_id: int, raw: str) -> tuple[str, int]:
    """'group', 'entity:<id>' or 'unit:<id>', checked to belong to this group."""
    raw = (raw or "group").strip()
    if raw == "group":
        return "group", org_id
    kind, _, ident = raw.partition(":")
    if kind not in ("entity", "unit") or not ident.isdigit():
        raise InviteError("invalid_scope")
    model = Entity if kind == "entity" else Unit
    row = db.query(model).filter(model.id == int(ident)).execution_options(skip_tenant_filter=True).first()
    if row is None or row.organization_id != org_id:
        raise InviteError("invalid_scope")
    return kind, row.id


def parse_until(raw: str) -> datetime | None:
    """The last day of access (inclusive) -> the moment the membership stops counting."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        last_day = date.fromisoformat(raw)
    except ValueError:
        raise InviteError("invalid_date") from None
    if last_day < business_today():
        raise InviteError("invalid_date")
    return datetime.combine(last_day + timedelta(days=1), datetime.min.time())


def check_role(role: str, scope_type: str) -> None:
    if role not in ROLES:
        raise InviteError("invalid_input")
    if role == "owner" and scope_type != "group":
        raise InviteError("invalid_scope")  # an Owner owns the whole group (billing, deletion)


def may_grant(ctx, role: str, scope_type: str, scope_id: int) -> bool:
    """An admin grants within their own reach; only an Owner makes (or removes) an Owner."""
    if role == "owner" and not any(r == "owner" and st == "group" for r, st, _ in ctx.memberships):
        return False
    if scope_type == "group":
        return any(role_has(r, "users.manage") and st == "group" for r, st, _ in ctx.memberships)
    if scope_type == "entity":
        return ctx.can("users.manage", entity_id=scope_id)
    return ctx.can("users.manage", unit_id=scope_id)


def scope_label(db: Session, scope_type: str, scope_id: int | None) -> str:
    if scope_type == "group" or scope_id is None:
        return "whole group"
    model = Entity if scope_type == "entity" else Unit
    row = db.query(model).filter(model.id == scope_id).execution_options(skip_tenant_filter=True).first()
    return row.name if row is not None else "removed"


def describe(db: Session, role: str, scope_type: str, scope_id: int | None) -> str:
    return f"{ROLE_LABELS.get(role, role)} ({scope_label(db, scope_type, scope_id)})"


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def create(db: Session, *, org_id: int, email: str, name: str, role: str, scope_type: str, scope_id: int,
           access_expires_at: datetime | None, by: int) -> tuple[OrganizationInvitation, str]:
    """One live invitation per address and group: a new one replaces the pending one."""
    now = utcnow()
    (db.query(OrganizationInvitation)
     .filter(OrganizationInvitation.organization_id == org_id, OrganizationInvitation.email == email,
             OrganizationInvitation.accepted_at.is_(None), OrganizationInvitation.revoked_at.is_(None))
     .update({OrganizationInvitation.revoked_at: now}, synchronize_session=False))
    raw = secrets.token_hex(32)
    inv = OrganizationInvitation(organization_id=org_id, email=email, name=name, role=role, scope_type=scope_type,
                                 scope_id=scope_id, access_expires_at=access_expires_at, token_hash=_hash(raw),
                                 invited_by=by, expires_at=now + timedelta(days=INVITE_DAYS))
    db.add(inv)
    db.commit()
    return inv, raw


def find(db: Session, raw: str) -> OrganizationInvitation | None:
    if not raw:
        return None
    return (db.query(OrganizationInvitation)
            .filter(OrganizationInvitation.token_hash == _hash(raw), OrganizationInvitation.accepted_at.is_(None),
                    OrganizationInvitation.revoked_at.is_(None), OrganizationInvitation.expires_at > utcnow())
            .execution_options(skip_tenant_filter=True).first())


def accept(db: Session, inv: OrganizationInvitation, user_id: int) -> Membership:
    from app.domain.org.memberships import grant
    inv.accepted_at = utcnow()
    db.commit()
    return grant(db, user_id, inv.organization_id, inv.role, scope_type=inv.scope_type,
                 scope_id=inv.scope_id if inv.scope_type != "group" else None,
                 expires_at=inv.access_expires_at, by=inv.invited_by)


def is_last_owner(db: Session, m: Membership) -> bool:
    """Removing this membership would leave the group with no live group-level Owner."""
    if m.role != "owner" or m.scope_type != "group":
        return False
    now = utcnow()
    owners = [o for o in db.query(Membership)
              .filter(Membership.organization_id == m.organization_id, Membership.role == "owner",
                      Membership.scope_type == "group")
              .execution_options(skip_tenant_filter=True).all()
              if o.expires_at is None or o.expires_at > now]
    return all(o.id == m.id for o in owners)
