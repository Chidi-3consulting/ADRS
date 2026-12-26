"""
SafeData Retention Engine

Provides: the full daily retention engine (flag reviews, consent disposal,
auto-dispose with B5 dual-approval safeguard, escalation, notifications,
follow-ups), housekeeping, quarterly review, audit chain verification,
and outbound webhook dispatch.
"""
import hmac
import hashlib
import json
import httpx
from datetime import datetime, date, timedelta, timezone
from sqlalchemy import or_, and_, func
from sqlalchemy.orm import Session
from app.models import (
    DataRecord, DataCategory, CategoryRetentionRule, AuditLog,
    Notification, User, ConnectedSystem, DisposalDispatch,
    WebhookEndpoint, SystemSetting, OrganizationSetting,
    LoginAttempt, PasswordReset,
)
from app.helpers import log_audit
from app.core.clock import business_today, business_date
from app.core.notices import DEFAULT_STAGES, parse_stages, stage_label


# ── Settings Helper ──

def get_setting(db: Session, key: str, default: str = "") -> str:
    """Read a system setting. For org-scoped settings, use get_org_setting()."""
    s = db.query(SystemSetting).filter(SystemSetting.setting_key == key).first()
    return s.setting_value if s else default


def _int_setting(db: Session, org_id: int, key: str, default: int) -> int:
    """A numeric setting; a blank or garbled value falls back to the default instead of
    stopping the whole retention run."""
    try:
        return max(0, int(str(get_org_setting(db, org_id, key, str(default))).strip()))
    except (TypeError, ValueError):
        return default


def get_org_setting(db: Session, org_id: int, key: str, default: str = "") -> str:
    """
    Read a setting: check organization_settings first, fall back to
    system_settings, then to the provided default. 
    with org/platform split.
    """
    row = db.query(OrganizationSetting).filter(
        OrganizationSetting.organization_id == org_id,
        OrganizationSetting.setting_key == key,
    ).first()
    if row:
        return row.setting_value
    # Fall back to system setting
    sys_row = db.query(SystemSetting).filter(SystemSetting.setting_key == key).first()
    return sys_row.setting_value if sys_row else default


def notice_stages_for(db: Session, org_id: int, category: DataCategory = None) -> list:
    """Days-before-expiry notice stages, largest first.

    The category's own schedule wins, then the organisation's ``notice_stages`` setting,
    then the single number saved by the older "Warn X Days Before Expiry" field
    (``notify_days_before_expiry``) or ``review_alert_days``, then one month."""
    if category is not None and getattr(category, "notice_stages", None):
        stages = parse_stages(category.notice_stages)
        if stages:
            return stages
    stages = parse_stages(get_org_setting(db, org_id, "notice_stages", ""))
    if stages:
        return stages
    for legacy in ("notify_days_before_expiry", "review_alert_days"):
        stages = parse_stages(get_org_setting(db, org_id, legacy, ""))
        if stages:
            return stages[:1]
    return list(DEFAULT_STAGES)


def review_window_days(db: Session, org_id: int) -> int:
    """How many days before expiry an organisation's records count as "due soon":
    its review (smallest) notice stage."""
    return min(notice_stages_for(db, org_id))


# ── Notification Helpers  ──

def create_notification(
    db: Session, org_id: int, recipient_id: int, notif_type: str,
    subject: str, message: str, related_record_id: int = None,
    owner_missing: bool = False,
) -> int:
    """Insert a single notification row. Returns the new id."""
    notif = Notification(
        organization_id=org_id,
        recipient_id=recipient_id,
        type=notif_type,
        subject=subject,
        message=message,
        related_record_id=related_record_id,
        owner_missing=owner_missing,
        status="pending",
    )
    db.add(notif)
    db.commit()
    db.refresh(notif)
    return notif.id


def notify_role(
    db: Session, org_id: int, roles: list, notif_type: str,
    subject: str, message: str, related_record_id: int = None,
) -> int:
    """
    Notify every active user holding any of the given roles with an in-app
    notification. For critical event types, also sends an email to each user
    so they don't miss it even if they haven't logged in.

    Critical types that trigger email:
        escalation_alert, disposal_approval_needed, security_alert, quarterly_review
    """
    # Critical types that warrant an email — not just an in-app bell
    EMAIL_TYPES = {
        "escalation_alert",
        "disposal_approval_needed",
        "security_alert",
        "quarterly_review",
    }

    # Recipients are whoever holds the role in this organisation now (memberships), including
    # people whose home organisation is another one. Old role names are accepted:
    # admin = Owner/Admin, dpo = Privacy Officer.
    from app.models import Membership
    wanted = set()
    for r in roles:
        wanted |= {"admin": {"owner", "admin"}, "dpo": {"privacy_officer"}}.get(r, {r})
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # The people's ids first, then the people: users has JSON columns, and PostgreSQL cannot
    # compare JSON, so SELECT DISTINCT over whole user rows fails there.
    holder_ids = db.query(Membership.user_id).filter(
        Membership.organization_id == org_id,
        Membership.role.in_(sorted(wanted)),
        (Membership.expires_at.is_(None)) | (Membership.expires_at > now),
    )
    users = db.query(User).filter(
        User.id.in_(holder_ids),
        User.is_active == True,
        User.deleted_at == None,
    ).execution_options(skip_tenant_filter=True).order_by(User.id).all()

    count = 0
    for u in users:
        create_notification(db, org_id, u.id, notif_type, subject, message, related_record_id)
        count += 1

        # ── Email for critical events ──
        if notif_type in EMAIL_TYPES and u.email:
            _send_event_email(u.email, u.name, subject, message, notif_type)

    return count


def _send_event_email(to_email: str, user_name: str, subject: str, message: str, notif_type: str):
    """
    Fire a compliance alert email in a background thread.
    Called by notify_role() for critical event types only.
    """
    import threading

    def _send():
        from app.helpers import send_system_email

        label = {
            "escalation_alert":       "Escalation",
            "disposal_approval_needed": "Approval required",
            "security_alert":         "Security alert",
            "quarterly_review":       "Quarterly review",
            "review_due":             "Deletion date approaching",
        }.get(notif_type, "SafeData notification")

        from app.helpers import email_layout, _escape_html
        body = (
            f"<p>Hello {_escape_html(user_name)},</p>"
            f"<p>{_escape_html(message)}</p>"
            "<p>Sign in to SafeData to review and take action.</p>"
            '<p style="color:#666;font-size:12px">This is an automated message. You get it because '
            "you hold an admin or DPO role.</p>"
        )
        html = email_layout(label, body)
        send_system_email(None, to_email, f"SafeData Alert: {subject}", html)

    threading.Thread(target=_send, daemon=True).start()




# ── Retention End Date Calculation ──

def effective_policy(db: Session, record: DataRecord):
    """Return (category, trigger, retention_days, legal_basis) for a record.

    A per-record retention rule overrides the category default field by field.
    """
    cat = record.category if record.category is not None else (
        db.query(DataCategory).filter(DataCategory.id == record.category_id).first()
    )
    if not cat:
        return None, None, None, None
    rule = None
    if record.retention_rule_id:
        rule = db.query(CategoryRetentionRule).filter(CategoryRetentionRule.id == record.retention_rule_id).first()
    trigger = rule.disposal_trigger if (rule and rule.disposal_trigger) else cat.disposal_trigger
    days = rule.retention_period_days if (rule and rule.retention_period_days is not None) else cat.retention_period_days
    basis = rule.legal_basis if (rule and getattr(rule, "legal_basis", None)) else cat.legal_basis
    return cat, trigger, int(days or 0), basis


def needs_dual_approval(db: Session, record: DataRecord) -> bool:
    """True if disposing this record needs two people.

    Any one of the category flag, the category approval type or the record's own rule can
    require it. The strictest setting wins, so an "automatic disposal" category can never
    override a rule that asks for dual approval.
    """
    cat = record.category if record.category is not None else (
        db.query(DataCategory).filter(DataCategory.id == record.category_id).first()
    )
    rule = db.query(CategoryRetentionRule).filter(
        CategoryRetentionRule.id == record.retention_rule_id
    ).first() if record.retention_rule_id else None
    return bool(
        (cat and (cat.requires_dual_approval or getattr(cat, "approval_type", None) == "dual_approval"))
        or (rule and rule.requires_dual_approval)
    )


