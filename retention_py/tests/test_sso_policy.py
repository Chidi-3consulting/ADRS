"""Single sign-on, part 3: an organisation's policy.

An Owner or group Administrator registers the organisation's Entra tenant(s) and can require
single sign-on. Then members sign in only with Microsoft or Google; Owners keep their password
so a provider outage cannot lock the organisation out."""
import pytest

from app.core import sessions
from app.models import AuditLog, Entity, Organization, UserIdentity

TID = "72f988bf-86f1-41af-91ab-2d7cd011db47"
PW = "Xyq9$mNpL2!k"


@pytest.fixture
def providers(monkeypatch):
    for name in ("MICROSOFT", "GOOGLE"):
        monkeypatch.setenv(f"SSO_{name}_CLIENT_ID", "id")
        monkeypatch.setenv(f"SSO_{name}_CLIENT_SECRET", "secret")


def _require(db, on=True, org_id=1):
    db.get(Organization, org_id).sso_required = on
    db.commit()


def _sso_session(client, db, user, org_id=1):
    client.cookies.set(sessions.AUTH_COOKIE, sessions.create_for_test(
        db, user, db.get(Organization, org_id), extra={"auth_method": "sso:google"}))


def _password_login(client, email):
    return client.post("/login", data={"email": email, "password": PW}, follow_redirects=False)


# ── the settings page ──

def test_owner_registers_tenants_and_requires_sso(client, db, providers, login_as, make_user):
    login_as(client, make_user("owner"))
    assert client.get("/settings/sso").status_code == 200
    r = client.post("/settings/sso", data={"entra_tenant_ids": f" {TID.upper()} \n", "sso_required": "1"},
                    follow_redirects=False)
    assert r.status_code == 303 and "saved=1" in r.headers["location"]
    org = db.get(Organization, 1)
    db.refresh(org)
    assert org.entra_tenant_ids == [TID] and org.sso_required is True
    assert db.query(AuditLog).filter_by(organization_id=1, action="sso_settings_changed").count() == 1


def test_a_tenant_id_must_be_a_guid(client, db, providers, login_as, make_user):
    login_as(client, make_user("owner"))
    r = client.post("/settings/sso", data={"entra_tenant_ids": "contoso.onmicrosoft.com"}, follow_redirects=False)
    assert "invalid_tenant" in r.headers["location"]
    assert not db.get(Organization, 1).entra_tenant_ids


def test_sso_cannot_be_required_when_no_provider_is_set_up(client, db, login_as, make_user):
    login_as(client, make_user("owner"))
    r = client.post("/settings/sso", data={"sso_required": "1"}, follow_redirects=False)
    assert "no_providers" in r.headers["location"] and db.get(Organization, 1).sso_required is False


@pytest.mark.parametrize("role,scope", [("viewer", "group"), ("privacy_officer", "group"), ("admin", "entity")])
def test_only_group_owners_and_admins_change_it(client, db, providers, login_as, make_user, entity_id, role, scope):
    login_as(client, make_user(role, scope_type=scope, scope_id=entity_id if scope == "entity" else None))
    assert client.post("/settings/sso", data={"sso_required": "1"}, follow_redirects=False).status_code == 403
    assert db.get(Organization, 1).sso_required is False


# ── what it enforces ──

def test_members_cannot_use_a_password_when_sso_is_required(client, db, providers, make_user):
    member = make_user("viewer", email="member@acme.test")
    _require(db)
    r = _password_login(client, member.email)
    assert r.status_code == 200 and "Microsoft or Google" in r.text
    assert client.get("/dashboard", follow_redirects=False).status_code != 200


def test_owners_keep_their_password(client, db, providers, make_user):
    owner = make_user("owner", email="owner@acme.test")
    _require(db)
    assert _password_login(client, owner.email).headers["location"] == "/dashboard"


def test_password_sessions_end_when_sso_becomes_required(client, db, providers, login_as, make_user):
    member = make_user("viewer")
    login_as(client, member)
    assert client.get("/dashboard", follow_redirects=False).status_code == 200
    _require(db)
    r = client.get("/dashboard", follow_redirects=False)
    assert r.status_code == 303 and "/login" in r.headers["location"]


def test_sso_sessions_carry_on(client, db, providers, make_user):
    member = make_user("viewer")
    _require(db)
    _sso_session(client, db, member)
    assert client.get("/dashboard", follow_redirects=False).status_code == 200


def test_switching_into_an_sso_organisation_needs_sso(client, db, providers, login_as, make_user):
    o2 = Organization(name="Strict", slug="strict", primary_domain="strict.test", country="GB", tier="core",
                      status="active", sso_required=True)
    db.add(o2)
    db.commit()
    db.add(Entity(organization_id=o2.id, name="Strict", country="GB"))
    consultant = make_user("owner")
    from app.models import Membership
    db.add(Membership(user_id=consultant.id, organization_id=o2.id, scope_type="group", scope_id=o2.id,
                      role="auditor"))
    db.commit()
    login_as(client, consultant)
    assert client.post("/context/switch", data={"organization_id": o2.id}, follow_redirects=False).status_code == 403
    _sso_session(client, db, consultant)
    r = client.post("/context/switch", data={"organization_id": o2.id}, follow_redirects=False)
    assert r.status_code == 303 and client.get("/dashboard", follow_redirects=False).status_code == 200


def test_the_last_connected_account_stays_when_sso_is_required(client, db, providers, make_user):
    member = make_user("viewer")
    first = UserIdentity(user_id=member.id, provider="google", subject="g-1", email="m@x.test")
    second = UserIdentity(user_id=member.id, provider="microsoft", subject=f"{TID}:o", email="m@x.test")
    db.add_all([first, second])
    db.commit()
    _require(db)
    _sso_session(client, db, member)
    client.post(f"/profile/identities/{first.id}/remove", follow_redirects=False)
    r = client.post(f"/profile/identities/{second.id}/remove", follow_redirects=False)
    assert "sso_error=required" in r.headers["location"]
    assert [i.provider for i in db.query(UserIdentity).filter_by(user_id=member.id)] == ["microsoft"]
