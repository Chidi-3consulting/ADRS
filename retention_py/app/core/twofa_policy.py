"""Who must use two-factor sign-in.

Owners and Administrators, at any scope, hold the keys to a group (people, API keys, settings,
retention runs), so they must use an authenticator app, also when they sign in through
Microsoft or Google (decision 2026-12-14). A deployment can
switch the rule off with SAFEDATA_REQUIRE_ADMIN_2FA=0 (the test suite does)."""

import os

ENFORCED_ROLES = frozenset({"owner", "admin"})


def enforced() -> bool:
    return os.environ.get("SAFEDATA_REQUIRE_ADMIN_2FA", "1").strip() != "0"


def role_requires(roles) -> bool:
    return enforced() and bool(ENFORCED_ROLES & set(roles or ()))


def must_set_up(session: dict) -> bool:
    if session.get("twofa_enabled"):
        return False
    return role_requires(session.get("roles"))
