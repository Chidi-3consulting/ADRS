"""Flutterwave: the hosted checkout a subscription is paid through, and the check of a payment.

Only two calls are made, both with the secret key in the Authorization header:

POST {base}/v3/payments                       starts a hosted checkout for one payment and returns
                                              the page the customer pays on (card, bank transfer,
                                              USSD). Nothing is charged by this call.
GET  {base}/v3/transactions/<id>/verify       what Flutterwave itself says about a transaction.
                                              A payment is recorded only from this answer, never
                                              from what a browser or a webhook body claims.

Settings (all optional; without the secret key the Pay buttons are not shown):

FLUTTERWAVE_SECRET_KEY    the account's secret key (FLWSECK-... or FLWSECK_TEST-... in test mode)
FLUTTERWAVE_WEBHOOK_HASH  the "secret hash" set on the account's webhook settings; Flutterwave
                          sends it in the verif-hash header of each webhook
FLUTTERWAVE_API_BASE      https://api.flutterwave.com unless set (tests point it elsewhere)

No card number, bank account or other payment detail of the customer reaches SafeData: the
customer types them on Flutterwave's page.
"""

from __future__ import annotations

import hmac
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CURRENCIES = ("NGN", "USD")

logger = logging.getLogger(__name__)

DEFAULT_BASE = "https://api.flutterwave.com"
TIMEOUT_SECONDS = 15
PAYMENT_OPTIONS = "card,banktransfer,ussd"


class FlutterwaveError(RuntimeError):
    """Flutterwave could not be reached or refused the call; the message is safe to log.
    ``status`` is Flutterwave's HTTP status when it answered, else None."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status

    @property
    def refused(self) -> bool:
        """Flutterwave answered that the request was wrong or the thing is unknown (4xx): retrying will not help."""
        return self.status is not None and 400 <= self.status < 500


def secret_key() -> str:
    return (os.getenv("FLUTTERWAVE_SECRET_KEY") or "").strip()


def configured() -> bool:
    return bool(secret_key())


def test_mode() -> bool:
    return "_TEST" in secret_key().upper()


def api_base() -> str:
    return (os.getenv("FLUTTERWAVE_API_BASE") or DEFAULT_BASE).rstrip("/")


def webhook_hash_ok(header_value: str | None) -> bool:
    """True when the verif-hash header matches FLUTTERWAVE_WEBHOOK_HASH (constant-time)."""
    expected = (os.getenv("FLUTTERWAVE_WEBHOOK_HASH") or "").strip()
    if not expected or not header_value:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), header_value.strip().encode("utf-8"))


def minor_units(amount) -> int | None:
    """An amount as Flutterwave sends it (a number or a string), in the currency's smallest unit
    (kobo, cents), or None when it is not one."""
    try:
        value = Decimal(str(amount))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not value.is_finite() or value < 0:
        return None
    return int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def major(amount_minor: int) -> str:
    return f"{Decimal(amount_minor) / 100:.2f}"


def _default_request(method: str, url: str, headers: dict, json_body: dict | None, timeout: int):
    import requests

    return requests.request(method, url, headers=headers, json=json_body, timeout=timeout, allow_redirects=False)


def _call(method: str, path: str, body: dict | None = None, request: Callable | None = None) -> dict:
    key = secret_key()
    if not key:
        raise FlutterwaveError("Flutterwave is not set up on this server")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "SafeData-Billing/1"}
    try:
        resp = (request or _default_request)(method, api_base() + path, headers, body, TIMEOUT_SECONDS)
    except Exception as exc:
        raise FlutterwaveError(f"Flutterwave could not be reached ({type(exc).__name__})") from None
    try:
        data = resp.json()
    except Exception:
        data = None
    if not isinstance(data, dict) or not (200 <= int(resp.status_code) < 300) or data.get("status") != "success":
        message = data.get("message") if isinstance(data, dict) else None
        raise FlutterwaveError(
            f"Flutterwave answered HTTP {resp.status_code}" + (f": {str(message)[:120]}" if message else ""),
            status=int(resp.status_code),
        )
    return data


def start_checkout(
    *,
    tx_ref: str,
    amount_minor: int,
    currency: str,
    email: str,
    name: str,
    redirect_url: str,
    title: str,
    description: str,
    meta: dict | None = None,
    request: Callable | None = None,
) -> str:
    """The address of Flutterwave's payment page for this amount. Charges nothing."""
    if currency not in CURRENCIES:
        raise FlutterwaveError(f"{currency} is not taken here")
    body = {
        "tx_ref": tx_ref,
        "amount": major(amount_minor),
        "currency": currency,
        "redirect_url": redirect_url,
        "payment_options": PAYMENT_OPTIONS if currency == "NGN" else "card",
        "customer": {"email": email, "name": name[:100]},
        "customizations": {"title": title[:60], "description": description[:150]},
        "meta": meta or {},
    }
    data = _call("POST", "/v3/payments", body, request)
    link = (data.get("data") or {}).get("link") if isinstance(data.get("data"), dict) else None
    if not isinstance(link, str) or not link.startswith("https://"):
        raise FlutterwaveError("Flutterwave gave no payment page")
    return link


@dataclass(frozen=True)
class Transaction:
    id: str
    tx_ref: str
    status: str
    amount_minor: int | None
    currency: str
    method: str | None

    @property
    def successful(self) -> bool:
        return self.status == "successful"


def verify(transaction_id, request: Callable | None = None) -> Transaction:
    """What Flutterwave says about one transaction on this account."""
    text = str(transaction_id or "").strip()
    if not text.isdigit() or len(text) > 20:
        raise FlutterwaveError("not a Flutterwave transaction id")
    data = _call("GET", f"/v3/transactions/{text}/verify", None, request).get("data")
    if not isinstance(data, dict):
        raise FlutterwaveError("Flutterwave gave no transaction")
    return Transaction(
        id=str(data.get("id") or text),
        tx_ref=str(data.get("tx_ref") or ""),
        status=str(data.get("status") or "").lower(),
        amount_minor=minor_units(data.get("amount")),
        currency=str(data.get("currency") or "").upper(),
        method=(str(data.get("payment_type"))[:40] if data.get("payment_type") else None),
    )
