"""Job registry. Intake and dispatch run for every organisation that has queued work
(the old global SafeData_tier == 'enterprise' gate is removed; plan entitlements gate
these in Phase 3)."""

import logging

from sqlalchemy.orm import Session

from app.models import Organization
from app.worker.runner import Job

log = logging.getLogger("safedata.worker")


def _retention(db: Session) -> dict:
    from app.engine import run_retention_checks
    from app.models import Organization

    orgs = [o.id for o in db.query(Organization.id).all()]
    failed = 0
    for org_id in orgs:
        try:
            run_retention_checks(db, org_id)
        except Exception:
            db.rollback()
            failed += 1
            log.exception("retention failed for organisation", extra={"org_id": org_id})
    if orgs and failed == len(orgs):
        raise RuntimeError(f"retention failed for all {failed} organisations")
    return {"organisations": len(orgs), "failed": failed}


def _housekeeping(db: Session) -> dict:
    from app.engine import run_housekeeping

    return run_housekeeping(db) or {}


def _backup(db: Session) -> dict:
    from app.backups import backup_database, prune_backups
    from app.core.storage import get_storage

    storage = get_storage()
    result = backup_database(db, storage)
    if result["status"] != "success":
        raise RuntimeError(result.get("message") or "backup failed")
    pruned = prune_backups(db, storage, 30)
    return {"key": result["key"], "size": result["size"], "pruned": pruned}


def _dispatch(db: Session) -> dict:
    from app import enterprise

    return enterprise.process_disposal_dispatches(db, 50)


def _intake(db: Session) -> dict:
    from app import enterprise

    return enterprise.process_intake_queue(db, 100)


def _consent_retry(db: Session) -> dict:
    """Withdrawals that arrived before their record was synced are matched once it exists."""
    from app import enterprise

    return {"matched": enterprise.retry_unmatched_consent_signals(db)}


def _audit_chain(db: Session) -> dict:
    """Verify every organisation's own ledger; only an organisation whose chain broke is told."""
    from app.engine import notify_role, verify_audit_chain

    broken = {}
    verified = 0
    for (org_id,) in db.query(Organization.id).order_by(Organization.id).all():
        result = verify_audit_chain(db, org_id=org_id)
        verified += result.get("verified_count", 0)
        if not result.get("ok"):
            broken[org_id] = result.get("first_broken_log_id")
            notify_role(
                db,
                org_id,
                ["admin", "dpo"],
                "security_alert",
                "CRITICAL: Audit Ledger Tamper Alert",
                f"Cryptographic audit chain verification failed at entry #{broken[org_id]}. "
                "Immediate compliance review required.",
            )
    if broken:
        raise RuntimeError(f"audit chain broken for organisations {sorted(broken)}")
    return {"verified": verified}


def _purge_closed(db: Session) -> dict:
    from app.domain.org.offboarding import purge_closed_organizations

    return purge_closed_organizations(db)


def _restore_drill(db: Session) -> dict:
    """Weekly: restore the newest backup into a scratch database and check it (counts and audit
    chains). Off until RESTORE_DRILL_DATABASE_URL names an empty scratch database."""
    import os

    from app.backups import scheduled_restore_drill
    from app.core.storage import get_storage

    target = os.environ.get("RESTORE_DRILL_DATABASE_URL", "").strip()
    if not target:
        return {"skipped": "RESTORE_DRILL_DATABASE_URL is not set"}
    report = scheduled_restore_drill(db, get_storage(), target)
    if "skipped" in report:
        return report
    if not report["ok"]:
        raise RuntimeError(
            f"restore drill failed for {report['key']}: audit chains "
            f"{'intact' if report['audit_chain_ok'] else 'broken'}, tables {report['tables']}"
        )
    return {"key": report["key"], "tables": len(report["tables"]), "audit_chain_ok": True}


def _subscriptions(db: Session) -> dict:
    """Subscriptions paid online: remind before they end, then past due, then cancelled."""
    from app.core.payments import sweep

    return sweep(db)


def _email(db: Session) -> dict:
    """Send queued mail the page threads could not, and clear out old finished rows."""
    from app.helpers import deliver_due_emails

    return deliver_due_emails(db)


JOBS: list[Job] = [
    Job("retention", 600, _retention),
    Job("housekeeping", 3600, _housekeeping),
    Job("backup", 86400, _backup),
    Job("restore_drill", 7 * 86400, _restore_drill),
    Job("dispatch", 600, _dispatch),
    Job("intake", 300, _intake),
    Job("consent_retry", 900, _consent_retry),
    Job("audit_chain", 21600, _audit_chain),
    Job("purge_closed_organizations", 86400, _purge_closed),
    Job("email", 60, _email),
    Job("subscriptions", 3600, _subscriptions),
]
