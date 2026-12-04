"""Audit entries are signed with a key kept outside the database.

A plain hash chain only proves the rows agree with each other: someone who can write to the
database can change an entry and recompute every later hash. A signature (HMAC-SHA256 with a
key the database never holds) cannot be recomputed without that key."""
import hashlib
from argparse import Namespace

import pytest

from app import cli
from app.core import audit_signing
from app.engine import verify_audit_chain
from app.helpers import log_audit
from app.models import AuditLog, Organization


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("AUDIT_SIGNING_KEYS", "k2:" + "b" * 48)


def _write(db, n, org_id=1):
    for i in range(n):
        log_audit(db, org_id, f"action_{i}", "record", i, None, {"i": i}, "10.0.0.1")
    return db.query(AuditLog).filter_by(organization_id=org_id).order_by(AuditLog.id).all()


def _rehash(entry, prev_hash):
    """What someone with database access (but no key) can recompute."""
    import json
    details = json.dumps(entry.details, sort_keys=True, ensure_ascii=False) if entry.details is not None else ""
    payload = "|".join([str(entry.organization_id), entry.action, entry.entity_type,
                        str(entry.entity_id) if entry.entity_id is not None else "",
                        str(entry.performed_by) if entry.performed_by is not None else "",
                        details, entry.ip_address or "", prev_hash, entry.created_at.strftime("%Y-%m-%d %H:%M:%S")])
    return hashlib.sha256(payload.encode()).hexdigest()


def _rewrite_from(db, rows, index, **changes):
    """Change rows[index] and re-chain everything after it, as a database attacker would."""
    for k, v in changes.items():
        setattr(rows[index], k, v)
    prev = rows[index - 1].row_hash if index else "0" * 64
    for entry in rows[index:]:
        entry.prev_hash = prev
        entry.row_hash = _rehash(entry, prev)
        prev = entry.row_hash
    db.commit()


def test_new_entries_are_signed(db):
    (row,) = _write(db, 1)
    assert row.signing_key_id == "k2" and len(row.signature) == 64
    assert audit_signing.signature_ok(row)


def test_a_rechained_edit_is_caught(db):
    rows = _write(db, 4)
    _rewrite_from(db, rows, 1, details={"i": "changed"})
    # the plain chain is self-consistent again ...
    assert all(r.row_hash == _rehash(r, r.prev_hash) for r in rows)
    # ... but the signatures no longer match
    result = verify_audit_chain(db, org_id=1)
    assert result["ok"] is False and result["first_broken_log_id"] == rows[1].id


def test_removing_signatures_is_caught(db):
    rows = _write(db, 3)
    rows[2].signature = rows[2].signing_key_id = None
    db.commit()
    assert verify_audit_chain(db, org_id=1)["ok"] is False


def test_an_unknown_key_is_caught(db):
    rows = _write(db, 2)
    rows[1].signing_key_id = "nope"
    db.commit()
    assert verify_audit_chain(db, org_id=1)["first_broken_log_id"] == rows[1].id


def test_keys_can_be_rotated(db, monkeypatch):
    _write(db, 2)
    monkeypatch.setenv("AUDIT_SIGNING_KEYS", "k3:" + "c" * 48 + ",k2:" + "b" * 48)
    rows = _write(db, 1)
    assert rows[-1].signing_key_id == "k3"
    assert verify_audit_chain(db, org_id=1)["ok"] is True
    monkeypatch.setenv("AUDIT_SIGNING_KEYS", "k3:" + "c" * 48)  # the old key thrown away
    assert verify_audit_chain(db, org_id=1)["ok"] is False


def test_older_unsigned_entries_are_counted_not_failed(db, monkeypatch):
    rows = _write(db, 2)
    for r in rows:
        r.signature = r.signing_key_id = None
    db.commit()
    _write(db, 1)
    result = verify_audit_chain(db, org_id=1)
    assert result["ok"] is True and result["unsigned_count"] == 2


def test_the_key_is_derived_from_the_secret_key_when_not_set(db, monkeypatch):
    monkeypatch.delenv("AUDIT_SIGNING_KEYS")
    (row,) = _write(db, 1)
    assert row.signing_key_id == "sk1" and verify_audit_chain(db, org_id=1)["ok"] is True


@pytest.mark.parametrize("raw", ["no-colon", "k1:short", ":" + "a" * 48, "k1:" + "a" * 48 + ",k1:" + "b" * 48])
def test_bad_key_settings_are_refused(monkeypatch, raw):
    monkeypatch.setenv("AUDIT_SIGNING_KEYS", raw)
    with pytest.raises(audit_signing.SigningKeyError):
        audit_signing.keys()


# ── signing what was written before ──

def test_sign_audit_log_signs_intact_chains_only(db):
    org2 = Organization(name="Two", slug="two", primary_domain="two.test", country="GB", tier="core", status="active")
    db.add(org2)
    db.commit()
    good = _write(db, 3)
    bad = _write(db, 3, org_id=org2.id)
    for r in good + bad:
        r.signature = r.signing_key_id = None
    bad[1].details = {"i": "tampered"}  # plain chain broken
    db.commit()

    assert cli.cmd_sign_audit_log(Namespace()) == 1  # reports the broken organisation
    db.expire_all()
    assert all(r.signature for r in db.query(AuditLog).filter_by(organization_id=1))
    assert not any(r.signature for r in db.query(AuditLog).filter_by(organization_id=org2.id))
    result = verify_audit_chain(db, org_id=1)
    assert result["ok"] is True and result["unsigned_count"] == 0


def test_sign_audit_log_is_repeatable(db):
    _write(db, 2)
    assert cli.cmd_sign_audit_log(Namespace()) == 0
    assert cli.cmd_sign_audit_log(Namespace()) == 0
    assert verify_audit_chain(db, org_id=1)["ok"] is True


def test_audit_page_warns_about_unsigned_entries(client, db, login_as, make_user):
    rows = _write(db, 2)
    for r in rows:
        r.signature = r.signing_key_id = None
    db.commit()
    login_as(client, make_user("owner"))
    page = client.get("/audit").text
    assert "not signed" in page
