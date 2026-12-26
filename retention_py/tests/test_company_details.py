"""3Consulting's details and providers come from server settings (app.core.legal), and the go-live
check lists what is still unset (app.core.golive)."""

from app.core import golive, legal

FULL = {
    "COMPANY_LEGAL_NAME": "Example Consulting Limited",
    "COMPANY_RC_NUMBER": "123456",
    "COMPANY_ADDRESS": "1 Example Street, Lagos",
    "COMPANY_TIN": "12345678-0001",
}


def test_details_have_working_defaults():
    d = legal.details({})
    assert d["company"] == "3Consulting Limited"
    assert d["support_email"] == "support@safedata.3consult-ng.com"
    assert d["rc_number"] == "" and d["address"] == ""


def test_details_read_settings_and_drop_bad_emails():
    d = legal.details(
        dict(FULL, SUPPORT_EMAIL="nope", PRIVACY_EMAIL="dpo@example.com", COMPANY_ADDRESS="1 Road\nLagos")
    )
    assert d["company"] == "Example Consulting Limited"
    assert d["support_email"] == "support@safedata.3consult-ng.com"  # malformed: the default stays
    assert d["privacy_email"] == "dpo@example.com"
    assert d["address"] == "1 Road Lagos"


def test_seller_lines():
    assert legal.seller_lines({}) == ["3Consulting Limited"]
    assert legal.seller_lines(FULL) == [
        "Example Consulting Limited",
        "1 Example Street, Lagos",
        "RC 123456",
        "TIN 12345678-0001",
    ]


def test_subprocessors_follow_the_settings():
    rows = {s.purpose.split()[0]: s for s in legal.subprocessors({})}
    assert rows["Application"].name == "Render Services, Inc." and rows["Application"].confirmed
    assert not rows["Encrypted"].confirmed and not rows["Sign-in,"].confirmed
    assert rows["Subscription"].confirmed  # Flutterwave is chosen
    assert not any("Sentry" in s.name for s in legal.subprocessors({}))
    env = {
        "BACKUP_PROVIDER": "Store Co",
        "BACKUP_PROVIDER_LOCATION": "Lagos, Nigeria",
        "EMAIL_PROVIDER": "Mail Co",
        "SENTRY_DSN": "https://x@sentry.io/1",
    }
    rows = {s.purpose.split()[0]: s for s in legal.subprocessors(env)}
    assert rows["Encrypted"].name == "Store Co" and rows["Encrypted"].confirmed
    assert rows["Sign-in,"].name == "Mail Co" and not rows["Sign-in,"].confirmed  # no location yet
    assert any("Sentry" in s.name for s in legal.subprocessors(env))


def test_pages_show_the_registered_details(client, monkeypatch):
    monkeypatch.setattr(legal, "COMPANY_RC_NUMBER", "123456")
    monkeypatch.setattr(legal, "COMPANY_ADDRESS", "1 Example Street, Lagos")
    monkeypatch.setattr(legal, "DPO_NAME", "A. Person")
    privacy = client.get("/legal/privacy").text
    assert "RC number\n123456" in privacy or "RC number 123456" in " ".join(privacy.split())
    assert "1 Example Street, Lagos" in privacy and "A. Person" in privacy
    assert "RC 123456" in client.get("/legal/terms").text
    assert "1 Example Street, Lagos" in client.get("/contact").text


def test_subprocessors_page_uses_the_settings(client, monkeypatch):
    monkeypatch.setenv("BACKUP_PROVIDER", "Store Co")
    monkeypatch.setenv("BACKUP_PROVIDER_LOCATION", "Abuja, Nigeria")
    page = client.get("/legal/subprocessors").text
    assert "Store Co" in page and "Abuja, Nigeria" in page


def test_go_live_report():
    items = golive.report({})
    text = golive.format_report(items)
    assert "MISSING" in text and "COMPANY_LEGAL_NAME" in text and "required item(s) missing" in text
    names = (
        "BACKUP_PROVIDER BACKUP_PROVIDER_LOCATION EMAIL_PROVIDER EMAIL_PROVIDER_LOCATION APP_URL SMTP_HOST SMTP_USER "
        "SMTP_PASS BACKUP_ENCRYPTION_KEY S3_BUCKET S3_ENDPOINT_URL S3_ACCESS_KEY_ID S3_SECRET_ACCESS_KEY "
        "FLUTTERWAVE_SECRET_KEY FLUTTERWAVE_WEBHOOK_HASH"
    ).split()
    env = dict(FULL, LEGAL_DOCS_REVIEWED="1", **{name: "set" for name in names})
    assert "Everything required is set." in golive.format_report(golive.report(env))
