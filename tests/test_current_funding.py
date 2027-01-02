from __future__ import annotations

import base64
import json
import zlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from data_collection.exchanges.binance import BinanceFuturesScraper
from data_collection.exchanges.bullet import BulletScraper
from data_collection.exchanges.bulk import BulkScraper
from data_collection.exchanges.bybit import BybitPerpScraper
from data_collection.exchanges.extended import ExtendedScraper
from data_collection.exchanges.hyperliquid import HyperliquidScraper, HyperliquidXyzScraper
from data_collection.exchanges.lighter import LighterScraper
from data_collection.exchanges.risex import RiseScraper
from core.enums import Timeframe
from data_collection.base import Capability
from fakes import FakeHTTP


def assert_current(
    row: Any, *, rate: str, index: str, hours: int, has_next: bool = True
) -> None:
    assert row.current_funding_rate == Decimal(rate)
    assert row.index_price == Decimal(index)
    assert row.funding_interval_hours == hours
    assert (row.next_funding_at is not None) is has_next


async def test_centralized_and_compatible_tickers_publish_current_funding() -> None:
    binance = BinanceFuturesScraper(
        FakeHTTP(
            {
                "/openInterest": {"openInterest": "10"},
                "/ticker/24hr": {"quoteVolume": "1000"},
                "/premiumIndex": {
                    "markPrice": "100.5",
                    "indexPrice": "100.0",
                    "lastFundingRate": "0.0002",
                    "nextFundingTime": 1_700_000_000_000,
                },
                "/fundingInfo": [
                    {"symbol": "BTCUSDT", "fundingIntervalHours": 4}
                ],
            }
        )
    )
    [row] = await binance.fetch_liquidity(["BTC/USDT"])
    assert_current(row, rate="0.0002", index="100.0", hours=4)

    bybit = BybitPerpScraper(
        FakeHTTP(
            {
                "/v5/market/tickers": {
                    "retCode": 0,
                    "result": {
                        "list": [
                            {
                                "symbol": "BTCUSDT",
                                "openInterest": "10",
                                "turnover24h": "1000",
                                "markPrice": "100.5",
                                "indexPrice": "100.0",
                                "fundingRate": "-0.0003",
                                "fundingIntervalHour": "8",
                                "nextFundingTime": "1700000000000",
                            }
                        ]
                    },
                }
            }
        )
    )
    [row] = await bybit.fetch_liquidity(["BTC/USDT"])
    assert_current(row, rate="-0.0003", index="100.0", hours=8)

    bullet = BulletScraper(
        FakeHTTP(
            {
                "/openInterest": [{"symbol": "BTC-USD", "openInterest": "10"}],
                "/ticker/24hr": [{"symbol": "BTC-USD", "quoteVolume": "1000"}],
                "/premiumIndex": [
                    {
                        "symbol": "BTC-USD",
                        "markPrice": "100.5",
                        "indexPrice": "100.0",
                        "lastFundingRate": "0.0009",
                        "estimatedFundingRate": "0.0004",
                        "nextFundingTime": 1_700_000_000_000,
                    }
                ],
                "/fundingInfo": [
                    {"symbol": "BTC-USD", "fundingIntervalHours": 1}
                ],
            }
        )
    )
    [row] = await bullet.fetch_liquidity(["BTC-USD"])
    # Quoted per 8 hours; each hourly settlement charges an eighth.
    assert_current(row, rate="0.00005", index="100.0", hours=1)


async def test_hyperliquid_context_preserves_funding_inputs() -> None:
    scraper = HyperliquidScraper(
        FakeHTTP(
            {
                "/info": [
                    {"universe": [{"name": "BTC"}]},
                    [
                        {
                            "openInterest": "10",
                            "dayNtlVlm": "1000",
                            "markPx": "100.5",
                            "oraclePx": "100.0",
                            "funding": "0.0002",
                            "premium": "0.00015",
                        }
                    ],
                ]
            }
        )
    )
    [row] = await scraper.fetch_liquidity(["BTC"])
    assert_current(row, rate="0.0002", index="100.0", hours=1)
    assert row.funding_premium == Decimal("0.00015")


