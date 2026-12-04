import os
import subprocess
import sys
from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine

from alembic import command

ROOT = Path(__file__).resolve().parents[1]


def test_importing_main_does_not_touch_the_database(tmp_path):
    db_file = tmp_path / "untouched.db"
    env = {**os.environ, "APP_ENV": "test", "DATABASE_URL": f"sqlite:///{db_file.as_posix()}"}
    subprocess.run([sys.executable, "-c", "import main"], cwd=ROOT, env=env, check=True)  # noqa: S603
    assert not db_file.exists(), "importing main created/modified the database"


def test_migrations_match_models(tmp_path):
    from app.cli import alembic_config
    from app.database import Base

    url = f"sqlite:///{(tmp_path / 'mig.db').as_posix()}"
    cfg = alembic_config(url)
    command.upgrade(cfg, "head")
    eng = create_engine(url)
    with eng.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], f"models and migrations differ: {diff}"


def test_all_enums_are_non_native():
    from sqlalchemy import Enum

    import app.models  # noqa: F401
    from app.database import Base

    native = [
        f"{t.name}.{c.name}"
        for t in Base.metadata.sorted_tables
        for c in t.columns
        if isinstance(c.type, Enum) and c.type.native_enum
    ]
    assert native == []


def test_hierarchy_migration_backfills_legacy_rows(tmp_path):
    from sqlalchemy import text

    from app.cli import alembic_config

    url = f"sqlite:///{(tmp_path / 'legacy.db').as_posix()}"
    cfg = alembic_config(url)
    command.upgrade(cfg, "0005_notice_stages")
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(
            text(
                "INSERT INTO organizations (id,name,slug,primary_domain,country,tier,status,subscription_status,created_at,updated_at) "
                "VALUES (7,'Acme','acme','acme.ng','NG','core','active','active',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
        )
        for uid, role, plat in ((1, "admin", 1), (2, "admin", 0), (3, "dpo", 0), (4, "data_owner", 0)):
            c.execute(
                text(
                    "INSERT INTO users (id,organization_id,name,email,password_hash,role,is_active,must_change_password,is_platform_admin,twofa_enabled,created_at,updated_at) "
                    f"VALUES ({uid},7,'u{uid}','u{uid}@acme.ng','x','{role}',1,0,{plat},0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
                )
            )
        c.execute(
            text(
                "INSERT INTO users (id,organization_id,name,email,password_hash,role,is_active,must_change_password,is_platform_admin,twofa_enabled,created_at,updated_at,deleted_at) "
                "VALUES (5,7,'gone','gone@acme.ng','x','admin',0,0,0,0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
        )
        c.execute(
            text(
                "INSERT INTO data_categories (id,organization_id,name,compliance_framework,legal_basis,retention_period_days,retention_period_label,disposal_method,disposal_trigger,data_classification,approval_type,requires_dual_approval,review_frequency,processing_role,source,is_active,created_at,updated_at) "
                "VALUES (1,7,'HR','NDPR','contract',365,'1 year','delete','date_based','standard','single_approval',0,'quarterly','controller','custom',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
        )
        c.execute(
            text(
                "INSERT INTO data_records (id,organization_id,category_id,record_reference,collection_date,status,created_by_owner,legal_hold,created_at,updated_at) "
                "VALUES (1,7,1,'R-1','2026-01-01','active',0,0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
        )
    command.upgrade(cfg, "head")
    with eng.connect() as c:
        ent = c.execute(text("SELECT id, country FROM entities WHERE organization_id=7")).one()
        assert ent.country == "NG"
        assert c.execute(text("SELECT entity_id FROM data_categories WHERE id=1")).scalar() == ent.id
        assert c.execute(text("SELECT entity_id FROM data_records WHERE id=1")).scalar() == ent.id
        rows = c.execute(
            text("SELECT user_id, role, scope_type, scope_id FROM memberships WHERE organization_id=7")
        ).all()
        assert {r.user_id: r.role for r in rows} == {1: "owner", 2: "admin", 3: "privacy_officer", 4: "data_owner"}
        assert {(r.scope_type, r.scope_id) for r in rows} == {("group", 7)}
        dom = c.execute(text("SELECT domain, status, method FROM entity_domains WHERE organization_id=7")).one()
        assert tuple(dom) == ("acme.ng", "verified", "legacy")
        assert c.execute(text("SELECT platform_role FROM users WHERE id=1")).scalar() == "platform_owner"
        assert c.execute(text("SELECT platform_role FROM users WHERE id=2")).scalar() is None


def test_scoped_invitation_migration_keeps_pending_invitations(tmp_path):
    from sqlalchemy import text

    from app.cli import alembic_config

    url = f"sqlite:///{(tmp_path / 'inv.db').as_posix()}"
    cfg = alembic_config(url)
    command.upgrade(cfg, "0007_org_domain_not_unique")
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(
            text(
                "INSERT INTO organizations (id,name,slug,primary_domain,country,tier,status,subscription_status,created_at,updated_at) "
                "VALUES (7,'Acme','acme','acme.ng','NG','core','active','active',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            )
        )
        for i, role in enumerate(("dpo", "admin", "data_owner"), start=1):
            c.execute(
                text(
                    "INSERT INTO organization_invitations (id,organization_id,email,name,role,token_hash,expires_at,created_at) "
                    f"VALUES ({i},7,'p{i}@acme.ng','P','{role}','h{i}','2099-01-01',CURRENT_TIMESTAMP)"
                )
            )
    command.upgrade(cfg, "head")
    with eng.connect() as c:
        rows = c.execute(
            text("SELECT id, role, scope_type, scope_id, access_expires_at FROM organization_invitations ORDER BY id")
        ).all()
    assert [tuple(r) for r in rows] == [
        (1, "privacy_officer", "group", 7, None),
        (2, "admin", "group", 7, None),
        (3, "data_owner", "group", 7, None),
    ]
    command.downgrade(cfg, "0007_org_domain_not_unique")
    with eng.connect() as c:
        assert c.execute(text("SELECT role FROM organization_invitations WHERE id=1")).scalar() == "dpo"
