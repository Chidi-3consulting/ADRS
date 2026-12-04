"""Expiry notices at several stages (1 year, 6 months, 3 months, 1 month, 2 weeks, 1 week),
the Settings value the engine actually reads, and escalation counted from the expiry date."""
from datetime import datetime, timedelta

from app.auth import hash_password
from app.core.clock import business_today
from app.engine import (
    calculate_retention_end_date, notice_stages_for, review_window_days, run_retention_checks,
)
from app.models import DataCategory, DataRecord, Notification, OrganizationSetting, User

PW = "Str0ng!Pass#99"


def _owner(db, role="dpo", email="owner@t.local"):
    u = User(organization_id=1, name="Owner", email=email, password_hash=hash_password(PW), role=role,
             is_active=True, must_change_password=False, email_verified_at=datetime(2026, 1, 1))
    db.add(u)
    db.commit()
    from app.domain.org.memberships import FROM_LEGACY, grant
    grant(db, u.id, 1, FROM_LEGACY[role])
    return u


def _cat(db, owner=None, **kw):
    v = dict(organization_id=1, name="Subscriber records", compliance_framework="NDPA",
             retention_period_days=730, disposal_method="delete", disposal_trigger="date_based",
             data_classification="standard", approval_type="single_approval",
             requires_dual_approval=False, legal_basis="legal_obligation",
             owner_id=owner.id if owner else None)
    v.update(kw)
    c = DataCategory(**v)
    db.add(c)
    db.commit()
    return c


def _record(db, cat, days_left, ref="SUB-1", **kw):
    r = DataRecord(organization_id=1, category_id=cat.id, record_reference=ref,
                   collection_date=business_today() - timedelta(days=30), status="active",
                   retention_end_date=business_today() + timedelta(days=days_left), **kw)
    db.add(r)
    db.commit()
    return r


def _set(db, key, value):
    db.add(OrganizationSetting(organization_id=1, setting_key=key, setting_value=value))
    db.commit()


def _notices(db, kind="retention_notice"):
    return db.query(Notification).filter(Notification.type == kind).all()


# ── which stages apply ──

def test_org_stages_come_from_the_notice_stages_setting(db):
    _set(db, "notice_stages", "30,180,365")
    assert notice_stages_for(db, 1) == [365, 180, 30]
    assert review_window_days(db, 1) == 30


def test_old_warn_days_setting_is_honoured_when_no_stages_are_saved(db):
    _set(db, "notify_days_before_expiry", "60")
    assert notice_stages_for(db, 1) == [60]


def test_default_is_one_month(db):
    assert notice_stages_for(db, 1) == [30]


def test_category_schedule_overrides_the_organisation(db):
    _set(db, "notice_stages", "30")
    cat = _cat(db, notice_stages="365,90")
    assert notice_stages_for(db, 1, cat) == [365, 90]


# ── the run ──

def test_six_month_heads_up_is_sent_once_and_record_stays_active(db):
    owner = _owner(db)
    _set(db, "notice_stages", "365,180,30")
    rec = _record(db, _cat(db, owner), days_left=170)

    run_retention_checks(db, 1)
    db.refresh(rec)
    assert rec.status == "active"
    assert rec.last_notice_days == 180
    sent = _notices(db)
    assert len(sent) == 1 and sent[0].recipient_id == owner.id
    assert "6 months" in sent[0].subject

    run_retention_checks(db, 1)
    assert len(_notices(db)) == 1


def test_final_stage_flags_the_record_for_review(db):
    _owner(db)
    _set(db, "notice_stages", "365,180,30")
    rec = _record(db, _cat(db), days_left=170, last_notice_days=180)
    rec.retention_end_date = business_today() + timedelta(days=20)
    db.commit()

    run_retention_checks(db, 1)
    db.refresh(rec)
    assert rec.status == "due_review"
    assert rec.last_notice_days == 30
    assert len(_notices(db, "review_due")) == 1
    assert _notices(db) == []


def test_record_already_inside_last_stage_gets_only_the_review_notice(db):
    _owner(db)
    _set(db, "notice_stages", "365,180,30")
    rec = _record(db, _cat(db), days_left=10)

    run_retention_checks(db, 1)
    db.refresh(rec)
    assert rec.status == "due_review"
    assert _notices(db) == []


def test_category_override_moves_the_review_flag(db):
    _owner(db)
    _set(db, "notice_stages", "30")
    rec = _record(db, _cat(db, notice_stages="90"), days_left=60)

    run_retention_checks(db, 1)
    db.refresh(rec)
    assert rec.status == "due_review"


def test_dry_run_leaves_notice_tracking_untouched(db):
    _owner(db)
    _set(db, "notice_stages", "365,180,30")
    rec = _record(db, _cat(db), days_left=170)

    result = run_retention_checks(db, 1, dry_run=True)
    db.refresh(rec)
    assert rec.last_notice_days is None
    assert _notices(db) == []
    assert result["advance_notices"] == 1


