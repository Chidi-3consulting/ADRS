"""organizations.primary_domain no longer unique

Ownership of a domain is decided by verification (entity_domains), not by whoever signed up
first: an unverified sign-up must not stop the real company from joining.

Revision ID: 0007_org_domain_not_unique
Revises: 0006_hierarchy
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007_org_domain_not_unique"
down_revision: Union[str, None] = "0006_hierarchy"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CONVENTION = {"uq": "uq_%(table_name)s_%(column_0_name)s"}


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    names = [u["name"] for u in insp.get_unique_constraints("organizations") if u["column_names"] == ["primary_domain"]]
    with op.batch_alter_table("organizations", naming_convention=_CONVENTION) as b:
        for name in names:
            b.drop_constraint(name or "uq_organizations_primary_domain", type_="unique")
        b.create_index("ix_organizations_primary_domain", ["primary_domain"])


def downgrade() -> None:
    with op.batch_alter_table("organizations", naming_convention=_CONVENTION) as b:
        b.drop_index("ix_organizations_primary_domain")
        b.create_unique_constraint("uq_organizations_primary_domain", ["primary_domain"])