def retention_clock_start(record: DataRecord, trigger: str):
    """The date the retention clock starts for this record, or None if it has not started.

    * date_based         -> the day the data was collected
    * consent_withdrawal -> the day consent was withdrawn
    * account_closure    -> the day the relationship ended (account closed, contract or
                            event over); older records stored that day in consent_withdrawn_at
    """
    if trigger == "date_based":
        return record.collection_date
    if trigger == "consent_withdrawal":
        return business_date(record.consent_withdrawn_at)
    if trigger == "account_closure":
        if getattr(record, "relationship_ended_on", None):
            return record.relationship_ended_on
        return business_date(record.consent_withdrawn_at)
    return None


def projected_end_date(db: Session, record: DataRecord, consent_withdrawn_at=None):
    """The retention end date the engine uses for this record, without changing it.

    End date = clock start + the category's (or rule's) retention period.
    When the lawful basis is consent and consent has been withdrawn, the data may not
    be kept longer than the organisation's post-withdrawal window
    (consent_disposal_days, default 30), even if the normal clock would run longer.

    ``consent_withdrawn_at`` lets the consent preview ask "what if consent were
    withdrawn at this moment?" without touching the record.
    """
    cat, trigger, days, basis = effective_policy(db, record)
    if not cat:
        return record.retention_end_date
    withdrawn = consent_withdrawn_at or record.consent_withdrawn_at
    if trigger == "date_based":
        start = record.collection_date
    elif trigger == "consent_withdrawal":
        start = business_date(withdrawn)
    else:
        start = retention_clock_start(record, trigger)
        if start is None and record.retention_end_date:
            # Records closed before relationship_ended_on existed kept only the end date.
            # Never wipe a deletion date that was already set.
            return record.retention_end_date
    end = start + timedelta(days=days) if start else None

    if withdrawn and basis == "consent" and trigger != "consent_withdrawal":
        org_id = record.organization_id or cat.organization_id
        grace = _int_setting(db, org_id, "consent_disposal_days", 30)
        cap = business_date(withdrawn) + timedelta(days=grace)
        end = cap if end is None else min(end, cap)
    return end


def calculate_retention_end_date(db: Session, record: DataRecord):
    """Set record.retention_end_date. Every intake and change path calls this one function.
    A new end date restarts the record's expiry-notice schedule."""
    new_end = projected_end_date(db, record)
    if new_end != record.retention_end_date:
        record.last_notice_days = None
    record.retention_end_date = new_end


def retention_clock(record: DataRecord, trigger: str, today: date = None, due_soon_days: int = 30) -> dict:
    """Plain description of where a record is in its retention life, for the register."""
    today = today or business_today()
    labels = {
        "date_based": "Collected",
        "consent_withdrawal": "Consent withdrawn",
        "account_closure": "Relationship ended",
    }
    waiting = {
        "consent_withdrawal": "Starts when consent is withdrawn",
        "account_closure": "Starts when the relationship ends",
    }
    start = retention_clock_start(record, trigger)
    if record.consent_withdrawn_at and trigger == "date_based":
        basis_label = "Collected (consent withdrawn)"
    else:
        basis_label = labels.get(trigger, "Collected")
    end = record.retention_end_date
    info = {"basis": basis_label, "start": start, "end": end, "days_left": None}

    if record.status == "disposed":
        info.update(state="disposed", label="Disposed")
    elif record.legal_hold or record.status == "legal_hold":
        info.update(state="hold", label="On legal hold")
    elif end is None:
        info.update(state="waiting", label=waiting.get(trigger, "Clock not started"))
    else:
        left = (end - today).days
        info["days_left"] = left
        if left < 0:
            info.update(state="overdue", label=f"{-left} day{'s' if left != -1 else ''} overdue")
        elif left == 0:
            info.update(state="due", label="Due today")
        elif left <= due_soon_days:
            info.update(state="soon", label=f"{left} day{'s' if left != 1 else ''} left")
        else:
            info.update(state="running", label=f"{left} days left")
    if record.status == "disposal_requested" and info["state"] not in ("disposed", "hold"):
        info["label"] += " · awaiting approval"
    return info


# ── Disposal Dispatch (E3) ──

