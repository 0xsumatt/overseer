from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from core.depth import depth_snapshots
from core.enums import Exchange
from core.execution_fees import execution_listings
from core.execution_history import history_samples
from core.funding_units import resting_rates
from core.models import OrderBookSnapshot, VenueTvl, VenueVolume, WalletAccount, WalletPosition
from core.symbols import VENUE_NAMES, SymbolRegistry
from data_collection.base import BaseExchangeScraper, Capability
from data_collection.defillama import DEFILLAMA_TVL, DefiLlamaTvl
from scheduler.notify import Channel, DiscordNotifier
from scheduler.targets import (
    FundingTarget,
    LiquidityTarget,
    OrderBookTarget,
    ScrapeTarget,
)
from storage.writers import Storage

log = logging.getLogger("scheduler")


@dataclass(frozen=True)
class JobOutcome:
    job_id: str
    status: str            # 'ok' | 'fail'
    fetched: int
    new_rows: int
    error: str | None
    ran_at: datetime


# -- monitoring: heartbeat + edge-triggered alerts ----------------------------

def _record_and_alert(
    outcome: JobOutcome, storage: Storage, notifier: DiscordNotifier, state: dict[str, str]
) -> None:
    """Hold the heartbeat and any change of state: Storage writes heartbeats and
    the notifier posts alerts in batches (run_job_runs, DiscordNotifier.run)."""
    storage.record_job_run(
        outcome.job_id, outcome.status, outcome.fetched,
        outcome.new_rows, outcome.error, outcome.ran_at,
    )
    prev = state.get(outcome.job_id)
    state[outcome.job_id] = outcome.status
    if outcome.status == "fail" and prev != "fail":
        notifier.failure(outcome.job_id, outcome.error)
    elif outcome.status == "ok" and prev == "fail":
        notifier.recovery(outcome.job_id, outcome.fetched, outcome.new_rows)


# -- polls: read one target, store it, return (fetched, new rows) --------------

async def scrape_ohlcv(
    scraper: BaseExchangeScraper, storage: Storage, target: ScrapeTarget
) -> tuple[int, int]:
    latest = await storage.latest_ohlcv_ts(
        scraper.exchange, scraper.market_type_for(target.symbol), target.symbol, target.interval
    )
    since = latest or (datetime.now(timezone.utc) - timedelta(days=target.backfill_days))
    records = await scraper.fetch_ohlcv(target.symbol, target.interval, since)
    return len(records), await storage.write_ohlcv(records)


async def scrape_orderbook(
    scraper: BaseExchangeScraper, storage: Storage, target: OrderBookTarget
) -> tuple[int, int]:
    book = await scraper.fetch_bbo(target.symbol)
    snapshot = OrderBookSnapshot(**asdict(book), market_type=scraper.market_type_for(target.symbol))
    return 1, await storage.write_orderbook_snapshots([snapshot])


async def scrape_funding(
    scraper: BaseExchangeScraper, storage: Storage, target: FundingTarget
) -> tuple[int, int]:
    latest = await storage.latest_funding_ts(scraper.exchange, target.symbol)
    since = latest or (datetime.now(timezone.utc) - timedelta(days=target.backfill_days))
    records = await scraper.fetch_funding(target.symbol, since)
    return len(records), await storage.write_funding(records)


async def scrape_liquidity(
    scraper: BaseExchangeScraper, storage: Storage, target: LiquidityTarget
) -> tuple[int, int]:
    records = await scraper.fetch_liquidity(target.symbols)
    return len(records), await storage.write_liquidity(records)


async def run_poll(poll, scraper, storage, notifier, state, target) -> None:
    """One poll as a scheduled job; it never raises into the scheduler."""
    ran_at = datetime.now(timezone.utc)
    try:
        fetched, new_rows = await poll(scraper, storage, target)
        outcome = JobOutcome(target.job_id, "ok", fetched, new_rows, None, ran_at)
    except Exception as exc:
        log.exception("scrape failed: %s", target.job_id)
        outcome = JobOutcome(target.job_id, "fail", 0, 0, repr(exc), ran_at)
    _record_and_alert(outcome, storage, notifier, state)


# -- sweeps: one job over many venues or accounts ------------------------------

