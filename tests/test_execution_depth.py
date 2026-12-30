from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
import threading

import pytest

from core import execution_fees
from core.execution import BookLevel, DepthBook
from data_collection.execution import (
    DecimalHttpClient, DepthUnavailable, levels, optional_limit,
)
from data_collection.execution_reader import ReaderBusy
from fakes import FakeHTTP, depth_provider, offline_reader


def book(venue="bulk"):
    return DepthBook(venue, "BTC-USD", "USD", datetime.now(timezone.utc),
                     (BookLevel(Decimal("100"), Decimal("2")),),
                     (BookLevel(Decimal("101"), Decimal("3")),))


async def test_raw_json_decimal_tokens_do_not_round_through_float():
    class Response:
        async def text(self):
            return '{"px":100.123456789012345678901234,"sz":0.000000000000000000001}'

    class RawClient(DecimalHttpClient):
        def __init__(self):
            pass

        async def request(self, method, url, **kwargs):
            return Response()

    payload = await RawClient().get_json("https://example.invalid")
    assert payload["px"] == Decimal("100.123456789012345678901234")
    assert payload["sz"] == Decimal("0.000000000000000000001")


@pytest.mark.parametrize("invalid", ["NaN", "Infinity", "-1", "0", True, 1.1])
def test_invalid_financial_levels_are_rejected(invalid):
    with pytest.raises(DepthUnavailable):
        levels([[invalid, "1"]], 0, 1, bids=True)


def test_disabled_market_filter_is_not_zero_order_limit():
    assert optional_limit("0.00000000") is None
    assert optional_limit("12.5") == Decimal("12.5")
    with pytest.raises(DepthUnavailable):
        optional_limit(True)


async def test_lighter_remaining_human_sizes_duplicate_prices_and_market_id():
    http = FakeHTTP({
        "/orderBookDetails": {"code": 200, "order_book_details": [{
            "symbol": "BTC", "market_id": 19, "status": "active",
            "supported_size_decimals": 5, "quote_asset_id": 0, "multiplier": "1",
        }]},
        "/orderBookOrders": {"code": 200,
            "bids": [{"price": "99", "remaining_base_amount": "0.12345", "initial_base_amount": "900"},
                     {"price": "100", "remaining_base_amount": "1"},
                     {"price": "99", "remaining_base_amount": "0.00001"}],
            "asks": [{"price": "102", "remaining_base_amount": "2"},
                     {"price": "101", "remaining_base_amount": "3"}]},
    })
    depth = await depth_provider(http).fetch("lighter", "BTC")
    assert depth.bids == (BookLevel(Decimal("100"), Decimal("1")),
                          BookLevel(Decimal("99"), Decimal("0.12346")))
    assert [level.price for level in depth.asks] == [Decimal("101"), Decimal("102")]
    assert depth.venue_at is None


async def test_bulk_human_sizes_usd_metadata_and_nanosecond_source_time():
    http = FakeHTTP({
        "/exchangeInfo": [{"symbol": "BTC-USD", "baseAsset": "BTC", "quoteAsset": "USD", "status": "TRADING", "sizeDecimals": 8}],
        "/l2book": {"symbol": "BTC-USD", "updateType": "snapshot", "timestamp": 1791807763567684400,
                    "levels": [[{"px": Decimal("83062.63"), "sz": Decimal("1.06671294")}],
                               [{"px": Decimal("83063.00"), "sz": Decimal("0.50000001")}]]},
    })
    depth = await depth_provider(http).fetch("bulk", "BTC-USD")
    assert depth.quote_currency == "USD"
    assert depth.bids[0].quantity == Decimal("1.06671294")
    assert depth.venue_at == datetime.fromtimestamp(1791807763, timezone.utc).replace(microsecond=567684)


