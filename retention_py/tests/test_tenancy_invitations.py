"""Phase 1B task 8: people are invited to a role at a scope (group, company or department),
optionally until a date; someone who already uses SafeData joins with their own password,
so a consultant can belong to several groups and switch between them."""
import re
from datetime import timedelta

import pytest

from app.core.clock import business_today, utcnow
from app.domain.org.structure import create_default_entity
from app.models import Entity, Membership, Organization, OrganizationInvitation, Unit, User, UserSession

PW = "Xyq9$mNpL2!k"


@pytest.fixture
def outbox(monkeypatch):
    from app.routes import team
    sent = []
    monkeypatch.setattr(team, "send_system_email", lambda db, to, subject, html: sent.append((to, html)) or True)
    return sent


def _token(outbox):
    return re.search(r"/invite/accept\?token=([0-9a-f]+)", outbox[-1][1]).group(1)


def _org2(db):
    o = Organization(name="Other Group", slug="other", primary_domain="other.test", country="GB", tier="core",
                     status="active")
    db.add(o)
    db.commit()
    return o, create_default_entity(db, o)


def _unit(db, entity_id, name="HR"):
    u = Unit(organization_id=1, entity_id=entity_id, name=name)
    db.add(u)
    db.commit()
    return u


def _invite(client, email="new@acme.test", role="contributor", scope="group", until="", name="New Person"):
    return client.post("/users/invite", data={"email": email, "name": name, "role": role, "scope": scope,
                                              "access_until": until}, follow_redirects=False)


def _memberships(db, user_id, org_id=1):
    return (db.query(Membership).filter_by(user_id=user_id, organization_id=org_id)
            .execution_options(skip_tenant_filter=True).all())


def test_new_person_joins_a_department_until_a_date(client, db, login_as, make_user, entity_id, outbox):
    hr = _unit(db, entity_id)
    login_as(client, make_user("owner"))
    until = business_today() + timedelta(days=30)
    r = _invite(client, role="contributor", scope=f"unit:{hr.id}", until=until.isoformat())
    assert r.status_code == 303 and "invited=1" in r.headers["location"]
    token = _token(outbox)
    page = client.get(f"/invite/accept?token={token}")
    assert "Choose password" in page.text and "Contributor" in page.text and "HR" in page.text

    client.cookies.clear()
    r = client.post("/invite/accept", data={"token": token, "accept_terms": "1", "password": PW, "password_confirm": PW},
                    follow_redirects=False)
    assert "accepted=1" in r.headers["location"]
    user = db.query(User).filter_by(email="new@acme.test").one()
    assert user.organization_id == 1 and user.role == "data_owner" and user.email_verified_at is not None
    (m,) = _memberships(db, user.id)
    assert (m.role, m.scope_type, m.scope_id) == ("contributor", "unit", hr.id)
    assert m.expires_at.date() == until + timedelta(days=1)  # access lasts through the chosen day


def test_someone_from_another_group_joins_with_their_own_password(client, db, login_as, make_user, outbox):
    o2, _ = _org2(db)
    consultant = make_user("owner", email="consultant@other.test", org_id=o2.id)
    login_as(client, make_user("owner"))
    _invite(client, email="Consultant@Other.test", role="auditor")
    token = _token(outbox)

    client.cookies.clear()
    page = client.get(f"/invite/accept?token={token}")
    assert "already have a SafeData account" in page.text and "Choose password" not in page.text
    bad = client.post("/invite/accept", data={"token": token, "accept_terms": "1", "password": "wrong-password"}, follow_redirects=False)
    assert "error=invalid" in bad.headers["location"] and _memberships(db, consultant.id) == []

    client.post("/invite/accept", data={"token": token, "accept_terms": "1", "password": PW}, follow_redirects=False)
    assert [m.role for m in _memberships(db, consultant.id)] == ["auditor"]
    db.refresh(consultant)
    assert consultant.organization_id == o2.id  # home group unchanged

    login_as(client, consultant, org_id=o2.id)
    assert client.post("/context/switch", data={"organization_id": 1}, follow_redirects=False).status_code == 303


def test_the_link_cannot_be_used_twice(client, db, login_as, make_user, outbox):
    login_as(client, make_user("owner"))
    _invite(client)
    token = _token(outbox)
    client.cookies.clear()
    client.post("/invite/accept", data={"token": token, "accept_terms": "1", "password": PW, "password_confirm": PW})
    assert "Invalid or expired" in client.get(f"/invite/accept?token={token}").text


def test_existing_members_get_roles_added_not_invited(client, db, login_as, make_user, outbox):
    member = make_user("viewer", email="member@acme.test")
    login_as(client, make_user("owner"))
    r = _invite(client, email=member.email)
    assert "already_member" in r.headers["location"] and outbox == []