def _sweep_outcome(
    job_id: str, got: Collection, fetched: int, new_rows: int, errors: Collection[str], ran_at: datetime
) -> JobOutcome:
    """A sweep fails only when it `got` nothing: some venues beat none. What
    failed is a note on the health page; _alert_venue_errors does the alerting."""
    detail = "; ".join(errors)
    if errors and not got:
        return JobOutcome(job_id, "fail", 0, 0, detail, ran_at)
    return JobOutcome(job_id, "ok", fetched, new_rows, f"partial: {detail}" if errors else None, ran_at)


def _alert_venue_errors(
    prefix: str, venues: list[str], errors: dict[str, str],
    notifier: DiscordNotifier, state: dict[str, str],
) -> None:
    """Per-venue edge-triggered alerts for a sweep, independent of the
    aggregate job status. Without this, one venue erroring inside an otherwise-
    successful sweep only ever shows up as a 'partial:' note buried in
    job_runs — never a Discord ping — so a broken venue could go unnoticed
    indefinitely. Reuses notifier.failure/recovery (same shape as the polling
    job alerts) with a synthetic job_id so it reads consistently in Discord."""
    for venue in venues:
        key = f"{prefix}:{venue}"
        prev = state.get(key, "ok")
        if venue in errors and prev != "fail":
            state[key] = "fail"
            notifier.failure(key, errors[venue])
        elif venue not in errors and prev == "fail":
            state[key] = "ok"
            notifier.recovery(key, 1, 0)


async def scrape_venue_volume(
    scrapers: dict, storage: Storage, notifier: DiscordNotifier, state: dict[str, str]
) -> JobOutcome:
    """Daily venue-wide volume sweep — ONE job, sequential across venues (each
    call rides its venue's own limiter, so it can't collide with the polling
    herd), legs merged per exchange (binance spot+perp venues -> one row)."""
    ran_at = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    legs: dict = {}          # exchange -> {"spot": x|None, "perp": y|None}
    errors: dict[str, str] = {}     # venue-id -> error, for per-venue alerting
    venues = [v for v in sorted(scrapers) if Capability.VENUE_VOLUME in scrapers[v].capabilities]
    for venue in venues:
        try:
            volume = await scrapers[venue].fetch_venue_volume()
        except Exception as exc:
            errors[venue] = repr(exc)
            continue
        agg = legs.setdefault(scrapers[venue].exchange, {"spot": None, "perp": None})
        for side, value in volume.items():
            if value is not None:
                agg[side] = (agg[side] or 0) + value
    _alert_venue_errors("venue_volume", venues, errors, notifier, state)

    fetched = len(venues) - len(errors)
    records = [
        VenueVolume(
            exchange=ex, ts=ran_at,
            volume_total=(v["spot"] or 0) + (v["perp"] or 0),
            volume_spot=v["spot"], volume_perp=v["perp"],
        )
        for ex, v in legs.items()
    ]
    try:
        new_rows = await storage.write_venue_volume(records)
    except Exception as exc:
        return JobOutcome("venue_volume:daily", "fail", fetched, 0, repr(exc), ran_at)
    return _sweep_outcome("venue_volume:daily", records, fetched, new_rows,
                          [f"{venue}: {error}" for venue, error in errors.items()], ran_at)


async def run_venue_volume(scrapers: dict, storage, notifier, state) -> None:
    outcome = await scrape_venue_volume(scrapers, storage, notifier, state)
    _record_and_alert(outcome, storage, notifier, state)


async def scrape_tvl(
    client: DefiLlamaTvl, exchanges: list[Exchange], storage: Storage,
    notifier: DiscordNotifier, state: dict[str, str],
) -> JobOutcome:
    """One DefiLlama reading per venue. An empty or zero reading means
    DefiLlama has no value, not that a venue emptied, so it is not stored."""
    ran_at = datetime.now(timezone.utc)
    records: list[VenueTvl] = []
    errors: dict[str, str] = {}
    for exchange in exchanges:
        try:
            tvl = await client.fetch(DEFILLAMA_TVL[exchange])
        except Exception as exc:
            errors[exchange.value] = repr(exc)
            continue
        if tvl is None or tvl <= 0:
            errors[exchange.value] = f"DefiLlama published no TVL ({tvl})"
            continue
        records.append(VenueTvl(exchange, ran_at, tvl))
    # Every venue failing together is DefiLlama itself: the job's alert covers it.
    if records:
        _alert_venue_errors("tvl", [e.value for e in exchanges], errors, notifier, state)
    try:
        new_rows = await storage.write_venue_tvl(records)
    except Exception as exc:
        return JobOutcome("tvl:defillama", "fail", len(records), 0, repr(exc), ran_at)
    return _sweep_outcome("tvl:defillama", records, len(records), new_rows,
                          [f"{venue}: {error}" for venue, error in errors.items()], ran_at)