async def test_bulk_rejects_wrong_book_identity_and_suspended_metadata():
    metadata = {"symbol": "BTC-USD", "baseAsset": "BTC", "quoteAsset": "USD", "status": "SUSPENDED"}
    http = FakeHTTP({"/exchangeInfo": [metadata], "/l2book": {"symbol": "ETH-USD"}})
    with pytest.raises(DepthUnavailable, match="suspended"):
        await depth_provider(http).fetch("bulk", "BTC-USD")
    metadata["status"] = "TRADING"
    with pytest.raises(DepthUnavailable, match="identity"):
        await depth_provider(http).fetch("bulk", "BTC-USD")


async def test_qfex_skips_levels_listed_at_zero_size_and_quotes_refdata_usd():
    market = {"symbol": "GOLD-USD", "base_asset": "GOLD", "quote_asset": "USD", "margin_asset": "USDC",
              "status": "ACTIVE", "order_types": ["LIMIT", "MARKET"], "max_quantity": "10000000"}
    http = FakeHTTP({
        "/refdata": {"data": [market]},
        "/md/orderbook/GOLD-USD": {"ticker_id": "GOLD-USD", "timestamp": 1_794_923_001_875,
                                   "bids": [["3849.4", "0.2362"], ["3849.3", "0"], ["3849.2", "1"]],
                                   "asks": [["3850.2", "0"], ["3850.6", "57.6734"]]},
    })
    depth = await depth_provider(http).fetch("qfex", "GOLD-USD")
    assert depth.bids == (BookLevel(Decimal("3849.4"), Decimal("0.2362")), BookLevel(Decimal("3849.2"), Decimal("1")))
    assert depth.asks == (BookLevel(Decimal("3850.6"), Decimal("57.6734")),)
    assert (depth.quote_currency, depth.max_quantity) == ("USD", Decimal("10000000"))
    assert depth.venue_at == datetime.fromtimestamp(1_794_923_001.875, timezone.utc)
    market["status"] = "HALTED"
    with pytest.raises(DepthUnavailable, match="not active"):
        await depth_provider(http).fetch("qfex", "GOLD-USD")


async def test_phoenix_books_are_usdc_receipt_timed_and_need_an_active_market():
    market = {"symbol": "GOLD", "marketStatus": "active",
              "commodityMetadata": {"isCommodity": True, "isAfterHours": True, "status": "afterHours"}}
    http = FakeHTTP({
        "/v1/view/exchange/markets": [market],
        "/v1/view/orderbook/GOLD": {"symbol": "GOLD", "slot": 470554747,
                                    "bids": [[Decimal("3848.5"), Decimal("0.078")]],
                                    "asks": [[Decimal("3850.1"), Decimal("0.078")]]},
    })
    depth = await depth_provider(http).fetch("phoenix", "GOLD")
    assert (depth.quote_currency, depth.venue_at) == ("USDC", None)
    assert any("Closed period now" in note for note in depth.notes)
    market["marketStatus"] = "postOnly"
    with pytest.raises(DepthUnavailable, match="not active"):
        await depth_provider(http).fetch("phoenix", "GOLD")


def extended_provider(**changes):
    market = {"name": "BTC-USD", "type": "PERPETUAL", "assetName": "BTC", "collateralAssetName": "USD", "active": True,
              "status": "ACTIVE", "isRfq": False, "isOffHours": False, "tradingHours": "CONTINUOUS",
              "tradingConfig": {"maxMarketOrderValue": "3000000", "maxLimitOrderValue": "15000000"}, **changes}
    provider = depth_provider(FakeHTTP({"/info/markets": {"status": "OK", "data": [market]}}))

    async def fetch_book(symbol):
        assert symbol == "BTC-USD"
        return {"bid": [(Decimal("98"), Decimal("1")), (Decimal("99"), Decimal("0.12345"))], "ask": [(Decimal("101"), Decimal("2"))]}

    provider.extended.fetch_book = fetch_book
    return provider


