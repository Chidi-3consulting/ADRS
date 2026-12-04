"""Phase 1B task 10: what an unpaid group can still do.

An ended trial or a cancelled subscription locks the workspace, but people can still take their
data out (exports, reports, evidence), manage their profile, switch group and sign out. A late
payment only shows a banner. 3Consulting's own group and live complimentary access are exempt."""
from datetime import timedelta

import pytest

from app.core.billing import billing_state
from app.core.clock import utcnow
from app.models import DataCategory, Organization

NOW = utcnow()


def _org(db, **fields):
    org = db.get(Organization, 1)
    defaults = dict(status="active", subscription_status="active", trial_ends_at=None, billing_mode="standard",
                    comp_ends_at=None)
    for k, v in {**defaults, **fields}.items():
        setattr(org, k, v)
    db.commit()
    return org


ENDED_TRIAL = dict(subscription_status="trial", trial_ends_at=NOW - timedelta(days=1))


@pytest.mark.parametrize("fields,state", [
    (dict(subscription_status="active"), "ok"),
    (dict(subscription_status="trial", trial_ends_at=NOW + timedelta(days=3)), "ok"),
    (ENDED_TRIAL, "locked"),
    (dict(subscription_status="cancelled"), "locked"),
    (dict(subscription_status="past_due"), "past_due"),
    (dict(ENDED_TRIAL, billing_mode="internal"), "exempt"),
    (dict(subscription_status="cancelled", billing_mode="complimentary", comp_ends_at=NOW + timedelta(days=9)),
     "exempt"),
    (dict(subscription_status="cancelled", billing_mode="complimentary", comp_ends_at=NOW - timedelta(days=1)),
     "locked"),
])
def test_billing_state(db, fields, state):
    org = _org(db, **fields)
    assert billing_state(org, NOW) == state


def test_a_locked_owner_is_sent_to_billing(client, db, login_as, make_user):
    _org(db, **ENDED_TRIAL)
    login_as(client, make_user("owner"))
    r = client.get("/dashboard", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/billing")
    assert client.get("/billing", follow_redirects=False).status_code == 200


def test_locked_members_see_why_and_who_to_ask(client, db, login_as, make_user):
    _org(db, subscription_status="cancelled")
    make_user("owner", email="boss@acme.test")
    login_as(client, make_user("viewer"))
    r = client.get("/categories", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/locked"
    page = client.get("/locked")
    assert page.status_code == 200 and "boss@acme.test" in page.text


@pytest.mark.parametrize("path", ["/reports", "/reports/csv", "/records/export", "/profile", "/attachments"])
def test_data_can_still_be_taken_out_when_locked(client, db, login_as, make_user, path):
    _org(db, **ENDED_TRIAL)
    login_as(client, make_user("privacy_officer"))
    assert client.get(path, follow_redirects=False).status_code == 200


def test_changes_are_refused_when_locked(client, db, login_as, make_user):
    _org(db, subscription_status="cancelled")
    login_as(client, make_user("owner"))
    r = client.post("/categories/create", data={"name": "After the end"}, follow_redirects=False)
    assert r.status_code == 303
    assert db.query(DataCategory).filter_by(name="After the end").count() == 0


def test_sign_out_works_when_locked(client, db, login_as, make_user):
    _org(db, subscription_status="cancelled")
    login_as(client, make_user("viewer"))
    r = client.get("/logout", follow_redirects=False)
    assert r.status_code == 303 and "/locked" not in r.headers["location"]


def test_late_payment_shows_a_banner_only(client, db, login_as, make_user):
    _org(db, subscription_status="past_due")
    login_as(client, make_user("viewer"))
    r = client.get("/dashboard", follow_redirects=False)
    assert r.status_code == 200 and "payment is overdue" in r.text


@pytest.mark.parametrize("fields", [dict(ENDED_TRIAL, billing_mode="internal"),
                                    dict(ENDED_TRIAL, billing_mode="complimentary",
                                         comp_ends_at=NOW + timedelta(days=30))])
def test_exempt_groups_are_never_locked(client, db, login_as, make_user, fields):
    _org(db, **fields)
    login_as(client, make_user("viewer"))
    r = client.get("/dashboard", follow_redirects=False)
    assert r.status_code == 200 and "payment is overdue" not in r.text


def test_the_locked_page_is_not_shown_to_paying_groups(client, db, login_as, make_user):
    _org(db)
    login_as(client, make_user("viewer"))
    r = client.get("/locked", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/dashboard"


def test_evidence_can_be_read_but_not_uploaded_when_locked(client, db, login_as, make_user):
    _org(db, subscription_status="cancelled")
    login_as(client, make_user("owner"))
    r = client.post("/attachments/upload/1", files={"file": ("a.txt", b"x")}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/billing")
