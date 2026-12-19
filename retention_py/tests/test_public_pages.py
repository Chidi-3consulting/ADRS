"""Production-readiness audit 2026-12-04: what a customer can read before signing in.

Terms, privacy notice, data processing agreement, subprocessors, cookies and acceptable use;
help, contact and security pages; security.txt for researchers. Drafts say so until a lawyer
has reviewed them. A new organisation accepts the current terms at sign-up, and that is kept."""
import pytest

from app.core.legal import LEGAL_VERSION
from app.models import User

PW = "Xyq9$mNpL2!k"
PAGES = {
    "/legal": "Legal",
    "/legal/terms": "Terms of Service",
    "/legal/privacy": "Privacy Notice",
    "/legal/dpa": "Data Processing Agreement",
    "/legal/subprocessors": "Subprocessors",
    "/legal/cookies": "Cookies",
    "/legal/acceptable-use": "Acceptable Use",
    "/faq": "Questions",
    "/contact": "Contact",
    "/security": "Security",
}


@pytest.mark.parametrize("path,heading", PAGES.items())
def test_public_pages_open_without_signing_in(client, path, heading):
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 200 and heading in r.text


def test_drafts_are_marked_until_reviewed(client, monkeypatch):
    assert "Draft for legal review" in client.get("/legal/terms").text
    monkeypatch.setenv("LEGAL_DOCS_REVIEWED", "1")
    assert "Draft for legal review" not in client.get("/legal/terms").text


def test_documents_carry_their_version(client):
    assert LEGAL_VERSION in client.get("/legal/privacy").text


def test_cookie_notice_lists_the_cookies_the_app_sets(client):
    page = client.get("/legal/cookies").text
    for name in ("SafeData_session", "SafeData_pre", "SafeData_sso"):
        assert name in page


def test_security_txt(client):
    r = client.get("/.well-known/security.txt")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    lines = r.text.splitlines()
    assert any(x.startswith("Contact: mailto:") for x in lines)
    assert any(x.startswith("Expires: ") for x in lines)
    assert any(x.startswith("Policy: ") and x.endswith("/security#disclosure") for x in lines)


def test_footer_links_the_legal_and_help_pages(client):
    page = client.get("/").text
    for href in ("/legal/terms", "/legal/privacy", "/security", "/contact", "/faq"):
        assert f'href="{href}"' in page


def test_status_link_only_when_a_status_page_is_set(client, monkeypatch):
    assert "status.example.com" not in client.get("/").text
    monkeypatch.setenv("STATUS_PAGE_URL", "https://status.example.com")
    assert 'href="https://status.example.com"' in client.get("/").text


# ── accepting the terms at sign-up ──

def _register(client, accept=True):
    data = {"org_name": "Firm", "domain": "firm.test", "user_name": "Ada Obi", "email": "ada@firm.test",
            "password": PW, "password_confirm": PW, "country": "NG"}
    if accept:
        data["accept_terms"] = "1"
    return client.post("/register", data=data, follow_redirects=False)


def test_sign_up_needs_the_terms_accepted(client, db):
    r = _register(client, accept=False)
    assert r.status_code == 200 and "accept the Terms" in r.text
    assert db.query(User).filter_by(email="ada@firm.test").count() == 0


def test_acceptance_is_recorded_with_its_version(client, db):
    assert _register(client).status_code == 303
    user = db.query(User).filter_by(email="ada@firm.test").one()
    assert user.terms_version == LEGAL_VERSION and user.terms_accepted_at is not None


def test_the_form_links_the_documents(client):
    page = client.get("/register").text
    assert 'name="accept_terms"' in page and 'href="/legal/terms"' in page and 'href="/legal/privacy"' in page
