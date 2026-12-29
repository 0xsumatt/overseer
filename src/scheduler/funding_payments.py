"""Alerts for the rare funding payment worth more than the trade that collects it
(core/funding_payments.py).

Payments land on the hour, so this looks once an hour, to speak five minutes before.
By then a rate has all but settled: in a week of Binance's large ones none halved or
reversed in the last five minutes, while one in four did in the last thirty. And
money need only be tied up for minutes. Every rate is read again first, and the order
books of any asset that could pay enough, so the sums are of that moment.

Discord hears of every payment leaving OVERSEER_FUNDING_ALERT_BPS after costs, and
people of those past the level they chose (scheduler/telegram_alerts.py). A dividend
is paid through funding too, and is taken off (core/dividends.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from core.asset_summary import QUOTE_SIZE, Quote, newest_capture, quotes
from core.dividends import WARNING, Dividends
from core.execution_fees import execution_listings
from core.execution_history import captured_fills, history_assets
from core.formats import bps, utc_minute
from core.funding_payments import Payment, best_payment, most_paid_bps
from core.price_gaps import HISTORY, stopped
from core.symbols import SymbolRegistry
from data_collection.exchanges.registry import REGISTRY
from data_collection.execution_reader import ExecutionReader, ReaderFailure
from scheduler.dividends import read_dividends, taken_off
from scheduler.jobs import JobOutcome, _record_and_alert
from scheduler.notify import Channel, DiscordNotifier, trade_link
from scheduler.telegram import LEVELS
from storage.writers import Storage

log = logging.getLogger("scheduler")

READ_SECONDS = 60                       # reading every rate takes about 40, most of it Binance's
FRESH = timedelta(minutes=10)           # an older rate or price is not today's news
MIN_OPEN_INTEREST_USD = 1_000_000       # a wild rate on a small market cannot take size


def venue_market(registry: SymbolRegistry, asset: str, venue: str) -> tuple[str, str]:
    """The (exchange, symbol) an asset trades as on one venue."""
    return REGISTRY[venue].exchange.value, execution_listings(registry, asset)[venue]


def described(dividends: Dividends, asset: str, at: datetime, payment: Payment, name: Callable[[str], str],
              bold: tuple[str, str]) -> str:
    """A payment in words, for a chat that writes bold and names venues its own way."""
    return "\n".join([
        f"{bold[0]}{asset} funding at {utc_minute(at)}: {bps(payment.left_bps)} left after costs{bold[1]}",
        f"Short on {name(payment.short)}, long on {name(payment.long)}: pays {bps(payment.pays_bps)}",
        f"{taken_off(payment, dividends.current(asset))} Close within a couple of minutes: prices soon give it back.",
        *([WARNING] if dividends.unsure(asset) else []),
    ])


async def rates_due(storage: Storage, registry: SymbolRegistry, at: datetime, now: datetime) -> dict[str, dict[str, float]]:
    """Asset -> venue -> the fraction its longs pay its shorts at `at`: 0 where the
    next payment is a later one, since the venue can still be the other side."""
    markets = {venue_market(registry, asset, venue): (asset, venue)
               for asset in history_assets(registry) for venue in execution_listings(registry, asset)}
    due: dict[str, dict[str, float]] = defaultdict(dict)
    for row in await storage.latest_current_funding_rows(now - FRESH):
        market = markets.get((row["exchange"], row["symbol"]))
        if market is None or float(row["oi_notional"] or 0) < MIN_OPEN_INTEREST_USD:
            continue
        asset, venue = market
        when = row["next_funding_at"]
        # BULK never says when, but pays every hour.
        pays = abs(when - at) < timedelta(minutes=1) if when else row["interval_hours"] == 1
        due[asset][venue] = float(row["rate"]) if pays else 0.0
    return due


async def prices_now(storage: Storage, reader: ExecutionReader, registry: SymbolRegistry, asset: str,
                     now: datetime) -> dict[str, Quote]:
    """Venue -> what trading there costs now, for those one can trade on. Falls back
    on the last stored capture if the exchanges cannot be read."""
    fills: list[Mapping[str, Any]] = list(await storage.recent_fills(asset, QUOTE_SIZE, now - HISTORY))
    listings = execution_listings(registry, asset)
    try:
        # The reader is synchronous, as for the scheduled captures (jobs.py).
        fills += captured_fills(asset, listings, await asyncio.to_thread(reader.capture, listings), QUOTE_SIZE)
    except ReaderFailure:
        log.warning("%s: live books unavailable, so using the last capture", asset)
    newest = newest_capture(fills)
    if not newest or newest[0]["ts"] < now - FRESH:
        return {}
    shut = stopped(fills, newest[0]["ts"])
    return {venue: quote for venue, quote in quotes(newest, registry.metadata(asset).asset_class).items()
            if quote.buy is not None and venue not in shut}


async def check_funding_payments(
    storage: Storage, notifier: DiscordNotifier, state: dict[str, str], registry: SymbolRegistry,
    reader: ExecutionReader, read_rates: Sequence[Callable[[], Awaitable[None]]], discord_bps: float,
    tell_people: Callable[[Mapping[str, Payment], datetime, Dividends], Awaitable[None]] | None = None,
) -> None:
    """Find what the coming hour's payments leave after costs, tell Discord of those
    leaving `discord_bps`, and pass them all to `tell_people`."""
    now = datetime.now(timezone.utc)
    at = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    # A payment has to bring more than it must leave, so most need no order books.
    worth_a_look = max(1.0, min(discord_bps, LEVELS[0]))
    found: dict[str, Payment] = {}
    dividends = Dividends(registry, now)
    looked, posted, error = 0, 0, None
    try:
        # An exchange slow to answer is judged on what it said minutes ago.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.gather(*(read() for read in read_rates)), READ_SECONDS)
        due = await rates_due(storage, registry, at, now)
        looked = len(due)
        # A dividend comes as funding, so these payments can be the first sign of one.
        coming = [dict(zip(("exchange", "symbol"), venue_market(registry, asset, venue)), ts=at, rate=rate)
                  for asset, rates in due.items() for venue, rate in rates.items()]
        dividends = await read_dividends(storage, registry, due, now, coming)
        for asset, rates in due.items():
            if most_paid_bps(rates) < worth_a_look:
                continue
            dividend = dividends.current(asset)
            if dividend is not None and dividend.per_share is None:
                log.info("%s: funding left out as a dividend", asset)
                continue
            prices = await prices_now(storage, reader, registry, asset, now)
            payment = best_payment(rates, prices)
            if payment is not None and dividend is not None:
                payment = replace(payment, dividend_bps=dividend.bps(prices[payment.short].mid))
            if payment is not None:
                found[asset] = payment
        for asset, payment in found.items():
            if payment.left_bps >= discord_bps:
                def linked(venue: str, asset: str = asset) -> str:
                    return trade_link(*venue_market(registry, asset, venue))

                await notifier.digest("📈 " + described(dividends, asset, at, payment, linked, ("**", "**")), Channel.FUNDING)
                posted += 1
    except Exception as exc:
        log.exception("funding payment check failed")
        error = repr(exc)
    _record_and_alert(JobOutcome("alert:funding-payments", "fail" if error else "ok", looked, posted, error, now),
                      storage, notifier, state)
    if tell_people is not None:
        await tell_people(found, at, dividends)
