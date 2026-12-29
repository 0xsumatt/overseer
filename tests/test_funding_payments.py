from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from core.asset_summary import Quote, base_taker_bps
from core.enums import Exchange
from core.execution import BookLevel, DepthBook
from core.execution_fees import execution_listings
from core.funding_payments import best_payment, most_paid_bps
from data_collection.exchanges.registry import REGISTRY
from data_collection.execution_reader import ReaderBusy
from fakes import FakeNotifier, undated_registry
from scheduler import funding_payments as payments_module
from scheduler.funding_payments import check_funding_payments
from scheduler.main import build_scheduler
from scheduler.notify import Channel
from scheduler.targets import LiquidityTarget


def _quote(cost_bps: float) -> Quote:
    """A price of 100 that costs `cost_bps` to open and close at."""
    return Quote(mid=100, gap_bps=0, buy=100 * (1 + cost_bps / 20_000), sell=100 * (1 - cost_bps / 20_000))


# -- the sum -------------------------------------------------------------------------------

def test_the_pair_is_the_one_with_most_left_after_costs_not_the_biggest_payment() -> None:
    # Longs are paid 40 bps on Bybit and 30 on Hyperliquid; shorts 1 on Lighter.
    rates = {"bybit_perp": -0.0040, "hyperliquid": -0.0030, "lighter": 0.0001}
    prices = {"bybit_perp": _quote(14), "hyperliquid": _quote(2), "lighter": _quote(1)}
    assert most_paid_bps(rates) == pytest.approx(41)
    best = best_payment(rates, prices)
    assert (best.short, best.long) == ("lighter", "hyperliquid")
    assert (best.pays_bps, best.cost_bps, best.left_bps) == (pytest.approx(31), pytest.approx(3), pytest.approx(28))
    # An exchange without a price cannot be traded on, however well it pays.
    assert best_payment(rates, {"lighter": _quote(1)}) is None


@pytest.mark.parametrize(("rates", "pays"), [
    # Bullet keeps a twentieth of a payment, from whoever is paid and whoever pays.
    ({"bullet": -0.0100, "lighter": 0.0}, 95.0),
    ({"bullet": -0.0010, "bybit_perp": -0.0100}, 100 - 10.5),
    # Phoenix and QFEX may pay only for the minutes held, so that is not counted on...
    ({"phoenix": -0.0100, "lighter": 0.0}, 0.0),
    ({"qfex": 0.0100, "lighter": 0.0}, 0.0),
    # ...but what they would charge is.
    ({"phoenix": -0.0010, "bybit_perp": -0.0100}, 100 - 10),
])
def test_only_what_an_exchange_will_surely_pay_is_counted(rates, pays) -> None:
    assert most_paid_bps(rates) == pytest.approx(pays)


# -- the check before each hour --------------------------------------------------------------

