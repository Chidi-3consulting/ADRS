"""SafeData's own legal documents: their version, review state, 3Consulting's details and the
subprocessors.

LEGAL_VERSION changes whenever the Terms, Privacy Notice or DPA change materially; a new
organisation records the version it accepted. Until a lawyer has reviewed the drafts the pages
say so (set LEGAL_DOCS_REVIEWED=1 once they have been).

3Consulting's details and the providers that hold data are server settings, read when the app
starts, so nothing in the templates is edited at go-live:

    COMPANY_LEGAL_NAME, COMPANY_RC_NUMBER, COMPANY_ADDRESS, COMPANY_TIN   the registered company
    SUPPORT_EMAIL, PRIVACY_EMAIL, SECURITY_EMAIL                          where people write
    DPO_NAME, NDPC_REGISTRATION_NUMBER                                    named only when set
    HOSTING_PROVIDER(_LOCATION), BACKUP_PROVIDER(_LOCATION),
    EMAIL_PROVIDER(_LOCATION)                                             the subprocessors list

``python -m app.core.golive`` lists what is still unset (Documents/launch/09_GO_LIVE.md).
"""

import os
import re
from dataclasses import dataclass

LEGAL_VERSION = "2026-12-05"
COMPANY_COUNTRY = "Nigeria"
_EMAIL_RE = re.compile(r"^[^@\s<>\"']{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")


def _value(name: str, default: str = "", environ=None, email: bool = False) -> str:
    env = os.environ if environ is None else environ
    value = " ".join((env.get(name) or "").split())[:300]  # one line, whatever was pasted
    if email and value and not _EMAIL_RE.match(value):
        value = ""
    return value or default


def details(environ=None) -> dict:
    """3Consulting's details, with today's working defaults where a setting is empty."""
    return {
        "company": _value("COMPANY_LEGAL_NAME", "3Consulting Limited", environ),
        "rc_number": _value("COMPANY_RC_NUMBER", "", environ),
        "address": _value("COMPANY_ADDRESS", "", environ),
        "tin": _value("COMPANY_TIN", "", environ),
        "support_email": _value("SUPPORT_EMAIL", "support@safedata.3consult-ng.com", environ, email=True),
        "privacy_email": _value("PRIVACY_EMAIL", "privacy@safedata.3consult-ng.com", environ, email=True),
        "security_email": _value("SECURITY_EMAIL", "security@safedata.3consult-ng.com", environ, email=True),
        "dpo_name": _value("DPO_NAME", "", environ),
        "ndpc_number": _value("NDPC_REGISTRATION_NUMBER", "", environ),
    }


_D = details()
COMPANY = _D["company"]
COMPANY_RC_NUMBER = _D["rc_number"]
COMPANY_ADDRESS = _D["address"]
COMPANY_TIN = _D["tin"]
SUPPORT_EMAIL = _D["support_email"]
PRIVACY_EMAIL = _D["privacy_email"]
SECURITY_EMAIL = _D["security_email"]
DPO_NAME = _D["dpo_name"]
NDPC_NUMBER = _D["ndpc_number"]


def record_acceptance(user) -> None:
    """The person accepted the current Terms of Service and read the Privacy Notice (sign-up, or
    joining by invitation). The caller commits."""
    from app.core.clock import utcnow

    user.terms_version = LEGAL_VERSION
    user.terms_accepted_at = utcnow()


def reviewed() -> bool:
    return os.environ.get("LEGAL_DOCS_REVIEWED", "").strip() == "1"


def seller_lines(environ=None) -> list:
    """The company block for receipts: name, address, RC and TIN, whichever are set."""
    d = details(environ)
    lines = [d["company"]]
    if d["address"]:
        lines.append(d["address"])
    if d["rc_number"]:
        lines.append(f"RC {d['rc_number']}")
    if d["tin"]:
        lines.append(f"TIN {d['tin']}")
    return lines


@dataclass(frozen=True)
class Subprocessor:
    name: str
    purpose: str
    location: str
    confirmed: bool = True


def subprocessors(environ=None) -> tuple:
    """The current list. A row whose provider has not been chosen yet shows 'to be confirmed'
    until its two settings are filled. Keep in step with the deployment and the DPA."""
    env = os.environ if environ is None else environ

    def row(setting: str, fallback: str, purpose: str, default_location: str, default_confirmed: bool):
        name = _value(setting, "", env)
        location = _value(setting + "_LOCATION", "", env)
        if name:
            return Subprocessor(name, purpose, location or "To be confirmed", bool(location))
        return Subprocessor(fallback, purpose, default_location, default_confirmed)

    rows = [
        row(
            "HOSTING_PROVIDER",
            "Render Services, Inc.",
            "Application hosting and managed PostgreSQL database",
            "Frankfurt, Germany (EU)",
            True,
        ),
        row(
            "BACKUP_PROVIDER",
            "Object storage provider",
            "Encrypted backups and uploaded evidence files",
            "EU region",
            False,
        ),
        row(
            "EMAIL_PROVIDER",
            "Email delivery provider",
            "Sign-in, verification and retention-notice emails",
            "To be confirmed",
            False,
        ),
    ]
    if _value("SENTRY_DSN", "", env):  # listed only when error reports are switched on
        rows.append(
            Subprocessor(
                "Functional Software, Inc. (Sentry)",
                "Error reports, with personal data removed",
                "Frankfurt, Germany (EU)",
                True,
            )
        )
    rows.append(
        Subprocessor(
            "Flutterwave Technology Solutions Limited",
            "Subscription payments (card and bank details never reach SafeData)",
            "Nigeria",
            True,
        )
    )
    return tuple(rows)


SUBPROCESSORS = subprocessors()
HOSTING_LOCATION = SUBPROCESSORS[0].location  # where the app and database run, for the legal texts
