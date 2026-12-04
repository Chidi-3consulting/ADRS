"""Phase 1B task 6: new rows land in the right entity (and unit), and a group can add its
companies and departments (e.g. MTN Group adds MTN Ghana, then its HR unit)."""
from app.core.clock import business_today
from app.helpers import provision_org_categories
from app.models import DataCategory, DataRecord, Entity, RopaEntry, Unit


def _ghana(db):
    e = Entity(organization_id=1, name="Acme Ghana", country="GH")
    db.add(e)
    db.commit()
    return e


def _cat(db, entity_id, name="C"):
    c = DataCategory(organization_id=1, entity_id=entity_id, name=name, retention_period_days=30)
    db.add(c)
    db.commit()
    return c


def test_category_create_uses_the_creators_entity_not_the_groups_first(client, db, login_as, make_user, entity_id):
    ghana = _ghana(db)
    login_as(client, make_user("privacy_officer", scope_type="entity", scope_id=ghana.id))
    client.post("/categories/create", data={"name": "Payroll"})
    assert db.query(DataCategory).filter_by(name="Payroll").one().entity_id == ghana.id


def test_group_owner_can_pick_the_entity(client, db, login_as, make_user, entity_id):
    ghana = _ghana(db)
    login_as(client, make_user("owner"))
    client.post("/categories/create", data={"name": "GH Payroll", "entity_id": ghana.id})
    client.post("/categories/create", data={"name": "NG Payroll"})
    assert db.query(DataCategory).filter_by(name="GH Payroll").one().entity_id == ghana.id
    assert db.query(DataCategory).filter_by(name="NG Payroll").one().entity_id == entity_id


def test_entity_scoped_user_cannot_create_in_another_entity(client, db, login_as, make_user, entity_id):
    ghana = _ghana(db)
    login_as(client, make_user("privacy_officer", scope_type="entity", scope_id=entity_id))
    r = client.post("/categories/create", data={"name": "Sneaky", "entity_id": ghana.id}, follow_redirects=False)
    assert r.status_code == 403
    assert db.query(DataCategory).filter_by(name="Sneaky").count() == 0


def test_category_frameworks_follow_the_entitys_country(client, db, login_as, make_user):
    ghana = _ghana(db)
    login_as(client, make_user("owner"))
    client.post("/categories/create", data={"name": "GH Payroll", "entity_id": ghana.id})
    from app.helpers import get_country_regulations
    cat = db.query(DataCategory).filter_by(name="GH Payroll").one()
    assert cat.compliance_framework == ",".join(get_country_regulations("GH"))


def test_record_inherits_category_entity_and_takes_a_unit(client, db, login_as, make_user, entity_id):
    unit = Unit(organization_id=1, entity_id=entity_id, name="HR")
    db.add(unit)
    db.commit()
    cat = _cat(db, entity_id)
    login_as(client, make_user("owner"))
    client.post("/records/create", data={"record_reference": "R-1", "category_id": cat.id,
                                         "collection_date": "2026-01-01", "unit_id": unit.id})
    rec = db.query(DataRecord).filter_by(record_reference="R-1").one()
    assert rec.entity_id == entity_id and rec.unit_id == unit.id


def test_unit_member_records_go_to_their_unit(client, db, login_as, make_user, entity_id):
    unit = Unit(organization_id=1, entity_id=entity_id, name="HR")
    db.add(unit)
    db.commit()
    cat = _cat(db, entity_id)
    login_as(client, make_user("contributor", scope_type="unit", scope_id=unit.id))
    r = client.post("/records/create", data={"record_reference": "HR-9", "category_id": cat.id,
                                             "collection_date": "2026-01-01"}, follow_redirects=False)
    assert r.status_code == 303
    assert db.query(DataRecord).filter_by(record_reference="HR-9").one().unit_id == unit.id


def test_record_unit_from_another_entity_is_refused(client, db, login_as, make_user, entity_id):
    ghana = _ghana(db)
    gh_hr = Unit(organization_id=1, entity_id=ghana.id, name="HR")
    db.add(gh_hr)
    db.commit()
    cat = _cat(db, entity_id)
    login_as(client, make_user("owner"))
    r = client.post("/records/create", data={"record_reference": "X-1", "category_id": cat.id,
                                             "collection_date": "2026-01-01", "unit_id": gh_hr.id},
                    follow_redirects=False)
    assert r.status_code == 400
    assert db.query(DataRecord).filter_by(record_reference="X-1").count() == 0


def test_ropa_create_sets_entity_and_rejects_hidden_categories(client, db, login_as, make_user, entity_id):
    ghana = _ghana(db)
    gh_cat = _cat(db, ghana.id, "GH")
    login_as(client, make_user("privacy_officer", scope_type="entity", scope_id=entity_id))
    client.post("/ropa/create", data={"activity_name": "Payroll processing"})
    assert db.query(RopaEntry).one().entity_id == entity_id
    r = client.post("/ropa/create", data={"activity_name": "Peek", "category_id": gh_cat.id}, follow_redirects=False)
    assert r.status_code == 404
    assert db.query(RopaEntry).count() == 1


