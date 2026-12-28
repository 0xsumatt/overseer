"""What the asset pages say about one asset on each exchange: what it costs to
get in and out, whose price is better, and what funding has cost.

Costs and prices come from the five-minute captures behind the cheapest-venue
history (core/execution_history.py), which are stored before fees. The taker fee
a new account pays is added here, so a changed schedule never rewrites them.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import Any

from core.execution_fees import funding_spread, market_taker_bps, selected_discounts, selected_tiers
from core.execution_history import HISTORY_NOTIONALS

_BASE_TIERS = selected_tiers({})
_NO_DISCOUNTS = selected_discounts({})

# The order whose fills give each exchange's price, in USD.
QUOTE_SIZE = int(HISTORY_NOTIONALS[0])
# An exchange that filled a size in a smaller share of the captures has no
# typical cost for it: the median would describe only its better moments.
MIN_FILLED_SHARE = 0.5
# How far past the hour an exchange may stamp a settlement.
_SETTLED_LATE = timedelta(minutes=5)


def base_taker_bps(venue: str, asset_class: str, fee_factor: float | None) -> float | None:
    """The taker fee a new account pays on one market, or None where it needs
    the market's own factor (HIP-3) and that was not captured."""
    factor = None if fee_factor is None else Decimal(str(fee_factor))
    rate = market_taker_bps(venue, _BASE_TIERS[venue], asset_class, factor, _NO_DISCOUNTS)
    return None if rate is None else float(rate)


@dataclass(frozen=True, slots=True)
class RoundTrip:
    """What opening and closing one position at market usually costs, both
    taker fees included; or, in `problem`, why there is no such figure."""

    fee_bps: float | None
    usd: float | None = None
    bps: float | None = None
    problem: str | None = None


def round_trip(row: Mapping[str, Any], asset_class: str) -> RoundTrip:
    """One row of ReadStorage.usual_costs with its fees added."""
    fee = base_taker_bps(row["venue"], asset_class, row["fee_factor"])
    if row["spread_bps"] is None or row["filled"] < row["captures"] * MIN_FILLED_SHARE:
        return RoundTrip(fee, problem=row["problem"] or "unavailable")
    if fee is None:
        return RoundTrip(fee, problem="fee_unknown")
    bps = row["spread_bps"] + 2 * fee
    return RoundTrip(fee, usd=bps / 10_000 * row["notional_usd"], bps=bps)


@dataclass(frozen=True, slots=True)
class Quote:
    """One exchange's price in one capture, in USD."""

    mid: float               # halfway between what the order bought and sold at
    gap_bps: float | None    # from the middle exchange's price: plus is dearer
    buy: float | None        # what the order bought at, its taker fee included
    sell: float | None

    @property
    def round_trip_bps(self) -> float:
        """What opening and closing at these prices costs, where fees are known."""
        return (self.buy - self.sell) / self.mid * 10_000


def newest_capture(rows: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """One asset's latest fills among several captures' (ReadStorage.recent_fills)."""
    rows = list(rows)
    newest = max((row["ts"] for row in rows), default=None)
    return [row for row in rows if row["ts"] == newest]


def quotes(rows: Iterable[Mapping[str, Any]], asset_class: str) -> dict[str, Quote]:
    """Venue -> its price, from one capture's fills, for the exchanges that
    filled both sides."""
    legs: dict[str, dict[str, Mapping[str, Any]]] = defaultdict(dict)
    for row in rows:
        if row["status"] == "ok":
            legs[row["venue"]][row["side"]] = row
    mids = {venue: (pair["buy"]["average_price_usd"] + pair["sell"]["average_price_usd"]) / 2
            for venue, pair in legs.items() if len(pair) == 2}
    middle = median(mids.values()) if len(mids) >= 2 else None
    priced = {}
    for venue, mid in mids.items():
        bought, sold = legs[venue]["buy"], legs[venue]["sell"]
        fee = base_taker_bps(venue, asset_class, bought["fee_factor"])
        priced[venue] = Quote(
            mid=mid,
            gap_bps=None if middle is None else (mid / middle - 1) * 10_000,
            buy=None if fee is None else bought["average_price_usd"] * (1 + fee / 10_000),
            sell=None if fee is None else sold["average_price_usd"] * (1 - fee / 10_000),
        )
    return priced


def funding_paid(rates: Iterable[Mapping[str, Any]], venue: str, windows_days: Iterable[int],
                 now: datetime) -> dict[int, float | None]:
    """Days -> what a long paid over that many days up to `now`, as a fraction
    of its position: minus when longs were paid. None for a window that starts
    before the market's first settlement here. `rates` is one market's
    settlements; an exchange that keeps a share of each payment takes it from
    whichever side is paid or paying."""
    settled = sorted((rate["ts"], float(rate["rate"]), rate["interval_hours"]) for rate in rates)
    kept = float(funding_spread(venue))
    paid: dict[int, float | None] = {}
    for days in windows_days:
        start = now - timedelta(days=days)
        # A full window's first settlement can come one interval into it.
        if not settled or settled[0][0] > start + timedelta(hours=settled[0][2]) + _SETTLED_LATE:
            paid[days] = None
        else:
            paid[days] = sum(rate + abs(rate) * kept for ts, rate, _ in settled if ts > start)
    return paid
