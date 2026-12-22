"""Disposal calls to customers' systems: the right reference, a visible secret, and the kit.

The kit tests start the real Python receiver from disposal_kit/ on 127.0.0.1 and let SafeData's
own sender (enterprise.process_disposal_dispatches) call it, so the signature both sides use is
checked end to end.
"""

import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import threading
from datetime import timedelta
from http.server import ThreadingHTTPServer

import httpx
import pytest

from app import enterprise
from app.auth import hash_password
from app.core.clock import business_today
from app.domain.org.memberships import FROM_LEGACY, grant
from app.engine import calculate_retention_end_date, execute_disposal
from app.models import AuditLog, ConnectedSystem, DataCategory, DataRecord, DisposalDispatch, Organization, User

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KIT = os.path.join(ROOT, "disposal_kit")
sys.path.insert(0, os.path.join(KIT, "python"))
import safedata_disposal  # noqa: E402

PW = "Str0ng!Pass#99"
SECRET = "c" * 64


def _system(db, base_url="https://93.184.216.34/hook", org_id=1, secret=SECRET):
    s = ConnectedSystem(
        organization_id=org_id,
        name="Core banking",
        system_type="core_banking",
        base_url=base_url,
        signing_secret=secret,
        is_active=True,
    )
    db.add(s)
    db.commit()
    return s


def _record(db, ref="CUST-1042", method="delete"):
    cat = DataCategory(
        organization_id=1,
        name=f"Cat {method}",
        compliance_framework="GDPR",
        retention_period_days=30,
        disposal_method=method,
        disposal_trigger="date_based",
        data_classification="standard",
        approval_type="auto_disposal",
        requires_dual_approval=False,
        legal_basis="legitimate_interest",
    )
    db.add(cat)
    db.commit()
    r = DataRecord(
        organization_id=1,
        category_id=cat.id,
        record_reference=ref,
        collection_date=business_today() - timedelta(days=400),
        status="active",
    )
    r.category = cat
    calculate_retention_end_date(db, r)
    db.add(r)
    db.commit()
    return r


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def fake_post(url, content=None, headers=None, **kw):
        calls.append({"url": url, "body": content, "headers": headers, "follow": kw.get("follow_redirects")})
        return httpx.Response(200, text="ok")

    monkeypatch.setattr(enterprise.httpx, "post", fake_post)
    return calls


# ── The reference the customer's system is told ──


def test_anonymise_sends_the_original_reference(db, sent):
    _system(db)
    rec = _record(db, "CUST-1042", method="anonymise")
    assert execute_disposal(db, rec.id) is True
    db.refresh(rec)
    assert rec.record_reference == f"ANONYMISED-{rec.id}"
    assert len(sent) == 1
    body = json.loads(sent[0]["body"])
    assert body["action"] == "anonymise"
    assert body["record_reference"] == "CUST-1042"


def test_old_reference_is_forgotten_once_anonymising_is_confirmed(db, sent):
    _system(db)
    rec = _record(db, "CUST-1042", method="anonymise")
    execute_disposal(db, rec.id)
    d = db.query(DisposalDispatch).one()
    assert d.status == "confirmed"
    assert "CUST-1042" not in (d.external_ref + d.payload)


def test_old_reference_is_kept_while_the_call_still_has_to_be_retried(db, monkeypatch):
    monkeypatch.setattr(enterprise.httpx, "post", lambda *a, **k: httpx.Response(503, text="busy"))
    _system(db)
    rec = _record(db, "CUST-7", method="anonymise")
    execute_disposal(db, rec.id)
    d = db.query(DisposalDispatch).one()
    assert d.status == "pending" and json.loads(d.payload)["record_reference"] == "CUST-7"


def test_delete_call_carries_an_id_and_a_signature(db, sent):
    _system(db)
    rec = _record(db, "CUST-9")
    execute_disposal(db, rec.id)
    d = db.query(DisposalDispatch).one()
    body = json.loads(sent[0]["body"])
    assert body["dispatch_id"] == d.id and body["record_reference"] == "CUST-9" and body["created_at"]
    expected = hmac.new(SECRET.encode(), sent[0]["body"], hashlib.sha256).hexdigest()
    assert sent[0]["headers"]["X-SafeData-Signature"] == expected
    assert sent[0]["follow"] is False


# ── End to end with the Python kit ──


