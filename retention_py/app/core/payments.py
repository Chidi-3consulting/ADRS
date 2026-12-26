"""Paying for SafeData through Flutterwave: a month or a year of a plan at a time.

An Owner picks a plan (Starter or Growth; Enterprise is agreed with us) and monthly or yearly on
the billing page. SafeData records a pending payment, starts a Flutterwave hosted checkout for
the price on that page, and sends the Owner there to pay by card (and, in naira, by bank
transfer or USSD). Groups in Nigeria pay the naira price; everyone else pays the US dollar price
of their country's band (app/core/pricing.py).

Flutterwave sends the Owner back to /billing/flutterwave/return and calls /webhooks/flutterwave.
Both only pass a transaction id: SafeData asks Flutterwave's API about it and marks the payment
successful only when Flutterwave says it succeeded, in the currency asked for, for at least the
amount asked for, with a reference SafeData made for this group. A payment reported twice is
recorded once.

A successful payment moves the group to the plan, marks the subscription active and runs it a
month or a year from today, or from the end of the time already paid for. There is no automatic
renewal: the worker (``sweep``) reminds the Owners seven days before the end, marks the
subscription past due when it ends (everything still works, with a banner) and cancels it
SAFEDATA_PAYMENT_GRACE_DAYS (14) days later, which locks the workspace the way an ended trial
does: people can still take their data out and the Owner can still pay. Groups that never paid
online (paid_through is empty), 3Consulting's own group and complimentary access are left alone.
"""

from __future__ import annotations

import calendar
import html
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import flutterwave, limits, pricing
from app.core.clock import utcnow
from app.models import Membership, Organization, PaymentTransaction, User

log = logging.getLogger("safedata.payments")

PERIODS = {"monthly": 1, "yearly": 12}
REMIND_DAYS = 7
DEFAULT_GRACE_DAYS = 14
_REF_RE = re.compile(r"sd\.(\d{1,12})\.([0-9a-f]{20})")
RESULT_MESSAGES = {
    "received": "Thank you. Your payment was received and your subscription is active.",
    "pending": "Flutterwave has not confirmed this payment yet. This page updates as soon as it does.",
    "failed": "The payment did not go through, so nothing was charged. You can try again.",
    "error": "The payment could not be checked just now. If you paid, this page updates shortly.",
}


