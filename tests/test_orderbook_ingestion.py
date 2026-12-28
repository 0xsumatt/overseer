from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from core.enums import Exchange, MarketType, QuoteCurrency
from core.models import TopOfBook
from core.symbols import read_symbols
from data_collection.exchanges.binance import BinanceFuturesScraper
from data_collection.exchanges.bullet import BulletScraper
from data_collection.exchanges.bybit import BybitPerpScraper
from data_collection.exchanges.hyperliquid import HyperliquidScraper
from data_collection.exchanges.lighter import LighterScraper
from data_collection.exchanges.risex import RiseScraper
from fakes import FakeHTTP, FakeNotifier
from scheduler.jobs import run_poll, scrape_orderbook
from scheduler.targets import OrderBookTarget, load_targets


async def test_enabled_perp_adapters_parse_executable_top_of_book() -> None:
    binance = BinanceFuturesScraper(
        FakeHTTP(
            {
                "/bookTicker": {
                    "bidPrice": "100.1",
                    "bidQty": "2.1",
                    "askPrice": "100.2",
                    "askQty": "3.2",
                }
            }
        )
    )
    bybit = BybitPerpScraper(
        FakeHTTP(
            {
                "/tickers": {
                    "retCode": 0,
                    "result": {
                        "list": [
                            {
                                "bid1Price": "100.1",
                                "bid1Size": "2.1",
                                "ask1Price": "100.2",
                                "ask1Size": "3.2",
                            }
                        ]
                    },
                }
            }
        )
    )
    hyperliquid = HyperliquidScraper(
        FakeHTTP(
            {
                "/info": {
                    "levels": [
                        [{"px": "100.1", "sz": "2.1"}],
                        [{"px": "100.2", "sz": "3.2"}],
                    ]
                }
            }
        )
    )
    lighter = LighterScraper(
        FakeHTTP(
            {
                "/orderBookDetails": {
                    "order_book_details": [{"symbol": "BTC", "market_id": 1}],
                    "spot_order_book_details": [],
                },
                "/orderBookOrders": {
                    "bids": [{"price": "100.1", "remaining_base_amount": "2.1"}],
                    "asks": [{"price": "100.2", "remaining_base_amount": "3.2"}],
                },
            }
        )
    )
    rise = RiseScraper(
        FakeHTTP(
            {
                "/v1/markets": {
                    "data": {
                        "markets": [
                            {
                                "market_id": "1",
                                "active": True,
                                "config": {"name": "BTC/USDC", "unlocked": True},
                            }
                        ]
                    }
                },
                "/v1/orderbook": {
                    "data": {
                        "bids": [{"price": "100.1", "quantity": "2.1"}],
                        "asks": [{"price": "100.2", "quantity": "3.2"}],
                    }
                },
            }
        )
    )
    bullet = BulletScraper(
        FakeHTTP(
            {
                "/depth": {
                    "bids": [["100.1", "2.1"]],
                    "asks": [["100.2", "3.2"]],
                }
            }
        )
    )

    books = [
        await binance.fetch_bbo("BTC/USDT"),
        await bybit.fetch_bbo("BTC/USDT"),
        await hyperliquid.fetch_bbo("BTC"),
        await lighter.fetch_bbo("BTC"),
        await rise.fetch_bbo("BTC/USDC"),
        await bullet.fetch_bbo("BTC-USD"),
    ]

    assert all(book.bid_price == Decimal("100.1") for book in books)
    assert all(book.bid_size == Decimal("2.1") for book in books)
    assert all(book.ask_price == Decimal("100.2") for book in books)
    assert all(book.ask_size == Decimal("3.2") for book in books)
    assert books[0].quote_currency is QuoteCurrency.USDT
    assert all(book.quote_currency is QuoteCurrency.USDC for book in books[2:])


async def test_orderbook_poll_stores_the_book_and_records_a_failure_without_raising() -> None:
    stored, runs = [], []
    target = OrderBookTarget("binance_perp", "BTC/USDT")

    async def fetch_bbo(symbol):
        return TopOfBook(Exchange.BINANCE, symbol, QuoteCurrency.USDT, datetime(2026, 8, 6, 12, tzinfo=timezone.utc),
                         Decimal("100.00"), Decimal("2.5"), Decimal("100.02"), Decimal("3.0"))

    async def empty_book(symbol):
        raise RuntimeError("empty book")

    async def write(records):
        stored.extend(records)
        return len(records)

    storage = SimpleNamespace(write_orderbook_snapshots=write, record_job_run=lambda *run: runs.append(run[:5]))
    for fetch in (fetch_bbo, empty_book):
        scraper = SimpleNamespace(market_type_for=lambda _: MarketType.PERP, fetch_bbo=fetch)
        await run_poll(scrape_orderbook, scraper, storage, FakeNotifier(), {}, target)
    assert runs == [(target.job_id, "ok", 1, 1, None), (target.job_id, "fail", 0, 0, "RuntimeError('empty book')")]
    [row] = stored
    assert (row.exchange, row.market_type, row.symbol) == (Exchange.BINANCE, MarketType.PERP, "BTC/USDT")
    assert (row.bid_price, row.bid_size, row.ask_price, row.ask_size) == tuple(map(Decimal, ("100", "2.5", "100.02", "3")))


def test_orderbook_config_builds_one_target_per_market(tmp_path) -> None:
    config = tmp_path / "symbols.toml"
    config.write_text(
        """
[venues.binance_spot]
intervals = ["1m"]
orderbook = true
orderbook_poll_seconds = 45

[assets.BTC]
binance_spot = "BTC/USDT"
"""
    )

    *_, orderbooks = load_targets(read_symbols(config))

    assert orderbooks == [OrderBookTarget("binance_spot", "BTC/USDT", 45)]
