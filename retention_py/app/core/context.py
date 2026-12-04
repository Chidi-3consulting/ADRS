"""Per-request context: who is asking, in which group, at which scopes, and what they may do."""

from __future__ import annotations

from dataclasses import dataclass, field

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.auth import get_session
from app.core.clock import utcnow
from app.core.permissions import GROUP_ONLY, role_has
from app.database import get_db


@dataclass
class Ctx:
    user_id: int
    org_id: int
    memberships: list[tuple[str, str, int]]  # (role, scope_type, scope_id)
    full_entity_ids: set[int] | None  # None = every entity in the group
    unit_ids: set[int] = field(default_factory=set)
    unit_entity: dict[int, int] = field(default_factory=dict)  # unit id -> entity id
    entity_ids: list[int] = field(default_factory=list)  # every entity in the group
    default_entity_id: int = 0
    is_platform_admin: bool = False

    def roles(self) -> set[str]:
        return {r for r, _, _ in self.memberships}

    def _covers(self, scope_type: str, scope_id: int, entity_id: int | None, unit_id: int | None) -> bool:
        if scope_type == "group":
            return True
        if scope_type == "entity":
            if entity_id is None and unit_id is not None:
                entity_id = self.unit_entity.get(unit_id)
            return entity_id is None or entity_id == scope_id
        # unit scope: page-level checks pass; resource checks need the same unit
        if entity_id is None and unit_id is None:
            return True
        return unit_id == scope_id

    def can(self, permission: str, entity_id: int | None = None, unit_id: int | None = None) -> bool:
        if permission in GROUP_ONLY:
            return self.can_for_group(permission)
        return any(
            role_has(role, permission) and self._covers(st, sid, entity_id, unit_id)
            for role, st, sid in self.memberships
        )

    def can_for_group(self, permission: str) -> bool:
        """Held through a role for the whole group, not one company or department."""
        return any(role_has(role, permission) and st == "group" for role, st, _ in self.memberships)

    @property
    def sees_whole_group(self) -> bool:
        return self.full_entity_ids is None

    def only_own_records(self) -> bool:
        """True when the only role held is Data Owner: they work in the categories they own.
        Contributors (data entry) are limited by their scope (group, entity or unit) instead."""
        return bool(self.memberships) and self.roles() == {"data_owner"}

    def writable_entities(self, permission: str) -> list[int]:
        return [e for e in self.entity_ids if self.can(permission, entity_id=e)]


def build_ctx(db: Session, user_id: int, org_id: int) -> Ctx:
    from app.core.platform import is_platform_staff
    from app.models import Entity, Membership, Unit, User

    now = utcnow()
    rows = [
        m
        for m in db.query(Membership)
        .filter(Membership.user_id == user_id, Membership.organization_id == org_id)
        .execution_options(skip_tenant_filter=True)
        .all()
        if m.expires_at is None or m.expires_at > now
    ]
    memberships = [(m.role, m.scope_type, m.scope_id) for m in rows]
    entity_ids = [
        e.id
        for e in db.query(Entity.id)
        .filter(Entity.organization_id == org_id)
        .order_by(Entity.id)
        .execution_options(skip_tenant_filter=True)
        .all()
    ]
    unit_entity = {
        u.id: u.entity_id
        for u in db.query(Unit).filter(Unit.organization_id == org_id).execution_options(skip_tenant_filter=True).all()
    }
    if any(st == "group" for _, st, _ in memberships):
        full, units = None, set()
    else:
        full = {sid for _, st, sid in memberships if st == "entity"}
        units = {sid for _, st, sid in memberships if st == "unit"}
    user = db.get(User, user_id)
    default = next((e for e in entity_ids if full is None or e in full), entity_ids[0] if entity_ids else 0)
    if full is not None and not full and units:
        default = unit_entity.get(min(units), default)
    return Ctx(
        user_id=user_id,
        org_id=org_id,
        memberships=memberships,
        full_entity_ids=full,
        unit_ids=units,
        unit_entity=unit_entity,
        entity_ids=entity_ids,
        default_entity_id=default,
        is_platform_admin=is_platform_staff(user),
    )


def apply_scope(db: Session, ctx: Ctx) -> None:
    db.info["tenant_org_id"] = ctx.org_id
    db.info["tenant_entities"] = ctx.full_entity_ids
    db.info["tenant_units"] = ctx.unit_ids
    db.info["tenant_unit_entities"] = {ctx.unit_entity[u] for u in ctx.unit_ids if u in ctx.unit_entity}


def tenant_context(request: Request, db: Session = Depends(get_db)) -> Ctx | None:
    """Router dependency: sets the group/scope filter on this request's database session."""
    cached = getattr(request.state, "ctx", None)
    if cached is not None:
        return cached
    session = get_session(request)
    if not session or "user_id" not in session:
        return None
    ctx = build_ctx(db, session["user_id"], session["org_id"])
    apply_scope(db, ctx)
    request.state.ctx = ctx
    return ctx


def require(permission: str):
    def dependency(ctx: Ctx | None = Depends(tenant_context)) -> Ctx:
        if ctx is None:
            raise HTTPException(status_code=303, detail="Sign in required", headers={"Location": "/login"})
        if not ctx.can(permission):
            raise HTTPException(status_code=403, detail="Permission denied")
        return ctx

    return dependency
