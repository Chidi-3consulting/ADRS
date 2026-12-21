"""What each plan includes, applied: companies, users and records (app/core/pricing.py).

An organisation's plan is ``Organization.plan`` (starter, growth or enterprise; migration 0014).
A complimentary organisation uses its ``comp_plan`` while that is a plan name. 3Consulting's own
group (billing_mode internal) and a plan with no fixed number (Enterprise: limits agreed in the
contract) are never limited.

    message = limits.refusal(db, org_id, "records", adding=1)
    if message: refuse with it

Users count everyone with a live role in the group plus invitations still waiting, because an
invitation holds its seat until it is accepted, withdrawn or expires. Records count every record
not deleted; disposed records stay in the register as evidence, so they count too."""

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core import pricing
from app.core.clock import utcnow

KINDS = {"companies": "companies", "users": "users", "records": "records"}
DEFAULT_PLAN = "starter"


def plan_for(org) -> pricing.Plan | None:
    """The plan whose limits apply, or None when nothing is limited."""
    if org is None:
        return None
    mode = org.billing_mode or "standard"
    if mode == "internal":
        return None
    key = getattr(org, "plan", None) or DEFAULT_PLAN
    if mode == "complimentary" and org.comp_plan in pricing._BY_KEY:
        key = org.comp_plan
    plan = pricing._BY_KEY.get(key) or pricing._BY_KEY[DEFAULT_PLAN]
    return None if plan.custom else plan


def used(db: Session, org_id: int, kind: str) -> int:
    from app.models import DataRecord, Entity, Membership, OrganizationInvitation

    if kind == "companies":
        return db.query(func.count(Entity.id)).filter(Entity.organization_id == org_id).scalar() or 0
    if kind == "records":
        return (
            db.query(func.count(DataRecord.id))
            .filter(DataRecord.organization_id == org_id, DataRecord.deleted_at.is_(None))
            .scalar()
            or 0
        )
    if kind == "users":
        now = utcnow()
        members = (
            db.query(func.count(func.distinct(Membership.user_id)))
            .filter(Membership.organization_id == org_id)
            .filter((Membership.expires_at.is_(None)) | (Membership.expires_at > now))
            .execution_options(skip_tenant_filter=True)
            .scalar()
            or 0
        )
        waiting = (
            db.query(func.count(OrganizationInvitation.id))
            .filter(
                OrganizationInvitation.organization_id == org_id,
                OrganizationInvitation.accepted_at.is_(None),
                OrganizationInvitation.revoked_at.is_(None),
                OrganizationInvitation.expires_at > now,
            )
            .execution_options(skip_tenant_filter=True)
            .scalar()
            or 0
        )
        return members + waiting
    raise ValueError(kind)


def limit_of(plan: pricing.Plan | None, kind: str) -> int | None:
    if plan is None:
        return None
    return getattr(plan, kind)


def room(db: Session, org_id: int, kind: str) -> int | None:
    """How many more fit on the plan, or None for no limit."""
    from app.models import Organization

    limit = limit_of(plan_for(db.get(Organization, org_id)), kind)
    if limit is None:
        return None
    return max(0, limit - used(db, org_id, kind))


def refusal(db: Session, org_id: int, kind: str, adding: int = 1) -> str | None:
    """Why ``adding`` more of ``kind`` cannot be added on this plan (None: they can)."""
    from app.models import Organization

    plan = plan_for(db.get(Organization, org_id))
    limit = limit_of(plan, kind)
    if limit is None or used(db, org_id, kind) + adding <= limit:
        return None
    return (
        f"Your {plan.name} plan includes {limit:,} {KINDS[kind]}, and they are all used. "
        "Upgrade the plan on the Billing page, or remove some first."
    )