class World:
    """What the exchanges say and what is stored, as the scheduler sees them."""

    def __init__(self) -> None:
        self.registry = undated_registry()
        self.now = datetime.now(timezone.utc)
        self.hour = (self.now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
        self.rates: list[dict] = []
        self.settled: list[dict] = []
        self.calendar: list[dict] = []
        self.stored: dict[str, list[dict]] = defaultdict(list)
        self.spreads: dict[str, float] = defaultdict(lambda: 1.0)     # venue -> its live book's, in bps
        self.reads: list[list[str]] = []
        self.reachable = True
        self.runs: list[tuple] = []
        self.notifier, self.state = FakeNotifier(), {}
        self.people: list[tuple] = []

    # storage
    async def latest_current_funding_rows(self, since: datetime) -> list[dict]:
        return [row for row in self.rates if row["ts"] >= since]

    async def recent_fills(self, asset: str, notional_usd: int, since: datetime) -> list[dict]:
        return [row for row in self.stored[asset] if row["ts"] >= since]

    async def settled_funding(self, symbols: list[str], since: datetime) -> list[dict]:
        return [row for row in self.settled if row["symbol"] in symbols and row["ts"] >= since]

    async def dividend_calendar(self, stocks: list[str], since: date) -> list[dict]:
        return [row for row in self.calendar if row["stock"] in stocks]

    def record_job_run(self, *run) -> None:
        self.runs.append(run)

    # the exchanges
    def capture(self, listings: dict[str, str]) -> dict:
        """Books that fill $50K at the spread, and more only far away."""
        self.reads.append(list(listings))
        if not self.reachable:
            raise ReaderBusy
        now = datetime.now(timezone.utc)

        def side(venue: str, sign: int) -> tuple[BookLevel, ...]:
            best = Decimal(100 * (1 + sign * self.spreads[venue] / 20_000))
            return BookLevel(best, Decimal(500)), BookLevel(best * (1 + sign * Decimal("0.1")), Decimal("1000000"))

        return {"books": [DepthBook(venue, "X", "USD", now, side(venue, -1), side(venue, 1), fee_factor=Decimal(1))
                          for venue in listings],
                "errors": {}, "fx": {"rates": {"USD": "1"}}, "completed_at": now}

    # a scenario
    def rate(self, asset: str, venue: str, bps: float, *, hours: int = 1, due: datetime | None = None,
             open_interest: float = 5e6, minutes_old: float = 1, says_when: bool = True) -> None:
        """What a venue's longs pay its shorts at the next payment, which is the
        coming hour's unless `due` says otherwise."""
        self.rates.append({
            "exchange": REGISTRY[venue].exchange.value, "symbol": execution_listings(self.registry, asset)[venue],
            "ts": self.now - timedelta(minutes=minutes_old), "rate": Decimal(str(bps)) / 10_000,
            "interval_hours": hours, "oi_notional": open_interest,
            "next_funding_at": (due or self.hour) if says_when else None})

    def paid(self, asset: str, venue: str, bps: float, *, hours_ago: float) -> None:
        """A payment a venue has made to those long."""
        self.settled.append({"exchange": REGISTRY[venue].exchange.value,
                             "symbol": execution_listings(self.registry, asset)[venue],
                             "ts": self.now - timedelta(hours=hours_ago), "rate": Decimal(str(-bps)) / 10_000})

    def captured(self, asset: str, *venues: str, minutes_ago: float, price: float = 100.0, spread: float = 1.0) -> None:
        self.stored[asset] += [
            {"ts": self.now - timedelta(minutes=minutes_ago), "venue": venue, "side": side, "status": "ok",
             "average_price_usd": price * (1 + sign * spread / 20_000), "fee_factor": 1.0}
            for venue in venues for side, sign in (("buy", 1), ("sell", -1))]

    async def check(self, *read_rates, discord_bps: float = 5) -> list[str]:
        async def tell_people(payments, at, dividends) -> None:
            self.people.append((payments, at))

        await check_funding_payments(self, self.notifier, self.state, self.registry, self, read_rates,
                                     discord_bps, tell_people)
        return self.notifier.messages


async def test_a_payment_worth_more_than_its_trade_is_told_with_what_it_leaves() -> None:
    world = World()
    world.rate("SOL", "binance_perp", 0, hours=4)
    world.rate("SOL", "bybit_perp", -101, hours=4)
    world.spreads |= {"binance_perp": 2.0, "bybit_perp": 3.0}
    (post,) = await world.check()
    fees = 2 * (base_taker_bps("binance_perp", "crypto", 1) + base_taker_bps("bybit_perp", "crypto", 1))
    costs = 5 + fees
    assert post.split("\n") == [
        f"📈 **SOL funding at {world.hour:%H:%M} UTC: {101 - costs:.1f} bps left after costs**",
        "Short on [binance](https://www.binance.com/en/futures/SOLUSDT), "
        "long on [bybit](https://www.bybit.com/trade/usdt/SOLUSDT): pays 101.0 bps",
        f"Costs of {costs:.1f} bps are taken off. Close within a couple of minutes: prices soon give it back."]
    assert world.notifier.channels == [Channel.FUNDING]
    ((payments, at),) = world.people
    assert at == world.hour and payments["SOL"].left_bps == pytest.approx(101 - costs, abs=0.01)
    assert world.runs[0][:4] == ("alert:funding-payments", "ok", 1, 1)


async def test_only_payments_landing_at_the_coming_hour_count() -> None:
    world = World()
    later = world.hour + timedelta(hours=5)
    world.rate("BTC", "binance_perp", -300, hours=8, due=later)        # not yet, though it can be the other side
    world.rate("BTC", "bybit_perp", -300, hours=8, says_when=False)    # eight-hourly, and does not say when
    world.rate("BTC", "hyperliquid", -300, open_interest=4e5)          # too small to take size
    world.rate("BTC", "lighter", -300, minutes_old=11)                 # nobody has read it lately
    world.rate("BTC", "bulk", -60, says_when=False)                    # pays hourly and never says when
    (post,) = await world.check()
    assert re.search(r"long on \[bulk\].*: pays 60\.0 bps", post)
    assert "[binance]" in post or "[bybit]" in post


async def test_rates_are_read_again_first_and_books_only_where_a_payment_could_be_worth_it() -> None:
    world = World()
    for asset in ("BTC", "ETH", "SOL"):
        world.rate(asset, "lighter", 0)
        world.rate(asset, "bybit_perp", -2)

    async def sol_has_moved() -> None:
        world.rates[-1]["rate"] = Decimal("-0.0080")

    (post,) = await world.check(sol_has_moved)
    assert post.startswith("📈 **SOL") and "pays 80.0 bps" in post
    assert world.reads == [list(execution_listings(world.registry, "SOL"))]


async def test_an_exchange_that_hangs_does_not_hold_the_alert_up(monkeypatch) -> None:
    monkeypatch.setattr(payments_module, "READ_SECONDS", 0.05)
    world = World()
    world.rate("SOL", "lighter", 0)
    world.rate("SOL", "bybit_perp", -80)
    assert len(await asyncio.wait_for(world.check(asyncio.Event().wait), 5)) == 1


async def test_costs_are_those_of_the_moment_or_else_of_the_last_capture() -> None:
    world = World()
    world.rate("SOL", "lighter", 0)
    world.rate("SOL", "bybit_perp", -40)
    world.captured("SOL", "lighter", "bybit_perp", minutes_ago=3)
    world.spreads["bybit_perp"] = 60.0                  # its book has just emptied
    assert await world.check() == []
    world.reachable = False
    assert len(await world.check()) == 1                # three minutes old is better than silence
    world.stored.clear()
    world.captured("SOL", "lighter", "bybit_perp", minutes_ago=12)
    assert len(await world.check()) == 1                # twelve is not


async def test_a_market_that_is_shut_cannot_be_traded_on() -> None:
    world = World()
    world.rate("SOL", "lighter", 0)
    world.rate("SOL", "bybit_perp", -80)
    for step in range(7):
        world.captured("SOL", "bybit_perp", minutes_ago=5 * step + 2)
        world.captured("SOL", "lighter", minutes_ago=5 * step + 2, price=100 + step)
    assert await world.check() == []


async def test_a_dividend_is_not_a_payment_to_collect() -> None:
    world = World()
    # Its own dividend: this payment is the first sign of it.
    world.rate("SAMSUNG", "binance_perp", 0, hours=4)
    world.rate("SAMSUNG", "bybit_perp", -101, hours=8)
    # Longs were paid a dividend's worth two days ago, and it is still to come.
    world.rate("KORU", "lighter", 0)
    world.rate("KORU", "bybit_perp", 60)
    world.paid("KORU", "bybit_perp", 55, hours_ago=50)
    assert await world.check() == [] and world.people == [({}, world.hour)]
    assert world.reads == [] and world.runs[0][:4] == ("alert:funding-payments", "ok", 2, 0)

    # Other stocks can be worth it, with a warning.
    world.rate("NVDA", "lighter", 0)
    world.rate("NVDA", "bybit_perp", -30)
    (post,) = await world.check()
    assert post.startswith("📈 **NVDA") and post.endswith("\nCheck for a dividend first: whoever is short pays it.")


@pytest.mark.parametrize(("per_share", "said"), [
    (None, "Costs of {costs:.1f} bps are taken off."),
    ("0.16", "Costs of {costs:.1f} bps and a 16.0 bps dividend on {day} are taken off."),
    ("0.60", None),
])
async def test_a_dividend_with_a_date_is_taken_off_a_payment(per_share, said) -> None:
    world = World()
    ex_date = world.now.date() + timedelta(days=1)
    world.calendar = [{"stock": "NVDA", "checked_at": world.now, "per_share": per_share, "ex_date": per_share and ex_date}]
    world.rate("NVDA", "lighter", 0)
    world.rate("NVDA", "bybit_perp", -60)
    posts = await world.check()
    ((payments, _),) = world.people
    payment = payments["NVDA"]
    assert payment.left_bps == pytest.approx(60 - payment.cost_bps - float(per_share or 0) * 100, abs=0.01)
    if said is None:
        assert posts == [] and payment.left_bps < 0
    else:
        said = said.format(costs=payment.cost_bps, day=f"{ex_date:%-d %b}")
        assert posts[0].split("\n")[2:] == [f"{said} Close within a couple of minutes: prices soon give it back."]


async def test_a_payment_that_leaves_too_little_is_for_the_people_who_asked_and_not_discord() -> None:
    world = World()
    world.rate("SOL", "lighter", 0)
    world.rate("SOL", "bybit_perp", -30)
    assert await world.check(discord_bps=25) == []
    ((payments, _),) = world.people
    assert 5 < payments["SOL"].left_bps < 25


async def test_a_check_that_fails_says_so_and_recovers() -> None:
    world = World()
    world.rate("SOL", "lighter", 0)
    world.rate("SOL", "bybit_perp", -80)
    working, world.recent_fills = world.recent_fills, None
    assert await world.check() == []
    assert world.notifier.failures == ["alert:funding-payments"] and world.people == [({}, world.hour)]
    world.recent_fills = working
    messages = await world.check()
    assert len(messages) == 2 and messages[-1] == "recovered alert:funding-payments"


def test_the_check_runs_in_the_last_minutes_before_every_hour() -> None:
    scheduler = build_scheduler(
        {"lighter": SimpleNamespace(exchange=Exchange.LIGHTER)}, None, None, {}, [], [],
        [LiquidityTarget("lighter", ("BTC",))], [], undated_registry(), None, None)
    trigger = scheduler.get_job("alert:funding-payments").trigger
    noon = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
    runs = [trigger.get_next_fire_time(None, noon + timedelta(hours=hour)) for hour in range(3)]
    left = [noon + timedelta(hours=hour + 1) - run for hour, run in enumerate(runs)]
    assert all(timedelta(minutes=3) <= wait <= timedelta(minutes=8) for wait in left)
