"""Phase 1B task 4: who is asking, in which group, at which scopes - and every query on a
signed-in request automatically sees only that group (and only the entities/units the
person is scoped to)."""
from datetime import timedelta

from sqlalchemy import select

from app.core.clock import business_today, utcnow
from app.core.context import build_ctx
from app.core.tenancy import ENTITY_SCOPED_MODELS, TENANT_MODELS, UNFILTERED_TABLES
from app.domain.org.structure import create_default_entity
from app.models import DataCategory, DataRecord, Entity, Membership, Organization, Unit


def _org(db, slug):
    o = Organization(name=slug, slug=slug, primary_domain=f"{slug}.test", country="GB", tier="core",
                     status="active", subscription_status="active")
    db.add(o)
    db.commit()
    return o, create_default_entity(db, o)


def _scoped(db, **info):
    db.info.update(info)


def _unscoped(db):
    for k in ("tenant_org_id", "tenant_entities", "tenant_units", "tenant_unit_entities"):
        db.info.pop(k, None)


def test_every_table_with_organization_id_is_filtered_or_deliberately_not():
    from app.database import Base
    tables = {t.name for t in Base.metadata.sorted_tables if "organization_id" in t.c}
    assert tables == {m.__tablename__ for m in TENANT_MODELS} | UNFILTERED_TABLES
    assert UNFILTERED_TABLES == {"users"}


def test_entity_scoped_models_are_the_governed_tables():
    assert sorted(m.__tablename__ for m in ENTITY_SCOPED_MODELS) == [
        "breach_incidents", "consent_receipts", "data_categories", "data_records", "dpia_assessments",
        "ropa_entries"]


def test_tenant_filter_hides_other_groups_rows(db):
    o2, e2 = _org(db, "other")
    db.add_all([DataCategory(organization_id=1, name="mine", retention_period_days=1),
                DataCategory(organization_id=o2.id, entity_id=e2.id, name="theirs", retention_period_days=1)])
    db.commit()
    _scoped(db, tenant_org_id=1)
    try:
        names = [c.name for c in db.scalars(select(DataCategory))]
        legacy = [c.name for c in db.query(DataCategory).all()]
    finally:
        _unscoped(db)
    assert names == legacy == ["mine"]


def test_skip_tenant_filter_option(db):
    o2, e2 = _org(db, "other")
    db.add(DataCategory(organization_id=o2.id, entity_id=e2.id, name="theirs", retention_period_days=1))
    db.commit()
    _scoped(db, tenant_org_id=1)
    try:
        rows = db.scalars(select(DataCategory).execution_options(skip_tenant_filter=True)).all()
    finally:
        _unscoped(db)
    assert [r.name for r in rows] == ["theirs"]


def test_entity_filter_hides_sibling_entity(db, entity_id):
    ghana = Entity(organization_id=1, name="Ghana", country="GH")
    db.add(ghana)
    db.commit()
    db.add_all([DataCategory(organization_id=1, name="NG cat", retention_period_days=1),
                DataCategory(organization_id=1, entity_id=ghana.id, name="GH cat", retention_period_days=1)])
    db.commit()
    _scoped(db, tenant_org_id=1, tenant_entities={entity_id}, tenant_units=set(), tenant_unit_entities=set())
    try:
        names = [c.name for c in db.query(DataCategory).all()]
    finally:
        _unscoped(db)
    assert names == ["NG cat"]


def test_unit_member_sees_only_their_units_records_but_the_entitys_categories(db, entity_id):
    hr, fin = Unit(organization_id=1, entity_id=entity_id, name="HR"), Unit(organization_id=1, entity_id=entity_id, name="Fin")
    db.add_all([hr, fin])
    db.commit()
    cat = DataCategory(organization_id=1, name="C", retention_period_days=1)
    db.add(cat)
    db.commit()
    for ref, unit in (("HR-1", hr.id), ("FIN-1", fin.id), ("NONE-1", None)):
        db.add(DataRecord(organization_id=1, category_id=cat.id, unit_id=unit, record_reference=ref,
                          collection_date=business_today()))
    db.commit()
    _scoped(db, tenant_org_id=1, tenant_entities=set(), tenant_units={hr.id}, tenant_unit_entities={entity_id})
    try:
        refs = [r.record_reference for r in db.query(DataRecord).all()]
        cats = [c.name for c in db.query(DataCategory).all()]
    finally:
        _unscoped(db)
    assert refs == ["HR-1"] and cats == ["C"]


def test_ctx_for_unit_member(db, entity_id, make_user):
    u1, u2 = Unit(organization_id=1, entity_id=entity_id, name="HR"), Unit(organization_id=1, entity_id=entity_id, name="Fin")
    db.add_all([u1, u2])
    db.commit()
    member = make_user("data_owner", scope_type="unit", scope_id=u1.id)
    ctx = build_ctx(db, member.id, 1)
    assert ctx.full_entity_ids == set() and ctx.unit_ids == {u1.id}
    assert ctx.can("records.create", entity_id=entity_id, unit_id=u1.id)
    assert not ctx.can("records.create", entity_id=entity_id, unit_id=u2.id)


def test_ctx_for_entity_member(db, entity_id, make_user):
    ghana = Entity(organization_id=1, name="Ghana", country="GH")
    db.add(ghana)
    db.commit()
    po = make_user("privacy_officer", scope_type="entity", scope_id=entity_id)
    ctx = build_ctx(db, po.id, 1)
    assert ctx.full_entity_ids == {entity_id}
    assert ctx.can("categories.manage", entity_id=entity_id)
    assert not ctx.can("categories.manage", entity_id=ghana.id)


def test_group_member_sees_all(db, make_user):
    ctx = build_ctx(db, make_user("owner").id, 1)
    assert ctx.full_entity_ids is None and ctx.can("billing.manage")


def test_expired_membership_ignored(db, make_user):
    aud = make_user("auditor")
    m = db.query(Membership).filter_by(user_id=aud.id).one()
    m.expires_at = utcnow() - timedelta(minutes=1)
    db.commit()
    assert build_ctx(db, aud.id, 1).roles() == set()


def test_signed_in_request_is_filtered_to_its_group(client, db, login_as, make_user):
    o2, e2 = _org(db, "other")
    theirs = DataCategory(organization_id=o2.id, entity_id=e2.id, name="Theirs", retention_period_days=1)
    db.add(theirs)
    db.commit()
    login_as(client, make_user("owner"))
    r = client.get(f"/categories/view/{theirs.id}", follow_redirects=False)
    assert r.status_code in (303, 404) and "Theirs" not in r.text


def test_switch_to_foreign_group_forbidden(client, db, login_as, make_user):
    o2, _ = _org(db, "foreign")
    login_as(client, make_user("owner"))
    r = client.post("/context/switch", data={"organization_id": o2.id}, follow_redirects=False)
    assert r.status_code == 403


def test_switch_to_a_second_group_the_user_belongs_to(client, db, login_as, make_user):
    o2, _ = _org(db, "second")
    me = make_user("owner")
    db.add(Membership(user_id=me.id, organization_id=o2.id, scope_type="group", scope_id=o2.id, role="auditor"))
    db.commit()
    login_as(client, me)
    r = client.post("/context/switch", data={"organization_id": o2.id}, follow_redirects=False)
    assert r.status_code == 303
    from app.models import UserSession
    live = db.query(UserSession).filter(UserSession.revoked_at.is_(None)).all()
    assert [s.organization_id for s in live] == [o2.id]
