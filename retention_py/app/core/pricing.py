"""SafeData's price list, approved 2026-12-14 (launch programme decision D9).

Three plans, the same features in each, sized by companies, users and records. A country pays
a share of the full price by its World Bank income group: band A (high income) 100%, B (upper
middle) 60%, C (lower middle) 40%, D (low income) 25%. A country not listed pays full price.
Yearly costs ten times the monthly price. Band prices are whole US dollars; the local figure
beside them is approximate, from the reference rates in app.helpers.CURRENCY_DATA, and is
fixed when the plans are created in the payment provider.

The band lists follow the World Bank classification for fiscal year 2026 and are reviewed
each July, when the World Bank publishes the new one."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from app.helpers import COUNTRY_TO_CURRENCY, CURRENCY_DATA


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    monthly_usd: int
    companies: int | None
    users: int | None
    records: int | None
    summary: str
    custom: bool = False
    price_from: bool = False


PLANS: tuple[Plan, ...] = (
    Plan("starter", "Starter", 49, 1, 5, 10_000, "One company and a small team."),
    Plan("growth", "Growth", 199, 5, 25, 250_000, "Several companies or a larger register."),
    Plan(
        "enterprise",
        "Enterprise",
        799,
        None,
        None,
        None,
        "Groups with many companies and countries; limits agreed with you.",
        custom=True,
        price_from=True,
    ),
)
_BY_KEY = {p.key: p for p in PLANS}

YEARLY_MONTHS = 10
BAND_SHARE = {"A": Decimal("1"), "B": Decimal("0.6"), "C": Decimal("0.4"), "D": Decimal("0.25")}

_UPPER_MIDDLE = """
AL AR AM AZ BY BZ BA BW BR CN CO CU DM DO EC SV GQ FJ GA GE GD GT ID IR IQ JM KZ XK LY MY MV MH MU
MX MD ME NA MK PY PE LC VC RS ZA SR TH TO TR TM TV UA DZ
"""
_LOWER_MIDDLE = """
AO BD BJ BT BO CV KH CM KM CG CI DJ EG SZ GH GN HT HN IN JO KE KI KG LA LB LS MR FM MN MA MM NP NI
NG PK PG PH WS ST SN SB LK TJ TZ TL TN UZ VU VN PS ZM ZW
"""
_LOW = """
AF BF BI CF TD CD ER ET GM GW KP LR MG MW ML MZ NE RW SL SO SS SD SY TG UG YE
"""
COUNTRY_BAND = {
    **{c: "B" for c in _UPPER_MIDDLE.split()},
    **{c: "C" for c in _LOWER_MIDDLE.split()},
    **{c: "D" for c in _LOW.split()},
}


def band_for(country: str | None) -> str:
    return COUNTRY_BAND.get((country or "").strip().upper(), "A")


def _whole(x: Decimal) -> int:
    return int(x.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _tidy(amount: float) -> int:
    """Two significant figures from 100 up (536.5 -> 540, 29,400 -> 29,000); whole units below."""
    n = Decimal(str(amount))
    if n < 100:
        return _whole(n)
    step = Decimal(10) ** (len(str(_whole(n))) - 2)
    return _whole(n / step) * int(step)


@dataclass(frozen=True)
class Quote:
    plan: Plan
    country: str
    band: str
    monthly_usd: int
    yearly_usd: int
    currency: str
    symbol: str
    monthly_local: int
    yearly_local: int

    @property
    def is_usd(self) -> bool:
        return self.currency == "USD"

    @property
    def monthly_display(self) -> str:
        return f"{self.symbol}{self.monthly_local:,}"

    @property
    def yearly_display(self) -> str:
        return f"{self.symbol}{self.yearly_local:,}"


def quote(plan_key: str, country: str | None) -> Quote:
    plan = _BY_KEY[plan_key]
    code = (country or "").strip().upper() or "US"
    band = band_for(code)
    monthly = _whole(Decimal(plan.monthly_usd) * BAND_SHARE[band])
    yearly = monthly * YEARLY_MONTHS
    cur = CURRENCY_DATA.get(COUNTRY_TO_CURRENCY.get(code, "USD"), CURRENCY_DATA["USD"])
    rate = cur["rate"]
    return Quote(
        plan, code, band, monthly, yearly, cur["code"], cur["symbol"], _tidy(monthly * rate), _tidy(yearly * rate)
    )


def quotes(country: str | None) -> list[Quote]:
    return [quote(p.key, country) for p in PLANS]
