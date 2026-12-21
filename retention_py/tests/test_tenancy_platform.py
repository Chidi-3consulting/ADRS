"""Phase 1B task 9: the platform (3Consulting) side.

The first Platform Owner is made from the server's command line, never from a public web page;
platform pages need a platform role, an address at the platform's own domain and two-factor
sign-in; billing exemptions (internal, complimentary) are set from the command line."""
from argparse import Namespace
from datetime import timedelta

import pytest

from app import cli
from app.core.clock import business_today
from app.models import AuditLog, Membership, Organization, User

PW = "Xyq9$mNpL2!k"


@pytest.fixture(autouse=True)
def _no_migrate(monkeypatch):
    monkeypatch.setenv("SAFEDATA_AUTO_MIGRATE", "0")
    monkeypatch.setenv("SAFEDATA_ADMIN_PASSWORD", PW)


def _owner(email="ops@3consult-ng.com", name="Ops"):
    return cli.cmd_create_platform_owner(Namespace(email=email, name=name))


# ── the setup wizard is gone ──

def test_the_public_setup_page_is_gone(client, db):
    db.query(User).delete()
    db.commit()
    assert client.get("/setup", follow_redirects=False).status_code == 404
    r = client.post("/setup", data={"org_name": "Evil", "name": "E", "email": "e@evil.test", "password": PW,
                                    "password_confirm": PW}, follow_redirects=False)
    assert r.status_code in (403, 404, 405)
    assert db.query(User).filter_by(email="e@evil.test").count() == 0


def test_an_empty_install_does_not_redirect_to_setup(client, db):
    db.query(User).delete()
    db.commit()
    r = client.get("/dashboard", follow_redirects=False)
    assert "/setup" not in r.headers.get("location", "")


# ── create-platform-owner ──

def test_create_platform_owner(db):
    assert _owner() == 0
    db.expire_all()
    user = db.query(User).filter_by(email="ops@3consult-ng.com").one()
    assert user.platform_role == "platform_owner" and user.email_verified_at is not None
    home = db.get(Organization, user.organization_id)
    assert home.primary_domain == "3consult-ng.com" and home.billing_mode == "internal"
    roles = [m.role for m in db.query(Membership).filter_by(user_id=user.id, organization_id=home.id)
             .execution_options(skip_tenant_filter=True)]
    assert roles == ["owner"]


def test_create_platform_owner_is_repeatable(db):
    assert _owner() == 0
    assert _owner(name="Ops Lead") == 0
    db.expire_all()
    assert db.query(User).filter_by(email="ops@3consult-ng.com").one().name == "Ops Lead"
    assert db.query(Organization).filter_by(primary_domain="3consult-ng.com").count() == 1


@pytest.mark.parametrize("email", ["boss@example.org", "x@evil3consult-ng.com", "x@3consult-ng.com.evil.net"])
def test_platform_owner_must_use_the_platform_domain(db, email):
    assert _owner(email=email) == 1
    assert db.query(User).filter_by(email=email).count() == 0


def test_platform_owner_password_follows_the_policy(db, monkeypatch):
    monkeypatch.setenv("SAFEDATA_ADMIN_PASSWORD", "short")
    assert _owner() == 1


def test_platform_owner_password_is_asked_for_when_not_in_the_environment(db, monkeypatch):
    monkeypatch.delenv("SAFEDATA_ADMIN_PASSWORD")
    answers = iter([PW, PW])
    monkeypatch.setattr(cli, "getpass", lambda prompt="": next(answers))
    assert _owner() == 0


# ── grant-platform-role ──

def test_grant_and_withdraw_a_platform_role(db, make_user):
    _owner()
    staff = make_user("viewer", email="support@3consult-ng.com")
    assert cli.cmd_grant_platform_role(Namespace(email=staff.email, role="support")) == 0
    db.refresh(staff)
    assert staff.platform_role == "support"
    assert cli.cmd_grant_platform_role(Namespace(email=staff.email, role="none")) == 0
    db.refresh(staff)
    assert staff.platform_role is None


def test_platform_roles_only_for_platform_staff(db, make_user):
    outsider = make_user("owner", email="ceo@customer.ng")
    assert cli.cmd_grant_platform_role(Namespace(email=outsider.email, role="super_admin")) == 1
    db.refresh(outsider)
    assert outsider.platform_role is None


def test_the_last_platform_owner_stays(db):
    _owner()
    assert cli.cmd_grant_platform_role(Namespace(email="ops@3consult-ng.com", role="support")) == 1
    _owner(email="cto@3consult-ng.com")
    assert cli.cmd_grant_platform_role(Namespace(email="ops@3consult-ng.com", role="support")) == 0


