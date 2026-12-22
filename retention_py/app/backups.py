"""Encrypted database backups written to object storage.
SQLite → iterdump SQL; PostgreSQL → pg_dump custom format (pg_dump 16 is in the Docker image)."""
from __future__ import annotations

import logging
import os
import subprocess
from datetime import timedelta

from cryptography.fernet import Fernet
from sqlalchemy.orm import Session

from app.config import BACKUP_ENCRYPTION_KEY
from app.core.clock import utcnow
from app.models import BackupLog

log = logging.getLogger("safedata.backups")
PREFIX = "backups/"


def _pg_dump_command(url) -> tuple[list[str], dict]:
    """Build pg_dump argv + env; the password travels only in PGPASSWORD, never in argv."""
    env = {**os.environ}
    if url.password:
        env["PGPASSWORD"] = url.password
    safe = url.set(drivername="postgresql")._replace(password=None).render_as_string(hide_password=False)
    return ["pg_dump", "--format=custom", "--no-owner", "--dbname", safe], env


def _dump(db: Session) -> tuple[bytes, str]:
    engine = db.get_bind()
    if engine.dialect.name == "sqlite":
        raw = engine.raw_connection()
        try:
            return ("\n".join(raw.iterdump()) + "\n").encode("utf-8"), "sqlite.sql"
        finally:
            raw.close()
    if engine.dialect.name == "postgresql":
        cmd, env = _pg_dump_command(engine.url)
        try:
            out = subprocess.run(cmd, check=True, capture_output=True, timeout=1800, env=env)
        except subprocess.CalledProcessError as exc:
            tail = (exc.stderr or b"").decode("utf-8", errors="replace")[-2000:]
            raise RuntimeError(f"pg_dump failed (exit {exc.returncode}): {tail}") from None
        except subprocess.TimeoutExpired:
            raise RuntimeError("pg_dump timed out after 1800s") from None
        return out.stdout, "pgdump"
    raise RuntimeError(f"backups not supported for dialect {engine.dialect.name}")


def backup_database(db: Session, storage) -> dict:
    key = ""
    try:
        data, ext = _dump(db)
        if BACKUP_ENCRYPTION_KEY:
            data, ext = Fernet(BACKUP_ENCRYPTION_KEY.encode()).encrypt(data), ext + ".enc"
        key = f"{PREFIX}SafeData_backup_{utcnow():%Y%m%d_%H%M%S}.{ext}"
        storage.put(key, data, "application/octet-stream")
        db.add(BackupLog(filename=key, size_bytes=len(data), status="success"))
        db.commit()
        return {"status": "success", "key": key, "size": len(data), "message": None}
    except Exception as exc:
        db.rollback()
        log.exception("backup failed")
        db.add(BackupLog(filename=key or "unknown", size_bytes=None, status="failed", message=str(exc)[:500]))
        db.commit()
        return {"status": "failed", "key": key, "size": 0, "message": str(exc)}


def prune_backups(db: Session, storage, days: int = 30) -> int:
    cutoff = utcnow() - timedelta(days=days)
    removed = 0
    for key, modified in storage.list(PREFIX):
        if modified < cutoff:
            storage.delete(key)
            removed += 1
    db.query(BackupLog).filter(BackupLog.created_at < cutoff).delete()
    db.commit()
    return removed


# ── Restoring ──────────────────────────────────────────────────────────────────

DRILL_TABLES = ("organizations", "users", "memberships", "data_categories", "data_records", "audit_log")


class RestoreError(RuntimeError):
    pass


def latest_backup(storage) -> str | None:
    keys = [k for k, _ in storage.list(PREFIX)]
    return max(keys) if keys else None


def load_backup(storage, key: str) -> tuple[bytes, str]:
    """The backup's bytes, decrypted, and its kind ("sqlite.sql" or "pgdump")."""
    try:
        data = storage.get(key)
    except (FileNotFoundError, KeyError) as exc:
        raise RestoreError(f"Backup {key} not found") from exc
    except Exception as exc:  # object stores raise their own "no such key"
        if "NoSuchKey" in type(exc).__name__ or "404" in str(exc):
            raise RestoreError(f"Backup {key} not found") from exc
        raise
    kind = key.rsplit("/", 1)[-1].split(".", 1)[-1]
    if kind.endswith(".enc"):
        if not BACKUP_ENCRYPTION_KEY:
            raise RestoreError("This backup is encrypted; set BACKUP_ENCRYPTION_KEY to the key it was made with")
        from cryptography.fernet import InvalidToken

        try:
            data = Fernet(BACKUP_ENCRYPTION_KEY.encode()).decrypt(data)
        except InvalidToken:
            raise RestoreError("BACKUP_ENCRYPTION_KEY is not the key this backup was made with") from None
        kind = kind[: -len(".enc")]
    if kind not in ("sqlite.sql", "pgdump"):
        raise RestoreError(f"Unknown backup kind: {kind}")
    return data, kind


def _has_tables(engine) -> bool:
    from sqlalchemy import inspect

    return bool(inspect(engine).get_table_names())


