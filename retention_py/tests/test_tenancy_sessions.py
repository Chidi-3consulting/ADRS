"""Phase 1B task 3: signed-in state lives on the server. The cookie carries only a random
token, sign-out really ends the session, and who you are (roles, status) is re-read from the
database on every request."""
from datetime import timedelta

from app.auth import hash_password
from app.core import sessions
from app.core.clock import utcnow
from app.models import Membership, Organization, User, UserSession

PW = "Xyq9$mNpL2!k"


def _user(db, email="s@test.local", role="owner"):
    u = User(organization_id=1, name="S", email=email, password_hash=hash_password(PW),
             role="admin", is_active=True, email_verified_at=utcnow())
    db.add(u)
    db.commit()
    db.add(Membership(user_id=u.id, organization_id=1, scope_type="group", scope_id=1, role=role))
    db.commit()
    return u


def _login(client, email="s@test.local"):
    return client.post("/login", data={"email": email, "password": PW}, follow_redirects=False)


def test_login_creates_server_session_and_opaque_cookie(client, db):
    _user(db)
    assert _login(client).status_code == 303
    token = client.cookies.get("SafeData_session")
    assert token and "." not in token  # a random token, not a signed payload
    row = db.query(UserSession).one()
    assert row.user_id and row.revoked_at is None


def test_logout_revokes_the_session(client, db):
    _user(db)
    _login(client)
    old = client.cookies.get("SafeData_session")
    client.get("/logout")
    db.expire_all()
    assert db.query(UserSession).one().revoked_at is not None
    client.cookies.set("SafeData_session", old)  # a copied cookie is now worthless
    assert client.get("/dashboard", follow_redirects=False).headers["location"].startswith("/login")


def test_signed_in_user_reaches_dashboard(client, db, login_as):
    login_as(client, _user(db))
    assert client.get("/dashboard", follow_redirects=False).status_code == 200


def test_deactivated_user_session_rejected(client, db, login_as):
    u = _user(db)
    login_as(client, u)
    u.is_active = False
    db.commit()
    assert client.get("/dashboard", follow_redirects=False).headers["location"].startswith("/login")


def test_user_without_membership_is_signed_out(client, db, login_as):
    u = _user(db)
    login_as(client, u)
    db.query(Membership).filter_by(user_id=u.id).delete()
    db.commit()
    assert client.get("/dashboard", follow_redirects=False).headers["location"].startswith("/login")


def test_idle_timeout(client, db, login_as):
    login_as(client, _user(db))
    row = db.query(UserSession).one()
    row.last_seen_at = utcnow() - timedelta(seconds=1801)
    db.commit()
    r = client.get("/dashboard", follow_redirects=False)
    assert r.headers["location"] == "/login?expired=1"


def test_absolute_timeout(client, db, login_as):
    login_as(client, _user(db))
    row = db.query(UserSession).one()
    row.created_at = utcnow() - timedelta(hours=9)
    db.commit()
    assert client.get("/dashboard", follow_redirects=False).headers["location"] == "/login?expired=1"


def test_password_change_elsewhere_ends_the_session(client, db, login_as):
    u = _user(db)
    login_as(client, u)
    u.password_hash = hash_password("An0ther!Secret#7")
    db.commit()
    assert client.get("/dashboard", follow_redirects=False).headers["location"].startswith("/login")


def test_revoke_all_signs_out_other_devices(db):
    u = _user(db)
    for i in range(3):
        db.add(UserSession(id=f"{i:064d}", user_id=u.id, organization_id=1, data={},
                           created_at=utcnow(), last_seen_at=utcnow()))
    db.commit()
    assert sessions.revoke_all(db, u.id, except_sid=f"{0:064d}") == 2


def test_profile_can_sign_out_other_devices(client, db, login_as):
    u = _user(db)
    db.add(UserSession(id="f" * 64, user_id=u.id, organization_id=1, data={},
                       created_at=utcnow(), last_seen_at=utcnow()))
    db.commit()
    login_as(client, u)
    r = client.post("/profile/sessions/revoke-others", follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.get(UserSession, "f" * 64).revoked_at is not None
    assert client.get("/dashboard", follow_redirects=False).status_code == 200


def test_session_lookup_failure_fails_closed(client, db, login_as, monkeypatch):
    login_as(client, _user(db))

    def broken(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(sessions, "_lookup", broken)
    r = client.get("/dashboard", follow_redirects=False)
    assert r.headers["location"].startswith("/login")


def test_role_change_reflected_in_claims_immediately(db):
    u = _user(db)
    m = db.query(Membership).filter_by(user_id=u.id).one()
    m.role = "viewer"
    db.commit()
    claims = sessions.claims_for(db, u, db.get(Organization, 1))
    assert claims["roles"] == ["viewer"] and claims["role"] == "data_owner"


def test_two_factor_sign_in_still_works(client, db):
    from app.auth import encrypt_totp_secret
    from app.helpers import totp_code, totp_generate_secret
    u = _user(db)
    secret = totp_generate_secret()
    u.twofa_enabled, u.twofa_secret = True, encrypt_totp_secret(secret)
    db.commit()
    r = _login(client)
    assert r.headers["location"] == "/login/2fa"
    r = client.post("/login/2fa", data={"code": totp_code(secret)}, follow_redirects=False)
    assert r.headers["location"] == "/dashboard"
    assert client.get("/dashboard", follow_redirects=False).status_code == 200
