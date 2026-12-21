"""Guided setup: the four things a new group does before SafeData is useful, on one page.

    GET /getting-started   (Owners and Administrators)

1. The company and its departments (adds a department here; companies on /structure).
2. The retention rules: seeded from the country's laws at sign-up; reviewed on /categories.
3. The team: invites a Privacy Officer or Data Owner here (POST /users/invite with next=/getting-started).
4. The first records: added on /records or imported from a CSV on /import.

Each step's state is read from the data, never stored, so the page is right however the
step was done. Nothing here creates anything itself: the forms post to the routes that
already do the work, which send the person back to /getting-started."""

import os

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import get_session
from app.core.clock import utcnow
from app.core.context import Ctx, require, tenant_context
from app.core.permissions import ROLE_LABELS
from app.database import get_db
from app.helpers import SafeData_SUPPORTED_COUNTRIES, get_country_regulation_labels
from app.models import DataCategory, DataRecord, Entity, Membership, OrganizationInvitation, Unit

templates = Jinja2Templates(
    directory=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates")
)

router = APIRouter(dependencies=[Depends(tenant_context)])

# The roles worth inviting first: who looks after retention, and who owns the records.
FIRST_INVITE_ROLES = ("privacy_officer", "data_owner", "contributor")


def setup_steps(db: Session, org_id: int) -> dict:
    """What is done, read from the group's data."""
    now = utcnow()
    entities = db.query(Entity).filter(Entity.organization_id == org_id).order_by(Entity.id).all()
    units = db.query(Unit).filter(Unit.organization_id == org_id).order_by(Unit.name).all()
    categories = (
        db.query(func.count(DataCategory.id))
        .filter(DataCategory.organization_id == org_id, DataCategory.deleted_at.is_(None))
        .scalar()
        or 0
    )
    records = (
        db.query(func.count(DataRecord.id))
        .filter(DataRecord.organization_id == org_id, DataRecord.deleted_at.is_(None))
        .scalar()
        or 0
    )
    members = (
        db.query(func.count(func.distinct(Membership.user_id)))
        .filter(Membership.organization_id == org_id)
        .filter((Membership.expires_at.is_(None)) | (Membership.expires_at > now))
        .execution_options(skip_tenant_filter=True)
        .scalar()
        or 0
    )
    pending = (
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
    done = {
        "structure": bool(units),
        "rules": categories > 0,
        "team": members > 1 or pending > 0,
        "records": records > 0,
    }
    return {
        "entities": entities,
        "main_entity": entities[0] if entities else None,
        "units": units,
        "categories": categories,
        "records": records,
        "members": members,
        "pending": pending,
        "done": done,
        "done_count": sum(done.values()),
    }


@router.get("/getting-started", response_class=HTMLResponse)
def view_setup(request: Request, db: Session = Depends(get_db), ctx: Ctx = Depends(require("structure.manage"))):
    session = get_session(request)
    labels = get_country_regulation_labels(session.get("country", "OTHER"))
    steps = setup_steps(db, ctx.org_id)
    return templates.TemplateResponse(
        request=request,
        name="setup.html",
        context={
            "page_title": "Set up SafeData",
            "active_nav": "setup",
            "user_name": session["user_name"],
            "user_role": session["role"],
            "org_name": session["org_name"],
            "org_status": session["org_status"],
            "org_domain": session["org_domain"],
            "law_label": labels["law"],
            "is_platform_admin": session.get("is_platform_admin", False),
            "countries": SafeData_SUPPORTED_COUNTRIES,
            "invite_roles": [(r, ROLE_LABELS[r]) for r in FIRST_INVITE_ROLES],
            **steps,
        },
    )
