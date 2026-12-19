"""Security audit 2026-12-04: sign-up cannot be used by bots to create workspaces or send mail.

At most REGISTER_PER_IP_PER_HOUR sign-ups from one address an hour and REGISTER_PER_DOMAIN_PER_DAY
for one company domain a day, so the limit holds even when the address cannot be trusted.
The verification email can be resent a few times an hour, not without end. The visitor's
address comes from the proxy only when the deployment says how many proxies it trusts."""
from datetime import timedelta

import pytest
from starlette.requests import Request

from app.core.clock import utcnow
from app.core.net import client_ip
from app.models import AuditLog, Organization, User

PW = "Xyq9$mNpL2!k"


def _register(client, n, domain=None, ip=None):
    domain = domain or f"firm{n}.test"
    headers = {"X-Forwarded-For": ip} if ip else {}
    client.cookies.clear()
    return client.post("/register", headers=headers, follow_redirects=False, data={
        "org_name": f"Firm {n}", "domain": domain, "user_name": "Ada Obi", "email": f"ada{n}@{domain}",
        "password": PW, "password_confirm": PW, "country": "NG", "accept_terms": "1"})


def _orgs(db):
    return db.query(Organization).count()


def test_one_address_gets_a_few_sign_ups_an_hour(client, db):
    for n in range(5):
        assert _register(client, n).status_code == 303
    before = _orgs(db)
    r = _register(client, 99)
    assert r.status_code == 429 and "Too many sign-ups" in r.text
    assert _orgs(db) == before and db.query(User).filter_by(email="ada99@firm99.test").count() == 0


def test_the_hour_passes(client, db):
    for n in range(5):
        _register(client, n)
    db.query(AuditLog).filter_by(action="user_registered").update(
        {AuditLog.created_at: utcnow() - timedelta(minutes=61)})
    db.commit()
    assert _register(client, 99).status_code == 303


def test_failed_attempts_do_not_use_up_the_limit(client, db):
    for n in range(8):
        client.post("/register", data={"org_name": "X", "domain": "bad domain", "user_name": "X",
                                       "email": "x@x.test", "password": PW, "password_confirm": PW,
                                       "country": "NG", "accept_terms": "1"})
    assert _register(client, 1).status_code == 303


def test_one_domain_gets_a_few_sign_ups_a_day_from_any_address(client, db, monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    for n in range(3):
        assert _register(client, n, domain="target.test", ip=f"198.51.100.{n}").status_code == 303
    r = _register(client, 9, domain="target.test", ip="198.51.100.9")
    assert r.status_code == 429
    assert db.query(User).filter_by(email="ada9@target.test").count() == 0


def test_the_verification_email_is_resent_a_few_times_an_hour(client, db, monkeypatch):
    sent = []
    monkeypatch.setattr("app.helpers.send_system_email", lambda db, to, subject, html: sent.append(to) or True)
    _register(client, 1)
    sent.clear()
    for _ in range(6):
        assert client.post("/verify_email/resend", follow_redirects=False).status_code == 303
    assert len(sent) == 2  # 3 links an hour, counting the one sent at sign-up


# ── the visitor's address ──

def _request(peer, forwarded=None):
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    return Request({"type": "http", "client": (peer, 1234), "headers": headers})


def test_without_trusted_proxies_the_header_is_ignored(monkeypatch):
    monkeypatch.delenv("TRUSTED_PROXY_HOPS", raising=False)
    assert client_ip(_request("10.0.0.5", "203.0.113.7")) == "10.0.0.5"


@pytest.mark.parametrize("hops,forwarded,expected", [
    ("1", "203.0.113.7", "203.0.113.7"),
    ("1", "6.6.6.6, 203.0.113.7", "203.0.113.7"),  # a value the visitor typed is not believed
    ("2", "6.6.6.6, 203.0.113.7, 172.16.0.1", "203.0.113.7"),
    ("2", "203.0.113.7", "203.0.113.7"),  # fewer entries than hops: the leftmost there is
])
def test_trusted_proxies_name_the_visitor(monkeypatch, hops, forwarded, expected):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", hops)
    assert client_ip(_request("10.0.0.5", forwarded)) == expected


def test_a_bad_header_falls_back_to_the_peer(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    assert client_ip(_request("10.0.0.5", "not-an-ip")) == "10.0.0.5"


# ── platform staff can see what the server sees, to set TRUSTED_PROXY_HOPS ──

def test_platform_staff_see_how_their_address_arrives(client, db, login_as, make_user, monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    staff = make_user("owner", email="ops@3consult-ng.com")
    staff.platform_role, staff.twofa_enabled = "platform_owner", True
    db.commit()
    login_as(client, staff)
    body = client.get("/platform/network-check", headers={"X-Forwarded-For": "6.6.6.6, 203.0.113.7"}).json()
    assert body == {"peer": "testclient", "x_forwarded_for": "6.6.6.6, 203.0.113.7",
                    "trusted_proxy_hops": 1, "client_ip": "203.0.113.7"}


def test_customers_cannot_see_the_network_check(client, login_as, make_user):
    login_as(client, make_user("owner"))
    assert client.get("/platform/network-check", follow_redirects=False).status_code == 403
