"""Single sign-on, part 2: signing in, accepting an invitation and connecting an account.

Invite first: SSO never creates an account on its own. It signs in someone who already has
one (or accepts the invitation addressed to them), and links the provider's identity to the
account so later sign-ins do not depend on the email address."""
import re
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest

from app.core import oidc
from app.core.legal import LEGAL_VERSION
from app.core.clock import utcnow
from app.models import AuditLog, Membership, Organization, OrganizationInvitation, Unit, User, UserIdentity

TID = "72f988bf-86f1-41af-91ab-2d7cd011db47"


@pytest.fixture
def idp(monkeypatch):
    for name in ("MICROSOFT", "GOOGLE"):
        monkeypatch.setenv(f"SSO_{name}_CLIENT_ID", f"{name.lower()}-client")
        monkeypatch.setenv(f"SSO_{name}_CLIENT_SECRET", f"{name.lower()}-secret")
    calls = {}

    def fake_complete(p, code, verifier, redirect_uri, nonce):
        calls.update(provider=p.name, code=code, verifier=verifier, redirect_uri=redirect_uri, nonce=nonce)
        if isinstance(calls.get("identity"), Exception):
            raise calls["identity"]
        return calls["identity"]
    monkeypatch.setattr(oidc, "complete", fake_complete)
    return calls


def google(email, trusted=True, sub="g-1"):
    return oidc.Identity("google", sub, email, trusted, None, "Ada Obi")


def microsoft(email, trusted=False, oid="o-1", tid=TID):
    return oidc.Identity("microsoft", f"{tid}:{oid}", email, trusted, tid, "Ada Obi")


def _sso(client, idp, identity, provider="google", **params):
    if params.get("purpose") == "invite":
        params.setdefault("terms", LEGAL_VERSION)  # accepted on the invitation page first
    start = client.get(f"/sso/{provider}/start", params=params, follow_redirects=False)
    assert start.status_code == 303, start.text
    q = {k: v[0] for k, v in parse_qs(urlparse(start.headers["location"]).query).items()}
    idp["identity"] = identity
    r = client.get(f"/sso/{provider}/callback", params={"code": "the-code", "state": q["state"]},
                   follow_redirects=False)
    assert idp.get("verifier") is None or oidc.code_challenge(idp["verifier"]) == q["code_challenge"]
    assert idp.get("nonce") is None or idp["nonce"] == q["nonce"]
    return r, q


def _signed_in(client):
    return client.get("/dashboard", follow_redirects=False).status_code == 200


def _identities(db, user_id):
    return db.query(UserIdentity).filter_by(user_id=user_id).all()


# ── signing in ──

def test_providers_that_are_not_configured_are_not_offered(client, db):
    assert client.get("/sso/google/start", follow_redirects=False).status_code == 404
    assert "Sign in with Google" not in client.get("/login").text


def test_login_page_offers_configured_providers(client, idp):
    page = client.get("/login").text
    assert "Sign in with Microsoft" in page and "Sign in with Google" in page


def test_first_sign_in_links_a_verified_address(client, db, idp, make_user):
    user = make_user("viewer", email="ada@acme.test")
    r, q = _sso(client, idp, google("ada@acme.test"))
    assert r.status_code == 303 and r.headers["location"] == "/dashboard"
    assert idp["redirect_uri"].endswith("/sso/google/callback") and idp["code"] == "the-code"
    assert _signed_in(client)
    (ident,) = _identities(db, user.id)
    assert (ident.provider, ident.subject) == ("google", "g-1")
    log = db.query(AuditLog).filter_by(action="login_success", entity_id=user.id).one()
    assert log.details["method"] == "sso:google"


def test_a_linked_identity_signs_in_whatever_the_email_says(client, db, idp, make_user):
    user = make_user("viewer", email="ada@acme.test")
    db.add(UserIdentity(user_id=user.id, provider="google", subject="g-1", email="ada@acme.test"))
    db.commit()
    r, _ = _sso(client, idp, google("ada.obi@new-name.test", trusted=False))
    assert r.headers["location"] == "/dashboard" and _signed_in(client)


