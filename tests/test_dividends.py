from __future__ import annotations

import math
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from psycopg.conninfo import make_conninfo

from core.dividends import PAYMENTS_FOR, Dividend, Dividends, stock_symbols
from core.models import StockDividend
from core.symbols import SymbolConfigError, SymbolRegistry, read_symbols
from data_collection.exchanges.backpack import BackpackScraper
from fakes import FakeHTTP, FakeNotifier
from scheduler.dividends import run_dividends
from storage.queries import ReadStorage

REGISTRY = read_symbols("symbols.toml").registry
NOW = datetime(2026, 11, 10, 12, 1, tzinfo=timezone.utc)         # far from every date in symbols.toml
MIGRATION = Path(__file__).resolve().parents[1] / "migrations/029_dividends.sql"


def _paid(asset: str, venue: str, *payments: tuple[float, float], now: datetime = NOW) -> list[dict]:
    """Funding rows from (hours ago, bps its longs were paid)."""
    exchange = "hyperliquid" if venue.startswith("hyperliquid") else venue.removesuffix("_perp")
    return [{"exchange": exchange, "symbol": REGISTRY.listings(asset)[venue], "ts": now - timedelta(hours=ago),
             "rate": Decimal(str(-bps)) / 10_000} for ago, bps in payments]


def _hourly(bps: float, hours: int = 24) -> list[tuple[float, float]]:
    return [(hour, bps) for hour in range(hours)]


def _calendar(stock: str, *dividends: tuple[date, str], checked: datetime = NOW) -> list[dict]:
    """The rows for one stock the calendar covers."""
    return [{"stock": stock, "checked_at": checked, "ex_date": ex_date, "per_share": per_share and Decimal(per_share)}
            for ex_date, per_share in dividends or [(None, None)]]


# -- without a date: going by what longs were paid ---------------------------------------

@pytest.mark.parametrize(("paid", "guessed"), [
    # One big payment, or a day of small ones.
    (_paid("TQQQ", "bybit_perp", (4, 60)), 60),
    (_paid("EWY", "hyperliquid_xyz", *_hourly(1.7)), 40.8),
    (_paid("EWY", "hyperliquid_xyz", *_hourly(1.6)), None),
    # As much over more than a day is only steep funding, and so is as much between two exchanges.
    (_paid("KORU", "lighter", (30, 25), (5, 25)), None),
    (_paid("KORU", "lighter", (28, 25), (5, 25)), 50),
    (_paid("KORU", "binance_perp", (5, 25)) + _paid("KORU", "bybit_perp", (5, 25)), None),
    # A dividend is paid by those short, so being paid for that is something else.
    (_paid("KORU", "bybit_perp", (4, -90)), None),
    # It can go quiet for days before the dividend, but not for ever.
    (_paid("SAMSUNG", "bybit_perp", (71, 45), (47, 0), (23, 0)), 45),
    (_paid("SAMSUNG", "bybit_perp", (73, 45), (47, 0), (23, 0)), None),
    # Indices, coins and gold pay no dividend.
    (_paid("SP500", "hyperliquid_xyz", (4, 60)), None),
    (_paid("BTC", "bybit_perp", (4, 60)), None),
    (_paid("XAU", "bybit_perp", (4, 60)), None),
])
def test_a_stock_is_guessed_to_pay_when_one_exchange_paid_its_longs_a_lot_within_a_day(paid, guessed) -> None:
    asset = REGISTRY.asset_for(paid[0]["symbol"])
    asked_for = set(stock_symbols(REGISTRY, [asset]))
    dividends = Dividends(REGISTRY, NOW, payments=[row for row in paid if row["symbol"] in asked_for
                                                   and row["ts"] >= NOW - PAYMENTS_FOR])
    dividend = dividends.current(asset)
    assert (dividend and dividend.paid_bps) == (None if guessed is None else pytest.approx(guessed))
    # Nothing says how large it is, so it could be all of a gap.
    assert dividend is None or (dividend.ex_date, dividend.bps(100.0)) == (None, math.inf)


