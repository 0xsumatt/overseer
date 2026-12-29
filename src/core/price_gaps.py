"""Which exchanges' prices are out of line with their own normal, and whether
trading the difference would pay.

Exchanges price an asset at steady distances from one another: each has its own
index, quotes in Tether or dollars and charges its own funding. That distance is
no saving, because a position opened at a low price is closed at one. Only
what is beyond an exchange's usual place can be expected to close, so that is
what is measured here (scheduler/price_gaps.py alerts on the same idea). Buying
on one exchange and selling on another opens and closes on both, so both round
trips are taken off.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import permutations
from statistics import median
from typing import Any

from core.asset_summary import MIN_FILLED_SHARE, QUOTE_SIZE, Quote, newest_capture, quotes

# A price that has stayed within this much of itself for this long has stopped:
# its market may be shut or its feed stuck. Dollar rates move Tether prices by
# about this much on their own.
STILL_BPS = 0.1
STILL_FOR = timedelta(minutes=25)
HISTORY = STILL_FOR + timedelta(minutes=10)      # the captures needed to tell
MIN_CAPTURES = 24                                # two hours, before a venue has a usual place


def beyond_usual(prices: Mapping[str, Quote], usual_gaps: Mapping[str, float]) -> dict[str, float]:
    """Venue -> how far its price sits from its usual place, in bps: minus is
    cheaper than usual. Measured from the middle venue, so that one far out of
    line, or missing, does not seem to move the rest."""
    moved = {venue: quote.gap_bps - usual_gaps[venue] for venue, quote in prices.items()
             if quote.gap_bps is not None and quote.buy is not None and venue in usual_gaps}
    middle = median(moved.values()) if moved else 0.0
    return {venue: away - middle for venue, away in moved.items()}


@dataclass(frozen=True, slots=True)
class Pair:
    """Buying an asset on one exchange and selling it on another at once."""

    buy: str                 # venue
    sell: str
    unusual_bps: float       # how much wider than usual the gap between them is
    cost_bps: float          # to open and close on both, taker fees included
    dividend_bps: float = 0.0       # how much of the gap is a dividend about to change hands

    @property
    def left_bps(self) -> float:
        """What the pair makes if the gap goes back to its usual size."""
        return self.unusual_bps - self.cost_bps - self.dividend_bps


def best_pair(prices: Mapping[str, Quote], beyond: Mapping[str, float]) -> Pair | None:
    """The pair with most left after costs, or least lost when nothing is left;
    None without two exchanges to compare."""
    pairs = [Pair(buy, sell, beyond[sell] - beyond[buy], prices[buy].round_trip_bps + prices[sell].round_trip_bps)
             for buy, sell in permutations(beyond, 2)]
    return max(pairs, key=lambda pair: pair.left_bps, default=None)


def stopped(rows: Iterable[Mapping[str, Any]], now: datetime) -> set[str]:
    """The venues whose price has not moved for STILL_FOR, from one asset's
    captures over at least that long (ReadStorage.recent_fills)."""
    seen: dict[tuple[str, str], list[tuple[datetime, float]]] = defaultdict(list)
    for row in rows:
        if row["status"] == "ok":
            seen[row["venue"], row["side"]].append((row["ts"], row["average_price_usd"]))
    moving, still = set(), set()
    for (venue, _side), fills in seen.items():
        prices = [price for _, price in fills]
        long_enough = min(ts for ts, _ in fills) <= now - STILL_FOR
        steady = max(prices) - min(prices) <= min(prices) * STILL_BPS / 10_000
        (still if long_enough and steady else moving).add(venue)
    return still - moving


def usual_gaps(costs: Iterable[Mapping[str, Any]]) -> dict[str, float]:
    """Venue -> how far its price usually sits from the middle one, in bps, from
    one asset's usual_costs rows. A venue that is new, or filled the order in too
    few of its captures, has no usual place."""
    return {row["venue"]: row["gap_bps"] for row in costs
            if row["notional_usd"] == QUOTE_SIZE and row["gap_bps"] is not None
            and row["captures"] >= MIN_CAPTURES and row["filled"] >= row["captures"] * MIN_FILLED_SHARE}


@dataclass(frozen=True, slots=True)
class Gap:
    """One asset in one capture: every venue's price, how far each is from its
    usual place, and the pair most out of line."""

    at: datetime
    prices: dict[str, Quote]
    beyond: dict[str, float]     # as beyond_usual
    stopped: set[str]
    pair: Pair

    def moving_pair(self) -> Pair | None:
        """The best pair among the venues whose price still moves: one that has
        stopped may only be out of line because its market is shut."""
        return best_pair(self.prices, {venue: away for venue, away in self.beyond.items()
                                       if venue not in self.stopped})


def newest_gap(fills: Iterable[Mapping[str, Any]], usual: Mapping[str, float], asset_class: str) -> Gap | None:
    """One asset's newest capture, from its fills over HISTORY; None without two
    venues to compare."""
    fills = list(fills)
    newest = newest_capture(fills)
    prices = quotes(newest, asset_class)
    beyond = beyond_usual(prices, usual)
    pair = best_pair(prices, beyond)
    if pair is None:
        return None
    at = newest[0]["ts"]
    return Gap(at, prices, beyond, stopped(fills, at), pair)
