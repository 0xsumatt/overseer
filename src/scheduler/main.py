
from __future__ import annotations

import asyncio
import logging
import signal
import zlib
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from core.config import settings
from core.execution_fees import execution_listings
from core.execution_history import HISTORY_ASSETS, HISTORY_INTERVAL_SECONDS
from core.symbols import SymbolRegistry, read_symbols
from data_collection.defillama import DEFILLAMA_TVL, DefiLlamaTvl
from data_collection.exchanges.registry import LIQUIDATION_STREAM_REGISTRY, REGISTRY, STREAM_REGISTRY
from data_collection.positions.hyperliquid import HyperliquidPositions
from data_collection.positions.lighter import LighterPositions
from data_collection.execution_reader import ExecutionReader
from scheduler.capture import SettlementCapture
from scheduler.jobs import (
    POSITION_SNAPSHOT_SECONDS,
    DislocationConfirmation,
    UsdcUsdtQuoteCache,
    check_dislocations,
    check_funding_units,
    post_digest,
    run_execution_history,
    run_funding,
    run_lighter_accounts,
    run_liquidity,
    run_positions,
    run_ohlcv,
    run_orderbook,
    run_tvl,
    run_venue_volume,
)
from scheduler.listings import run_listings
from scheduler.notify import Channel, DiscordNotifier
from scheduler.price_gaps import PriceGapMonitor, check_price_gaps
from scheduler.streams import run_stream
from scheduler.targets import load_liquidation_targets, load_stream_targets, load_targets
from storage.writers import Storage

log = logging.getLogger("overseer.scheduler")

