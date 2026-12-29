from __future__ import annotations

import asyncio
import logging
import signal
import zlib
from datetime import datetime, timedelta, timezone
from functools import partial

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from core.config import settings
from core.execution_history import HISTORY_INTERVAL_SECONDS, history_assets
from core.symbols import SymbolRegistry, read_symbols
from data_collection.defillama import DEFILLAMA_TVL, DefiLlamaTvl
from data_collection.exchanges.registry import LIQUIDATION_STREAM_REGISTRY, REGISTRY, STREAM_REGISTRY
from data_collection.positions.hyperliquid import HyperliquidPositions
from data_collection.positions.lighter import LighterPositions
from data_collection.execution_reader import ExecutionReader
from data_collection.uptime import Uptime
from scheduler.capture import SettlementCapture
from scheduler.dividends import run_dividends
from scheduler.jobs import (
    POSITION_SNAPSHOT_SECONDS,
    check_funding_units,
    post_digest,
    run_execution_history,
    run_lighter_accounts,
    run_poll,
    run_positions,
    run_tvl,
    run_usual_costs,
    run_venue_volume,
    scrape_funding,
    scrape_liquidity,
    scrape_ohlcv,
    scrape_orderbook,
)
from scheduler.funding_payments import check_funding_payments
from scheduler.listings import run_listings
from scheduler.notify import Channel, DiscordNotifier
from scheduler.price_gaps import PriceGapMonitor, check_price_gaps
from scheduler.recorders import run_rules, run_uptime, scrape_every_book, scrape_every_market
from scheduler.streams import run_stream
from scheduler.targets import (
    load_liquidation_targets, load_recorder_targets, load_stream_targets, load_targets,
)
from scheduler.telegram import AlertBot, Telegram
from scheduler.telegram_alerts import PersonalAlerts
from scheduler.wrong_prices import WrongPriceMonitor, check_wrong_prices
from storage.writers import Storage

log = logging.getLogger("overseer.scheduler")


