from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal as D
from typing import Any

import orjson
import pytest

from core.enums import Exchange, MarketType, Side
from core.models import Liquidation, Trade
from data_collection.exchanges.liquidations_ws import (
    BinanceLiquidationStream,
    BulkLiquidationStream,
    BybitLiquidationStream,
    QfexLiquidationStream,
    RiseLiquidationStream,
)
from scheduler.streams import liquidations
from scheduler.targets import load_liquidation_targets, load_stream_targets
from web import create_app

T = 1797299607162
TS = datetime.fromtimestamp(T / 1000, tz=timezone.utc)


def force_order(side: str, *, st: int = 1, symbol: str = "BTCUSDT") -> bytes:
    return orjson.dumps({"e": "forceOrder", "E": T + 1005, "o": {
        "s": symbol, "S": side, "o": "LIMIT", "f": "IOC", "q": "2", "p": "44000", "ap": "45000.5",
        "X": "FILLED", "l": "0.5", "z": "2", "T": T, "ps": symbol, "st": st}})


def test_binance_order_side_is_the_opposite_of_the_liquidated_position() -> None:
    stream = BinanceLiquidationStream()
    [long] = stream.parse(force_order("SELL"))
    [short] = stream.parse(force_order("BUY"))
    assert long == Liquidation(Exchange.BINANCE, "BTC/USDT", str(T), TS, "long", D("45000.5"), D("2"))
    assert short.side == "short"
    # The whole filled quantity at its average price, not the last fill.
    assert long.notional == D("90001.0")


def test_binance_skips_coin_margined_contracts_and_other_frames() -> None:
    stream = BinanceLiquidationStream()
    assert stream.parse(force_order("SELL", st=2, symbol="SUIUSD_PERP")) == ()
    assert stream.parse(orjson.dumps({"result": None, "id": 1})) == ()


def test_bybit_side_is_the_liquidated_position() -> None:
    frame = orjson.dumps({"topic": "allLiquidation.STRKUSDT", "type": "snapshot", "ts": T, "data": [
        {"T": T, "s": "STRKUSDT", "S": "Buy", "v": "211413.1", "p": "0.03890"},
        {"T": T + 5, "s": "STRKUSDT", "S": "Sell", "v": "10", "p": "0.04"},
    ]})
    rows = BybitLiquidationStream().parse(frame)
    assert [(r.symbol, r.side, r.amount, r.price) for r in rows] == [
        ("STRK/USDT", "long", D("211413.1"), D("0.03890")), ("STRK/USDT", "short", D("10"), D("0.04"))]
    assert len({r.liquidation_id for r in rows}) == 2
    assert BybitLiquidationStream().parse(orjson.dumps({"op": "pong", "success": True})) == ()


NS = 1797299607162123456


def liquidator_event(amount: float, *, response_price: float = 63980.0, operation: str = "offloadPosition",
                     kind: str = "liquidator") -> bytes:
    return orjson.dumps({"type": kind, "topic": "liquidator", "data": {
        "symbol": "BTC-USD", "operation": operation, "requestedAmount": amount * 1.5,
        "requestedPrice": 64000.0, "responseAmount": amount, "responsePrice": response_price, "timestamp": NS}})


def test_bulk_liquidator_sell_disposes_of_a_long_and_keeps_what_was_handled() -> None:
    stream = BulkLiquidationStream()
    [long] = stream.parse(liquidator_event(-2.0))
    [short] = stream.parse(liquidator_event(1.5, operation="offloadResidual"))
    assert (long.symbol, long.side, long.amount, long.price) == ("BTC-USD", "long", D("2.0"), D("63980.0"))
    # Nanoseconds kept to the microsecond.
    assert long.ts == datetime(2026, 12, 15, 1, 53, 27, 162123, tzinfo=timezone.utc)
    assert short.side == "short" and short.liquidation_id != long.liquidation_id