async def test_extended_marks_market_makers_quotes_and_refuses_a_market_that_does_not_say():
    for rfq in (True, False):
        depth = await extended_provider(isRfq=rfq).fetch("extended", "BTC-USD")
        assert depth.quoted is rfq
        assert any("Request for quote" in note for note in depth.notes) is rfq
    with pytest.raises(DepthUnavailable, match="order book or by quote"):
        await extended_provider(isRfq=None).fetch("extended", "BTC-USD")


@pytest.mark.parametrize("changes,trades", [
    ({"isOffHours": True}, True),           # 24/7: only its reference market is shut
    ({"isOffHours": False, "tradingHours": "WEEKDAYS"}, True),
    ({"isOffHours": True, "tradingHours": "WEEKDAYS"}, False),
    ({"isOffHours": True, "tradingHours": "NO_OVERNIGHT", "isRfq": True}, False),
    ({"status": "SUSPENDED"}, False),
    ({"status": "REDUCE_ONLY_OI", "isRfq": True}, False),
])
async def test_extended_is_closed_off_hours_only_where_its_own_hours_are_limited(changes, trades):
    fetch = extended_provider(**changes).fetch("extended", "BTC-USD")
    if trades:
        assert (await fetch).bids
    else:
        with pytest.raises(DepthUnavailable, match="outside trading hours"):
            await fetch


async def test_extended_uses_usd_accounting_and_market_not_limit_value_cap():
    depth = await extended_provider().fetch("extended", "BTC-USD")
    assert depth.quote_currency == "USD"
    assert depth.max_quote_notional == Decimal("3000000")
    assert depth.bids[0].quantity == Decimal("0.12345")
    assert depth.venue_at is None


async def test_rise_human_sizes_resolved_quote_and_explicit_partial_depth():
    http = FakeHTTP({
        "/markets": {"data": {"markets": [{"market_id": "8", "active": True,
            "config": {"name": "BTC/USDC", "unlocked": True}, "base_asset_symbol": "BTC/USDC", "quote_asset_symbol": "USDC"}]}},
        "/orderbook": {"data": {"market_id": "8", "total_bids": 251, "total_asks": 1,
            "bids": [{"price": "100", "quantity": "0.123456789012345678"}],
            "asks": [{"price": "101", "quantity": "2"}]}},
    })
    depth = await depth_provider(http).fetch("rise", "BTC/USDC")
    assert depth.bids[0].quantity == Decimal("0.123456789012345678")
    assert depth.quote_currency == "USDC"


async def test_binance_and_bybit_use_market_order_caps_not_limit_order_caps():
    binance = FakeHTTP({
        "/exchangeInfo": {"symbols": [{"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "status": "TRADING", "contractType": "PERPETUAL", "filters": [
            {"filterType": "LOT_SIZE", "maxQty": "900"}, {"filterType": "MARKET_LOT_SIZE", "maxQty": "120"}]}]},
        "/depth": {"bids": [["99", "1"]], "asks": [["101", "2"]], "T": 1791807763567},
    })
    depth = await depth_provider(binance).fetch("binance_perp", "BTCUSDT")
    assert depth.max_quantity == Decimal("120")
    bybit = FakeHTTP({
        "/instruments-info": {"retCode": 0, "result": {"list": [{"symbol": "BTCUSDT", "baseCoin": "BTC", "quoteCoin": "USDT", "status": "Trading", "contractType": "LinearPerpetual", "lotSizeFilter": {"maxOrderQty": "900", "maxMktOrderQty": "100"}}]}},
        "/orderbook": {"retCode": 0, "result": {"s": "BTCUSDT", "b": [["99", "1"]], "a": [["101", "2"]], "cts": 1791807763567}},
    })
    depth = await depth_provider(bybit).fetch("bybit_perp", "BTCUSDT")
    assert depth.max_quantity == Decimal("100")