def _jitter(poll_seconds: int) -> int:
    return max(2, min(15, poll_seconds // 6))


# Hourly funding jobs start over this many seconds rather than all at once: with
# a candle and a book a minute besides, two minutes would pass Hyperliquid's limit.
FUNDING_SPREAD_SECONDS = 600


def _offset(job_id: str, window: int) -> int:
    """A delay within `window` seconds, fixed per job. Without it every job of a
    kind first runs one period after a start, all together (347 minute jobs
    within 10 s), and they stay bunched for hours."""
    return zlib.crc32(job_id.encode()) % window


def _add_job(sched: AsyncIOScheduler, job_id: str, run, trigger, *args, **options) -> None:
    sched.add_job(run, trigger, args, id=job_id, name=job_id, replace_existing=True, **options)


def build_scheduler(
    scrapers, storage, notifier, state,
    ohlcv_targets, funding_targets, liquidity_targets, orderbook_targets,
    registry: SymbolRegistry, execution_reader: ExecutionReader, tvl: DefiLlamaTvl,
    personal: PersonalAlerts | None = None, *,
    every_market=(), every_book=(), uptime: Uptime | None = None,
) -> AsyncIOScheduler:
    sched = AsyncIOScheduler(
        job_defaults={
            "coalesce": True,          # collapse missed runs into one on resume
            "misfire_grace_time": 30,  # tolerate a late start without skipping
            "max_instances": 1,        # never overlap a slow run with the next
        }
    )
    add = partial(_add_job, sched)
    # all polling target kinds schedule identically: one interval job per target
    now = datetime.now(timezone.utc)
    for scrape, targets in (
        (scrape_ohlcv, ohlcv_targets),
        (scrape_liquidity, liquidity_targets),
        (scrape_orderbook, orderbook_targets),
        # What the exchanges do not keep (scheduler/recorders.py), from every
        # market of theirs; the rules and uptime below are the rest of it.
        (scrape_every_market, every_market),
        (scrape_every_book, every_book),
    ):
        for t in targets:
            add(t.job_id, run_poll, IntervalTrigger(
                    seconds=t.poll_seconds, jitter=_jitter(t.poll_seconds),
                    start_date=now + timedelta(seconds=_offset(t.job_id, t.poll_seconds)),
                ), scrape, scrapers[t.venue], storage, notifier, state, t)
    if every_market:
        # Hourly, though rules seldom change: a limit cut in a fall is often
        # back within the day. Only a change is stored.
        add("rules:hourly", run_rules, IntervalTrigger(hours=1, start_date=now + timedelta(seconds=90)),
            scrapers, storage, notifier, state, [t.venue for t in every_market])
    if uptime is not None:
        add("uptime:minute", run_uptime, IntervalTrigger(seconds=60), uptime, storage, notifier, state)
    if "backpack" in scrapers:
        # Whose calendar of US stocks' dividends this is. A fund's can be announced
        # as late as the evening before.
        add("dividends:hourly", run_dividends, IntervalTrigger(hours=1, start_date=now + timedelta(seconds=45)),
            scrapers["backpack"], storage, notifier, state)
    # Settlements land on the hour (8-hourly venues too), so settled funding is
    # read hourly: from 30 s past, giving venues time to publish, plus however
    # long the venue takes to finalise, spread over ten minutes. The live rate
    # comes with the liquidity snapshots.
    for t in funding_targets:
        delay = (30 + int(scrapers[t.venue].SETTLED_AFTER.total_seconds())
                 + _offset(t.job_id, FUNDING_SPREAD_SECONDS))
        add(t.job_id, run_poll, CronTrigger(minute=delay // 60, second=delay % 60, timezone="UTC"),
            scrape_funding, scrapers[t.venue], storage, notifier, state, t)
    # once-a-day heartbeat-to-Discord (no-op if no webhook configured)
    add("digest:daily", post_digest, CronTrigger(hour=8, minute=0, timezone="UTC"), storage, notifier)
    # venue-wide 24h volume sweep — once daily, sequential across every venue
    # that declares the capability (see scrape_venue_volume). 00:37 UTC: off
    # the top of the hour, matching the dashboard's "first sweep" copy.
    add("venue_volume:daily", run_venue_volume, CronTrigger(hour=0, minute=37, timezone="UTC"),
        scrapers, storage, notifier, state)
    # What each venue lists, once a day: tracked assets newly listed where not
    # configured, configured markets dropped and, on Mondays, untracked assets
    # spreading across exchanges (scheduler/listings.py). Reports only.
    add("listings:daily", run_listings, CronTrigger(hour=6, minute=20, timezone="UTC"),
        scrapers, storage, notifier, state, registry)
    # Venue TVL from DefiLlama every 15 minutes, so each daily update is seen
    # within 15 minutes and checked against the trailing high: a sharp fall can
    # mean an exploit or a run.
    tvl_exchanges = sorted({s.exchange for s in scrapers.values()} & DEFILLAMA_TVL.keys())
    if tvl_exchanges:
        add("tvl:defillama", run_tvl, IntervalTrigger(seconds=900, jitter=30),
            tvl, tvl_exchanges, storage, notifier, state,
            settings.tvl_drop_pct, settings.tvl_drop_hours)
    if funding_targets:
        # A venue whose resting crypto funding rate sits a whole factor from the
        # other venues' has a unit error, not a market (core/funding_units.py).
        add("alert:funding-units", check_funding_units, IntervalTrigger(seconds=300),
            storage, notifier, state, registry)
    # A stored price far from the same asset's everywhere else is a mistake, not a
    # market (scheduler/wrong_prices.py).
    add("alert:wrong-prices", check_wrong_prices, IntervalTrigger(seconds=60),
        storage, notifier, state, WrongPriceMonitor(registry))
    # A perpetual leaving its usual place among the venues' prices for 10
    # minutes, from the stored best bids and asks (scheduler/price_gaps.py).
    if orderbook_targets:
        add("alert:price-gaps", check_price_gaps, IntervalTrigger(seconds=60),
            storage, notifier, PriceGapMonitor(registry))
    # Cheapest-venue history: a fixed clock, so "cheapest X% of the time" is not
    # "X% of the times someone had the page open". The assets take turns through
    # the interval: the venues never see them all at once.
    compared = history_assets(registry)
    for turn, asset in enumerate(compared):
        add(f"execution:{asset}", run_execution_history, IntervalTrigger(
                seconds=HISTORY_INTERVAL_SECONDS,
                start_date=now + timedelta(seconds=60 + turn * HISTORY_INTERVAL_SECONDS / len(compared))),
            execution_reader, storage, notifier, state, registry, asset,
            personal.prices_read if personal else None)
    # Is the coming hour's funding worth more, anywhere, than the trade that
    # collects it (scheduler/funding_payments.py)? Reading every venue's rates
    # first takes most of a minute, so people hear five minutes before.
    if liquidity_targets:
        read_rates = [partial(run_poll, scrape_liquidity, scrapers[t.venue], storage, notifier, state, t)
                      for t in liquidity_targets]
        add("alert:funding-payments", check_funding_payments,
            CronTrigger(minute=54, second=0, timezone="UTC"),
            storage, notifier, state, registry, execution_reader, read_rates,
            settings.funding_alert_bps, personal.payments_found if personal else None)
    # What those captures usually cost, worked out hourly so that no visitor to
    # the asset pages waits for it, and first soon after a start.
    add("usual_costs:hourly", run_usual_costs,
        IntervalTrigger(hours=1, start_date=now + timedelta(seconds=30)),
        storage, notifier, state, compared)
    return sched


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Two INFO lines per job run (~1M a day); missed and skipped runs still warn.
    logging.getLogger("apscheduler").setLevel(logging.WARNING)

    storage = Storage(settings.database_url)
    await storage.connect()

    notifier = DiscordNotifier(settings.discord_webhook_url, channels={
        Channel.ERRORS: settings.discord_errors_webhook_url,
        Channel.FUNDING: settings.discord_funding_webhook_url,
        Channel.LISTINGS: settings.discord_listings_webhook_url,
    })
    log.info("discord notifications: default %s; %s", "on" if settings.discord_webhook_url else "off",
             ", ".join(f"{c} {notifier.webhook_for(c)}" for c in Channel))

    # Read and validate the config once, every target kind up front: any error
    # raises here and the process exits loudly rather than starting up half
    # configured.
    symbols = read_symbols(settings.symbols_file)
    targets = load_targets(symbols)
    stream_targets = load_stream_targets(symbols)
    liquidation_targets = load_liquidation_targets(symbols)
    every_market, every_book = load_recorder_targets(symbols)
    log.info(
        "loaded %d ohlcv + %d funding + %d liquidity + %d orderbook targets, %d stream(s) and "
        "%d liquidation stream(s), every market of %d venue(s) and every book of %d from %s",
        *map(len, targets), len(stream_targets), len(liquidation_targets),
        len(every_market), len(every_book), symbols.path,
    )

    uptime = Uptime()

    def open_scraper(venue: str):
        scraper = REGISTRY[venue]()
        scraper.http.watch = partial(uptime.note, scraper.exchange, "api")
        return scraper

    # one scraper instance per venue, shared across every target kind.
    scrapers = {venue: open_scraper(venue) for venue in {t.venue for kind in targets for t in kind}}

    def scraper_for(venue: str):
        """The venue's one REST scraper, created on first need, so streams and
        account jobs share its rate limiter with the polling."""
        if venue not in scrapers:
            scrapers[venue] = open_scraper(venue)
        return scrapers[venue]

    state: dict[str, str] = {}      # job_id -> last status, for edge-triggered alerts
    # Captures come one asset at a time all round the interval, so each venue's
    # market list is kept that long rather than read again for every few.
    execution_reader = ExecutionReader(metadata_ttl=HISTORY_INTERVAL_SECONDS)
    tvl = DefiLlamaTvl()
    # People's own alerts, where a Telegram bot is set up to take and send them.
    telegram = bot = personal = None
    if settings.telegram_bot_token:
        telegram = Telegram(settings.telegram_bot_token)
        bot = AlertBot(telegram, storage, symbols.registry)
        personal = PersonalAlerts(bot, storage, notifier, state, symbols.registry)
    sched = build_scheduler(
        scrapers, storage, notifier, state, *targets, symbols.registry, execution_reader, tvl, personal,
        every_market=every_market, every_book=every_book, uptime=uptime)
    # Jobs hold heartbeats and alerts; these write and post them in batches.
    flushers_stop = asyncio.Event()
    flushers = [
        asyncio.create_task(storage.run_job_runs(flushers_stop), name="heartbeats"),
        asyncio.create_task(notifier.run(flushers_stop), name="alerts"),
    ]
    sched.start()
    log.info("scheduler started with %d job(s)", len(sched.get_jobs()))
    log.info("personal alerts: %s", "on" if bot else "off, as TELEGRAM_BOT_TOKEN is not set")
    answering = asyncio.create_task(bot.run(notifier, state), name="telegram:bot") if bot else None

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    # -- websocket streams (plain asyncio tasks, not APScheduler jobs) ---------
    # A stream is a long-lived connection, not something to trigger on an
    # interval, so it lives beside the scheduler rather than inside it. Both
    # share `stop`, so one SIGTERM winds down everything.
    stream_tasks: list[asyncio.Task] = []
    capture: SettlementCapture | None = None

    if any(t.capture for t in stream_targets):
        capture = SettlementCapture()
        # Seed before any stream starts, so a settlement in the first few
        # minutes is not missed while waiting on the first refresh tick.
        await capture.reload(storage)
        log.info("settlement capture: %d symbol(s) scheduled, window -%.0fs/+%.0fs",
                 capture.tracked, capture.pre_seconds, capture.post_seconds)
        stream_tasks.append(
            asyncio.create_task(capture.run(storage, stop), name="capture:schedule")
        )

    for target in stream_targets:
        stream = STREAM_REGISTRY[target.venue](
            symbols=target.symbols, venue=target.venue,
            all_markets=target.all_markets, dexes=target.dexes,
        )
        backfill = None
        if target.wallets:
            # The venue's REST scraper fetches fills missed while reconnecting.
            backfill = scraper_for(target.venue).fetch_wallet_fills
        mode = "settlement-capture" if target.capture else "continuous tape"
        log.info("stream %s: %d configured symbol(s)%s, mode=%s, %d wallet(s), large trades from %s, "
                 "liquidations from %s",
                 stream.stream_id, len(target.symbols), " + every market" if target.all_markets else "",
                 mode, len(target.wallets), target.large_trade_usd or "off", target.liquidation_usd or "off")
        stream_tasks.append(
            asyncio.create_task(
                run_stream(stream, storage, notifier, state, stop,
                           gate=capture if target.capture else None,
                           wallets=target.wallets, large_trade_usd=target.large_trade_usd,
                           liquidation_usd=target.liquidation_usd, backfill=backfill, uptime=uptime),
                name=stream.stream_id,
            )
        )

    # Venues' own liquidation streams; each says how long it may stay quiet.
    for target in liquidation_targets:
        stream = LIQUIDATION_STREAM_REGISTRY[target.venue](venue=target.venue)
        log.info("stream %s: liquidations from %s", stream.stream_id, target.min_usd)
        stream_tasks.append(asyncio.create_task(
            run_stream(stream, storage, notifier, state, stop, liquidation_usd=target.min_usd, uptime=uptime),
            name=stream.stream_id,
        ))

    # Lighter's large trades name accounts by index: look their owners up a
    # few at a time, so the wallets page can show addresses.
    if any(t.venue == "lighter" and (t.large_trade_usd or t.liquidation_usd) for t in stream_targets):
        _add_job(sched, "accounts:lighter", run_lighter_accounts, IntervalTrigger(seconds=300, jitter=30),
                 scraper_for("lighter"), storage, notifier, state)

    # Tracked wallets' positions every five minutes, where the venue's public
    # account reads allow it. Each reader rides its venue scraper's HTTP client,
    # so the scraper's rate limiter covers both.
    position_readers = {"hyperliquid": HyperliquidPositions, "lighter": LighterPositions}
    for target in stream_targets:
        if not target.wallets or target.venue not in position_readers:
            continue
        scraper = scraper_for(target.venue)
        _add_job(sched, f"positions:{target.venue}", run_positions,
                 IntervalTrigger(seconds=POSITION_SNAPSHOT_SECONDS, jitter=15),
                 target.venue, scraper.exchange, position_readers[target.venue](scraper.http),
                 target.wallets, storage, notifier, state,
                 next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30))

    try:
        await stop.wait()
    finally:
        log.info("shutting down…")
        sched.shutdown(wait=False)
        if answering is not None:
            answering.cancel()       # Telegram repeats whatever it was in the middle of
            await asyncio.gather(answering, return_exceptions=True)
        # Streams flush their buffers on stop, so give them a moment to land
        # rather than cancelling straight into a closing database pool.
        if stream_tasks:
            done, pending = await asyncio.wait(stream_tasks, timeout=10)
            for task in pending:
                log.warning("stream task %s did not stop in time; cancelling",
                            task.get_name())
                task.cancel()
            await asyncio.gather(*stream_tasks, return_exceptions=True)
        # Flush before the scrapers close: jobs still running then fail because
        # of the shutdown, not their venue, and must not be posted as outages.
        flushers_stop.set()
        done, pending = await asyncio.wait(flushers, timeout=15)
        for task in pending:
            log.warning("%s did not flush in time; cancelling", task.get_name())
            task.cancel()
        await asyncio.gather(*flushers, return_exceptions=True)
        for s in scrapers.values():
            await s.aclose()
        # Blocks while an in-flight capture finishes, so keep it off the loop.
        await asyncio.to_thread(execution_reader.close)
        await tvl.aclose()
        await notifier.aclose()
        if telegram is not None:
            await telegram.aclose()
        await storage.close()


def cli() -> None:
    """Console-script entrypoint — sync wrapper around the async main()."""
    asyncio.run(main())


if __name__ == "__main__":
    cli()