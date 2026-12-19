"""Production-readiness audit 2026-12-04: leaving SafeData.

An Owner downloads the whole workspace in one file, at any time, even when the subscription has
ended. An Owner can close the workspace: it locks at once and is deleted 30 days later unless
the request is withdrawn. A person can delete their own account; it is anonymised, not removed,
so the audit trail they appear in still verifies."""
import io
import json
import zipfile
from datetime import timedelta

import pytest

from app.core import sessions
from app.core.clock import business_today, utcnow
from app.core.storage import LocalStorage
from app.domain.org import offboarding
from app.domain.org.structure import create_default_entity
from app.engine import verify_audit_chain
from app.helpers import log_audit
from app.models import (
    ApiKey, Attachment, AuditLog, ConnectedSystem, DataCategory, DataRecord, Membership, Organization, User,
    UserSession,
)

PW = "Xyq9$mNpL2!k"


@pytest.fixture
def storage(tmp_path, monkeypatch):
    s = LocalStorage(str(tmp_path / "store"))
    monkeypatch.setattr(offboarding, "get_storage", lambda: s)
    return s


def _record(db, org_id, entity_id, ref):
    cat = DataCategory(organization_id=org_id, entity_id=entity_id, name=f"Cat {ref}", retention_period_days=30)
    db.add(cat)
    db.commit()
    rec = DataRecord(organization_id=org_id, category_id=cat.id, record_reference=ref,
                     collection_date=business_today())
    db.add(rec)
    db.commit()
    return rec


def _other_org(db):
    o = Organization(name="Other", slug="other", primary_domain="other.test", country="GB", tier="core",
                     status="active")
    db.add(o)
    db.commit()
    return o, create_default_entity(db, o)


def _zip(response):
    return zipfile.ZipFile(io.BytesIO(response.content))


# ── export ──

def test_owner_downloads_the_whole_workspace(client, db, login_as, make_user, entity_id, storage):
    owner = make_user("owner", email="boss@acme.test")
    rec = _record(db, 1, entity_id, "NG-1")
    storage.put("orgs/1/attachments/a.pdf", b"%PDF-evidence", "application/pdf")
    db.add(Attachment(organization_id=1, record_id=rec.id, original_filename="consent.pdf",
                      stored_filename="orgs/1/attachments/a.pdf", file_size=13, mime_type="application/pdf"))
    s = ConnectedSystem(organization_id=1, name="HR", system_type="custom")
    db.add(s)
    db.commit()
    db.add(ApiKey(organization_id=1, system_id=s.id, key_name="k", key_hash="f" * 64, key_prefix="sd_abc",
                  permissions=["read"], is_active=True))
    o2, e2 = _other_org(db)
    _record(db, o2.id, e2.id, "THEIRS-1")
    db.commit()

    login_as(client, owner)
    r = client.get("/organization/export")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    z = _zip(r)
    names = set(z.namelist())
    assert {"README.txt", "data_records.json", "data_categories.json", "audit_log.json", "members.json"} <= names
    refs = [row["record_reference"] for row in json.loads(z.read("data_records.json"))]
    assert refs == ["NG-1"]
    assert z.read("files/orgs/1/attachments/a.pdf") == b"%PDF-evidence"
    members = json.loads(z.read("members.json"))
    assert any(m["email"] == "boss@acme.test" and "owner" in m["roles"] for m in members)
    everything = b"".join(z.read(n) for n in names)
    for secret in (b"password_hash", b"key_hash", b"twofa_secret", b"f" * 64, b"THEIRS-1"):
        assert secret not in everything
    assert db.query(AuditLog).filter_by(organization_id=1, action="organization_exported").count() == 1


@pytest.mark.parametrize("role,scope", [("admin", "group"), ("privacy_officer", "group"), ("owner", "entity")])
def test_only_group_owners_export_everything(client, login_as, make_user, entity_id, storage, role, scope):
    login_as(client, make_user(role, scope_type=scope, scope_id=entity_id if scope == "entity" else None))
    assert client.get("/organization/export", follow_redirects=False).status_code == 403


def test_export_works_when_the_subscription_has_ended(client, db, login_as, make_user, storage):
    org = db.get(Organization, 1)
    org.subscription_status, org.billing_mode = "cancelled", "standard"
    db.commit()
    login_as(client, make_user("owner"))
    assert client.get("/organization/export", follow_redirects=False).status_code == 200


# ── closing the workspace ──

