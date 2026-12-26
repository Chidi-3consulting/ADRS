"""
SafeData Python Engine — main application entry point.

Registers FastAPI app with:
  - Security middleware (headers with nonce CSP, CSRF, session enforcement)
  - All route blueprints
  - (Background jobs run in the separate worker: python -m app.worker)
  - Custom error handlers (404, 500)
  - Static file serving
"""
import uvicorn
import traceback
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse, JSONResponse, HTMLResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware
import os
import logging
from datetime import datetime
from sqlalchemy import text as _sql_text

from app.database import SessionLocal
from app.auth import get_session, build_session_data
from app.config import APP_ENV, IS_PRODUCTION, IS_TEST, ALLOWED_HOSTS, LEGACY_HOSTS
from app.core.logging import RequestIdMiddleware, configure_logging
configure_logging(json_output=IS_PRODUCTION)

# ── Patch TemplateResponse to inject common context (incl. CSP nonce) ──
_original_template_response = Jinja2Templates.TemplateResponse


def _template_can(request, session):
    """can('perm') in templates: the same permission map the route guards use."""
    from app.core.permissions import PERMISSIONS
    ctx = getattr(request.state, "ctx", None)
    roles = set((session or {}).get("roles") or [])

    def can(permission, entity_id=None, unit_id=None):
        if permission not in PERMISSIONS:
            return False
        if ctx is not None:
            return ctx.can(permission, entity_id=entity_id, unit_id=unit_id)
        return any(r in PERMISSIONS[permission] for r in roles)
    return can


def _role_label(session):
    from app.core.permissions import ROLE_LABELS, ROLE_PRIORITY
    roles = session.get("roles") or []
    top = next((r for r in ROLE_PRIORITY if r in roles), None)
    return ROLE_LABELS.get(top, (session.get("role") or "").replace("_", " ").capitalize())


def _my_groups(user_id):
    """The groups this person holds a live role in, for the switcher (only shown when there are two or more)."""
    from app.core import sessions
    from app.core.clock import utcnow
    from app.models import Membership, Organization
    db_s, close = sessions._open()
    try:
        now = utcnow()
        rows = (db_s.query(Organization.id, Organization.name, Membership.expires_at)
                .join(Membership, Membership.organization_id == Organization.id)
                .filter(Membership.user_id == user_id, Organization.status != "suspended")
                .execution_options(skip_tenant_filter=True).all())
        return sorted({(r.id, r.name) for r in rows if r.expires_at is None or r.expires_at > now},
                      key=lambda g: g[1].lower())
    finally:
        if close:
            db_s.close()


