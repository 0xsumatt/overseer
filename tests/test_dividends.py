from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from core.dividends import PAYMENTS_FOR, likely_dividends, stock_symbols
from core.symbols import read_symbols

NOW = datetime(2026, 12, 28, 12, 1, tzinfo=timezone.utc)
REGISTRY = read_symbols("symbols.toml").registry


def _paid(asset: str, venue: str, *payments: tuple[float, float]) -> list[dict]:
    """Funding rows from (hours ago, bps its longs were paid)."""
    exchange = "hyperliquid" if venue.startswith("hyperliquid") else venue.removesuffix("_perp")
    return [{"exchange": exchange, "symbol": REGISTRY.listings(asset)[venue], "ts": NOW - timedelta(hours=ago),
             "rate": Decimal(str(-bps)) / 10_000} for ago, bps in payments]


def _hourly(bps: float, hours: int = 24, until: float = 0) -> list[tuple[float, float]]:
    return [(until + hour, bps) for hour in range(hours)]


@pytest.mark.parametrize(("paid", "marked"), [
    # One big payment, or a day of small ones.
    (_paid("KORU", "bybit_perp", (4, 60)), 60),
    (_paid("EWY", "hyperliquid_xyz", *_hourly(1.7)), 40.8),
    (_paid("EWY", "hyperliquid_xyz", *_hourly(1.6)), None),
    # As much over more than a day is only steep funding, and so is as much between two exchanges.
    (_paid("MSTR", "lighter", (30, 25), (5, 25)), None),
    (_paid("MSTR", "lighter", (28, 25), (5, 25)), 50),
    (_paid("MSTR", "binance_perp", (5, 25)) + _paid("MSTR", "bybit_perp", (5, 25)), None),
    # A dividend is paid by those short, so being paid for that is something else.
    (_paid("KORU", "bybit_perp", (4, -90)), None),
    # It can go quiet for days before the dividend, but not for ever.
    (_paid("SAMSUNG", "bybit_perp", (71, 45), (47, 0), (23, 0)), 45),
    (_paid("SAMSUNG", "bybit_perp", (73, 45), (47, 0), (23, 0)), None),
    # Indexes fall with their stocks; coins and gold pay no dividend.
    (_paid("SP500", "hyperliquid_xyz", (4, 60)), 60),
    (_paid("BTC", "bybit_perp", (4, 60)), None),
    (_paid("XAU", "bybit_perp", (4, 60)), None),
])
def test_a_stock_is_marked_when_one_exchange_has_paid_its_longs_a_lot_within_a_day(paid, marked) -> None:
    asset = REGISTRY.asset_for(paid[0]["symbol"])
    asked_for = set(stock_symbols(REGISTRY, [asset]))
    found = likely_dividends(REGISTRY, [row for row in paid if row["symbol"] in asked_for
                                        and row["ts"] >= NOW - PAYMENTS_FOR], NOW)
    assert found == ({} if marked is None else {asset: pytest.approx(marked)})