def test_nobody_gets_an_account_without_an_invitation(client, db, idp):
    r, _ = _sso(client, idp, google("stranger@acme.test"))
    assert r.status_code == 200 and "invit" in r.text
    assert db.query(User).filter_by(email="stranger@acme.test").count() == 0
    assert not _signed_in(client)


def test_an_unverified_microsoft_email_is_not_enough(client, db, idp, make_user):
    user = make_user("viewer", email="ada@acme.test")
    r, _ = _sso(client, idp, microsoft("ada@acme.test"), provider="microsoft")
    assert r.status_code == 200 and "profile" in r.text and not _signed_in(client)
    assert _identities(db, user.id) == []


def test_a_registered_entra_tenant_vouches_for_its_users(client, db, idp, make_user):
    user = make_user("viewer", email="ada@acme.test")
    db.get(Organization, 1).entra_tenant_ids = [TID]
    db.commit()
    r, _ = _sso(client, idp, microsoft("ada@acme.test"), provider="microsoft")
    assert r.headers["location"] == "/dashboard" and _signed_in(client)
    assert [i.tenant_id for i in _identities(db, user.id)] == [TID]


def test_another_tenant_is_not_vouched_for(client, db, idp, make_user):
    make_user("viewer", email="ada@acme.test")
    db.get(Organization, 1).entra_tenant_ids = ["11111111-1111-1111-1111-111111111111"]
    db.commit()
    r, _ = _sso(client, idp, microsoft("ada@acme.test"), provider="microsoft")
    assert not _signed_in(client)


def test_microsoft_verified_domain_owner_is_enough(client, db, idp, make_user):
    make_user("viewer", email="ada@acme.test")
    r, _ = _sso(client, idp, microsoft("ada@acme.test", trusted=True), provider="microsoft")
    assert _signed_in(client)


def test_the_state_must_match(client, db, idp, make_user):
    make_user("viewer", email="ada@acme.test")
    client.get("/sso/google/start", follow_redirects=False)
    idp["identity"] = google("ada@acme.test")
    r = client.get("/sso/google/callback", params={"code": "c", "state": "forged"}, follow_redirects=False)
    assert r.status_code == 400 and not _signed_in(client)


def test_a_callback_cannot_be_replayed(client, db, idp, make_user):
    make_user("viewer", email="ada@acme.test")
    _, q = _sso(client, idp, google("ada@acme.test"))
    client.cookies.clear()
    r = client.get("/sso/google/callback", params={"code": "c", "state": q["state"]}, follow_redirects=False)
    assert r.status_code == 400