async def test_hyperliquid_hip3_uses_deployer_context() -> None:
    http = FakeHTTP({"metaAndAssetCtxs": [{"universe": [{"name": "xyz:GOLD"}]}, [{
        "openInterest": "10", "dayNtlVlm": "20", "markPx": "100.5", "oraclePx": "100.0",
        "funding": "0.0002", "premium": "0.00015",
    }]]})
    deployer = HyperliquidXyzScraper(http)
    [row] = await deployer.fetch_liquidity(["xyz:GOLD"])

    assert row.symbol == "xyz:GOLD"
    assert [sent for _, sent in http.calls] == [{"type": "metaAndAssetCtxs", "dex": "xyz"}]
    # Its volume is counted with Hyperliquid's.
    assert Capability.VENUE_VOLUME not in deployer.capabilities


async def test_hyperliquids_volume_is_every_dex_in_one_message(monkeypatch) -> None:
    dexes = [["", [{"dayNtlVlm": "70"}, {"dayNtlVlm": "30"}]], ["xyz", [{"dayNtlVlm": "20"}]], ["io", [{"dayNtlVlm": "30"}]]]

    async def read_socket(url, frames, take, timeout) -> None:
        assert not take({"channel": "subscriptionResponse", "data": json.loads(frames[0])})
        packed = zlib.compress(json.dumps(dexes).encode(), wbits=-15)
        assert take({"channel": "pac", "data": base64.b64encode(packed).decode()})

    monkeypatch.setattr("data_collection.exchanges.hyperliquid.read_socket", read_socket)
    http = FakeHTTP({"spotMetaAndAssetCtxs": [{}, [{"dayNtlVlm": "40"}]]})
    assert await HyperliquidScraper(http).fetch_venue_volume() == {"spot": Decimal("40"), "perp": Decimal("150")}


async def test_hyperliquids_volume_is_unknown_not_zero_when_it_hangs_up(monkeypatch) -> None:
    async def hangs_up(*_, **__) -> None:
        pass

    monkeypatch.setattr("data_collection.exchanges.hyperliquid.read_socket", hangs_up)
    with pytest.raises(RuntimeError):
        await HyperliquidScraper(FakeHTTP({})).fetch_venue_volume()


async def test_dex_market_payloads_publish_current_funding() -> None:
    lighter = LighterScraper(
        FakeHTTP(
            {
                "/orderBookDetails": {
                    "order_book_details": [
                        {
                            "symbol": "BTC",
                            "market_id": 1,
                            "open_interest": "10",
                            "daily_quote_token_volume": "1000",
                            "mark_price": "100.5",
                            "index_price": "100.0",
                        }
                    ],
                    "spot_order_book_details": [],
                },
                "/funding-rates": {
                    "funding_rates": [
                        {
                            "market_id": 1,
                            "exchange": "lighter",
                            "symbol": "BTC",
                            "rate": "0.000096",
                        },
                        {
                            "market_id": 1,
                            "exchange": "binance",
                            "symbol": "BTC",
                            "rate": "0.9",
                        },
                    ]
                },
            }
        )
    )
    [row] = await lighter.fetch_liquidity(["BTC"])
    assert_current(row, rate="0.000012", index="100.0", hours=1)

    extended = ExtendedScraper(
        FakeHTTP(
            {
                "/api/v1/info/markets": {
                    "status": "OK",
                    "data": [
                        {
                            "name": "BTC-USD",
                            "type": "PERPETUAL",
                            "marketStats": {
                                "openInterestBase": "10",
                                "dailyVolume": "1000",
                                "markPrice": "100.5",
                                "indexPrice": "100.0",
                                "fundingRate": "0.0003",
                                "nextFundingRate": 1_700_000_000_000,
                            },
                        }
                    ],
                }
            }
        )
    )
    [row] = await extended.fetch_liquidity(["BTC-USD"])
    assert_current(row, rate="0.0003", index="100.0", hours=1)

    bulk = BulkScraper(
        FakeHTTP(
            {
                "/ticker/BTC-USD": {
                    "openInterest": "10",
                    "quoteVolume": "1000",
                    "markPrice": "100.5",
                    "oraclePrice": "100.0",
                    "fundingRate": "0.0005",
                }
            }
        )
    )
    [row] = await bulk.fetch_liquidity(["BTC-USD"])
    assert_current(row, rate="0.0005", index="100.0", hours=1, has_next=False)


