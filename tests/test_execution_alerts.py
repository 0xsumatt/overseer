from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from core.enums import Exchange, MarketType, QuoteCurrency
from core.models import TopOfBook
from core.symbols import SymbolRegistry
from data_collection.base import Capability
from data_collection.exchanges.binance import BinanceFuturesScraper
from data_collection.exchanges.bullet import BulletScraper
from data_collection.exchanges.bybit import BybitPerpScraper
from data_collection.exchanges.extended import ExtendedScraper
from data_collection.exchanges.hyperliquid import HyperliquidScraper
from data_collection.exchanges.lighter import LighterScraper
from data_collection.exchanges.risex import RiseScraper
from scheduler.jobs import (
    DislocationConfirmation,
    UsdcUsdtQuoteCache,
    check_dislocations,
)
from fakes import FakeHTTP, FakeNotifier
from scheduler.notify import Channel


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
    extended = ExtendedScraper(
        FakeHTTP(
            {
                "/orderbook": {
                    "status": "OK",
                    "data": {
                        "bid": [{"price": "100.1", "qty": "2.1"}],
                        "ask": [{"price": "100.2", "qty": "3.2"}],
                    },
                }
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
        await extended.fetch_bbo("BTC-USD"),
        await rise.fetch_bbo("BTC/USDC"),
        await bullet.fetch_bbo("BTC-USD"),
    ]

    assert all(book.bid_price == Decimal("100.1") for book in books)
    assert all(book.bid_size == Decimal("2.1") for book in books)
    assert all(book.ask_price == Decimal("100.2") for book in books)
    assert all(book.ask_size == Decimal("3.2") for book in books)
    assert books[0].quote_currency is QuoteCurrency.USDT
    assert all(book.quote_currency is QuoteCurrency.USDC for book in books[2:])


class FakeBookScraper:
    capabilities = frozenset({Capability.BBO})
    market_type = MarketType.PERP

    def __init__(self, exchange: Exchange, quote: QuoteCurrency, book: TopOfBook) -> None:
        self.exchange = exchange
        self.quote_currency = quote
        self.book = book
        self.calls = 0

    @classmethod
    def market_type_for(cls, _: str) -> MarketType:
        return cls.market_type

    async def fetch_bbo(self, _: str) -> TopOfBook:
        self.calls += 1
        return self.book


def bbo(exchange: Exchange, symbol: str, quote: QuoteCurrency, *levels: str) -> TopOfBook:
    return TopOfBook(exchange, symbol, quote, datetime.now(timezone.utc), *map(Decimal, levels))


class Spread:
    """BTC funding 142% APR apart on Binance and Hyperliquid, checked as the scheduler does."""

    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc)
        self.settlement = self.now + timedelta(hours=1)
        market = {"next_funding_at": self.settlement, "oi_notional": Decimal("5000000")}
        self.rows = [
            {"exchange": "binance", "symbol": "BTC/USDT", "rate": Decimal("0.0005"), "interval_hours": 8, **market},
            {"exchange": "hyperliquid", "symbol": "BTC", "rate": Decimal("-0.0001"), "interval_hours": 1, **market},
        ]
        self.notifier = FakeNotifier()
        self.state: dict[str, str] = {}
        self.registry = SymbolRegistry.from_config(
            {"assets": {"BTC": {"binance_perp": "BTC/USDT", "hyperliquid": "BTC"}}})
        self.venues = {
            "binance_perp": FakeBookScraper(Exchange.BINANCE, QuoteCurrency.USDT, bbo(
                Exchange.BINANCE, "BTC/USDT", QuoteCurrency.USDT, "100", "2", "101", "3")),
            "hyperliquid": FakeBookScraper(Exchange.HYPERLIQUID, QuoteCurrency.USDC, bbo(
                Exchange.HYPERLIQUID, "BTC", QuoteCurrency.USDC, "99", "4", "99.5", "5")),
        }
        self.confirmation = DislocationConfirmation(timedelta(minutes=10))

    async def latest_current_funding_rows(self, since: datetime) -> list[dict[str, Any]]:
        return [row for row in self.rows if row["ts"] >= since]

    async def get(self) -> tuple[TopOfBook, bool]:
        """The USDC/USDT quote."""
        return bbo(Exchange.BINANCE, "USDC/USDT", QuoteCurrency.USDT, "1.001", "1000000", "1.002", "1000000"), False

    def rates(self, *rates: str) -> None:
        for row, rate in zip(self.rows, rates):
            row["rate"] = Decimal(rate)

    async def at(self, *minutes: int) -> None:
        """One fresh snapshot of both rates, and a check, at each minute."""
        for minute in minutes:
            for row in self.rows:
                row["ts"] = self.now + timedelta(minutes=minute)
            await check_dislocations(
                self, self.notifier, self.state, self.registry, 25, 1_000_000,  # type: ignore[arg-type]
                self.venues, self, self.confirmation,  # type: ignore[arg-type]
            )

    @property
    def books_read(self) -> list[int]:
        return [venue.calls for venue in self.venues.values()]


async def test_dislocation_requires_sustained_rates_before_fetching_books() -> None:
    spread = Spread()
    # A one-snapshot spike does not alert or spend BBO requests.
    await spread.at(0, 0)
    assert spread.notifier.messages == [] and spread.books_read == [0, 0]

    # Dropping below the threshold resets the candidate.
    spread.rates("0.00001", "0.000001")
    await spread.at(5)

    # A wide spread with different next settlements is not a candidate.
    spread.rates("0.0005", "-0.0001")
    spread.rows[1]["next_funding_at"] = spread.settlement + timedelta(hours=1)
    await spread.at(10)
    assert spread.notifier.messages == [] and spread.books_read == [0, 0]

    # Three aligned fresh snapshots spanning ten minutes confirm the opportunity.
    spread.rows[1]["next_funding_at"] = spread.settlement
    await spread.at(15, 20, 25)
    assert spread.books_read == [1, 1]
    [alert] = spread.notifier.messages
    assert "current funding spread 142.3% APR confirmed for 10m" in alert
    assert f"settles {spread.settlement:%d %b %H:%M UTC}" in alert
    assert "**SHORT**" in alert and "**LONG**" in alert
    assert "bid 100.000 × 2.000 | ask 101.000 × 3.000 USDT" in alert
    assert "bid 99.099 × 4.000 | ask 99.699 × 5.000 USDT" in alert
    assert "USDC/USDT 1.001000 / 1.002000" in alert
    assert "Gross entry edge: +30.1 bps" in alert
    assert "Fees and slippage beyond displayed size excluded" in alert
    assert spread.state == {"dislocation:BTC": "wide"}

    spread.rates("0.00001", "0.000001")
    await spread.at(30)
    assert len(spread.notifier.messages) == 2
    assert "current funding spread narrowed" in spread.notifier.messages[1]
    assert spread.notifier.channels == [Channel.FUNDING, Channel.FUNDING]
    assert spread.state == {"dislocation:BTC": "ok"}


async def test_spread_alerts_ignore_markets_below_the_open_interest_floor() -> None:
    spread = Spread()
    # A sustained 142% APR spread against a $400k market never alerts or fetches books.
    spread.rows[1]["oi_notional"] = Decimal("400000")
    await spread.at(0, 5, 10, 15)
    assert spread.notifier.messages == [] and spread.books_read == [0, 0]

    # The same spread confirms once both markets clear the floor...
    spread.rows[1]["oi_notional"] = Decimal("2000000")
    await spread.at(40, 45, 50)
    assert len(spread.notifier.messages) == 1
    assert "current funding spread 142.3% APR confirmed for 10m" in spread.notifier.messages[0]

    # ...and ends, saying why, when one falls back below it.
    spread.rows[1]["oi_notional"] = Decimal("600000")
    await spread.at(55)
    assert len(spread.notifier.messages) == 2
    assert "open interest fell below $1M" in spread.notifier.messages[1]
    assert spread.state == {"dislocation:BTC": "ok"}


class FlakySpotScraper:
    capabilities = frozenset({Capability.BBO})

    def __init__(self, book: TopOfBook) -> None:
        self.book = book
        self.calls = 0

    async def fetch_bbo(self, _: str) -> TopOfBook:
        self.calls += 1
        if self.calls > 1:
            raise RuntimeError("temporary failure")
        return self.book


async def test_fx_cache_uses_recent_quote_when_refresh_fails() -> None:
    now = datetime.now(timezone.utc)
    book = TopOfBook(
        Exchange.BINANCE,
        "USDC/USDT",
        QuoteCurrency.USDT,
        now,
        Decimal("1.001"),
        Decimal("1000000"),
        Decimal("1.002"),
        Decimal("1000000"),
    )
    scraper = FlakySpotScraper(book)
    cache = UsdcUsdtQuoteCache(
        scraper,  # type: ignore[arg-type]
        fresh_for=timedelta(0),
        fallback_for=timedelta(minutes=5),
    )

    first, first_cached = await cache.get()
    second, second_cached = await cache.get()

    assert first is book and first_cached is False
    assert second is book and second_cached is True
    assert scraper.calls == 2
