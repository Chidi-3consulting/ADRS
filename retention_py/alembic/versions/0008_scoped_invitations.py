"""Invitations carry a scoped role and an optional end date

An invitation now names one of the seven roles, the scope it applies to (group, entity or
unit) and, for temporary access such as an external auditor, when that access ends.

Revision ID: 0008_scoped_invitations
Revises: 0007_org_domain_not_unique
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0008_scoped_invitations"
down_revision: Union[str, None] = "0007_org_domain_not_unique"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ROLES = ("owner", "admin", "privacy_officer", "data_owner", "contributor", "auditor", "viewer")
LEGACY = ("admin", "dpo", "data_owner")


def _enum(*values, name=None):
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True)


def upgrade() -> None:
    with op.batch_alter_table("organization_invitations") as b:
        b.add_column(sa.Column("scoped_role", _enum(*ROLES, name="invitation_role"), nullable=True))
        b.add_column(sa.Column("scope_type", _enum("group", "entity", "unit", name="invitation_scope"),
                               server_default="group", nullable=False))
        b.add_column(sa.Column("scope_id", sa.Integer(), nullable=True))
        b.add_column(sa.Column("access_expires_at", sa.DateTime(), nullable=True))
    op.execute("UPDATE organization_invitations SET scoped_role = CASE role WHEN 'dpo' THEN 'privacy_officer' "
               "ELSE role END, scope_id = organization_id")
    with op.batch_alter_table("organization_invitations") as b:
        b.drop_column("role")
    with op.batch_alter_table("organization_invitations") as b:
        b.drop_constraint("invitation_role", type_="check")
        b.alter_column("scoped_role", new_column_name="role", existing_type=sa.String(15), nullable=False)
    with op.batch_alter_table("organization_invitations") as b:
        b.create_check_constraint("invitation_role", sa.column("role").in_(ROLES))


def downgrade() -> None:
    with op.batch_alter_table("organization_invitations") as b:
        b.add_column(sa.Column("legacy_role", _enum(*LEGACY), nullable=True))
    op.execute("UPDATE organization_invitations SET legacy_role = CASE role WHEN 'owner' THEN 'admin' "
               "WHEN 'admin' THEN 'admin' WHEN 'privacy_officer' THEN 'dpo' ELSE 'data_owner' END")
    with op.batch_alter_table("organization_invitations") as b:
        b.drop_constraint("invitation_role", type_="check")
        b.drop_constraint("invitation_scope", type_="check")
        b.drop_column("role")
        b.drop_column("access_expires_at")
        b.drop_column("scope_id")
        b.drop_column("scope_type")
    with op.batch_alter_table("organization_invitations") as b:
        b.alter_column("legacy_role", new_column_name="role", existing_type=sa.String(10), nullable=False)
