"""Whether one funding payment is worth more than the trade that collects it.

Exchanges pay funding to whoever holds a position at one moment, on the hour. So
a few minutes can earn a whole payment: sell short where longs are about to pay,
buy where shorts are, and close both straight after. But opening and closing on
two exchanges costs far more than most payments bring (25% a year is 0.3 bps an
hour), so a payment is judged by what it leaves after that, never by its rate.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import permutations

from core.asset_summary import Quote
from core.execution_fees import funding_spread

# Phoenix's funding builds up between payments and QFEX does not say, so a few
# minutes there may earn only a few minutes' worth. What either would pay is not
# counted on, though what it would charge is.
UNSURE = frozenset({"phoenix", "qfex"})


@dataclass(frozen=True, slots=True)
class Payment:
    """Selling an asset short on one exchange and buying it on another, held
    only over one funding payment."""

    short: str               # venue
    long: str
    pays_bps: float          # what the two receive between them
    cost_bps: float          # to open and close both, taker fees included
    dividend_bps: float = 0.0       # what a dividend accounts for: it is paid through funding, and the price falls by it

    @property
    def left_bps(self) -> float:
        return self.pays_bps - self.cost_bps - self.dividend_bps


def _received_bps(venue: str, rate: float, short: bool) -> float:
    """What a payment brings one position, in bps of it: minus when it pays. Some
    exchanges keep a share, from whichever side is paid or paying."""
    received = rate if short else -rate
    if received > 0 and venue in UNSURE:
        return 0.0
    return (received - abs(received) * float(funding_spread(venue))) * 10_000


def _pairs(rates: Mapping[str, float]) -> list[tuple[str, str, float]]:
    return [(short, long, _received_bps(short, rates[short], True) + _received_bps(long, rates[long], False))
            for short, long in permutations(rates, 2)]


def most_paid_bps(rates: Mapping[str, float]) -> float:
    """The most any two of the venues would pay, before costs. `rates`: venue ->
    the fraction its longs pay its shorts at this payment, 0 if it makes none."""
    return max((pays for *_, pays in _pairs(rates)), default=0.0)


def best_payment(rates: Mapping[str, float], prices: Mapping[str, Quote]) -> Payment | None:
    """The two venues that leave most after costs, or lose least; None without
    two that have both a rate and a price."""
    traded = {venue: rate for venue, rate in rates.items() if venue in prices}
    return max((Payment(short, long, pays, prices[short].round_trip_bps + prices[long].round_trip_bps)
                for short, long, pays in _pairs(traded)), key=lambda payment: payment.left_bps, default=None)
