"""Domain claims. Pending claims never block anyone; a verified domain belongs to one group.

Ownership is proven by publishing a TXT record ``safedata-verify=<token>`` on the domain, or
by clicking a link mailed to one of the domain's role mailboxes (admin@, postmaster@ ...).
The first group to prove ownership keeps the domain; other groups' pending claims on it are
released and their administrators told."""
from __future__ import annotations

import hashlib
import re
import secrets

from sqlalchemy.orm import Session

from app.core.clock import utcnow
from app.models import EntityDomain

EMAIL_LOCAL_PARTS = ("admin", "administrator", "postmaster", "hostmaster", "webmaster")
TXT_PREFIX = "safedata-verify="
_DOMAIN = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)(\.[a-z0-9-]{1,63})*\.[a-z]{2,}$")


class DomainTaken(ValueError):
    pass


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def normalise(domain: str) -> str:
    d = (domain or "").strip().lower()
    d = re.sub(r"^https?://", "", d)
    d = re.sub(r"^www\.", "", d)
    return d.split("/")[0].split(":")[0]


def is_valid(domain: str) -> bool:
    return bool(_DOMAIN.match(domain or ""))


def dns_txt_value(raw_token: str) -> str:
    return TXT_PREFIX + raw_token


def verified_owner(db: Session, domain: str) -> EntityDomain | None:
    return (db.query(EntityDomain)
            .filter(EntityDomain.domain == normalise(domain), EntityDomain.status == "verified")
            .execution_options(skip_tenant_filter=True).first())


def claim(db: Session, org_id: int, entity_id: int, domain: str) -> tuple[EntityDomain, str]:
    """Start (or restart) a claim; returns the row and the raw token to publish. Stored hashed."""
    domain = normalise(domain)
    owner = verified_owner(db, domain)
    if owner is not None and owner.organization_id != org_id:
        raise DomainTaken(domain)
    token = secrets.token_urlsafe(24)
    row = (db.query(EntityDomain)
           .filter(EntityDomain.organization_id == org_id, EntityDomain.domain == domain)
           .execution_options(skip_tenant_filter=True).first())
    if row is None:
        row = EntityDomain(organization_id=org_id, entity_id=entity_id, domain=domain, status="pending")
        db.add(row)
    if row.status != "verified":
        row.token_hash = _hash(token)
    db.commit()
    return row, token


def _mark_verified(db: Session, row: EntityDomain, method: str) -> None:
    from app.engine import notify_role
    row.status, row.method, row.verified_at, row.token_hash = "verified", method, utcnow(), None
    losers = (db.query(EntityDomain)
              .filter(EntityDomain.domain == row.domain, EntityDomain.id != row.id, EntityDomain.status == "pending")
              .execution_options(skip_tenant_filter=True).all())
    released = [(o.organization_id, o.domain) for o in losers if o.organization_id != row.organization_id]
    for other in losers:
        db.delete(other)
    db.commit()
    for org_id, dom in released:
        notify_role(db, org_id, ["admin"], "domain_claim_released",
                    f"Domain {dom} was verified by another organisation",
                    f"Your pending claim on {dom} was released because another organisation proved it "
                    "owns the domain. Contact support@safedata.3consult-ng.com if this is wrong.")


def _resolver():
    import dns.resolver
    r = dns.resolver.Resolver()
    r.lifetime = 5.0
    return r


def verify_dns(db: Session, row: EntityDomain, resolver=None) -> bool:
    if row.status == "verified":
        return True
    if not row.token_hash:
        return False
    try:
        answers = (resolver or _resolver()).resolve(row.domain, "TXT")
    except Exception:
        return False
    for ans in answers:
        for s in getattr(ans, "strings", []):
            value = s.decode() if isinstance(s, bytes) else str(s)
            if value.startswith(TXT_PREFIX) and secrets.compare_digest(_hash(value[len(TXT_PREFIX):]), row.token_hash):
                _mark_verified(db, row, "dns")
                return True
    return False


def send_email_challenge(db: Session, row: EntityDomain, local_part: str) -> str:
    from app import helpers
    from app.config import APP_URL
    if local_part not in EMAIL_LOCAL_PARTS:
        raise ValueError("Use one of the domain's administrative mailboxes")
    token = secrets.token_urlsafe(24)
    row.token_hash = _hash(token)
    db.commit()
    link = f"{APP_URL}/domains/verify?token={token}"
    helpers.send_system_email(db, f"{local_part}@{row.domain}", f"Confirm {row.domain} for SafeData",
                              helpers.email_layout("Confirm domain ownership",
                                                   f"<p>Someone asked to link <strong>{row.domain}</strong> to an "
                                                   "organisation on SafeData by 3Consulting.</p>"
                                                   f'<p><a href="{link}">Confirm this domain</a></p>'
                                                   "<p>If you did not expect this, ignore this email.</p>"))
    return token


def verify_email_token(db: Session, raw_token: str) -> EntityDomain | None:
    if not raw_token:
        return None
    row = (db.query(EntityDomain)
           .filter(EntityDomain.token_hash == _hash(raw_token), EntityDomain.status == "pending")
           .execution_options(skip_tenant_filter=True).first())
    if row is not None:
        _mark_verified(db, row, "email")
    return row
