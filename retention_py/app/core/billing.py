"""What an organisation may do given how it pays.

exempt    3Consulting's own group (internal) or complimentary access that has not ended
ok        paying, or a trial that has not ended
past_due  a payment failed: everything works, with a banner
locked    trial ended or subscription cancelled: people can still take their data out
          (exports, reports, evidence), manage their profile, switch group and sign out
"""

from datetime import datetime

# Reachable while locked. GET only: reading and taking data out.
LOCKED_READ_PATHS = (
    "/billing",
    "/locked",
    "/profile",
    "/reports",
    "/records/export",
    "/audit/export",
    "/organization/export",
    "/categories/export",
    "/ropa/export",
    "/attachments",
    "/notifications",
)
# Any method: leaving, paying, fixing your own account, moving to another group.
LOCKED_ANY_PATHS = ("/logout", "/profile", "/context/switch", "/verify_email", "/billing")


def billing_state(org, now: datetime) -> str:
    mode = org.billing_mode or "standard"
    if mode == "internal":
        return "exempt"
    if mode == "complimentary" and org.comp_ends_at is not None and org.comp_ends_at > now:
        return "exempt"
    status = org.subscription_status or "trial"
    if status == "cancelled":
        return "locked"
    if status == "trial" and org.trial_ends_at is not None and org.trial_ends_at < now:
        return "locked"
    if status == "past_due":
        return "past_due"
    return "ok"


def allowed_when_locked(path: str, method: str) -> bool:
    def under(prefixes):
        return any(path == p or path.startswith(p + "/") for p in prefixes)

    return under(LOCKED_ANY_PATHS) or (method in ("GET", "HEAD") and under(LOCKED_READ_PATHS))
