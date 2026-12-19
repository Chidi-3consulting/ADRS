"""Security audit 2026-12-04: what a company-level role can reach inside its group.

Someone given a role for one company (MTN Ghana) must not act on the group (settings, API keys,
connected systems, retention runs, domains, new companies) or see another company's activity in
the audit log and reports. An API key must stop writing when the subscription is locked, as the
web app does."""
import hashlib
import re
from datetime import timedelta

import pytest

from app.core.clock import business_today, utcnow
from app.helpers import log_audit
from app.models import (
    ApiKey, ConnectedSystem, DataCategory, DataRecord, Entity, Organization, Unit,
)

GROUP_ONLY_PAGES = ["/settings", "/integrations", "/integrations/keys", "/integrations/systems",
                    "/admin/retention", "/domains"]


@pytest.fixture
def ghana(db):
    e = Entity(organization_id=1, name="Acme Ghana", country="GH")
    db.add(e)
    db.commit()
    return e


def _record(db, entity_id, ref):
    cat = DataCategory(organization_id=1, entity_id=entity_id, name=f"Cat {ref}", retention_period_days=30)
    db.add(cat)
    db.commit()
    rec = DataRecord(organization_id=1, category_id=cat.id, record_reference=ref, collection_date=business_today())
    db.add(rec)
    db.commit()
    return rec


def _company_admin(make_user, entity_id, role="admin"):
    return make_user(role, scope_type="entity", scope_id=entity_id)


# ── group-wide controls need a group-level role ──

@pytest.mark.parametrize("path", GROUP_ONLY_PAGES)
def test_company_admin_cannot_open_group_controls(client, login_as, make_user, entity_id, path):
    login_as(client, _company_admin(make_user, entity_id))
    assert client.get(path, follow_redirects=False).status_code == 403


@pytest.mark.parametrize("path", GROUP_ONLY_PAGES)
def test_group_admin_still_can(client, login_as, make_user, path):
    login_as(client, make_user("admin"))
    assert client.get(path, follow_redirects=False).status_code == 200


def test_company_admin_cannot_run_retention(client, login_as, make_user, entity_id):
    login_as(client, _company_admin(make_user, entity_id))
    assert client.post("/admin/retention/run", follow_redirects=False).status_code == 403


def test_company_admin_cannot_create_a_company(client, db, login_as, make_user, entity_id):
    login_as(client, _company_admin(make_user, entity_id))
    r = client.post("/structure/entities", data={"name": "Rogue Ltd", "country": "NG"}, follow_redirects=False)
    assert r.status_code == 403
    assert db.query(Entity).filter_by(name="Rogue Ltd").count() == 0


def test_company_admin_manages_departments_only_in_their_company(client, db, login_as, make_user, entity_id,
                                                                  ghana):
    login_as(client, _company_admin(make_user, entity_id))
    r = client.post("/structure/units", data={"entity_id": ghana.id, "name": "Ghana HR"}, follow_redirects=False)
    assert r.status_code in (403, 404)
    assert db.query(Unit).filter_by(name="Ghana HR").count() == 0
    theirs = Unit(organization_id=1, entity_id=ghana.id, name="Ghana Finance")
    db.add(theirs)
    db.commit()
    assert client.post(f"/structure/units/{theirs.id}/delete", follow_redirects=False).status_code in (403, 404)
    assert db.get(Unit, theirs.id) is not None
    r = client.post("/structure/units", data={"entity_id": entity_id, "name": "Lagos HR"}, follow_redirects=False)
    assert r.status_code == 303 and db.query(Unit).filter_by(name="Lagos HR").count() == 1


def test_group_controls_are_hidden_from_company_admins(client, login_as, make_user, entity_id):
    login_as(client, _company_admin(make_user, entity_id))
    page = client.get("/dashboard").text
    for href in ('href="/integrations"', 'href="/settings"', 'href="/admin/retention"', 'href="/domains"'):
        assert href not in page


# ── the audit log shows only the person's companies ──

