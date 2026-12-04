"""Group structure: the companies (entities) in a group and their departments (units).

A group such as MTN Group adds MTN Ghana with country GH; SafeData can seed Ghana's
retention schedules into it. People are then given roles for the whole group, one company
or one department (Team page)."""
import os

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.context import Ctx, require, tenant_context
from app.database import get_db
from app.helpers import (SafeData_SUPPORTED_COUNTRIES, get_country_regulation_labels, get_framework_badge,
                         log_audit, provision_org_categories)
from app.models import DataCategory, DataRecord, Entity, Unit

templates = Jinja2Templates(directory=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates"))
templates.env.globals["get_framework_badge"] = get_framework_badge

router = APIRouter(dependencies=[Depends(tenant_context)])


def _ip(request: Request):
    return request.client.host if request.client else None


def _page_ctx(request: Request, db: Session, ctx: Ctx, error: str | None = None) -> dict:
    from app.auth import get_session
    session = get_session(request)
    labels = get_country_regulation_labels(session.get("country", "OTHER"))
    entities = db.query(Entity).filter(Entity.organization_id == ctx.org_id).order_by(Entity.id).all()
    units = db.query(Unit).filter(Unit.organization_id == ctx.org_id).order_by(Unit.name).all()
    cat_counts = dict(db.query(DataCategory.entity_id, func.count(DataCategory.id))
                      .filter(DataCategory.deleted_at.is_(None)).group_by(DataCategory.entity_id).all())
    rec_counts = dict(db.query(DataRecord.entity_id, func.count(DataRecord.id))
                      .filter(DataRecord.deleted_at.is_(None)).group_by(DataRecord.entity_id).all())
    return {
        "page_title": "Companies and departments",
        "active_nav": "structure",
        "user_name": session["user_name"], "user_role": session["role"], "org_name": session["org_name"],
        "org_status": session["org_status"], "org_domain": session["org_domain"], "trial_days": 14,
        "law_label": labels["law"], "is_platform_admin": session.get("is_platform_admin", False),
        "entities": entities,
        "units_by_entity": {e.id: [u for u in units if u.entity_id == e.id] for e in entities},
        "cat_counts": cat_counts, "rec_counts": rec_counts,
        "default_entity_id": entities[0].id if entities else None,
        "countries": SafeData_SUPPORTED_COUNTRIES,
        "error": error,
    }


@router.get("/structure", response_class=HTMLResponse)
def view_structure(request: Request, db: Session = Depends(get_db), ctx: Ctx = Depends(require("structure.manage"))):
    return templates.TemplateResponse(request=request, name="structure.html", context=_page_ctx(request, db, ctx))


@router.post("/structure/entities")
def add_entity(request: Request, name: str = Form(...), legal_name: str = Form(""), country: str = Form(...),
               seed: str = Form(""), db: Session = Depends(get_db),
               ctx: Ctx = Depends(require("structure.manage"))):
    name, legal_name, country = name.strip()[:255], legal_name.strip()[:255], country.strip().upper()
    if not name or country not in SafeData_SUPPORTED_COUNTRIES:
        return templates.TemplateResponse(
            request=request, name="structure.html", status_code=422,
            context=_page_ctx(request, db, ctx, "Give the company a name and choose one of the listed countries."))
    ent = Entity(organization_id=ctx.org_id, name=name, legal_name=legal_name or None, country=country)
    db.add(ent)
    db.commit()
    seeded = 0
    if seed == "1":
        before = db.query(DataCategory).filter(DataCategory.entity_id == ent.id).count()
        provision_org_categories(db, ctx.org_id, country, entity_id=ent.id)
        seeded = db.query(DataCategory).filter(DataCategory.entity_id == ent.id).count() - before
    log_audit(db, ctx.org_id, "entity_created", "entity", ent.id, ctx.user_id,
              {"name": name, "country": country, "seeded_categories": seeded}, _ip(request))
    return RedirectResponse(url=f"/structure?added={ent.id}", status_code=303)


@router.post("/structure/units")
def add_unit(request: Request, entity_id: int = Form(...), name: str = Form(...), db: Session = Depends(get_db),
             ctx: Ctx = Depends(require("structure.manage"))):
    if entity_id not in ctx.entity_ids:
        raise HTTPException(status_code=404, detail="Company not found")
    name = name.strip()[:255]
    if not name:
        return RedirectResponse(url="/structure?error=unit_name", status_code=303)
    unit = Unit(organization_id=ctx.org_id, entity_id=entity_id, name=name)
    db.add(unit)
    db.commit()
    log_audit(db, ctx.org_id, "unit_created", "unit", unit.id, ctx.user_id,
              {"name": name, "entity_id": entity_id}, _ip(request))
    return RedirectResponse(url="/structure", status_code=303)


@router.post("/structure/units/{unit_id}/delete")
def delete_unit(unit_id: int, request: Request, db: Session = Depends(get_db),
                ctx: Ctx = Depends(require("structure.manage"))):
    from app.models import Membership
    unit = db.query(Unit).filter(Unit.id == unit_id, Unit.organization_id == ctx.org_id).first()
    if unit is None:
        raise HTTPException(status_code=404, detail="Department not found")
    # people whose only access was this department lose it with the department
    db.query(Membership).filter(Membership.organization_id == ctx.org_id, Membership.scope_type == "unit",
                                Membership.scope_id == unit.id).delete(synchronize_session=False)
    name = unit.name
    db.delete(unit)  # records keep their company; their department is cleared
    db.commit()
    log_audit(db, ctx.org_id, "unit_deleted", "unit", unit_id, ctx.user_id, {"name": name}, _ip(request))
    return RedirectResponse(url="/structure", status_code=303)