class PaymentError(ValueError):
    """A payment that cannot start. ``code`` names the reason (REFUSALS holds what the Owner reads)."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or REFUSALS.get(code, code))
        self.code = code


REFUSALS = {
    "setup": "Paying online is not set up yet. Write to us to pay by bank transfer.",
    "exempt": "Your group does not pay for SafeData: its access is internal or complimentary.",
    "enterprise": "Enterprise is agreed with you. Write to us and we will send an order form.",
    "plan": "Choose one of the plans on this page, monthly or yearly.",
    "fits": "Your group is larger than that plan allows. Choose a larger plan, or remove some companies, users or "
    "records first.",
    "email": "Add a billing email address first, so Flutterwave can send the receipt.",
    "later": "Flutterwave could not start the payment just now. Try again in a minute.",
}


def grace_days() -> int:
    try:
        return max(0, min(60, int(os.environ.get("SAFEDATA_PAYMENT_GRACE_DAYS", DEFAULT_GRACE_DAYS))))
    except ValueError:
        return DEFAULT_GRACE_DAYS


def add_months(moment: datetime, months: int) -> datetime:
    month = moment.month - 1 + months
    year = moment.year + month // 12
    month = month % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def money(amount_minor: int | None, currency: str) -> str:
    if amount_minor is None:
        return ""
    symbol = {"NGN": "₦", "USD": "$"}.get(currency, currency + " ")
    return f"{symbol}{amount_minor / 100:,.2f}"


@dataclass(frozen=True)
class Charge:
    plan: pricing.Plan
    period: str
    currency: str
    amount_minor: int

    @property
    def display(self) -> str:
        return money(self.amount_minor, self.currency)


def charge_for(org: Organization, plan_key: str, period: str) -> Charge:
    """What the plan costs this group for one period, in the currency it pays in."""
    if period not in PERIODS:
        raise PaymentError("plan")
    plan = next((p for p in pricing.PLANS if p.key == plan_key), None)
    if plan is None:
        raise PaymentError("plan")
    if plan.custom:
        raise PaymentError("enterprise")
    q = pricing.quote(plan.key, org.country)
    if q.currency == "NGN":
        major = q.monthly_local if period == "monthly" else q.yearly_local
        return Charge(plan, period, "NGN", int(major) * 100)
    major = q.monthly_usd if period == "monthly" else q.yearly_usd
    return Charge(plan, period, "USD", int(major) * 100)


def _check_fits(db: Session, org: Organization, plan: pricing.Plan) -> None:
    for kind, label in (("companies", "companies"), ("users", "users"), ("records", "records")):
        cap = limits.limit_of(plan, kind)
        if cap is None:
            continue
        in_use = limits.used(db, org.id, kind)
        if in_use > cap:
            raise PaymentError("fits", f"Your group has {in_use:,} {label} and {plan.name} allows {cap:,}.")


def new_reference(org_id: int) -> str:
    return f"sd.{int(org_id)}.{secrets.token_hex(10)}"


def parse_reference(ref: str) -> int | None:
    match = _REF_RE.fullmatch(ref or "")
    return int(match.group(1)) if match else None


def owner_emails(db: Session, org_id: int) -> list[str]:
    now = utcnow()
    rows = (
        db.query(User.email, Membership.expires_at)
        .join(Membership, Membership.user_id == User.id)
        .filter(
            Membership.organization_id == org_id,
            Membership.role == "owner",
            Membership.scope_type == "group",
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
        .execution_options(skip_tenant_filter=True)
        .all()
    )
    return sorted({email.lower() for email, ends in rows if email and (ends is None or ends > now)})


def start(db: Session, org: Organization, user: User, plan_key: str, period: str, return_url: str, request=None) -> str:
    """Record a pending payment and return Flutterwave's page for it. Commits."""
    if not flutterwave.configured():
        raise PaymentError("setup")
    if (org.billing_mode or "standard") != "standard":
        raise PaymentError("exempt")
    charge = charge_for(org, plan_key, period)
    _check_fits(db, org, charge.plan)
    email = (org.billing_email or user.email or "").strip()
    if not email:
        raise PaymentError("email")
    ref = new_reference(org.id)
    row = PaymentTransaction(
        organization_id=org.id,
        reference=ref,
        amount_kobo=charge.amount_minor,
        currency=charge.currency,
        plan_tier="core",
        status="pending",
        provider="flutterwave",
        plan_key=charge.plan.key,
        period=period,
        created_by=user.id,
    )
    db.add(row)
    db.commit()
    try:
        return flutterwave.start_checkout(
            tx_ref=ref,
            amount_minor=charge.amount_minor,
            currency=charge.currency,
            email=email,
            name=org.name,
            redirect_url=return_url,
            title="SafeData",
            description=f"SafeData {charge.plan.name}, {period}",
            meta={"group": org.id},
            request=request,
        )
    except flutterwave.FlutterwaveError as exc:
        log.warning("payment checkout not started for organisation %s (%s)", org.id, exc)
        row.status = "failed"
        row.provider_data = {"error": "checkout not started"}
        db.commit()
        raise PaymentError("later") from None


@dataclass
class Result:
    outcome: str  # received, pending, failed, ignored, error
    org_id: int | None = None
    payment_id: int | None = None
    why: str | None = None


def record(db: Session, transaction_id, request=None, now: datetime | None = None) -> Result:
    """Ask Flutterwave about a transaction and, when it paid for one of our pending payments,
    apply it. Safe to call any number of times for one transaction. Commits."""
    try:
        txn = flutterwave.verify(transaction_id, request=request)
    except flutterwave.FlutterwaveError as exc:
        log.warning("Flutterwave transaction %s not checked (%s)", str(transaction_id)[:20], exc)
        return Result("ignored", why="unknown transaction") if exc.refused else Result("error", why="not checked")
    org_id = parse_reference(txn.tx_ref)
    if org_id is None:
        return Result("ignored", why="not a SafeData payment")
    row = (
        db.query(PaymentTransaction)
        .filter(PaymentTransaction.reference == txn.tx_ref, PaymentTransaction.organization_id == org_id)
        .execution_options(skip_tenant_filter=True)
        .first()
    )
    if row is None:
        return Result("ignored", org_id=org_id, why="no such payment")
    if row.status == "success":
        return Result("received", org_id=org_id, payment_id=row.id, why="already recorded")
    if not txn.successful:
        if txn.status in ("failed", "cancelled"):
            row.status = "failed"
            row.completed_at = now or utcnow()
            db.commit()
            return Result("failed", org_id=org_id, payment_id=row.id)
        return Result("pending", org_id=org_id, payment_id=row.id)
    if txn.currency != row.currency or not txn.amount_minor or txn.amount_minor < row.amount_kobo:
        log.error(
            "Flutterwave payment %s for %s does not match what was asked (%s %s)",
            txn.id,
            row.reference,
            txn.currency,
            txn.amount_minor,
        )
        return Result("ignored", org_id=org_id, payment_id=row.id, why="amount or currency differs")
    org = db.query(Organization).filter(Organization.id == org_id).execution_options(skip_tenant_filter=True).one()
    moment = now or utcnow()
    running = (
        org.paid_through is not None and org.paid_through > moment and org.subscription_status in ("active", "past_due")
    )
    begins = org.paid_through if running else moment
    ends = add_months(begins, PERIODS.get(row.period or "monthly", 1))
    row.status = "success"
    row.completed_at = moment
    row.flutterwave_id = txn.id
    row.method = txn.method
    row.period_start, row.period_end = begins, ends
    row.provider_data = {"amount_minor": txn.amount_minor, "currency": txn.currency}
    org.plan = row.plan_key or org.plan
    org.subscription_status = "active"
    if org.status == "trial":
        org.status = "active"
    org.paid_through = ends
    org.billing_period = row.period
    org.last_payment_at = moment
    org.renewal_notice_for = None
    try:
        db.commit()
    except IntegrityError:  # the same Flutterwave transaction, recorded a moment ago elsewhere
        db.rollback()
        return Result("received", org_id=org_id, payment_id=row.id, why="already recorded")
    from app.helpers import log_audit

    log_audit(
        db,
        org_id,
        "subscription_paid",
        "payment",
        row.id,
        None,
        {
            "plan": row.plan_key,
            "period": row.period,
            "amount_minor": row.amount_kobo,
            "currency": row.currency,
            "paid_through": ends.isoformat(),
            "flutterwave_id": txn.id,
        },
    )
    return Result("received", org_id=org_id, payment_id=row.id)