def test_a_company_the_calendar_covers_is_never_guessed_at_and_a_fund_still_is() -> None:
    paid = _paid("MSTR", "bybit_perp", (4, 60)) + _paid("TQQQ", "bybit_perp", (4, 60))

    def known(calendar: list[dict]) -> tuple:
        dividends = Dividends(REGISTRY, NOW, calendar, paid)
        return tuple((dividends.current(asset) is not None, dividends.unsure(asset)) for asset in ("MSTR", "TQQQ"))

    guessed, trusted = (True, True), (False, False)
    assert known([]) == (guessed, guessed)
    # It has every company's dividends, but only half of funds'.
    assert known(_calendar("MSTR") + _calendar("TQQQ")) == (trusted, guessed)
    # Nor is it trusted once it has not been read for days.
    for age, company in ((timedelta(hours=71), trusted), (timedelta(hours=73), guessed)):
        assert known(_calendar("MSTR", checked=NOW - age)) == (company, guessed)
    dividends = Dividends(REGISTRY, NOW)
    assert not any(dividends.unsure(asset) for asset in ("SP500", "BTC", "XAU"))


# -- with a date -------------------------------------------------------------------------

@pytest.mark.parametrize(("day", "counts"), [(6, False), (5, True), (1, True), (0, True), (-1, False)])
def test_a_dividend_counts_from_five_days_before_its_ex_date_to_the_end_of_it(day, counts) -> None:
    ex_date = date(2026, 12, 2)
    for hour in (0, 23):
        now = datetime(2026, 12, 2, hour, 30, tzinfo=timezone.utc) - timedelta(days=day)
        dividends = Dividends(REGISTRY, now, _calendar("NVDA", (ex_date, "0.25"), checked=now))
        assert dividends.current("NVDA") == (Dividend(ex_date, 0.25) if counts else None)
        # It is the next one until the day is over, and from however far off.
        assert dividends.next("NVDA") == (Dividend(ex_date, 0.25) if day >= 0 else None)


def test_its_size_is_what_it_accounts_for_and_several_close_together_add_up() -> None:
    soon, later, far = (NOW.date() + timedelta(days=days) for days in (1, 4, 90))
    dividends = Dividends(REGISTRY, NOW, _calendar("NVDA", (far, "9"), (later, "2.00"), (soon, "0.25")))
    assert dividends.next("NVDA") == Dividend(soon, 0.25)
    assert dividends.current("NVDA") == Dividend(soon, 2.25)
    assert dividends.current("NVDA").bps(150.0) == pytest.approx(150)


def test_dates_by_hand_have_no_size_and_explain_the_funding_around_them() -> None:
    ex_date = date(2027, 12, 14)
    assert REGISTRY.metadata("EWY").ex_dates[-1] == ex_date
    paid_at = datetime(2027, 12, 14, 1, tzinfo=timezone.utc)

    def on(now: datetime, *more: dict) -> Dividend | None:
        rows = _paid("EWY", "binance_perp", (0, 1157), (12, 60), now=paid_at)
        return Dividends(REGISTRY, now, payments=[row for row in [*rows, *more] if row["ts"] >= now - PAYMENTS_FOR]).current("EWY")

    assert on(paid_at + timedelta(hours=3)) == Dividend(ex_date) and Dividend(ex_date).bps(134.0) == math.inf
    # Once it is over, what it paid is no sign of another.
    after = datetime(2027, 12, 15, 0, 30, tzinfo=timezone.utc)
    assert on(after) is None
    # What was paid since then is.
    assert on(after + timedelta(hours=9), *_paid("EWY", "bybit_perp", (0, 45), now=after + timedelta(hours=8))).paid_bps == 45
    # The calendar's word on a date we have by hand adds its size.
    both = Dividends(REGISTRY, paid_at, _calendar("EWY", (ex_date, "12.462"), checked=paid_at))
    assert both.current("EWY") == Dividend(ex_date, 12.462)


@pytest.mark.parametrize("ex_dates", ["2027-12-14", ["2027-12-14"], [datetime(2027, 12, 14)]])
def test_a_date_by_hand_that_is_not_one_stops_the_scheduler_from_starting(ex_dates) -> None:
    metadata = {"family": "traditional", "asset_class": "equity", "group": "etfs", "label": "EWY"}
    config = {"assets": {"EWY": {"lighter": "EWY"}}, "asset_metadata": {"EWY": metadata | {"ex_dates": ex_dates}}}
    with pytest.raises(SymbolConfigError, match="ex_dates must be a list of dates"):
        SymbolRegistry.from_config(config)


