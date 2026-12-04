"""Step 2 of the December 2026 audit: one organisation can never reach another's data or
alarms. Audit chain per organisation, consent signals and intake scoped to their own
organisation, unmatched withdrawals retried, and no silent fallback to organisation 1."""
import hashlib
import json
from datetime import datetime, timedelta

from app.auth import hash_password
from app.core.clock import business_today
from app.database import Base
from app.engine import verify_audit_chain
from app.helpers import log_audit
from app.models import (
    AuditLog, ConnectedSystem, ConsentSignal, DataCategory, DataRecord, IntakeQueue,
    Notification, Organization, User,
)


def _org2(db):
    org = Organization(name="Other Co", slug="other-co", primary_domain="other.local",
                       country="NG", tier="core", status="active")
    db.add(org)
    db.commit()
    return org


def _staff(db, org_id, email, role="admin"):
    u = User(organization_id=org_id, name=email, email=email, password_hash=hash_password("Str0ng!Pass#99"),
             role=role, is_active=True)
    db.add(u)
    db.commit()
    from app.domain.org.memberships import FROM_LEGACY, grant
    grant(db, u.id, org_id, FROM_LEGACY[role])
    return u


def _consent_cat(db, org_id):
    c = DataCategory(organization_id=org_id, name="Marketing", compliance_framework="NDPA",
                     retention_period_days=365, disposal_method="delete",
                     disposal_trigger="consent_withdrawal", legal_basis="consent",
                     approval_type="single_approval")
    db.add(c)
    db.commit()
    return c


def _system(db, org_id):
    s = ConnectedSystem(organization_id=org_id, name="CRM", system_type="crm")
    db.add(s)
    db.commit()
    return s


def _rec(db, org_id, cat, ref="CUST-1"):
    r = DataRecord(organization_id=org_id, category_id=cat.id, record_reference=ref,
                   collection_date=business_today() - timedelta(days=10), status="active")
    db.add(r)
    db.commit()
    return r


# ── audit chain per organisation ──

def test_each_organisation_chains_to_its_own_previous_entry(db):
    org2 = _org2(db)
    log_audit(db, 1, "a", "t")
    log_audit(db, org2.id, "b", "t")
    log_audit(db, 1, "c", "t")
    first, second, third = db.query(AuditLog).order_by(AuditLog.id).all()
    assert second.prev_hash == "0" * 64
    assert third.prev_hash == first.row_hash


def test_tampering_in_one_organisation_does_not_flag_another(db):
    org2 = _org2(db)
    for i in range(3):
        log_audit(db, 1, f"a{i}", "t")
        log_audit(db, org2.id, f"b{i}", "t")
    victim = db.query(AuditLog).filter_by(organization_id=org2.id).order_by(AuditLog.id).first()
    victim.action = "edited"
    db.commit()
    assert verify_audit_chain(db, org_id=1)["ok"] is True
    broken = verify_audit_chain(db, org_id=org2.id)
    assert broken["ok"] is False and broken["first_broken_log_id"] == victim.id


def test_deleting_an_entry_breaks_that_organisations_chain(db):
    for i in range(3):
        log_audit(db, 1, f"a{i}", "t")
    middle = db.query(AuditLog).order_by(AuditLog.id).all()[1]
    db.delete(middle)
    db.commit()
    assert verify_audit_chain(db, org_id=1)["ok"] is False


def _legacy_row(db, org_id, action):
    """A row as the old single global chain wrote it: linked to the newest row of any org."""
    prev = db.query(AuditLog).order_by(AuditLog.id.desc()).first()
    prev_hash = prev.row_hash if prev else "0" * 64
    created = datetime(2026, 11, 1, 12, 0, 0)
    payload = "|".join([str(org_id), action, "t", "", "", "", "", prev_hash, created.strftime("%Y-%m-%d %H:%M:%S")])
    db.add(AuditLog(organization_id=org_id, action=action, entity_type="t", prev_hash=prev_hash,
                    row_hash=hashlib.sha256(payload.encode()).hexdigest(), created_at=created))
    db.commit()


def test_entries_from_the_old_global_chain_still_verify(db):
    org2 = _org2(db)
    for i in range(2):
        _legacy_row(db, 1, f"old-a{i}")
        _legacy_row(db, org2.id, f"old-b{i}")
    log_audit(db, 1, "new-a", "t")
    log_audit(db, org2.id, "new-b", "t")
    assert verify_audit_chain(db, org_id=1)["ok"] is True
    assert verify_audit_chain(db, org_id=org2.id)["ok"] is True


