"""Phase 1B task 7: a verified domain belongs to one group; pending claims never block
anyone; sign-up makes an Owner and requires the email to be confirmed."""
import pytest

from app.domain.org import domains
from app.domain.org.structure import create_default_entity
from app.models import EntityDomain, Membership, Notification, Organization, User

PW = "Xyq9$mNpL2!k"


class FakeResolver:
    def __init__(self, records):
        self.records = records

    def resolve(self, name, rtype):
        assert rtype == "TXT"
        if name not in self.records:
            raise LookupError("NXDOMAIN")
        return [type("R", (), {"strings": [r.encode()]})() for r in self.records[name]]


def _org2(db, slug="o2"):
    o = Organization(name=slug.upper(), slug=slug, primary_domain=f"{slug}.test", country="GB", tier="core",
                     status="active")
    db.add(o)
    db.commit()
    return o, create_default_entity(db, o)


def _register(client, domain="acme-new.ng", email=None, org="Acme"):
    return client.post("/register", data={
        "org_name": org, "domain": domain, "user_name": "Ada Obi", "email": email or f"ada@{domain}",
        "password": PW, "password_confirm": PW, "country": "NG", "accept_terms": "1"}, follow_redirects=False)


@pytest.mark.parametrize("raw,clean", [(" HTTPS://www.Acme.co.uk/ ", "acme.co.uk"), ("acme.ng", "acme.ng"),
                                       ("http://Sub.Acme.com/path", "sub.acme.com")])
def test_normalise(raw, clean):
    assert domains.normalise(raw) == clean


def test_dns_verification(db, entity_id):
    row, token = domains.claim(db, 1, entity_id, "acme.ng")
    assert row.status == "pending" and row.token_hash and token not in row.token_hash
    ok = domains.verify_dns(db, row, resolver=FakeResolver({"acme.ng": [domains.dns_txt_value(token)]}))
    assert ok and row.status == "verified" and row.method == "dns" and row.token_hash is None


def test_dns_verification_wrong_or_missing_record(db, entity_id):
    row, _ = domains.claim(db, 1, entity_id, "acme.ng")
    assert not domains.verify_dns(db, row, resolver=FakeResolver({"acme.ng": ["safedata-verify=nope"]}))
    assert not domains.verify_dns(db, row, resolver=FakeResolver({}))
    assert row.status == "pending"


def test_claiming_again_replaces_the_token(db, entity_id):
    row, first = domains.claim(db, 1, entity_id, "acme.ng")
    again, second = domains.claim(db, 1, entity_id, "acme.ng")
    assert again.id == row.id and first != second
    assert not domains.verify_dns(db, again, resolver=FakeResolver({"acme.ng": [domains.dns_txt_value(first)]}))


def test_a_verified_domain_cannot_be_claimed_by_another_group(db, entity_id):
    o2, e2 = _org2(db)
    mine, token = domains.claim(db, 1, entity_id, "taken.com")
    domains.verify_dns(db, mine, resolver=FakeResolver({"taken.com": [domains.dns_txt_value(token)]}))
    with pytest.raises(domains.DomainTaken):
        domains.claim(db, o2.id, e2.id, "taken.com")


def test_verification_releases_competing_claims_and_tells_them(db, entity_id, make_user):
    o2, e2 = _org2(db)
    make_user("admin", email="boss@o2.test", org_id=o2.id)
    mine, t1 = domains.claim(db, 1, entity_id, "contested.com")
    theirs, _ = domains.claim(db, o2.id, e2.id, "contested.com")
    domains.verify_dns(db, mine, resolver=FakeResolver({"contested.com": [domains.dns_txt_value(t1)]}))
    db.expire_all()
    assert db.get(EntityDomain, theirs.id) is None
    assert db.query(Notification).filter_by(organization_id=o2.id, type="domain_claim_released").count() == 1


def test_email_challenge_verifies(db, entity_id, monkeypatch):
    sent = []
    monkeypatch.setattr("app.helpers.send_system_email", lambda db_, to, subject, html: sent.append(to))
    row, _ = domains.claim(db, 1, entity_id, "acme.ng")
    token = domains.send_email_challenge(db, row, "postmaster")
    assert sent == ["postmaster@acme.ng"]
    assert domains.verify_email_token(db, token).id == row.id
    assert row.status == "verified" and row.method == "email"
    assert domains.verify_email_token(db, token) is None  # one use