def test_bulk_skips_unhandled_offloads_adl_and_control_messages() -> None:
    stream = BulkLiquidationStream()
    assert stream.parse(liquidator_event(0.0)) == ()
    assert stream.parse(liquidator_event(1.0, kind="adlSummary")) == ()
    assert stream.parse(orjson.dumps({"type": "subscriptionResponse", "topics": ["liquidator"]})) == ()
    assert [orjson.loads(f) for f in stream.subscribe_frames()] == [
        {"method": "subscribe", "subscription": [{"type": "liquidator"}]}]


class FakeHTTP:
    """Answers Bybit's instruments-info with the queued pages."""

    def __init__(self, *pages: Any) -> None:
        self.pages = list(pages)

    async def get_json(self, url: str, *, params: dict | None = None, **_: Any) -> Any:
        return self.pages.pop(0)


@pytest.mark.asyncio
async def test_bybit_subscribes_every_listed_perp_ten_topics_a_frame() -> None:
    def instrument(symbol: str, **extra: str) -> dict:
        return {"symbol": symbol, "baseCoin": symbol[:-4], "quoteCoin": "USDT", "status": "Trading",
                "contractType": "LinearPerpetual", **extra}
    listed = [instrument(f"C{i:02d}USDT") for i in range(23)]
    dated = instrument("BTCUSDT-26DEC26", contractType="LinearFutures")
    http = FakeHTTP({"retCode": 0, "result": {"list": [*listed, dated], "nextPageCursor": ""}},
                    {"retCode": 0, "result": {"list": [], "nextPageCursor": ""}})
    stream = BybitLiquidationStream(http=http)

    await stream.discover()

    frames = [orjson.loads(f) for f in stream.subscribe_frames()]
    assert [len(f["args"]) for f in frames] == [10, 10, 3]
    assert {t for f in frames for t in f["args"]} == {f"allLiquidation.C{i:02d}USDT" for i in range(23)}


def lighter_trade(trade_id: str, side: Side, price: str, amount: str, *, ts: datetime = TS,
                  liquidation: bool = True, symbol: str = "ETH") -> Trade:
    return Trade(Exchange.LIGHTER, MarketType.PERP, symbol, trade_id, D(price), D(amount), side, ts,
                 buyer="111", seller="222", liquidation=liquidation)


def test_one_forced_order_filling_several_makers_is_one_liquidation() -> None:
    records = [
        lighter_trade("43053068400", Side.SELL, "3000", "20"),
        lighter_trade("43053068399", Side.SELL, "2990", "10"),
        lighter_trade("43053068401", Side.BUY, "3000", "1", ts=TS.replace(microsecond=0)),
        lighter_trade("43053068402", Side.SELL, "3000", "100", liquidation=False),
    ]
    [long, short] = sorted(liquidations(records, D(0)), key=lambda r: r.side)
    # A forced sell closes the seller's long; a forced buy the buyer's short.
    assert (long.side, long.account, long.amount, long.liquidation_id) == ("long", "222", D("30"), "43053068399")
    assert long.price == pytest.approx(D("89900") / D("30"))
    assert (short.side, short.account) == ("short", "111")


def test_liquidations_below_the_threshold_are_dropped() -> None:
    big = Liquidation(Exchange.BYBIT, "BTC/USDT", "1", TS, "long", D("100000"), D("1"))
    small = Liquidation(Exchange.BYBIT, "BTC/USDT", "2", TS, "long", D("100000"), D("0.09"))
    assert liquidations([big, small, lighter_trade("9", Side.SELL, "3000", "3")], D(10_000)) == [big]


# A GOLD-USD forced sell as QFEX printed it on 2026-12-18: three fills, back to
# back, their times nanoseconds apart and out of order.
QFEX_FILLS = [
    ("0733ff7d-39e2-57a1-bd62-7e5ad2a2a10c", "09:19:57.956682265", "0.2128", "3650.5"),
    ("58c4e65d-e60e-54c1-b4d4-e9520a342f25", "09:19:57.956681178", "0.1369", "3650.6"),
    ("c86f24b3-edad-51de-b66a-ef2b4cc55a84", "09:19:57.956675002", "0.041", "3650.6"),
]


