"""The guided setup page (/getting-started): four steps whose state comes from the group's data, with
the department and invitation forms posting to the existing routes and coming back here."""
import pytest

from app.models import DataCategory, DataRecord, OrganizationInvitation, Unit


@pytest.fixture
def outbox(monkeypatch):
    from app.routes import team
    sent = []
    monkeypatch.setattr(team, "send_system_email", lambda db, to, subject, html: sent.append((to, html)) or True)
    return sent


def _steps(page: str) -> dict:
    """data-step -> whether its card shows the done mark."""
    out = {}
    for step in ("structure", "rules", "team", "records"):
        card = page.split(f'data-step="{step}"', 1)[1].split("</li>", 1)[0]
        out[step] = "bi-check-circle-fill" in card
    return out


def test_a_new_group_sees_four_open_steps(client, db, login_as, make_user):
    login_as(client, make_user("owner"))
    page = client.get("/getting-started")
    assert page.status_code == 200
    assert "Set up SafeData" in page.text and "0 of 4 done" in page.text
    assert _steps(page.text) == {"structure": False, "rules": False, "team": False, "records": False}
    assert 'href="/records"' in page.text and 'href="/import"' in page.text


@pytest.mark.parametrize("role", ["privacy_officer", "data_owner", "contributor", "auditor", "viewer"])
def test_only_owners_and_administrators_open_the_setup(client, login_as, make_user, role):
    login_as(client, make_user(role))
    assert client.get("/getting-started", follow_redirects=False).status_code == 403


def test_adding_a_department_from_the_setup_comes_back_to_it(client, db, login_as, make_user, entity_id):
    login_as(client, make_user("owner"))
    r = client.post("/structure/units", data={"entity_id": entity_id, "name": "HR", "next": "/getting-started"},
                    follow_redirects=False)
    assert r.headers["location"] == "/getting-started?added_unit=1"
    assert db.query(Unit).filter_by(name="HR").count() == 1
    page = client.get(r.headers["location"]).text
    assert _steps(page)["structure"] and "Department added." in page and "1 of 4 done" in page


def test_inviting_from_the_setup_comes_back_to_it(client, db, login_as, make_user, outbox):
    login_as(client, make_user("owner"))
    r = client.post("/users/invite", data={"email": "dpo@acme.test", "name": "Dee", "role": "privacy_officer",
                                           "scope": "group", "next": "/getting-started"}, follow_redirects=False)
    assert r.headers["location"] == "/getting-started?invited=1" and outbox[-1][0] == "dpo@acme.test"
    assert db.query(OrganizationInvitation).filter_by(email="dpo@acme.test").count() == 1
    assert _steps(client.get("/getting-started").text)["team"]


@pytest.mark.parametrize("next_", ["https://evil.test/", "//evil.test", "/dashboard", ""])
def test_any_other_next_goes_to_the_usual_page(client, login_as, make_user, entity_id, outbox, next_):
    login_as(client, make_user("owner"))
    r = client.post("/users/invite", data={"email": "x@acme.test", "name": "X", "role": "viewer",
                                           "scope": "group", "next": next_}, follow_redirects=False)
    assert r.headers["location"] == "/users?invited=1"
    r = client.post("/structure/units", data={"entity_id": entity_id, "name": "Ops", "next": next_},
                    follow_redirects=False)
    assert r.headers["location"] == "/structure"


def test_rules_and_records_count_once_they_exist(client, db, login_as, make_user):
    login_as(client, make_user("owner"))
    cat = DataCategory(organization_id=1, name="Staff files", description="", compliance_framework="NDPA",
                       legal_basis="contract", retention_period_days=365, retention_period_label="1 year",
                       disposal_method="delete", disposal_trigger="date_based")
    db.add(cat)
    db.commit()
    db.add(DataRecord(organization_id=1, category_id=cat.id, record_reference="R-1", status="active"))
    db.commit()
    steps = _steps(client.get("/getting-started").text)
    assert steps["rules"] and steps["records"]


def test_the_dashboard_checklist_links_to_the_setup(client, login_as, make_user):
    login_as(client, make_user("owner"))
    assert 'href="/getting-started"' in client.get("/dashboard").text