def test_the_state_is_tied_to_the_provider(client, db, idp, make_user):
    make_user("viewer", email="ada@acme.test")
    start = client.get("/sso/google/start", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    idp["identity"] = microsoft("ada@acme.test", trusted=True)
    r = client.get("/sso/microsoft/callback", params={"code": "c", "state": state}, follow_redirects=False)
    assert r.status_code == 400


def test_a_refusal_at_the_provider_is_explained(client, idp):
    client.get("/sso/google/start", follow_redirects=False)
    r = client.get("/sso/google/callback", params={"error": "access_denied", "state": "x"}, follow_redirects=False)
    assert r.status_code == 200 and "cancelled" in r.text


def test_a_failed_token_check_is_explained(client, idp, make_user):
    make_user("viewer", email="ada@acme.test")
    r, _ = _sso(client, idp, oidc.OIDCError("google: nonce mismatch"))
    assert r.status_code == 200 and "could not be completed" in r.text and "nonce mismatch" not in r.text


def test_a_disabled_account_cannot_sign_in(client, db, idp, make_user):
    user = make_user("viewer", email="ada@acme.test")
    user.is_active = False
    db.commit()
    _sso(client, idp, google("ada@acme.test"))
    assert not _signed_in(client)


def test_two_factor_is_still_asked_for(client, db, idp, make_user):
    user = make_user("viewer", email="ada@acme.test")
    user.twofa_enabled = True
    db.commit()
    r, _ = _sso(client, idp, google("ada@acme.test"))
    assert r.headers["location"] == "/login/2fa" and not _signed_in(client)


# ── invitations ──

@pytest.fixture
def outbox(monkeypatch):
    from app.routes import team
    sent = []
    monkeypatch.setattr(team, "send_system_email", lambda db, to, subject, html: sent.append(html) or True)
    return sent


def _invite(client, db, login_as, make_user, outbox, email="new@acme.test", scope="group"):
    login_as(client, make_user("owner"))
    client.post("/users/invite", data={"email": email, "name": "New Person", "role": "contributor", "scope": scope})
    client.cookies.clear()
    return re.search(r"token=([0-9a-f]+)", outbox[-1]).group(1)


def test_an_invitation_can_be_accepted_with_google(client, db, idp, login_as, make_user, outbox, entity_id):
    hr = Unit(organization_id=1, entity_id=entity_id, name="HR")
    db.add(hr)
    db.commit()
    token = _invite(client, db, login_as, make_user, outbox, scope=f"unit:{hr.id}")
    assert "Accept with Google" in client.get(f"/invite/accept?token={token}").text
    r, q = _sso(client, idp, google("New@Acme.test"), purpose="invite", token=token)
    assert q["login_hint"] == "new@acme.test"
    assert r.headers["location"] == "/dashboard" and _signed_in(client)
    user = db.query(User).filter_by(email="new@acme.test").one()
    assert user.email_verified_at is not None and user.name == "New Person"
    m = db.query(Membership).filter_by(user_id=user.id).execution_options(skip_tenant_filter=True).one()
    assert (m.role, m.scope_type, m.scope_id) == ("contributor", "unit", hr.id)
    assert [i.provider for i in _identities(db, user.id)] == ["google"]
    assert db.query(OrganizationInvitation).filter_by(email="new@acme.test").one().accepted_at is not None
    assert user.terms_version == LEGAL_VERSION and user.terms_accepted_at is not None


def test_joining_with_sso_starts_from_the_terms_on_the_invitation_page(client, db, idp, login_as, make_user,
                                                                       outbox):
    token = _invite(client, db, login_as, make_user, outbox)
    unticked = client.post("/invite/accept", data={"token": token, "sso": "google"}, follow_redirects=False)
    assert unticked.headers["location"].endswith("&error=terms")
    ticked = client.post("/invite/accept", data={"token": token, "sso": "google", "accept_terms": "1"},
                         follow_redirects=False)
    assert ticked.headers["location"].startswith("/sso/google/start?purpose=invite")
    assert f"terms={LEGAL_VERSION}" in ticked.headers["location"]
    # a hand-made link without the terms goes back to the invitation page, not to Google
    skipped = client.get("/sso/google/start", params={"purpose": "invite", "token": token}, follow_redirects=False)
    assert skipped.headers["location"].startswith("/invite/accept?") and "error=terms" in skipped.headers["location"]
    assert db.query(User).filter_by(email="new@acme.test").count() == 0


def test_the_invitation_must_be_for_the_signed_in_address(client, db, idp, login_as, make_user, outbox):
    token = _invite(client, db, login_as, make_user, outbox)
    r, _ = _sso(client, idp, google("someone.else@acme.test"), purpose="invite", token=token)
    assert r.status_code == 200 and "someone.else@acme.test" in r.text
    assert db.query(User).filter_by(email="new@acme.test").count() == 0


def test_an_invitation_needs_a_vouched_address(client, db, idp, login_as, make_user, outbox):
    token = _invite(client, db, login_as, make_user, outbox)
    _sso(client, idp, microsoft("new@acme.test"), provider="microsoft", purpose="invite", token=token)
    assert db.query(User).filter_by(email="new@acme.test").count() == 0
    db.get(Organization, 1).entra_tenant_ids = [TID]
    db.commit()
    _sso(client, idp, microsoft("new@acme.test"), provider="microsoft", purpose="invite", token=token)
    assert db.query(User).filter_by(email="new@acme.test").count() == 1


def test_an_existing_account_accepts_with_sso(client, db, idp, login_as, make_user, outbox):
    o2 = Organization(name="Other", slug="other", primary_domain="other.test", country="GB", tier="core",
                      status="active")
    db.add(o2)
    db.commit()
    guest = make_user("owner", email="guest@other.test", org_id=o2.id)
    token = _invite(client, db, login_as, make_user, outbox, email="guest@other.test")
    r, _ = _sso(client, idp, google("guest@other.test"), purpose="invite", token=token)
    assert r.headers["location"] == "/dashboard"
    roles = db.query(Membership).filter_by(user_id=guest.id, organization_id=1) \
        .execution_options(skip_tenant_filter=True).all()
    assert [m.role for m in roles] == ["contributor"]


def test_a_used_invitation_cannot_be_used_with_sso(client, db, idp, login_as, make_user, outbox):
    token = _invite(client, db, login_as, make_user, outbox)
    db.query(OrganizationInvitation).update({"accepted_at": utcnow()})
    db.commit()
    assert client.get("/sso/google/start", params={"purpose": "invite", "token": token, "terms": LEGAL_VERSION},
                      follow_redirects=False).status_code == 400


# ── connecting an account from the profile ──

def test_connect_microsoft_from_the_profile(client, db, idp, login_as, make_user):
    user = make_user("viewer", email="ada@acme.test")
    login_as(client, user)
    assert "Connect Microsoft" in client.get("/profile").text
    r, _ = _sso(client, idp, microsoft("a.obi@contoso.test"), provider="microsoft", purpose="link")
    assert r.headers["location"].startswith("/profile")
    assert [i.provider for i in _identities(db, user.id)] == ["microsoft"]
    assert "a.obi@contoso.test" in client.get("/profile").text


def test_connecting_needs_a_signed_in_person(client, idp):
    r = client.get("/sso/google/start", params={"purpose": "link"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_an_identity_belongs_to_one_person(client, db, idp, login_as, make_user):
    first = make_user("viewer", email="first@acme.test")
    db.add(UserIdentity(user_id=first.id, provider="google", subject="g-1", email="first@acme.test"))
    db.commit()
    second = make_user("viewer", email="second@acme.test")
    login_as(client, second)
    r, _ = _sso(client, idp, google("first@acme.test"), purpose="link")
    assert "already" in r.headers["location"] or r.status_code == 200
    assert _identities(db, second.id) == []


def test_disconnect_an_identity(client, db, login_as, make_user):
    me, other = make_user("viewer"), make_user("viewer")
    mine = UserIdentity(user_id=me.id, provider="google", subject="g-me", email="me@x.test")
    theirs = UserIdentity(user_id=other.id, provider="google", subject="g-them", email="them@x.test")
    db.add_all([mine, theirs])
    db.commit()
    login_as(client, me)
    assert client.post(f"/profile/identities/{theirs.id}/remove", follow_redirects=False).status_code == 404
    client.post(f"/profile/identities/{mine.id}/remove", follow_redirects=False)
    assert _identities(db, me.id) == [] and len(_identities(db, other.id)) == 1


def test_connecting_finishes_only_in_the_session_that_started_it(client, db, idp, login_as, make_user):
    alice, mallory = make_user("viewer"), make_user("viewer")
    login_as(client, alice)
    start = client.get("/sso/google/start", params={"purpose": "link"}, follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    login_as(client, mallory)  # another session in the same browser before the callback
    idp["identity"] = google("alice@x.test", trusted=False)
    r = client.get("/sso/google/callback", params={"code": "c", "state": state}, follow_redirects=False)
    assert r.headers["location"] == "/login"
    assert _identities(db, mallory.id) == [] and _identities(db, alice.id) == []