def test_a_new_invitation_replaces_the_pending_one(client, db, login_as, make_user, outbox):
    login_as(client, make_user("owner"))
    _invite(client, role="viewer")
    first = _token(outbox)
    _invite(client, role="auditor")
    assert "Invalid or expired" in client.get(f"/invite/accept?token={first}").text
    live = db.query(OrganizationInvitation).filter_by(email="new@acme.test", revoked_at=None).one()
    assert live.role == "auditor"


@pytest.mark.parametrize("data,error", [
    ({"role": "root"}, "invalid_input"),
    ({"email": "not-an-email"}, "invalid_input"),
    ({"scope": "entity:99999"}, "invalid_scope"),
    ({"scope": "nonsense"}, "invalid_scope"),
    ({"role": "owner", "scope": "unit:1"}, "invalid_scope"),
    ({"until": "2001-01-01"}, "invalid_date"),
    ({"until": "tomorrow"}, "invalid_date"),
])
def test_bad_invitations_are_refused(client, db, login_as, make_user, outbox, data, error):
    login_as(client, make_user("owner"))
    r = _invite(client, **data)
    assert error in r.headers["location"]
    assert db.query(OrganizationInvitation).count() == 0


def test_another_groups_company_is_not_a_valid_scope(client, db, login_as, make_user, outbox):
    _, theirs = _org2(db)
    login_as(client, make_user("owner"))
    assert "invalid_scope" in _invite(client, scope=f"entity:{theirs.id}").headers["location"]


def test_only_an_owner_can_make_an_owner(client, db, login_as, make_user, outbox):
    login_as(client, make_user("admin"))
    assert _invite(client, role="owner").status_code == 403
    login_as(client, make_user("owner"))
    assert "invited=1" in _invite(client, role="owner").headers["location"]


def test_a_company_admin_invites_only_into_their_company(client, db, login_as, make_user, entity_id, outbox):
    ghana = Entity(organization_id=1, name="Acme Ghana", country="GH")
    db.add(ghana)
    db.commit()
    login_as(client, make_user("admin", scope_type="entity", scope_id=entity_id))
    assert _invite(client, scope="group").status_code == 403
    assert _invite(client, scope=f"entity:{ghana.id}").status_code == 403
    assert "invited=1" in _invite(client, scope=f"entity:{entity_id}").headers["location"]


def test_admin_adds_and_removes_a_role(client, db, login_as, make_user, entity_id):
    member = make_user("viewer")
    hr = _unit(db, entity_id)
    login_as(client, make_user("owner"))
    r = client.post(f"/users/{member.id}/roles", data={"role": "contributor", "scope": f"unit:{hr.id}"},
                    follow_redirects=False)
    assert r.status_code == 303
    roles = {(m.role, m.scope_type) for m in _memberships(db, member.id)}
    assert roles == {("viewer", "group"), ("contributor", "unit")}
    mid = next(m.id for m in _memberships(db, member.id) if m.role == "viewer")
    client.post(f"/users/memberships/{mid}/remove", follow_redirects=False)
    assert [m.role for m in _memberships(db, member.id)] == ["contributor"]


def test_roles_cannot_be_added_to_strangers(client, db, login_as, make_user):
    o2, _ = _org2(db)
    stranger = make_user("owner", org_id=o2.id)
    login_as(client, make_user("owner"))
    r = client.post(f"/users/{stranger.id}/roles", data={"role": "viewer", "scope": "group"}, follow_redirects=False)
    assert r.status_code == 404 and _memberships(db, stranger.id) == []


def test_the_last_owner_cannot_be_removed(client, db, login_as, make_user):
    owner = make_user("owner")
    login_as(client, owner)
    (m,) = _memberships(db, owner.id)
    r = client.post(f"/users/memberships/{m.id}/remove", follow_redirects=False)
    assert "last_owner" in r.headers["location"] and _memberships(db, owner.id)
    make_user("owner")
    client.post(f"/users/memberships/{m.id}/remove", follow_redirects=False)
    assert _memberships(db, owner.id) == []


def test_an_admin_cannot_remove_an_owner(client, db, login_as, make_user):
    owner = make_user("owner")
    make_user("owner")
    login_as(client, make_user("admin"))
    (m,) = _memberships(db, owner.id)
    assert client.post(f"/users/memberships/{m.id}/remove", follow_redirects=False).status_code == 403


def test_another_groups_membership_cannot_be_removed(client, db, login_as, make_user):
    o2, _ = _org2(db)
    theirs = make_user("owner", org_id=o2.id)
    make_user("owner", org_id=o2.id)
    login_as(client, make_user("owner"))
    (m,) = _memberships(db, theirs.id, org_id=o2.id)
    assert client.post(f"/users/memberships/{m.id}/remove", follow_redirects=False).status_code == 404