def restore_into(data: bytes, kind: str, target_url: str) -> None:
    """Restore into an EMPTY database at target_url; refuses one that already has tables."""
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    url = make_url(target_url)
    engine = create_engine(url)
    try:
        if _has_tables(engine):
            raise RestoreError("The target database must be empty: restore into a new database, then switch over")
        if kind == "sqlite.sql":
            if url.get_backend_name() != "sqlite":
                raise RestoreError("A SQLite backup restores only into SQLite")
            raw = engine.raw_connection()
            try:
                raw.executescript(data.decode("utf-8"))
                raw.commit()
            finally:
                raw.close()
            return
        if url.get_backend_name() != "postgresql":
            raise RestoreError("A PostgreSQL backup restores only into PostgreSQL")
        env = {**os.environ}
        if url.password:
            env["PGPASSWORD"] = url.password
        safe = url.set(drivername="postgresql")._replace(password=None).render_as_string(hide_password=False)
        try:
            subprocess.run(["pg_restore", "--no-owner", "--no-privileges", "--exit-on-error", "--dbname", safe],
                           input=data, check=True, capture_output=True, timeout=3600, env=env)
        except subprocess.CalledProcessError as exc:
            tail = (exc.stderr or b"").decode("utf-8", errors="replace")[-2000:]
            raise RestoreError(f"pg_restore failed (exit {exc.returncode}): {tail}") from None
        except FileNotFoundError:
            raise RestoreError("pg_restore is not installed here; run this inside the SafeData Docker image") from None
    finally:
        engine.dispose()


def restore_drill(live_db: Session, storage, key: str, target_url: str) -> dict:
    """Restore a backup into a scratch database, then compare row counts with the live database
    and verify the restored audit log. ok = it restored, holds organisations, and its audit
    chains are intact."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    data, kind = load_backup(storage, key)
    restore_into(data, kind, target_url)
    engine = create_engine(target_url)
    try:
        tables = {}
        with engine.connect() as conn:
            for t in DRILL_TABLES:
                restored = conn.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()  # noqa: S608 (fixed names)
                live = live_db.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()  # noqa: S608
                tables[t] = {"live": live, "restored": restored}
        from app.engine import verify_audit_chain

        session = sessionmaker(bind=engine)()
        try:
            chain = verify_audit_chain(session, org_id=None, limit=10**9)
        finally:
            session.close()
    finally:
        engine.dispose()
    ok = tables["organizations"]["restored"] > 0 and chain["ok"]
    return {"ok": ok, "key": key, "tables": tables, "audit_chain_ok": chain["ok"],
            "broken_organisations": chain.get("broken_organisations", [])}


# ── Weekly restore drill (worker job "restore_drill") ──

# A table the drill keeps in its scratch database. The drill only ever empties a database that
# holds this table, so a wrong RESTORE_DRILL_DATABASE_URL can never wipe a real one.
SCRATCH_MARKER = "safedata_restore_drill_scratch"


def same_database(a: str, b: str) -> bool:
    """True when two database URLs name the same database on the same server."""
    from sqlalchemy.engine import make_url

    def norm(u):
        u = make_url(u)
        return (u.get_backend_name(), u.host, u.port, (u.database or "").replace("\\", "/").lower())

    return norm(a) == norm(b)


def _empty_scratch(engine) -> None:
    """Drop everything in a scratch database the drill marked as its own."""
    from sqlalchemy import MetaData, inspect, text

    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            views = conn.execute(text("SELECT viewname FROM pg_views WHERE schemaname = 'public'")).scalars().all()
            for v in views:
                conn.execute(text(f'DROP VIEW IF EXISTS "{v}" CASCADE'))
            for t in inspect(conn).get_table_names():
                conn.execute(text(f'DROP TABLE IF EXISTS "{t}" CASCADE'))
            seqs = conn.execute(
                text("SELECT sequence_name FROM information_schema.sequences WHERE sequence_schema = 'public'")
            ).scalars().all()
            for s in seqs:
                conn.execute(text(f'DROP SEQUENCE IF EXISTS "{s}" CASCADE'))
            types = conn.execute(
                text(
                    "SELECT t.typname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
                    "WHERE n.nspname = 'public' AND t.typtype = 'e'"
                )
            ).scalars().all()
            for ty in types:
                conn.execute(text(f'DROP TYPE IF EXISTS "{ty}" CASCADE'))
        return
    md = MetaData()
    md.reflect(bind=engine)
    md.drop_all(bind=engine)


def scheduled_restore_drill(live_db: Session, storage, target_url: str) -> dict:
    """Restore the newest backup into the scratch database and compare it with the live one.

    The scratch database must be empty the first time, or hold the drill's marker table from an
    earlier run; a database with other tables and no marker is refused, never emptied. Returns
    restore_drill's report, or {"skipped": reason} when there is no backup yet."""
    from sqlalchemy import create_engine, inspect, text

    live_url = live_db.get_bind().url.render_as_string(hide_password=False)
    if same_database(target_url, live_url):
        raise RestoreError("RESTORE_DRILL_DATABASE_URL names the live database; give it a scratch database")
    key = latest_backup(storage)
    if not key:
        return {"skipped": "no backup yet"}
    engine = create_engine(target_url)
    try:
        names = set(inspect(engine).get_table_names())
        if names and SCRATCH_MARKER not in names:
            raise RestoreError(
                "The restore drill's scratch database holds tables it did not put there; "
                "point RESTORE_DRILL_DATABASE_URL at an empty database"
            )
        if names:
            _empty_scratch(engine)
    finally:
        engine.dispose()
    report = restore_drill(live_db, storage, key, target_url)
    engine = create_engine(target_url)
    try:
        with engine.begin() as conn:
            conn.execute(text(f"CREATE TABLE IF NOT EXISTS {SCRATCH_MARKER} (note VARCHAR(80))"))
    finally:
        engine.dispose()
    return report
