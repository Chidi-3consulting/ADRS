"""expiry notices at several stages

data_categories.notice_stages: a category's own notice schedule (e.g. "365,180,30");
empty means the organisation's schedule applies.
data_records.last_notice_days: the smallest stage already sent for the current end date,
so each stage goes out once.

Revision ID: 0005_notice_stages
Revises: 0004_relationship_ended_on
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_notice_stages"
down_revision: Union[str, None] = "0004_relationship_ended_on"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if not _has("data_categories", "notice_stages"):
        with op.batch_alter_table("data_categories") as batch:
            batch.add_column(sa.Column("notice_stages", sa.String(100), nullable=True))
    if not _has("data_records", "last_notice_days"):
        with op.batch_alter_table("data_records") as batch:
            batch.add_column(sa.Column("last_notice_days", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("data_records") as batch:
        batch.drop_column("last_notice_days")
    with op.batch_alter_table("data_categories") as batch:
        batch.drop_column("notice_stages")