def _patched_template_response(self, request, name, context=None, *args, **kwargs):
    if context is None:
        context = {}
    context["request"] = request
    session = get_session(request)
    context.setdefault("can", _template_can(request, session))
    from app.core.oidc import enabled_providers
    context.setdefault("sso_providers", [(p.name, p.label) for p in enabled_providers()])
    # /status (app/routes/status.py) unless STATUS_PAGE_URL names an outside status page
    context.setdefault("status_page_url", os.environ.get("STATUS_PAGE_URL", "").strip() or "/status")
    if session and "user_id" in session:
        context["is_platform_admin"] = session.get("is_platform_admin", False)
        context.setdefault("role_label", _role_label(session))
        try:
            groups = _my_groups(session["user_id"])
        except Exception:
            groups = []
        context.setdefault("my_groups", groups if len(groups) > 1 else [])
        context.setdefault("current_org_id", session.get("org_id"))
        context.setdefault("billing_state", session.get("billing_state", "ok"))
        # Dynamically query unread notifications count for logged-in user
        # B5 fix: use try/finally to guarantee db_s.close() even on exceptions
        try:
            from app.models import Notification
            db_s = SessionLocal()
            try:
                unread_count = db_s.query(Notification).filter(
                    Notification.organization_id == session.get("org_id", 1),
                    Notification.recipient_id == session["user_id"],
                    Notification.read_at == None
                ).count()
                context["unread_notifications_count"] = unread_count
            finally:
                db_s.close()
        except Exception:
            context.setdefault("unread_notifications_count", 0)
        # Calculate dynamic trial_days remaining from trial_ends_at
        sub_status = session.get("subscription_status", "trial")
        trial_ends = session.get("trial_ends_at")
        if sub_status == "trial":
            if trial_ends:
                try:
                    ends_dt = datetime.fromisoformat(trial_ends) if isinstance(trial_ends, str) else trial_ends
                    diff = (ends_dt - datetime.utcnow()).total_seconds()
                    days_left = max(0, int(diff // 86400) + (1 if diff % 86400 > 0 else 0))
                    context["trial_days"] = days_left
                except Exception:
                    context["trial_days"] = None
            else:
                # No end date stored: show no count rather than a made-up one.
                context["trial_days"] = None
        else:
            context["trial_days"] = None
    else:
        context["is_platform_admin"] = False
        context.setdefault("unread_notifications_count", 0)
        context["trial_days"] = None
    # Inject CSRF token/field for templates
    context.setdefault("csrf_token", getattr(request.state, "csrf_token", ""))
    context.setdefault("csrf_field", getattr(request.state, "csrf_field", ""))
    # Inject CSP nonce for templates (Gap 9)
    context.setdefault("csp_nonce", getattr(request.state, "csp_nonce", ""))
    return _original_template_response(self, request, name, context, *args, **kwargs)


Jinja2Templates.TemplateResponse = _patched_template_response

from app.routes import (
    public, dashboard, categories, records, api_v1, app_pages, platform,
    integrations_routes, recalculations, import_records, ropa, retention_admin, setup, structure, team, sso, twofa, site, workspace,
    installable, status, developers, payments
)
from app.core import monitoring as _monitoring  # noqa: E402

_monitoring.init("web")  # error reports, only when SENTRY_DSN is set

def api_doc_urls(production: bool) -> dict:
    """The interactive API docs and the machine-readable API description are for development.
    In production all three are off, so the full list of routes and parameters is not handed to
    anyone who asks."""
    if production:
        return {"docs_url": None, "redoc_url": None, "openapi_url": None}
    return {"docs_url": "/api/docs", "redoc_url": "/api/redoc", "openapi_url": "/openapi.json"}


# Gap 14: Only enable debug in local dev mode — never in production or staging
app = FastAPI(
    title="SafeData — Data Retention & Governance Platform",
    version="3.0.0",
    **api_doc_urls(IS_PRODUCTION),
    debug=(APP_ENV == "local"),
)


# ── Register Security Middleware (order matters: outermost first) ──
from app.middleware import (
    SecurityHeadersMiddleware,
    CSRFMiddleware,
    SessionEnforcementMiddleware,
    RequestSizeLimitMiddleware,
    CanonicalHostMiddleware,
)

# Middleware is applied in reverse order — last added = outermost
app.add_middleware(SessionEnforcementMiddleware)
app.add_middleware(CSRFMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RequestSizeLimitMiddleware)
# Gap 9: Trusted Host validation — prevent Host header attacks in production
# (legacy hosts are accepted so CanonicalHostMiddleware's 301 stays reachable)
if ALLOWED_HOSTS and ALLOWED_HOSTS != "*":
    _hosts = [h.strip() for h in ALLOWED_HOSTS.split(",") if h.strip()]
    if _hosts:
        _hosts += [h for h in LEGACY_HOSTS if h not in _hosts]
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=_hosts)

app.add_middleware(RequestIdMiddleware)
# Outermost: redirect legacy hosts before anything else runs
app.add_middleware(CanonicalHostMiddleware)

# ── Mount Static Files ──
static_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app", "static")
if os.path.exists(static_path):
    app.mount("/static", StaticFiles(directory=static_path), name="static")


# ── Register Routers ──
from app.core import tenancy as _tenancy  # noqa: E402,F401  (registers the per-request group/scope filter)

app.include_router(public.router)
app.include_router(site.router)
app.include_router(status.router)  # public /status and /status.json
app.include_router(payments.router)  # Flutterwave's webhook (public, signed by verif-hash)
app.include_router(developers.router)  # public API reference
app.include_router(installable.router)  # manifest, service worker, offline page
app.include_router(dashboard.router)
app.include_router(categories.router)
app.include_router(records.router)
app.include_router(app_pages.router)
app.include_router(platform.router)
app.include_router(integrations_routes.router)
app.include_router(recalculations.router)
app.include_router(retention_admin.router)
app.include_router(import_records.router)
app.include_router(ropa.router)
app.include_router(structure.router)
app.include_router(setup.router)  # guided setup for a new group
app.include_router(team.router)
app.include_router(twofa.router)
app.include_router(workspace.router)
app.include_router(sso.router)
app.include_router(sso.admin_router)
app.include_router(api_v1.router, prefix="/api/v1")


# ── Health Check ──
def _db_ping() -> None:
    db = SessionLocal()
    try:
        db.execute(_sql_text("SELECT 1"))
    finally:
        db.close()


@app.get("/healthz")
def system_healthz():
    try:
        _db_ping()
    except Exception:
        logging.getLogger("safedata.health").exception("database ping failed")
        return JSONResponse(status_code=503, content={"status": "degraded", "database": "error"})
    return JSONResponse(content={"status": "ok", "database": "ok", "service": "SafeData"})


# ── Custom Error Handlers ──
templates_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app", "templates")
_error_templates = Jinja2Templates(directory=templates_path)


def _is_api_request(request: Request) -> bool:
    """True if the request targets an API endpoint (expects JSON)."""
    return request.url.path.startswith("/api/")


# Gap 7: Sanitised global exception handler — prevents stack traces leaking via API
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logging.getLogger("safedata.errors").error(
        "unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
    if _is_api_request(request):
        # In local/test mode, include error detail for debugging
        detail = str(exc) if APP_ENV in ("local", "test") else "Internal server error"
        return JSONResponse(
            status_code=500,
            content={"error": "internal_server_error", "detail": detail},
        )
    # Web pages: render HTML error template
    try:
        return _error_templates.TemplateResponse(
            request=request, name="500.html",
            context={"page_title": "Server Error — SafeData"},
            status_code=500,
        )
    except Exception:
        return HTMLResponse(
            content="<h1>500 — Internal Server Error</h1><p>Something went wrong. Please try again later.</p>",
            status_code=500,
        )


# Gap 7: Sanitised validation error handler — prevents field/type leaks via API in production
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    if _is_api_request(request):
        if True:
            # Sanitised: only field names and error types, no internal Python types
            safe_errors = []
            for err in exc.errors():
                safe_errors.append({
                    "field": ".".join(str(loc) for loc in err.get("loc", [])),
                    "message": err.get("msg", "Invalid value"),
                })
            return JSONResponse(
                status_code=422,
                content={"error": "validation_error", "detail": safe_errors},
            )
    # Web pages: default FastAPI handling is fine (returns HTML form errors)
    return HTMLResponse(
        content="<h1>422 — Invalid Request</h1><p>The submitted data was invalid. Please go back and try again.</p>",
        status_code=422,
    )


@app.exception_handler(404)
async def not_found_handler(request: Request, exc):
    if _is_api_request(request):
        return JSONResponse(
            status_code=404,
            content={"error": "not_found", "detail": "The requested resource was not found."},
        )
    try:
        return _error_templates.TemplateResponse(
            request=request, name="404.html",
            context={"page_title": "Page Not Found — SafeData"},
            status_code=404,
        )
    except Exception:
        return HTMLResponse(
            content="<h1>404 — Page Not Found</h1><p>The page you're looking for doesn't exist.</p>",
            status_code=404,
        )


@app.exception_handler(403)
async def forbidden_handler(request: Request, exc):
    detail = getattr(exc, "detail", None) or "Permission denied"
    if _is_api_request(request):
        return JSONResponse(status_code=403, content={"error": "forbidden", "detail": detail})
    try:
        return _error_templates.TemplateResponse(
            request=request, name="403.html",
            context={"page_title": "Not Allowed — SafeData", "detail": detail},
            status_code=403,
        )
    except Exception:
        return HTMLResponse(content="<h1>403 — Not allowed</h1>", status_code=403)


@app.exception_handler(500)
async def server_error_handler(request: Request, exc):
    if _is_api_request(request):
        detail = str(exc) if APP_ENV in ("local", "test") else "Internal server error"
        return JSONResponse(
            status_code=500,
            content={"error": "internal_server_error", "detail": detail},
        )
    try:
        return _error_templates.TemplateResponse(
            request=request, name="500.html",
            context={"page_title": "Server Error — SafeData"},
            status_code=500,
        )
    except Exception:
        return HTMLResponse(
            content="<h1>500 — Internal Server Error</h1><p>Something went wrong. Please try again later.</p>",
            status_code=500,
        )


@app.exception_handler(303)
async def redirect_exception_handler(request: Request, exc):
    return RedirectResponse(url="/login", status_code=303)


if __name__ == "__main__":
    uvicorn.run("main:app", host="127.0.0.1", port=8200, reload=True)  # local development only