async def test_risex_current_funding_is_the_live_estimate_not_the_last_settlement(monkeypatch) -> None:
    # RISEx's REST current_funding_rate repeats the last settlement.
    rise = RiseScraper(FakeHTTP({"/v1/markets": {"data": {"markets": [{
        "market_id": "1", "config": {"name": "BTC/USDC", "unlocked": True}, "active": True,
        "open_interest": "10", "quote_volume_24h": "1000", "mark_price": "100.5",
        "index_price": "100.0", "current_funding_rate": "-0.0004",
        "funding_interval": str(3_600_000_000_000),
        "next_funding_time": str(1_700_000_000_000_000_000),
    }]}}}))

    async def estimate() -> dict:
        return {"1": {"market_id": "1", "estimated_rate": "0.00002",
                      "next_funding_time": str(1_700_000_000_000_000_000)}}

    monkeypatch.setattr(rise, "_expected_funding", estimate)
    [row] = await rise.fetch_liquidity(["BTC/USDC"])
    assert_current(row, rate="0.00002", index="100.0", hours=1)

    async def no_estimate() -> dict:
        return {}

    monkeypatch.setattr(rise, "_expected_funding", no_estimate)
    [row] = await rise.fetch_liquidity(["BTC/USDC"])
    assert row.current_funding_rate is None

async def test_lighter_settled_funding_converts_percent_to_fraction() -> None:
    scraper = LighterScraper(
        FakeHTTP(
            {
                "/orderBookDetails": {
                    "order_book_details": [
                        {"symbol": "BTC", "market_id": 1}
                    ],
                    "spot_order_book_details": [],
                },
                "/fundings": {
                    "fundings": [
                        {
                            "timestamp": 1_700_000_000,
                            "rate": "0.0008",
                            "direction": "long",
                        },
                        {
                            "timestamp": 1_700_003_600,
                            "rate": "0.0004",
                            "direction": "short",
                        },
                    ]
                },
            }
        )
    )

    rows = await scraper.fetch_funding(
        "BTC", datetime(2023, 1, 1, tzinfo=timezone.utc)
    )

    assert [row.rate for row in rows] == [
        Decimal("0.000008"),
        Decimal("-0.000004"),
    ]
    assert [row.interval_hours for row in rows] == [1, 1]


async def test_each_settled_payment_covers_the_hours_since_the_one_before() -> None:
    # KORU on Binance, 26 December 2026: every eight hours, then hourly while it
    # ran hot, and here back to four and eight. The hourly schedule of the moment
    # must not be read into the payments before it.
    hours_ago = [48, 40, 39, 38, 34, 26, 23]
    paid = [datetime(2026, 12, 28, tzinfo=timezone.utc) - timedelta(hours=ago) for ago in hours_ago]
    covered = [8, 8, 1, 1, 4, 8, 1]     # the first as the second; three hours is no schedule, so today's
    since = datetime(2026, 12, 1, tzinfo=timezone.utc)

    binance = await BinanceFuturesScraper(FakeHTTP({
        "/fundingRate": [{"symbol": "KORUUSDT", "fundingTime": int(at.timestamp() * 1000) + 1, "fundingRate": "-0.002"} for at in paid],
        "/fundingInfo": [{"symbol": "KORUUSDT", "fundingIntervalHours": 1}],
    })).fetch_funding("KORU/USDT", since)
    assert [row.interval_hours for row in binance] == covered

    # Bybit answers newest first.
    bybit = await BybitPerpScraper(FakeHTTP({
        "/v5/market/funding/history": {"retCode": 0, "result": {"list": [
            {"symbol": "KORUUSDT", "fundingRateTimestamp": str(int(at.timestamp() * 1000)), "fundingRate": "-0.002"} for at in reversed(paid)]}},
        "/v5/market/instruments-info": {"retCode": 0, "result": {"list": [{"fundingInterval": 60}]}},
    })).fetch_funding("KORU/USDT", since)
    assert [(row.ts, row.interval_hours) for row in bybit] == list(zip(paid, covered))

    # Bullet quotes each payment per 8 hours and charges an hour's worth of it, even
    # after an hour went missing.
    bullet = await BulletScraper(FakeHTTP({
        "/fundingRate": [{"symbol": "BTC-USD", "fundingTime": int(at.timestamp() * 1_000_000), "fundingRate": "0.000048"} for at in paid],
        "/fundingInfo": [],
    })).fetch_funding("BTC-USD", since)
    assert {(row.rate, row.interval_hours) for row in bullet} == {(Decimal("0.000006"), 1)}