# -- the calendar ------------------------------------------------------------------------

def _action(stock: str, ex_date: str, cash: str, kind: str = "CashDividend") -> dict:
    return {"kind": kind, "symbol": f"{stock}.US", "exDate": ex_date, "cashPerShare": cash, "currency": "USD"}


def _backpack(actions: list[dict]) -> BackpackScraper:
    return BackpackScraper(FakeHTTP({
        "/securities": [{"asset": "COST.US", "name": "Costco"}, {"asset": "AMD.US", "name": "AMD"}],
        "/stocks/corporateActions": actions}))


@pytest.fixture
async def calendar(database, storage):
    await database.execute(MIGRATION.read_text())
    schema = await database.fetchval("SELECT current_schema")
    web = ReadStorage(make_conninfo(os.environ["TEST_DATABASE_URL"], options=f"-csearch_path={schema}"), max_size=1)

    async def read(since: date) -> set[tuple]:
        """What the alerts and the web pages each read back, which is the same."""
        stocks = ["COST", "AMD", "EWY"]
        alerts, pages = await storage.dividend_calendar(stocks, since), web.dividend_calendar(stocks, since)
        rows = {(row["stock"], row["ex_date"], row["per_share"]) for row in alerts}
        assert rows == {(row["stock"], row["ex_date"], row["per_share"]) for row in pages} and len(alerts) == len(rows)
        return rows

    yield SimpleNamespace(storage=storage, read=read)
    web._pool.close()


async def test_the_calendar_is_read_stored_and_read_back(calendar) -> None:
    scraper = _backpack([
        # A special dividend on the day of an ordinary one is paid with it.
        _action("COST", "2026-11-24", "1.30"), _action("COST", "2026-11-24", "30", "SpecialDividend"),
        _action("COST", "2027-02-12", "1.30"),
        {"kind": "ForwardSplit", "symbol": "AMD.US", "effectiveDate": "2026-11-20", "ratio": {"from": "1", "to": "8"}}])
    stocks, sizes = await scraper.fetch_dividends()
    assert stocks == ["COST", "AMD"]
    assert sizes == {("COST", date(2026, 11, 24)): Decimal("31.30"), ("COST", date(2027, 2, 12)): Decimal("1.30")}

    runs: list[tuple] = []
    calendar.storage.record_job_run = lambda *run: runs.append(run)
    for new in (2, 0):
        await run_dividends(scraper, calendar.storage, FakeNotifier(), {})
        assert runs.pop()[:4] == ("dividends:hourly", "ok", 2, new)
    february = ("COST", date(2027, 2, 12), Decimal("1.30"))
    assert await calendar.read(date(2026, 11, 24)) == {
        ("COST", date(2026, 11, 24), Decimal("31.30")), february, ("AMD", None, None)}
    assert await calendar.read(date(2026, 11, 25)) == {february, ("AMD", None, None)}

    # An empty answer is a fault there, not the end of dividends.
    await run_dividends(_backpack([]), calendar.storage, FakeNotifier(), {})
    assert runs.pop()[1] == "fail"
    assert february in await calendar.read(date(2026, 11, 25))


async def test_a_dividend_moved_or_called_off_is_dropped_after_a_day(calendar) -> None:
    def dividend(ex_date: date, seen_at: datetime, per_share: str = "1.30") -> StockDividend:
        return StockDividend("COST", ex_date, Decimal(per_share), seen_at)

    first, moved = date(2027, 2, 12), date(2027, 2, 19)
    await calendar.storage.write_dividends(["COST"], [dividend(first, NOW)], NOW)
    for hours, left in ((23, {first, moved}), (25, {moved})):
        later = NOW + timedelta(hours=hours)
        await calendar.storage.write_dividends(["COST"], [dividend(moved, later, "1.35")], later)
        assert {ex_date for _, ex_date, _ in await calendar.read(NOW.date())} == left
