"""Signing audit entries with a key the database never holds.

The hash chain (row_hash, prev_hash) shows the rows agree with each other, but anyone who can
write to the database can edit an entry and recompute every later hash. Each entry is also
signed with HMAC-SHA256 under a key from the environment, which they cannot recompute.

AUDIT_SIGNING_KEYS = "k2:<secret>,k1:<older secret>"   the first signs; the rest still verify,
so a key can be rotated without invalidating older entries. When unset, a key is derived from
SECRET_KEY (key id "sk1"); set a separate key in production so the two can be rotated apart."""
import hashlib
import hmac
import os
import re

MIN_SECRET_LENGTH = 32
_KID = re.compile(r"^[A-Za-z0-9_-]{1,16}$")


class SigningKeyError(RuntimeError):
    pass


def keys() -> list[tuple[str, bytes]]:
    """(key id, key), the signing key first."""
    raw = os.getenv("AUDIT_SIGNING_KEYS", "").strip()
    if not raw:
        from app.config import SECRET_KEY
        derived = hmac.new(SECRET_KEY.encode("utf-8"), b"safedata-audit-signing-v1", hashlib.sha256).digest()
        return [("sk1", derived)]
    out: list[tuple[str, bytes]] = []
    for part in raw.split(","):
        kid, sep, secret = part.strip().partition(":")
        if not sep or not _KID.match(kid):
            raise SigningKeyError("AUDIT_SIGNING_KEYS must look like 'k2:<secret>,k1:<older secret>'")
        if len(secret) < MIN_SECRET_LENGTH:
            raise SigningKeyError(f"audit signing key {kid!r} is shorter than {MIN_SECRET_LENGTH} characters")
        if any(kid == k for k, _ in out):
            raise SigningKeyError(f"audit signing key id {kid!r} is listed twice")
        out.append((kid, secret.encode("utf-8")))
    return out


def _message(entry) -> bytes:
    created = entry.created_at.strftime("%Y-%m-%d %H:%M:%S") if entry.created_at else ""
    return f"{entry.id}|{entry.organization_id}|{entry.row_hash or ''}|{created}".encode("utf-8")


def sign(entry) -> None:
    """Needs entry.id, so call after a flush."""
    kid, key = keys()[0]
    entry.signing_key_id = kid
    entry.signature = hmac.new(key, _message(entry), hashlib.sha256).hexdigest()


def signature_ok(entry) -> bool:
    key = dict(keys()).get(entry.signing_key_id or "")
    if key is None or not entry.signature:
        return False
    return hmac.compare_digest(entry.signature, hmac.new(key, _message(entry), hashlib.sha256).hexdigest())
