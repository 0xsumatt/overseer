from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import pytest

from core.enums import Exchange, MarketType, Side
from core.models import Trade, WalletFill
from data_collection.exchanges.lighter import LighterScraper
from data_collection.http import HttpError
from data_collection.exchanges.lighter_ws import LighterTradesStream
from data_collection.exchanges.registry import STREAM_REGISTRY

LLP = "281474976710654"


class FakeHTTP:
    """Answers each GET with the next queued body, or raises it if it is an
    exception, and records the request."""

    def __init__(self, *bodies: Any) -> None:
        self.bodies = list(bodies)
        self.calls: list[tuple[str, dict]] = []

    async def get_json(self, url: str, *, params: dict[str, str] | None = None, **_: Any) -> Any:
        self.calls.append((url, dict(params or {})))
        body = self.bodies.pop(0)
        if isinstance(body, Exception):
            raise body
        return body


def book(market_id: int, symbol: str, *, market_type: str = "perp", status: str = "active") -> dict:
    return {"symbol": symbol, "market_id": market_id, "market_type": market_type,
            "status": status, "taker_fee": "0.0000", "maker_fee": "0.0000"}


ORDER_BOOKS = {"code": 200, "order_books": [
    book(1, "BTC"),
    book(0, "ETH"),
    book(92, "AAPL"),
    book(7, "OLD", status="inactive"),
    book(2049, "LIT/USDC", market_type="spot"),
]}


def trade_row(trade_id: int, market_id: int, *, maker_ask: bool, bid: int = 513030,
              ask: int = 281474976425339, ts: int = 1796999407892, kind: str = "trade",
              price: str = "1440.10", size: str = "0.5554") -> dict:
    return {
        "trade_id": trade_id, "trade_id_str": str(trade_id), "tx_hash": "aa" * 40,
        "type": kind, "market_id": market_id, "market_symbol": "ETH", "market_kind": "perps",
        "size": size, "price": price, "usd_amount": "799.831540",
        "ask_id": 281478672751725, "bid_id": 562946133538587,
        "ask_account_id": ask, "bid_account_id": bid, "is_maker_ask": maker_ask,
        "block_height": 425092726, "timestamp": ts, "transaction_time": ts * 1000,
    }


async def discovered(*symbols: str, all_markets: bool = False) -> LighterTradesStream:
    stream = LighterTradesStream(symbols, all_markets=all_markets, http=FakeHTTP(ORDER_BOOKS))
    await stream.discover()
    return stream


def test_stream_is_registered_and_names_accounts() -> None:
    assert STREAM_REGISTRY["lighter"] is LighterTradesStream
    assert LighterTradesStream.names_accounts
    assert LighterTradesStream().stream_id == "stream:lighter:trades"


@pytest.mark.asyncio
async def test_discover_all_markets_keeps_active_perps() -> None:
    http = FakeHTTP(ORDER_BOOKS)
    stream = LighterTradesStream(("BTC",), all_markets=True, http=http)
    await stream.discover()

    assert stream.markets == ("ETH", "BTC", "AAPL")
    assert stream.symbols == ("BTC",)
    assert http.calls == [("https://mainnet.zklighter.elliot.ai/api/v1/orderBooks", {})]


@pytest.mark.asyncio
async def test_discover_configured_keeps_only_listed_symbols() -> None:
    stream = await discovered("AAPL", "BTC", "NOPE", "OLD")
    assert stream.markets == ("AAPL", "BTC")


@pytest.mark.asyncio
async def test_subscribe_frames_use_market_ids() -> None:
    stream = await discovered("BTC", "AAPL")
    assert [json.loads(f) for f in stream.subscribe_frames()] == [
        {"type": "subscribe", "channel": "trade/1"},
        {"type": "subscribe", "channel": "trade/92"},
    ]
    assert [json.loads(f) for f in stream.keepalive_frames()] == [{"type": "ping"}]


@pytest.mark.asyncio
async def test_parse_taker_side_accounts_and_liquidations() -> None:
    stream = await discovered(all_markets=True)
    frame = json.dumps({
        "channel": "trade:0", "nonce": 30914766606, "type": "update/trade",
        "trades": [
            trade_row(43046888861, 0, maker_ask=False),
            trade_row(43046888862, 0, maker_ask=True, bid=57890, ask=317068),
            trade_row(43046888863, 555, maker_ask=True),
        ],
        "liquidation_trades": [
            trade_row(43046722038, 0, maker_ask=False, kind="liquidation",
                      price="1448.31", size="0.0236", ts=1796999407999),
        ],
    }).encode()

    trades = stream.parse(frame)

    ts = datetime.fromtimestamp(1796999407.892, tz=timezone.utc)
    assert trades == [
        Trade(Exchange.LIGHTER, MarketType.PERP, "ETH", "43046888861", Decimal("1440.10"),
              Decimal("0.5554"), Side.SELL, ts, buyer="513030", seller="281474976425339"),
        Trade(Exchange.LIGHTER, MarketType.PERP, "ETH", "43046888862", Decimal("1440.10"),
              Decimal("0.5554"), Side.BUY, ts, buyer="57890", seller="317068"),
        Trade(Exchange.LIGHTER, MarketType.PERP, "ETH", "43046722038", Decimal("1448.31"),
              Decimal("0.0236"), Side.SELL, datetime.fromtimestamp(1796999407.999, tz=timezone.utc),
              buyer="513030", seller="281474976425339", liquidation=True),
    ]


