"""Leaving SafeData: export the whole workspace, close it, delete your own account
(app/domain/org/offboarding.py)."""

from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.auth import clear_session, get_session, verify_password
from app.core.clock import utcnow
from app.core.context import Ctx, require, tenant_context
from app.core.net import client_ip
from app.database import get_db
from app.domain.org import offboarding
from app.helpers import get_country_regulation_labels, log_audit
from app.models import Membership, Organization, User
from app.routes.app_pages import _ctx, templates

router = APIRouter(dependencies=[Depends(tenant_context)])


def _group_owner(ctx: Ctx) -> None:
    if not ctx.can_for_group("org.delete"):
        raise HTTPException(status_code=403, detail="Only the group's Owners can do this")


def _page(request: Request, db: Session, name: str, **extra):
    session = get_session(request)
    org = db.get(Organization, session["org_id"])
    labels = get_country_regulation_labels(session.get("country", "OTHER"))
    delete_on = (org.deletion_requested_at + timedelta(days=offboarding.CLOSE_GRACE_DAYS)
                 if org.deletion_requested_at else None)
    context = {"org": org, "delete_on": delete_on, "grace_days": offboarding.CLOSE_GRACE_DAYS,
               "is_owner": "owner" in (session.get("roles") or []), **extra}
    return templates.TemplateResponse(request=request, name=name, context=_ctx(session, labels, context))


@router.get("/organization", response_class=HTMLResponse)
def view_workspace(request: Request, db: Session = Depends(get_db), ctx: Ctx = Depends(require("org.delete"))):
    _group_owner(ctx)
    return _page(request, db, "workspace.html", page_title="Export or close", active_nav="organization")


@router.get("/organization/export")
def export_workspace(request: Request, db: Session = Depends(get_db), ctx: Ctx = Depends(require("org.delete"))):
    _group_owner(ctx)
    data = offboarding.export_zip(db, ctx.org_id)
    log_audit(db, ctx.org_id, "organization_exported", "organization", ctx.org_id, ctx.user_id,
              {"bytes": len(data)}, client_ip(request))
    name = f"safedata-export-{ctx.org_id}-{utcnow():%Y%m%d}.zip"
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/organization/delete")
def close_workspace(request: Request, confirm_name: str = Form(""), db: Session = Depends(get_db),
                    ctx: Ctx = Depends(require("org.delete"))):
    _group_owner(ctx)
    org = db.get(Organization, ctx.org_id)
    if confirm_name.strip() != org.name:
        return RedirectResponse(url="/organization?error=name", status_code=303)
    offboarding.request_deletion(db, org, ctx.user_id, client_ip(request))
    return RedirectResponse(url="/organization/closing", status_code=303)


@router.post("/organization/delete/cancel")
def keep_workspace(request: Request, db: Session = Depends(get_db), ctx: Ctx = Depends(require("org.delete"))):
    _group_owner(ctx)
    org = db.get(Organization, ctx.org_id)
    if org.deletion_requested_at is not None:
        offboarding.cancel_deletion(db, org, ctx.user_id, client_ip(request))
    return RedirectResponse(url="/dashboard", status_code=303)


@router.get("/organization/closing", response_class=HTMLResponse)
def view_closing(request: Request, db: Session = Depends(get_db)):
    session = get_session(request)
    if not session or "user_id" not in session:
        return RedirectResponse(url="/login", status_code=303)
    org = db.get(Organization, session["org_id"])
    if org is None or org.deletion_requested_at is None:
        return RedirectResponse(url="/dashboard", status_code=303)
    return _page(request, db, "workspace_closing.html", page_title="Workspace closing", active_nav="")


# ── deleting your own account ──

def _last_owner_anywhere(db: Session, user_id: int) -> bool:
    from app.domain.org.invitations import is_last_owner

    mine = (db.query(Membership).filter(Membership.user_id == user_id, Membership.role == "owner",
                                         Membership.scope_type == "group")
            .execution_options(skip_tenant_filter=True).all())
    return any(is_last_owner(db, m) for m in mine)


@router.post("/profile/delete")
def delete_account(request: Request, confirm_email: str = Form(""), password: str = Form(""),
                   db: Session = Depends(get_db)):
    session = get_session(request)
    if not session or "user_id" not in session:
        return RedirectResponse(url="/login", status_code=303)
    user = db.get(User, session["user_id"])
    if confirm_email.strip().lower() != user.email:
        return RedirectResponse(url="/profile?delete_error=email#delete", status_code=303)
    signed_in_with_sso = str(session.get("auth_method") or "").startswith("sso:")
    if not signed_in_with_sso and not verify_password(password, user.password_hash):
        return RedirectResponse(url="/profile?delete_error=password#delete", status_code=303)
    if _last_owner_anywhere(db, user.id):
        return RedirectResponse(url="/profile?delete_error=last_owner#delete", status_code=303)
    log_audit(db, session["org_id"], "user_deleted_own_account", "user", user.id, user.id, {}, client_ip(request))
    offboarding.anonymise_user(db, user)
    db.commit()
    response = RedirectResponse(url="/login?account_deleted=1", status_code=303)
    clear_session(response)
    return response
