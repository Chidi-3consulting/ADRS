"""Granting roles. A role is held at a scope: the whole group, one entity or one unit."""
from sqlalchemy.orm import Session

from app.models import Membership

# Old single-role values (User.role) to the scoped role they become.
FROM_LEGACY = {"admin": "admin", "dpo": "privacy_officer", "data_owner": "data_owner"}


def grant(db: Session, user_id: int, org_id: int, role: str, scope_type: str = "group",
          scope_id: int | None = None, expires_at=None, by: int | None = None) -> Membership:
    """Give a role (idempotent: an identical live grant is returned, not duplicated)."""
    if scope_type == "group" and scope_id is None:
        scope_id = org_id
    existing = (db.query(Membership)
                .filter_by(user_id=user_id, organization_id=org_id, scope_type=scope_type,
                           scope_id=scope_id, role=role)
                .execution_options(skip_tenant_filter=True).first())
    if existing is not None:
        existing.expires_at = expires_at
        db.commit()
        return existing
    m = Membership(user_id=user_id, organization_id=org_id, role=role, scope_type=scope_type,
                   scope_id=scope_id, expires_at=expires_at, created_by=by)
    db.add(m)
    db.commit()
    return m