@pytest.mark.asyncio
async def test_parse_ignores_snapshot_and_control_messages() -> None:
    stream = await discovered("ETH")
    snapshot = {"channel": "trade:0", "nonce": 1, "type": "subscribed/trade",
                "trades": [trade_row(1, 0, maker_ask=True)], "liquidation_trades": []}
    for message in (snapshot, {"type": "connected", "session_id": "x"}, {"type": "pong"},
                    {"error": {"code": 30003, "message": "Invalid Channel"}},
                    {"type": "shutdown", "close_in_ms": 7350}):
        assert stream.parse(json.dumps(message).encode()) == ()


def test_account_ref_is_an_account_index() -> None:
    assert LighterScraper.is_account_ref(LLP)
    assert not LighterScraper.is_account_ref("0xabc")
    assert not LighterScraper.is_account_ref(281474976710654)


def fill(trade_id: int, ts: int, *, bid: str, ask: str, maker_ask: bool) -> dict:
    row = trade_row(trade_id, 116, maker_ask=maker_ask, bid=int(bid), ask=int(ask), ts=ts,
                    price="268.79", size="0.7709")
    row["market_symbol"] = "GOOGL"
    return row


@pytest.mark.asyncio
async def test_fetch_wallet_fills_pages_until_since_and_maps_side_and_maker() -> None:
    since = datetime.fromtimestamp(1796999400, tz=timezone.utc)
    other = "281474976492962"
    page1 = {"code": 200, "next_cursor": "c1", "trades": [
        fill(105, 1796999409000, bid=LLP, ask=other, maker_ask=False),   # maker buy
        fill(104, 1796999408000, bid=LLP, ask=other, maker_ask=True),    # taker buy
    ]}
    spot = fill(103, 1796999407000, bid=other, ask=LLP, maker_ask=True)  # maker sell
    spot.update(market_symbol="LIT/USDC", market_kind="spot")
    page2 = {"code": 200, "next_cursor": "c2", "trades": [
        spot,
        fill(102, 1796999406000, bid=other, ask=LLP, maker_ask=False),   # taker sell
        fill(101, 1796999399000, bid=LLP, ask=other, maker_ask=False),   # before since
    ]}
    http = FakeHTTP(page1, page2)

    fills = await LighterScraper(http).fetch_wallet_fills(LLP, since)

    assert [(f.trade_id, f.side, f.maker, f.symbol, f.market_type) for f in fills] == [
        ("102", Side.SELL, False, "GOOGL", MarketType.PERP),
        ("103", Side.SELL, True, "LIT/USDC", MarketType.SPOT),
        ("104", Side.BUY, False, "GOOGL", MarketType.PERP),
        ("105", Side.BUY, True, "GOOGL", MarketType.PERP),
    ]
    assert fills[0] == WalletFill(
        Exchange.LIGHTER, MarketType.PERP, "GOOGL", "102", LLP, Side.SELL, False,
        Decimal("268.79"), Decimal("0.7709"), datetime.fromtimestamp(1796999406, tz=timezone.utc))
    base = {"account_index": LLP, "sort_by": "timestamp", "sort_dir": "desc", "limit": "100"}
    assert [params for _, params in http.calls] == [base, {**base, "cursor": "c1"}]
    assert all(url.endswith("/api/v1/trades") for url, _ in http.calls)


@pytest.mark.asyncio
async def test_fetch_wallet_fills_stops_at_page_cap_and_without_cursor() -> None:
    since = datetime.fromtimestamp(0, tz=timezone.utc)
    other = "7"

    def page(n: int, cursor: str | None) -> dict:
        body: dict = {"code": 200, "trades": [
            fill(1000 - n, 1796999409000 - n * 1000, bid=LLP, ask=other, maker_ask=False)]}
        if cursor:
            body["next_cursor"] = cursor
        return body

    capped = FakeHTTP(*(page(n, f"c{n}") for n in range(LighterScraper.FILL_PAGES + 5)))
    fills = await LighterScraper(capped).fetch_wallet_fills(LLP, since)
    assert len(capped.calls) == LighterScraper.FILL_PAGES == len(fills)
    assert [f.ts for f in fills] == sorted(f.ts for f in fills)

    last = FakeHTTP(page(0, None), page(1, "never"))
    assert len(await LighterScraper(last).fetch_wallet_fills(LLP, since)) == 1
    assert len(last.calls) == 1


@pytest.mark.asyncio
async def test_fetch_account_address_lowercases_the_owner_and_knows_unknown_accounts() -> None:
    found = {"code": 200, "total": 1, "accounts": [
        {"index": 702389, "l1_address": "0xe1788ABB11767079339d5adCA5a746E67AD790d4"}]}
    unknown = HttpError(400, "client error", '{"code":29404,"message":"not found"}')
    http = FakeHTTP(found, unknown)
    scraper = LighterScraper(http)

    assert await scraper.fetch_account_address("702389") == "0xe1788abb11767079339d5adca5a746e67ad790d4"
    assert await scraper.fetch_account_address("999999999999") is None
    assert http.calls[0] == (f"{LighterScraper.base_url}/api/v1/account", {"by": "index", "value": "702389"})


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    HttpError(400, "client error", '{"code":21100,"message":"invalid"}'),
    HttpError(400, "client error", "<html>bad gateway</html>"),
    HttpError(500, "server error", ""),
])
async def test_fetch_account_address_raises_other_errors(error) -> None:
    with pytest.raises(HttpError):
        await LighterScraper(FakeHTTP(error)).fetch_account_address("1")