def queue_disposal_dispatch(db: Session, record_id: int, method: str, reference: str = None):
    """E3: queue outbound disposal instructions to connected systems and dispatch immediately.

    ``reference`` is the record's reference as the customer's system knows it. Anonymising
    replaces the reference inside SafeData before this runs, so the caller passes the
    original; without it the customer's system would be told about ANONYMISED-<id>.
    """
    record = db.query(DataRecord).filter(DataRecord.id == record_id).first()
    if not record:
        return
    ref = reference or record.record_reference

    systems = db.query(ConnectedSystem).filter(
        ConnectedSystem.organization_id == record.organization_id,
        ConnectedSystem.is_active == True,
    ).all()

    for sys in systems:
        if sys.base_url:
            dispatch = DisposalDispatch(
                organization_id=record.organization_id,
                record_id=record.id,
                system_id=sys.id,
                dispatch_type=method,
                external_ref=ref,
                endpoint_url=sys.base_url,
                status="pending",
            )
            db.add(dispatch)
            db.flush()  # the id goes in the body, so a receiver can spot a repeat
            dispatch.payload = json.dumps({
                "action": method,
                "record_reference": ref,
                "external_ref": ref,
                "dispatch_id": dispatch.id,
                "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            })
    db.commit()

    # Trigger immediate outbound HTTP POST dispatch
    try:
        from app.enterprise import process_disposal_dispatches
        process_disposal_dispatches(db)
    except Exception:
        pass


# ── Emergency Freeze Helper ──

def is_disposal_frozen(db: Session, org_id: int = None) -> bool:
    """
    Check if the emergency disposal freeze is active globally or for an organization.
    When active, all automated and manual record disposals are strictly halted.
    """
    if get_setting(db, "disposal_freeze", "0").lower() in ("1", "true", "yes", "on"):
        return True
    if org_id is not None and get_org_setting(db, org_id, "disposal_freeze", "0").lower() in ("1", "true", "yes", "on"):
        return True
    return False


# ── Records due for deletion ──

COLLECTABLE_STATUSES = ("active", "due_review")


def records_past_retention(db: Session, org_id: int, today: date = None, include_held: bool = False):
    """Records due for deletion: their retention period has been reached.

    "Collection" in SafeData means exactly this and nothing else - a record is only
    collectable once its retention end date is today or earlier. Records still inside
    their retention period are never collectable, whatever else is true of them.
    Disposed, deleted and (unless ``include_held``) legal-hold records are excluded.
    Everything that counts, lists or acts on "due" records goes through this one query.
    """
    today = today or business_today()
    q = db.query(DataRecord).filter(
        DataRecord.organization_id == org_id,
        DataRecord.status.in_(COLLECTABLE_STATUSES + (("legal_hold",) if include_held else ())),
        DataRecord.deleted_at == None,  # noqa: E711
        DataRecord.retention_end_date != None,  # noqa: E711
        DataRecord.retention_end_date <= today,
    )
    if not include_held:
        q = q.filter(DataRecord.legal_hold == False)  # noqa: E712
    return q


def simulate_consent_removal(db: Session, org_id: int, record_ids: list = None, today: date = None) -> dict:
    """Preview: what would happen if consent were withdrawn now. Strictly read-only.

    Uses the same date calculation as a real withdrawal, so the preview and the
    real outcome always agree.
    """
    today = today or business_today()
    days = _int_setting(db, org_id, "consent_disposal_days", 30)
    frozen = is_disposal_frozen(db, org_id)
    q = db.query(DataRecord).join(DataCategory, DataRecord.category_id == DataCategory.id).filter(
        DataRecord.organization_id == org_id,
        DataRecord.status != "disposed",
        DataRecord.deleted_at == None,  # noqa: E711
    )
    if record_ids:
        q = q.filter(DataRecord.id.in_(record_ids))
    else:
        q = q.filter(DataCategory.legal_basis == "consent")
    now = datetime.combine(today, datetime.min.time())
    items = []
    for r in q.order_by(DataRecord.id).all():
        cat, trigger, _days, basis = effective_policy(db, r)
        withdrawn = business_date(r.consent_withdrawn_at)
        dispose_on = projected_end_date(db, r, consent_withdrawn_at=r.consent_withdrawn_at or now)
        consent_driven = trigger == "consent_withdrawal" or basis == "consent"
        if r.legal_hold:
            outcome, dispose_on = "blocked_by_legal_hold", None
        elif not consent_driven:
            outcome, dispose_on = "no_automatic_disposal", None
        elif frozen:
            outcome = "paused_by_freeze"
        else:
            outcome = "would_dispose"
        items.append({
            "record_id": r.id, "reference": r.record_reference, "category": cat.name if cat else "",
            "trigger": trigger, "already_withdrawn_on": withdrawn,
            "dispose_on": dispose_on, "outcome": outcome,
        })
    return {"grace_days": days, "frozen": frozen, "items": items,
            "would_dispose": sum(1 for i in items if i["outcome"] == "would_dispose")}


# ── Execute Disposal ──

def execute_disposal(
    db: Session, record_id: int, actor_id: int = None,
    ip_address: str = "127.0.0.1", dry_run: bool = False
) -> bool:
    """
    Execute disposal of a single record. Transactional, idempotent, legal-hold-safe.
    Supports dry_run simulation mode (returns True if eligible without mutating DB or firing webhooks).
    Halts immediately if the Emergency Freeze switch is active.
    """
    try:
        db.begin_nested()  # SAVEPOINT for atomic disposal

        # Re-read fresh under the savepoint (idempotency + race guard)
        try:
            record = db.query(DataRecord).filter(DataRecord.id == record_id).with_for_update().first()
        except Exception:
            # SQLite doesn't support FOR UPDATE; fall back to plain query
            record = db.query(DataRecord).filter(DataRecord.id == record_id).first()

        if not record or record.status == "disposed" or record.legal_hold:
            db.rollback()  # Release savepoint
            return False

        # Emergency Freeze Guard
        if not dry_run and is_disposal_frozen(db, record.organization_id):
            db.rollback()
            log_audit(db, record.organization_id, "disposal_aborted_freeze", "data_record",
                      record.id, actor_id, {"reason": "Emergency disposal freeze is active"}, ip_address)
            return False

        cat = db.query(DataCategory).filter(DataCategory.id == record.category_id).first()
        rule = db.query(CategoryRetentionRule).filter(
            CategoryRetentionRule.id == record.retention_rule_id
        ).first() if record.retention_rule_id else None

        method = rule.disposal_method if (rule and rule.disposal_method) else cat.disposal_method

        # Dry-run simulation mode: rollback and return True without modifying data
        if dry_run:
            db.rollback()
            return True

        _now = datetime.now(timezone.utc).replace(tzinfo=None)
        original_reference = record.record_reference  # anonymising overwrites it below
        if method == "anonymise":
            record.status = "disposed"
            record.disposed_at = _now
            record.disposed_by = actor_id
            record.record_reference = f"ANONYMISED-{record.id}"
            record.data_subject_type = None
            record.notes = None
        elif method == "delete":
            record.status = "disposed"
            record.disposed_at = _now
            record.disposed_by = actor_id
            record.deleted_at = _now
        else:  # archive
            record.status = "disposed"
            record.disposed_at = _now
            record.disposed_by = actor_id

        db.commit()  # Commits the savepoint

        log_audit(db, record.organization_id, f"record_disposed_{method}", "data_record",
                  record.id, actor_id, {"method": method}, ip_address)

        # Outbound disposal dispatch: queue outbound disposal instructions to connected systems
        queue_disposal_dispatch(db, record.id, method, reference=original_reference)

        return True
    except Exception:
        import logging
        logging.getLogger("safedata.engine").exception("disposal failed for record %s", record_id)
        try:
            db.rollback()
        except Exception:
            pass
        return False


# ═══════════════════════════════════════════════════════════════════════════
#   Main Retention Engine
# ═══════════════════════════════════════════════════════════════════════════

def run_retention_checks(db: Session, org_id: int, dry_run: bool = False) -> dict:
    """
    Orchestrate the full daily retention engine for one organisation.
    Supports dry_run simulation and respects the emergency disposal freeze.
    Returns a summary of counts. 
    """
    frozen = is_disposal_frozen(db, org_id)
    results = {
        "flagged": 0,
        "consent_disposed": 0,
        "auto_disposed": 0,
        "skipped_dual": 0,
        "skipped_frozen": 0,
        "escalated": 0,
        "review_notifications": 0,
        "follow_ups": 0,
        "disposal_frozen": frozen,
        "dry_run": dry_run,
        "plan": [],  # one entry per record the run acts on (or would act on)
    }
    flagged_ids: set = set()

    def plan(r, action: str):
        results["plan"].append({
            "record_id": r.id, "reference": r.record_reference,
            "category": r.category.name if r.category else "",
            "retention_end_date": r.retention_end_date, "action": action,
        })

    results["advance_notices"] = 0

    # Settings
    escalation_days = _int_setting(db, org_id, "escalation_days", 14)
    org_stages = notice_stages_for(db, org_id)
    category_stages = {
        c.id: notice_stages_for(db, org_id, c)
        for c in db.query(DataCategory).filter(
            DataCategory.organization_id == org_id,
            DataCategory.notice_stages != None,  # noqa: E711
            DataCategory.notice_stages != "",
        ).all()
    }
    horizon = max([org_stages[0]] + [s[0] for s in category_stages.values()])

    today = business_today()

    # Every record is on one clock: retention_end_date (see calculate_retention_end_date).
    # Records whose clock has not started yet (end date empty) are left alone.

    # ── Step 1: Expiry notices by stage (e.g. 1 year, 6 months, 1 month before) ──
    # Each stage is sent once per end date (last_notice_days). Only the closest stage a
    # record has reached is sent, so a record first seen 10 days out gets one notice, not
    # a year's worth. The smallest stage flags the record for review.
    candidates = db.query(DataRecord).filter(
        DataRecord.organization_id == org_id,
        DataRecord.status == "active",
        DataRecord.legal_hold == False,
        DataRecord.deleted_at == None,
        DataRecord.retention_end_date != None,
        DataRecord.retention_end_date <= today + timedelta(days=horizon),
    ).all()

    newly_flagged = []
    advance = {}  # stage -> records given a heads-up in this run
    for r in candidates:
        stages = category_stages.get(r.category_id, org_stages)
        days_left = (r.retention_end_date - today).days
        reached = [s for s in stages if days_left <= s]
        if not reached:
            continue
        stage = min(reached)
        if stage == stages[-1]:
            if not dry_run:  # a simulation must leave every record untouched
                r.status = "due_review"
                r.review_flagged_at = datetime.now(timezone.utc).replace(tzinfo=None)
                r.last_notice_days = stage
            flagged_ids.add(r.id)
            newly_flagged.append(r)
            results["flagged"] += 1
            plan(r, "flag_for_review")
        elif r.last_notice_days is None or stage < r.last_notice_days:
            if not dry_run:
                r.last_notice_days = stage
            advance.setdefault(stage, []).append(r)
            results["advance_notices"] += 1
            plan(r, f"notice_{stage}_days")

    if advance and not dry_run:
        db.commit()

    if results["flagged"] > 0 and not dry_run:
        db.commit()
        log_audit(db, org_id, "record_flagged_review", "data_record", None, None,
                  {"count": results["flagged"]}, None)

    # ── Step 2: Consent withdrawn and its deletion date reached -> dispose ──
    # Withdrawal removes the lawful basis, so these go without a manual approval step.
    consent_records = db.query(DataRecord).filter(
        DataRecord.organization_id == org_id,
        DataRecord.status != "disposed",
        DataRecord.legal_hold == False,
        DataRecord.deleted_at == None,
        DataRecord.consent_withdrawn_at != None,
        DataRecord.retention_end_date != None,
        DataRecord.retention_end_date <= today,
    ).all()

    consent_handled = set()
    for r in consent_records:
        _cat, trigger, _days, basis = effective_policy(db, r)
        if trigger != "consent_withdrawal" and basis != "consent":
            continue  # e.g. a legal-obligation record: withdrawal does not shorten it
        consent_handled.add(r.id)
        if frozen:
            results["skipped_frozen"] += 1
            plan(r, "blocked_by_freeze")
        elif execute_disposal(db, r.id, dry_run=dry_run):
            results["consent_disposed"] += 1
            plan(r, "dispose_consent_withdrawn")

    # ── Step 3: Retention period over -> dispose or wait for approval (B5) ──
    overdue_records = db.query(DataRecord).filter(
        DataRecord.organization_id == org_id,
        (DataRecord.status == "due_review") | DataRecord.id.in_(flagged_ids or [0]),
        DataRecord.legal_hold == False,
        DataRecord.deleted_at == None,
        DataRecord.retention_end_date != None,
        DataRecord.retention_end_date < today,
    ).all()

    for r in overdue_records:
        if r.id in consent_handled:
            continue
        cat, trigger, _days, _basis = effective_policy(db, r)
        rule = db.query(CategoryRetentionRule).filter(
            CategoryRetentionRule.id == r.retention_rule_id
        ).first() if r.retention_rule_id else None
        app_type = getattr(cat, "approval_type", None)
        if not app_type:
            requires_dual = rule.requires_dual_approval if (rule and rule.requires_dual_approval is not None) else cat.requires_dual_approval
            app_type = "dual_approval" if requires_dual else "single_approval"
        if app_type == "auto_disposal" and needs_dual_approval(db, r):
            app_type = "dual_approval"  # never delete on a schedule what needs two people

        if app_type == "auto_disposal":
            if frozen:
                results["skipped_frozen"] += 1
                plan(r, "blocked_by_freeze")
            elif execute_disposal(db, r.id, dry_run=dry_run):
                results["auto_disposed"] += 1
                plan(r, "auto_dispose")
        else:
            results["skipped_dual"] += 1
            plan(r, "needs_approval")

    # Escalation counts from the deletion date: still waiting for a decision this many
    # days after expiry -> tell the DPOs and admins.
    esc_cutoff = today - timedelta(days=escalation_days)

    if dry_run:
        # Read-only from here on: no escalation stamps, notifications, e-mails or audit rows.
        results["escalated"] = db.query(DataRecord).filter(
            DataRecord.organization_id == org_id,
            DataRecord.status == "due_review",
            DataRecord.legal_hold == False,
            DataRecord.deleted_at == None,
            DataRecord.escalation_sent_at == None,
            DataRecord.retention_end_date != None,
            DataRecord.retention_end_date <= esc_cutoff,
        ).count()
        return results

    if results["skipped_frozen"] > 0:
        log_audit(db, org_id, "disposal_aborted_freeze", "organization", org_id, None,
                  {"skipped_frozen_records": results["skipped_frozen"]}, None)

    if results["skipped_dual"] > 0:
        log_audit(db, org_id, "record_flagged_review", "data_record", None, None,
                  {"dual_approval_skipped": results["skipped_dual"]}, None)

    # ── Step 4: Escalation (B7) ──
    esc_records = db.query(DataRecord).filter(
        DataRecord.organization_id == org_id,
        DataRecord.status == "due_review",
        DataRecord.legal_hold == False,
        DataRecord.deleted_at == None,
        DataRecord.escalation_sent_at == None,
        DataRecord.retention_end_date != None,
        DataRecord.retention_end_date <= esc_cutoff,
    ).all()

    if esc_records:
        for r in esc_records:
            r.escalation_sent_at = datetime.now(timezone.utc).replace(tzinfo=None)
            results["escalated"] += 1
        db.commit()

        notify_role(db, org_id, ["admin"], "escalation_alert",
                    f"ESCALATION: {len(esc_records)} record(s) overdue for review",
                    f"{len(esc_records)} record(s) have been awaiting review beyond the escalation window.")
        log_audit(db, org_id, "escalation_sent", "data_record", None, None,
                  {"count": len(esc_records)}, None)

    # ── Step 5: Tell category owners (DPO fallback) about records that just became due ──
    # Only records flagged in this run, so owners get one notice and one e-mail per
    # record instead of a daily repeat; unread notices get the follow-up in step 6.
    # Earlier stages (e.g. 1 year, 6 months) are a heads-up: one digest per owner per stage.
    dpos = db.query(User).filter(User.organization_id == org_id, User.role == "dpo").all()

    def notify_owners(records, kind, subject_for, closing):
        by_owner = {}
        for r in records:
            owner_id = r.category.owner_id if r.category else 0
            by_owner.setdefault(owner_id or 0, []).append(r)
        sent = 0
        for owner_id, recs in by_owner.items():
            targets = [db.query(User).filter(User.id == owner_id).first()] if owner_id else dpos
            soonest = min((x.retention_end_date for x in recs if x.retention_end_date), default=None)
            refs = ", ".join(x.record_reference for x in recs[:5]) + (" and more" if len(recs) > 5 else "")
            subject = subject_for(len(recs))
            message = (f"{len(recs)} record(s) reach the end of their retention period"
                       f"{' from ' + soonest.isoformat() if soonest else ''}: {refs}. {closing}")
            for target in targets:
                if target:
                    create_notification(db, org_id, target.id, kind, subject, message,
                                        recs[0].id if recs else None, not bool(owner_id))
                    if target.email and target.is_active and not target.deleted_at:
                        _send_event_email(target.email, target.name or target.email,
                                          subject, message, kind)
                    sent += 1
        return sent

    results["review_notifications"] += notify_owners(
        newly_flagged, "review_due",
        lambda n: f"{n} record(s) reach their deletion date soon",
        "Review them before the deletion date.")
    for stage in sorted(advance, reverse=True):
        label = stage_label(stage)
        results["review_notifications"] += notify_owners(
            advance[stage], "retention_notice",
            lambda n, label=label: f"{n} record(s) reach their deletion date in {label}",
            "No action is needed yet: this is advance notice so you can plan.")

    # ── Step 6: Follow-up notifications (unread > 3 days) ──
    results["follow_ups"] = engine_send_follow_ups(db, org_id)

    return results


# ═══════════════════════════════════════════════════════════════════════════
#   Follow-Up Notifications (Step 6 — ported from legacy)
# ═══════════════════════════════════════════════════════════════════════════

def engine_send_follow_ups(db: Session, org_id: int) -> int:
    """
    Send follow-ups for unread review/escalation notifications > 3 days old.
    Creates a new notification row for each follow-up and marks the original
    with follow_up_sent_at. Uses the follow_up_sent_at column for dedup
    . Returns count sent.
    """
    try:
        three_days_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=3)
        notifications = db.query(Notification).filter(
            Notification.organization_id == org_id,
            Notification.read_at == None,
            Notification.type.in_(["review_due", "escalation_alert"]),
            Notification.follow_up_sent_at == None,
            Notification.created_at <= three_days_ago,
        ).all()

        if not notifications:
            return 0

        sent = 0
        for n in notifications:
            create_notification(
                db, org_id, n.recipient_id, n.type,
                f"[Follow-up] {n.subject}",
                f"Follow-up reminder: {n.message}",
                n.related_record_id,
                bool(n.owner_missing),
            )
            n.follow_up_sent_at = datetime.now(timezone.utc).replace(tzinfo=None)
            sent += 1

        if sent > 0:
            db.commit()

        return sent
    except Exception:
        return 0


# ═══════════════════════════════════════════════════════════════════════════
#   Housekeeping (prune stale data — ported from legacy)
# ═══════════════════════════════════════════════════════════════════════════

def run_housekeeping(db: Session) -> dict:
    """
    Daily housekeeping: prune rows that would otherwise grow unbounded.
    Returns counts of rows deleted. 
    """
    results = {"login_attempts": 0, "password_resets": 0, "read_notifications": 0}

    try:
        _now = datetime.now(timezone.utc).replace(tzinfo=None)
        cutoff_7d = _now - timedelta(days=7)
        cutoff_180d = _now - timedelta(days=180)

        # Prune old login attempts (> 7 days)
        count = db.query(LoginAttempt).filter(
            LoginAttempt.created_at < cutoff_7d
        ).delete(synchronize_session=False)
        results["login_attempts"] = count

        # Prune expired password resets (> 7 days past expiry)
        count = db.query(PasswordReset).filter(
            PasswordReset.expires_at < cutoff_7d
        ).delete(synchronize_session=False)
        results["password_resets"] = count

        # Prune old read notifications (> 180 days)
        count = db.query(Notification).filter(
            Notification.read_at != None,
            Notification.created_at < cutoff_180d,
        ).delete(synchronize_session=False)
        results["read_notifications"] = count

        # Prune sign-in sessions unused for 30 days (revoked or long expired)
        from app.models import UserSession
        count = db.query(UserSession).filter(
            UserSession.last_seen_at < _now - timedelta(days=30)
        ).delete(synchronize_session=False)
        results["sessions"] = count

        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass

    return results


# ═══════════════════════════════════════════════════════════════════════════
#   Quarterly Compliance Review (ported from legacy)
# ═══════════════════════════════════════════════════════════════════════════

def run_quarterly_review(db: Session, org_id: int) -> dict:
    """
    Quarterly review task: summarise compliance posture and notify Admins + DPOs.
    Returns the summary dict. 
    """
    from app.models import DataCategory as DC, DataRecord as DR

    total_categories = db.query(func.count(DC.id)).filter(
        DC.organization_id == org_id, DC.deleted_at == None
    ).scalar() or 0

    on_legal_hold = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id, DR.legal_hold == True, DR.deleted_at == None
    ).scalar() or 0

    ninety_days_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=90)
    disposed_quarter = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id, DR.status == "disposed",
        DR.disposed_at >= ninety_days_ago,
    ).scalar() or 0

    due_review = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id, DR.status == "due_review", DR.deleted_at == None
    ).scalar() or 0

    summary = {
        "total_categories": total_categories,
        "on_legal_hold": on_legal_hold,
        "disposed_quarter": disposed_quarter,
        "due_review": due_review,
    }

    msg = (
        f"Quarterly compliance review: {total_categories} categories, "
        f"{on_legal_hold} on legal hold, {disposed_quarter} disposed this quarter, "
        f"{due_review} records due for review."
    )
    notify_role(db, org_id, ["admin", "dpo"], "quarterly_review",
                "Quarterly Compliance Review", msg)
    log_audit(db, org_id, "schedule_reviewed", "system", None, None, summary, None)

    return summary


