"""Stocks that look to be paying a dividend, whose gaps and funding are no profit.

A perp falls with its stock when a dividend is paid, and the exchanges make up for
it through funding, charged to whoever is short: some in one go, some over the hours
before. So ahead of a dividend the exchanges price a stock far apart and pay its
longs a great deal, and both are only the dividend about to change hands. EWY was
5% dearer on Binance than on Hyperliquid on 14 December 2026; Binance then charged
everyone short there 11.6%.

No exchange publishes the dates for programs to read, so this goes by what longs
have been paid. Tried on the 30 days to 28 December 2026, it marked the three stocks
with a large dividend, and two of the other 18 by mistake (MSTR and NET, for three
or four days). It can be hours late, which is why any stock carries a warning.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from core.symbols import SymbolRegistry

PAID_BPS = 40                            # to longs, by one exchange within a day
REMEMBERED = timedelta(days=3)           # funding can go quiet again before the dividend
_DAY = timedelta(days=1)
PAYMENTS_FOR = REMEMBERED + _DAY         # how far back the payments are needed
WARNING = "Check for a dividend first: whoever is short pays it."


def is_stock(registry: SymbolRegistry, asset: str) -> bool:
    """Whether dividends move the asset: a stock, a fund or an index of them."""
    return registry.metadata(asset).asset_class in ("equity", "index")


def stock_symbols(registry: SymbolRegistry, assets: Iterable[str]) -> list[str]:
    """Every exchange's symbol for the stocks among `assets`."""
    return [symbol for asset in assets if is_stock(registry, asset) for symbol in registry.listings(asset).values()]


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


def likely_dividends(registry: SymbolRegistry, payments: Iterable[Mapping[str, Any]], now: datetime) -> dict[str, float]:
    """Asset -> the most one exchange has paid its longs within a day, in bps, for
    the stocks that look to be paying a dividend. `payments` are the funding rows of
    stock_symbols over PAYMENTS_FOR."""
    markets: dict[tuple[str, str], list[tuple[datetime, float]]] = defaultdict(list)
    for row in payments:
        # A rate below zero is paid by those short to those long.
        markets[row["exchange"], row["symbol"]].append((row["ts"], -float(row["rate"]) * 10_000))
    paid: dict[str, float] = defaultdict(float)
    for (_exchange, symbol), rows in markets.items():
        asset = registry.asset_for(symbol)
        if asset is not None:
            paid[asset] = max(paid[asset], _most_in_a_day(rows, now - REMEMBERED))
    return {asset: bps for asset, bps in paid.items() if bps >= PAID_BPS}