def test_deactivating_someone_signs_them_out_everywhere(client, db, login_as, make_user):
    from app.core import sessions
    target = make_user("viewer")
    sessions.create_for_test(db, target, db.get(Organization, 1))
    login_as(client, make_user("owner"))
    client.post(f"/users/{target.id}/toggle", follow_redirects=False)
    db.refresh(target)
    assert target.is_active is False
    assert db.query(UserSession).filter_by(user_id=target.id, revoked_at=None).count() == 0


def test_a_guest_is_removed_not_deactivated(client, db, login_as, make_user):
    o2, _ = _org2(db)
    guest = make_user("owner", org_id=o2.id)
    db.add(Membership(user_id=guest.id, organization_id=1, scope_type="group", scope_id=1, role="auditor"))
    db.commit()
    login_as(client, make_user("owner"))
    assert client.post(f"/users/{guest.id}/toggle", follow_redirects=False).status_code == 404
    db.refresh(guest)
    assert guest.is_active is True


def test_an_admin_cannot_deactivate_an_owner(client, db, login_as, make_user):
    owner = make_user("owner")
    login_as(client, make_user("admin"))
    assert client.post(f"/users/{owner.id}/toggle", follow_redirects=False).status_code == 403


def test_team_page_shows_guests_scoped_roles_and_pending_invitations(client, db, login_as, make_user, entity_id,
                                                                      outbox):
    o2, _ = _org2(db)
    guest = make_user("owner", email="guest@other.test", org_id=o2.id)
    hr = _unit(db, entity_id, name="Human Resources")
    db.add(Membership(user_id=guest.id, organization_id=1, scope_type="unit", scope_id=hr.id, role="auditor",
                      expires_at=utcnow() + timedelta(days=10)))
    db.commit()
    login_as(client, make_user("owner"))
    _invite(client, email="pending@acme.test")
    page = client.get("/users").text
    assert "guest@other.test" in page and "Auditor" in page and "Human Resources" in page
    assert "until" in page and "pending@acme.test" in page


def test_admin_user_creation_with_a_password_is_gone(client, db, login_as, make_user):
    login_as(client, make_user("owner"))
    r = client.post("/users/create", data={"name": "X Y", "email": "x@t.local", "password": PW, "role": "dpo"},
                    follow_redirects=False)
    assert r.status_code in (404, 405)
    assert db.query(User).filter_by(email="x@t.local").count() == 0


def test_the_group_switcher_lists_every_group(client, db, login_as, make_user):
    o2, _ = _org2(db)
    me = make_user("owner")
    login_as(client, me)
    assert 'action="/context/switch"' not in client.get("/dashboard").text
    db.add(Membership(user_id=me.id, organization_id=o2.id, scope_type="group", scope_id=o2.id, role="auditor"))
    db.commit()
    page = client.get("/dashboard").text
    assert 'action="/context/switch"' in page and "Other Group" in page


def test_a_new_person_accepts_the_terms_to_join(client, db, login_as, make_user, outbox):
    from app.core.legal import LEGAL_VERSION
    login_as(client, make_user("owner"))
    _invite(client)
    token = _token(outbox)
    client.cookies.clear()
    page = client.get(f"/invite/accept?token={token}").text
    assert 'name="accept_terms"' in page and "/legal/terms" in page and "/legal/privacy" in page
    r = client.post("/invite/accept", data={"token": token, "password": PW, "password_confirm": PW},
                    follow_redirects=False)
    assert r.headers["location"].endswith("&error=terms")
    assert db.query(User).filter_by(email="new@acme.test").count() == 0
    client.post("/invite/accept", data={"token": token, "accept_terms": "1", "password": PW, "password_confirm": PW},
                follow_redirects=False)
    user = db.query(User).filter_by(email="new@acme.test").one()
    assert user.terms_version == LEGAL_VERSION and user.terms_accepted_at is not None


def test_someone_already_on_safedata_accepts_the_current_terms_when_joining(client, db, login_as, make_user,
                                                                          outbox):
    from app.core.legal import LEGAL_VERSION
    o2, _ = _org2(db)
    consultant = make_user("owner", email="consultant@other.test", org_id=o2.id)
    consultant.terms_version = "2025-01-01"
    db.commit()
    login_as(client, make_user("owner"))
    _invite(client, email="consultant@other.test", role="auditor")
    token = _token(outbox)
    client.cookies.clear()
    client.post("/invite/accept", data={"token": token, "accept_terms": "1", "password": PW}, follow_redirects=False)
    db.refresh(consultant)
    assert consultant.terms_version == LEGAL_VERSION
