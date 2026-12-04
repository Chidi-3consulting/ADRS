"""Audit entries carry an HMAC signature

The hash chain can be recomputed by anyone who can write to the database; a signature under
a key held outside it cannot. Existing entries are signed afterwards by
`python -m app.cli sign-audit-log`, which first checks each organisation's chain is intact.

Revision ID: 0009_audit_signatures
Revises: 0008_scoped_invitations
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0009_audit_signatures"
down_revision: Union[str, None] = "0008_scoped_invitations"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("audit_log") as b:
        b.add_column(sa.Column("signature", sa.String(64), nullable=True))
        b.add_column(sa.Column("signing_key_id", sa.String(16), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("audit_log") as b:
        b.drop_column("signing_key_id")
        b.drop_column("signature")
