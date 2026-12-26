"""The go-live check: what 3Consulting still has to give before the first paying customer.

    python -m app.core.golive

prints one line per item and exits with 1 while anything required is missing. Each item is a
server setting; Documents/launch/09_GO_LIVE.md explains them.
"""

import os
import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class Item:
    group: str
    label: str
    ok: bool
    required: bool = True
    note: str = ""


def _set(env, *names) -> bool:
    return all((env.get(n) or "").strip() for n in names)


def report(environ=None) -> list:
    env = os.environ if environ is None else environ
    company = [
        ("COMPANY_LEGAL_NAME", "Registered company name, as on the CAC certificate", True),
        ("COMPANY_RC_NUMBER", "RC number (company registration number)", True),
        ("COMPANY_ADDRESS", "Registered office address", True),
        ("COMPANY_TIN", "Tax identification number (TIN), printed on receipts", True),
        ("SUPPORT_EMAIL", "Support address (default support@safedata.3consult-ng.com must exist if left)", False),
        ("PRIVACY_EMAIL", "Privacy address (default privacy@safedata.3consult-ng.com must exist if left)", False),
        ("SECURITY_EMAIL", "Security address (default security@safedata.3consult-ng.com must exist if left)", False),
        ("DPO_NAME", "Data protection officer's name, named on the privacy notice when set", False),
        ("NDPC_REGISTRATION_NUMBER", "NDPC registration number, if registered", False),
    ]
    items = [Item("Company details", f"{label} ({name})", _set(env, name), req) for name, label, req in company]
    providers = [
        ("HOSTING_PROVIDER", "Company and place that run the app and database (default Render, Frankfurt)", False),
        ("BACKUP_PROVIDER", "Company and place that store backups and evidence files", True),
        ("EMAIL_PROVIDER", "Company and place that deliver emails", True),
    ]
    items += [
        Item("Subprocessors", f"{label} ({name}, {name}_LOCATION)", _set(env, name, name + "_LOCATION"), req)
        for name, label, req in providers
    ]
    items += [
        Item("Website", "Public address (APP_URL)", _set(env, "APP_URL")),
        Item(
            "Website",
            "Legal texts reviewed by counsel (LEGAL_DOCS_REVIEWED=1)",
            (env.get("LEGAL_DOCS_REVIEWED") or "").strip() == "1",
            note="the legal pages show a draft notice until then",
        ),
        Item(
            "Email", "Mail server (SMTP_HOST, SMTP_USER, SMTP_PASS)", _set(env, "SMTP_HOST", "SMTP_USER", "SMTP_PASS")
        ),
        Item("Backups", "Backup encryption key (BACKUP_ENCRYPTION_KEY)", _set(env, "BACKUP_ENCRYPTION_KEY")),
        Item(
            "Backups",
            "Object storage (S3_BUCKET, S3_ENDPOINT_URL, S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY)",
            _set(env, "S3_BUCKET", "S3_ENDPOINT_URL", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"),
        ),
        Item(
            "Payments",
            "Flutterwave secret key (FLUTTERWAVE_SECRET_KEY)",
            _set(env, "FLUTTERWAVE_SECRET_KEY"),
            note="without it nobody can pay online; plans are then set by hand",
        ),
        Item("Payments", "Flutterwave webhook hash (FLUTTERWAVE_WEBHOOK_HASH)", _set(env, "FLUTTERWAVE_WEBHOOK_HASH")),
        Item("Monitoring", "Error reports (SENTRY_DSN)", _set(env, "SENTRY_DSN"), required=False),
    ]
    return items


def format_report(items: list) -> str:
    lines, group = [], None
    for it in items:
        if it.group != group:
            group = it.group
            lines.append(f"\n{group}")
        mark = "ok     " if it.ok else ("MISSING" if it.required else "unset  ")
        lines.append(f"  {mark}  {it.label}" + (f"  ({it.note})" if it.note and not it.ok else ""))
    todo = sum(1 for it in items if it.required and not it.ok)
    lines.append(f"\n{todo} required item(s) missing." if todo else "\nEverything required is set.")
    return "\n".join(lines).lstrip("\n")


def main() -> int:
    items = report()
    print(format_report(items))
    return 1 if any(it.required and not it.ok for it in items) else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
