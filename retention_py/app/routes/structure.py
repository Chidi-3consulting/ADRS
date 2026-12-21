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

from app.core import limits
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
        "org_status": session["org_status"], "org_domain": session["org_domain"],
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
    if not ctx.can_for_group("structure.manage"):
        raise HTTPException(status_code=403, detail="Only the group's Owners and Administrators add companies")
    name, legal_name, country = name.strip()[:255], legal_name.strip()[:255], country.strip().upper()
    if not name or country not in SafeData_SUPPORTED_COUNTRIES:
        return templates.TemplateResponse(
            request=request, name="structure.html", status_code=422,
            context=_page_ctx(request, db, ctx, "Give the company a name and choose one of the listed countries."))
    full = limits.refusal(db, ctx.org_id, "companies")
    if full:
        return templates.TemplateResponse(request=request, name="structure.html", status_code=403,
                                          context=_page_ctx(request, db, ctx, full))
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
def add_unit(request: Request, entity_id: int = Form(...), name: str = Form(...), next: str = Form(""),
             db: Session = Depends(get_db), ctx: Ctx = Depends(require("structure.manage"))):
    back = "/getting-started" if next == "/getting-started" else "/structure"  # the guided setup adds from its own page
    if entity_id not in ctx.entity_ids:
        raise HTTPException(status_code=404, detail="Company not found")
    if not ctx.can("structure.manage", entity_id=entity_id):
        raise HTTPException(status_code=403, detail="You manage departments only in your own company")
    name = name.strip()[:255]
    if not name:
        return RedirectResponse(url=f"{back}?error=unit_name", status_code=303)
    unit = Unit(organization_id=ctx.org_id, entity_id=entity_id, name=name)
    db.add(unit)
    db.commit()
    log_audit(db, ctx.org_id, "unit_created", "unit", unit.id, ctx.user_id,
              {"name": name, "entity_id": entity_id}, _ip(request))
    return RedirectResponse(url=f"{back}?added_unit=1" if back == "/getting-started" else back, status_code=303)


@router.post("/structure/units/{unit_id}/delete")
def delete_unit(unit_id: int, request: Request, db: Session = Depends(get_db),
                ctx: Ctx = Depends(require("structure.manage"))):
    from app.models import Membership
    unit = db.query(Unit).filter(Unit.id == unit_id, Unit.organization_id == ctx.org_id).first()
    if unit is None:
        raise HTTPException(status_code=404, detail="Department not found")
    if not ctx.can("structure.manage", entity_id=unit.entity_id):
        raise HTTPException(status_code=403, detail="You manage departments only in your own company")
    # people whose only access was this department lose it with the department
    db.query(Membership).filter(Membership.organization_id == ctx.org_id, Membership.scope_type == "unit",
                                Membership.scope_id == unit.id).delete(synchronize_session=False)
    name = unit.name
    db.delete(unit)  # records keep their company; their department is cleared
    db.commit()
    log_audit(db, ctx.org_id, "unit_deleted", "unit", unit_id, ctx.user_id, {"name": name}, _ip(request))
    return RedirectResponse(url="/structure", status_code=303)


# ── Domains ──────────────────────────────────────────────────────────────────

def _domains_ctx(request: Request, db: Session, ctx: Ctx, **extra) -> dict:
    from app.domain.org.domains import EMAIL_LOCAL_PARTS, TXT_PREFIX
    from app.models import EntityDomain
    base = _page_ctx(request, db, ctx)
    base.update({
        "page_title": "Domains", "active_nav": "domains",
        "domains": db.query(EntityDomain).filter(EntityDomain.organization_id == ctx.org_id)
                     .order_by(EntityDomain.status.desc(), EntityDomain.domain).all(),
        "entity_names": {e.id: e.name for e in base["entities"]},
        "mailboxes": EMAIL_LOCAL_PARTS, "txt_prefix": TXT_PREFIX,
        "new_token": None, "new_domain": None, "error": None, "notice": None,
    })
    base.update(extra)
    return base