def _jitter(poll_seconds: int) -> int:

    return max(2, min(15, poll_seconds // 6))


# Hourly funding jobs start over this many seconds rather than all at once.
FUNDING_SPREAD_SECONDS = 120


def _offset(job_id: str, window: int) -> int:
    """A delay within `window` seconds, fixed per job. Without it every job of a
    kind first runs one period after a start, all together (347 minute jobs
    within 10 s), and they stay bunched for hours."""
    return zlib.crc32(job_id.encode()) % window


def build_scheduler(
    scrapers, storage, notifier, state,
    ohlcv_targets, funding_targets, liquidity_targets,
    orderbook_targets, registry: SymbolRegistry | None = None,
    execution_reader: ExecutionReader | None = None,
    tvl: DefiLlamaTvl | None = None,
) -> AsyncIOScheduler:
    sched = AsyncIOScheduler(
        job_defaults={
            "coalesce": True,          # collapse missed runs into one on resume
            "misfire_grace_time": 30,  # tolerate a late start without skipping
            "max_instances": 1,        # never overlap a slow run with the next
        }
    )
    # all polling target kinds schedule identically: one interval job per target
    now = datetime.now(timezone.utc)
    for run, targets in (
        (run_ohlcv, ohlcv_targets),
        (run_liquidity, liquidity_targets),
        (run_orderbook, orderbook_targets),
    ):
        for t in targets:
            sched.add_job(
                run,
                trigger=IntervalTrigger(
                    seconds=t.poll_seconds, jitter=_jitter(t.poll_seconds),
                    start_date=now + timedelta(seconds=_offset(t.job_id, t.poll_seconds)),
                ),
                args=[scrapers[t.venue], storage, notifier, state, t],
                id=t.job_id, name=t.job_id, replace_existing=True,
            )
    # Settlements land on the hour (8-hourly venues too), so settled funding is
    # read hourly: from 30 s past, giving venues time to publish, plus however
    # long the venue takes to finalise, spread over two minutes. The live rate
    # comes with the liquidity snapshots.
    for t in funding_targets:
        delay = (30 + int(scrapers[t.venue].SETTLED_AFTER.total_seconds())
                 + _offset(t.job_id, FUNDING_SPREAD_SECONDS))
        sched.add_job(
            run_funding,
            trigger=CronTrigger(minute=delay // 60, second=delay % 60, timezone="UTC"),
            args=[scrapers[t.venue], storage, notifier, state, t],
            id=t.job_id, name=t.job_id, replace_existing=True,
        )
    # once-a-day heartbeat-to-Discord (no-op if no webhook configured)
    sched.add_job(
        post_digest, trigger=CronTrigger(hour=8, minute=0, timezone="UTC"),
        args=[storage, notifier], id="digest:daily", name="digest:daily",
        replace_existing=True,
    )
    # venue-wide 24h volume sweep — once daily, sequential across every venue
    # that declares the capability (see scrape_venue_volume). 00:37 UTC: off
    # the top of the hour, matching the dashboard's "first sweep" copy.
    sched.add_job(
        run_venue_volume, trigger=CronTrigger(hour=0, minute=37, timezone="UTC"),
        args=[scrapers, storage, notifier, state],
        id="venue_volume:daily", name="venue_volume:daily", replace_existing=True,
    )
    # What each venue lists, once a day: tracked assets newly listed where not
    # configured, configured markets dropped and, on Mondays, untracked assets
    # spreading across exchanges (scheduler/listings.py). Reports only.
    if registry is not None:
        sched.add_job(
            run_listings, trigger=CronTrigger(hour=6, minute=20, timezone="UTC"),
            args=[scrapers, storage, notifier, state, registry],
            id="listings:daily", name="listings:daily", replace_existing=True,
        )
    # Venue TVL from DefiLlama every 15 minutes, so each daily update is seen
    # within 15 minutes and checked against the trailing high: a sharp fall can
    # mean an exploit or a run.
    tvl_exchanges = sorted({s.exchange for s in scrapers.values()} & DEFILLAMA_TVL.keys())
    if tvl is not None and tvl_exchanges:
        sched.add_job(
            run_tvl, trigger=IntervalTrigger(seconds=900, jitter=30),
            args=[tvl, tvl_exchanges, storage, notifier, state,
                  settings.tvl_drop_pct, settings.tvl_drop_hours],
            id="tvl:defillama", name="tvl:defillama", replace_existing=True,
        )
    # Current-funding dislocations must persist across fresh 5-minute snapshots
    # before an alert fetches live books. This rejects one-tick funding spikes.
    if funding_targets and registry is not None:
        confirmation = DislocationConfirmation(
            timedelta(minutes=settings.spread_confirm_minutes)
        )
        fx_cache = UsdcUsdtQuoteCache(scrapers.get("binance_spot"))
        sched.add_job(
            check_dislocations,
            trigger=IntervalTrigger(seconds=300),
            args=[
                storage,
                notifier,
                state,
                registry,
                settings.spread_alert_apr,
                settings.spread_alert_min_oi_usd,
                scrapers,
                fx_cache,
                confirmation,
            ],
            id="alert:dislocations", name="alert:dislocations",
            replace_existing=True,
        )
    # A perpetual leaving its usual place among the venues' prices for 10
    # minutes, from the stored best bids and asks (scheduler/price_gaps.py).
    if orderbook_targets and registry is not None:
        sched.add_job(
            check_price_gaps, trigger=IntervalTrigger(seconds=60),
            args=[storage, notifier, PriceGapMonitor(registry)],
            id="alert:price-gaps", name="alert:price-gaps", replace_existing=True,
        )
    # A venue whose resting crypto funding rate sits a whole factor from the
    # other venues' has a unit error, not a market (core/funding_units.py).
    if funding_targets and registry is not None:
        sched.add_job(
            check_funding_units,
            trigger=IntervalTrigger(seconds=300),
            args=[storage, notifier, state, registry],
            id="alert:funding-units", name="alert:funding-units",
            replace_existing=True,
        )
    # Cheapest-venue history: a fixed clock, so "cheapest X% of the time" is
    # not "X% of the times someone had the page open". Only coins at least two
    # compared venues list can produce a comparison.
    if registry is not None and execution_reader is not None:
        history_assets = [
            asset for asset in HISTORY_ASSETS
            if len(execution_listings(registry, asset)) >= 2
        ]
        if history_assets:
            sched.add_job(
                run_execution_history,
                trigger=IntervalTrigger(seconds=HISTORY_INTERVAL_SECONDS),
                args=[execution_reader, storage, notifier, state, registry, history_assets],
                id="execution:history", name="execution:history", replace_existing=True,
                next_run_time=datetime.now(timezone.utc) + timedelta(seconds=60),
            )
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
    (
        ohlcv_targets,
        funding_targets,
        liquidity_targets,
        orderbook_targets,
    ) = load_targets(symbols)
    stream_targets = load_stream_targets(symbols)
    liquidation_targets = load_liquidation_targets(symbols)
    log.info(
        "loaded %d ohlcv + %d funding + %d liquidity + %d orderbook targets, %d stream(s) and "
        "%d liquidation stream(s) from %s",
        len(ohlcv_targets), len(funding_targets), len(liquidity_targets), len(orderbook_targets),
        len(stream_targets), len(liquidation_targets), symbols.path,
    )

    # one scraper instance per venue, shared across every target kind.
    venues = {
        t.venue
        for targets in (
            ohlcv_targets,
            funding_targets,
            liquidity_targets,
            orderbook_targets,
        )
        for t in targets
    }
    scrapers = {v: REGISTRY[v]() for v in venues}

    state: dict[str, str] = {}      # job_id -> last status, for edge-triggered alerts
    registry = symbols.registry
    execution_reader = ExecutionReader()
    tvl = DefiLlamaTvl()
    sched = build_scheduler(
        scrapers, storage, notifier, state,
        ohlcv_targets, funding_targets, liquidity_targets,
        orderbook_targets, registry=registry, execution_reader=execution_reader,
        tvl=tvl,
    )
    # Jobs hold heartbeats and alerts; these write and post them in batches.
    flushers_stop = asyncio.Event()
    flushers = [
        asyncio.create_task(storage.run_job_runs(flushers_stop), name="heartbeats"),
        asyncio.create_task(notifier.run(flushers_stop), name="alerts"),
    ]
    sched.start()
    log.info("scheduler started with %d job(s)", len(sched.get_jobs()))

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
            if target.venue not in scrapers:
                scrapers[target.venue] = REGISTRY[target.venue]()
            backfill = scrapers[target.venue].fetch_wallet_fills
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
                           liquidation_usd=target.liquidation_usd, backfill=backfill),
                name=stream.stream_id,
            )
        )

    # Venues' own liquidation streams; each says how long it may stay quiet.
    for target in liquidation_targets:
        stream = LIQUIDATION_STREAM_REGISTRY[target.venue](venue=target.venue)
        log.info("stream %s: liquidations from %s", stream.stream_id, target.min_usd)
        stream_tasks.append(asyncio.create_task(
            run_stream(stream, storage, notifier, state, stop, liquidation_usd=target.min_usd),
            name=stream.stream_id,
        ))

    # Lighter's large trades name accounts by index: look their owners up a
    # few at a time, so the wallets page can show addresses.
    if any(t.venue == "lighter" and (t.large_trade_usd or t.liquidation_usd) for t in stream_targets):
        if "lighter" not in scrapers:
            scrapers["lighter"] = REGISTRY["lighter"]()
        sched.add_job(
            run_lighter_accounts, trigger=IntervalTrigger(seconds=300, jitter=30),
            args=[scrapers["lighter"], storage, notifier, state],
            id="accounts:lighter", name="accounts:lighter", replace_existing=True,
        )

    # Tracked wallets' positions every five minutes, where the venue's public
    # account reads allow it. Each reader rides its venue scraper's HTTP client,
    # so the scraper's rate limiter covers both.
    position_readers = {"hyperliquid": HyperliquidPositions, "lighter": LighterPositions}
    for target in stream_targets:
        if not target.wallets or target.venue not in position_readers:
            continue
        if target.venue not in scrapers:
            scrapers[target.venue] = REGISTRY[target.venue]()
        scraper = scrapers[target.venue]
        job_id = f"positions:{target.venue}"
        sched.add_job(
            run_positions, trigger=IntervalTrigger(seconds=POSITION_SNAPSHOT_SECONDS, jitter=15),
            args=[target.venue, scraper.exchange, position_readers[target.venue](scraper.http),
                  target.wallets, storage, notifier, state],
            id=job_id, name=job_id, replace_existing=True,
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30),
        )

    try:
        await stop.wait()
    finally:
        log.info("shutting down…")
        sched.shutdown(wait=False)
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
        await storage.close()


def cli() -> None:
    """Console-script entrypoint — sync wrapper around the async main()."""
    asyncio.run(main())


if __name__ == "__main__":
    cli()