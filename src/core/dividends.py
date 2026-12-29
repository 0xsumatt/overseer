"""When stocks pay dividends, as their gaps and funding are then no profit.

A perp falls with its stock when a dividend is paid, and the exchanges make up for
it through funding, charged to whoever is short. Some charge it in one go as the
ex-date begins; on the others it seeps out over the days before. So ahead of a
dividend the exchanges price a stock far apart and pay its longs a great deal, and
both are only the dividend about to change hands. EWY was 5% dearer on Binance than
on Hyperliquid on 14 December 2026; Binance then charged everyone short there 11.6%.

Dates come from Backpack's calendar (scheduler/dividends.py) and, for what it lacks,
from symbols.toml. The calendar can be relied on for companies but misses half of
funds' dividends (README, Dividends), so for the rest a dividend is also guessed from
what longs have been paid.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from core.symbols import SymbolRegistry

# Prices part five days before the ex-date and meet again as it begins. But a gap is
# measured against the past day's prices (core/price_gaps.py), so they seem to part
# the other way for half a day after: the ex-date itself counts too.
AHEAD = timedelta(days=5)
PAID_BPS = 40                            # to longs, by one exchange within a day: a dividend, at a guess
REMEMBERED = timedelta(days=3)           # funding can go quiet again before the dividend
RELIED_ON = timedelta(days=3)            # a calendar not read for longer may have missed one
_DAY = timedelta(days=1)
PAYMENTS_FOR = REMEMBERED + _DAY         # how far back payments, and the dates that explain them, are needed
WARNING = "Check for a dividend first: whoever is short pays it."


def is_stock(registry: SymbolRegistry, asset: str) -> bool:
    """Whether dividends move the asset: a company or a fund. Indices pay none, and
    the exchanges agreed on theirs while funds tracking them paid."""
    return registry.metadata(asset).asset_class == "equity"


def stock_symbols(registry: SymbolRegistry, assets: Iterable[str]) -> list[str]:
    """Every exchange's symbol for the stocks among `assets`."""
    return [symbol for asset in assets if is_stock(registry, asset) for symbol in registry.listings(asset).values()]


@dataclass(frozen=True, slots=True)
class Dividend:
    """One with a date, or without one a guess from what longs were paid."""

    ex_date: date | None = None
    per_share: float | None = None       # in dollars; None where not known
    paid_bps: float | None = None        # a guess's reason: the most longs got within a day

    def bps(self, price: float) -> float:
        """How much of a gap or a payment it accounts for: all of it, however large,
        while its size is not known."""
        return math.inf if self.per_share is None else self.per_share / price * 10_000


def _around(ex_date: date, day: date) -> bool:
    return ex_date - AHEAD <= day <= ex_date


def _most_in_a_day(payments: list[tuple[datetime, float]], since: datetime) -> float:
    """The most one market's payments came to over any day ending after `since`."""
    payments.sort()
    most = total = 0.0
    first = 0
    for ts, bps in payments:
        total += bps
        while payments[first][0] <= ts - _DAY:
            total -= payments[first][1]
            first += 1
        if ts >= since:
            most = max(most, total)
    return most


class Dividends:
    """What is known of stocks' dividends at one moment.

    `calendar`: the dividend_calendar rows of the stocks asked about, with their
    dividends since PAYMENTS_FOR ago. `payments`: the funding rows of their
    stock_symbols over PAYMENTS_FOR."""

    def __init__(self, registry: SymbolRegistry, now: datetime, calendar: Iterable[Mapping[str, Any]] = (),
                 payments: Iterable[Mapping[str, Any]] = ()) -> None:
        self._registry = registry
        self._today = now.date()
        self._sizes: dict[str, dict[date, float]] = defaultdict(dict)
        self._companies: set[str] = set()        # whose every dividend the calendar has
        for row in calendar:
            stock = row["stock"]
            if row["checked_at"] >= now - RELIED_ON and registry.metadata(stock).group != "etfs":
                self._companies.add(stock)
            if row["ex_date"] is not None:
                self._sizes[stock][row["ex_date"]] = float(row["per_share"])
        self._paid = self._most_paid(payments, now)

    def _dates(self, asset: str) -> list[date]:
        return sorted({*self._sizes.get(asset, ()), *self._registry.metadata(asset).ex_dates})

    def _most_paid(self, payments: Iterable[Mapping[str, Any]], now: datetime) -> dict[str, float]:
        """Asset -> the most one exchange has paid its longs within a day, in bps,
        for no reason we know of."""
        markets: dict[tuple[str, str, str], list[tuple[datetime, float]]] = defaultdict(list)
        for row in payments:
            asset = self._registry.asset_for(row["symbol"])
            if asset is None or not self.unsure(asset):
                continue
            if not any(_around(ex_date, row["ts"].date()) for ex_date in self._dates(asset)):
                # A rate below zero is paid by those short to those long.
                markets[asset, row["exchange"], row["symbol"]].append((row["ts"], -float(row["rate"]) * 10_000))
        most: dict[str, float] = defaultdict(float)
        for (asset, _exchange, _symbol), rows in markets.items():
            most[asset] = max(most[asset], _most_in_a_day(rows, now - REMEMBERED))
        return most

    def current(self, asset: str) -> Dividend | None:
        """What its prices and funding reflect today, if anything: every dividend
        close enough to, as one."""
        near = [ex_date for ex_date in self._dates(asset) if _around(ex_date, self._today)]
        if near:
            sizes = [self._sizes[asset].get(ex_date) for ex_date in near]
            return Dividend(near[0], None if None in sizes else sum(sizes))
        paid = self._paid.get(asset, 0.0)
        return Dividend(paid_bps=paid) if paid >= PAID_BPS else None

    def next(self, asset: str) -> Dividend | None:
        """The next with a date, however far off."""
        ex_date = next((ex_date for ex_date in self._dates(asset) if ex_date >= self._today), None)
        return Dividend(ex_date, self._sizes[asset].get(ex_date)) if ex_date else None

    def unsure(self, asset: str) -> bool:
        """Whether it could pay one that nothing here would know of beforehand."""
        return is_stock(self._registry, asset) and asset not in self._companies
