"""SafeData operations CLI: python -m app.cli <command>."""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from datetime import UTC
from getpass import getpass

from alembic.config import Config

from alembic import command

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
log = logging.getLogger("safedata.cli")


def alembic_config(url: str | None = None) -> Config:
    cfg = Config(os.path.join(ROOT, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(ROOT, "alembic"))
    if url:
        cfg.set_main_option("sqlalchemy.url_override", url)
    return cfg


PLAN_KEYS = ("starter", "growth", "enterprise")  # app/core/pricing.py


def cmd_migrate(_args) -> int:
    command.upgrade(alembic_config(), "head")
    return 0


def cmd_adopt_legacy_db(_args) -> int:
    """For databases created by the old import-time create_all: patch legacy columns,
    create any missing tables, verify no drift, then stamp head."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    import app.models  # noqa: F401
    from app.core.legacy_schema import ensure_legacy_columns
    from app.database import Base, engine

    ensure_legacy_columns(engine)
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    if diff:
        log.error("Legacy DB still differs from models; not stamping: %s", diff)
        return 1
    # compare_metadata ignores CHECK constraints, so adopted legacy tables do not get the enum CHECKs.
    log.warning("Adopted legacy tables will not have the enum CHECK constraints (not detected by drift check).")
    # No drift against the FULL current models means the DB is already at head (create_all added
    # any missing tables, incl. job_locks/job_runs). Stamp head; do not upgrade.
    command.stamp(alembic_config(), "head")
    return 0


def cmd_create_admin(args) -> int:
    """Create (or repair) an admin login without going through /register.

    The registration form is the normal path, but it is useless when you are
    locked out: it refuses a domain or email that already exists, and a
    half-finished signup leaves exactly that state. This command is
    idempotent — it reuses an existing organisation, and resets the password
    of an existing user rather than failing.
    """
    import secrets
    from datetime import datetime, timedelta

    from app.auth import hash_password, password_policy_error, record_password_history
    from app.database import SessionLocal
    from app.helpers import is_free_tier_domain, provision_org_categories
    from app.models import Organization, User

    email = args.email.strip().lower()
    if "@" not in email:
        log.error("Not an email address: %s", email)
        return 1
    domain = email.split("@")[-1]

    # Same rule as passenger_wsgi.py: bring the schema to head first (idempotent),
    # so this works on a fresh database and right after a deploy, before any restart.
    if os.environ.get("SAFEDATA_AUTO_MIGRATE", "1") == "1":
        cmd_migrate(None)

    password = args.password or os.getenv("SAFEDATA_ADMIN_PASSWORD") or secrets.token_urlsafe(18)
    generated = not (args.password or os.getenv("SAFEDATA_ADMIN_PASSWORD"))

    policy_err = password_policy_error(password, user_email=email, user_name=args.name or "Administrator")
    if policy_err:
        log.error("Password rejected by policy: %s", policy_err)
        return 1

    db = SessionLocal()
    try:
        free_tier = is_free_tier_domain(domain)
        org = db.query(Organization).filter(Organization.primary_domain == domain).first()
        if org is None:
            now_utc = datetime.utcnow()
            slug_base = re.sub(r"[^a-z0-9]+", "-", (args.org or domain).lower()).strip("-")[:50] or "org"
            slug = slug_base
            for n in range(2, 100):  # slug is unique; a retried run must not collide
                if db.query(Organization).filter(Organization.slug == slug).first() is None:
                    break
                slug = f"{slug_base}-{n}"[:50]
            org = Organization(
                name=args.org or domain,
                slug=slug,
                primary_domain=domain,
                country=args.country,
                tier="enterprise" if free_tier else "core",
                status="active" if free_tier else "trial",
                subscription_status="active" if free_tier else "trial",
                trial_ends_at=None if free_tier else (now_utc + timedelta(days=14)),
            )
            db.add(org)
            db.commit()
            db.refresh(org)
            provision_org_categories(db, org.id, args.country)
            log.info("Created organisation %r (id=%s, tier=%s)", org.name, org.id, org.tier)
        else:
            # An existing 3Consulting org predating the free-tier rule stays on
            # whatever it was sold; only lift it when the domain qualifies.
            if free_tier and (org.tier != "enterprise" or org.status != "active"):
                org.tier, org.status, org.subscription_status = "enterprise", "active", "active"
                org.trial_ends_at = None
                db.commit()
                log.info("Upgraded existing organisation %r to free Enterprise", org.name)
            else:
                log.info("Reusing organisation %r (id=%s, tier=%s)", org.name, org.id, org.tier)

        pwd_hash = hash_password(password)
        user = db.query(User).filter(User.email == email).first()
        verified_now = datetime.now(UTC).replace(tzinfo=None)
        if user is None:
            user = User(
                organization_id=org.id,
                name=args.name or "Administrator",
                email=email,
                password_hash=pwd_hash,
                role="admin",
                is_active=True,
                must_change_password=False,
                email_verified_at=verified_now,
            )
            db.add(user)
            action = "Created"
        else:
            user.password_hash = pwd_hash
            if args.name:
                user.name = args.name
            user.role = "admin"
            user.is_active = True
            user.must_change_password = False
            user.deleted_at = None
            if user.email_verified_at is None:
                user.email_verified_at = verified_now
            action = "Reset"
        db.commit()
        db.refresh(user)
        from app.domain.org.memberships import grant

        grant(db, user.id, user.organization_id, "owner")
        record_password_history(db, user.id, pwd_hash)

        print()
        print(f"{action} SafeData admin")
        print(f"  URL       {os.getenv('APP_URL', 'https://safedata.3consult-ng.com')}/login")
        print(f"  Email     {email}")
        if generated:
            print(f"  Password  {password}")
            print("            (generated — store it now, it is not recoverable)")
        else:
            print("  Password  (as supplied)")
        print(f"  Org       {org.name} — tier={org.tier}, status={org.status}")
        if user.twofa_enabled:
            print("  NOTE      two-factor is enabled on this account; you still need your authenticator.")
        print()
        return 0
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _read_password(email: str, name: str) -> str | None:
    """From SAFEDATA_ADMIN_PASSWORD, else asked for twice (never a command-line argument,
    which would land in the shell history)."""
    from app.auth import password_policy_error

    password = os.getenv("SAFEDATA_ADMIN_PASSWORD")
    if not password:
        password = getpass("Password: ")
        if getpass("Repeat password: ") != password:
            log.error("The passwords do not match.")
            return None
    policy_err = password_policy_error(password, user_email=email, user_name=name)
    if policy_err:
        log.error("Password rejected by policy: %s", policy_err)
        return None
    return password


def _platform_org(db):
    """3Consulting's own organisation: home of the platform staff, never billed."""
    from app.config import PLATFORM_EMAIL_DOMAIN
    from app.domain.org.structure import create_default_entity
    from app.models import Organization

    org = db.query(Organization).filter(Organization.primary_domain == PLATFORM_EMAIL_DOMAIN).first()
    if org is None:
        slug = "3consulting"
        if db.query(Organization).filter(Organization.slug == slug).first() is not None:
            slug = re.sub(r"[^a-z0-9]+", "-", PLATFORM_EMAIL_DOMAIN)[:50]
        org = Organization(
            name="3Consulting",
            slug=slug,
            primary_domain=PLATFORM_EMAIL_DOMAIN,
            country="NG",
            tier="enterprise",
            status="active",
            subscription_status="active",
            billing_mode="internal",
        )
        db.add(org)
        db.commit()
        create_default_entity(db, org)
        log.info("Created the platform organisation %r (id=%s)", org.name, org.id)
    elif org.billing_mode != "internal":
        org.billing_mode = "internal"
        db.commit()
    return org


def cmd_create_platform_owner(args) -> int:
    """Create (or repair) a Platform Owner: 3Consulting staff who run SafeData itself.

    This is the only way to make the first one; there is no web page for it. The account
    belongs to 3Consulting's own organisation and must turn on two-factor sign-in before
    the platform pages open."""
    from app.auth import hash_password, record_password_history
    from app.config import PLATFORM_EMAIL_DOMAIN
    from app.core.clock import utcnow
    from app.core.platform import is_platform_email
    from app.database import SessionLocal
    from app.domain.org.memberships import grant
    from app.models import User

    email = (args.email or "").strip().lower()
    name = args.name or "Platform Owner"
    if not is_platform_email(email):
        log.error("A Platform Owner must use an address at %s (got %s).", PLATFORM_EMAIL_DOMAIN, email)
        return 1
    if os.environ.get("SAFEDATA_AUTO_MIGRATE", "1") == "1":
        cmd_migrate(None)
    password = _read_password(email, name)
    if password is None:
        return 1

    db = SessionLocal()
    try:
        org = _platform_org(db)
        pwd_hash = hash_password(password)
        user = db.query(User).filter(User.email == email).first()
        action = "Reset" if user else "Created"
        if user is None:
            user = User(organization_id=org.id, name=name, email=email, password_hash=pwd_hash, role="admin")
            db.add(user)
        else:
            user.password_hash = pwd_hash
            if args.name:
                user.name = args.name
            user.deleted_at = None
        user.is_active, user.must_change_password = True, False
        user.platform_role = "platform_owner"
        user.email_verified_at = user.email_verified_at or utcnow()
        db.commit()
        grant(db, user.id, user.organization_id, "owner")
        record_password_history(db, user.id, pwd_hash)
        print()
        print(f"{action} Platform Owner {email}")
        print(f"  Sign in at {os.getenv('APP_URL', 'https://safedata.3consult-ng.com')}/login")
        if not user.twofa_enabled:
            print("  Turn on two-factor sign-in (Settings > Two-factor) before the platform pages will open.")
        print()
        return 0
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def cmd_grant_platform_role(args) -> int:
    """Give platform staff a role (super_admin, support), or take it away (none)."""
    from app.config import PLATFORM_EMAIL_DOMAIN
    from app.core.platform import is_platform_email
    from app.database import SessionLocal
    from app.models import User

    email = (args.email or "").strip().lower()
    role = None if args.role == "none" else args.role
    if role not in (None, "platform_owner", "super_admin", "support"):
        log.error("Unknown platform role %s", args.role)
        return 1
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email, User.deleted_at.is_(None)).first()
        if user is None:
            log.error("No SafeData account for %s; invite them to 3Consulting first.", email)
            return 1
        if role is not None and not is_platform_email(email):
            log.error("Platform roles are only for addresses at %s.", PLATFORM_EMAIL_DOMAIN)
            return 1
        if user.platform_role == "platform_owner" and role != "platform_owner":
            others = (
                db.query(User)
                .filter(
                    User.platform_role == "platform_owner",
                    User.id != user.id,
                    User.is_active.is_(True),
                    User.deleted_at.is_(None),
                )
                .count()
            )
            if not others:
                log.error("%s is the last Platform Owner; make another one first.", email)
                return 1
        user.platform_role = role
        user.is_platform_admin = False  # the old flag no longer grants anything
        db.commit()
        log.info("%s now has platform role: %s", email, role or "none")
        return 0
    finally:
        db.close()


