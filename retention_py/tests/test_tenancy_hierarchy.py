"""Phase 1B task 2: Group -> Entity -> Unit. A group (organisation) such as MTN Group holds
entities (MTN Nigeria, MTN Ghana), each with its own country, and entities hold units
(HR, Finance). Every governed row knows its entity."""
import pytest
from sqlalchemy.exc import IntegrityError

from app.core.clock import business_today
from app.domain.org.structure import create_default_entity, default_entity
from app.models import (
    BreachIncident, ConsentReceipt, DataCategory, DataRecord, DpiaAssessment, Entity, EntityDomain,
    Membership, Organization, RopaEntry, Unit,
)


def _org(db, slug="o2", country="GB"):
    o = Organization(name=slug.upper(), slug=slug, primary_domain=f"{slug}.test", country=country,
                     tier="core", status="active")
    db.add(o)
    db.commit()
    return o


def _cat(db, org_id=1, entity_id=None, name="HR"):
    c = DataCategory(organization_id=org_id, entity_id=entity_id, name=name, retention_period_days=30)
    db.add(c)
    db.commit()
    return c


def test_create_default_entity_copies_org_country_and_domain(db):
    org = _org(db, "acme", "GH")
    ent = create_default_entity(db, org)
    assert ent.organization_id == org.id and ent.country == "GH" and ent.name == org.name
    dom = db.query(EntityDomain).filter_by(entity_id=ent.id).one()
    assert dom.domain == "acme.test" and dom.status == "pending"


def test_test_organisation_starts_with_one_entity(db, entity_id):
    assert db.query(Entity).filter_by(organization_id=1).one().id == entity_id


def test_category_without_entity_goes_to_the_default_entity(db, entity_id):
    assert _cat(db).entity_id == entity_id


def test_organisation_without_entity_gets_one_on_first_use(db):
    org = _org(db)
    cat = _cat(db, org.id)
    assert cat.entity_id == default_entity(db, org.id).id
    assert db.query(Entity).filter_by(organization_id=org.id).count() == 1


def test_record_inherits_its_category_entity(db, entity_id):
    ghana = Entity(organization_id=1, name="Acme Ghana", country="GH")
    db.add(ghana)
    db.commit()
    cat = _cat(db, entity_id=ghana.id)
    rec = DataRecord(organization_id=1, category_id=cat.id, record_reference="R-1",
                     collection_date=business_today())
    db.add(rec)
    db.commit()
    assert rec.entity_id == ghana.id


def test_moving_a_record_to_another_entitys_category_moves_the_record(db, entity_id):
    ghana = Entity(organization_id=1, name="Acme Ghana", country="GH")
    db.add(ghana)
    db.commit()
    home, away = _cat(db), _cat(db, entity_id=ghana.id, name="GH HR")
    rec = DataRecord(organization_id=1, category_id=home.id, record_reference="R-1",
                     collection_date=business_today())
    db.add(rec)
    db.commit()
    rec.category_id = away.id
    db.commit()
    assert rec.entity_id == ghana.id


def test_record_entity_must_match_category(db, entity_id):
    ghana = Entity(organization_id=1, name="Acme Ghana", country="GH")
    db.add(ghana)
    db.commit()
    cat = _cat(db)
    db.add(DataRecord(organization_id=1, entity_id=ghana.id, category_id=cat.id, record_reference="R-1",
                      collection_date=business_today()))
    with pytest.raises(ValueError):
        db.commit()
    db.rollback()


def test_row_cannot_use_another_organisations_entity(db):
    other = create_default_entity(db, _org(db))
    db.add(DataCategory(organization_id=1, entity_id=other.id, name="x", retention_period_days=1))
    with pytest.raises(ValueError):
        db.commit()
    db.rollback()


def test_unit_must_belong_to_the_records_entity(db, entity_id):
    ghana = Entity(organization_id=1, name="Acme Ghana", country="GH")
    db.add(ghana)
    db.commit()
    ghana_hr = Unit(organization_id=1, entity_id=ghana.id, name="HR")
    db.add(ghana_hr)
    db.commit()
    cat = _cat(db)
    db.add(DataRecord(organization_id=1, unit_id=ghana_hr.id, category_id=cat.id, record_reference="R-1",
                      collection_date=business_today()))
    with pytest.raises(ValueError):
        db.commit()
    db.rollback()


def test_other_governed_rows_get_an_entity(db, entity_id):
    from app.core.clock import utcnow
    cat = _cat(db)
    rec = DataRecord(organization_id=1, category_id=cat.id, record_reference="R-1", collection_date=business_today())
    db.add(rec)
    db.commit()
    rows = [RopaEntry(organization_id=1, activity_name="Payroll"),
            DpiaAssessment(organization_id=1, title="CCTV", category_id=cat.id),
            BreachIncident(organization_id=1, reference="B-1", title="Lost laptop", discovered_at=utcnow(),
                           notify_deadline=utcnow()),
            ConsentReceipt(organization_id=1, record_id=rec.id, data_subject_ref="S-1", purpose="marketing",
                           given_at=utcnow(), receipt_hash="0" * 64)]
    db.add_all(rows)
    db.commit()
    assert {r.entity_id for r in rows} == {entity_id}


def test_category_requires_organization(db):
    db.add(DataCategory(name="orphan", retention_period_days=1))
    with pytest.raises((IntegrityError, ValueError)):
        db.commit()
    db.rollback()


def test_verified_domain_unique_across_groups(db, entity_id):
    e2 = create_default_entity(db, _org(db))
    db.add(EntityDomain(organization_id=1, entity_id=entity_id, domain="shared.com", status="verified", method="dns"))
    db.commit()
    db.add(EntityDomain(organization_id=e2.organization_id, entity_id=e2.id, domain="shared.com",
                        status="verified", method="dns"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_pending_claims_on_the_same_domain_are_allowed(db, entity_id):
    e2 = create_default_entity(db, _org(db))
    db.add_all([EntityDomain(organization_id=1, entity_id=entity_id, domain="contested.com", status="pending"),
                EntityDomain(organization_id=e2.organization_id, entity_id=e2.id, domain="contested.com",
                             status="pending")])
    db.commit()


def test_membership_scope_values_constrained(db, auth_user):
    db.add(Membership(user_id=auth_user.id, organization_id=1, scope_type="planet", scope_id=1, role="owner"))
    with pytest.raises(Exception):
        db.commit()
    db.rollback()
