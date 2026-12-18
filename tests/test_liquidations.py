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


def test_liquidations_api_keeps_the_minimum_and_names_lighter_owners(client) -> None:
    data = client.get("/api/liquidations?min_usd=50000&limit=500").get_json()
    rows = data["liquidations"]
    assert rows and all(r["notional"] >= 50_000 for r in rows)
    assert [r["time"] for r in rows] == sorted((r["time"] for r in rows), reverse=True)
    assert {r["side"] for r in rows} <= {"long", "short"}
    lighter = [r for r in rows if r["exchange"] == "lighter"]
    assert lighter and all(r["account"]["url"].endswith(r["account"]["account"]) for r in lighter)
    assert all(r["account"] is None for r in rows if r["exchange"] != "lighter")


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