# ----------------------------------------------------------------------------- the worker's job
def _mail(db: Session, org: Organization, subject: str, lines: list[str]) -> int:
    from app.helpers import enqueue_email

    to = owner_emails(db, org.id)
    extra = (org.billing_email or "").strip().lower()
    if extra and extra not in to:
        to.append(extra)
    body = "".join(f"<p>{html.escape(line)}</p>" for line in lines)
    return sum(1 for address in to if enqueue_email(address, subject, body))


def sweep(db: Session, now: datetime | None = None) -> dict:
    """Remind, mark past due and cancel the subscriptions paid online."""
    from app.config import APP_URL
    from app.helpers import log_audit

    now = now or utcnow()
    link = f"{APP_URL.rstrip('/')}/billing" if APP_URL else "the Billing page in SafeData"
    out = {"reminded": 0, "past_due": 0, "cancelled": 0}
    orgs = (
        db.query(Organization)
        .filter(
            Organization.paid_through.isnot(None),
            Organization.billing_mode == "standard",
            Organization.subscription_status.in_(("active", "past_due")),
        )
        .execution_options(skip_tenant_filter=True)
        .all()
    )
    for org in orgs:
        ends = org.paid_through
        if org.subscription_status == "active" and now >= ends:
            org.subscription_status = "past_due"
            db.commit()
            _mail(
                db,
                org,
                "[SafeData] Your subscription has ended",
                [
                    f"Your SafeData subscription for {org.name} ended on {ends:%d %B %Y}.",
                    f"Everything keeps working for {grace_days()} more days. Renew it at {link}.",
                ],
            )
            log_audit(
                db, org.id, "subscription_past_due", "organization", org.id, None, {"paid_through": ends.isoformat()}
            )
            out["past_due"] += 1
        elif org.subscription_status == "past_due" and now >= ends + timedelta(days=grace_days()):
            org.subscription_status = "cancelled"
            db.commit()
            _mail(
                db,
                org,
                "[SafeData] Your workspace is locked until you renew",
                [
                    f"The SafeData subscription for {org.name} ended on {ends:%d %B %Y} and was not renewed.",
                    "Your data is safe. People can still sign in to export it, and an Owner can renew at "
                    f"{link} to unlock the workspace at once.",
                ],
            )
            log_audit(
                db,
                org.id,
                "subscription_cancelled_unpaid",
                "organization",
                org.id,
                None,
                {"paid_through": ends.isoformat()},
            )
            out["cancelled"] += 1
        elif (
            org.subscription_status == "active"
            and now >= ends - timedelta(days=REMIND_DAYS)
            and org.renewal_notice_for != ends
        ):
            org.renewal_notice_for = ends
            db.commit()
            _mail(
                db,
                org,
                f"[SafeData] Your subscription renews by {ends:%d %B %Y}",
                [
                    f"The SafeData subscription for {org.name} is paid until {ends:%d %B %Y}.",
                    f"Renew it before then at {link} to keep the workspace open. Nothing is charged automatically.",
                ],
            )
            out["reminded"] += 1
    return out