def test_email_challenge_only_to_role_mailboxes(db, entity_id):
    row, _ = domains.claim(db, 1, entity_id, "acme.ng")
    with pytest.raises(ValueError):
        domains.send_email_challenge(db, row, "ceo")


# ── sign-up ──

def test_register_makes_an_owner_and_requires_email_confirmation(client, db):
    r = _register(client)
    assert r.status_code == 303 and r.headers["location"] == "/verify_email"
    u = db.query(User).filter_by(email="ada@acme-new.ng").one()
    assert u.email_verified_at is None
    m = db.query(Membership).filter_by(user_id=u.id).one()
    assert (m.role, m.scope_type) == ("owner", "group")
    assert db.query(EntityDomain).filter_by(domain="acme-new.ng").one().status == "pending"
    assert client.get("/dashboard", follow_redirects=False).headers["location"] == "/verify_email"


def test_register_blocked_only_by_a_verified_domain(client, db, entity_id):
    db.add(EntityDomain(organization_id=1, entity_id=entity_id, domain="taken.com", status="verified", method="dns"))
    db.commit()
    r = _register(client, "taken.com")
    assert "already uses SafeData" in r.text
    assert db.query(User).filter_by(email="ada@taken.com").count() == 0


def test_an_unverified_squatter_does_not_block_the_real_owner(client, db):
    assert _register(client, "realco.com", org="Squatter").status_code == 303
    client.cookies.clear()
    r = _register(client, "realco.com", email="dpo@realco.com", org="Real Co")
    assert r.status_code == 303
    assert db.query(Organization).filter_by(primary_domain="realco.com").count() == 2


def test_same_company_name_twice_gets_distinct_slugs(client, db):
    _register(client, "one.com", org="Same Name")
    client.cookies.clear()
    _register(client, "two.com", org="Same Name")
    slugs = [o.slug for o in db.query(Organization).filter_by(name="Same Name")]
    assert len(slugs) == 2 and len(set(slugs)) == 2


# ── domains page ──

def test_domains_page_claim_and_verify(client, db, login_as, make_user, entity_id, monkeypatch):
    login_as(client, make_user("owner"))
    r = client.post("/domains/claim", data={"entity_id": entity_id, "domain": "acme-group.com"})
    assert r.status_code == 200 and "safedata-verify=" in r.text  # the value to publish, shown once
    row = db.query(EntityDomain).filter_by(domain="acme-group.com").one()
    token = r.text.split("safedata-verify=")[1].split("<")[0].split('"')[0].strip()
    monkeypatch.setattr(domains, "_resolver", lambda: FakeResolver({"acme-group.com": [domains.dns_txt_value(token)]}))
    client.post(f"/domains/{row.id}/verify-dns")
    db.refresh(row)
    assert row.status == "verified"


def test_domains_page_cannot_touch_another_groups_claim(client, db, login_as, make_user):
    o2, e2 = _org2(db)
    theirs, _ = domains.claim(db, o2.id, e2.id, "theirs.com")
    login_as(client, make_user("owner"))
    assert client.post(f"/domains/{theirs.id}/verify-dns", follow_redirects=False).status_code == 404
    assert client.post(f"/domains/{theirs.id}/send-email", data={"local_part": "admin"},
                       follow_redirects=False).status_code == 404


def test_email_link_is_public(client, db, entity_id, monkeypatch):
    monkeypatch.setattr("app.helpers.send_system_email", lambda *a, **k: None)
    row, _ = domains.claim(db, 1, entity_id, "acme.ng")
    token = domains.send_email_challenge(db, row, "admin")
    r = client.get(f"/domains/verify?token={token}")
    assert r.status_code == 200 and "acme.ng" in r.text
    db.refresh(row)
    assert row.status == "verified"


def test_privacy_officer_cannot_manage_domains(client, login_as, make_user):
    login_as(client, make_user("privacy_officer"))
    assert client.get("/domains", follow_redirects=False).status_code == 403