def cmd_set_billing_mode(args) -> int:
    """standard (pays), internal (3Consulting's own use) or complimentary (free until a date)."""
    from datetime import date, datetime, timedelta

    from app.core.clock import business_today
    from app.database import SessionLocal
    from app.helpers import log_audit
    from app.models import Organization

    if args.mode not in ("standard", "internal", "complimentary"):
        log.error("Mode must be standard, internal or complimentary.")
        return 1
    db = SessionLocal()
    try:
        key = (args.org or "").strip().lower()
        q = db.query(Organization)
        org = (
            (q.filter(Organization.id == int(key)).first() if key.isdigit() else None)
            or q.filter(Organization.slug == key).first()
            or q.filter(Organization.primary_domain == key).first()
        )
        if org is None:
            log.error("No organisation with id, slug or domain %r.", args.org)
            return 1
        ends_at = None
        if args.mode == "complimentary":
            try:
                last_day = date.fromisoformat(args.until or "")
            except ValueError:
                log.error("Complimentary access needs --until YYYY-MM-DD (the last free day).")
                return 1
            if last_day < business_today():
                log.error("--until is in the past.")
                return 1
            ends_at = datetime.combine(last_day + timedelta(days=1), datetime.min.time())
        if args.mode != "standard" and not (args.reason or "").strip():
            log.error("Say why with --reason (it goes in the audit trail).")
            return 1
        if args.plan not in (None, *PLAN_KEYS):
            log.error("--plan must be one of %s.", ", ".join(PLAN_KEYS))
            return 1
        before = org.billing_mode
        org.billing_mode = args.mode
        if args.mode == "standard":
            org.comp_plan = org.comp_ends_at = org.comp_reason = org.comp_granted_by = None
        else:
            org.comp_plan = args.plan or org.plan
            org.comp_ends_at = ends_at
            org.comp_reason = args.reason.strip()
            org.comp_granted_by = None  # set from the server's command line, not by a signed-in person
        db.commit()
        log_audit(
            db,
            org.id,
            "billing_mode_changed",
            "organization",
            org.id,
            None,
            {
                "from": before,
                "to": args.mode,
                "plan": org.comp_plan,
                "until": args.until,
                "reason": org.comp_reason,
                "via": "cli",
            },
            None,
        )
        log.info("%s: billing mode %s -> %s", org.name, before, args.mode)
        return 0
    finally:
        db.close()