def qfex_trade(trade_id: str, time: str, size: str, price: str, *, side: str = "SELL",
               execution: str = "LIQUIDATION", symbol: str = "GOLD-USD") -> bytes:
    return orjson.dumps({"sequence": 1, "type": "trade", "trade_id": trade_id, "time": f"2026-12-18T{time}Z",
                         "symbol": symbol, "size": size, "price": price, "side": side, "execution_type": execution})


def test_qfex_merges_a_forced_orders_fills_when_the_next_trade_arrives() -> None:
    stream = QfexLiquidationStream()
    assert [r for fill in QFEX_FILLS for r in stream.parse(qfex_trade(*fill))] == []
    [long] = stream.parse(qfex_trade("n1", "09:19:58.1", "10", "86.1", side="BUY", execution="NEW", symbol="TLT-USD"))
    assert (long.symbol, long.side, long.account, long.amount) == ("GOLD-USD", "long", None, D("0.3907"))
    assert float(long.notional) == pytest.approx(1426.26814)
    assert long.ts == datetime(2026, 12, 18, 9, 19, 57, 956675, tzinfo=timezone.utc)
    assert long.liquidation_id == QFEX_FILLS[0][0]
    assert stream.parse(qfex_trade("n2", "09:19:58.2", "10", "86.1", execution="NEW")) == []


def test_qfex_forced_orders_back_to_back_stay_apart_by_market_and_side() -> None:
    stream = QfexLiquidationStream()
    assert stream.parse(qfex_trade("a", "10:00:00", "1", "3650")) == []
    [gold] = stream.parse(qfex_trade("b", "10:00:00", "2", "100", side="BUY", symbol="TLT-USD"))
    [tlt] = stream.parse(orjson.dumps({"type": "trade", "execution_type": "NEW", "symbol": "TLT-USD"}))
    assert (gold.symbol, gold.side, gold.amount) == ("GOLD-USD", "long", D("1"))
    assert (tlt.symbol, tlt.side, tlt.amount) == ("TLT-USD", "short", D("2"))
    assert stream.parse(orjson.dumps({"type": "subscribed", "channels": ["trade"], "symbols": ["*"]})) == ()


def rise_fill(taker_order: str, fee_liquidation: str, *, maker_side: int = 1, size: str = "0.01",
              market: str = "59") -> bytes:
    """A RISEx trades update as printed on 2026-12-18 (ANT/USDC, a forced buy)."""
    return orjson.dumps({"channel": "trades", "type": "update", "market_id": market, "data": {
        "id": f"0xmaker-{taker_order}", "maker_order_id": "0xmaker", "taker_order_id": taker_order,
        "maker": "0x36dc0d99dcaee443cebaa5fb8c11877d157c26df",
        "taker": "0x6388C72443ca5a0375bb5da03242f5f7373df02b", "maker_side": maker_side,
        "price": "139.804", "size": size, "fee_maker": "-0.000069902", "fee_taker": "0.000419412",
        "fee_liquidation": fee_liquidation},
        "tx_hash": "0x0e6c", "block_number": 29980999, "log_index": 38, "worker_timestamp": "1797586756266675990"})