def test_owner_closes_the_workspace_with_its_name(client, db, login_as, make_user):
    owner = make_user("owner")
    member = make_user("viewer")
    login_as(client, owner)
    name = db.get(Organization, 1).name
    r = client.post("/organization/delete", data={"confirm_name": "wrong"}, follow_redirects=False)
    assert "error=name" in r.headers["location"] and db.get(Organization, 1).deletion_requested_at is None

    r = client.post("/organization/delete", data={"confirm_name": name}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.get(Organization, 1).deletion_requested_at is not None
    assert db.query(AuditLog).filter_by(organization_id=1, action="organization_deletion_requested").count() == 1

    login_as(client, member)
    r = client.get("/dashboard", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/organization/closing"
    assert "will be deleted" in client.get("/organization/closing").text


def test_owner_can_change_their_mind(client, db, login_as, make_user):
    owner = make_user("owner")
    login_as(client, owner)
    client.post("/organization/delete", data={"confirm_name": db.get(Organization, 1).name})
    assert client.get("/organization/export", follow_redirects=False).status_code == 200  # still allowed
    client.post("/organization/delete/cancel", follow_redirects=False)
    db.expire_all()
    assert db.get(Organization, 1).deletion_requested_at is None
    assert client.get("/dashboard", follow_redirects=False).status_code == 200


def test_only_group_owners_close_it(client, db, login_as, make_user):
    login_as(client, make_user("admin"))
    r = client.post("/organization/delete", data={"confirm_name": db.get(Organization, 1).name},
                    follow_redirects=False)
    assert r.status_code == 403 and db.get(Organization, 1).deletion_requested_at is None


def _closing(db, org_id, days_ago):
    org = db.get(Organization, org_id)
    org.deletion_requested_at = utcnow() - timedelta(days=days_ago)
    db.commit()
    return org


def test_purge_deletes_a_closed_workspace_after_30_days(db, make_user, entity_id, storage):
    o2, e2 = _other_org(db)
    keep = _record(db, o2.id, e2.id, "KEEP")
    owner = make_user("owner", email="boss@acme.test")
    consultant = make_user("auditor", email="c@other.test", org_id=o2.id)
    db.add(Membership(user_id=consultant.id, organization_id=1, scope_type="group", scope_id=1, role="auditor"))
    sessions.create_for_test(db, owner, db.get(Organization, 1))
    _record(db, 1, entity_id, "GONE")
    log_audit(db, 1, "x", "system", None, owner.id, {})
    storage.put("orgs/1/attachments/a.pdf", b"x", "application/pdf")
    storage.put(f"orgs/{o2.id}/attachments/b.pdf", b"y", "application/pdf")

    owner_id, consultant_id, o2_id = owner.id, consultant.id, o2.id
    _closing(db, 1, 29)
    assert offboarding.purge_closed_organizations(db) == {"purged": 0}
    _closing(db, 1, 31)
    assert offboarding.purge_closed_organizations(db) == {"purged": 1}

    db.expire_all()
    assert db.get(Organization, 1) is None
    assert db.query(DataRecord).execution_options(skip_tenant_filter=True).filter_by(organization_id=1).count() == 0
    assert db.query(AuditLog).filter_by(organization_id=1).count() == 0
    assert db.get(DataRecord, keep.id) is not None
    assert [k for k, _ in storage.list("orgs/")] == [f"orgs/{o2_id}/attachments/b.pdf"]
    assert db.get(User, owner_id) is None  # belonged nowhere else
    assert db.query(UserSession).filter_by(user_id=owner_id).count() == 0
    still = db.get(User, consultant_id)
    assert still.email == "c@other.test" and still.organization_id == o2_id


# ── deleting your own account ──

def test_a_person_deletes_their_own_account(client, db, login_as, make_user):
    make_user("owner")
    me = make_user("viewer", email="me@acme.test")
    log_audit(db, 1, "record_viewed", "data_record", 1, me.id, {})
    login_as(client, me)
    r = client.post("/profile/delete", data={"confirm_email": "me@acme.test", "password": PW},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    db.expire_all()
    u = db.get(User, me.id)
    assert u.email == f"deleted-{me.id}@deleted.invalid" and u.name == "Deleted user" and u.is_active is False
    assert u.twofa_secret is None
    assert db.query(Membership).filter_by(user_id=me.id).execution_options(skip_tenant_filter=True).count() == 0
    assert verify_audit_chain(db, org_id=1)["ok"] is True


def test_deleting_needs_the_password_and_email(client, db, login_as, make_user):
    me = make_user("viewer", email="me@acme.test")
    login_as(client, me)
    r = client.post("/profile/delete", data={"confirm_email": "me@acme.test", "password": "wrong"},
                    follow_redirects=False)
    assert "delete_error=password" in r.headers["location"]
    r = client.post("/profile/delete", data={"confirm_email": "x@acme.test", "password": PW},
                    follow_redirects=False)
    assert "delete_error=email" in r.headers["location"]
    assert db.get(User, me.id).is_active is True


def test_the_last_owner_cannot_delete_their_account(client, db, login_as, make_user):
    owner = make_user("owner", email="boss@acme.test")
    login_as(client, owner)
    r = client.post("/profile/delete", data={"confirm_email": "boss@acme.test", "password": PW},
                    follow_redirects=False)
    assert "delete_error=last_owner" in r.headers["location"]
    assert db.get(User, owner.id).is_active is True
