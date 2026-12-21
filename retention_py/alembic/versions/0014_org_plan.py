"""organisation plan: the price-list plan (starter, growth, enterprise) whose limits apply

Every organisation starts on Starter; one that was on the old enterprise tier moves to Enterprise.

Revision ID: 0014_org_plan
Revises: 0013_email_outbox
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0014_org_plan"
down_revision: Union[str, None] = "0013_email_outbox"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "organizations",
        sa.Column("plan", sa.String(length=20), nullable=False, server_default="starter"),
    )
    op.execute("UPDATE organizations SET plan = 'enterprise' WHERE tier = 'enterprise'")


def downgrade() -> None:
    op.drop_column("organizations", "plan")