async def test_a_market_moved_to_hourly_funding_is_noticed_by_the_next_round(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr("data_collection.exchanges.binance.time.monotonic", lambda: clock[0])
    schedule = [{"symbol": "KORUUSDT", "fundingIntervalHours": 8}]
    http = FakeHTTP({
        "/openInterest": {"openInterest": "10"}, "/ticker/24hr": {"quoteVolume": "1000"},
        "/premiumIndex": {"markPrice": "6.1", "indexPrice": "6.1", "lastFundingRate": "-0.002", "nextFundingTime": 1_700_000_000_000},
        "/fundingInfo": schedule,
    })
    scraper = BinanceFuturesScraper(http)
    assert [row.funding_interval_hours for row in await scraper.fetch_liquidity(["KORU/USDT", "BTC/USDT"])] == [8, 8]
    schedule[0]["fundingIntervalHours"] = 1
    clock[0] += 300
    assert [row.funding_interval_hours for row in await scraper.fetch_liquidity(["KORU/USDT", "BTC/USDT"])] == [1, 8]
    assert sum("/fundingInfo" in str(call) for call in http.calls) == 2     # once a round, not once a market


async def test_bulk_best_bid_and_ask_come_from_a_one_level_book() -> None:
    scraper = BulkScraper(FakeHTTP({"/l2book": {
        "updateType": "snapshot", "symbol": "BTC-USD", "timestamp": 1798314860800551990,
        "levels": [[{"px": 49436.25, "sz": 0.41122997, "n": 4}], [{"px": 49436.26, "sz": 1.55550758, "n": 11}]]}}))
    top = await scraper.fetch_bbo("BTC-USD")
    assert (top.bid_price, top.bid_size) == (Decimal("49436.25"), Decimal("0.41122997"))
    assert (top.ask_price, top.ask_size) == (Decimal("49436.26"), Decimal("1.55550758"))


async def test_bulk_ohlcv_keeps_one_candle_per_open_time() -> None:
    scraper = BulkScraper(
        FakeHTTP(
            {
                "/klines": [
                    {
                        "t": 1_700_000_000_000,
                        "T": 1_700_000_060_000,
                        "o": "100",
                        "h": "102",
                        "l": "99",
                        "c": "101",
                        "v": "4",
                        "n": 12,
                    },
                    {
                        "t": 1_700_000_000_000,
                        "T": 1_700_000_060_000,
                        "o": "101",
                        "h": "101",
                        "l": "101",
                        "c": "101",
                        "v": "0",
                        "n": 0,
                    },
                ]
            }
        )
    )

    rows = await scraper.fetch_ohlcv(
        "BTC-USD", Timeframe.M1, datetime(2023, 1, 1, tzinfo=timezone.utc)
    )

    assert len(rows) == 1
    assert rows[0].volume == Decimal("4")
    assert rows[0].high == Decimal("102")