async def test_hyperliquid_full_precision_quanto_and_hip3_collateral_metadata():
    http = FakeHTTP({
        "allPerpMetas": [{"collateralToken": 0, "universe": [{"name": "BTC", "maxLeverage": 40}]},
                         {"collateralToken": 1, "universe": [{"name": "xyz:BTC", "maxLeverage": 20}]}],
        "spotMeta": {"tokens": [{"index": 1, "name": "USDT"}]},
        "l2Book": {"coin": "BTC", "time": 1791807763567, "levels": [[{"px": "99", "sz": "1"}], [{"px": "101", "sz": "2"}]]},
    })
    depth = await depth_provider(http).fetch("hyperliquid", "BTC")
    assert depth.quote_currency == "USDC"
    assert depth.max_quote_notional == Decimal("30000000")
    http.responses["l2Book"]["coin"] = "xyz:BTC"
    depth = await depth_provider(http).fetch("hyperliquid_xyz", "xyz:BTC")
    assert depth.quote_currency == "USDT"
    assert depth.max_quote_notional is None


@pytest.mark.parametrize("dex", ["xyz", "io"])
@pytest.mark.parametrize("scale,growth,factor", [
    ("1.0", "enabled", Decimal("0.1")),     # growth mode: 0.9 bps at Tier 0
    ("1.0", "disabled", Decimal("1")),      # standard: 9 bps
    ("0.5", "disabled", Decimal("0.75")),   # below scale 1, validator rate times 1 + s
])
async def test_hip3_books_carry_their_markets_fee_factor(dex, scale, growth, factor):
    venue, symbol = f"hyperliquid_{dex}", f"{dex}:NVDA"
    http = FakeHTTP({
        "allPerpMetas": [{"collateralToken": 1, "universe": [
            {"name": symbol, "maxLeverage": 10, "deployerFeeScale": scale, "growthMode": growth}]}],
        "spotMeta": {"tokens": [{"index": 1, "name": "USDC"}]},
        "l2Book": {"coin": symbol, "time": 1791807763567,
                   "levels": [[{"px": "134", "sz": "1"}], [{"px": "134.1", "sz": "2"}]]},
    })
    depth = await depth_provider(http).fetch(venue, symbol)
    assert depth.fee_factor == factor
    assert Decimal(execution_fees.market_taker_bps(
        venue, {"taker_bps": "9.0"}, "equity", depth.fee_factor, {})) == Decimal("9.0") * factor
    # Without the market's factor its fee is unknown, never the standard rate.
    assert execution_fees.market_taker_bps(venue, {"taker_bps": "9.0"}, "equity", None, {}) is None


def _side(price, size="1"):
    return [{"px": price, "sz": size}]


async def test_hyperliquid_uses_grouped_books_only_when_labelled_at_their_worst_price():
    books = {
        None: {"coin": "BTC", "time": 1791807763567, "levels": [_side("99.9"), _side("100.1")]},
        # Rounded away from the mid, as Hyperliquid labels groups: usable.
        4: {"coin": "BTC", "levels": [_side("99", "50"), _side("101", "50")]},
        # Rounded towards it would make the walk optimistic: dropped.
        3: {"coin": "BTC", "levels": [_side("100", "50"), _side("100", "50")]},
    }
    http = FakeHTTP({
        "allPerpMetas": [{"collateralToken": 1, "universe": [{"name": "BTC", "maxLeverage": 40}]}],
        "spotMeta": {"tokens": [{"index": 1, "name": "USDT"}]},
        "l2Book": lambda sent: books[sent.get("nSigFigs")],
    })
    depth = await depth_provider(http).fetch("hyperliquid", "BTC")
    assert [grouped.sig_figs for grouped in depth.grouped] == [4]
    # One exact level a side is fewer than Hyperliquid's 20: the whole book.
    assert (depth.whole_bids, depth.whole_asks) == (True, True)