def cmd_set_plan(args) -> int:
    """Move an organisation to a price-list plan (its limits apply at once). Until online
    payment is in, 3Consulting staff do this when a customer pays by invoice."""
    from app.database import SessionLocal
    from app.helpers import log_audit
    from app.models import Organization

    db = SessionLocal()
    try:
        key = (args.org or "").strip().lower()
        q = db.query(Organization)
        org = (
            (q.filter(Organization.id == int(key)).first() if key.isdigit() else None)
            or q.filter(Organization.slug == key).first()
            or q.filter(Organization.primary_domain == key).first()
        )
        if org is None:
            log.error("No organisation matches %r.", args.org)
            return 1
        if not (args.reason or "").strip():
            log.error("Say why with --reason (it goes in the audit trail).")
            return 1
        before, org.plan = org.plan, args.plan
        db.commit()
        log_audit(
            db,
            org.id,
            "plan_changed",
            "organization",
            org.id,
            None,
            {"from": before, "to": args.plan, "reason": args.reason.strip(), "via": "cli"},
            None,
        )
        log.info("%s: plan %s -> %s", org.name, before, args.plan)
        return 0
    finally:
        db.close()


def cmd_sign_audit_log(_args) -> int:
    """Sign audit entries written before signing began. An organisation whose chain is already
    broken is skipped and reported: signing it would vouch for entries that were changed."""
    from app.core.audit_signing import keys, sign
    from app.database import SessionLocal
    from app.engine import _verify_org_chain
    from app.models import AuditLog

    keys()  # a bad AUDIT_SIGNING_KEYS fails here, before anything is written
    db = SessionLocal()
    failed = []
    try:
        org_ids = [o for (o,) in db.query(AuditLog.organization_id).distinct().order_by(AuditLog.organization_id)]
        for org_id in org_ids:
            check = _verify_org_chain(db, org_id, limit=10**9)
            if not check["ok"]:
                failed.append(org_id)
                log.error(
                    "Organisation %s: chain broken at entry %s; not signed. Investigate first.",
                    org_id,
                    check["first_broken_log_id"],
                )
                continue
            rows = (
                db.query(AuditLog)
                .filter(AuditLog.organization_id == org_id, AuditLog.signature.is_(None), AuditLog.row_hash.isnot(None))
                .order_by(AuditLog.id)
                .all()
            )
            for row in rows:
                sign(row)
            db.commit()
            if rows:
                log.info("Organisation %s: signed %s earlier entries.", org_id, len(rows))
        return 1 if failed else 0
    finally:
        db.close()


