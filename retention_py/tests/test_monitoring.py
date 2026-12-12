"""Production-readiness audit 2026-12-04: errors reach someone before a customer reports them.

Error reports go to Sentry when SENTRY_DSN is set. SafeData holds personal data, so a report
carries no cookies, form bodies, query strings, auth headers or user details: only the error,
the code path and the request id."""
from app.core import monitoring


def _event():
    return {
        "request": {
            "url": "https://app.test/records/5?email=ada@acme.ng",
            "query_string": "email=ada@acme.ng",
            "cookies": {"SafeData_session": "secret"},
            "data": {"password": "hunter2", "notes": "medical"},
            "headers": {"Cookie": "a=b", "Authorization": "Bearer sd_x", "X-Api-Key": "sd_y",
                        "X-Request-Id": "r-1", "User-Agent": "Mozilla"},
            "env": {"REMOTE_ADDR": "203.0.113.7"},
        },
        "user": {"email": "ada@acme.ng", "ip_address": "203.0.113.7", "id": 7},
        "exception": {"values": [{"type": "ValueError"}]},
    }


def test_reports_carry_no_personal_data():
    out = monitoring.scrub(_event(), {})
    req = out["request"]
    assert req["url"] == "https://app.test/records/5"
    for gone in ("query_string", "cookies", "data", "env"):
        assert gone not in req
    assert set(req["headers"]) == {"X-Request-Id", "User-Agent"}
    assert out["user"] == {"id": 7}
    assert out["exception"]["values"][0]["type"] == "ValueError"


def test_nothing_is_sent_without_a_dsn(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    assert monitoring.init("web") is False


def test_a_dsn_turns_it_on_with_the_scrubber(monkeypatch):
    seen = {}
    monkeypatch.setenv("SENTRY_DSN", "https://key@o1.ingest.de.sentry.io/1")
    monkeypatch.setattr(monitoring, "_sentry_init", lambda **kw: seen.update(kw))
    assert monitoring.init("worker") is True
    assert seen["send_default_pii"] is False and seen["before_send"] is monitoring.scrub
    assert seen["server_name"] == "worker" and seen["environment"]