async def check_tvl_drops(
    storage: Storage, notifier: DiscordNotifier, state: dict[str, str],
    drop_pct: float, window_hours: float,
) -> None:
    """Alert once when a venue's TVL falls `drop_pct` below its high of the
    trailing `window_hours`: a fast fall can mean an exploit or a run. The
    alert clears once TVL is within half that of the window's high again."""
    now = datetime.now(timezone.utc)
    try:
        rows = await storage.venue_tvl_since(now - timedelta(hours=window_hours))
    except Exception:
        log.exception("TVL drop check failed")
        return
    readings: dict[str, list] = {}
    for row in rows:
        readings.setdefault(row["exchange"], []).append(row)
    for exchange, series in sorted(readings.items()):
        high, latest = max(series, key=lambda row: row["tvl_usd"]), series[-1]
        drop = float(1 - latest["tvl_usd"] / high["tvl_usd"]) * 100
        key = f"tvl-drop:{exchange}"
        name = VENUE_NAMES.get(exchange, exchange)
        if drop >= drop_pct and state.get(key) != "falling":
            state[key] = "falling"
            slug = DEFILLAMA_TVL.get(Exchange(exchange))
            await notifier.digest(
                f"🚨 **{name}** TVL down {drop:.1f}% from its {window_hours:g}h high: "
                f"{_fmt_usd(float(high['tvl_usd']))} at {high['ts']:%H:%M} → "
                f"{_fmt_usd(float(latest['tvl_usd']))} at {latest['ts']:%H:%M} UTC"
                + (f" · <https://defillama.com/protocol/{slug}>" if slug else "")
            )
        elif drop < drop_pct / 2 and state.get(key) == "falling":
            state[key] = "ok"
            await notifier.digest(
                f"↩️ **{name}** TVL steady again: {drop:.1f}% below its {window_hours:g}h high"
            )


async def run_tvl(
    client: DefiLlamaTvl, exchanges: list[Exchange], storage, notifier, state,
    drop_pct: float, window_hours: float,
) -> None:
    outcome = await scrape_tvl(client, exchanges, storage, notifier, state)
    _record_and_alert(outcome, storage, notifier, state)
    await check_tvl_drops(storage, notifier, state, drop_pct, window_hours)


# Lighter's large trades name accounts by index; the owners' addresses are
# looked up a few a run, inside the scraper's 48 requests a minute shared with
# every other Lighter job. A week back covers the account ranking's window.
LIGHTER_ACCOUNTS_PER_RUN = 10
LIGHTER_ACCOUNTS_LOOKBACK = timedelta(days=7)


async def resolve_lighter_accounts(scraper, storage: Storage) -> JobOutcome:
    """Look up the owners of Lighter accounts seen in large trades. An account
    Lighter does not know is stored without one, so it is not asked again; a
    failed lookup is retried next run."""
    job_id = "accounts:lighter"
    ran_at = datetime.now(timezone.utc)
    resolved: list[tuple[str, str | None]] = []
    errors: list[str] = []
    try:
        pending = await storage.unresolved_lighter_accounts(
            ran_at - LIGHTER_ACCOUNTS_LOOKBACK, LIGHTER_ACCOUNTS_PER_RUN)
        for account in pending:
            try:
                resolved.append((account, await scraper.fetch_account_address(account)))
            except Exception as exc:
                errors.append(f"{account}: {exc!r}")
        await storage.write_lighter_accounts(resolved)
    except Exception as exc:
        log.exception("lighter account lookup failed")
        return JobOutcome(job_id, "fail", len(resolved), 0, repr(exc), ran_at)
    return _sweep_outcome(job_id, resolved, len(pending), len(resolved), errors[:3], ran_at)


