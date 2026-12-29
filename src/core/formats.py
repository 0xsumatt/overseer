"""Display formats for figures the server writes, into a page or an alert: the same
rules as Fmt (web/static/js/format.js), so a value reads alike whoever printed it."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime

MINUS = "\u2212"
DASH = "\u2014"

_TIERS = ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K"), (1.0, ""))


def _signed(negative: bool, text: str, sign: bool) -> str:
    """The sign for a formatted magnitude: none when it reads as zero."""
    if not any(digit in text for digit in "123456789"):
        return text
    return f"{MINUS}{text}" if negative else f"+{text}" if sign else text


def number(value: float | None, digits: int = 2, sign: bool = False) -> str:
    return DASH if value is None else _signed(value < 0, f"{abs(value):,.{digits}f}", sign)


def percent(value: float | None, digits: int = 2, sign: bool = False) -> str:
    return DASH if value is None else f"{number(value, digits, sign)}%"


def bps(value: float | None, digits: int = 1, sign: bool = False) -> str:
    return DASH if value is None else f"{number(value, digits, sign)} bps"


def usd(value: float | None, digits: int = 2) -> str:
    return DASH if value is None else _signed(value < 0, f"${abs(value):,.{digits}f}", False)


def usd_cost(value: float | None) -> str:
    """A cost in dollars: cents until they stop mattering, $1.14 then $118."""
    return usd(value, 2 if value is None or abs(value) < 99.995 else 0)


def _compact(magnitude: float) -> str:
    if magnitude == 0:
        return "0"
    tier = next(index for index, (size, _) in enumerate(_TIERS) if magnitude >= size or size == 1)
    scaled = magnitude / _TIERS[tier][0]
    text = f"{scaled:,.{0 if scaled >= 100 else 1 if scaled >= 10 else 2}f}"
    # 999,950 rounds to "1,000K": step up to "1.00M" instead.
    if tier > 0 and float(text.replace(",", "")) >= 1000:
        size, suffix = _TIERS[tier - 1]
        return f"{magnitude / size:,.2f}{suffix}"
    return f"{text}{_TIERS[tier][1]}"


def usd_compact(value: float | None) -> str:
    """Three significant figures: $35.7B, $184M, $410K."""
    return DASH if value is None else _signed(value < 0, f"${_compact(abs(value))}", False)


def usd_size(value: float) -> str:
    """A round trade size: $100K, $2.5M."""
    return f"${value / 1e6:g}M" if value >= 1e6 else f"${value / 1e3:g}K"


def usd_price(value: float | None) -> str:
    """One price, as priceText in static/js/venues.js shows it: one decimal
    from $1,000, two from $10, three from $1, four significant digits below."""
    if value is None:
        return DASH
    magnitude = abs(value)
    if magnitude >= 1 or magnitude == 0:
        digits = 1 if magnitude >= 1000 else 2 if magnitude >= 10 else 3
    else:
        digits = min(10, 3 - math.floor(math.log10(magnitude)))
    return usd(value, digits)


def utc_minute(value: datetime) -> str:
    """15:19 UTC."""
    return f"{value.astimezone(UTC):%H:%M} UTC"


def day(value: date, year: bool = False) -> str:
    """13 Jan, or 13 Jan 2027."""
    return f"{value.day} {value:%b %Y}" if year else f"{value.day} {value:%b}"


FILTERS = {"number": number, "percent": percent, "bps": bps, "usd": usd, "usd_cost": usd_cost, "usd_compact": usd_compact,
           "usd_size": usd_size, "usd_price": usd_price, "utc_minute": utc_minute, "day": day}
