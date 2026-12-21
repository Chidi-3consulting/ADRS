"""What each plan includes, applied (app/core/limits.py): companies, users and records."""

import dataclasses

import pytest

from app.core import limits, pricing
from app.models import DataCategory, DataRecord, Entity, Organization, OrganizationInvitation


@pytest.fixture
def starter(db, monkeypatch):
    """The test group on Starter, with records cut to 2 so the limit can be reached."""
    small = dataclasses.replace(pricing._BY_KEY["starter"], records=2)
    monkeypatch.setitem(pricing._BY_KEY, "starter", small)
    org = db.get(Organization, 1)
    org.plan = "starter"
    db.commit()
    return small


@pytest.fixture
def outbox(monkeypatch):
    from app.routes import team

    sent = []
    monkeypatch.setattr(team, "send_system_email", lambda db, to, subject, html: sent.append(to) or True)
    return sent


def _cat(db, entity_id):
    c = DataCategory(organization_id=1, entity_id=entity_id, name="Staff files", retention_period_days=30)
    db.add(c)
    db.commit()
    return c


def _record(client, cat, ref):
    return client.post(
        "/records/create",
        data={"record_reference": ref, "category_id": cat.id, "collection_date": "2026-01-01"},
        follow_redirects=False,
    )


def test_the_plan_that_applies(db):
    org = db.get(Organization, 1)
    for plan, mode, comp, expected in (
        ("starter", "standard", None, "starter"),
        ("growth", "standard", None, "growth"),
        ("enterprise", "standard", None, None),  # limits agreed in the contract
        ("starter", "internal", None, None),  # 3Consulting's own group
        ("starter", "complimentary", "growth", "growth"),
        ("starter", "complimentary", "not-a-plan", "starter"),
    ):
        org.plan, org.billing_mode, org.comp_plan = plan, mode, comp
        found = limits.plan_for(org)
        assert (found.key if found else None) == expected, (plan, mode, comp)


def test_starter_takes_one_company(client, db, login_as, make_user, starter):
    login_as(client, make_user("owner"))
    r = client.post("/structure/entities", data={"name": "Acme Ghana", "country": "GH"}, follow_redirects=False)
    assert r.status_code == 403 and "Starter plan includes 1 companies" in r.text
    assert db.query(Entity).filter_by(name="Acme Ghana").count() == 0


def test_starter_takes_five_users_counting_invitations(client, db, login_as, make_user, starter, outbox):
    login_as(client, make_user("owner"))
    for _ in range(3):
        make_user("contributor")
    ok = client.post(
        "/users/invite", data={"email": "five@acme.test", "name": "Five", "role": "viewer"}, follow_redirects=False
    )
    assert ok.headers["location"] == "/users?invited=1"
    full = client.post(
        "/users/invite", data={"email": "six@acme.test", "name": "Six", "role": "viewer"}, follow_redirects=False
    )
    assert full.headers["location"] == "/users?error=plan_users" and outbox == ["five@acme.test"]
    # the waiting invitation sent again replaces itself: no new seat
    again = client.post(
        "/users/invite", data={"email": "five@acme.test", "name": "Five", "role": "viewer"}, follow_redirects=False
    )
    assert again.headers["location"] == "/users?invited=1"
    assert db.query(OrganizationInvitation).filter_by(email="six@acme.test").count() == 0


def test_records_stop_at_the_plan_on_the_form_and_in_an_import(client, db, login_as, make_user, entity_id, starter):
    cat = _cat(db, entity_id)
    login_as(client, make_user("owner"))
    assert _record(client, cat, "R-1").status_code == 303
    body = "record_reference,category_name,collection_date\nR-2,Staff files,2026-01-01\nR-3,Staff files,2026-01-01\n"
    r = client.post("/import", files={"file": ("r.csv", body.encode(), "text/csv")}, follow_redirects=False)
    assert r.status_code == 200 and "record limit is reached" in r.text
    assert sorted(x.record_reference for x in db.query(DataRecord).all()) == ["R-1", "R-2"]
    refused = _record(client, cat, "R-4")
    assert refused.status_code == 403
    assert db.query(DataRecord).filter_by(record_reference="R-4").count() == 0


def test_the_api_refuses_a_record_past_the_plan(db, entity_id, starter):
    from app.routes.api_v1 import IngestRecordRequest, _ingest_one

    cat = _cat(db, entity_id)
    for ref in ("A-1", "A-2"):
        _ingest_one(db, 1, IngestRecordRequest(record_reference=ref, category_id=cat.id, collection_date="2026-01-01"))
        db.commit()
    with pytest.raises(ValueError, match="Starter plan includes 2 records"):
        _ingest_one(
            db, 1, IngestRecordRequest(record_reference="A-3", category_id=cat.id, collection_date="2026-01-01")
        )


def test_the_billing_page_shows_what_the_plan_includes(client, db, login_as, make_user, entity_id, starter):
    login_as(client, make_user("owner"))
    page = client.get("/billing")
    assert page.status_code == 200 and "SafeData Starter" in page.text
    usage = page.text.split('data-testid="plan-usage"', 1)[1].split("</dl>", 1)[0]
    assert "Companies" in usage and "1 of 1" in usage and "Records" in usage


def test_an_unlimited_plan_says_so(client, db, login_as, make_user):
    login_as(client, make_user("owner"))  # the test group is on Enterprise (conftest)
    assert "Your plan has no fixed limits." in client.get("/billing").text