async def run_lighter_accounts(scraper, storage, notifier, state) -> None:
    outcome = await resolve_lighter_accounts(scraper, storage)
    _record_and_alert(outcome, storage, notifier, state)


# Tracked wallets' open positions, read every five minutes through the venue's
# public account endpoints (data_collection/positions) on the venue scraper's
# own rate limiter. Neither venue serves position history.
POSITION_SNAPSHOT_SECONDS = 300


async def snapshot_positions(
    venue: str, exchange: Exchange, reader, wallets: tuple[str, ...], storage: Storage,
) -> JobOutcome:
    """One snapshot of every tracked wallet on a venue: its open positions,
    and an account row whether or not it holds any. A wallet that cannot be
    read is left out of this snapshot and named in the outcome. Equity adds
    the venue's per-market account values, stablecoins taken as dollars."""
    job_id = f"positions:{venue}"
    ran_at = datetime.now(timezone.utc)
    positions: list[WalletPosition] = []
    accounts: list[WalletAccount] = []
    errors: list[str] = []
    for wallet in wallets:
        try:
            snapshot = await reader.fetch_positions(wallet)
        except Exception as exc:
            errors.append(f"{wallet}: {exc}")
            continue
        held = [WalletPosition(exchange, wallet, p.symbol, ran_at, p.quantity, p.mark_price,
                               p.entry_price, p.unrealized_pnl) for p in snapshot.positions]
        positions.extend(held)
        equity = sum((e.amount for e in snapshot.equity), Decimal(0)) if snapshot.equity else None
        accounts.append(WalletAccount(exchange, wallet, ran_at, equity, len(held)))
    try:
        new_rows = await storage.write_wallet_positions(positions)
        await storage.write_wallet_accounts(accounts)
    except Exception as exc:
        log.exception("position snapshot write failed: %s", job_id)
        return JobOutcome(job_id, "fail", len(accounts), 0, repr(exc), ran_at)
    return _sweep_outcome(job_id, accounts, len(accounts), new_rows, errors[:3], ran_at)


async def run_positions(venue, exchange, reader, wallets, storage, notifier, state) -> None:
    outcome = await snapshot_positions(venue, exchange, reader, wallets, storage)
    _record_and_alert(outcome, storage, notifier, state)


async def capture_execution_history(
    reader, storage: Storage, registry: SymbolRegistry, asset: str
) -> JobOutcome:
    """One scheduled capture of every compared venue for one asset: pre-fee
    execution samples and each book's depth near the mid."""
    job_id = f"execution:{asset}"
    ran_at = datetime.now(timezone.utc)
    listings = execution_listings(registry, asset)
    try:
        # The reader is synchronous and owns its own event loop; a worker
        # thread keeps it off the scheduler's loop.
        snapshot = await asyncio.to_thread(reader.capture, listings)
        if not snapshot["books"]:
            # Every venue failing at once is far likelier our network than all
            # exchanges; recording it would understate their availability.
            return JobOutcome(job_id, "fail", 0, 0, "no venue returned a public book", ran_at)
        captured_at = datetime.now(timezone.utc)
        samples = history_samples(asset, listings, snapshot, captured_at)
        new_rows = await storage.write_execution_samples(samples)
        new_rows += await storage.write_depth_snapshots(depth_snapshots(asset, snapshot, captured_at))
    except Exception as exc:
        log.exception("execution history capture failed: %s", job_id)
        return JobOutcome(job_id, "fail", 0, 0, repr(exc), ran_at)
    return JobOutcome(job_id, "ok", len(snapshot["books"]), new_rows, None, ran_at)


