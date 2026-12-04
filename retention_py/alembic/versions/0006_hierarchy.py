"""group -> entity -> unit, verified domains, scoped memberships, server-side sessions

Every existing organisation becomes a group with one entity (its country, its domain marked
verified because the old sign-up already treated it as unique). Every governed row is put in
that entity. Each active user gets a group-wide membership from their old role; the first
admin becomes the Owner. Platform admins become Platform Owners.

Revision ID: 0006_hierarchy
Revises: 0005_notice_stages
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006_hierarchy"
down_revision: Union[str, None] = "0005_notice_stages"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCOPED = ["data_categories", "data_records", "ropa_entries", "dpia_assessments", "breach_incidents",
          "consent_receipts"]
LEGACY = {"admin": "admin", "dpo": "privacy_officer", "data_owner": "data_owner"}


def _enum(*values, name):
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True)


def upgrade() -> None:
    op.create_table(
        "entities",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("legal_name", sa.String(length=255), nullable=True),
        sa.Column("country", sa.String(length=2), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("dpo_user_id", sa.Integer(), nullable=True),
        sa.Column("status", _enum("active", "archived", name="entity_status"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["dpo_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_entities_organization_id", "entities", ["organization_id"])

    op.create_table(
        "units",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("entity_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["entity_id"], ["entities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_units_organization_id", "units", ["organization_id"])
    op.create_index("ix_units_entity_id", "units", ["entity_id"])

    op.create_table(
        "entity_domains",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("entity_id", sa.Integer(), nullable=False),
        sa.Column("domain", sa.String(length=255), nullable=False),
        sa.Column("status", _enum("pending", "verified", name="domain_status"), nullable=False),
        sa.Column("method", _enum("dns", "email", "legacy", name="domain_method"), nullable=True),
        sa.Column("token_hash", sa.String(length=64), nullable=True),
        sa.Column("verified_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["entity_id"], ["entities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_entity_domains_organization_id", "entity_domains", ["organization_id"])
    op.create_index("ix_entity_domains_domain", "entity_domains", ["domain"])
    op.create_index("uq_verified_domain", "entity_domains", ["domain"], unique=True,
                    sqlite_where=sa.text("status = 'verified'"), postgresql_where=sa.text("status = 'verified'"))

    op.create_table(
        "memberships",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("scope_type", _enum("group", "entity", "unit", name="membership_scope"), nullable=False),
        sa.Column("scope_id", sa.Integer(), nullable=False),
        sa.Column("role", _enum("owner", "admin", "privacy_officer", "data_owner", "contributor", "auditor",
                                "viewer", name="membership_role"), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "organization_id", "scope_type", "scope_id", "role", name="uq_membership"),
    )
    op.create_index("ix_memberships_user_id", "memberships", ["user_id"])
    op.create_index("ix_memberships_organization_id", "memberships", ["organization_id"])

    op.create_table(
        "user_sessions",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("ip_address", sa.String(length=45), nullable=True),
        sa.Column("user_agent", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_user_sessions_user_id", "user_sessions", ["user_id"])

    with op.batch_alter_table("organizations") as b:
        b.add_column(sa.Column("billing_mode", _enum("standard", "internal", "complimentary", name="org_billing_mode"),
                               nullable=False, server_default="standard"))
        b.add_column(sa.Column("comp_plan", sa.String(length=64), nullable=True))
        b.add_column(sa.Column("comp_ends_at", sa.DateTime(), nullable=True))
        b.add_column(sa.Column("comp_reason", sa.String(length=255), nullable=True))
        b.add_column(sa.Column("comp_granted_by", sa.Integer(), nullable=True))
    with op.batch_alter_table("users") as b:
        b.add_column(sa.Column("platform_role", _enum("platform_owner", "super_admin", "support", name="platform_role"),
                               nullable=True))
    for t in SCOPED:
        with op.batch_alter_table(t) as b:
            b.add_column(sa.Column("entity_id", sa.Integer(), nullable=True))
    with op.batch_alter_table("data_records") as b:
        b.add_column(sa.Column("unit_id", sa.Integer(), nullable=True))

    conn = op.get_bind()
    for org in conn.execute(sa.text("SELECT id, name, country, primary_domain FROM organizations ORDER BY id")).all():
        conn.execute(sa.text("INSERT INTO entities (organization_id, name, country, timezone, status, created_at) "
                             "VALUES (:o, :n, :c, 'UTC', 'active', CURRENT_TIMESTAMP)"),
                     {"o": org.id, "n": org.name, "c": (org.country or "NG")[:2]})
        ent_id = conn.execute(sa.text("SELECT max(id) FROM entities WHERE organization_id = :o"), {"o": org.id}).scalar()
        if org.primary_domain:
            taken = conn.execute(sa.text("SELECT 1 FROM entity_domains WHERE domain = :d AND status = 'verified'"),
                                 {"d": org.primary_domain}).first()
            if taken:  # cannot happen with the old unique primary_domain; never verify twice
                conn.execute(sa.text("INSERT INTO entity_domains (organization_id, entity_id, domain, status, "
                                     "created_at) VALUES (:o, :e, :d, 'pending', CURRENT_TIMESTAMP)"),
                             {"o": org.id, "e": ent_id, "d": org.primary_domain})
            else:
                conn.execute(sa.text("INSERT INTO entity_domains (organization_id, entity_id, domain, status, method, "
                                     "verified_at, created_at) VALUES (:o, :e, :d, 'verified', 'legacy', "
                                     "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
                             {"o": org.id, "e": ent_id, "d": org.primary_domain})
        for t in SCOPED:
            conn.execute(sa.text(f"UPDATE {t} SET entity_id = :e WHERE organization_id = :o"),  # noqa: S608
                         {"e": ent_id, "o": org.id})
        users = conn.execute(sa.text("SELECT id, role FROM users WHERE organization_id = :o AND deleted_at IS NULL "
                                     "ORDER BY id"), {"o": org.id}).all()
        first_admin = next((u.id for u in users if u.role == "admin"), None)
        for u in users:
            role = "owner" if u.id == first_admin else LEGACY.get(u.role, "data_owner")
            conn.execute(sa.text("INSERT INTO memberships (user_id, organization_id, scope_type, scope_id, role, "
                                 "created_at) VALUES (:u, :o, 'group', :o, :r, CURRENT_TIMESTAMP)"),
                         {"u": u.id, "o": org.id, "r": role})
    conn.execute(sa.text("UPDATE users SET platform_role = 'platform_owner' WHERE is_platform_admin = :t"), {"t": True})

    for t in SCOPED:
        with op.batch_alter_table(t) as b:
            b.alter_column("entity_id", existing_type=sa.Integer(), nullable=False)
            b.create_foreign_key(f"fk_{t}_entity", "entities", ["entity_id"], ["id"], ondelete="RESTRICT")
            b.create_index(f"ix_{t}_entity_id", ["entity_id"])
    with op.batch_alter_table("data_records") as b:
        b.create_foreign_key("fk_data_records_unit", "units", ["unit_id"], ["id"], ondelete="SET NULL")
        b.create_index("ix_data_records_unit_id", ["unit_id"])


def downgrade() -> None:
    with op.batch_alter_table("data_records") as b:
        b.drop_index("ix_data_records_unit_id")
        b.drop_constraint("fk_data_records_unit", type_="foreignkey")
        b.drop_column("unit_id")
    for t in SCOPED:
        with op.batch_alter_table(t) as b:
            b.drop_index(f"ix_{t}_entity_id")
            b.drop_constraint(f"fk_{t}_entity", type_="foreignkey")
            b.drop_column("entity_id")
    with op.batch_alter_table("users") as b:
        b.drop_column("platform_role")
    with op.batch_alter_table("organizations") as b:
        for c in ("comp_granted_by", "comp_reason", "comp_ends_at", "comp_plan", "billing_mode"):
            b.drop_column(c)
    for t in ("user_sessions", "memberships", "entity_domains", "units", "entities"):
        op.drop_table(t)
