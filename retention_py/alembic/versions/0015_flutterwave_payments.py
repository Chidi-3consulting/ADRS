"""Flutterwave payments: what a payment buys, and how long a paid subscription runs

organizations: paid_through (the paid subscription runs to here), billing_period (monthly or
yearly) and renewal_notice_for (the paid_through the renewal reminder went out for).
payment_transactions: plan_key, period, period_start, period_end, flutterwave_id (unique: a
payment Flutterwave reports twice is recorded once), method and created_by.

Revision ID: 0015_flutterwave_payments
Revises: 0014_org_plan
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0015_flutterwave_payments"
down_revision: Union[str, None] = "0014_org_plan"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("organizations") as batch:
        batch.add_column(sa.Column("paid_through", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("billing_period", sa.String(length=10), nullable=True))
        batch.add_column(sa.Column("renewal_notice_for", sa.DateTime(), nullable=True))
    with op.batch_alter_table("payment_transactions") as batch:
        batch.add_column(sa.Column("plan_key", sa.String(length=20), nullable=True))
        batch.add_column(sa.Column("period", sa.String(length=10), nullable=True))
        batch.add_column(sa.Column("period_start", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("period_end", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("flutterwave_id", sa.String(length=40), nullable=True))
        batch.add_column(sa.Column("method", sa.String(length=40), nullable=True))
        batch.add_column(sa.Column("created_by", sa.Integer(), nullable=True))
        batch.create_unique_constraint("uq_payment_transactions_flutterwave_id", ["flutterwave_id"])


def downgrade() -> None:
    with op.batch_alter_table("payment_transactions") as batch:
        batch.drop_constraint("uq_payment_transactions_flutterwave_id", type_="unique")
        for name in ("created_by", "method", "flutterwave_id", "period_end", "period_start", "period", "plan_key"):
            batch.drop_column(name)
    with op.batch_alter_table("organizations") as batch:
        for name in ("renewal_notice_for", "billing_period", "paid_through"):
            batch.drop_column(name)
