"""What cannot be fetched again later (scheduler/recorders.py, migration 028)."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.depth import market_book
from core.enums import Exchange
from core.models import Listing, LiquiditySnapshot, MarketSnapshot, UptimeMinute
from core.symbols import read_symbols
from data_collection.exchanges.binance import BinanceFuturesScraper
from data_collection.exchanges.bybit import BybitPerpScraper
from data_collection.exchanges.extended import ExtendedScraper
from data_collection.exchanges.hyperliquid import HyperliquidXyzScraper
from data_collection.exchanges.lighter import LighterScraper
from data_collection.uptime import ANSWERED, FAILED, REFUSED, Uptime
from fakes import FakeHTTP, FakeNotifier
from scheduler.recorders import run_rules, run_uptime, scrape_every_book
from scheduler.targets import EveryBookTarget, load_recorder_targets
from storage.writers import Storage

NOW = datetime(2026, 12, 29, 16, 30, tzinfo=timezone.utc)
MIGRATION = Path(__file__).resolve().parents[1] / "migrations/028_time_limited_data.sql"


@pytest.fixture
async def recorded(database, storage):
    """The writer, on the migration's tables as plain ones: hypertables need
    TimescaleDB."""
    for table in re.findall(r"^CREATE TABLE.*?^\);", MIGRATION.read_text(), re.S | re.M):
        await database.execute(table)
    return storage


# -- order books -----------------------------------------------------------------

def test_a_whole_book_is_kept_best_first_without_emptied_or_distant_levels() -> None:
    book = market_book(Exchange.QFEX, "NVDA-USD", NOW, {
        # In no order, as Extended and others send them; QFEX lists emptied levels.
        "bid": [("99", "5"), ("99.9", "2"), ("99.5", "0.000"), ("89", "7"), ("90.5", "1")],
        "ask": [("111", "4"), ("100.1", "3"), ("109.9", "6")],
    })
    assert (book.bid_prices, book.bid_sizes) == ((99.9, 99.0, 90.5), (2.0, 5.0, 1.0))
    assert (book.ask_prices, book.ask_sizes) == ((100.1, 109.9), (3.0, 6.0))


def test_an_empty_side_stays_empty_and_a_very_wide_market_keeps_its_best_prices() -> None:
    one_sided = market_book(Exchange.RISE, "X/USDC", NOW, {"bid": [], "ask": [("10", "1"), ("12", "1")]})
    assert (one_sided.bid_prices, one_sided.ask_prices) == ((), (10.0,))
    nobody = market_book(Exchange.RISE, "X/USDC", NOW, {"bid": [], "ask": [("10", "0")]})
    assert (nobody.bid_prices, nobody.ask_prices) == ((), ())
    wide = market_book(Exchange.RISE, "X/USDC", NOW, {"bid": [("5", "1"), ("4", "1")], "ask": [("15", "1"), ("16", "1")]})
    assert (wide.bid_prices, wide.ask_prices) == ((5.0,), (15.0,))


async def test_an_unreadable_book_costs_only_itself_but_most_of_them_fail_the_sweep() -> None:
    stored = []

    class Venue:
        exchange = Exchange.BULK
        broken = {"B"}

        async def fetch_markets(self):
            return [Listing(symbol, symbol) for symbol in "ABC"]

        async def fetch_book(self, symbol):
            if symbol in self.broken:
                raise KeyError("levels")
            return {"bid": [("1", "1")], "ask": [("2", "1")]}

    async def write(records):
        stored.extend(record.symbol for record in records)
        return len(records)

    storage, target = SimpleNamespace(write_market_books=write), EveryBookTarget("bulk", poll_seconds=0)
    assert await scrape_every_book(Venue(), storage, target) == (2, 2)
    assert stored == ["A", "C"]
    venue = Venue()
    venue.broken = {"A", "B"}
    with pytest.raises(RuntimeError, match="2 of 3 books unread"):
        await scrape_every_book(venue, storage, target)


# -- rules -------------------------------------------------------------------------

async def test_rules_get_a_new_row_only_when_they_change(database, recorded) -> None:
    async def read(minutes: int, rules: dict) -> int:
        return await recorded.write_market_rules("rise", NOW + timedelta(minutes=minutes), rules)

    btc, eth = {"max_leverage": "50", "tiers": [{"cap": 1.0}, {"cap": 2}]}, {"max_leverage": "25"}
    assert await read(0, {"BTC/USDC": btc, "ETH/USDC": eth}) == 2
    # The same terms in another order, or a number written another way, are no change.
    assert await read(1, {"ETH/USDC": eth, "BTC/USDC": {"tiers": [{"cap": 1}, {"cap": 2.0}], "max_leverage": "50"}}) == 0
    assert await read(2, {"BTC/USDC": btc | {"max_leverage": "20"}, "ETH/USDC": eth}) == 1
    # A market no longer published says so once, and starts again if it returns.
    assert [await read(3, {"ETH/USDC": eth}), await read(4, {"ETH/USDC": eth})] == [1, 0]
    assert await read(5, {"BTC/USDC": btc, "ETH/USDC": eth}) == 1
    # Another venue's market of the same name is its own.
    assert await recorded.write_market_rules("bullet", NOW, {"ETH/USDC": eth}) == 1

    rows = await database.fetch(
        "SELECT seen_at, rules->>'max_leverage' FROM market_rules WHERE symbol = 'BTC/USDC' ORDER BY seen_at")
    assert [tuple(row) for row in rows] == [
        (NOW + timedelta(minutes=minute), leverage) for minute, leverage in ((0, "50"), (2, "20"), (3, None), (5, "50"))]


async def test_a_broken_venue_or_a_moving_figure_is_reported_and_other_rules_still_kept() -> None:
    kept: dict[str, dict] = {}

    class Venue:
        def __init__(self, read) -> None:
            self.fetch_rules = read

    async def write(venue, _seen_at, rules):
        changed = sum(kept.get(venue, {}).get(symbol) != terms for symbol, terms in rules.items())
        kept[venue] = rules
        return changed

    async def steady():
        return {symbol: {"max_leverage": 10} for symbol in "ABCD"}

    async def silent():
        return {}

    hour = 0

    async def moving():
        return {symbol: {"price": hour if symbol != "D" else 1} for symbol in "ABCD"}

    storage = Storage("")
    storage.write_market_rules = write
    notifier, state = FakeNotifier(), {}
    scrapers = {"bulk": Venue(steady), "rise": Venue(silent), "qfex": Venue(moving)}
    for hour in range(4):
        await run_rules(scrapers, storage, notifier, state, list(scrapers))
        assert notifier.failures == (["rules:rise"] if hour < 2 else ["rules:rise", "rules:qfex"])
    assert kept["bulk"] == await steady() and "rise" not in kept
    assert storage._job_runs["rules:hourly"].status == "ok"      # some venues beat none


async def test_lighter_rules_hold_still_while_its_prices_move() -> None:
    def details(price: float, **changes) -> dict:
        live = {"symbol": "BTC", "status": "active", "maintenance_margin_fraction": 120, "mark_price": str(price),
                "index_price": str(price), "last_trade_price": price, "open_interest": price / 7,
                # A $100m cap, sent in coins at the price of the moment.
                "open_interest_limit": f"{100_000_000 / price:.5f}", **changes}
        # A retired market can share its symbol, and come after it.
        return {"order_book_details": [live, {**live, "status": "inactive", "maintenance_margin_fraction": 999}]}

    http = FakeHTTP([details(48_151.1), details(51_234.7), details(51_234.7, maintenance_margin_fraction=240)])
    before, moved, changed = [await LighterScraper(http).fetch_rules() for _ in range(3)]
    assert before == moved
    assert before["BTC"]["open_interest_limit_usd"] == 100_000_000
    assert (before["BTC"]["maintenance_margin_fraction"], changed["BTC"]["maintenance_margin_fraction"]) == (120, 240)


# -- every market --------------------------------------------------------------------

async def test_binance_and_bybit_answer_for_every_market_at_once() -> None:
    def binance_market(symbol: str, **changes) -> dict:
        return {"symbol": symbol, "baseAsset": symbol[:-4], "quoteAsset": "USDT", "status": "TRADING",
                "contractType": "PERPETUAL", **changes}

    def mark(symbol: str, price: str) -> dict:
        return {"symbol": symbol, "markPrice": price, "indexPrice": price, "lastFundingRate": "-0.02",
                "nextFundingTime": 1_798_560_000_000}

    http = FakeHTTP({
        "/exchangeInfo": {"symbols": [binance_market("ICNTUSDT"), binance_market("NEWUSDT", status="PENDING_TRADING"),
                                      binance_market("OLDUSDT", status="SETTLING")]},
        "/premiumIndex": [mark("ICNTUSDT", "0.5"), mark("NEWUSDT", "1"), mark("OLDUSDT", "9")],
        # A market yet to open has no 24-hour figures: it is left out, alone.
        "/ticker/24hr": [{"symbol": "ICNTUSDT", "quoteVolume": "287000000"}, {"symbol": "OLDUSDT", "quoteVolume": "1"}],
        "/fundingInfo": [{"symbol": "ICNTUSDT", "fundingIntervalHours": 1}],
    })
    [row] = await BinanceFuturesScraper(http).fetch_liquidity_all()
    assert (row.symbol, row.current_funding_rate, row.funding_interval_hours) == ("ICNT/USDT", Decimal("-0.02"), 1)
    assert row.open_interest is None        # unknown, never zero
    assert len(http.calls) == 4

    def ticker(symbol: str, price: str) -> dict:
        return {"symbol": symbol, "openInterest": "10", "turnover24h": "1000", "markPrice": price, "indexPrice": price,
                "fundingRate": "0.0001", "fundingIntervalHour": "4", "nextFundingTime": "1798560000000"}

    def instruments(sent: dict) -> dict:
        names = ["BTWUSDT", "NEWUSDT"] if "status" not in sent else []
        return {"retCode": 0, "result": {"list": [
            {"symbol": name, "baseCoin": name[:-4], "quoteCoin": "USDT", "status": "Trading",
             "contractType": "LinearPerpetual"} for name in names]}}

    http = FakeHTTP({
        "/instruments-info": instruments,
        "/tickers": {"retCode": 0, "result": {"list": [
            ticker("BTWUSDT", "2"), ticker("NEWUSDT", ""), ticker("BTCUSDT-26MAR27", "50000")]}},
    })
    [row] = await BybitPerpScraper(http).fetch_liquidity_all()
    assert (row.symbol, row.open_interest, row.funding_interval_hours) == ("BTW/USDT", Decimal(10), 4)
    assert sum("/tickers" in url for url, _ in http.calls) == 1


async def test_delisted_markets_are_not_read_as_live_ones() -> None:
    context = {"openInterest": "5", "dayNtlVlm": "9", "markPx": "100", "oraclePx": "101", "funding": "0.00001"}
    http = FakeHTTP([[{"universe": [{"name": "xyz:NVDA"}, {"name": "xyz:GONE", "isDelisted": True}]}, [context, context]]])
    assert [row.symbol for row in await HyperliquidXyzScraper(http).fetch_liquidity_all()] == ["xyz:NVDA"]

    def market(name: str, status: str) -> dict:
        return {"name": name, "type": "PERPETUAL", "status": status, "collateralAssetName": "USD",
                "marketStats": {"markPrice": "2", "indexPrice": "2", "openInterestBase": "3", "dailyVolume": "4"}}

    http = FakeHTTP([{"status": "OK", "data": [market("ENA-USD", "ACTIVE"), market("OLD-USD", "DELISTED")]}])
    assert [row.symbol for row in await ExtendedScraper(http).fetch_liquidity_all()] == ["ENA-USD"]


def test_only_a_venue_whose_whole_books_we_can_read_may_record_them(tmp_path) -> None:
    config = tmp_path / "symbols.toml"
    config.write_text('[venues.qfex]\nevery_market = true\nevery_book = true\n[assets.X]\nqfex = "X-USD"\n')
    markets, books = load_recorder_targets(read_symbols(config))
    assert [t.job_id for t in (*markets, *books)] == ["markets:qfex", "books:qfex"]
    config.write_text('[venues.bybit_spot]\nevery_market = true\nevery_book = true\n[assets.X]\nbybit_spot = "X/USDT"\n')
    with pytest.raises(ValueError, match="lists no perps(.|\n)*no fetch_book"):
        load_recorder_targets(read_symbols(config))


# -- uptime --------------------------------------------------------------------------

async def test_uptime_is_counted_by_the_minute_and_kept_until_it_is_stored() -> None:
    uptime = Uptime()
    for outcome, ms in ((ANSWERED, 40), (ANSWERED, 60), (ANSWERED, 500), (FAILED, 20_000), (REFUSED, 5)):
        uptime.note(Exchange.BULK, "api", outcome, ms)
    uptime.note(Exchange.BULK, "stream", FAILED)
    now = datetime.now(timezone.utc)
    assert uptime.finished(now) == []            # the minute is not over
    later = now + timedelta(minutes=1)
    api, stream = uptime.finished(later)
    # How long a failure or a refusal took is not how fast the exchange answers.
    assert (api.tries, api.failed, api.refused, api.median_ms, api.slowest_ms) == (5, 1, 1, 60, 500)
    assert (stream.kind, stream.tries, stream.failed, stream.median_ms) == ("stream", 1, 1, None)

    uptime = Uptime()
    minute = (now - timedelta(minutes=5)).replace(second=0, microsecond=0)
    uptime._tallies[Exchange.BULK, "api", minute].tries[ANSWERED] = 3
    storage, down = Storage(""), True

    async def write(minutes):
        if down:
            raise OSError("database unavailable")
        return len(minutes)

    storage.write_uptime = write
    await run_uptime(uptime, storage, FakeNotifier(), {})
    assert [row.tries for row in uptime.finished(now)] == [3]
    down = False
    await run_uptime(uptime, storage, FakeNotifier(), {})
    assert uptime.finished(now) == []
    assert storage._job_runs["uptime:minute"].new_rows == 1


# -- storage -------------------------------------------------------------------------

async def test_every_record_fits_its_table(database, recorded) -> None:
    reading = LiquiditySnapshot(Exchange.BINANCE, "ICNT/USDT", NOW, None, Decimal("287000000"), Decimal("0.4999"),
                                Decimal(0), Decimal("-0.02"), 1)
    assert await recorded.write_market_snapshots([MarketSnapshot.of(reading)]) == 1
    row = await database.fetchrow("SELECT * FROM market_snapshots")
    assert row["mark_price"] == pytest.approx(0.4999) and row["funding_rate"] == pytest.approx(-0.02)
    # What the exchange did not say is not a zero, prices of zero among it.
    assert (row["open_interest"], row["index_price"], row["funding_interval_hours"]) == (None, None, 1)

    book = market_book(Exchange.RISE, "X/USDC", NOW, {"bid": [], "ask": [("10.5", "2"), ("10.75", "3")]})
    assert [await recorded.write_market_books([book]) for _ in range(2)] == [1, 0]
    row = await database.fetchrow("SELECT bid_prices, ask_prices, ask_sizes FROM market_books")
    assert tuple(row) == ([], [10.5, 10.75], [2.0, 3.0])

    minutes = [UptimeMinute(Exchange.QFEX, kind, NOW, 4, 1, 0, ms, ms) for kind, ms in (("api", 81.5), ("stream", None))]
    assert await recorded.write_uptime(minutes) == 2
    rows = await database.fetch("SELECT exchange, kind, median_ms FROM exchange_uptime ORDER BY kind")
    assert [tuple(row) for row in rows] == [("qfex", "api", 81.5), ("qfex", "stream", None)]