# ═══════════════════════════════════════════════════════════════════════════
#   Audit Chain Verification 
# ═══════════════════════════════════════════════════════════════════════════

def audit_norm_details(details) -> str:
    """Normalise details to a canonical, key-sorted JSON string ."""
    if details is None:
        return ""
    if isinstance(details, str):
        try:
            details = json.loads(details)
        except (json.JSONDecodeError, TypeError):
            return details
    return json.dumps(details, sort_keys=True, ensure_ascii=False)


def webhook_matches(event_types: str, event: str) -> bool:
    """True if an endpoint's event_types ('*' or CSV) subscribes to the event."""
    event_types = (event_types or "").strip()
    if event_types == "" or event_types == "*":
        return True
    return event in [e.strip() for e in event_types.split(",")]


def fire_ops_event(db: Session, org_id: int, event: str, payload: dict,
                   sender=None) -> int:
    """
    Fire an ops event to every active, subscribed webhook.
    Returns count fired. 
    $sender(url, payload) -> [code, body] can be injected for tests.
    """
    if get_org_setting(db, org_id, "ops_webhooks_enabled", "0") != "1":
        return 0

    endpoints = db.query(WebhookEndpoint).filter(
        WebhookEndpoint.organization_id == org_id,
        WebhookEndpoint.is_active == True,
    ).all()
    if not endpoints:
        return 0

    body = {"event": event, "timestamp": datetime.now(timezone.utc).isoformat(), "data": payload}
    fired = 0
    for ep in endpoints:
        if not webhook_matches(ep.event_types, event):
            continue
        try:
            if sender:
                sender(ep.url, body)
            else:
                httpx.post(ep.url, json=body, timeout=10.0,
                           headers={"Content-Type": "application/json"})
            ep.last_fired_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()
            fired += 1
        except Exception:
            pass  # never let a webhook break the originating action
    return fired