def test_worker_alerts_only_the_organisation_whose_chain_broke(db):
    import pytest
    from app.worker.jobs import _audit_chain
    org2 = _org2(db)
    _staff(db, 1, "a1@t.local")
    _staff(db, org2.id, "a2@other.local")
    log_audit(db, 1, "a", "t")
    log_audit(db, org2.id, "b", "t")
    row = db.query(AuditLog).filter_by(organization_id=org2.id).first()
    row.action = "edited"
    db.commit()
    with pytest.raises(RuntimeError):
        _audit_chain(db)
    alerts = db.query(Notification).filter_by(type="security_alert").all()
    assert alerts and {a.organization_id for a in alerts} == {org2.id}


# ── consent signals ──

def test_consent_signal_never_touches_another_organisations_record(db):
    from app.enterprise import record_consent_signal
    org2 = _org2(db)
    mine = _rec(db, 1, _consent_cat(db, 1))
    theirs = _rec(db, org2.id, _consent_cat(db, org2.id))
    record_consent_signal(db, _system(db, org2.id).id, "CUST-1", "withdrawal", org_id=org2.id)
    db.refresh(mine)
    db.refresh(theirs)
    assert mine.consent_withdrawn_at is None
    assert theirs.consent_withdrawn_at is not None


def test_signal_for_a_record_not_yet_synced_is_retried_by_the_worker(db):
    from app.worker.jobs import JOBS
    org2 = _org2(db)
    _rec(db, 1, _consent_cat(db, 1))  # same reference, other organisation: must stay untouched
    system = _system(db, org2.id)
    received = datetime.utcnow() - timedelta(days=2)
    db.add(ConsentSignal(organization_id=org2.id, system_id=system.id, external_ref="CUST-1",
                         signal_type="withdrawal", raw_payload="{}", status="unmatched", created_at=received))
    db.commit()
    late = _rec(db, org2.id, _consent_cat(db, org2.id))

    job = {j.name: j for j in JOBS}["consent_retry"]
    job.fn(db)
    db.refresh(late)
    assert late.consent_withdrawn_at is not None
    assert late.consent_withdrawn_at.date() == received.date()
    assert db.query(DataRecord).filter_by(organization_id=1).one().consent_withdrawn_at is None
    assert db.query(ConsentSignal).one().status == "processed"


# ── intake queue ──

def test_intake_refuses_a_category_from_another_organisation(db):
    from app.enterprise import process_intake_item
    org2 = _org2(db)
    foreign = _consent_cat(db, org2.id)
    item = IntakeQueue(organization_id=1, system_id=_system(db, 1).id, status="pending",
                       payload=json.dumps({"object_type": "contact", "external_ref": "X-1",
                                           "category_id": foreign.id}))
    db.add(item)
    db.commit()
    result = process_intake_item(db, item)
    assert result["status"] == "failed"
    assert db.query(DataRecord).count() == 0


# ── no silent organisation 1 ──

def test_no_table_defaults_organisation_id_to_one():
    defaulted = [t.name for t in Base.metadata.sorted_tables
                 if "organization_id" in t.c and t.c.organization_id.default is not None]
    assert defaulted == []


# ── integration screens: ids from a form must belong to the organisation ──

def _login_admin(client, db):
    from datetime import datetime as _dt
    u = _staff(db, 1, "admin@t.local")
    u.email_verified_at = _dt(2026, 1, 1)
    db.commit()
    r = client.post("/login", data={"email": "admin@t.local", "password": "Str0ng!Pass#99"},
                    follow_redirects=False)
    assert r.status_code == 303


def test_rule_cannot_point_at_another_organisations_category_or_system(client, db):
    from app.models import AutoCategorizationRule
    org2 = _org2(db)
    _login_admin(client, db)
    own_sys, own_cat = _system(db, 1), _consent_cat(db, 1)
    foreign_sys, foreign_cat = _system(db, org2.id), _consent_cat(db, org2.id)
    for sys_id, cat_id in ((own_sys.id, foreign_cat.id), (foreign_sys.id, own_cat.id)):
        r = client.post("/integrations/rules/create", data={
            "system_id": sys_id, "rule_name": "R", "object_type": "contact", "category_id": cat_id},
            follow_redirects=False)
        assert r.status_code == 404
    assert db.query(AutoCategorizationRule).count() == 0


def test_mapping_cannot_point_at_another_organisations_category(client, db):
    from app.models import FieldMapping
    org2 = _org2(db)
    _login_admin(client, db)
    r = client.post("/integrations/mappings/create", data={
        "system_id": _system(db, 1).id, "external_object_type": "contact",
        "category_id": _consent_cat(db, org2.id).id, "external_field": "id"}, follow_redirects=False)
    assert r.status_code == 404
    assert db.query(FieldMapping).count() == 0
