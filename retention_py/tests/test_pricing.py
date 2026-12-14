"""Prices approved 2026-12-14 (launch programme decision D9): three plans, regional bands from
the World Bank income groups, yearly at ten times the monthly price."""

import pytest

from app.core import pricing


def test_three_plans_in_order():
    assert [p.key for p in pricing.PLANS] == ["starter", "growth", "enterprise"]
    assert [p.monthly_usd for p in pricing.PLANS] == [49, 199, 799]


def test_plan_limits():
    starter, growth, enterprise = pricing.PLANS
    assert (starter.companies, starter.users, starter.records) == (1, 5, 10_000)
    assert (growth.companies, growth.users, growth.records) == (5, 25, 250_000)
    assert enterprise.custom and enterprise.price_from


@pytest.mark.parametrize(
    "country,band",
    [
        ("GB", "A"),
        ("US", "A"),
        ("DE", "A"),
        ("ZA", "B"),
        ("BR", "B"),
        ("MX", "B"),
        ("NG", "C"),
        ("KE", "C"),
        ("GH", "C"),
        ("IN", "C"),
        ("UG", "D"),
        ("MW", "D"),
        ("ET", "D"),
    ],
)
def test_country_bands(country, band):
    assert pricing.band_for(country) == band


def test_unknown_country_pays_full_price():
    assert pricing.band_for("ZZ") == "A"
    assert pricing.band_for(None) == "A"
    assert pricing.band_for("ng") == "C"


@pytest.mark.parametrize(
    "country,plan,monthly",
    [
        ("GB", "starter", 49),
        ("GB", "growth", 199),
        ("GB", "enterprise", 799),
        ("ZA", "starter", 29),  # 49 x 60% = 29.4
        ("NG", "starter", 20),
        ("NG", "growth", 80),
        ("NG", "enterprise", 320),
        ("UG", "starter", 12),  # 49 x 25% = 12.25
    ],
)
def test_band_prices_in_whole_dollars(country, plan, monthly):
    q = pricing.quote(plan, country)
    assert q.monthly_usd == monthly
    assert q.yearly_usd == monthly * 10


def test_nigeria_local_prices_match_the_approved_table():
    q = {p: pricing.quote(p, "NG") for p in ("starter", "growth", "enterprise")}
    assert q["starter"].currency == "NGN"
    assert (q["starter"].monthly_local, q["growth"].monthly_local, q["enterprise"].monthly_local) == (
        30_000,
        120_000,
        480_000,
    )
    assert q["starter"].monthly_display == "₦30,000"
    assert q["starter"].yearly_local == 300_000


def test_local_prices_are_rounded_to_tidy_figures():
    q = pricing.quote("starter", "ZA")  # $29 x 18.5 = 536.5
    assert q.monthly_local == 540
    assert pricing.quote("starter", "US").monthly_display == "$49"


def test_quote_rejects_unknown_plan():
    with pytest.raises(KeyError):
        pricing.quote("platinum", "GB")


def test_landing_page_shows_the_three_plans_for_the_visitor(client):
    html = client.get("/?country=NG").text
    for name in ("Starter", "Growth", "Enterprise"):
        assert name in html
    assert "₦30,000" in html
    assert "$399" not in html and "$40 " not in html


def test_landing_page_full_price_for_band_a(client):
    html = client.get("/?country=GB").text
    assert "$49" in html and "$199" in html and "$799" in html


def test_billing_page_shows_the_plans(client, login_as, make_user):
    login_as(client, make_user("owner"))
    html = client.get("/billing").text
    assert "Starter" in html and "Growth" in html and "Enterprise" in html
    assert "$399" not in html
