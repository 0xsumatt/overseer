"""The assets the Funding page covers beyond symbols.toml (web/market_board.py), and the
recorded readings it takes them from."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
NOW = datetime.now(timezone.utc)


@pytest.fixture
async def recorded(database, ready_made):
    """What the site reads, and a way to add readings: (exchange, symbol, minutes ago,
    price, rate, hours between payments, open interest, 24h volume)."""
    for migration in ("016_venue_listings.sql", "028_time_limited_data.sql"):
        for table in re.findall(r"^CREATE TABLE.*?^\);", (MIGRATIONS / migration).read_text(), re.S | re.M):
            await database.execute(table)

    async def add(*readings: tuple) -> None:
        await database.executemany(
            "INSERT INTO market_snapshots (exchange, symbol, ts, mark_price, funding_rate, funding_interval_hours, "
            "open_interest, volume_24h) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            [(exchange, symbol, NOW - timedelta(minutes=minutes), *figures)
             for exchange, symbol, minutes, *figures in readings])

    ready_made.add = add
    return ready_made


async def test_every_market_is_its_newest_reading_under_the_name_its_exchange_gives(database, recorded) -> None:
    await recorded.add(
        ("bybit", "ON/USDT", 6, 50.0, 0.0002, 8, 90.0, 4e6), ("bybit", "ON/USDT", 1, 52.0, -0.0001, 8, 100.0, 5e6),
        ("bybit", "ON/USDT", 24 * 60 + 2, 48.0, 0.0, 8, 80.0, 1e6),
        ("binance", "ON/USDT", 2, 0.11, 0.0003, 4, None, 8e6),          # which gives no open interest
        ("hyperliquid", "xyz:ON", 3, 52.1, 0.0, 1, 10.0, 2e6),          # listed since the names were last read
        ("lighter", "GONE", 25, 1.0, 0.0001, 1, 5.0, 3e6),              # not listed any more
        ("bulk", "NEW-USD", 1, None, 0.0001, 1, 5.0, 3e6), ("rise", "HALT/USDC", 1, 2.0, None, 1, 5.0, 3e6),
    )
    await database.executemany("INSERT INTO venue_listings (venue, symbol, base, listed) VALUES ($1, $2, $3, true)", [
        ("bybit_spot", "ON/USDT", "a coin"), ("bybit_perp", "ON/USDT", "ONSEMI"), ("binance_perp", "ON/USDT", "ON")])
    rows = {(row["exchange"], row["symbol"]): row for row in recorded.store.every_market()}
    assert set(rows) == {("bybit", "ON/USDT"), ("binance", "ON/USDT"), ("hyperliquid", "xyz:ON")}
    figures = ("name", "mark_price", "rate", "interval_hours", "volume_24h", "oi_notional", "oi_delta_pct")
    assert [rows["bybit", "ON/USDT"][name] for name in figures] == [
        "ONSEMI", 52.0, pytest.approx(-0.0001), 8, 5e6, 5200.0, pytest.approx(25.0)]
    assert [rows["binance", "ON/USDT"][name] for name in ("name", "oi_notional", "oi_delta_pct")] == ["ON", None, None]
    assert rows["hyperliquid", "xyz:ON"]["name"] is None


async def test_an_untracked_assets_history_is_its_last_reading_in_each_step(recorded) -> None:
    hour = NOW.replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    at = lambda minutes: (NOW - hour).total_seconds() / 60 - minutes      # noqa: E731
    await recorded.add(
        ("bybit", "ADA/USDT", at(5), 2.0, 0.0001, 8, 100.0, 1.0), ("bybit", "ADA/USDT", at(55), 4.0, 0.0003, 4, 100.0, 1.0),
        ("bybit", "ADA/USDT", at(65), 4.0, 0.0005, 4, 100.0, 1.0),
        ("binance", "ADA/USDT", at(10), 2.0, 0.0002, 8, None, 1.0),
        ("bybit", "SUI/USDT", at(5), 9.0, 0.9, 8, 100.0, 1.0), ("okx", "ADA/USDT", at(5), 9.0, 0.9, 8, 100.0, 1.0),
        ("bybit", "ADA/USDT", 6 * 60, 9.0, 0.9, 8, 100.0, 1.0),
    )
    rows = recorded.store.market_history([("bybit", "ADA/USDT"), ("binance", "ADA/USDT")], hours=5, bucket_minutes=60)
    assert [(row["exchange"], row["ts"], round(row["rate"], 7), row["interval_hours"], row["oi_notional"]) for row in rows] == [
        ("binance", hour, 0.0002, 8, None),
        ("bybit", hour, 0.0003, 4, 300.0),
        ("bybit", hour + timedelta(hours=1), 0.0005, 4, 400.0),
    ]


async def test_what_a_market_is_on_comes_from_its_exchanges_newest_rules(database, recorded) -> None:
    async def rules(venue: str, symbol: str, days_ago: int, said: dict | None) -> None:
        await database.execute("INSERT INTO market_rules VALUES ($1, $2, $3, $4)", venue, symbol,
                               NOW - timedelta(days=days_ago), said and json.dumps(said))

    await rules("bybit_perp", "SOXL/USDT", 9, {"symbolType": "stock"})
    await rules("bybit_perp", "SOXL/USDT", 1, {"symbolType": "ETF"})
    await rules("binance_perp", "SOXL/USDT", 1, {"underlyingType": "EQUITY"})
    await rules("extended", "SOXL-USD", 1, {"category": "TradFi", "description": "Direxion Semiconductor Bull 3X"})
    await rules("binance_perp", "", 1, {"underlyingType": "the exchange's own"})
    await rules("bybit_perp", "GONE/USDT", 1, None)
    assert {(row["exchange"], row["symbol"], row["kind"], row["label"]) for row in recorded.store.market_kinds()} == {
        ("bybit", "SOXL/USDT", "ETF", None), ("binance", "SOXL/USDT", "EQUITY", None),
        ("extended", "SOXL-USD", "TradFi", "Direxion Semiconductor Bull 3X"),
    }


# -- the page's answer ---------------------------------------------------------------

@pytest.fixture
def listed(client, monkeypatch):
    """Adds markets to the demo's: (exchange, symbol, what the exchange says it is on,
    APR, 24h volume), each named by its symbol, at $1 as the demo's gold is, with $1M open."""
    store = client.application.extensions["read_storage"]
    markets, kinds = store.every_market, store.market_kinds

    def add(*added: tuple[str, str, str, float, float]) -> None:
        monkeypatch.setattr(store, "every_market", lambda: [*markets(), *(
            {"exchange": exchange, "symbol": symbol, "ts": NOW, "name": re.sub(r"^.*:|[/_-].*$", "", symbol),
             "mark_price": 1.0, "index_price": None, "rate": apr / 100 / 8760, "interval_hours": 1,
             "volume_24h": volume, "oi_notional": 1e6, "oi_delta_pct": None}
            for exchange, symbol, _, apr, volume in added)])
        monkeypatch.setattr(store, "market_kinds", lambda: [*kinds(), *(
            {"exchange": exchange, "symbol": symbol, "kind": kind, "label": None} for exchange, symbol, kind, *_ in added)])

    return add


