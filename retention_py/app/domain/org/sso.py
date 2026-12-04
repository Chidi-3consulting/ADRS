"""Single sign-on rules: whose account a Microsoft or Google sign-in opens.

Invite first: a sign-in never creates an account. An identity already linked to a user signs
that user in. Otherwise it is matched to an existing account by email, but only when the
email is vouched for: by the provider (Google email_verified, Microsoft xms_edov), or, for
Microsoft, by an Entra tenant the organisation registered as its own."""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.core.clock import utcnow
from app.core.oidc import Identity
from app.models import Membership, Organization, User, UserIdentity


class IdentityTaken(Exception):
    """This Microsoft/Google account is already linked to another SafeData user."""


def _org_ids_of(db: Session, user_id: int) -> list[int]:
    now = utcnow()
    return [m.organization_id for m in db.query(Membership).filter(Membership.user_id == user_id)
            .execution_options(skip_tenant_filter=True).all() if m.expires_at is None or m.expires_at > now]


def vouched(db: Session, ident: Identity, *, user_id: int | None = None, org_id: int | None = None) -> bool:
    """Can we believe this person owns ident.email? For Microsoft without xms_edov, only if the
    tenant is registered by the organisation being joined (org_id) or one the user belongs to."""
    if ident.email_trusted:
        return True
    if ident.provider != "microsoft" or not ident.tenant_id:
        return False
    org_ids = [org_id] if org_id is not None else (_org_ids_of(db, user_id) if user_id else [])
    for oid in org_ids:
        org = db.get(Organization, oid)
        if org is not None and ident.tenant_id in [t.lower() for t in (org.entra_tenant_ids or [])]:
            return True
    return False


def linked_user(db: Session, ident: Identity) -> User | None:
    row = db.query(UserIdentity).filter_by(provider=ident.provider, subject=ident.subject).first()
    if row is None:
        return None
    row.last_used_at, row.email = utcnow(), ident.email
    db.commit()
    return db.get(User, row.user_id)


def link(db: Session, user: User, ident: Identity) -> UserIdentity:
    row = db.query(UserIdentity).filter_by(provider=ident.provider, subject=ident.subject).first()
    if row is not None:
        if row.user_id != user.id:
            raise IdentityTaken()
        return row
    row = UserIdentity(user_id=user.id, provider=ident.provider, subject=ident.subject, email=ident.email,
                       tenant_id=ident.tenant_id, last_used_at=utcnow())
    db.add(row)
    db.commit()
    return row


def user_for_sign_in(db: Session, ident: Identity) -> tuple[User | None, str | None]:
    """-> (user, None) or (None, "no_account" | "not_vouched")."""
    user = linked_user(db, ident)
    if user is not None:
        return user, None
    user = db.query(User).filter(User.email == ident.email, User.deleted_at.is_(None)).first()
    if user is None:
        return None, "no_account"
    if not vouched(db, ident, user_id=user.id):
        return None, "not_vouched"
    link(db, user, ident)
    return user, None


def password_allowed(db: Session, user_id: int, org: Organization | None) -> bool:
    """With single sign-on required, only the organisation's Owners may use a password (so a
    provider outage or a misconfiguration cannot lock everyone out)."""
    if org is None or not org.sso_required:
        return True
    from app.core.sessions import live_roles
    return "owner" in live_roles(db, user_id, org.id)
