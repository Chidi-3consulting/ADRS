"""Paying for SafeData through Flutterwave (app/core/payments.py, app/core/flutterwave.py): what is
charged, how a payment is checked before it counts, and what happens when a paid time ends."""

import re
import types
from datetime import datetime, timedelta

import pytest

from app.core import flutterwave, payments, pricing
from app.core.clock import utcnow
from app.models import Organization, PaymentTransaction

HASH = "a-long-webhook-passphrase"


class FakeFlutterwave:
    def __init__(self):
        self.calls = []
        self.transactions = {}

    def add(self, txn_id, tx_ref, amount, status="successful", currency="NGN", payment_type="card"):
        self.transactions[str(txn_id)] = {
            "id": int(txn_id),
            "tx_ref": tx_ref,
            "amount": amount,
            "currency": currency,
            "status": status,
            "payment_type": payment_type,
        }

    def __call__(self, method, url, headers, json_body, timeout):
        self.calls.append((method, url, json_body))
        assert headers["Authorization"] == "Bearer FLWSECK_TEST-unit"
        if method == "POST" and url.endswith("/v3/payments"):
            return _resp(
                200, {"status": "success", "data": {"link": "https://checkout.flutterwave.com/v3/hosted/pay/x"}}
            )
        match = re.search(r"/v3/transactions/(\d+)/verify$", url)
        if match and match.group(1) in self.transactions:
            return _resp(200, {"status": "success", "data": self.transactions[match.group(1)]})
        return _resp(404, {"status": "error", "message": "No transaction was found for this id"})


def _resp(code, body):
    return types.SimpleNamespace(status_code=code, json=lambda: body)


@pytest.fixture
def flw(monkeypatch):
    fake = FakeFlutterwave()
    monkeypatch.setenv("FLUTTERWAVE_SECRET_KEY", "FLWSECK_TEST-unit")
    monkeypatch.setenv("FLUTTERWAVE_WEBHOOK_HASH", HASH)
    monkeypatch.setattr(flutterwave, "_default_request", fake)
    return fake


def _org(db, **fields):
    org = db.get(Organization, 1)
    defaults = dict(
        plan="starter",
        status="trial",
        subscription_status="trial",
        billing_mode="standard",
        country="NG",
        paid_through=None,
        billing_email=None,
    )
    for k, v in {**defaults, **fields}.items():
        setattr(org, k, v)
    db.commit()
    return org


# ----------------------------------------------------------------------------- what is charged
def test_nigeria_pays_the_naira_price_and_others_their_bands_dollar_price(db):
    org = _org(db, country="NG")
    q = pricing.quote("starter", "NG")
    monthly = payments.charge_for(org, "starter", "monthly")
    assert (monthly.currency, monthly.amount_minor) == ("NGN", q.monthly_local * 100)
    assert payments.charge_for(org, "growth", "yearly").amount_minor == pricing.quote("growth", "NG").yearly_local * 100
    org.country = "GH"
    gh = payments.charge_for(org, "starter", "monthly")
    assert (gh.currency, gh.amount_minor) == ("USD", pricing.quote("starter", "GH").monthly_usd * 100)
    org.country = "GB"
    assert payments.charge_for(org, "starter", "yearly").amount_minor == 49 * 10 * 100


@pytest.mark.parametrize(
    "plan,period,code",
    [("enterprise", "monthly", "enterprise"), ("platinum", "monthly", "plan"), ("starter", "weekly", "plan")],
)
def test_what_cannot_be_bought_online_is_refused(db, plan, period, code):
    with pytest.raises(payments.PaymentError) as err:
        payments.charge_for(_org(db), plan, period)
    assert err.value.code == code


def test_a_month_or_a_year_from_any_day():
    assert payments.add_months(datetime(2027, 1, 31, 9), 1) == datetime(2027, 2, 28, 9)
    assert payments.add_months(datetime(2028, 2, 29), 12) == datetime(2029, 2, 28)
    assert payments.add_months(datetime(2026, 12, 15), 1) == datetime(2027, 1, 15)


def test_references_name_one_group():
    ref = payments.new_reference(42)
    assert payments.parse_reference(ref) == 42 and payments.new_reference(42) != ref
    for bad in ("", "sd.42", "sd.x.0123456789abcdef0123", "fg.42.0123456789abcdef0123", ref + "\n", ref + "0"):
        assert payments.parse_reference(bad) is None, bad


# ----------------------------------------------------------------------------- starting a payment
def test_start_records_a_pending_payment_and_asks_flutterwave_for_its_page(db, make_user, flw):
    org = _org(db, billing_email="accounts@test.local")
    owner = make_user("owner")
    link = payments.start(db, org, owner, "starter", "yearly", "https://safedata.example/billing/flutterwave/return")
    assert link.startswith("https://checkout.flutterwave.com/")
    row = db.query(PaymentTransaction).one()
    assert row.status == "pending" and row.plan_key == "starter" and row.period == "yearly"
    _, url, body = flw.calls[-1]
    assert url == "https://api.flutterwave.com/v3/payments"
    assert body["tx_ref"] == row.reference and body["currency"] == "NGN"
    assert body["amount"] == flutterwave.major(row.amount_kobo) and body["customer"]["email"] == "accounts@test.local"
    assert body["payment_options"] == "card,banktransfer,ussd"


