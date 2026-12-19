"""Leaving SafeData: export a whole workspace, close it, delete it 30 days later, delete an account.

The export is every row the organisation owns (secrets left out), its members, and its evidence
files, in one zip. Closing locks the workspace at once; the worker deletes it after
CLOSE_GRACE_DAYS. A person who deletes their own account is anonymised rather than removed,
because audit entries hash the id of whoever acted and other groups' chains must still verify."""

from __future__ import annotations

import io
import json
import logging
import secrets
import zipfile
from datetime import timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.clock import utcnow
from app.core.storage import get_storage
from app.database import Base

log = logging.getLogger("safedata.offboarding")
CLOSE_GRACE_DAYS = 30
# Never exported: sessions carry live tokens; the rest are credentials.
SKIPPED_TABLES = {"user_sessions"}


def _secret(column: str) -> bool:
    c = column.lower()
    return any(w in c for w in ("password", "secret", "token", "key_hash", "twofa_recovery"))


def _org_tables():
    return [t for t in Base.metadata.sorted_tables
            if "organization_id" in t.c and t.name not in ("users", "organizations")]


def _json_rows(conn, table, org_id: int) -> list[dict]:
    cols = [c for c in table.c if not _secret(c.name)]
    rows = conn.execute(select(*cols).where(table.c.organization_id == org_id).order_by(*table.primary_key.columns))
    return [dict(r._mapping) for r in rows]


def export_zip(db: Session, org_id: int) -> bytes:
    from app.models import Attachment, Membership, Organization, User

    conn = db.connection()
    buf = io.BytesIO()
    org = db.get(Organization, org_id)
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", (
            f"SafeData export of {org.name} (organisation {org_id}), made {utcnow():%Y-%m-%d %H:%M} UTC.\n"
            "One JSON file per table: every row this organisation owns. Passwords, API key hashes, "
            "two-factor secrets and tokens are left out.\n"
            "members.json lists the people with access and their roles; files/ holds uploaded evidence.\n"))
        org_row = conn.execute(select(*[c for c in Organization.__table__.c if not _secret(c.name)])
                               .where(Organization.__table__.c.id == org_id)).first()
        z.writestr("organization.json", json.dumps(dict(org_row._mapping), default=str, indent=1))
        for table in _org_tables():
            if table.name in SKIPPED_TABLES:
                continue
            z.writestr(f"{table.name}.json", json.dumps(_json_rows(conn, table, org_id), default=str, indent=1))
        members: dict[int, dict] = {}
        rows = (db.query(Membership, User).join(User, User.id == Membership.user_id)
                .filter(Membership.organization_id == org_id).execution_options(skip_tenant_filter=True).all())
        for m, u in rows:
            entry = members.setdefault(u.id, {"name": u.name, "email": u.email, "roles": []})
            entry["roles"].append(m.role)
            entry.setdefault("grants", []).append({"role": m.role, "scope": m.scope_type, "scope_id": m.scope_id,
                                                  "until": m.expires_at.isoformat() if m.expires_at else None})
        z.writestr("members.json", json.dumps(list(members.values()), indent=1))
        storage = get_storage()
        for att in (db.query(Attachment).filter(Attachment.organization_id == org_id)
                    .execution_options(skip_tenant_filter=True)):
            key = att.stored_filename if "/" in att.stored_filename else f"attachments/{att.stored_filename}"
            try:
                z.writestr(f"files/{key}", storage.get(key))
            except Exception:
                log.warning("export of org %s: evidence file %s is missing", org_id, key)
    return buf.getvalue()


# ── closing a workspace ──

def request_deletion(db: Session, org, user_id: int, ip: str | None) -> None:
    from app.helpers import log_audit

    org.deletion_requested_at = utcnow()
    db.commit()
    log_audit(db, org.id, "organization_deletion_requested", "organization", org.id, user_id,
              {"delete_after": (org.deletion_requested_at + timedelta(days=CLOSE_GRACE_DAYS)).date().isoformat()},
              ip)


