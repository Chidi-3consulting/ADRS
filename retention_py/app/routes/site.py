"""Public pages anyone can read before signing in: legal documents, help, contact, security."""

import os
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates

from app.config import APP_URL
from app.core import legal
from app.core.clock import utcnow

templates = Jinja2Templates(directory=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                   "templates"))
router = APIRouter()

LEGAL_DOCS = {
    "terms": ("Terms of Service", "legal/terms.html"),
    "privacy": ("Privacy Notice", "legal/privacy.html"),
    "dpa": ("Data Processing Agreement", "legal/dpa.html"),
    "subprocessors": ("Subprocessors", "legal/subprocessors.html"),
    "cookies": ("Cookies", "legal/cookies.html"),
    "acceptable-use": ("Acceptable Use Policy", "legal/acceptable_use.html"),
}


def _page(request: Request, name: str, title: str, **extra):
    context = {
        "page_title": f"{title} | SafeData",
        "doc_title": title,
        "legal": legal,
        "legal_docs": LEGAL_DOCS,
        "app_url": APP_URL,
        "draft": not legal.reviewed(),
        "wl_name": "SafeData",
        "wl_footer": legal.COMPANY,
        **extra,
    }
    return templates.TemplateResponse(request=request, name=name, context=context)


@router.get("/legal", response_class=HTMLResponse)
def legal_index(request: Request):
    return _page(request, "legal/index.html", "Legal")


@router.get("/legal/{slug}", response_class=HTMLResponse)
def legal_doc(slug: str, request: Request):
    if slug not in LEGAL_DOCS:
        raise HTTPException(status_code=404)
    title, name = LEGAL_DOCS[slug]
    return _page(request, name, title, slug=slug)


@router.get("/faq", response_class=HTMLResponse)
def faq(request: Request):
    return _page(request, "site/faq.html", "Questions and answers")


@router.get("/contact", response_class=HTMLResponse)
def contact(request: Request):
    return _page(request, "site/contact.html", "Contact")


@router.get("/security", response_class=HTMLResponse)
def security(request: Request):
    return _page(request, "site/security.html", "Security")


@router.get("/.well-known/security.txt", response_class=PlainTextResponse)
def security_txt():
    expires = (utcnow() + timedelta(days=180)).strftime("%Y-%m-%dT00:00:00Z")
    return PlainTextResponse(
        f"Contact: mailto:{legal.SECURITY_EMAIL}\n"
        f"Expires: {expires}\n"
        "Preferred-Languages: en\n"
        f"Canonical: {APP_URL}/.well-known/security.txt\n"
        f"Policy: {APP_URL}/security#disclosure\n"
    )