def _storage():
    from app.core.storage import get_storage

    return get_storage()


def _same_database(a: str, b: str) -> bool:
    from sqlalchemy.engine import make_url

    def norm(u):
        u = make_url(u)
        return (u.get_backend_name(), u.host, u.port, (u.database or "").replace("\\", "/").lower())

    return norm(a) == norm(b)


def cmd_list_backups(_args) -> int:
    from app.backups import PREFIX

    for key, modified in _storage().list(PREFIX):
        print(f"{modified:%Y-%m-%d %H:%M}  {key}")
    return 0


def cmd_restore_backup(args) -> int:
    """Restore a backup into an empty database. Restoring over the live database is refused
    unless --replace-live is given the words I-UNDERSTAND: the safe way is a new database,
    checked, then DATABASE_URL pointed at it."""
    from app.backups import RestoreError, load_backup, restore_into
    from app.database import engine

    live = engine.url.render_as_string(hide_password=False)
    if _same_database(args.target_url, live) and args.replace_live != "I-UNDERSTAND":
        log.error(
            "That is the live database. Restore into a new database instead "
            "(or pass --replace-live I-UNDERSTAND after taking the app offline)."
        )
        return 1
    try:
        data, kind = load_backup(_storage(), args.key)
        restore_into(data, kind, args.target_url)
    except RestoreError as exc:
        log.error("%s", exc)
        return 1
    log.info("Restored %s into the target database.", args.key)
    return 0


