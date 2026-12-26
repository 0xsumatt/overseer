"""The wrong-price alarm: loud about another market's price, silent about honest gaps."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from core.symbols import VenueIdentity
from fakes import FakeNotifier
from scheduler.notify import Channel
from scheduler.wrong_prices import JOB_ID, Price, WrongPriceMonitor, check_wrong_prices

T0 = datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc)
USUAL = {"BTC": 46_000.0, "SOL": 58.0, "ETH": 1_500.0}
VENUES = ("binance", "bybit", "extended", "hyperliquid")


class Registry:
    def asset_for(self, symbol: str) -> str | None:
        return symbol

    def venue_identity(self, exchange: str, symbol: str) -> VenueIdentity:
        return VenueIdentity(exchange, exchange.capitalize())


def candle(exchange: str, asset: str, minute: int, close: float, low: float, high: float) -> Price:
    return Price(exchange, "perp", asset, "candle", T0 + timedelta(minutes=minute), close, low, high)


def run(until: int, wrong: dict[tuple[str, int], float], venues=VENUES) -> list[tuple[int, str]]:
    """The posts, with the minute of each, while every venue stores its usual
    candle but Extended the `wrong` price for that asset and minute."""
    monitor, posts = WrongPriceMonitor(Registry()), []  # type: ignore[arg-type]
    for now in range(until):
        stored = [
            candle(venue, asset, minute, price, price * .999, price * 1.001)
            for minute in range(max(0, now - 12), now + 1)
            for asset, usual in USUAL.items()
            for venue in venues
            for price in [wrong.get((asset, minute), usual) if venue == "extended" else usual]
        ]
        posts += [(now, post) for post in monitor.observe(stored, T0 + timedelta(minutes=now, seconds=20))]
    return posts


def test_honest_gaps_wicks_and_wide_books_stay_silent() -> None:
    monitor = WrongPriceMonitor(Registry())  # type: ignore[arg-type]
    stored = [
        candle("binance", "BTC", 0, 46_000, 27_000, 46_010),       # two wicks to 40% below at once
        candle("bybit", "BTC", 0, 46_000, 27_500, 46_010),
        candle("extended", "BTC", 0, 49_210, 49_200, 49_220),      # 7% above, as its EWY has been
        Price("rise", "perp", "BTC", "order book", T0, 38_050, 30_000, 46_100),
    ]
    assert monitor.observe(stored, T0 + timedelta(minutes=5)) == []


def test_another_markets_price_alerts_once_then_clears_after_ten_quiet_minutes() -> None:
    (alerted, alert), (cleared, clear) = run(40, {("BTC", 3): 81.68, ("BTC", 4): 81.68})
    assert alerted == 6                          # three minutes on: the next poll could have rewritten it
    assert "**Extended**" in alert and "**BTC** candle at 14:03 UTC: 81.680, others about 46,000.0" in alert
    assert cleared == 17
    assert "23 Dec 14:03 to 23 Dec 14:04 UTC: 2, for BTC." in clear


def test_markets_joining_an_incident_share_one_post() -> None:
    posts = run(40, {("BTC", 3): 81.68, ("SOL", 5): 1_500.0, ("ETH", 7): 58.0})
    assert [minute for minute, _ in posts] == [6, 16, 20]
    assert "**SOL**" in posts[1][1] and "**ETH**" in posts[1][1] and "**BTC**" not in posts[1][1]
    assert "BTC, ETH, SOL" in posts[2][1]


def test_a_lasting_mistake_is_posted_once_and_does_not_hide_the_next() -> None:
    split = {("SOL", minute): 580.0 for minute in range(3, 200)}      # ten times the others from then on
    assert [minute for minute, _ in run(200, split)] == [6]
    posts = run(200, split | {("BTC", 100): 81.68})
    assert [minute for minute, _ in posts] == [6, 103] and "**BTC**" in posts[1][1]


def test_two_prices_cannot_tell_which_is_wrong() -> None:
    assert run(30, {("BTC", 3): 81.68}, venues=("binance", "extended")) == []


async def test_stored_candles_books_and_marks_are_all_judged(database, storage) -> None:
    ts = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=5)
    await database.execute("""
        CREATE TABLE ohlcv (exchange text, market_type text, symbol text, interval text, ts timestamptz,
                            close numeric, low numeric, high numeric);
        CREATE TABLE orderbook_snapshots (exchange text, market_type text, symbol text, ts timestamptz,
                                          bid_price numeric, ask_price numeric);
        CREATE TABLE liquidity (exchange text, symbol text, ts timestamptz, mark_price numeric)""")
    for venue in VENUES:
        def price(asset: str) -> float:
            return 1.0 if (venue, asset) in {("extended", "BTC"), ("bybit", "SOL"), ("binance", "ETH")} else USUAL[asset]
        await database.execute("INSERT INTO ohlcv VALUES ($1, 'spot', 'BTC', '1m', $2, $3, $3, $3)", venue, ts, price("BTC"))
        await database.execute("INSERT INTO orderbook_snapshots VALUES ($1, 'perp', 'SOL', $2, $3, $3)", venue, ts, price("SOL"))
        await database.execute("INSERT INTO liquidity VALUES ($1, 'ETH', $2, $3)", venue, ts, price("ETH"))

    notifier, state = FakeNotifier(), {}
    await check_wrong_prices(storage, notifier, state, WrongPriceMonitor(Registry()))  # type: ignore[arg-type]

    assert set(notifier.channels) == {Channel.ERRORS} and state == {JOB_ID: "ok"}
    said = "\n".join(notifier.messages)
    for expected in ("**Extended** has", "**BTC** spot candle", "**Bybit** has", "**SOL** order book",
                     "**Binance** has", "**ETH** mark price"):
        assert expected in said


async def test_an_alarm_that_cannot_read_prices_is_reported_itself(storage) -> None:
    notifier, state = FakeNotifier(), {}
    # No tables here, so the read fails.
    await check_wrong_prices(storage, notifier, state, WrongPriceMonitor(Registry()))  # type: ignore[arg-type]
    assert state == {JOB_ID: "fail"} and notifier.failures == [JOB_ID] and notifier.messages == []