# ═══════════════════════════════════════════════════════════════════════════
#   Lifecycle Library 
#   Legal hold, consent withdrawal, disposal workflow with B5 dual-approval.
# ═══════════════════════════════════════════════════════════════════════════

def set_legal_hold(db: Session, org_id: int, record_id: int,
                   reason: str, actor_id: int, ip: str = None) -> bool:
    """Place a record on legal hold. Returns True if set, False if already held or not found."""
    record = db.query(DataRecord).filter(
        DataRecord.id == record_id,
        DataRecord.organization_id == org_id,
        DataRecord.deleted_at == None,
    ).first()
    if not record or record.legal_hold:
        return False

    record.legal_hold = True
    record.legal_hold_reason = reason
    record.legal_hold_by = actor_id
    record.legal_hold_at = datetime.now(timezone.utc).replace(tzinfo=None)
    record.legal_hold_lifted_at = None
    db.commit()
    log_audit(db, org_id, "legal_hold_set", "data_record", record_id,
              actor_id, {"reason": reason}, ip)
    fire_ops_event(db, org_id, "legal_hold_set", {"record_id": record_id, "reason": reason})
    return True


def lift_legal_hold(db: Session, org_id: int, record_id: int,
                    actor_id: int, ip: str = None) -> bool:
    """Lift legal hold from a record. Returns True if lifted, False if not held."""
    record = db.query(DataRecord).filter(
        DataRecord.id == record_id,
        DataRecord.organization_id == org_id,
        DataRecord.deleted_at == None,
    ).first()
    if not record or not record.legal_hold:
        return False

    record.legal_hold = False
    record.legal_hold_lifted_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()
    log_audit(db, org_id, "legal_hold_lifted", "data_record", record_id,
              actor_id, {}, ip)
    return True


def log_consent_withdrawal(db: Session, org_id: int, record_id: int,
                           actor_id: int, ip: str = None) -> bool:
    """
    Record consent withdrawal on a record (B1) and restart its clock from today.
    The engine disposes it when the recalculated deletion date arrives.
    """
    record = db.query(DataRecord).filter(
        DataRecord.id == record_id,
        DataRecord.organization_id == org_id,
        DataRecord.deleted_at == None,
    ).first()
    if not record:
        return False

    record.consent_withdrawn_at = datetime.now(timezone.utc).replace(tzinfo=None)
    record.consent_withdrawn_by = actor_id
    calculate_retention_end_date(db, record)
    db.commit()
    log_audit(db, org_id, "consent_withdrawn", "data_record", record_id,
              actor_id, {}, ip)
    fire_ops_event(db, org_id, "consent_withdrawn", {"record_id": record_id})
    return True


def request_disposal(db: Session, org_id: int, record_id: int,
                     actor_id: int, ip: str = None) -> dict:
    """
    Request disposal of a record. If the category requires_dual_approval (B5),
    status moves to 'disposal_requested' and a second approver must call
    approve_disposal(). Otherwise the record is disposed immediately.
    Returns {'status': 'disposed'|'pending_approval', 'record_id': int}.
    """
    record = db.query(DataRecord).filter(
        DataRecord.id == record_id,
        DataRecord.organization_id == org_id,
        DataRecord.deleted_at == None,
    ).first()
    if not record or record.status == "disposed":
        return {"status": "error", "record_id": record_id}
    if record.legal_hold:
        return {"status": "legal_hold", "record_id": record_id}

    cat = db.query(DataCategory).filter(DataCategory.id == record.category_id).first()
    # Check rule override for dual approval
    rule = None
    if record.retention_rule_id:
        rule = db.query(CategoryRetentionRule).filter(
            CategoryRetentionRule.id == record.retention_rule_id
        ).first()
    needs_dual = (rule.requires_dual_approval if rule else None)
    if needs_dual is None:
        needs_dual = cat.requires_dual_approval if cat else False

    if needs_dual:
        # B5: require second approver
        record.status = "disposal_requested"
        record.disposal_requested_at = datetime.now(timezone.utc).replace(tzinfo=None)
        record.disposal_requested_by = actor_id
        db.commit()
        log_audit(db, org_id, "disposal_requested", "data_record", record_id,
                  actor_id, {"requires_dual_approval": True}, ip)
        # Notify admins/DPOs
        notify_role(db, org_id, ["admin", "dpo"], "disposal_approval_needed",
                    f"Disposal approval needed for record #{record_id}",
                    f"Record #{record.record_reference} requires dual-approval disposal. Please review.")
        return {"status": "pending_approval", "record_id": record_id}
    else:
        # Single approval — dispose immediately (B1 fix: pass record.id not record object)
        result = execute_disposal(db, record_id, actor_id, ip)
        return {"status": "disposed" if result else "error", "record_id": record_id}


def approve_disposal(db: Session, org_id: int, record_id: int,
                     approver_id: int, ip: str = None) -> dict:
    """
    B5 second-approver workflow. The approver MUST be a different user than
    the requester. Disposes the record if valid.
    """
    record = db.query(DataRecord).filter(
        DataRecord.id == record_id,
        DataRecord.organization_id == org_id,
        DataRecord.status == "disposal_requested",
        DataRecord.deleted_at == None,
    ).first()
    if not record:
        return {"status": "error", "message": "Record not found or not pending approval"}
    if record.legal_hold:
        return {"status": "error", "message": "Record is on legal hold"}
    if record.disposal_requested_by == approver_id:
        return {"status": "error", "message": "Approver must be different from requester (B5)"}

    # B1 fix: pass record.id not the record object, and match 4-arg signature
    result = execute_disposal(db, record_id, approver_id, ip)
    if result:
        log_audit(db, org_id, "disposal_approved", "data_record", record_id,
                  approver_id, {"requested_by": record.disposal_requested_by}, ip)
    return {"status": "disposed" if result else "error", "record_id": record_id}


def reject_disposal(db: Session, org_id: int, record_id: int,
                    rejector_id: int, reason: str = "", ip: str = None) -> bool:
    """Reject a pending disposal request, reverting status to due_review."""
    record = db.query(DataRecord).filter(
        DataRecord.id == record_id,
        DataRecord.organization_id == org_id,
        DataRecord.status == "disposal_requested",
        DataRecord.deleted_at == None,
    ).first()
    if not record:
        return False

    record.status = "due_review"
    record.disposal_requested_at = None
    record.disposal_requested_by = None
    db.commit()
    log_audit(db, org_id, "disposal_rejected", "data_record", record_id,
              rejector_id, {"reason": reason}, ip)
    return True