def _audit_rows(db, mine, theirs):
    log_audit(db, 1, "record_updated", "data_record", mine.id, None, {"ref": mine.record_reference})
    log_audit(db, 1, "record_updated", "data_record", theirs.id, None, {"ref": theirs.record_reference})
    log_audit(db, 1, "settings_updated", "organization", 1, None, {})


def test_company_auditor_sees_only_their_companys_audit_entries(client, db, login_as, make_user, entity_id,
                                                                 ghana):
    mine, theirs = _record(db, entity_id, "NG-1"), _record(db, ghana.id, "GH-1")
    _audit_rows(db, mine, theirs)
    login_as(client, make_user("auditor", scope_type="entity", scope_id=entity_id))
    page = client.get("/audit").text
    shown = {int(x) for x in re.findall(r'data-audit-subject="data_record:(\d+)"', page)}
    assert shown == {mine.id}
    assert "settings_updated" not in page

    csv = client.get("/audit/export").text
    rows = [line.split(",") for line in csv.strip().splitlines()[1:]]
    subjects = {(r[3], r[4]) for r in rows}
    assert ("data_record", str(mine.id)) in subjects
    assert ("data_record", str(theirs.id)) not in subjects and ("organization", "1") not in subjects


def test_group_auditor_sees_every_entry(client, db, login_as, make_user, entity_id, ghana):
    mine, theirs = _record(db, entity_id, "NG-1"), _record(db, ghana.id, "GH-1")
    _audit_rows(db, mine, theirs)
    login_as(client, make_user("auditor"))
    page = client.get("/audit").text
    assert f'data-audit-subject="data_record:{theirs.id}"' in page and "settings_updated" in page


# ── reports count only the person's companies ──

def test_company_viewer_reports_leave_out_other_companies(client, db, login_as, make_user, entity_id, ghana):
    _record(db, entity_id, "NG-1")
    for i in range(3):
        _record(db, ghana.id, f"GH-{i}")
    login_as(client, make_user("viewer", scope_type="entity", scope_id=entity_id))
    page = client.get("/reports?range=1y").text
    assert "Cat GH-0" not in page and "GH-0" not in page


# ── API keys respect a locked subscription ──

def _api_key(db, perms):
    s = ConnectedSystem(organization_id=1, name="HRIS", system_type="custom")
    db.add(s)
    db.commit()
    raw = "sd_scope_" + "k" * 24
    db.add(ApiKey(organization_id=1, system_id=s.id, key_name="k", key_hash=hashlib.sha256(raw.encode()).hexdigest(),
                  key_prefix=raw[:8], permissions=perms, rate_limit_per_min=600, is_active=True))
    db.commit()
    return {"Authorization": f"Bearer {raw}"}


def _lock(db):
    org = db.get(Organization, 1)
    org.billing_mode, org.subscription_status, org.trial_ends_at = "standard", "trial", utcnow() - timedelta(days=1)
    db.commit()


def _ingest_body(db, entity_id):
    cat = DataCategory(organization_id=1, entity_id=entity_id, name="API cat", retention_period_days=30)
    db.add(cat)
    db.commit()
    return {"record_reference": "X-1", "category_id": cat.id, "collection_date": business_today().isoformat()}


def test_a_locked_group_cannot_write_through_the_api(client, db, entity_id):
    headers = _api_key(db, ["ingest", "read"])
    body = _ingest_body(db, entity_id)
    _lock(db)
    r = client.post("/api/v1/ingest", headers=headers, json=body)
    assert r.status_code == 402
    assert db.query(DataRecord).filter_by(record_reference="X-1").count() == 0


def test_a_locked_group_can_still_read_through_the_api(client, db):
    headers = _api_key(db, ["read"])
    _lock(db)
    assert client.get("/api/v1/categories", headers=headers).status_code == 200


def test_unlocked_group_writes_are_unaffected(client, db, entity_id):
    headers = _api_key(db, ["ingest"])
    r = client.post("/api/v1/ingest", headers=headers, json=_ingest_body(db, entity_id))
    assert r.status_code in (200, 201)
    assert db.query(DataRecord).filter_by(record_reference="X-1").count() == 1