def test_start_refuses_without_setup_for_exempt_groups_and_when_the_group_is_too_big(db, make_user, flw, monkeypatch):
    owner = make_user("owner")
    with pytest.raises(payments.PaymentError) as err:
        payments.start(db, _org(db, billing_mode="internal"), owner, "starter", "monthly", "https://x/r")
    assert err.value.code == "exempt"
    for _ in range(6):
        make_user("viewer")
    with pytest.raises(payments.PaymentError) as err:
        payments.start(db, _org(db), owner, "starter", "monthly", "https://x/r")  # Starter allows 5 users
    assert err.value.code == "fits" and "allows 5" in str(err.value)
    monkeypatch.delenv("FLUTTERWAVE_SECRET_KEY")
    with pytest.raises(payments.PaymentError) as err:
        payments.start(db, _org(db), owner, "growth", "monthly", "https://x/r")
    assert err.value.code == "setup"
    assert db.query(PaymentTransaction).count() == 0


# ----------------------------------------------------------------------------- recording a payment
def _pending(db, make_user, flw, period="monthly", **org_fields):
    org = _org(db, **org_fields)
    payments.start(db, org, make_user("owner"), "growth", period, "https://x/r")
    return org, db.query(PaymentTransaction).order_by(PaymentTransaction.id.desc()).first()


def test_a_verified_payment_activates_the_plan_for_a_month(db, make_user, flw):
    org, row = _pending(db, make_user, flw)
    now = datetime(2027, 1, 10, 12)
    flw.add(501, row.reference, flutterwave.major(row.amount_kobo), payment_type="ussd")
    result = payments.record(db, "501", now=now)
    assert result.outcome == "received" and result.org_id == 1
    db.refresh(org)
    db.refresh(row)
    assert (org.plan, org.subscription_status, org.status) == ("growth", "active", "active")
    assert org.paid_through == datetime(2027, 2, 10, 12) and org.billing_period == "monthly"
    assert row.status == "success" and row.flutterwave_id == "501" and row.method == "ussd"
    assert payments.record(db, "501", now=now).why == "already recorded"


def test_paying_early_adds_to_the_time_already_paid(db, make_user, flw):
    org, row = _pending(
        db,
        make_user,
        flw,
        period="yearly",
        subscription_status="active",
        status="active",
        paid_through=datetime(2027, 3, 1),
    )
    flw.add(502, row.reference, flutterwave.major(row.amount_kobo))
    payments.record(db, "502", now=datetime(2027, 2, 20))
    db.refresh(org)
    assert org.paid_through == datetime(2028, 3, 1)


@pytest.mark.parametrize(
    "amount_delta,currency,status,why",
    [
        (-100, "NGN", "successful", "amount or currency differs"),
        (0, "USD", "successful", "amount or currency differs"),
        (0, "NGN", "pending", None),
    ],
)
def test_a_payment_that_does_not_match_changes_nothing(db, make_user, flw, amount_delta, currency, status, why):
    org, row = _pending(db, make_user, flw)
    flw.add(503, row.reference, flutterwave.major(row.amount_kobo + amount_delta), currency=currency, status=status)
    result = payments.record(db, "503")
    assert result.why == why and result.outcome in ("ignored", "pending")
    db.refresh(org)
    assert org.subscription_status == "trial" and org.paid_through is None


def test_a_failed_payment_is_marked_and_unknown_ones_are_ignored(db, make_user, flw):
    _, row = _pending(db, make_user, flw)
    flw.add(504, row.reference, flutterwave.major(row.amount_kobo), status="failed")
    assert payments.record(db, "504").outcome == "failed"
    db.refresh(row)
    assert row.status == "failed"
    assert payments.record(db, "999").why == "unknown transaction"
    flw.add(505, "someone-else", "999")
    assert payments.record(db, "505").why == "not a SafeData payment"


def test_a_reference_naming_another_group_cannot_pay_for_this_one(db, make_user, flw):
    other = Organization(
        name="Other", slug="other", primary_domain="other.test", country="NG", status="trial", plan="starter"
    )
    db.add(other)
    db.commit()
    _, row = _pending(db, make_user, flw)
    forged = row.reference.replace("sd.1.", f"sd.{other.id}.", 1)
    flw.add(506, forged, flutterwave.major(row.amount_kobo))
    assert payments.record(db, "506").why == "no such payment"
    db.refresh(row)
    assert row.status == "pending"


