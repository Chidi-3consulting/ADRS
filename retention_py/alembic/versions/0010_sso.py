"""Single sign-on: linked Microsoft / Google identities and the organisation's SSO policy

Revision ID: 0010_sso
Revises: 0009_audit_signatures
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0010_sso"
down_revision: Union[str, None] = "0009_audit_signatures"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "user_identities",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.Enum("microsoft", "google", name="sso_provider", native_enum=False,
                                      create_constraint=True), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("tenant_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "subject", name="uq_identity"),
    )
    op.create_index("ix_user_identities_user_id", "user_identities", ["user_id"])
    with op.batch_alter_table("organizations") as b:
        b.add_column(sa.Column("entra_tenant_ids", sa.JSON(), nullable=True))
        b.add_column(sa.Column("sso_required", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("organizations") as b:
        b.drop_column("sso_required")
        b.drop_column("entra_tenant_ids")
    op.drop_index("ix_user_identities_user_id", table_name="user_identities")
    op.drop_table("user_identities")
