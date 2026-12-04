"""Phase 1B task 1: one map from the seven scoped roles to what each may do."""
import pytest

from app.core.permissions import LEGACY_ROLE, PERMISSIONS, ROLES, role_has


def test_roles_exact():
    assert ROLES == ("owner", "admin", "privacy_officer", "data_owner", "contributor", "auditor", "viewer")


def test_every_permission_references_known_roles():
    for perm, roles in PERMISSIONS.items():
        assert roles <= set(ROLES), perm


@pytest.mark.parametrize("role,perm,expected", [
    ("data_owner", "categories.manage", False),   # data owners cannot change retention rules
    ("data_owner", "ropa.manage", False),
    ("contributor", "records.import", True),
    ("contributor", "records.dispose.request", False),
    ("privacy_officer", "records.dispose.approve", True),
    ("admin", "billing.manage", False),
    ("owner", "billing.manage", True),
    ("auditor", "evidence.export", True),
    ("auditor", "records.create", False),
    ("viewer", "reports.view", True),
    ("viewer", "audit.view", False),
])
def test_matrix(role, perm, expected):
    assert role_has(role, perm) is expected


def test_unknown_permission_raises():
    with pytest.raises(KeyError):
        role_has("owner", "nope.nope")


def test_legacy_mapping():
    assert LEGACY_ROLE == {"owner": "admin", "admin": "admin", "privacy_officer": "dpo",
                           "data_owner": "data_owner", "contributor": "data_owner",
                           "auditor": "data_owner", "viewer": "data_owner"}
