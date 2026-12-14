"""Security audit 2026-12-04: two-factor sign-in.

Every user sets up two-factor sign-in from their profile. Owners and Administrators, at any
scope, must have it: until they do, every page sends them to the set-up screen. Signing in
through Microsoft or Google leaves the second factor to that provider. Turning 2FA off needs a
current code, and is refused to anyone whose role requires it."""
import re

import pytest

from app.auth import encrypt_totp_secret
from app.core import sessions
from app.helpers import totp_code, totp_generate_secret
from app.models import Organization, User


@pytest.fixture
def enforced(monkeypatch):
    monkeypatch.setenv("SAFEDATA_REQUIRE_ADMIN_2FA", "1")


def _secret(page: str) -> str:
    return re.search(r'id="setup-secret"[^>]*>([A-Z2-7]+)<', page).group(1)


def _enable(client, code=None):
    secret = _secret(client.get("/profile/2fa").text)
    return secret, client.post("/profile/2fa/enable", data={"code": code or totp_code(secret)},
                               follow_redirects=False)


def _with_2fa(db, user):
    secret = totp_generate_secret()
    user.twofa_enabled, user.twofa_secret = True, encrypt_totp_secret(secret)
    db.commit()
    return secret


# ── set-up from the profile, for everyone ──

@pytest.mark.parametrize("role,scope", [("viewer", "group"), ("contributor", "entity"), ("admin", "entity")])
def test_anyone_sets_up_2fa_from_their_profile(client, db, login_as, make_user, entity_id, role, scope):
    user = make_user(role, scope_type=scope, scope_id=entity_id if scope == "entity" else None)
    login_as(client, user)
    assert 'href="/profile/2fa"' in client.get("/profile").text
    _, r = _enable(client)
    assert r.status_code == 303
    db.refresh(user)
    assert user.twofa_enabled is True and user.twofa_secret
    page = client.get(r.headers["location"]).text
    assert len(re.findall(r"[0-9A-F]{5}-[0-9A-F]{5}", page)) == 8  # recovery codes, shown once
    assert not re.findall(r"[0-9A-F]{5}-[0-9A-F]{5}", client.get("/profile/2fa").text)


def test_a_wrong_code_does_not_turn_it_on(client, db, login_as, make_user):
    user = make_user("viewer")
    login_as(client, user)
    _, r = _enable(client, code="000000")
    assert "error=code" in r.headers["location"]
    db.refresh(user)
    assert user.twofa_enabled is False


def test_old_settings_link_goes_to_the_profile(client, login_as, make_user):
    login_as(client, make_user("owner"))
    r = client.get("/settings?tab=twofa", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/profile/2fa"


# ── Owners and Administrators must have it ──

@pytest.mark.parametrize("role,scope", [("owner", "group"), ("admin", "group"), ("admin", "entity")])
def test_owners_and_admins_without_2fa_are_sent_to_set_it_up(client, db, enforced, login_as, make_user,
                                                             entity_id, role, scope):
    login_as(client, make_user(role, scope_type=scope, scope_id=entity_id if scope == "entity" else None))
    r = client.get("/dashboard", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/profile/2fa?required=1"
    assert client.get("/profile/2fa?required=1").status_code == 200
    _enable(client)
    assert client.get("/dashboard", follow_redirects=False).status_code == 200


@pytest.mark.parametrize("role", ["privacy_officer", "auditor", "viewer", "contributor", "data_owner"])
def test_other_roles_are_not_forced(client, enforced, login_as, make_user, role):
    login_as(client, make_user(role))
    assert client.get("/dashboard", follow_redirects=False).status_code == 200


@pytest.mark.parametrize("method", ["sso:microsoft", "sso:google"])
def test_sso_sign_in_still_needs_safedata_two_factor(client, db, enforced, make_user, method):
    """Decision 2026-12-14: an Owner or Administrator signing in through Microsoft or Google
    also sets up SafeData's own two-factor sign-in."""
    owner = make_user("owner")
    client.cookies.set(sessions.AUTH_COOKIE, sessions.create_for_test(
        db, owner, db.get(Organization, 1), extra={"auth_method": method}))
    r = client.get("/dashboard", follow_redirects=False)
    assert r.status_code in (302, 303, 307)
    assert r.headers["location"].startswith("/profile/2fa")


def test_the_rule_can_be_switched_off_for_a_deployment(client, monkeypatch, login_as, make_user):
    monkeypatch.setenv("SAFEDATA_REQUIRE_ADMIN_2FA", "0")
    login_as(client, make_user("owner"))
    assert client.get("/dashboard", follow_redirects=False).status_code == 200


# ── turning it off ──

def test_turning_it_off_needs_a_current_code(client, db, login_as, make_user):
    user = make_user("viewer")
    secret = _with_2fa(db, user)
    login_as(client, user)
    r = client.post("/profile/2fa/disable", data={"code": "000000"}, follow_redirects=False)
    assert "error=code" in r.headers["location"]
    db.refresh(user)
    assert user.twofa_enabled is True
    client.post("/profile/2fa/disable", data={"code": totp_code(secret)}, follow_redirects=False)
    db.refresh(user)
    assert user.twofa_enabled is False and user.twofa_secret is None and user.twofa_recovery is None


def test_owners_cannot_turn_it_off_while_it_is_required(client, db, enforced, login_as, make_user):
    owner = make_user("owner")
    secret = _with_2fa(db, owner)
    login_as(client, owner)
    r = client.post("/profile/2fa/disable", data={"code": totp_code(secret)}, follow_redirects=False)
    assert "error=required" in r.headers["location"]
    assert db.get(User, owner.id).twofa_enabled is True
