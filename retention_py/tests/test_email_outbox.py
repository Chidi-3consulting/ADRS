"""Mail goes through the outbox: the page returns at once, a background thread sends the
message, the worker retries failures, and a finished message keeps no body."""
from datetime import timedelta

import pytest

from app import config, helpers
from app.core.clock import utcnow
from app.models import EmailOutbox


@pytest.fixture
def smtp(monkeypatch):
    """A mail server that accepts or refuses, with deliveries run inline instead of on a thread."""
    sent, state = [], {"fail": 0}

    def fake_send(to, subject, body):
        if state["fail"]:
            state["fail"] -= 1
            raise ConnectionError("mail server unreachable")
        sent.append((to, subject, body))

    monkeypatch.setattr(config, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(helpers, "_smtp_send", fake_send)
    monkeypatch.setattr(helpers, "start_email_delivery", lambda row_id: helpers.deliver_outbox_message(row_id))
    return sent, state


def _rows(db):
    db.expire_all()
    return db.query(EmailOutbox).order_by(EmailOutbox.id).all()


def test_a_message_is_queued_sent_and_its_body_cleared(db, smtp):
    sent, _ = smtp
    assert helpers.send_system_email(db, "a@t.local", "Reset your password", "<a href='x'>link</a>") is True
    (row,) = _rows(db)
    assert sent == [("a@t.local", "Reset your password", "<a href='x'>link</a>")]
    assert (row.status, row.attempts, row.html_body) == ("sent", 1, "")


def test_header_injection_is_still_stripped_before_queueing(db, smtp):
    sent, _ = smtp
    helpers.send_system_email(db, "a@t.local\r\nBcc: x@evil.test", "Hi\r\nBcc: y@evil.test", "body")
    assert sent[0][0] == "a@t.localBcc:x@evil.test" and "\n" not in sent[0][1]


def test_a_failed_send_is_retried_by_the_worker(db, smtp):
    sent, state = smtp
    state["fail"] = 1
    helpers.send_system_email(db, "b@t.local", "Welcome", "body")
    (row,) = _rows(db)
    assert (row.status, row.attempts, sent) == ("pending", 1, [])
    assert "unreachable" in row.last_error
    assert helpers.deliver_due_emails(db)["due"] == 0  # not yet time
    row.next_attempt_at = utcnow() - timedelta(seconds=1)
    db.commit()
    result = helpers.deliver_due_emails(db)
    assert result["sent"] == 1 and _rows(db)[0].status == "sent" and len(sent) == 1


def test_a_message_that_keeps_failing_is_given_up_and_its_body_cleared(db, smtp):
    _, state = smtp
    state["fail"] = 99
    helpers.send_system_email(db, "c@t.local", "Invite", "secret link")
    for _ in range(helpers.EMAIL_MAX_ATTEMPTS):
        row = _rows(db)[0]
        if row.status != "pending":
            break
        row.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
        helpers.deliver_due_emails(db)
    row = _rows(db)[0]
    assert (row.status, row.attempts, row.html_body) == ("failed", helpers.EMAIL_MAX_ATTEMPTS, "")


def test_old_finished_rows_are_deleted(db, smtp):
    helpers.send_system_email(db, "d@t.local", "Old", "body")
    row = _rows(db)[0]
    row.created_at = utcnow() - timedelta(days=helpers.EMAIL_OUTBOX_KEEP_DAYS + 1)
    db.commit()
    assert helpers.deliver_due_emails(db)["purged"] == 1 and _rows(db) == []


def test_without_a_mail_server_nothing_is_queued(db, monkeypatch):
    monkeypatch.setattr(config, "SMTP_HOST", "")
    assert helpers.send_system_email(db, "e@t.local", "Dev", "body") is True
    assert _rows(db) == []


def test_the_worker_runs_the_email_job_every_minute():
    from app.worker.jobs import JOBS

    job = next(j for j in JOBS if j.name == "email")
    assert job.interval_seconds == 60
