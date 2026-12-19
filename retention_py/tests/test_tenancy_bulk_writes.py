"""A signed-in request can only bulk-update or bulk-delete its own group's rows (and, for the
governed tables, only rows in the entities and units the person is scoped to)."""
from sqlalchemy import delete, select, update

from app.domain.org.structure import create_default_entity
from app.models import DataCategory, Organization


def _org(db, slug):
    o = Organization(name=slug, slug=slug, primary_domain=f"{slug}.test", country="GB", tier="core",
                     status="active", subscription_status="active")
    db.add(o)
    db.commit()
    return o, create_default_entity(db, o)


def _two_groups(db):
    o2, e2 = _org(db, "other")
    db.add_all([DataCategory(organization_id=1, name="mine", retention_period_days=1),
                DataCategory(organization_id=o2.id, entity_id=e2.id, name="theirs", retention_period_days=1)])
    db.commit()
    return o2


def _names(db):
    return sorted(c.name for c in db.scalars(select(DataCategory).execution_options(skip_tenant_filter=True)))


def _signed_in(db, **info):
    db.info.update(info)


def _signed_out(db):
    for k in ("tenant_org_id", "tenant_entities", "tenant_units", "tenant_unit_entities"):
        db.info.pop(k, None)


def test_legacy_query_update_touches_only_the_signed_in_group(db):
    _two_groups(db)
    _signed_in(db, tenant_org_id=1)
    try:
        db.query(DataCategory).update({DataCategory.retention_period_days: 99}, synchronize_session=False)
        db.commit()
    finally:
        _signed_out(db)
    days = {c.name: c.retention_period_days
            for c in db.scalars(select(DataCategory).execution_options(skip_tenant_filter=True))}
    assert days == {"mine": 99, "theirs": 1}


def test_core_update_statement_touches_only_the_signed_in_group(db):
    _two_groups(db)
    _signed_in(db, tenant_org_id=1)
    try:
        db.execute(update(DataCategory).values(name="renamed"), execution_options={"synchronize_session": False})
        db.commit()
    finally:
        _signed_out(db)
    assert _names(db) == ["renamed", "theirs"]


def test_bulk_delete_removes_only_the_signed_in_groups_rows(db):
    _two_groups(db)
    _signed_in(db, tenant_org_id=1)
    try:
        db.query(DataCategory).delete(synchronize_session=False)
        db.execute(delete(DataCategory), execution_options={"synchronize_session": False})
        db.commit()
    finally:
        _signed_out(db)
    assert _names(db) == ["theirs"]


def test_scoped_person_cannot_bulk_change_another_entitys_rows(db):
    from app.models import Entity
    other = Entity(organization_id=1, name="Second company", country="GB")
    db.add(other)
    db.commit()
    mine = db.scalars(select(Entity).where(Entity.organization_id == 1, Entity.id != other.id)
                      .execution_options(skip_tenant_filter=True)).first()
    db.add_all([DataCategory(organization_id=1, entity_id=mine.id, name="in scope", retention_period_days=1),
                DataCategory(organization_id=1, entity_id=other.id, name="out of scope", retention_period_days=1)])
    db.commit()
    _signed_in(db, tenant_org_id=1, tenant_entities={mine.id}, tenant_units=set(), tenant_unit_entities=set())
    try:
        db.query(DataCategory).delete(synchronize_session=False)
        db.commit()
    finally:
        _signed_out(db)
    assert "out of scope" in _names(db) and "in scope" not in _names(db)


def test_background_jobs_and_deliberate_cross_group_writes_are_unaffected(db):
    _two_groups(db)
    db.query(DataCategory).update({DataCategory.retention_period_days: 7}, synchronize_session=False)
    _signed_in(db, tenant_org_id=1)
    try:
        db.execute(update(DataCategory).values(retention_period_days=8)
                   .execution_options(skip_tenant_filter=True, synchronize_session=False))
        db.commit()
    finally:
        _signed_out(db)
    assert {c.retention_period_days
            for c in db.scalars(select(DataCategory).execution_options(skip_tenant_filter=True))} == {8}