# ═══════════════════════════════════════════════════════════════════════════
#   Analytics Library 
# ═══════════════════════════════════════════════════════════════════════════

def compliance_metrics(db: Session, org_id: int) -> dict:
    """Aggregate headline compliance metrics for the dashboard."""
    DR = DataRecord
    DC = DataCategory

    total_categories = db.query(func.count(DC.id)).filter(
        DC.organization_id == org_id, DC.deleted_at == None
    ).scalar() or 0

    total_records = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id, DR.deleted_at == None
    ).scalar() or 0

    active_records = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id, DR.status == "active", DR.deleted_at == None
    ).scalar() or 0

    due_review = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id, DR.status == "due_review", DR.deleted_at == None
    ).scalar() or 0

    disposal_requested = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id, DR.status == "disposal_requested", DR.deleted_at == None
    ).scalar() or 0

    disposed = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id, DR.status == "disposed"
    ).scalar() or 0

    on_legal_hold = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id, DR.legal_hold == True, DR.deleted_at == None
    ).scalar() or 0

    today = business_today()
    overdue = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id,
        DR.status.in_(["active", "due_review"]),
        DR.deleted_at == None,
        DR.retention_end_date != None,
        DR.retention_end_date < today,
    ).scalar() or 0

    # Same clock states as the data collection page, counted by date.
    window = review_window_days(db, org_id)
    held_now = and_(DR.organization_id == org_id, DR.deleted_at == None,  # noqa: E711
                    DR.status != "disposed", DR.legal_hold == False)  # noqa: E712
    clock_due = db.query(func.count(DR.id)).filter(
        held_now, DR.retention_end_date != None, DR.retention_end_date <= today).scalar() or 0  # noqa: E711
    clock_soon = db.query(func.count(DR.id)).filter(
        held_now, DR.retention_end_date > today,
        DR.retention_end_date <= today + timedelta(days=window)).scalar() or 0
    clock_running = db.query(func.count(DR.id)).filter(
        held_now, DR.retention_end_date > today + timedelta(days=window)).scalar() or 0
    clock_waiting = db.query(func.count(DR.id)).filter(
        held_now, DR.retention_end_date == None).scalar() or 0  # noqa: E711

    upcoming_30 = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id,
        DR.status == "active",
        DR.deleted_at == None,
        DR.retention_end_date != None,
        DR.retention_end_date <= today + timedelta(days=30),
        DR.retention_end_date >= today,
    ).scalar() or 0

    # S3 fix: Processor & Controller breakdown — include category-level classification
    processor_records = db.query(func.count(DR.id)).outerjoin(
        DataCategory, DataCategory.id == DR.category_id
    ).filter(
        DR.organization_id == org_id,
        DR.deleted_at == None,
        or_(
            and_(DR.processor_name != None, DR.processor_name != ""),
            DataCategory.processing_role.in_(["processor", "joint_controller"]),
        )
    ).scalar() or 0

    controller_records = max(0, total_records - processor_records)

    base_score = compliance_score(db, org_id)

    return {
        "total_categories": total_categories,
        "total_records": total_records,
        "active_records": active_records,
        "active": active_records,
        "due_review": due_review,
        "disposal_requested": disposal_requested,
        "pending_approval": disposal_requested,
        "disposed": disposed,
        "on_legal_hold": on_legal_hold,
        "legal_hold": on_legal_hold,
        "overdue": overdue,
        "upcoming_30": upcoming_30,
        "clock_running": clock_running,
        "clock_soon": clock_soon,
        "clock_due": clock_due,
        "clock_waiting": clock_waiting,
        "due_soon_window": window,
        "processor_records": processor_records,
        "controller_records": controller_records,
        "health_score": base_score,
    }


def disposals_by_month(db: Session, org_id: int, months: int = 12) -> list:
    """Return disposal counts per month for chart data. Last N months.
    P5+S2 fix: single GROUP BY query with proper calendar-aligned month boundaries.
    """
    from sqlalchemy import extract, case

    today = business_today()

    # Build the list of (year, month, label) for the last N calendar months
    month_slots = []
    for i in range(months - 1, -1, -1):
        # Move back i months from current month using proper calendar arithmetic
        total_months = today.year * 12 + today.month - 1 - i
        y = total_months // 12
        m = total_months % 12 + 1
        first = date(y, m, 1)
        month_slots.append((y, m, first.strftime("%Y-%m"), first.strftime("%b %Y")))

    # Earliest boundary we need
    earliest = date(month_slots[0][0], month_slots[0][1], 1)

    # Single query: group all disposed records by year+month
    rows = db.query(
        extract("year", DataRecord.disposed_at).label("yr"),
        extract("month", DataRecord.disposed_at).label("mo"),
        func.count(DataRecord.id).label("cnt"),
    ).filter(
        DataRecord.organization_id == org_id,
        DataRecord.status == "disposed",
        DataRecord.disposed_at >= earliest,
    ).group_by(
        extract("year", DataRecord.disposed_at),
        extract("month", DataRecord.disposed_at),
    ).all()

    # Build a lookup dict {(year, month): count}
    counts = {(int(r.yr), int(r.mo)): r.cnt for r in rows}

    return [
        {
            "month": slot[2],
            "label": slot[3],
            "count": counts.get((slot[0], slot[1]), 0),
        }
        for slot in month_slots
    ]


def records_by_category(db: Session, org_id: int, limit: int = 10) -> list:
    """Top N categories by record count."""
    rows = db.query(
        DataCategory.name,
        func.count(DataRecord.id).label("count"),
    ).join(DataRecord, DataRecord.category_id == DataCategory.id).filter(
        DataRecord.organization_id == org_id,
        DataRecord.deleted_at == None,
    ).group_by(DataCategory.name).order_by(
        func.count(DataRecord.id).desc()
    ).limit(limit).all()

    return [{"category": r.name, "count": r.count} for r in rows]


def compliance_score(db: Session, org_id: int) -> int:
    """
    Percentage score (0-100) reflecting the compliance posture.
    100 = no overdue records; penalty for overdue & unreviewed.
    """
    details = compliance_scorecard_details(db, org_id)
    return details["overall_score"]


