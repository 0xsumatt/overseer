from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from core.enums import Exchange, MarketType, QuoteCurrency
from core.models import TopOfBook
from core.symbols import read_symbols
from fakes import FakeNotifier
from scheduler.jobs import run_poll, scrape_orderbook
from scheduler.targets import OrderBookTarget, load_targets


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