async def test_qfex_twenty_rows_may_be_a_slice_but_fewer_are_the_whole_book():
    market = {"symbol": "CL-USD", "base_asset": "CL", "quote_asset": "USD", "margin_asset": "USDC",
              "status": "ACTIVE", "order_types": ["MARKET"], "max_quantity": "1000000"}
    asks = [[str(84 + step / 100), "0" if step == 3 else "5"] for step in range(20)]
    http = FakeHTTP({
        "/refdata": {"data": [market]},
        "/md/orderbook/CL-USD": {"ticker_id": "CL-USD", "timestamp": 1_794_923_001_875,
                                 "bids": [["83.9", "5"]], "asks": asks},
    })
    depth = await depth_provider(http).fetch("qfex", "CL-USD")
    # An emptied level still counts towards QFEX's 20 rows.
    assert len(depth.asks) == 19
    assert (depth.whole_bids, depth.whole_asks) == (True, False)


async def test_bullet_price_currency_is_not_settlement_and_unknown_time_is_not_invented():
    http = FakeHTTP({
        "/exchangeInfo": {"symbols": [{"symbol": "BTC-USD", "baseAsset": "BTC", "quoteAsset": "USDT", "marginAsset": "USDC", "status": "TRADING"}]},
        "/depth": {"T": 1791807763567684, "E": 1791807763567684, "bids": [["99", "1"]], "asks": [["101", "2"]]},
    })
    depth = await depth_provider(http).fetch("bullet", "BTC-USD")
    assert depth.quote_currency == "USDT"
    assert depth.venue_at is None


def test_failed_fx_refresh_never_passes_off_old_rates_and_books_survive():
    async def fetch(venue, symbol):
        return book(venue)
    http = FakeHTTP({"exchange-rates": {"data": {"currency": "USD", "rates": {"USDC": "2", "USDT": "4"}}}})
    reader = offline_reader(fetch, http)
    reader.share_seconds = 0
    assert reader.capture({"bulk": "BTC-USD"})["fx"]["rates"] == {"USD": "1", "USDC": "0.5", "USDT": "0.25"}
    reader._fx_at -= 31
    http.responses = {}
    failed = reader.capture({"bulk": "BTC-USD"})
    assert failed["fx"]["rates"] == {"USD": "1"} and failed["fx"]["ts"] is None and failed["fx"]["error"]
    assert len(failed["books"]) == 1
    reader.close()
    assert http.closed


def test_everyone_asking_for_the_same_markets_shares_one_capture():
    calls = []
    async def fetch(venue, symbol):
        calls.append(venue)
        await asyncio.sleep(0.05)
        return book(venue)
    reader = offline_reader(fetch)
    with ThreadPoolExecutor(4) as pool:
        together = list(pool.map(lambda _: reader.capture({"bulk": "BTC-USD"}), range(4)))
    later = reader.capture({"bulk": "BTC-USD"})
    assert all(snapshot is later for snapshot in together) and calls == ["bulk"]
    reader.capture({"bulk": "ETH-USD"})
    reader.share_seconds = 0
    assert reader.capture({"bulk": "BTC-USD"}) is not later and calls == ["bulk"] * 3
    reader.close()


def test_callers_beyond_the_waiting_limit_are_turned_away_until_one_leaves():
    release = threading.Event()
    async def fetch(venue, symbol):
        await asyncio.to_thread(release.wait)
        return book(venue)
    reader = offline_reader(fetch)
    with ThreadPoolExecutor(reader.max_waiting) as pool:
        waiting = [pool.submit(reader.capture, {"bulk": "BTC-USD"}) for _ in range(reader.max_waiting)]
        while reader._waiting._value:
            pass
        with pytest.raises(ReaderBusy):
            reader.capture({"bulk": "BTC-USD"})
        release.set()
        assert all(future.result()["books"] for future in waiting)
    assert reader.capture({"bulk": "BTC-USD"})["books"]
    reader.close()