# ── set-billing-mode ──

def _billing(org, mode, until=None, reason=None, plan=None):
    return cli.cmd_set_billing_mode(Namespace(org=org, mode=mode, until=until, reason=reason, plan=plan))


def test_complimentary_needs_an_end_date_and_a_reason(db):
    org = db.get(Organization, 1)
    assert _billing(org.slug, "complimentary") == 1
    until = (business_today() + timedelta(days=90)).isoformat()
    assert _billing(org.slug, "complimentary", until=until) == 1
    assert _billing(org.slug, "complimentary", until=until, reason="Pilot with MTN", plan="enterprise") == 0
    db.expire_all()
    org = db.get(Organization, 1)
    assert (org.billing_mode, org.comp_plan, org.comp_reason) == ("complimentary", "enterprise", "Pilot with MTN")
    assert org.comp_ends_at.date() == business_today() + timedelta(days=91)
    assert db.query(AuditLog).filter_by(organization_id=1, action="billing_mode_changed").count() == 1


def test_billing_mode_back_to_standard_clears_the_exemption(db):
    org = db.get(Organization, 1)
    until = (business_today() + timedelta(days=30)).isoformat()
    _billing(str(org.id), "complimentary", until=until, reason="Pilot")
    assert _billing(org.primary_domain, "standard") == 0
    db.expire_all()
    org = db.get(Organization, 1)
    assert org.billing_mode == "standard" and org.comp_ends_at is None and org.comp_reason is None


def test_billing_mode_rejects_unknown_org_and_past_dates(db):
    assert _billing("no-such-org", "internal", reason="x") == 1
    assert _billing(db.get(Organization, 1).slug, "complimentary", until="2001-01-01", reason="x") == 1


# ── platform pages ──

def _platform_user(make_user, email="ops@3consult-ng.com", role="platform_owner", twofa=True):
    u = make_user("owner", email=email)
    u.platform_role = role
    u.twofa_enabled = twofa
    return u


def test_platform_pages_need_role_domain_and_two_factor(client, db, login_as, make_user):
    good = _platform_user(make_user)
    db.commit()
    login_as(client, good)
    assert client.get("/platform", follow_redirects=False).status_code == 200

    no_2fa = _platform_user(make_user, email="new@3consult-ng.com", twofa=False)
    db.commit()
    login_as(client, no_2fa)
    assert client.get("/platform", follow_redirects=False).status_code == 403

    outsider = _platform_user(make_user, email="ops@customer.ng")
    db.commit()
    login_as(client, outsider)
    assert client.get("/platform", follow_redirects=False).status_code == 403

    legacy = make_user("owner", email="legacy@3consult-ng.com")
    legacy.is_platform_admin, legacy.twofa_enabled = True, True
    db.commit()
    login_as(client, legacy)
    assert client.get("/platform", follow_redirects=False).status_code == 403


def test_support_staff_can_look_but_not_change(client, db, login_as, make_user):
    support = _platform_user(make_user, email="help@3consult-ng.com", role="support")
    db.commit()
    login_as(client, support)
    assert client.get("/platform/organizations", follow_redirects=False).status_code == 200
    r = client.post("/platform/organizations", data={"org_id": 1, "status": "suspended"}, follow_redirects=False)
    assert r.status_code == 403
    assert db.get(Organization, 1).status != "suspended"


def test_platform_link_only_for_platform_staff(client, db, login_as, make_user):
    login_as(client, _platform_user(make_user, email="x@customer.ng"))
    db.commit()
    assert 'href="/platform"' not in client.get("/dashboard").text
    staff = _platform_user(make_user)
    db.commit()
    login_as(client, staff)
    assert 'href="/platform"' in client.get("/dashboard").text


# ── set-plan ──


def test_staff_move_an_organisation_to_a_plan_with_a_reason(db):
    org = db.get(Organization, 1)
    assert cli.cmd_set_plan(Namespace(org=org.slug, plan="growth", reason="")) == 1
    assert cli.cmd_set_plan(Namespace(org="no-such-org", plan="growth", reason="x")) == 1
    assert cli.cmd_set_plan(Namespace(org=org.slug, plan="growth", reason="Invoice 2026-041 paid")) == 0
    db.expire_all()
    assert db.get(Organization, 1).plan == "growth"
    assert db.query(AuditLog).filter_by(organization_id=1, action="plan_changed").count() == 1


def test_a_complimentary_plan_must_be_a_price_list_plan(db):
    org = db.get(Organization, 1)
    until = (business_today() + timedelta(days=30)).isoformat()
    assert _billing(org.slug, "complimentary", until=until, reason="Pilot", plan="core") == 1
