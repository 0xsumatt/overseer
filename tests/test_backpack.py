from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from typing import Any

import pytest

from core.enums import Timeframe
from core.margin import max_leverage, Position
from core.models import Listing
from data_collection.execution import DepthUnavailable
from data_collection.exchanges.backpack import BackpackScraper
from fakes import FakeHTTP, depth_provider


def market(symbol: str, **changes: Any) -> dict[str, Any]:
    """A market as /markets lists it, with BTC's margin functions."""
    base, quote = symbol.split("_")[:2]
    return {
        "symbol": symbol, "baseSymbol": base, "quoteSymbol": quote, "fundingInterval": 3_600_000,
        "marketType": "PERP" if symbol.endswith("_PERP") else "SPOT", "orderBookState": "Open", "visible": True,
        "imfFunction": {"type": "sqrt", "base": "0.01333333", "factor": "0.00002494"},
        "mmfFunction": {"type": "sqrt", "base": "0.00666667", "factor": "0.00001496"},
        "filters": {"price": {"minImpactMultiplier": "0.99", "maxImpactMultiplier": "1.01"},
                    "quantity": {"maxQuantity": None}},
        **changes,
    }


def utc_text(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%S")


async def test_long_candle_ranges_are_paged_without_gaps_or_repeats():
    def bars(sent):
        start, end = int(sent["startTime"]), int(sent["endTime"])
        assert end - start < 1_995 * 60, "Backpack refuses longer ranges"
        first = -(-start // 60) * 60
        return [{"start": datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                 "open": "1.5", "high": "2", "low": "1", "close": "1.25", "volume": "3"} for at in range(first, end, 60)]

    http = FakeHTTP({"/klines": bars})
    since = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=4_000)
    rows = await BackpackScraper(http).fetch_ohlcv("BTC_USDC_PERP", Timeframe.M1, since)

    assert len(http.calls) == 3
    assert [row.ts for row in rows[:4_000]] == [since + timedelta(minutes=i) for i in range(4_000)]
    assert (rows[0].open, rows[0].close, rows[0].volume) == (D("1.5"), D("1.25"), D("3"))


async def test_funding_still_accruing_is_not_stored_as_settled():
    hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    ends = [hour + timedelta(hours=2), hour, hour - timedelta(hours=1), hour - timedelta(hours=2)]
    history = [{"symbol": "BTC_USDC_PERP", "intervalEndTimestamp": utc_text(end), "fundingRate": f"0.00000{i}"}
               for i, end in enumerate(ends, 1)]
    http = FakeHTTP({
        "/market": market("BTC_USDC_PERP"),
        "/fundingRates": lambda sent: history[int(sent["offset"]):][:int(sent["limit"])],
    })
    rows = await BackpackScraper(http).fetch_funding("BTC_USDC_PERP", hour - timedelta(hours=1))
    assert [(row.ts, row.rate, row.interval_hours) for row in rows] == [
        (hour - timedelta(hours=1), D("0.000003"), 1), (hour, D("0.000002"), 1)]


async def test_liquidity_takes_each_market_from_the_shared_answers():
    http = FakeHTTP({
        "/markets": [market("NVDA.US_USDC_PERP"), market("NEW_USDC_PERP")],
        "/markPrices": [
            {"symbol": "NVDA.US_USDC_PERP", "markPrice": "140.96", "indexPrice": "140.95", "fundingRate": "0",
             "nextFundingTimestamp": 1_798_318_800_000},
            {"symbol": "NEW_USDC_PERP", "markPrice": "2", "indexPrice": "2", "fundingRate": "-0.0000053",
             "nextFundingTimestamp": 1_798_318_800_000}],
        "/openInterest": [{"symbol": "NVDA.US_USDC_PERP", "openInterest": "1385.52"},
                          {"symbol": "NEW_USDC_PERP", "openInterest": "0"}],
        "/tickers": [{"symbol": "NVDA.US_USDC_PERP", "quoteVolume": "165066.5124", "volume": "1171.79"}],
    })
    nvda, untraded = await BackpackScraper(http).fetch_liquidity(["NVDA.US_USDC_PERP", "NEW_USDC_PERP", "GONE_USDC_PERP"])
    assert (nvda.open_interest, nvda.volume_24h, nvda.mark_price, nvda.index_price) == (
        D("1385.52"), D("165066.5124"), D("140.96"), D("140.95"))
    # No funding is a rate of zero, not a missing one.
    assert (nvda.current_funding_rate, nvda.funding_interval_hours) == (0, 1)
    assert nvda.next_funding_at == datetime(2026, 12, 26, 21, tzinfo=timezone.utc)
    assert (untraded.volume_24h, untraded.current_funding_rate) == (0, D("-0.0000053"))


async def test_the_best_bid_is_the_last_one_listed():
    http = FakeHTTP({"/depth": {"bids": [["49000", "5"], ["49249.1", "2"]], "asks": [["49249.2", "1"], ["49500", "4"]],
                                "lastUpdateId": "1", "timestamp": 1_798_316_463_718_204}})
    quote = await BackpackScraper(http).fetch_bbo("BTC_USDC_PERP")
    assert (quote.bid_price, quote.bid_size, quote.ask_price, quote.ask_size) == (
        D("49249.1"), D("2"), D("49249.2"), D("1"))
    assert quote.ts == datetime(2026, 12, 26, 20, 21, 3, 718204, tzinfo=timezone.utc)


async def test_listings_are_open_or_opening_perpetuals_named_by_their_underlying():
    http = FakeHTTP({"/markets": [
        market("BTC_USDC_PERP"), market("NVDA.US_USDC_PERP"), market("SOON_USDC_PERP", orderBookState="PostOnly"),
        market("BTC_USDC"), market("OLD_USDC_PERP", orderBookState="Closed"),
        market("MSFT.US_USDC_PERP", orderBookState="PostOnly", visible=False),
    ]})
    assert await BackpackScraper(http).fetch_markets() == [
        Listing("BTC_USDC_PERP", "BTC"), Listing("NVDA.US_USDC_PERP", "NVDA"), Listing("SOON_USDC_PERP", "SOON")]


async def test_a_book_ends_where_a_market_order_would_stop():
    listed = market("BTC_USDC_PERP")
    http = FakeHTTP({
        "/markets": [listed],
        "/depth": {"bids": [["98", "9"], ["99.1", "2"], ["100", "1"]], "asks": [["100.2", "1"], ["101.2", "2"], ["101.3", "9"]],
                   "lastUpdateId": "1", "timestamp": 1_798_316_463_718_204},
    })
    depth = await depth_provider(http).fetch("backpack", "BTC_USDC_PERP")
    # 1% from the best price is 99 for a sell and 101.202 for a buy.
    assert [level.price for level in depth.bids] == [D("100"), D("99.1")]
    assert [level.price for level in depth.asks] == [D("100.2"), D("101.2")]
    # So a size it cannot fill is unfillable, not merely unseen.
    assert (depth.whole_bids, depth.whole_asks) == (True, True)
    assert depth.venue_at == datetime(2026, 12, 26, 20, 21, 3, 718204, tzinfo=timezone.utc)
    listed["orderBookState"] = "PostOnly"
    with pytest.raises(DepthUnavailable, match="not open"):
        await depth_provider(http).fetch("backpack", "BTC_USDC_PERP")


async def test_margin_follows_the_published_square_root_within_one_percent():
    rules = await depth_provider(FakeHTTP({"/markets": [market("BTC_USDC_PERP")]})).margin("backpack", "BTC_USDC_PERP")

    def position(notional) -> Position:
        return Position(rules, True, D(notional) / 100, D(100))

    # Flat at 75x and 0.67% until size makes the square root the larger.
    assert 1 / max_leverage(position(100_000)) == pytest.approx(D("0.01333333"), abs=D("1e-20"))
    for notional in (200_000, 290_000, 1_000_000, 7_654_321, 100_000_000):
        root = D(notional).sqrt()
        tier = next(tier for tier in rules.tiers if notional <= tier.cap)
        for modelled, base, factor in ((1 / tier.max_leverage, "0.01333333", "0.00002494"),
                                       (tier.maintenance_rate, "0.00666667", "0.00001496")):
            published = max(D(base), D(factor) * root)
            assert published <= modelled <= published * D("1.01")
    # Past 1 / factor² the initial margin would exceed the position itself.
    assert max_leverage(position(1_700_000_000)) is None
