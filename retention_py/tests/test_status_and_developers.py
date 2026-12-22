"""The public status page (app/routes/status.py) and API reference (app/routes/developers.py)."""

import re
from datetime import timedelta

import pytest

from app.core.clock import utcnow
from app.models import JobRun
from app.routes import api_v1, developers, status


@pytest.fixture(autouse=True)
def _fresh_reading():
    status.reset_cache()
    yield
    status.reset_cache()


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def _job(db, minutes_ago):
    db.add(JobRun(job_name="email", holder="t", status="success", started_at=utcnow() - timedelta(minutes=minutes_ago)))
    db.commit()


def test_everything_working_signed_out(client, db):
    _job(db, 1)
    r = client.get("/status")
    assert r.status_code == 200
    assert "Everything is working." in r.text
    assert "no-store" in r.headers["cache-control"]
    j = client.get("/status.json")
    assert j.status_code == 200
    assert j.json()["status"] == "operational"
    assert [c["key"] for c in j.json()["components"]] == ["app", "worker"]


def test_a_quiet_worker_is_reported(client, db):
    _job(db, status.WORKER_STALE_MINUTES + 5)
    r = client.get("/status")
    assert "Part of SafeData is not working." in r.text
    assert "Nothing is lost" in r.text
    j = client.get("/status.json")
    assert j.status_code == 503
    assert {c["key"]: c["status"] for c in j.json()["components"]} == {"app": "operational", "worker": "down"}


def test_no_job_ever_run_counts_as_not_working(client, db):
    assert client.get("/status.json").json()["components"][1]["status"] == "down"


def test_database_down_is_down_for_both_and_says_no_error_text(client, monkeypatch):
    def boom():
        raise RuntimeError("password authentication failed for user x")

    monkeypatch.setitem(status.checks, "db", boom)
    r = client.get("/status")
    assert "password" not in r.text
    j = client.get("/status.json")
    assert j.status_code == 503
    assert {c["status"] for c in j.json()["components"]} == {"down"}


def test_checks_are_cached(client, db, monkeypatch):
    calls = []
    monkeypatch.setitem(status.checks, "db", lambda: calls.append(1) or True)
    monkeypatch.setitem(status.checks, "worker", lambda: True)
    for _ in range(4):
        client.get("/status")
        client.get("/status.json")
    assert calls == [1]


def test_the_footer_links_to_the_status_page_and_the_api_reference(client):
    html = client.get("/faq").text
    assert 'href="/status"' in html and 'href="/developers"' in html


def test_an_outside_status_page_replaces_the_link(client, monkeypatch):
    monkeypatch.setenv("STATUS_PAGE_URL", "https://status.example.com")
    html = client.get("/faq").text
    assert 'href="https://status.example.com"' in html and 'href="/status"' not in html


def test_api_reference_is_public_and_matches_the_code(client):
    r = client.get("/developers")
    assert r.status_code == 200
    text = _text(r.text)
    assert f"up to {api_v1.MAX_BATCH_SIZE} records" in text
    assert f"up to {api_v1.MAX_REF_LEN} characters" in text
    assert f"After {api_v1.FAILED_AUTH_PER_MIN} calls with a wrong key" in text
    assert "SafeData_k1_" in text
    for name, _what in developers.PERMISSIONS:
        assert f"{name}" in text


def test_every_api_call_the_reference_names_exists(client):
    from main import app

    paths = {getattr(r, "path", "") for r in app.routes}
    named = set(re.findall(r"/api/v1/[a-z/_]+", client.get("/developers").text))
    assert named, "the page names no calls"
    missing = sorted(p.rstrip("/") for p in named if p.rstrip("/") not in paths)
    assert not missing, missing


def test_every_api_v1_route_is_in_the_reference(client):
    from main import app

    text = client.get("/developers").text
    for r in app.routes:
        path = getattr(r, "path", "")
        if path.startswith("/api/v1/") and path != "/api/v1/health":
            assert path in text, path


def test_the_permissions_listed_are_the_ones_a_key_can_have():
    import inspect

    from app.routes import integrations_routes

    src = inspect.getsource(integrations_routes.handle_create_key)
    allowed = re.search(r"allowed = \(([^)]*)\)", src).group(1)
    assert {p.strip().strip('"') for p in allowed.split(",") if p.strip()} == {n for n, _ in developers.PERMISSIONS}
    assert developers.RATE_LIMIT_RANGE == (1, 6000)
    assert "1 <= rate_limit_per_min <= 6000" in src
