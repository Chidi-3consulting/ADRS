"""Single source of truth for who can do what. Route guards, navigation and templates read it.

Roles are held through memberships at a scope (a whole group, one entity or one unit), so the
same person can be an Owner of one company and an Auditor of another."""

ROLES = ("owner", "admin", "privacy_officer", "data_owner", "contributor", "auditor", "viewer")

ROLE_LABELS = {
    "owner": "Owner",
    "admin": "Administrator",
    "privacy_officer": "Privacy Officer",
    "data_owner": "Data Owner",
    "contributor": "Contributor",
    "auditor": "Auditor",
    "viewer": "Viewer",
}

_ALL = frozenset(ROLES)
_GOV = frozenset({"owner", "admin", "privacy_officer"})
_ADM = frozenset({"owner", "admin"})

PERMISSIONS: dict[str, frozenset[str]] = {
    "dashboard.view": _ALL,
    "notifications.view": _ALL,
    "records.view": _ALL,
    "records.create": _GOV | {"data_owner", "contributor"},
    "records.import": _GOV | {"data_owner", "contributor"},
    # Data owners edit the record references in the categories they own and ask for their
    # disposal; a governance role approves (records.dispose.approve). Decision 2026-12-14.
    "records.edit": _GOV | {"data_owner"},
    "records.dispose.request": _GOV | {"data_owner"},
    "records.dispose.approve": _GOV,
    "records.legal_hold": _GOV,
    "records.reassign": _GOV,
    "records.export": _GOV | {"auditor"},
    "attachments.view": _GOV | {"auditor"},
    "attachments.upload": _GOV,
    "categories.view": _ALL,
    "categories.manage": _GOV,
    "recalculations.manage": _GOV,
    "ropa.view": _GOV | {"auditor", "viewer"},
    "ropa.manage": _GOV,
    "reports.view": _GOV | {"auditor", "viewer"},
    "audit.view": _GOV | {"auditor"},
    "audit.verify": _GOV | {"auditor"},
    "evidence.export": _GOV | {"auditor"},
    "users.manage": _ADM,
    "structure.manage": _ADM,
    "domains.manage": _ADM,
    "settings.manage": _ADM,
    "integrations.manage": _ADM,
    "retention.run": _ADM,
    "billing.manage": frozenset({"owner"}),
    "org.delete": frozenset({"owner"}),
}

# Permissions that act on the whole group (its settings, API keys and connected systems,
# retention runs, verified domains, billing). Only a role held for the group grants them:
# an Administrator of one company does not run the group.
GROUP_ONLY = frozenset(
    {
        "settings.manage",
        "integrations.manage",
        "retention.run",
        "domains.manage",
        "billing.manage",
        "org.delete",
    }
)

# The old three-role model (admin / dpo / data_owner) is still read by templates and older
# code; every scoped role maps onto one of them during the transition.
LEGACY_ROLE = {
    "owner": "admin",
    "admin": "admin",
    "privacy_officer": "dpo",
    "data_owner": "data_owner",
    "contributor": "data_owner",
    "auditor": "data_owner",
    "viewer": "data_owner",
}

# Strongest first; used to pick the legacy role when someone holds several.
ROLE_PRIORITY = ROLES


def role_has(role: str, permission: str) -> bool:
    return role in PERMISSIONS[permission]
