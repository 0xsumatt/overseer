from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from core.enums import Exchange, MarketType, Timeframe
from core.models import OHLCV
from data_collection.exchanges.binance import BinanceFuturesScraper
from data_collection.exchanges.extended import ExtendedScraper
from data_collection.exchanges.risex import RiseScraper
from fakes import FakeHTTP


async def test_candle_polls_ask_only_for_the_bars_since_the_last_stored_one() -> None:
    now = datetime.now(timezone.utc)
    extended_http = FakeHTTP({"/candles/": {"status": "OK", "data": []}})
    binance_http = FakeHTTP({"/klines": []})
    extended = ExtendedScraper(extended_http)
    binance = BinanceFuturesScraper(binance_http)

    for since in (now - timedelta(seconds=90), now - timedelta(days=3)):
        await extended.fetch_ohlcv("BTC-USD", Timeframe.M1, since)
        await binance.fetch_ohlcv("BTC/USDT", Timeframe.M1, since)

    # 90 s behind: the stored bar, the current one and a spare. Binance charges
    # futures klines by the limit asked for: 1 under 100 bars, 5 for 1,000.
    assert [sent["limit"] for _, sent in extended_http.calls] == ["3", "1000"]
    assert [sent["limit"] for _, sent in binance_http.calls] == ["3", "1000"] and binance_http.weights == [1, 5]


async def test_risex_is_never_asked_for_less_than_one_bar() -> None:
    # It answers 400 to a shorter range, as when two polls land in one minute.
    http = FakeHTTP({"": {"data": {"markets": [{"market_id": "1", "config": {"name": "BTC/USDC"}}], "data": []}}})
    rise = RiseScraper(http)
    now = datetime.now(timezone.utc)

    for since in (now, now - timedelta(minutes=10)):
        await rise.fetch_ohlcv("BTC/USDC", Timeframe.M1, since)

    short, long = [(int(sent["to"]) - int(sent["from"])) / 1e9 for _, sent in http.calls if sent]
    assert short == 60
    assert long == pytest.approx(600, abs=5)


async def test_refetched_bars_are_rewritten_only_when_revised(database, storage) -> None:
    # The columns 001 creates, as a plain table: hypertables need TimescaleDB.
    await database.execute(
        """
        CREATE TABLE ohlcv (
            exchange text NOT NULL, market_type text NOT NULL, symbol text NOT NULL,
            interval text NOT NULL, ts timestamptz NOT NULL, open numeric NOT NULL,
            high numeric NOT NULL, low numeric NOT NULL, close numeric NOT NULL,
            volume numeric NOT NULL,
            PRIMARY KEY (exchange, market_type, symbol, interval, ts))
        """
    )
    bar = OHLCV(Exchange.BINANCE, MarketType.PERP, "BTC/USDT", Timeframe.M1,
                datetime(2026, 1, 1, tzinfo=timezone.utc), Decimal("100"),
                Decimal("101"), Decimal("99"), Decimal("100.5"), Decimal("7"))

    assert await storage.write_ohlcv([bar]) == 1
    version = await database.fetchval("SELECT xmin::text FROM ohlcv")
    # The same bar again (every poll re-reads the latest stored one).
    assert await storage.write_ohlcv([bar]) == 0
    assert await database.fetchval("SELECT xmin::text FROM ohlcv") == version
    # A revised bar is still corrected, and is not counted as new.
    assert await storage.write_ohlcv([replace(bar, close=Decimal("100.7"), volume=Decimal("9"))]) == 0
    assert tuple(await database.fetchrow("SELECT close, volume FROM ohlcv")) == (
        Decimal("100.7"), Decimal("9"),
    )
