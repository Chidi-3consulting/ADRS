"""Who must use two-factor sign-in.

Owners and Administrators, at any scope, hold the keys to a group (people, API keys, settings,
retention runs), so they must use an authenticator app. A session that signed in through
Microsoft or Google leaves the second factor to that provider's own policy. A deployment can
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
    if str(session.get("auth_method") or "password").startswith("sso:"):
        return False
    return role_requires(session.get("roles"))
