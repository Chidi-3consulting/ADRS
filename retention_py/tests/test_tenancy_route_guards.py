"""Phase 1B task 5: every page and action is guarded by the permission map, server-side."""
import pytest

from app.core.clock import business_today
from app.models import DataCategory, DataRecord, Entity, Membership

ROLES = ["owner", "admin", "privacy_officer", "data_owner", "contributor", "auditor", "viewer"]
GOV = {"owner", "admin", "privacy_officer"}
GET_EXPECT = {
    "/dashboard": set(ROLES),
    "/categories": set(ROLES),
    "/records": set(ROLES),
    "/categories/create": GOV,
    "/ropa/create": GOV,
    "/import": GOV | {"data_owner", "contributor"},
    "/audit": GOV | {"auditor"},
    "/reports": GOV | {"auditor", "viewer"},
    "/recalculations": GOV,
    "/attachments": GOV | {"auditor"},
    "/users": {"owner", "admin"},
    "/settings": {"owner", "admin"},
    "/integrations": {"owner", "admin"},
    "/integrations/systems": {"owner", "admin"},
    "/admin/retention": {"owner", "admin"},
    "/billing": {"owner"},
    "/structure": {"owner", "admin"},
    "/domains": {"owner", "admin"},
}


@pytest.mark.parametrize("role", ROLES)
def test_get_guards(client, login_as, make_user, role):
    login_as(client, make_user(role))
    for path, allowed in GET_EXPECT.items():
        status = client.get(path, follow_redirects=False).status_code
        if role in allowed:
            assert status == 200, f"{role} should reach {path}, got {status}"
        else:
            assert status == 403, f"{role} must be denied {path}, got {status}"


@pytest.mark.parametrize("path,data", [
    ("/categories/create", {"name": "X"}),
    ("/ropa/create", {"activity_name": "X"}),
])
def test_data_owner_cannot_post_governance_changes(client, login_as, make_user, path, data):
    login_as(client, make_user("data_owner"))
    assert client.post(path, data=data, follow_redirects=False).status_code == 403


def test_viewer_cannot_import(client, login_as, make_user):
    login_as(client, make_user("viewer"))
    r = client.post("/import", files={"file": ("x.csv", b"a,b\n", "text/csv")}, follow_redirects=False)
    assert r.status_code == 403


def test_role_change_takes_effect_immediately(client, db, login_as, make_user):
    u = make_user("owner")
    login_as(client, u)
    assert client.get("/users", follow_redirects=False).status_code == 200
    db.query(Membership).filter_by(user_id=u.id).update({"role": "viewer"})
    db.commit()
    assert client.get("/users", follow_redirects=False).status_code == 403


def test_anonymous_redirected_to_login(client):
    r = client.get("/categories/create", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_forbidden_page_is_html_for_browsers(client, login_as, make_user):
    login_as(client, make_user("viewer"))
    r = client.get("/users", follow_redirects=False)
    assert r.status_code == 403 and "text/html" in r.headers["content-type"]


def test_auditor_sees_every_record_not_just_their_own(client, db, login_as, make_user):
    cat = DataCategory(organization_id=1, name="C", retention_period_days=30)
    db.add(cat)
    db.commit()
    db.add(DataRecord(organization_id=1, category_id=cat.id, record_reference="AUD-REF-1",
                      collection_date=business_today()))
    db.commit()
    login_as(client, make_user("auditor"))
    assert "AUD-REF-1" in client.get("/records").text


def test_entity_scope_hides_sibling_entity_records(client, db, login_as, make_user, entity_id):
    sibling = Entity(organization_id=1, name="Sibling", country="GB")
    db.add(sibling)
    db.commit()
    cat = DataCategory(organization_id=1, entity_id=sibling.id, name="sib", retention_period_days=1)
    db.add(cat)
    db.commit()
    rec = DataRecord(organization_id=1, category_id=cat.id, record_reference="SIB-1",
                     collection_date=business_today())
    db.add(rec)
    db.commit()
    login_as(client, make_user("privacy_officer", scope_type="entity", scope_id=entity_id))
    assert client.get(f"/records/view/{rec.id}", follow_redirects=False).status_code in (303, 404)
    assert "SIB-1" not in client.get("/records").text
    assert client.get(f"/categories/view/{cat.id}", follow_redirects=False).status_code in (303, 404)


def test_importing_a_file_with_no_rows_does_not_crash(client, login_as, make_user):
    login_as(client, make_user("owner"))
    r = client.post("/import", files={"file": ("x.csv", b"record_reference,category_id\n", "text/csv")},
                    follow_redirects=False)
    assert r.status_code < 500


def test_every_signed_in_route_has_a_permission_guard():
    """A new page added without require(...) fails here instead of being open to every role."""
    from fastapi.routing import APIRoute

    from main import app
    tenant_modules = {"dashboard", "categories", "records", "app_pages", "integrations_routes", "recalculations",
                      "retention_admin", "import_records", "ropa", "structure", "team"}
    # open to anyone signed in (or public), on purpose
    allowed = {"/profile", "/profile/sessions/revoke-others", "/context/switch", "/invite/accept", "/legal", "/locked",
               "/import/sample"}

    def guarded(dep):
        return any(getattr(d.call, "__qualname__", "").startswith("require.") or guarded(d)
                   for d in dep.dependencies)
    missing = []
    for r in app.routes:
        if isinstance(r, APIRoute) and r.endpoint.__module__.rsplit(".", 1)[-1] in tenant_modules:
            if r.path not in allowed and not guarded(r.dependant):
                missing.append(f"{sorted(r.methods)} {r.path}")
    assert missing == []