def test_the_page_has_every_tracked_asset_and_what_else_trades_enough_on_two_exchanges(client, listed) -> None:
    listed(
        ("binance", "BUSY/USDT", "COIN", 5, 1e6), ("bybit", "BUSY/USDT", "", -9, 1e6), ("rise", "BUSY/USDC", "", 700, 1e3),
        ("binance", "HALF/USDT", "COIN", 5, 9e6), ("bybit", "HALF/USDT", "", 5, 0.9e6),
        ("hyperliquid", "xyz:ONE", "", 5, 9e6), ("hyperliquid", "io:ONE", "", 5, 9e6),      # two deployers, one exchange
    )
    page = client.get("/api/funding-markets").get_json()
    assert set(client.get("/api/funding").get_json()) <= set(page)
    assert "BUSY" in page and not {"HALF", "ONE"} & set(page)
    assert {row["venue_key"]: row["apr_pct"] for row in page["BUSY"]} == {"binance": 5, "bybit": -9, "rise": 700}
    # One asset under two names, and Binance, which gives no open interest, says so.
    pepe = {row["symbol"]: row for row in page["PEPE"]}
    assert set(pepe) == {"1000PEPE/USDT", "kPEPE", "kPEPE_USDC_PERP"} and len(page["PEPE"]) == 4
    assert [row["exchange"] for row in page["PEPE"] if "oi_notional" not in row] == ["binance"]


