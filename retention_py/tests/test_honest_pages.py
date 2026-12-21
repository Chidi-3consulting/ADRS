"""What the signed-in pages show must be true and must load on any network.

- Bootstrap, its icons and the QR library are served from /static/vendor, so a page looks right
  where cdn.jsdelivr.net is blocked, and the security policy allows no third-party script origin.
- A company with no records gets "Not scored yet", not a Grade A it hasn't earned.
- A trial with no end date shows no day count rather than a made-up one.
- An empty register says so and offers the two ways to add records."""
from datetime import timedelta
from pathlib import Path

from app.core.clock import utcnow
from app.engine import compliance_scorecard_details
from app.models import DataCategory, DataRecord, Organization

APP = Path(__file__).resolve().parents[1] / "app"


def test_no_page_loads_anything_from_a_cdn():
    for page in (APP / "templates").rglob("*.html"):
        assert "cdn.jsdelivr.net" not in page.read_text(encoding="utf-8"), page.name
    vendor = APP / "static" / "vendor"
    for path in ("bootstrap/bootstrap.min.css", "bootstrap/bootstrap.bundle.min.js",
                 "bootstrap-icons/bootstrap-icons.min.css", "bootstrap-icons/fonts/bootstrap-icons.woff2",
                 "qrcode/qrcode.min.js"):
        assert (vendor / path).is_file(), path


def test_the_vendored_files_are_the_pinned_releases():
    """The same bytes the pages used to load from the CDN with these integrity hashes."""
    import base64
    import hashlib

    def sri(path):
        digest = hashlib.sha384((APP / "static" / "vendor" / path).read_bytes()).digest()
        return "sha384-" + base64.b64encode(digest).decode()

    assert sri("bootstrap/bootstrap.min.css") == (
        "sha384-QWTKZyjpPEjISv5WaRU9OFeRpok6YctnYmDr5pNlyT2bRjXh0JMhjY6hW+ALEwIH")
    assert sri("bootstrap/bootstrap.bundle.min.js") == (
        "sha384-YvpcrYf0tY3lHB60NNkmXc5s9fDVZLESaAA55NDzOxhy9GkcIdslK1eN7N6jIeHz")
    assert "toCanvas" in (APP / "static" / "vendor" / "qrcode" / "qrcode.min.js").read_text(encoding="utf-8")


def test_the_security_policy_allows_no_third_party_origin(client):
    csp = client.get("/login").headers["content-security-policy"]
    assert "jsdelivr" not in csp and "https://" not in csp


def test_a_company_with_no_records_is_not_scored(db):
    card = compliance_scorecard_details(db, 1)
    assert card["scored"] is False and card["grade"] == "-" and card["status_label"] == "Not scored yet"


def test_a_company_with_records_is_scored(db):
    cat = DataCategory(organization_id=1, name="Customer files", retention_period_days=365, legal_basis="contract")
    db.add(cat)
    db.commit()
    db.add(DataRecord(organization_id=1, category_id=cat.id, record_reference="CUST-1"))
    db.commit()
    card = compliance_scorecard_details(db, 1)
    assert card["scored"] is True and card["grade"] in {"A", "B", "C", "D"}


def test_the_dashboard_shows_not_scored_yet_instead_of_a_grade(client, make_user, login_as):
    login_as(client, make_user("owner"))
    page = client.get("/dashboard").text
    assert "Not scored yet" in page and "Grade A" not in page and "Audit Ready" not in page
    assert "Audited:" not in page


def test_an_empty_register_says_so_and_offers_both_ways_in(client, make_user, login_as):
    login_as(client, make_user("owner"))
    page = client.get("/records").text
    assert "No records held" in page and 'href="/import"' in page
    filtered = client.get("/records", params={"q": "nothing-like-this"}).text
    assert "No matching records" in filtered and "No records held" not in filtered


def test_a_trial_without_an_end_date_shows_no_day_count(client, db, make_user, login_as):
    org = db.get(Organization, 1)
    org.subscription_status, org.trial_ends_at = "trial", None
    db.commit()
    login_as(client, make_user("owner"))
    assert "d trial</span>" not in client.get("/dashboard").text


def test_a_trial_with_an_end_date_shows_the_days_left(client, db, make_user, login_as):
    org = db.get(Organization, 1)
    org.subscription_status, org.trial_ends_at = "trial", utcnow() + timedelta(days=5, hours=1)
    db.commit()
    login_as(client, make_user("owner"))
    assert "6d trial</span>" in client.get("/dashboard").text
