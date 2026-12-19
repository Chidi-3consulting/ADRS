"""Decision 2026-12-14: a Data Owner edits the record references in the categories they own and
asks for their disposal. Asking is all it does: the record waits for a Privacy Officer,
Administrator or Owner to approve, so no record is ever deleted on a Data Owner's word alone."""
import pytest

from app.core.clock import business_today
from app.core.permissions import role_has
from app.models import DataCategory, DataRecord

PW = "Xyq9$mNpL2!k"  # make_user's default password, used for the step-up check


@pytest.fixture
def owner_user(make_user):
    return make_user("data_owner")


def _record(db, entity_id, owner_id, ref="CUST-0042", dual=False):
    cat = DataCategory(organization_id=1, entity_id=entity_id, name=f"Cat {ref}", retention_period_days=30,
                       owner_id=owner_id, requires_dual_approval=dual)
    db.add(cat)
    db.commit()
    rec = DataRecord(organization_id=1, category_id=cat.id, record_reference=ref, collection_date=business_today())
    db.add(rec)
    db.commit()
    return rec


@pytest.mark.parametrize("role,perm,expected", [
    ("data_owner", "records.edit", True),
    ("data_owner", "records.dispose.request", True),
    ("data_owner", "records.dispose.approve", False),
    ("data_owner", "records.legal_hold", False),
    ("contributor", "records.edit", False),
    ("contributor", "records.dispose.request", False),
])
def test_permission_map(role, perm, expected):
    assert role_has(role, perm) is expected


def test_data_owner_edits_a_record_in_their_category(client, db, entity_id, login_as, owner_user):
    rec = _record(db, entity_id, owner_user.id)
    login_as(client, owner_user)
    assert client.get(f"/records/edit/{rec.id}").status_code == 200
    r = client.post(f"/records/edit/{rec.id}", data={"record_reference": "CUST-0042-B",
                                                      "collection_date": business_today().isoformat()},
                    follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.get(DataRecord, rec.id).record_reference == "CUST-0042-B"


def test_data_owner_cannot_edit_another_owners_record(client, db, entity_id, login_as, make_user, owner_user):
    rec = _record(db, entity_id, make_user("data_owner").id)
    login_as(client, owner_user)
    assert client.get(f"/records/edit/{rec.id}").status_code == 403
    r = client.post(f"/records/edit/{rec.id}", data={"record_reference": "X",
                                                      "collection_date": business_today().isoformat()},
                    follow_redirects=False)
    assert r.status_code == 403


def test_data_owner_request_waits_for_approval(client, db, entity_id, login_as, owner_user):
    rec = _record(db, entity_id, owner_user.id, dual=False)  # a governance role would dispose this at once
    login_as(client, owner_user)
    r = client.post(f"/records/dispose/{rec.id}", data={"auth_credential": PW}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    rec = db.get(DataRecord, rec.id)
    assert rec.status == "disposal_requested"
    assert rec.disposal_requested_by == owner_user.id
    assert rec.disposed_at is None


def test_data_owner_cannot_request_disposal_of_another_owners_record(client, db, entity_id, login_as, make_user,
                                                                       owner_user):
    rec = _record(db, entity_id, make_user("data_owner").id)
    login_as(client, owner_user)
    r = client.post(f"/records/dispose/{rec.id}", data={"auth_credential": PW}, follow_redirects=False)
    assert r.status_code == 403
    db.expire_all()
    assert db.get(DataRecord, rec.id).status != "disposal_requested"


def test_privacy_officer_still_disposes_at_once_without_dual_approval(client, db, entity_id, login_as, make_user):
    rec = _record(db, entity_id, None, dual=False)
    login_as(client, make_user("privacy_officer"))
    client.post(f"/records/dispose/{rec.id}", data={"auth_credential": PW}, follow_redirects=False)
    db.expire_all()
    assert db.get(DataRecord, rec.id).status == "disposed"


@pytest.mark.parametrize("path", ["/records/approve/{id}", "/records/disposal_approve/{id}"])
def test_data_owner_cannot_approve(client, db, entity_id, login_as, make_user, owner_user, path):
    rec = _record(db, entity_id, owner_user.id)
    rec.status = "disposal_requested"
    rec.disposal_requested_by = make_user("privacy_officer").id
    db.commit()
    login_as(client, owner_user)
    r = client.post(path.format(id=rec.id), data={"decision": "approve", "auth_credential": PW},
                    follow_redirects=False)
    assert r.status_code == 403
    db.expire_all()
    assert db.get(DataRecord, rec.id).status == "disposal_requested"


def test_data_owner_cannot_bulk_dispose(client, db, entity_id, login_as, owner_user):
    rec = _record(db, entity_id, owner_user.id)
    login_as(client, owner_user)
    r = client.post("/records/bulk_dispose", data={"record_ids": str(rec.id), "auth_credential": PW},
                    follow_redirects=False)
    assert r.status_code == 403
    db.expire_all()
    assert db.get(DataRecord, rec.id).status != "disposed"


def test_record_page_shows_a_data_owner_edit_and_request_only(client, db, entity_id, login_as, owner_user):
    rec = _record(db, entity_id, owner_user.id)
    login_as(client, owner_user)
    html = client.get(f"/records/view/{rec.id}").text
    assert f"/records/edit/{rec.id}" in html
    assert f'data-action="/records/dispose/{rec.id}"' in html
    assert "Request disposal" in html
    assert "Execute Safe Disposal Now" not in html
    assert "Apply hold" not in html  # legal holds stay with governance roles


def test_record_page_hides_approval_from_a_data_owner(client, db, entity_id, login_as, make_user, owner_user):
    rec = _record(db, entity_id, owner_user.id)
    rec.status = "disposal_requested"
    rec.disposal_requested_by = owner_user.id
    db.commit()
    login_as(client, owner_user)
    html = client.get(f"/records/view/{rec.id}").text
    assert "/records/disposal_approve/" not in html
    assert "Awaiting approval" in html


def test_records_list_offers_bulk_disposal_to_approvers_only(client, db, entity_id, login_as, make_user, owner_user):
    _record(db, entity_id, owner_user.id)
    login_as(client, owner_user)
    assert "Safe Dispose Selected" not in client.get("/records").text
    login_as(client, make_user("privacy_officer"))
    assert "Safe Dispose Selected" in client.get("/records").text