def compliance_scorecard_details(db: Session, org_id: int) -> dict:
    """
    Calculates detailed multi-pillar compliance score:
    1. Policy Coverage & Legal Basis (25%)
    2. Retention SLA & Timeliness (35%)
    3. Processor & Third-Party Governance (20%)
    4. Security Safeguards & Oversight (20%)
    """
    DR = DataRecord
    DC = DataCategory

    # 1. Policy Coverage (Categories with valid legal basis and retention period/trigger)
    cats = db.query(DC).filter(DC.organization_id == org_id, DC.deleted_at == None).all()
    if not cats:
        policy_coverage = 50
    else:
        configured_cats = sum(1 for c in cats if c.legal_basis and (c.retention_period_days > 0 or c.disposal_trigger == 'consent_withdrawal'))
        policy_coverage = int((configured_cats / len(cats)) * 100)

    # 2. Retention SLA (Records not overdue)
    # S4: Tiered penalty weighting by overdue duration bands
    total_active_records = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id,
        DR.status != "disposed",
        DR.deleted_at == None,
    ).scalar() or 0

    today = business_today()
    overdue_count = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id,
        DR.status.in_(["active", "due_review"]),
        DR.deleted_at == None,
        DR.retention_end_date != None,
        DR.retention_end_date < today,
    ).scalar() or 0

    if total_active_records == 0:
        retention_sla = 100
    else:
        # Tiered penalty: weight overdue records by duration bands
        # 1-30 days = 1x weight, 31-90 days = 2x weight, 90+ days = 3x weight
        overdue_mild = db.query(func.count(DR.id)).filter(
            DR.organization_id == org_id,
            DR.status.in_(["active", "due_review"]),
            DR.deleted_at == None,
            DR.retention_end_date != None,
            DR.retention_end_date < today,
            DR.retention_end_date >= today - timedelta(days=30),
        ).scalar() or 0
        overdue_moderate = db.query(func.count(DR.id)).filter(
            DR.organization_id == org_id,
            DR.status.in_(["active", "due_review"]),
            DR.deleted_at == None,
            DR.retention_end_date != None,
            DR.retention_end_date < today - timedelta(days=30),
            DR.retention_end_date >= today - timedelta(days=90),
        ).scalar() or 0
        overdue_severe = max(0, overdue_count - overdue_mild - overdue_moderate)
        weighted_overdue = overdue_mild + (overdue_moderate * 2) + (overdue_severe * 3)
        weighted_total = total_active_records + (overdue_moderate + overdue_severe * 2)  # expand denominator proportionally
        retention_sla = max(0, int(100 * (1 - (weighted_overdue / max(1, weighted_total)))))

    # 3. Processor Governance
    proc_cats = [c for c in cats if c.processing_role in ('processor', 'joint_controller') or c.processor_name]
    if not proc_cats:
        processor_governance = 100  # No external risk
    else:
        compliant_procs = sum(1 for c in proc_cats if c.processor_retention_status in ('compliant', 'synced', None))
        processor_governance = int((compliant_procs / len(proc_cats)) * 100)

    # 4. Safeguards & Legal Oversight
    # S1 fix: metric-based scoring instead of arbitrary 80/90 baseline
    hold_records = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id, DR.legal_hold == True, DR.deleted_at == None
    ).scalar() or 0
    dual_approval_cats = sum(1 for c in cats if c.requires_dual_approval)

    # Score out of 100 based on measurable safeguard metrics
    safeguards_score = 60  # base
    if dual_approval_cats > 0:
        safeguards_score += 20  # dual-signature controls present
    if overdue_count == 0:
        safeguards_score += 15  # no SLA violations
    if total_active_records == 0 or (hold_records / max(1, total_active_records)) <= 0.10:
        safeguards_score += 5   # legal hold ratio is healthy (<10% of active)
    safeguards_score = min(100, safeguards_score)

    overall = int(
        (policy_coverage * 0.25) +
        (retention_sla * 0.35) +
        (processor_governance * 0.20) +
        (safeguards_score * 0.20)
    )
    overall = max(0, min(100, overall))

    if overall >= 90:
        grade = "A"
        grade_label = "Audit Ready"
        grade_badge = "bg-success"
    elif overall >= 75:
        grade = "B"
        grade_label = "Good Standing"
        grade_badge = "bg-info text-dark"
    elif overall >= 60:
        grade = "C"
        grade_label = "Moderate Risk"
        grade_badge = "bg-warning text-dark"
    else:
        grade = "D"
        grade_label = "Urgent Action Required"
        grade_badge = "bg-danger"

    # A company that holds no records yet has nothing to score: the pillars above would read
    # 100% by default, so the pages show "Not scored yet" instead of an unearned Grade A.
    records_held = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id, DR.deleted_at == None,  # noqa: E711
    ).scalar() or 0
    scored = records_held > 0
    if not scored:
        grade, grade_label, grade_badge = "-", "Not scored yet", "bg-secondary"

    recommendations = []
    if not scored:
        recommendations.append("Add your first records (one at a time or by CSV import) to get a score.")
    if policy_coverage < 100:
        recommendations.append("Assign retention categories to all unassigned records to achieve 100% Policy Coverage.")
    if overdue_count > 0:
        recommendations.append(f"Review and execute disposal on {overdue_count} overdue records to restore Retention SLA.")
    if processor_governance < 100:
        recommendations.append("Ensure Data Processing Agreements (DPAs) and processor sync statuses are documented.")
    if safeguards_score < 100 and dual_approval_cats == 0:
        recommendations.append("Enable Dual-Signature safeguards on sensitive policy categories.")
    if not recommendations:
        recommendations.append("All four areas are in good standing. Keep reviewing records as their dates come up.")

    return {
        "scored": scored,
        "overall_score": overall,
        "grade": grade,
        "grade_label": grade_label,
        "status_label": grade_label,
        "grade_badge": grade_badge,
        "audit_date": today.strftime("%B %d, %Y"),
        "pillars": {
            "policy_coverage": {"score": policy_coverage},
            "retention_sla": {"score": retention_sla},
            "processor_governance": {"score": processor_governance},
            "safeguards_oversight": {"score": safeguards_score},
            "safeguards_score": {"score": safeguards_score},
        },
        "recommendations": recommendations,
        "overdue_count": overdue_count,
        "total_active_records": total_active_records,
    }


def upcoming_deadlines(db: Session, org_id: int, limit: int = 15) -> list:
    """Records whose deletion date is within the due-soon window or already passed.
    P2 fix: single JOIN query instead of N+1 sub-queries per record.
    """
    from sqlalchemy.orm import aliased
    today = business_today()
    window = review_window_days(db, org_id)

    # Single JOIN query — eliminates the N+1 pattern
    DC = aliased(DataCategory)
    rows = db.query(DataRecord, DC).outerjoin(
        DC, DC.id == DataRecord.category_id
    ).filter(
        DataRecord.organization_id == org_id,
        DataRecord.status.in_(["active", "due_review", "disposal_requested"]),
        DataRecord.legal_hold == False,  # noqa: E712
        DataRecord.deleted_at == None,
        DataRecord.retention_end_date != None,
        DataRecord.retention_end_date <= today + timedelta(days=window),
    ).order_by(DataRecord.retention_end_date.asc()).limit(limit).all()

    result = []
    for r, cat in rows:
        days_rem = (r.retention_end_date - today).days if r.retention_end_date else None
        result.append({
            "id": r.id,
            "record_id": r.id,
            "reference": r.record_reference,
            "category": cat.name if cat else "—",
            "processor_name": r.processor_name or (cat.processor_name if cat else None) or "In-House (Controller)",
            "processing_role": cat.processing_role if cat else "controller",
            "retention_end_date": r.retention_end_date.isoformat() if r.retention_end_date else None,
            "due_date": r.retention_end_date.strftime("%d %b %Y") if r.retention_end_date else "—",
            "days_remaining": days_rem,
            "days_left": days_rem,
            "status": r.status,
        })
    return result


# ═══════════════════════════════════════════════════════════════════════════
#   Reports Library 
# ═══════════════════════════════════════════════════════════════════════════

def build_compliance_report(db: Session, org_id: int, year: int) -> dict:
    """
    Annual Compliance Report builder. Summarises the compliance posture for a
    year: categories, records by status, disposals by method, and audit volume.
    
    """
    DC = DataCategory
    DR = DataRecord

    # Disposals by method
    from sqlalchemy import extract
    by_method = {"delete": 0, "anonymise": 0, "archive": 0}
    rows = db.query(
        DC.disposal_method, func.count(DR.id)
    ).join(DC, DC.id == DR.category_id).filter(
        DR.organization_id == org_id,
        DR.status == "disposed",
        extract("year", DR.disposed_at) == year,
    ).group_by(DC.disposal_method).all()
    for method, cnt in rows:
        if method in by_method:
            by_method[method] = cnt

    # Audit count
    audit_count = db.query(func.count(AuditLog.id)).filter(
        AuditLog.organization_id == org_id,
        extract("year", AuditLog.created_at) == year,
    ).scalar() or 0

    total_categories = db.query(func.count(DC.id)).filter(
        DC.organization_id == org_id, DC.deleted_at == None
    ).scalar() or 0

    active_records = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id,
        DR.status != "disposed",
        DR.deleted_at == None,
    ).scalar() or 0

    on_legal_hold = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id,
        DR.legal_hold == True,
        DR.deleted_at == None,
    ).scalar() or 0

    return {
        "year": year,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_categories": total_categories,
        "active_records": active_records,
        "disposed_by_method": by_method,
        "disposed_total": sum(by_method.values()),
        "on_legal_hold": on_legal_hold,
        "audit_events": audit_count,
    }


def compliance_report_to_csv_rows(report: dict, title: str = "Annual Compliance Report") -> list:
    """Flatten the report into CSV rows (header + key/value lines) for export."""
    rows = [[title]]
    rows.append(["Year", report["year"]])
    rows.append(["Generated at", report["generated_at"]])
    rows.append([])
    rows.append(["Metric", "Value"])
    rows.append(["Total active categories", report["total_categories"]])
    rows.append(["Active records", report["active_records"]])
    rows.append(["Records on legal hold", report["on_legal_hold"]])
    rows.append(["Disposed (delete)", report["disposed_by_method"]["delete"]])
    rows.append(["Disposed (anonymise)", report["disposed_by_method"]["anonymise"]])
    rows.append(["Disposed (archive)", report["disposed_by_method"]["archive"]])
    rows.append(["Disposed total", report["disposed_total"]])
    rows.append(["Audit events", report["audit_events"]])
    return rows


# Backward-compatibility aliases 
def build_ndpr_report(db: Session, org_id: int, year: int) -> dict:
    return build_compliance_report(db, org_id, year)


