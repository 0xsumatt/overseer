from __future__ import annotations


from core.models import Listing
from data_collection.exchanges.binance import BinanceFuturesScraper, BinanceSpotScraper
from data_collection.exchanges.bullet import BulletScraper
from data_collection.exchanges.bybit import BybitPerpScraper, BybitSpotScraper
from fakes import FakeHTTP


def _binance(symbol: str, base: str, quote: str, status: str, contract: str | None = None) -> dict:
    row = {"symbol": symbol, "baseAsset": base, "quoteAsset": quote, "status": status}
    if contract is not None:
        row["contractType"] = contract
    return row


async def test_binance_spot_lists_open_and_pre_trading_usdt_pairs() -> None:
    http = FakeHTTP({"/api/v3/exchangeInfo": {"symbols": [
        _binance("BTCUSDT", "BTC", "USDT", "TRADING"),
        _binance("NEWUSDT", "NEW", "USDT", "PRE_TRADING"),
        _binance("OLDUSDT", "OLD", "USDT", "BREAK"),        # delisted
        _binance("ETHBTC", "ETH", "BTC", "TRADING"),        # other quote
        _binance("ETHUSDC", "ETH", "USDC", "TRADING"),
    ]}})
    scraper = BinanceSpotScraper(http)
    assert await scraper.fetch_markets() == [
        Listing("BTC/USDT", "BTC"), Listing("NEW/USDT", "NEW"),
    ]


async def test_binance_futures_lists_usdt_perps_only() -> None:
    http = FakeHTTP({"/fapi/v1/exchangeInfo": {"symbols": [
        _binance("BTCUSDT", "BTC", "USDT", "TRADING", "PERPETUAL"),
        _binance("NVDAUSDT", "NVDA", "USDT", "TRADING", "TRADIFI_PERPETUAL"),
        _binance("NEWUSDT", "NEW", "USDT", "PENDING_TRADING", "PERPETUAL"),
        _binance("BTCUSDT_261225", "BTC", "USDT", "TRADING", "CURRENT_QUARTER"),
        _binance("BTCUSDC", "BTC", "USDC", "TRADING", "PERPETUAL"),
        _binance("OLDUSDT", "OLD", "USDT", "SETTLING", "PERPETUAL"),
        _binance("GONEUSDT", "GONE", "USDT", "CLOSE", "PERPETUAL"),
    ]}})
    scraper = BinanceFuturesScraper(http)
    assert await scraper.fetch_markets() == [
        Listing("BTC/USDT", "BTC"), Listing("NVDA/USDT", "NVDA"), Listing("NEW/USDT", "NEW"),
    ]


async def test_bullet_lists_trading_perps_as_configured() -> None:
    http = FakeHTTP({"/fapi/v1/exchangeInfo": {"symbols": [
        _binance("BTC-USD", "BTC", "USD", "TRADING", "CryptoPerp"),
        _binance("GOLD-USD", "GOLD", "USD", "TRADING", "RwaPerpCommodities"),
        _binance("OLD-USD", "OLD", "USD", "CLOSE", "CryptoPerp"),
    ]}})
    scraper = BulletScraper(http)
    assert await scraper.fetch_markets() == [
        Listing("BTC-USD", "BTC"), Listing("GOLD-USD", "GOLD"),
    ]


def _bybit(symbol: str, base: str, quote: str, status: str, contract: str | None = None) -> dict:
    row = {"symbol": symbol, "baseCoin": base, "quoteCoin": quote, "status": status}
    if contract is not None:
        row["contractType"] = contract
    return row


def _ok(rows: list[dict], cursor: str = "") -> dict:
    return {"retCode": 0, "result": {"list": rows, "nextPageCursor": cursor}}


async def test_bybit_perp_pages_and_adds_pre_launch() -> None:
    def instruments(params: dict[str, str]) -> dict:
        assert params["category"] == "linear" and params["limit"] == "1000"
        if params.get("status") == "PreLaunch":
            return _ok([_bybit("NEWUSDT", "NEW", "USDT", "PreLaunch", "LinearPerpetual")])
        if "cursor" not in params:
            return _ok([
                _bybit("BTCUSDT", "BTC", "USDT", "Trading", "LinearPerpetual"),
                _bybit("BTCUSDT-26DEC26", "BTC", "USDT", "Trading", "LinearFutures"),
            ], cursor="page2")
        assert params["cursor"] == "page2"
        return _ok([
            _bybit("BTCPERP", "BTC", "USDC", "Trading", "LinearPerpetual"),
            _bybit("OLDUSDT", "OLD", "USDT", "Closed", "LinearPerpetual"),
            _bybit("1000PEPEUSDT", "1000PEPE", "USDT", "Trading", "LinearPerpetual"),
        ])

    http = FakeHTTP({"/v5/market/instruments-info": instruments})
    scraper = BybitPerpScraper(http)
    assert await scraper.fetch_markets() == [
        Listing("BTC/USDT", "BTC"),
        Listing("1000PEPE/USDT", "1000PEPE"),
        Listing("NEW/USDT", "NEW"),
    ]
    assert len(http.calls) == 3


async def test_bybit_spot_lists_usdt_pairs_in_one_request() -> None:
    http = FakeHTTP({"/v5/market/instruments-info": _ok([
        _bybit("BTCUSDT", "BTC", "USDT", "Trading"),
        _bybit("BTCUSDC", "BTC", "USDC", "Trading"),
        _bybit("OLDUSDT", "OLD", "USDT", "Closed"),
    ])})
    scraper = BybitSpotScraper(http)
    assert await scraper.fetch_markets() == [Listing("BTC/USDT", "BTC")]
    assert http.calls == [
        ("https://api.bybit.com/v5/market/instruments-info",
         {"category": "spot", "limit": "1000"}),
    ]
