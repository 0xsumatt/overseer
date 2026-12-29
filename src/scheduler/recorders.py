"""Records of what the exchanges do not keep themselves, so that cannot be
fetched again later: every market's price, funding and open interest, whole
order books, the rules each venue sets, and when each one was down (migration
028; README, "Time-limited data").

They cover every market a venue lists, not only the assets in symbols.toml. The
fifth, the 1-minute flow of every Hyperliquid and Lighter market, comes from
their trade streams (scheduler/streams.py)."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

from core.depth import market_book
from core.models import MarketSnapshot
from data_collection.base import BaseExchangeScraper
from data_collection.uptime import Uptime
from scheduler.jobs import JobOutcome, _alert_venue_errors, _record_and_alert, _sweep_outcome
from scheduler.notify import DiscordNotifier
from scheduler.targets import EveryBookTarget, EveryMarketTarget
from storage.writers import Storage

log = logging.getLogger("scheduler")

# A sweep of a venue's books takes this share of the time between sweeps, one
# market at a time, so its other reads there are never held up behind it.
SWEEP_SHARE = 0.6
# Rules that change on most markets this many hours running are not rules: the
# venue has put a moving figure among them (BaseExchangeScraper.MOVING).
MOVING_AFTER = 3


async def scrape_every_market(
    scraper: BaseExchangeScraper, storage: Storage, target: EveryMarketTarget
) -> tuple[int, int]:
    records = [MarketSnapshot.of(reading) for reading in await scraper.fetch_liquidity_all()]
    if not records:
        raise RuntimeError(f"{target.venue} listed no markets")
    return len(records), await storage.write_market_snapshots(records)


async def scrape_every_book(
    scraper: BaseExchangeScraper, storage: Storage, target: EveryBookTarget
) -> tuple[int, int]:
    """Each book is stored as it is read, so a restart loses only the rest. A few
    that cannot be read are logged and left out; most of them is a failure."""
    symbols = [market.symbol for market in await scraper.fetch_markets()]
    if not symbols:
        raise RuntimeError(f"{target.venue} listed no markets")
    written = 0
    unread: list[str] = []
    for symbol in symbols:
        try:
            levels = await scraper.fetch_book(symbol)
            book = market_book(scraper.exchange, symbol, datetime.now(timezone.utc), levels)
            written += await storage.write_market_books([book])
        except Exception as exc:
            unread.append(f"{symbol}: {exc!r}")
        await asyncio.sleep(target.poll_seconds * SWEEP_SHARE / len(symbols))
    if len(unread) > len(symbols) / 2:
        raise RuntimeError(f"{len(unread)} of {len(symbols)} books unread, first {unread[0]}")
    if unread:
        log.warning("%s: %d of %d books unread, first %s", target.job_id, len(unread), len(symbols), unread[0])
    return len(symbols) - len(unread), written


async def run_rules(
    scrapers: Mapping[str, BaseExchangeScraper], storage: Storage, notifier: DiscordNotifier,
    state: dict[str, str], venues: Sequence[str],
) -> None:
    """Read every venue's rules and store the ones that changed."""
    job_id = "rules:hourly"
    ran_at = datetime.now(timezone.utc)
    read = changed = 0
    stored: list[str] = []
    errors: dict[str, str] = {}
    for venue in venues:
        try:
            rules = await scrapers[venue].fetch_rules()
            if not rules:
                raise RuntimeError(f"{venue} published no markets")
            new = await storage.write_market_rules(venue, ran_at, rules)
        except Exception as exc:
            log.exception("rules check failed: %s", venue)
            errors[venue] = repr(exc)
            continue
        stored.append(venue)
        read += len(rules)
        changed += new
        hours = int(state.get(f"{job_id}:{venue}", 0)) + 1 if new > len(rules) / 2 else 0
        state[f"{job_id}:{venue}"] = str(hours)
        if hours >= MOVING_AFTER:
            errors[venue] = (f"the rules of {new} of {len(rules)} markets changed again, {hours} hours running: "
                             "a figure that moves is among them, to add to MOVING in its reader")
    _alert_venue_errors("rules", list(venues), errors, notifier, state)
    outcome = _sweep_outcome(job_id, stored, read, changed,
                             [f"{venue}: {error}" for venue, error in errors.items()], ran_at)
    _record_and_alert(outcome, storage, notifier, state)


async def run_uptime(uptime: Uptime, storage: Storage, notifier: DiscordNotifier, state: dict[str, str]) -> None:
    """Store the minutes that have ended; one that cannot be stored is kept for
    the next run."""
    job_id = "uptime:minute"
    ran_at = datetime.now(timezone.utc)
    minutes = uptime.finished(ran_at)
    try:
        new_rows = await storage.write_uptime(minutes)
        uptime.forget(minutes)
        outcome = JobOutcome(job_id, "ok", len(minutes), new_rows, None, ran_at)
    except Exception as exc:
        log.exception("uptime write failed")
        outcome = JobOutcome(job_id, "fail", len(minutes), 0, repr(exc), ran_at)
    _record_and_alert(outcome, storage, notifier, state)