def test_new_end_date_restarts_the_notice_schedule(db):
    cat = _cat(db)
    rec = _record(db, cat, days_left=170, last_notice_days=180)
    rec.collection_date = business_today()
    calculate_retention_end_date(db, rec)
    assert rec.last_notice_days is None


def test_unchanged_end_date_keeps_the_notice_schedule(db):
    cat = _cat(db)
    rec = _record(db, cat, days_left=170, last_notice_days=180)
    rec.retention_end_date = rec.collection_date + timedelta(days=cat.retention_period_days)
    db.commit()
    calculate_retention_end_date(db, rec)
    assert rec.last_notice_days == 180


# ── escalation ──

def test_escalation_waits_until_days_after_expiry(db):
    _owner(db)
    _set(db, "escalation_days", "14")
    cat = _cat(db, approval_type="single_approval")
    flagged_long_ago = datetime.utcnow() - timedelta(days=60)
    early = DataRecord(organization_id=1, category_id=cat.id, record_reference="EARLY",
                       collection_date=business_today() - timedelta(days=30), status="due_review",
                       retention_end_date=business_today() + timedelta(days=10),
                       review_flagged_at=flagged_long_ago)
    late = DataRecord(organization_id=1, category_id=cat.id, record_reference="LATE",
                      collection_date=business_today() - timedelta(days=30), status="due_review",
                      retention_end_date=business_today() - timedelta(days=15),
                      review_flagged_at=flagged_long_ago)
    db.add_all([early, late])
    db.commit()

    run_retention_checks(db, 1)
    db.refresh(early)
    db.refresh(late)
    assert early.escalation_sent_at is None
    assert late.escalation_sent_at is not None


# ── "due soon" everywhere follows the review stage ──

def test_dashboard_due_soon_window_follows_the_review_stage(db):
    from app.engine import compliance_metrics, upcoming_deadlines
    _set(db, "notice_stages", "365,90")
    _record(db, _cat(db), days_left=60)
    assert compliance_metrics(db, 1)["due_soon_window"] == 90
    assert len(upcoming_deadlines(db, 1)) == 1


# ── Settings and category screens ──

def _admin_login(client, db):
    _owner(db, role="admin", email="admin@t.local")
    r = client.post("/login", data={"email": "admin@t.local", "password": PW}, follow_redirects=False)
    assert r.status_code == 303


def _org_setting(db, key):
    db.expire_all()
    row = db.query(OrganizationSetting).filter_by(organization_id=1, setting_key=key).first()
    return row.setting_value if row else None


def test_settings_save_notice_stages_from_checkboxes(client, db):
    _admin_login(client, db)
    r = client.post("/settings/save", data={"tab": "general", "sub_tab": "notifications",
                                            "notice_stages": ["365", "30", "180"],
                                            "enable_email_notifications": "1"},
                    follow_redirects=False)
    assert "saved=1" in r.headers["location"]
    assert _org_setting(db, "notice_stages") == "365,180,30"
    page = client.get("/settings?tab=general&sub_tab=notifications").text
    assert 'value="180" checked' in page and 'value="90" checked' not in page
    assert "6 months" in page


def test_settings_need_at_least_one_allowed_stage(client, db):
    _admin_login(client, db)
    for stages in ([], ["45"]):
        r = client.post("/settings/save", data={"tab": "general", "sub_tab": "notifications",
                                                "notice_stages": stages, "enable_email_notifications": "1"},
                        follow_redirects=False)
        assert "saved" not in r.headers["location"]
    assert _org_setting(db, "notice_stages") is None


def test_category_edit_can_set_and_clear_its_own_schedule(client, db):
    _admin_login(client, db)
    cat = _cat(db)
    base = {"name": cat.name, "retention_reason": "Law", "legal_basis": "legal_obligation",
            "disposal_trigger": "date_based", "retention_period_days": "730",
            "retention_period_label": "2 years", "disposal_method": "delete",
            "review_frequency": "quarterly", "approval_type": "single_approval"}
    r = client.post(f"/categories/edit/{cat.id}", data={**base, "notice_override": "on",
                                                         "notice_stages": ["365", "90"]},
                    follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.get(DataCategory, cat.id).notice_stages == "365,90"
    assert 'value="90" checked' in client.get(f"/categories/edit/{cat.id}").text

    client.post(f"/categories/edit/{cat.id}", data=base, follow_redirects=False)
    db.expire_all()
    assert db.get(DataCategory, cat.id).notice_stages is None


def test_category_create_with_own_schedule(client, db):
    _admin_login(client, db)
    r = client.post("/categories/create", data={
        "name": "CDRs", "legal_basis": "legal_obligation", "disposal_trigger": "date_based",
        "retention_period_days": "730", "retention_period_label": "2 years",
        "disposal_method": "delete", "review_frequency": "quarterly",
        "approval_type": "single_approval", "notice_override": "on",
        "notice_stages": ["365", "180", "30"]}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.query(DataCategory).filter_by(name="CDRs").one().notice_stages == "365,180,30"
