from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any


from data_collection.exchanges.qfex import QfexScraper
from fakes import FakeHTTP


def qfex(path: str, body: dict[str, Any]) -> QfexScraper:
    """A scraper that is answered at `path`, if the request is pinned to a contract."""
    def answer(sent: dict[str, str]) -> dict[str, Any]:
        assert sent.get("api_version") == QfexScraper.API_VERSION
        return body
    return QfexScraper(FakeHTTP({path: answer}))


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def window(start: datetime, rate: float | None) -> dict[str, Any]:
    return {"symbol": "AAPL-USD", "intervalMinutes": 60, "windowStart": iso(start), "rate": rate}


async def test_settled_funding_is_keyed_by_payment_time_and_waits_five_minutes():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    scraper = qfex("/funding/AAPL-USD", {"data": [
        window(now - timedelta(hours=3), -3.1e-07),
        window(now - timedelta(hours=2), 0.00001),
        window(now - timedelta(hours=1), None),
        window(now - timedelta(minutes=3), 0.00002),  # paid three minutes ago
    ]})

    rows = await scraper.fetch_funding("AAPL-USD", now - timedelta(days=1))

    # QFEX's windowStart is the payment time; a settlement counts once five
    # minutes old, and rates are exact fractions even in exponent form.
    assert [(row.ts, row.rate) for row in rows] == [
        (now - timedelta(hours=3), Decimal("-3.1E-7")),
        (now - timedelta(hours=2), Decimal("0.00001")),
    ]
    assert {row.interval_hours for row in rows} == {1}


def contract(ticker: str, **changes: Any) -> dict[str, Any]:
    return {
        "ticker_id": ticker, "target_currency": "USD", "funding_interval_minutes": 60,
        "open_interest": "10", "open_interest_usd": "1000", "index_price": "100",
        "last_price": "101", "target_volume": "5000",
        "funding_rate": "0.00005", "next_funding_rate": "0.00002", **changes,
    }


async def test_current_funding_and_open_interest_follow_qfex_definitions():
    scraper = qfex("/md/contracts", {"data": [
        contract("GOLD-USD"),
        contract("CXMT-CNY", target_currency="CNY"),
        contract("HALF-USD", funding_interval_minutes=30),
    ]})

    rows = {row.symbol: row for row in await scraper.fetch_liquidity(
        ["GOLD-USD", "CXMT-CNY", "HALF-USD", "UNLISTED-USD"])}

    gold = rows["GOLD-USD"]
    # The next settlement's predicted rate, not the last one.
    assert (gold.current_funding_rate, gold.funding_interval_hours) == (Decimal("0.00002"), 1)
    assert gold.next_funding_at.minute == 0 and gold.next_funding_at > gold.ts
    # Open interest is valued at the index, as QFEX values it, not the last trade.
    assert gold.mark_price == gold.index_price == Decimal("100")
    assert (gold.open_interest, gold.volume_24h) == (Decimal("10"), Decimal("5000"))
    # Local-currency markets would mix KRW or CNY volume with USD.
    assert "CXMT-CNY" not in rows and "UNLISTED-USD" not in rows
    # An interval of part of an hour cannot be expressed in whole hours.
    assert rows["HALF-USD"].current_funding_rate is None


async def test_top_of_book_skips_emptied_levels():
    scraper = qfex("/md/orderbook/AAPL-USD", {
        "ticker_id": "AAPL-USD", "timestamp": 1_793_448_190_015,
        "bids": [["100.2", "0"], ["100.1", "2"], ["99", "5"]],
        "asks": [["100.3", "0"], ["100.4", "1"]],
    })

    book = await scraper.fetch_bbo("AAPL-USD")

    assert (book.bid_price, book.bid_size) == (Decimal("100.1"), Decimal("2"))
    assert (book.ask_price, book.ask_size) == (Decimal("100.4"), Decimal("1"))
    assert book.ts == datetime.fromtimestamp(1_793_448_190.015, tz=timezone.utc)


async def test_venue_volume_is_the_last_24_whole_hours():
    scraper = qfex("/defillama/metrics", {"data": [
        {"intervalMinutes": 60, "windowStart": iso(datetime.now(timezone.utc)), "dailyVolumeUSD": 20.5}] * 24})

    assert await scraper.fetch_venue_volume() == {"spot": None, "perp": Decimal("492.0")}
    [(_, sent)] = scraper.http.calls
    begin, end = (datetime.fromisoformat(sent[side]) for side in ("fromISO", "toISO"))
    assert end - begin == timedelta(days=1) and (end.minute, end.second) == (0, 0)
    assert int(sent["interval"]) == 3_600 * 10**9
