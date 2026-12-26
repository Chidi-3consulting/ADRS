"""SafeData's own legal documents: their version, review state, contacts and subprocessors.

LEGAL_VERSION changes whenever the Terms, Privacy Notice or DPA change materially; a new
organisation records the version it accepted. Until a lawyer has reviewed the drafts the pages
say so (set LEGAL_DOCS_REVIEWED=1 once they have been)."""

import os
from dataclasses import dataclass

LEGAL_VERSION = "2026-12-05"
COMPANY = "3Consulting Limited"
COMPANY_COUNTRY = "Nigeria"
SUPPORT_EMAIL = "support@safedata.3consult-ng.com"
PRIVACY_EMAIL = "privacy@safedata.3consult-ng.com"
SECURITY_EMAIL = "security@safedata.3consult-ng.com"


def record_acceptance(user) -> None:
    """The person accepted the current Terms of Service and read the Privacy Notice (sign-up, or
    joining by invitation). The caller commits."""
    from app.core.clock import utcnow

    user.terms_version = LEGAL_VERSION
    user.terms_accepted_at = utcnow()


def reviewed() -> bool:
    return os.environ.get("LEGAL_DOCS_REVIEWED", "").strip() == "1"


@dataclass(frozen=True)
class Subprocessor:
    name: str
    purpose: str
    location: str
    confirmed: bool = True


# Keep in step with the deployment (render.yaml) and the DPA. Unconfirmed rows are shown as
# such until the provider is chosen.
SUBPROCESSORS = (
    Subprocessor(
        "Render Services, Inc.", "Application hosting and managed PostgreSQL database", "Frankfurt, Germany (EU)"
    ),
    Subprocessor(
        "Object storage provider", "Encrypted backups and uploaded evidence files", "EU region", confirmed=False
    ),
    Subprocessor(
        "Email delivery provider",
        "Sign-in, verification and retention-notice emails",
        "To be confirmed",
        confirmed=False,
    ),
    Subprocessor(
        "Functional Software, Inc. (Sentry)",
        "Error reports, with personal data removed",
        "Frankfurt, Germany (EU)",
        confirmed=False,
    ),
    Subprocessor(
        "Flutterwave Technology Solutions Limited",
        "Subscription payments (card and bank details never reach SafeData)",
        "Nigeria",
        confirmed=False,
    ),
)