@pytest.fixture
def kit_server(monkeypatch):
    """The kit's receiver on 127.0.0.1. SafeData refuses internal addresses, so the guard is
    switched off for this one address only."""
    from app.core import urlguard

    real = urlguard.url_problem
    done = []

    def gone(ref, call):
        raise safedata_disposal.RecordNotFound(ref)

    actions = {
        "delete": lambda ref, call: done.append(("delete", ref)),
        "anonymise": lambda ref, call: done.append(("anonymise", ref)),
        "archive": gone,
    }
    server = ThreadingHTTPServer(("127.0.0.1", 0), safedata_disposal.make_handler(SECRET, actions, path="/safedata"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/safedata"
    monkeypatch.setattr(urlguard, "url_problem", lambda u, resolve=False: None if u == url else real(u, resolve))
    yield url, done
    server.shutdown()
    server.server_close()


def test_kit_receives_and_confirms_real_calls(db, kit_server):
    url, done = kit_server
    _system(db, base_url=url)
    a = _record(db, "CUST-1", method="delete")
    b = _record(db, "CUST-2", method="anonymise")
    c = _record(db, "CUST-3", method="archive")
    for r in (a, b, c):
        assert execute_disposal(db, r.id) is True
    assert done == [("delete", "CUST-1"), ("anonymise", "CUST-2")]
    statuses = [d.status for d in db.query(DisposalDispatch).order_by(DisposalDispatch.id)]
    assert statuses == ["confirmed", "confirmed", "confirmed"]  # archive: already gone counts as done


def test_kit_refuses_a_call_signed_with_another_secret(db, kit_server):
    url, done = kit_server
    _system(db, base_url=url, secret="d" * 64)
    rec = _record(db, "CUST-1")
    execute_disposal(db, rec.id)
    d = db.query(DisposalDispatch).one()
    assert done == [] and d.status == "pending" and d.response_code == 401


def test_test_call_reaches_the_kit(db, kit_server):
    url, done = kit_server
    s = _system(db, base_url=url)
    assert enterprise.send_test_call(s) == {"ok": True, "code": 200, "why": None}
    s.signing_secret = "e" * 64
    assert enterprise.send_test_call(s) == {"ok": False, "code": 401, "why": "error"}
    assert done == []


def test_test_call_refuses_internal_and_missing_addresses(db):
    assert enterprise.send_test_call(_system(db, base_url="http://127.0.0.1:9/x"))["why"] == "address"
    assert enterprise.send_test_call(_system(db, base_url=None))["why"] == "no_address"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_node_kit_tests_pass():
    r = subprocess.run(  # noqa: S603 - fixed arguments, the kit's own tests
        [shutil.which("node"), "--test"], cwd=os.path.join(KIT, "node"), capture_output=True, text=True, timeout=60
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_python_kit_tests_pass():
    r = subprocess.run(  # noqa: S603 - fixed arguments, the kit's own tests
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd=os.path.join(KIT, "python"),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stdout + r.stderr


# ── The connected system's page ──


def _admin(db, client, role="admin", org_id=1, email=None):
    u = User(
        organization_id=org_id,
        name=f"{role} user",
        email=email or f"{role}{org_id}@t.local",
        password_hash=hash_password(PW),
        role=role,
        is_active=True,
        must_change_password=False,
        email_verified_at=business_today(),
    )
    db.add(u)
    db.commit()
    grant(db, u.id, org_id, FROM_LEGACY[role])
    r = client.post("/login", data={"email": u.email, "password": PW}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return u


def test_edit_page_shows_the_secret_and_the_test_button(db, client):
    _admin(db, client)
    s = _system(db)
    page = client.get(f"/integrations/systems/edit/{s.id}").text
    assert SECRET in page
    assert f"/integrations/systems/{s.id}/test" in page and f"/integrations/systems/{s.id}/secret" in page
    assert "/developers#disposal-calls" in page


def test_new_secret_replaces_the_old_one_and_is_audited(db, client):
    _admin(db, client)
    s = _system(db)
    r = client.post(f"/integrations/systems/{s.id}/secret", follow_redirects=False)
    assert r.status_code == 303 and "rotated=1" in r.headers["location"]
    db.refresh(s)
    assert s.signing_secret != SECRET and len(s.signing_secret) == 64
    assert db.query(AuditLog).filter(AuditLog.action == "system_secret_rotated").count() == 1
    assert "New secret made" in client.get(r.headers["location"]).text


def test_test_call_result_is_shown(db, client, sent):
    _admin(db, client)
    s = _system(db)
    r = client.post(f"/integrations/systems/{s.id}/test", follow_redirects=False)
    assert r.status_code == 303 and "test=ok" in r.headers["location"]
    assert "Your receiver is ready" in client.get(r.headers["location"]).text
    assert json.loads(sent[0]["body"])["action"] == "ping"


def test_page_shows_only_fixed_messages_from_the_address(db, client):
    _admin(db, client)
    s = _system(db)
    page = client.get(f"/integrations/systems/edit/{s.id}?test=failed&code=<b>&why=Visit+evil.example").text
    assert "evil.example" not in page and "&lt;b&gt;" not in page


def test_another_companys_system_is_out_of_reach(db, client):
    other = Organization(
        name="Other",
        slug="other",
        primary_domain="other.local",
        country="NG",
        tier="core",
        status="active",
        plan="enterprise",
    )
    db.add(other)
    db.commit()
    theirs = _system(db, org_id=other.id, secret="f" * 64)
    _admin(db, client)
    assert client.get(f"/integrations/systems/edit/{theirs.id}").status_code == 404
    assert client.post(f"/integrations/systems/{theirs.id}/secret").status_code == 404
    assert client.post(f"/integrations/systems/{theirs.id}/test").status_code == 404
    db.refresh(theirs)
    assert theirs.signing_secret == "f" * 64


def test_people_without_integrations_access_cannot_rotate(db, client):
    s = _system(db)
    _admin(db, client, role="data_owner", email="owner@t.local")
    r = client.post(f"/integrations/systems/{s.id}/secret", follow_redirects=False)
    assert r.status_code in (302, 303, 403)
    db.refresh(s)
    assert s.signing_secret == SECRET


# ── The API reference and kit downloads ──


def test_developers_page_documents_disposal_calls(client):
    page = client.get("/developers").text
    assert 'id="disposal-calls"' in page and "X-SafeData-Signature" in page
    for name in ("safedata_disposal.py", "example_server.py", "safedata-disposal.js", "example-server.js", "README.md"):
        assert f"/developers/kit/{name}" in page


def test_kit_files_download_without_signing_in(client):
    r = client.get("/developers/kit/safedata_disposal.py")
    assert r.status_code == 200 and "def verify_signature" in r.text
    assert "attachment" in r.headers["content-disposition"]
    assert r.headers["content-type"].startswith("text/plain")
    assert client.get("/developers/kit/safedata-disposal.js").status_code == 200


@pytest.mark.parametrize("name", ["package.json", "..%2Fmain.py", "tests", "safedata_disposal"])
def test_only_listed_kit_files_are_served(client, name):
    assert client.get(f"/developers/kit/{name}").status_code == 404