def ndpr_report_to_csv_rows(report: dict, title: str = "NDPR Annual Compliance Report") -> list:
    return compliance_report_to_csv_rows(report, title)


# ═══════════════════════════════════════════════════════════════════════════
#   Onboarding Checklist 
# ═══════════════════════════════════════════════════════════════════════════

def org_onboarding_checklist(db: Session, org_id: int) -> list:
    """
    5-step guided onboarding checklist for new admins. Each step has a
    'completed' bool determined by live data queries.
    """
    DC = DataCategory
    DR = DataRecord
    from app.models import Organization

    org = db.query(Organization).filter(Organization.id == org_id).first()

    cat_count = db.query(func.count(DC.id)).filter(
        DC.organization_id == org_id, DC.deleted_at == None
    ).scalar() or 0

    record_count = db.query(func.count(DR.id)).filter(
        DR.organization_id == org_id, DR.deleted_at == None
    ).scalar() or 0

    user_count = db.query(func.count(User.id)).filter(
        User.organization_id == org_id, User.deleted_at == None
    ).scalar() or 0

    has_dpo = db.query(User).filter(
        User.organization_id == org_id,
        User.role == "dpo",
        User.deleted_at == None,
    ).first() is not None

    return [
        {
            "step": 1,
            "title": "Organisation registered",
            "description": "Your organisation profile is set up.",
            "completed": org is not None,
            "link": "/settings",
        },
        {
            "step": 2,
            "title": "Data categories configured",
            "description": f"You have {cat_count} categories. Review or add more to match your processing activities.",
            "completed": cat_count >= 3,
            "link": "/categories",
        },
        {
            "step": 3,
            "title": "First data record created",
            "description": "Create at least one data record to start tracking retention.",
            "completed": record_count > 0,
            "link": "/records",
        },
        {
            "step": 4,
            "title": "Invite team members",
            "description": f"You have {user_count} user(s). Invite colleagues to collaborate.",
            "completed": user_count >= 2,
            "link": "/users",
        },
        {
            "step": 5,
            "title": "Assign a DPO",
            "description": "Designate a Data Protection Officer for escalations and reviews.",
            "completed": has_dpo,
            "link": "/users",
        },
    ]


def sync_onboarding_notifications(db: Session, org_id: int, admin_id: int) -> int:
    """
    Idempotent: create onboarding notifications for incomplete steps.
    Returns count of new notifications created.
    """
    checklist = org_onboarding_checklist(db, org_id)
    created = 0
    for step in checklist:
        if step["completed"]:
            continue
        # Check if notification already exists for this step
        existing = db.query(Notification).filter(
            Notification.organization_id == org_id,
            Notification.recipient_id == admin_id,
            Notification.type == "onboarding",
            Notification.subject == step["title"],
        ).first()  # type: ignore
        if not existing:
            create_notification(db, org_id, admin_id, "onboarding",
                                step["title"], step["description"])
            created += 1
    return created


def dismiss_onboarding_notifications(db: Session, org_id: int, user_id: int) -> int:
    """Mark all onboarding notifications as read for a user."""
    notifications = db.query(Notification).filter(
        Notification.organization_id == org_id,
        Notification.recipient_id == user_id,
        Notification.type == "onboarding",
        Notification.read_at == None,
    ).all()
    count = 0
    for n in notifications:
        n.read_at = datetime.now(timezone.utc).replace(tzinfo=None)
        count += 1
    if count > 0:
        db.commit()
    return count


# ═══════════════════════════════════════════════════════════════════════════
#   Audit Chain Integrity Verification
# ═══════════════════════════════════════════════════════════════════════════

def _audit_row_hash_ok(entry, prev_hash: str) -> bool:
    """Does the stored row_hash match the row's content linked to prev_hash? Accepts the
    current format (with created_at) and the older one without it."""
    import hashlib as _hashlib
    import json as _jj

    details_str = ""
    if entry.details is not None:
        details_str = entry.details if isinstance(entry.details, str) else             _jj.dumps(entry.details, sort_keys=True, ensure_ascii=False)
    payload = "|".join([
        str(entry.organization_id or ""),
        entry.action or "",
        entry.entity_type or "",
        str(entry.entity_id) if entry.entity_id is not None else "",
        str(entry.performed_by) if entry.performed_by is not None else "",
        details_str,
        str(entry.ip_address or ""),
        prev_hash,
    ])
    if entry.row_hash == _hashlib.sha256(payload.encode("utf-8")).hexdigest():
        return True
    created_at_str = entry.created_at.strftime("%Y-%m-%d %H:%M:%S") if entry.created_at else ""
    modern = payload + "|" + created_at_str
    return entry.row_hash == _hashlib.sha256(modern.encode("utf-8")).hexdigest()


def _verify_org_chain(db: Session, org_id: int, limit: int) -> dict:
    """Walk one organisation's most recent `limit` entries, oldest first.

    Each entry must link to the organisation's previous entry. Entries written before the
    ledger was split per organisation (December 2026) linked to the newest entry of *any*
    organisation; such a link is accepted only until the organisation's first per-organisation
    link, so a deleted or edited entry is still caught in both eras."""
    zero = "0" * 64
    rows = list(reversed(
        db.query(AuditLog).filter(AuditLog.organization_id == org_id)
        .order_by(AuditLog.id.desc()).limit(limit).all()
    ))

    def global_previous(entry_id):
        row = db.query(AuditLog.row_hash).filter(AuditLog.id < entry_id).order_by(AuditLog.id.desc()).first()
        return (row[0] if row else None) or zero

    expected = (rows[0].prev_hash or zero) if rows else zero
    from app.core.audit_signing import signature_ok
    legacy_links_allowed = True
    prev_id = None
    verified = 0
    unsigned = 0
    signed_seen = False
    for entry in rows:
        if not entry.row_hash:  # written before row hashes existed
            verified += 1
            continue
        link = entry.prev_hash or zero
        if link == expected:
            # Directly adjacent ids: the global and per-organisation predecessor are the same
            # row, so the link says nothing about which era it is from (and needs no query).
            adjacent = prev_id is not None and prev_id == entry.id - 1
            if legacy_links_allowed and not adjacent and link != global_previous(entry.id):
                legacy_links_allowed = False
        elif not (legacy_links_allowed and link == global_previous(entry.id)):
            return {"ok": False, "verified_count": verified, "first_broken_log_id": entry.id,
                    "unsigned_count": unsigned}
        if not _audit_row_hash_ok(entry, link):
            return {"ok": False, "verified_count": verified, "first_broken_log_id": entry.id,
                    "unsigned_count": unsigned}
        # The hash chain can be recomputed by anyone who can write to the database; the
        # signature cannot. Once entries are signed, an unsigned one after them was stripped.
        if entry.signature or entry.signing_key_id:
            if not signature_ok(entry):
                return {"ok": False, "verified_count": verified, "first_broken_log_id": entry.id,
                        "unsigned_count": unsigned}
            signed_seen = True
        elif signed_seen:
            return {"ok": False, "verified_count": verified, "first_broken_log_id": entry.id,
                    "unsigned_count": unsigned}
        else:
            unsigned += 1  # written before signing began; `python -m app.cli sign-audit-log`
        expected = entry.row_hash
        prev_id = entry.id
        verified += 1
    return {"ok": True, "verified_count": verified, "first_broken_log_id": None, "unsigned_count": unsigned}


def verify_audit_chain(db: Session, org_id: int = None, limit: int = 5000) -> dict:
    """Verify the audit hash chain of one organisation (its most recent `limit` entries), or,
    with org_id None, of every organisation (``broken_organisations`` lists the failures).

    Returns {"ok", "verified_count", "first_broken_log_id", plus the older keys
    "checked" and "broken_at"}."""
    if org_id is not None:
        result = _verify_org_chain(db, org_id, limit)
        broken_orgs = [] if result["ok"] else [org_id]
    else:
        result = {"ok": True, "verified_count": 0, "first_broken_log_id": None, "unsigned_count": 0}
        broken_orgs = []
        for (oid,) in db.query(AuditLog.organization_id).distinct().order_by(AuditLog.organization_id).all():
            part = _verify_org_chain(db, oid, limit)
            result["verified_count"] += part["verified_count"]
            result["unsigned_count"] += part["unsigned_count"]
            if not part["ok"]:
                broken_orgs.append(oid)
                result["ok"] = False
                if result["first_broken_log_id"] is None:
                    result["first_broken_log_id"] = part["first_broken_log_id"]
    result["broken_organisations"] = broken_orgs
    result["checked"] = result["verified_count"]
    result["broken_at"] = result["first_broken_log_id"]
    return result