# ----------------------------------------------------------------------------- the pages
def test_an_owner_pays_from_the_billing_page_and_comes_back_active(client, db, login_as, make_user, flw):
    _org(db)
    owner = make_user("owner")
    login_as(client, owner)
    page = client.get("/billing")
    assert page.status_code == 200 and 'data-testid="pay-buttons"' in page.text and "test mode" in page.text
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    r = client.post(
        "/billing/checkout", data={"csrf_token": token, "plan": "starter", "period": "monthly"}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"].startswith("https://checkout.flutterwave.com/")
    row = db.query(PaymentTransaction).one()
    assert flw.calls[-1][2]["redirect_url"].endswith("/billing/flutterwave/return")
    flw.add(601, row.reference, flutterwave.major(row.amount_kobo))
    back = client.get("/billing/flutterwave/return?status=successful&transaction_id=601", follow_redirects=False)
    assert back.status_code == 303 and back.headers["location"] == "/billing?payment=received"
    page = client.get("/billing?payment=received").text
    assert "subscription is active" in page and f"/billing/receipts/{row.id}" in page
    receipt = client.get(f"/billing/receipts/{row.id}")
    assert receipt.status_code == 200 and row.reference in receipt.text
    refused = client.post(
        "/billing/checkout",
        data={"csrf_token": token, "plan": "enterprise", "period": "monthly"},
        follow_redirects=False,
    )
    assert refused.headers["location"] == "/billing?payment=refused&why=enterprise"


def test_only_owners_pay_and_receipts_are_the_groups_own(client, db, login_as, make_user, flw):
    _org(db)
    other = Organization(
        name="Other", slug="other", primary_domain="other.test", country="NG", status="active", plan="starter"
    )
    db.add(other)
    db.commit()
    foreign = PaymentTransaction(
        organization_id=other.id,
        reference=payments.new_reference(other.id),
        amount_kobo=100,
        currency="NGN",
        plan_tier="core",
        status="success",
        plan_key="starter",
        period="monthly",
        completed_at=utcnow(),
    )
    db.add(foreign)
    db.commit()
    viewer = make_user("viewer")
    login_as(client, viewer)
    assert client.get("/billing", follow_redirects=False).status_code in (303, 403)
    owner = make_user("owner")
    login_as(client, owner)
    assert client.get(f"/billing/receipts/{foreign.id}").status_code == 404


def test_the_webhook_needs_the_passphrase_and_checks_with_flutterwave(client, db, make_user, flw):
    org, row = _pending(db, make_user, flw)
    flw.add(701, row.reference, flutterwave.major(row.amount_kobo))
    event = {"event": "charge.completed", "data": {"id": 701, "amount": 1, "status": "successful"}}
    assert client.post("/webhooks/flutterwave", json=event).status_code == 401
    assert client.post("/webhooks/flutterwave", json=event, headers={"verif-hash": "nope"}).status_code == 401
    assert client.post("/webhooks/flutterwave", json=event, headers={"verif-hash": HASH}).status_code == 200
    db.refresh(org)
    assert org.subscription_status == "active"


def test_the_webhook_is_hidden_until_set_up(client, monkeypatch):
    monkeypatch.delenv("FLUTTERWAVE_SECRET_KEY", raising=False)
    assert client.post("/webhooks/flutterwave", json={}, headers={"verif-hash": HASH}).status_code == 404


# ----------------------------------------------------------------------------- when paid time ends
def test_reminder_then_past_due_then_locked(db, make_user, monkeypatch):
    sent = []
    monkeypatch.setattr("app.helpers.enqueue_email", lambda to, subject, body: sent.append((to, subject)) or True)
    make_user("owner", email="boss@test.local")
    org = _org(db, subscription_status="active", status="active", paid_through=datetime(2027, 3, 1), plan="growth")
    assert payments.sweep(db, now=datetime(2027, 2, 1)) == {"reminded": 0, "past_due": 0, "cancelled": 0}
    assert payments.sweep(db, now=datetime(2027, 2, 23))["reminded"] == 1
    assert payments.sweep(db, now=datetime(2027, 2, 24))["reminded"] == 0  # once
    assert payments.sweep(db, now=datetime(2027, 3, 1, 0, 1))["past_due"] == 1
    db.refresh(org)
    assert org.subscription_status == "past_due"
    assert payments.sweep(db, now=datetime(2027, 3, 10))["cancelled"] == 0
    assert payments.sweep(db, now=datetime(2027, 3, 15, 1))["cancelled"] == 1
    db.refresh(org)
    assert org.subscription_status == "cancelled"
    assert [s[1].split("]")[1].strip()[:20] for s in sent] == [
        "Your subscription re",
        "Your subscription ha",
        "Your workspace is lo",
    ]
    assert all(to == "boss@test.local" for to, _ in sent)


def test_groups_that_never_paid_online_are_left_alone(db):
    _org(db, subscription_status="active", status="active", paid_through=None)
    _org(db, subscription_status="active", billing_mode="complimentary", paid_through=utcnow() - timedelta(days=90))
    assert payments.sweep(db) == {"reminded": 0, "past_due": 0, "cancelled": 0}
