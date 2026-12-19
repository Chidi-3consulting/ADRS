"""Production-readiness audit 2026-12-04: a backup is only real once it has been restored.

restore-backup puts a backup into a separate database (never the live one unless told so in
words), and backup-drill does that and compares row counts with the live database, so the
monthly restore test is one command."""
from argparse import Namespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text

from app import backups, cli
from app.backups import backup_database, load_backup, restore_drill, restore_into
from app.core.storage import LocalStorage
from app.models import Organization

sqlite_only = pytest.mark.skipif(
    "sqlite" not in str(__import__("app.database", fromlist=["engine"]).engine.url),
    reason="SQLite dumps restore into SQLite; the PostgreSQL path is tested below",
)


def _url(tmp_path, name="restored.db"):
    return "sqlite:///" + str(tmp_path / name).replace("\\", "/")


def _count(url, table):
    eng = create_engine(url)
    try:
        with eng.connect() as c:
            return c.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()  # noqa: S608 (fixed names)
    finally:
        eng.dispose()


@sqlite_only
def test_a_backup_restores_into_a_new_database(db, tmp_path):
    storage = LocalStorage(str(tmp_path / "store"))
    key = backup_database(db, storage)["key"]
    data, kind = load_backup(storage, key)
    restore_into(data, kind, _url(tmp_path))
    assert _count(_url(tmp_path), "organizations") == db.query(Organization).count()


@sqlite_only
def test_an_encrypted_backup_needs_its_key(db, tmp_path, monkeypatch):
    monkeypatch.setattr(backups, "BACKUP_ENCRYPTION_KEY", Fernet.generate_key().decode())
    storage = LocalStorage(str(tmp_path / "store"))
    key = backup_database(db, storage)["key"]
    assert key.endswith(".enc")
    data, kind = load_backup(storage, key)
    assert kind == "sqlite.sql" and b"CREATE TABLE" in data
    monkeypatch.setattr(backups, "BACKUP_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with pytest.raises(backups.RestoreError, match="key"):
        load_backup(storage, key)


@sqlite_only
def test_restore_refuses_a_database_that_already_has_tables(db, tmp_path):
    storage = LocalStorage(str(tmp_path / "store"))
    data, kind = load_backup(storage, backup_database(db, storage)["key"])
    restore_into(data, kind, _url(tmp_path))
    with pytest.raises(backups.RestoreError, match="empty"):
        restore_into(data, kind, _url(tmp_path))


@sqlite_only
def test_the_drill_compares_counts_with_live(db, tmp_path):
    storage = LocalStorage(str(tmp_path / "store"))
    key = backup_database(db, storage)["key"]
    report = restore_drill(db, storage, key, _url(tmp_path))
    assert report["ok"] is True
    assert report["tables"]["organizations"] == {"live": db.query(Organization).count(),
                                                 "restored": db.query(Organization).count()}


@sqlite_only
def test_cli_will_not_restore_over_the_live_database(db, tmp_path, monkeypatch):
    storage = LocalStorage(str(tmp_path / "store"))
    key = backup_database(db, storage)["key"]
    monkeypatch.setattr(cli, "_storage", lambda: storage)
    live = str(db.get_bind().url)
    assert cli.cmd_restore_backup(Namespace(key=key, target_url=live, replace_live="")) == 1
    assert cli.cmd_restore_backup(Namespace(key=key, target_url=_url(tmp_path), replace_live="")) == 0


@sqlite_only
def test_cli_drill_reports_success(db, tmp_path, monkeypatch, capsys):
    storage = LocalStorage(str(tmp_path / "store"))
    backup_database(db, storage)
    monkeypatch.setattr(cli, "_storage", lambda: storage)
    assert cli.cmd_backup_drill(Namespace(key="", target_url=_url(tmp_path))) == 0
    assert "Restore drill passed" in capsys.readouterr().out


def test_unknown_backup_is_a_clear_error(tmp_path):
    with pytest.raises(backups.RestoreError, match="not found"):
        load_backup(LocalStorage(str(tmp_path)), "backups/nope.sqlite.sql")


# ── PostgreSQL (CI): the real production path, pg_dump -> pg_restore into a scratch database ──

def _pg_scratch():
    import shutil

    from app.database import engine

    if engine.dialect.name != "postgresql" or not shutil.which("pg_restore"):
        return None
    return engine.url.set(database=engine.url.database + "_restore_drill")


def test_postgres_backup_restores_and_passes_the_drill(db, tmp_path):
    scratch = _pg_scratch()
    if scratch is None:
        pytest.skip("needs PostgreSQL with pg_restore (runs in CI)")
    from app.database import engine

    admin = create_engine(engine.url, isolation_level="AUTOCOMMIT")
    name = scratch.database
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        c.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        storage = LocalStorage(str(tmp_path / "store"))
        key = backup_database(db, storage)["key"]
        report = restore_drill(db, storage, key, scratch.render_as_string(hide_password=False))
        assert report["ok"] is True
        assert report["tables"]["organizations"]["restored"] == db.query(Organization).count()
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