def cancel_deletion(db: Session, org, user_id: int, ip: str | None) -> None:
    from app.helpers import log_audit

    org.deletion_requested_at = None
    db.commit()
    log_audit(db, org.id, "organization_deletion_cancelled", "organization", org.id, user_id, {}, ip)


def _user_fk_columns():
    """(table, column) for every column that points at users.id."""
    out = []
    for t in Base.metadata.sorted_tables:
        for c in t.c:
            if any(fk.column.table.name == "users" and fk.column.name == "id" for fk in c.foreign_keys):
                out.append((t, c))
    return out


def _referenced_in_other_audit(conn, user_id: int) -> int | None:
    from app.models import AuditLog

    t = AuditLog.__table__
    return conn.execute(select(t.c.organization_id).where(t.c.performed_by == user_id).limit(1)).scalar()


def _remove_user(conn, user_id: int) -> None:
    """Delete a user with no remaining ties; nullable references elsewhere are cleared."""
    from app.models import User

    for table, col in _user_fk_columns():
        if col.nullable:
            conn.execute(update(table).where(col == user_id).values({col.name: None}))
        else:
            conn.execute(delete(table).where(col == user_id))
    conn.execute(delete(User.__table__).where(User.__table__.c.id == user_id))


def anonymise_user(db: Session, user) -> None:
    from app.models import Membership, UserIdentity, UserSession

    user.name = "Deleted user"
    user.email = f"deleted-{user.id}@deleted.invalid"
    user.password_hash = "!" + secrets.token_hex(32)  # never a valid bcrypt hash
    user.is_active = False
    user.twofa_enabled, user.twofa_secret, user.twofa_recovery = False, None, None
    user.platform_role = None
    db.query(Membership).filter(Membership.user_id == user.id).execution_options(
        skip_tenant_filter=True).delete(synchronize_session=False)
    db.query(UserIdentity).filter(UserIdentity.user_id == user.id).delete(synchronize_session=False)
    db.query(UserSession).filter(UserSession.user_id == user.id).delete(synchronize_session=False)


def _purge(db: Session, org_id: int) -> None:
    from app.models import Membership, Organization, User

    conn = db.connection()
    users_t, m_t = User.__table__, Membership.__table__
    home_users = [r[0] for r in conn.execute(select(users_t.c.id).where(users_t.c.organization_id == org_id))]
    for table in reversed(_org_tables()):
        conn.execute(delete(table).where(table.c.organization_id == org_id))
    for uid in home_users:
        other = conn.execute(select(m_t.c.organization_id).where(m_t.c.user_id == uid).limit(1)).scalar()
        if other is not None:
            conn.execute(update(users_t).where(users_t.c.id == uid).values(organization_id=other))
            continue
        elsewhere = _referenced_in_other_audit(conn, uid)
        if elsewhere is not None:  # another group's hash chain names them: keep an anonymous row
            conn.execute(update(users_t).where(users_t.c.id == uid).values(organization_id=elsewhere))
            anonymise_user(db, db.get(User, uid))
            continue
        _remove_user(conn, uid)
    conn.execute(delete(Organization.__table__).where(Organization.__table__.c.id == org_id))
    db.commit()
    storage = get_storage()
    for key, _ in storage.list(f"orgs/{org_id}/"):
        storage.delete(key)


def purge_closed_organizations(db: Session, now=None) -> dict:
    from app.models import Organization

    cutoff = (now or utcnow()) - timedelta(days=CLOSE_GRACE_DAYS)
    due = [o.id for o in db.query(Organization).filter(Organization.deletion_requested_at.isnot(None),
                                                         Organization.deletion_requested_at < cutoff)]
    for org_id in due:
        _purge(db, org_id)
        log.info("Deleted closed organisation %s after %s days", org_id, CLOSE_GRACE_DAYS)
    return {"purged": len(due)}