async def run_execution_history(
    reader, storage, notifier, state, registry: SymbolRegistry, asset: str,
    prices_read: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    """One capture, then `prices_read` for whoever waits on the asset's prices."""
    outcome = await capture_execution_history(reader, storage, registry, asset)
    _record_and_alert(outcome, storage, notifier, state)
    if prices_read is not None and outcome.status == "ok":
        await prices_read(asset)


# What "usual" covers on the asset pages.
USUAL_COSTS_WINDOW = timedelta(days=1)


async def run_usual_costs(
    storage: Storage, notifier: DiscordNotifier, state: dict[str, str], assets: Sequence[str]
) -> None:
    """Boil each asset's last day of captures down to its usual costs, for the
    asset pages: one asset at a time, as all of them at once is half a million
    rows to sort."""
    job_id = "usual_costs:hourly"
    ran_at = datetime.now(timezone.utc)
    written = 0
    try:
        for asset in assets:
            written += await storage.refresh_usual_costs(asset, ran_at - USUAL_COSTS_WINDOW)
        outcome = JobOutcome(job_id, "ok", written, 0, None, ran_at)
    except Exception as exc:
        log.exception("usual costs refresh failed")
        outcome = JobOutcome(job_id, "fail", written, 0, repr(exc), ran_at)
    _record_and_alert(outcome, storage, notifier, state)


def _fmt_px(value: Decimal) -> str:
    """Price at a readable precision across large and sub-dollar markets."""
    if value >= 1000:
        return f"{value:,.1f}"
    if value >= 1:
        return f"{value:,.3f}"
    return f"{value:.6f}"


def _fmt_usd(value: float) -> str:
    """$129.34B, $580.1M, $500k: two, one and no decimals, trailing zeros dropped."""
    for unit, scale, places in (("B", 1e9, 2), ("M", 1e6, 1), ("k", 1e3, 0)):
        if value >= scale:
            text = f"{value / scale:.{places}f}"
            return f"${text.rstrip('0').rstrip('.') if '.' in text else text}{unit}"
    return f"${value:.0f}"


async def check_funding_units(
    storage: Storage, notifier: DiscordNotifier, state: dict[str, str], registry: SymbolRegistry
) -> None:
    """Alert once when a venue's resting crypto funding rate sits a whole factor
    from the other venues', as a unit error would, and once when it agrees
    again. Current and settled rates reach storage by different paths, so each
    is checked on its own."""
    now = datetime.now(timezone.utc)
    try:
        kinds = {
            "current": await storage.latest_current_funding_rows(now - timedelta(minutes=30)),
            "settled": await storage.latest_funding_rows(now - timedelta(days=1)),
        }
    except Exception:
        log.exception("funding units check failed")
        return
    for kind, rows in kinds.items():
        markets = (
            (row["exchange"], row["rate"], row["interval_hours"])
            for row in rows
            if registry.metadata(registry.asset_for(row["symbol"]) or row["symbol"]).family == "crypto"
        )
        for resting in resting_rates(markets):
            key = f"units:{kind}:{resting.exchange}"
            venue = VENUE_NAMES.get(resting.exchange, resting.exchange)
            if resting.suspect and state.get(key) != "suspect":
                state[key] = "suspect"
                times = max(resting.factor, 1 / resting.factor)
                direction = "above" if resting.factor > 1 else "below"
                await notifier.digest(
                    f"⚠️ **{venue}** {kind} funding rests at {resting.apr_pct:.2f}% APR on "
                    f"{resting.markets} markets, {times:.1f}× {direction} the other venues' "
                    f"{resting.reference_pct:.2f}%: check its units",
                    Channel.ERRORS,
                )
            elif not resting.suspect and state.get(key) == "suspect":
                state[key] = "ok"
                await notifier.digest(
                    f"↩️ **{venue}** {kind} funding agrees with the other venues again",
                    Channel.ERRORS,
                )


async def post_digest(storage: Storage, notifier: DiscordNotifier) -> None:
    """Once-a-day heartbeat-to-Discord: all healthy, or who's failing."""
    rows = await storage.all_job_runs()
    total = len(rows)
    failing = [r for r in rows if r["last_status"] == "fail"]
    if not failing:
        ingested = sum(r["new_rows"] for r in rows)
        await notifier.digest(
            f"🟢 daily heartbeat — all {total} jobs healthy "
            f"({ingested} new rows on last run)",
            Channel.ERRORS,
        )
    else:
        lines = "\n".join(
            f"• {r['job_id']} — last ok {r['last_success_at'] or 'never'}"
            for r in failing
        )
        await notifier.digest(
            f"⚠️ daily heartbeat — {len(failing)}/{total} jobs failing:\n{lines}",
            Channel.ERRORS,
        )