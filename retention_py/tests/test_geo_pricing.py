"""
Tests for Geo-Location Detection and Dynamic Multi-Currency Pricing.
"""
import pytest
from app.helpers import (
    detect_visitor_currency, get_visitor_country,
    CURRENCY_DATA, COUNTRY_TO_CURRENCY,
)


class MockRequest:
    def __init__(self, headers=None, query_params=None):
        self.headers = headers or {}
        self.query_params = query_params or {}


def test_detect_visitor_currency():
    assert detect_visitor_currency("NG")["code"] == "NGN"
    assert detect_visitor_currency("ZA")["code"] == "ZAR"
    assert detect_visitor_currency("GB")["code"] == "GBP"
    assert detect_visitor_currency("FR")["code"] == "EUR"
    assert detect_visitor_currency("KE")["code"] == "KES"
    assert detect_visitor_currency("GH")["code"] == "GHS"
    assert detect_visitor_currency("US")["code"] == "USD"
    assert detect_visitor_currency("UNKNOWN")["code"] == "USD"


def test_get_visitor_country_from_cloudflare_header():
    req = MockRequest(headers={"CF-IPCountry": "ZA"})
    assert get_visitor_country(req) == "ZA"


def test_get_visitor_country_from_query_override():
    req = MockRequest(query_params={"country": "NG"})
    assert get_visitor_country(req) == "NG"


def test_untrusted_proxy_spoof_rejection(monkeypatch):
    """In production, spoofed geo headers from untrusted direct IPs must be ignored."""
    import app.helpers as helpers

    class ClientObj:
        host = "198.51.100.42"  # Untrusted external IP

    req = MockRequest(headers={"CF-IPCountry": "NG"})
    req.client = ClientObj()

    # Simulate production with trusted proxy set to Cloudflare internal IP 10.0.0.1
    monkeypatch.setattr(helpers, "IS_PRODUCTION", True)
    monkeypatch.setattr(helpers, "TRUSTED_PROXIES", "10.0.0.1, 10.0.0.2")

    # Untrusted client sending CF-IPCountry: NG should fall back to default US
    country = get_visitor_country(req)
    assert country == "US"