def cmd_backup_drill(args) -> int:
    """The monthly restore test: newest backup (or --key) into a scratch database, then counts."""
    from app.backups import RestoreError, latest_backup, restore_drill
    from app.database import SessionLocal

    storage = _storage()
    key = args.key or latest_backup(storage)
    if not key:
        log.error("No backups found.")
        return 1
    db = SessionLocal()
    try:
        report = restore_drill(db, storage, key, args.target_url)
    except RestoreError as exc:
        log.error("%s", exc)
        return 1
    finally:
        db.close()
    print(f"Backup: {report['key']}")
    for table, n in report["tables"].items():
        print(f"  {table:<16} live {n['live']:>8}   restored {n['restored']:>8}")
    chains = "intact" if report["audit_chain_ok"] else f"BROKEN: {report['broken_organisations']}"
    print(f"  audit chains    {chains}")
    print("Restore drill passed." if report["ok"] else "Restore drill FAILED.")
    return 0 if report["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    # Read the same .env as the web app before anything imports app.config,
    # or commands run on the server would silently use a local SQLite file.
    from app.core.envfile import prepare_server_environment

    if prepare_server_environment(ROOT):
        log.debug("Loaded settings from %s", os.path.join(ROOT, ".env"))
    logging.basicConfig(level=logging.INFO)
    p = argparse.ArgumentParser(prog="python -m app.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    sub.add_parser("adopt-legacy-db").set_defaults(fn=cmd_adopt_legacy_db)
    sub.add_parser("list-backups", help="list stored backups, oldest first").set_defaults(fn=cmd_list_backups)
    rb = sub.add_parser("restore-backup", help="restore a backup into an empty database")
    rb.add_argument("--key", required=True, help="backup key, from list-backups")
    rb.add_argument("--target-url", required=True, help="database URL of an EMPTY database")
    rb.add_argument("--replace-live", default="", help="I-UNDERSTAND to allow the live database as the target")
    rb.set_defaults(fn=cmd_restore_backup)
    bd = sub.add_parser("backup-drill", help="restore the newest backup into a scratch database and compare")
    bd.add_argument("--key", default="", help="a particular backup (default: the newest)")
    bd.add_argument("--target-url", required=True, help="database URL of an EMPTY scratch database")
    bd.set_defaults(fn=cmd_backup_drill)

    ca = sub.add_parser("create-admin", help="create or repair an admin login")
    ca.add_argument("--email", required=True, help="admin email; its domain becomes the organisation domain")
    ca.add_argument("--name", default=None, help="display name (default Administrator)")
    ca.add_argument("--org", default=None, help="organisation name (default: the email domain)")
    ca.add_argument("--country", default="NG", help="ISO-3166 alpha-2, drives the seeded category library")
    ca.add_argument(
        "--password", default=None, help="omit to generate one, or set SAFEDATA_ADMIN_PASSWORD to avoid shell history"
    )
    ca.set_defaults(fn=cmd_create_admin)

    po = sub.add_parser(
        "create-platform-owner",
        help="create or repair a Platform Owner (password from SAFEDATA_ADMIN_PASSWORD or a prompt)",
    )
    po.add_argument("--email", required=True, help="an address at PLATFORM_EMAIL_DOMAIN")
    po.add_argument("--name", default=None)
    po.set_defaults(fn=cmd_create_platform_owner)

    gp = sub.add_parser("grant-platform-role", help="give platform staff a role, or none to remove it")
    gp.add_argument("--email", required=True)
    gp.add_argument("--role", required=True, choices=["platform_owner", "super_admin", "support", "none"])
    gp.set_defaults(fn=cmd_grant_platform_role)

    bm = sub.add_parser("set-billing-mode", help="standard, internal or complimentary billing for an organisation")
    bm.add_argument("--org", required=True, help="organisation id, slug or primary domain")
    bm.add_argument("--mode", required=True, choices=["standard", "internal", "complimentary"])
    bm.add_argument("--until", default=None, help="complimentary: last free day, YYYY-MM-DD")
    bm.add_argument("--plan", default=None, choices=PLAN_KEYS, help="plan given while complimentary")
    bm.add_argument("--reason", default=None, help="why (recorded in the audit trail)")
    bm.set_defaults(fn=cmd_set_billing_mode)
    sp = sub.add_parser("set-plan", help="move an organisation to starter, growth or enterprise")
    sp.add_argument("--org", required=True, help="organisation id, slug or primary domain")
    sp.add_argument("--plan", required=True, choices=PLAN_KEYS)
    sp.add_argument("--reason", required=True, help="why, e.g. the invoice it was paid by (audit trail)")
    sp.set_defaults(fn=cmd_set_plan)

    sub.add_parser(
        "sign-audit-log", help="sign audit entries written before signing began (intact chains only)"
    ).set_defaults(fn=cmd_sign_audit_log)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
