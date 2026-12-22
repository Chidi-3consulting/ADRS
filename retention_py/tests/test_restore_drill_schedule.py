"""The weekly restore drill: the worker restores the newest backup into a scratch database and
checks it, so a broken backup is found in a week, not on the day it is needed. It never empties
a database it did not mark as its own scratch copy."""

import pytest
from sqlalchemy import create_engine, inspect, text

from app import backups
from app.backups import SCRATCH_MARKER, backup_database, scheduled_restore_drill
from app.core.storage import LocalStorage
from app.worker import jobs as jobs_mod

sqlite_only = pytest.mark.skipif(
    "sqlite" not in str(__import__("app.database", fromlist=["engine"]).engine.url),
    reason="SQLite dumps restore into SQLite",
)


def _url(tmp_path, name="scratch.db"):
    return "sqlite:///" + str(tmp_path / name).replace("\\", "/")


def _tables(url):
    eng = create_engine(url)
    try:
        return set(inspect(eng).get_table_names())
    finally:
        eng.dispose()


def _job():
    return {j.name: j for j in jobs_mod.JOBS}["restore_drill"]


def test_job_is_weekly_and_off_until_configured(db, monkeypatch):
    monkeypatch.delenv("RESTORE_DRILL_DATABASE_URL", raising=False)
    assert _job().interval_seconds == 7 * 86400
    assert _job().fn(db) == {"skipped": "RESTORE_DRILL_DATABASE_URL is not set"}


@sqlite_only
def test_no_backup_yet_is_skipped(db, tmp_path):
    assert scheduled_restore_drill(db, LocalStorage(str(tmp_path / "store")), _url(tmp_path)) == {
        "skipped": "no backup yet"
    }


@sqlite_only
def test_drill_runs_into_an_empty_database_then_again_into_its_own_copy(db, tmp_path):
    storage = LocalStorage(str(tmp_path / "store"))
    backup_database(db, storage)
    first = scheduled_restore_drill(db, storage, _url(tmp_path))
    assert first["ok"] is True
    assert SCRATCH_MARKER in _tables(_url(tmp_path))
    second = scheduled_restore_drill(db, storage, _url(tmp_path))
    assert second["ok"] is True and second["tables"]["organizations"]["restored"] >= 1


@sqlite_only
def test_a_database_with_other_tables_is_never_emptied(db, tmp_path):
    storage = LocalStorage(str(tmp_path / "store"))
    backup_database(db, storage)
    eng = create_engine(_url(tmp_path))
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE customers (id INTEGER)"))
        conn.execute(text("INSERT INTO customers VALUES (1)"))
    eng.dispose()
    with pytest.raises(backups.RestoreError, match="did not put there"):
        scheduled_restore_drill(db, storage, _url(tmp_path))
    assert _tables(_url(tmp_path)) == {"customers"}


def test_the_live_database_is_refused(db, tmp_path):
    live = db.get_bind().url.render_as_string(hide_password=False)
    with pytest.raises(backups.RestoreError, match="live database"):
        scheduled_restore_drill(db, LocalStorage(str(tmp_path / "store")), live)


def test_a_failed_drill_fails_the_job(db, tmp_path, monkeypatch):
    monkeypatch.setenv("RESTORE_DRILL_DATABASE_URL", _url(tmp_path))
    monkeypatch.setattr(
        backups,
        "scheduled_restore_drill",
        lambda *a: {"ok": False, "key": "k", "tables": {}, "audit_chain_ok": False, "broken_organisations": [1]},
    )
    with pytest.raises(RuntimeError, match="restore drill failed"):
        _job().fn(db)


def test_a_good_drill_reports_its_backup(db, tmp_path, monkeypatch):
    monkeypatch.setenv("RESTORE_DRILL_DATABASE_URL", _url(tmp_path))
    monkeypatch.setattr(
        backups,
        "scheduled_restore_drill",
        lambda *a: {"ok": True, "key": "k", "tables": {"organizations": {}}, "audit_chain_ok": True},
    )
    assert _job().fn(db) == {"key": "k", "tables": 1, "audit_chain_ok": True}