def test_a_stocks_dividend_is_flagged_by_its_date_or_guessed_from_what_a_funds_longs_were_paid(
        client, listed, monkeypatch) -> None:
    # On RISEx longs are paid 0.55% a day at the moment; what they were yesterday is below.
    stocks = {"FUND": "ETF", "SPIKE": "ETF", "OVER": "ETF", "QUIET": "ETF", "PAID": "ETF", "FIRM": "stock",
              "DATED": "stock", "FOREIGN": "KR_EQUITY", "STARTUP": "PREMARKET", "TOKEN": "COIN"}
    listed(*((exchange, f"{name}/USDT", kind, 10 if name == "OVER" else apr, 1e3 if name == "QUIET" else 1e6)
             for name, kind in stocks.items() for exchange, apr in (("rise", -200), ("backpack", 10))),
           *((exchange, f"{name}/USDT", "", 10, 1e6) for name in stocks for exchange in ("binance", "bybit")))
    store = client.application.extensions["read_storage"]
    midnight = NOW.replace(hour=0, minute=0, second=0, microsecond=0)
    # The calendar has the US companies, and two dividends: tomorrow's and yesterday's.
    dates = {"FIRM": None, "DATED": NOW.date() + timedelta(days=1), "PAID": NOW.date() - timedelta(days=1)}
    monkeypatch.setattr(store, "dividend_calendar", lambda asked, since: [
        {"stock": stock, "checked_at": NOW, "ex_date": ex_date, "per_share": 1}
        for stock, ex_date in dates.items() if stock in asked])
    # There longs got 2 bps an hour all yesterday, or for four hours of it.
    monkeypatch.setattr(store, "market_history", lambda markets, hours, bucket_minutes: [
        {"exchange": exchange, "symbol": symbol, "ts": midnight - timedelta(hours=hour), "rate": -0.0016, "interval_hours": 8}
        for exchange, symbol in markets if exchange == "rise" for hour in range(1, 5 if symbol == "SPIKE/USDT" else 25)])
    page = client.get("/api/funding-markets").get_json()
    assert {name: dividend for name in stocks if (dividend := page[name][0].get("dividend"))} == {
        "FUND": {"ex_date": None}, "DATED": {"ex_date": dates["DATED"].isoformat()}}


def test_history_is_what_was_paid_or_the_live_rate_where_that_is_not_collected(client, listed) -> None:
    listed(("backpack", "XAU_USDC_PERP", "", 5, 2e6), ("lighter", "XAU-2", "", 5, 9e6))    # gold is on Lighter already
    for path in ("funding", "liquidity"):
        gold, pepe = (client.get(f"/api/{path}-history-multi?asset={asset}&hours=24").get_json() for asset in ("XAU", "PEPE"))
        assert set(gold) == {row["venue_key"] for row in client.get("/api/funding-markets").get_json()["XAU"]}
        assert "bybit" in pepe and all([point["time"] for point in points] == sorted({point["time"] for point in points})
                                       for points in (*gold.values(), *pepe.values()))
        if path == "funding":
            assert {venue for venue, points in gold.items() if points[0]["kind"] == "reading"} == {"backpack"}
            assert {point["kind"] for points in pepe.values() for point in points} == {"reading"}


def test_the_picture_for_links_to_the_page_has_its_widest_differences_less_the_dividends(client, listed, monkeypatch) -> None:
    listed(*((exchange, f"{name}/USDT", "COIN", apr, volume) for name, *rates in (
        ("WIDE", ("binance", 900, 1e6), ("bybit", -900, 1e6), ("rise", 9000, 1e3)),         # hardly traded on RISEx
        ("NEXT", ("binance", -5, 1e6), ("bybit", 800, 1e6)),
    ) for exchange, apr, volume in rates))
    drawn = []
    monkeypatch.setattr("web.pictures.funding_picture", lambda *shown: drawn.append(shown) or b"")
    assert client.get("/funding/picture.png").mimetype == "image/png"
    [(assets, widest, _)] = drawn
    assert widest[:2] == [("WIDE", ("Binance", 900), ("Bybit", -900)), ("NEXT", ("Bybit", 800), ("Binance", -5))]
    page = client.get("/api/funding-markets").get_json()
    paying = {asset for asset, rows in page.items() if "dividend" in rows[0]}
    assert "NVDA" in paying and paying.isdisjoint(asset for asset, *_ in widest)
    assert assets == sum(sum(row.get("volume_24h", 0) >= 1e6 for row in rows) > 1 for rows in page.values()) > len(widest)
