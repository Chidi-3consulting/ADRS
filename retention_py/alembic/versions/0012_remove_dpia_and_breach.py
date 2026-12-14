"""remove the unused DPIA and breach tables

SafeData tracks retention only. ``dpia_assessments`` and ``breach_incidents`` were never
given screens or an API; this drops them.

Revision ID: 0012_remove_dpia_and_breach
Revises: 0011_terms_and_offboarding
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0012_remove_dpia_and_breach"
down_revision: Union[str, None] = "0011_terms_and_offboarding"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("dpia_assessments", "breach_incidents")


def _enum(*values):
    return sa.Enum(*values, native_enum=False, create_constraint=True)


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    for table in TABLES:
        if table in existing:
            op.drop_table(table)  # its indexes and foreign keys go with it


def _entity_scope(table: str) -> list:
    return [
        sa.Column("entity_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["entity_id"], ["entities.id"], name=f"fk_{table}_entity", ondelete="RESTRICT"),
    ]


def downgrade() -> None:
    """Recreate both (empty) tables as they stood at 0011, so a rollback to the previous release starts."""
    op.create_table(
        "breach_incidents",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("reference", sa.String(length=50), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("discovered_at", sa.DateTime(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(), nullable=True),
        sa.Column("severity", _enum("low", "medium", "high", "critical"), nullable=False),
        sa.Column("affected_records", sa.Integer(), nullable=True),
        sa.Column("status", _enum("open", "contained", "notified", "closed"), nullable=False),
        sa.Column("notify_deadline", sa.DateTime(), nullable=False),
        sa.Column("notified_authority_at", sa.DateTime(), nullable=True),
        sa.Column("notified_subjects_at", sa.DateTime(), nullable=True),
        sa.Column("reported_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        *_entity_scope("breach_incidents"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["reported_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "dpia_assessments",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("necessity_score", sa.Integer(), nullable=False),
        sa.Column("proportionality_score", sa.Integer(), nullable=False),
        sa.Column("likelihood_score", sa.Integer(), nullable=False),
        sa.Column("severity_score", sa.Integer(), nullable=False),
        sa.Column("risk_score", sa.Integer(), nullable=False),
        sa.Column("risk_level", _enum("low", "medium", "high"), nullable=False),
        sa.Column("mitigation", sa.Text(), nullable=True),
        sa.Column("status", _enum("draft", "in_review", "approved", "rejected"), nullable=False),
        sa.Column("assessed_by", sa.Integer(), nullable=True),
        sa.Column("approved_by", sa.Integer(), nullable=True),
        sa.Column("approved_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        *_entity_scope("dpia_assessments"),
        sa.ForeignKeyConstraint(["approved_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["assessed_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["category_id"], ["data_categories.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    for table in TABLES:
        op.create_index(f"ix_{table}_entity_id", table, ["entity_id"])