def _own_domain(db: Session, ctx: Ctx, domain_id: int):
    from app.models import EntityDomain
    row = db.query(EntityDomain).filter(EntityDomain.id == domain_id,
                                        EntityDomain.organization_id == ctx.org_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Domain not found")
    return row


@router.get("/domains", response_class=HTMLResponse)
def view_domains(request: Request, db: Session = Depends(get_db), ctx: Ctx = Depends(require("domains.manage"))):
    return templates.TemplateResponse(request=request, name="domains.html", context=_domains_ctx(request, db, ctx))


@router.post("/domains/claim", response_class=HTMLResponse)
def claim_domain(request: Request, domain: str = Form(...), entity_id: int = Form(0), db: Session = Depends(get_db),
                 ctx: Ctx = Depends(require("domains.manage"))):
    from app.domain.org import domains as dom
    eid = entity_id or ctx.default_entity_id
    if eid not in ctx.entity_ids:
        raise HTTPException(status_code=404, detail="Company not found")
    name = dom.normalise(domain)
    if not dom.is_valid(name):
        return templates.TemplateResponse(request=request, name="domains.html", status_code=422,
                                          context=_domains_ctx(request, db, ctx, error="Enter a domain such as company.com."))
    try:
        row, token = dom.claim(db, ctx.org_id, eid, name)
    except dom.DomainTaken:
        return templates.TemplateResponse(request=request, name="domains.html", status_code=409, context=_domains_ctx(
            request, db, ctx, error=f"{name} is already verified by another organisation on SafeData. "
                                    "Contact support@safedata.3consult-ng.com if you believe this is wrong."))
    log_audit(db, ctx.org_id, "domain_claimed", "entity_domain", row.id, ctx.user_id, {"domain": name}, _ip(request))
    # The raw token is shown only now; it is stored hashed. Claiming again issues a new one.
    return templates.TemplateResponse(request=request, name="domains.html",
                                      context=_domains_ctx(request, db, ctx, new_token=dom.dns_txt_value(token),
                                                           new_domain=name))


@router.post("/domains/{domain_id}/verify-dns", response_class=HTMLResponse)
def verify_domain_dns(domain_id: int, request: Request, db: Session = Depends(get_db),
                      ctx: Ctx = Depends(require("domains.manage"))):
    from app.domain.org import domains as dom
    row = _own_domain(db, ctx, domain_id)
    ok = dom.verify_dns(db, row, resolver=dom._resolver())
    if ok:
        log_audit(db, ctx.org_id, "domain_verified", "entity_domain", row.id, ctx.user_id,
                  {"domain": row.domain, "method": "dns"}, _ip(request))
    return templates.TemplateResponse(request=request, name="domains.html", context=_domains_ctx(
        request, db, ctx,
        notice=f"{row.domain} is verified." if ok else None,
        error=None if ok else f"No matching TXT record found on {row.domain} yet. DNS changes can take up to an "
                              "hour to appear; try again later."))


@router.post("/domains/{domain_id}/send-email")
def send_domain_email(domain_id: int, request: Request, local_part: str = Form(...), db: Session = Depends(get_db),
                      ctx: Ctx = Depends(require("domains.manage"))):
    from app.domain.org import domains as dom
    row = _own_domain(db, ctx, domain_id)
    if row.status == "verified":
        return RedirectResponse(url="/domains", status_code=303)
    try:
        dom.send_email_challenge(db, row, local_part)
    except ValueError:
        raise HTTPException(status_code=422, detail="Choose one of the listed mailboxes")
    log_audit(db, ctx.org_id, "domain_email_sent", "entity_domain", row.id, ctx.user_id,
              {"domain": row.domain, "mailbox": local_part}, _ip(request))
    return RedirectResponse(url="/domains?sent=1", status_code=303)
