"""Terms acceptance on users; a deletion request date on organisations

Revision ID: 0011_terms_and_offboarding
Revises: 0010_sso
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0011_terms_and_offboarding"
down_revision: Union[str, None] = "0010_sso"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("users") as b:
        b.add_column(sa.Column("terms_version", sa.String(20), nullable=True))
        b.add_column(sa.Column("terms_accepted_at", sa.DateTime(), nullable=True))
    with op.batch_alter_table("organizations") as b:
        b.add_column(sa.Column("deletion_requested_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("organizations") as b:
        b.drop_column("deletion_requested_at")
    with op.batch_alter_table("users") as b:
        b.drop_column("terms_accepted_at")
        b.drop_column("terms_version")