def test_provisioning_into_a_named_entity(db, entity_id):
    ghana = _ghana(db)
    provision_org_categories(db, 1, "GH", entity_id=ghana.id)
    provision_org_categories(db, 1, "NG", entity_id=entity_id)
    gh = db.query(DataCategory).filter_by(entity_id=ghana.id).all()
    ng = db.query(DataCategory).filter_by(entity_id=entity_id).all()
    assert gh and ng
    # the same seed name may exist once per entity
    assert len({c.name for c in gh}) == len(gh)


# ── structure page ──

def test_owner_adds_an_entity_with_its_countrys_schedules(client, db, login_as, make_user):
    login_as(client, make_user("owner"))
    assert client.get("/structure").status_code == 200
    r = client.post("/structure/entities", data={"name": "Acme Ghana", "legal_name": "Acme Ghana Ltd",
                                                  "country": "GH", "seed": "1"}, follow_redirects=False)
    assert r.status_code == 303
    ghana = db.query(Entity).filter_by(name="Acme Ghana").one()
    assert ghana.country == "GH" and ghana.legal_name == "Acme Ghana Ltd"
    assert db.query(DataCategory).filter_by(entity_id=ghana.id).count() > 0
    assert "Acme Ghana" in client.get("/structure").text


def test_owner_adds_a_unit(client, db, login_as, make_user, entity_id):
    login_as(client, make_user("owner"))
    client.post("/structure/units", data={"entity_id": entity_id, "name": "Human Resources"})
    assert db.query(Unit).filter_by(entity_id=entity_id, name="Human Resources").count() == 1


def test_unit_cannot_be_added_to_another_groups_entity(client, db, login_as, make_user):
    from app.domain.org.structure import create_default_entity
    from app.models import Organization
    o2 = Organization(name="O2", slug="o2", primary_domain="o2.test", country="GB", tier="core", status="active")
    db.add(o2)
    db.commit()
    foreign = create_default_entity(db, o2)
    login_as(client, make_user("owner"))
    r = client.post("/structure/units", data={"entity_id": foreign.id, "name": "Spy"}, follow_redirects=False)
    assert r.status_code == 404
    assert db.query(Unit).count() == 0


def test_bad_country_is_refused(client, db, login_as, make_user):
    login_as(client, make_user("owner"))
    r = client.post("/structure/entities", data={"name": "X", "country": "Narnia"}, follow_redirects=False)
    assert r.status_code == 422
    assert db.query(Entity).filter_by(name="X").count() == 0


def test_privacy_officer_cannot_change_structure(client, login_as, make_user):
    login_as(client, make_user("privacy_officer"))
    assert client.get("/structure", follow_redirects=False).status_code == 403
    assert client.post("/structure/entities", data={"name": "X", "country": "GH"},
                       follow_redirects=False).status_code == 403


# ── CSV import ──

def _import(client, rows):
    body = "record_reference,category_name,collection_date\n" + "".join(f"{r},{c},2026-01-01\n" for r, c in rows)
    return client.post("/import", files={"file": ("r.csv", body.encode(), "text/csv")}, follow_redirects=False)


def test_import_refuses_a_category_id_from_another_organisation(client, db, login_as, make_user):
    from app.domain.org.structure import create_default_entity
    from app.models import Organization
    o2 = Organization(name="O2", slug="o2", primary_domain="o2.test", country="GB", tier="core", status="active")
    db.add(o2)
    db.commit()
    foreign = DataCategory(organization_id=o2.id, entity_id=create_default_entity(db, o2).id, name="F",
                           retention_period_days=30)
    db.add(foreign)
    db.commit()
    login_as(client, make_user("owner"))
    r = _import(client, [("X-1", foreign.id)])
    assert r.status_code == 200
    assert db.query(DataRecord).filter_by(record_reference="X-1").count() == 0


def test_import_by_category_name_shared_by_two_companies_is_refused(client, db, login_as, make_user, entity_id):
    ghana = _ghana(db)
    _cat(db, entity_id, "Payroll")
    gh = _cat(db, ghana.id, "Payroll")
    login_as(client, make_user("owner"))
    _import(client, [("AMB-1", "Payroll"), ("GH-1", gh.id)])
    assert db.query(DataRecord).filter_by(record_reference="AMB-1").count() == 0
    assert db.query(DataRecord).filter_by(record_reference="GH-1").one().entity_id == ghana.id


def test_import_by_a_unit_member_files_into_their_unit(client, db, login_as, make_user, entity_id):
    unit = Unit(organization_id=1, entity_id=entity_id, name="HR")
    db.add(unit)
    db.commit()
    _cat(db, entity_id, "Payroll")
    login_as(client, make_user("contributor", scope_type="unit", scope_id=unit.id))
    _import(client, [("HR-7", "Payroll")])
    assert db.query(DataRecord).filter_by(record_reference="HR-7").one().unit_id == unit.id