@pytest.mark.asyncio
async def test_rise_forced_fills_name_the_taker_and_merge_per_order() -> None:
    stream = RiseLiquidationStream(http=FakeHTTP({"data": {"markets": [
        {"market_id": 59, "config": {"name": "ANT/USDC"}}]}}))
    await stream.discover()
    assert stream.parse(rise_fill("0xforced", "0.0139804")) == []
    assert stream.parse(rise_fill("0xforced", "0.0139804", size="0.02")) == []
    [short] = stream.parse(rise_fill("0xorder", "0"))
    assert (short.symbol, short.side, short.amount, short.price) == ("ANT/USDC", "short", D("0.03"), D("139.804"))
    # The taker is the liquidated account, kept in lower case.
    assert short.account == "0x6388c72443ca5a0375bb5da03242f5f7373df02b"
    assert short.ts == datetime(2026, 12, 18, 9, 39, 16, 266675, tzinfo=timezone.utc)
    # A maker buying means the taker's forced sell closed a long.
    assert stream.parse(rise_fill("0xother", "0.01", maker_side=0)) == []
    [long] = stream.parse(rise_fill("0xorder2", "0"))
    assert long.side == "long"


CONFIG = """
[venues.binance_perp]
liquidation_usd = 10000

[venues.bulk]
liquidation_usd = 50000

[venues.lighter]
stream = true
stream_all_markets = true
liquidation_usd = 25000

[assets.ETH]
lighter = "ETH"
"""


def test_config_starts_venue_streams_and_rides_lighters_trade_stream(tmp_path) -> None:
    path = tmp_path / "symbols.toml"
    path.write_text(CONFIG)
    assert [(t.venue, t.min_usd) for t in load_liquidation_targets(path)] == [
        ("binance_perp", D(10_000)), ("bulk", D(50_000))]
    assert [(t.venue, t.liquidation_usd) for t in load_stream_targets(path)] == [("lighter", D(25_000))]


@pytest.mark.parametrize("section,problem", [
    ("[venues.hyperliquid]\nliquidation_usd = 10000", "publishes no liquidations"),
    ("[venues.lighter]\nstream = true\nliquidation_usd = 10000", "stream_all_markets"),
    ("[venues.bybit_perp]\nliquidation_usd = -5", "positive number"),
])
def test_config_rejects_liquidations_it_cannot_collect(tmp_path, section, problem) -> None:
    path = tmp_path / "symbols.toml"
    path.write_text(section)
    with pytest.raises(ValueError, match=problem):
        load_liquidation_targets(path)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("OVERSEER_MOCK", "1")
    monkeypatch.setenv("FLASK_SECRET_KEY", "liquidations-test")
    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


def test_liquidations_api_keeps_the_minimum_and_names_lighter_and_rise_accounts(client) -> None:
    data = client.get("/api/liquidations?min_usd=10000&limit=500").get_json()
    rows = data["liquidations"]
    assert rows and all(r["notional"] >= 10_000 for r in rows)
    assert [r["time"] for r in rows] == sorted((r["time"] for r in rows), reverse=True)
    assert {r["side"] for r in rows} <= {"long", "short"}
    lighter = [r for r in rows if r["exchange"] == "lighter"]
    assert lighter and all(r["account"]["url"].endswith(r["account"]["account"]) for r in lighter)
    # RISEx names the taker's address, with no explorer to link.
    rise = [r for r in rows if r["exchange"] == "rise"]
    assert rise and all(r["account"]["account"].startswith("0x") and r["account"]["url"] is None for r in rise)
    assert all(r["account"] is None for r in rows if r["exchange"] not in ("lighter", "rise"))


def test_liquidation_sides_total_the_window_at_the_size_not_the_page(client) -> None:
    every = client.get("/api/liquidations?min_usd=500000&limit=500").get_json()
    page = client.get("/api/liquidations?min_usd=500000&limit=1").get_json()
    assert page["sides"] == every["sides"]
    for side in ("long", "short"):
        rows = [r for r in every["liquidations"] if r["side"] == side]
        assert every["sides"][side]["count"] == len(rows)
        assert every["sides"][side]["notional"] == pytest.approx(sum(r["notional"] for r in rows))


@pytest.mark.parametrize("query", ["min_usd=nan", "min_usd=big", "hours=day"])
def test_liquidations_api_rejects_bad_parameters(client, query) -> None:
    assert client.get(f"/api/liquidations?{query}").status_code == 400
