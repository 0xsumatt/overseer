from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import combinations

from core.depth import depth_snapshots
from core.enums import Exchange, MarketType, QuoteCurrency
from core.execution_fees import execution_listings
from core.execution_history import history_samples
from core.funding_units import resting_rates
from core.models import OrderBookSnapshot, TopOfBook, VenueTvl, WalletAccount, WalletPosition
from core.symbols import VENUE_NAMES, SymbolRegistry
from data_collection.base import BaseExchangeScraper, Capability
from data_collection.defillama import DEFILLAMA_TVL, DefiLlamaTvl
from scheduler.notify import Channel, DiscordNotifier, trade_link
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


# -- scrape functions (return an outcome; never raise into the scheduler) -----

async def scrape_ohlcv(
    scraper: BaseExchangeScraper, storage: Storage, target: ScrapeTarget
) -> JobOutcome:
    ran_at = datetime.now(timezone.utc)
    try:
        market_type = scraper.market_type_for(target.symbol)
        latest = await storage.latest_ohlcv_ts(
            scraper.exchange, market_type, target.symbol, target.interval
        )
        since = latest or (ran_at - timedelta(days=target.backfill_days))
        records = await scraper.fetch_ohlcv(target.symbol, target.interval, since)
        new_rows = await storage.write_ohlcv(records)
    except Exception as exc:
        log.exception("scrape failed: %s", target.job_id)
        return JobOutcome(target.job_id, "fail", 0, 0, repr(exc), ran_at)
    return JobOutcome(target.job_id, "ok", len(records), new_rows, None, ran_at)


async def scrape_orderbook(
    scraper: BaseExchangeScraper, storage: Storage, target: OrderBookTarget
) -> JobOutcome:
    ran_at = datetime.now(timezone.utc)
    try:
        book = await scraper.fetch_bbo(target.symbol)
        snapshot = OrderBookSnapshot(
            exchange=book.exchange,
            market_type=scraper.market_type_for(target.symbol),
            symbol=book.symbol,
            quote_currency=book.quote_currency,
            ts=book.ts,
            bid_price=book.bid_price,
            bid_size=book.bid_size,
            ask_price=book.ask_price,
            ask_size=book.ask_size,
        )
        new_rows = await storage.write_orderbook_snapshots([snapshot])
    except Exception as exc:
        log.exception("orderbook scrape failed: %s", target.job_id)
        return JobOutcome(target.job_id, "fail", 0, 0, repr(exc), ran_at)
    return JobOutcome(target.job_id, "ok", 1, new_rows, None, ran_at)


# -- monitoring: heartbeat + edge-triggered alerts ----------------------------

def _handle_transition(
    outcome: JobOutcome, state: dict[str, str], notifier: DiscordNotifier
) -> None:
    prev = state.get(outcome.job_id)
    state[outcome.job_id] = outcome.status
    if outcome.status == "fail" and prev != "fail":
        notifier.failure(outcome.job_id, outcome.error)
    elif outcome.status == "ok" and prev == "fail":
        notifier.recovery(outcome.job_id, outcome.fetched, outcome.new_rows)


def _record_and_alert(
    outcome: JobOutcome, storage: Storage, notifier: DiscordNotifier, state: dict[str, str]
) -> None:
    """Hold the heartbeat and any change of state: Storage writes heartbeats and
    the notifier posts alerts in batches (run_job_runs, DiscordNotifier.run)."""
    storage.record_job_run(
        outcome.job_id, outcome.status, outcome.fetched,
        outcome.new_rows, outcome.error, outcome.ran_at,
    )
    _handle_transition(outcome, state, notifier)
    if outcome.status == "ok":
        log.debug("%s  fetched=%d new=%d", outcome.job_id, outcome.fetched, outcome.new_rows)


# -- registered jobs (thin wrappers; explicit so no function is passed as a job arg)

async def run_ohlcv(scraper, storage, notifier, state, target: ScrapeTarget) -> None:
    outcome = await scrape_ohlcv(scraper, storage, target)
    _record_and_alert(outcome, storage, notifier, state)


async def run_orderbook(
    scraper, storage, notifier, state, target: OrderBookTarget
) -> None:
    outcome = await scrape_orderbook(scraper, storage, target)
    _record_and_alert(outcome, storage, notifier, state)


async def scrape_funding(
    scraper: BaseExchangeScraper, storage: Storage, target: FundingTarget
) -> JobOutcome:
    ran_at = datetime.now(timezone.utc)
    try:
        latest = await storage.latest_funding_ts(scraper.exchange, target.symbol)
        since = latest or (ran_at - timedelta(days=target.backfill_days))
        records = await scraper.fetch_funding(target.symbol, since)
        new_rows = await storage.write_funding(records)
    except Exception as exc:
        log.exception("funding scrape failed: %s", target.job_id)
        return JobOutcome(target.job_id, "fail", 0, 0, repr(exc), ran_at)
    return JobOutcome(target.job_id, "ok", len(records), new_rows, None, ran_at)


async def scrape_liquidity(
    scraper: BaseExchangeScraper, storage: Storage, target: LiquidityTarget
) -> JobOutcome:
    ran_at = datetime.now(timezone.utc)
    try:
        records = await scraper.fetch_liquidity(list(target.symbols))
        new_rows = await storage.write_liquidity(records)
    except Exception as exc:
        log.exception("liquidity scrape failed: %s", target.job_id)
        return JobOutcome(target.job_id, "fail", 0, 0, repr(exc), ran_at)
    return JobOutcome(target.job_id, "ok", len(records), new_rows, None, ran_at)


async def run_funding(scraper, storage, notifier, state, target: FundingTarget) -> None:
    outcome = await scrape_funding(scraper, storage, target)
    _record_and_alert(outcome, storage, notifier, state)


async def run_liquidity(scraper, storage, notifier, state, target: LiquidityTarget) -> None:
    outcome = await scrape_liquidity(scraper, storage, target)
    _record_and_alert(outcome, storage, notifier, state)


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
    from core.models import VenueVolume

    ran_at = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    legs: dict = {}          # exchange -> {"spot": x|None, "perp": y|None}
    errors: dict[str, str] = {}     # venue-id -> error, for per-venue alerting
    fetched = 0
    for venue, scraper in sorted(scrapers.items()):
        if Capability.VENUE_VOLUME not in scraper.capabilities:
            continue
        try:
            vol = await scraper.fetch_venue_volume()
            fetched += 1
        except Exception as exc:
            errors[venue] = repr(exc)
            continue
        agg = legs.setdefault(scraper.exchange, {"spot": None, "perp": None})
        for side in ("spot", "perp"):
            v = vol.get(side)
            if v is not None:
                agg[side] = (agg[side] or 0) + v

    _alert_venue_errors(
        "venue_volume",
        [v for v, s in scrapers.items() if Capability.VENUE_VOLUME in s.capabilities],
        errors, notifier, state,
    )

    records = [
        VenueVolume(
            exchange=ex, ts=ran_at,
            volume_total=(v["spot"] or 0) + (v["perp"] or 0),
            volume_spot=v["spot"], volume_perp=v["perp"],
        )
        for ex, v in legs.items()
    ]
    try:
        new_rows = await storage.write_venue_volume(records) if records else 0
    except Exception as exc:
        return JobOutcome("venue_volume:daily", "fail", fetched, 0, repr(exc), ran_at)
    if errors and not records:
        return JobOutcome("venue_volume:daily", "fail", fetched, 0,
                          "; ".join(f"{v}: {e}" for v, e in errors.items()), ran_at)
    # partial failures record as ok-with-error-note: some venues > no venues.
    # The per-venue alert above is what actually notifies; this note is just
    # the job_runs/health-page detail.
    err = ("partial: " + "; ".join(f"{v}: {e}" for v, e in errors.items())) if errors else None
    return JobOutcome("venue_volume:daily", "ok", fetched, new_rows, err, ran_at)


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
        new_rows = await storage.write_venue_tvl(records) if records else 0
    except Exception as exc:
        return JobOutcome("tvl:defillama", "fail", len(records), 0, repr(exc), ran_at)
    detail = "; ".join(f"{venue}: {error}" for venue, error in errors.items())
    if errors and not records:
        return JobOutcome("tvl:defillama", "fail", 0, 0, detail, ran_at)
    return JobOutcome("tvl:defillama", "ok", len(records), new_rows,
                      f"partial: {detail}" if detail else None, ran_at)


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
    if errors and not resolved:
        return JobOutcome(job_id, "fail", 0, 0, "; ".join(errors[:3]), ran_at)
    return JobOutcome(job_id, "ok", len(pending), len(resolved),
                      f"partial: {'; '.join(errors[:3])}" if errors else None, ran_at)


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
    if errors and not accounts:
        return JobOutcome(job_id, "fail", 0, 0, "; ".join(errors[:3]), ran_at)
    try:
        new_rows = await storage.write_wallet_positions(positions)
        await storage.write_wallet_accounts(accounts)
    except Exception as exc:
        log.exception("position snapshot write failed: %s", job_id)
        return JobOutcome(job_id, "fail", len(accounts), 0, repr(exc), ran_at)
    return JobOutcome(job_id, "ok", len(accounts), new_rows,
                      f"partial: {'; '.join(errors[:3])}" if errors else None, ran_at)


async def run_positions(venue, exchange, reader, wallets, storage, notifier, state) -> None:
    outcome = await snapshot_positions(venue, exchange, reader, wallets, storage)
    _record_and_alert(outcome, storage, notifier, state)


async def capture_execution_history(
    reader, storage: Storage, registry: SymbolRegistry, asset: str
) -> JobOutcome:
    """One scheduled capture of every compared venue for one coin: pre-fee
    execution samples, and each book's depth near the mid for heatmaps."""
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
    reader, storage, notifier, state, registry: SymbolRegistry, assets: list[str]
) -> None:
    # Sequential: one reader slot at a time, and the venues' rate limits are shared.
    for asset in assets:
        outcome = await capture_execution_history(reader, storage, registry, asset)
        _record_and_alert(outcome, storage, notifier, state)


def _fmt_px(value: Decimal) -> str:
    """Price at a readable precision across large and sub-dollar markets."""
    if value >= 1000:
        return f"{value:,.1f}"
    if value >= 1:
        return f"{value:,.3f}"
    return f"{value:.6f}"


def _fmt_size(value: Decimal) -> str:
    if value >= 1000:
        return f"{value:,.0f}"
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


@dataclass(frozen=True)
class FundingLeg:
    exchange: str
    venue: str | None
    symbol: str
    apr: float
    ts: datetime
    next_funding_at: datetime | None
    oi_notional: float


@dataclass(frozen=True)
class _PendingDislocation:
    pair: tuple[str, str, str, str, datetime | None, datetime | None]
    first_seen: datetime
    last_seen: datetime
    observations: int


class DislocationConfirmation:
    """Require a spread to survive distinct fresh snapshots before alerting."""

    def __init__(
        self,
        confirm_for: timedelta,
        *,
        min_observations: int = 3,
    ) -> None:
        if confirm_for <= timedelta(0):
            raise ValueError("spread confirmation duration must be positive")
        if min_observations < 2:
            raise ValueError("spread confirmation needs at least two observations")
        self.confirm_for = confirm_for
        self.min_observations = min_observations
        self._pending: dict[str, _PendingDislocation] = {}

    @property
    def minutes(self) -> float:
        return self.confirm_for.total_seconds() / 60

    def observe(self, asset: str, hi: FundingLeg, lo: FundingLeg) -> bool:
        pair = (
            hi.exchange,
            hi.symbol,
            lo.exchange,
            lo.symbol,
            hi.next_funding_at,
            lo.next_funding_at,
        )
        observed_at = min(hi.ts, lo.ts)
        pending = self._pending.get(asset)
        if pending is None or pending.pair != pair:
            self._pending[asset] = _PendingDislocation(
                pair, observed_at, observed_at, 1
            )
            return False
        if observed_at <= pending.last_seen:
            return False
        pending = _PendingDislocation(
            pair,
            pending.first_seen,
            observed_at,
            pending.observations + 1,
        )
        self._pending[asset] = pending
        confirmed = (
            pending.observations >= self.min_observations
            and observed_at - pending.first_seen >= self.confirm_for
        )
        if confirmed:
            self._pending.pop(asset, None)
        return confirmed

    def reset(self, asset: str) -> None:
        self._pending.pop(asset, None)

    def retain(self, assets: set[str]) -> None:
        for asset in self._pending.keys() - assets:
            self._pending.pop(asset, None)


class UsdcUsdtQuoteCache:
    """One shared, side-aware USDC/USDT quote for event-driven alerts."""

    def __init__(
        self,
        binance_spot: BaseExchangeScraper | None,
        *,
        fresh_for: timedelta = timedelta(minutes=1),
        fallback_for: timedelta = timedelta(minutes=5),
    ) -> None:
        self._scraper = binance_spot
        self._fresh_for = fresh_for
        self._fallback_for = fallback_for
        self._book: TopOfBook | None = None

    async def get(self) -> tuple[TopOfBook, bool]:
        now = datetime.now(timezone.utc)
        if self._book is not None and now - self._book.ts <= self._fresh_for:
            return self._book, False
        try:
            if self._scraper is None or Capability.BBO not in self._scraper.capabilities:
                raise RuntimeError("binance spot BBO is unavailable")
            self._book = await asyncio.wait_for(
                self._scraper.fetch_bbo("USDC/USDT"), timeout=5
            )
            return self._book, False
        except Exception:
            if self._book is not None and now - self._book.ts <= self._fallback_for:
                log.warning("USDC/USDT refresh failed; using cached quote", exc_info=True)
                return self._book, True
            raise


def _venue_for_leg(
    registry: SymbolRegistry,
    scrapers: dict[str, BaseExchangeScraper],
    asset: str,
    exchange: str,
    symbol: str,
) -> str | None:
    for venue, configured_symbol in registry.listings(asset).items():
        scraper = scrapers.get(venue)
        if (
            scraper is not None
            and configured_symbol == symbol
            and scraper.exchange.value == exchange
            and scraper.market_type_for(symbol) is MarketType.PERP
        ):
            return venue
    return None


async def _safe_bbo(
    leg: FundingLeg, scrapers: dict[str, BaseExchangeScraper]
) -> TopOfBook | None:
    scraper = scrapers.get(leg.venue or "")
    if scraper is None or Capability.BBO not in scraper.capabilities:
        log.warning("no BBO adapter for %s %s", leg.exchange, leg.symbol)
        return None
    try:
        book = await asyncio.wait_for(scraper.fetch_bbo(leg.symbol), timeout=5)
        if (
            book.bid_price <= 0
            or book.ask_price <= 0
            or book.bid_size <= 0
            or book.ask_size <= 0
            or book.bid_price > book.ask_price
        ):
            raise ValueError(f"invalid BBO: {book!r}")
        return book
    except Exception:
        log.warning("BBO fetch failed for %s %s", leg.exchange, leg.symbol, exc_info=True)
        return None

async def _safe_fx(
    cache: UsdcUsdtQuoteCache,
) -> tuple[TopOfBook | None, bool]:
    try:
        return await cache.get()
    except Exception:
        log.warning("USDC/USDT quote unavailable", exc_info=True)
        return None, False


def _usdt_prices(
    book: TopOfBook, fx: TopOfBook | None
) -> tuple[Decimal, Decimal, str] | None:
    if book.quote_currency is QuoteCurrency.USDT:
        return book.bid_price, book.ask_price, QuoteCurrency.USDT.value
    if fx is None:
        return None
    return (
        book.bid_price * fx.bid_price,
        book.ask_price * fx.ask_price,
        QuoteCurrency.USDT.value,
    )


def _book_line(
    side: str,
    leg: FundingLeg,
    book: TopOfBook | None,
    fx: TopOfBook | None,
) -> str:
    link = trade_link(leg.exchange, leg.symbol)
    header = f"**{side}** {link} {leg.apr:+.1f}% APR"
    if book is None:
        return header + "\nbook unavailable"
    converted = _usdt_prices(book, fx)
    if converted is None:
        bid, ask, quote = book.bid_price, book.ask_price, book.quote_currency.value
    else:
        bid, ask, quote = converted
    return (
        f"{header}\n"
        f"bid {_fmt_px(bid)} × {_fmt_size(book.bid_size)} | "
        f"ask {_fmt_px(ask)} × {_fmt_size(book.ask_size)} {quote}"
    )


async def _execution_details(
    hi: FundingLeg,
    lo: FundingLeg,
    scrapers: dict[str, BaseExchangeScraper],
    fx_cache: UsdcUsdtQuoteCache,
) -> str:
    hi_task = asyncio.create_task(_safe_bbo(hi, scrapers))
    lo_task = asyncio.create_task(_safe_bbo(lo, scrapers))
    needs_fx = any(
        (
            scraper := scrapers.get(leg.venue or "")
        ) is not None and getattr(
            scraper, "quote_currency", None
        ) is QuoteCurrency.USDC
        for leg in (hi, lo)
    )
    if needs_fx:
        hi_book, lo_book, fx_result = await asyncio.gather(
            hi_task, lo_task, asyncio.create_task(_safe_fx(fx_cache))
        )
        fx, fx_cached = fx_result
    else:
        hi_book, lo_book = await asyncio.gather(hi_task, lo_task)
        fx, fx_cached = None, False

    lines = [
        _book_line("SHORT", hi, hi_book, fx),
        _book_line("LONG", lo, lo_book, fx),
    ]
    hi_usdt = _usdt_prices(hi_book, fx) if hi_book is not None else None
    lo_usdt = _usdt_prices(lo_book, fx) if lo_book is not None else None
    if fx is not None:
        cached = " · cached" if fx_cached else ""
        lines.append(
            f"USDC/USDT {fx.bid_price:.6f} / {fx.ask_price:.6f}{cached}"
        )
    if hi_usdt is not None and lo_usdt is not None:
        short_bid, long_ask = hi_usdt[0], lo_usdt[1]
        mid = (short_bid + long_ask) / 2
        if mid > 0:
            edge_bps = (short_bid - long_ask) / mid * Decimal(10_000)
            label = "entry edge" if edge_bps >= 0 else "entry cost"
            lines.append(f"Gross {label}: {edge_bps:+.1f} bps")
    books = [book for book in (hi_book, lo_book) if book is not None]
    if books:
        captured = max(book.ts for book in books)
        lines.append(f"Books captured {captured:%H:%M:%S} UTC")
    lines.append("Fees and slippage beyond displayed size excluded")
    return "\n\n" + "\n\n".join(lines)


def _best_aligned_dislocation(
    venues: list[FundingLeg],
    now: datetime,
    *,
    tolerance: timedelta = timedelta(minutes=1),
) -> tuple[FundingLeg, FundingLeg, float] | None:
    """Highest funding spread whose two next payments occur together."""
    candidates: list[tuple[FundingLeg, FundingLeg, float]] = []
    for first, second in combinations(venues, 2):
        first_settlement = first.next_funding_at
        second_settlement = second.next_funding_at
        if (
            first_settlement is None
            or second_settlement is None
            or first_settlement <= now
            or second_settlement <= now
            or abs(first_settlement - second_settlement) > tolerance
        ):
            continue
        hi, lo = (
            (first, second) if first.apr >= second.apr else (second, first)
        )
        candidates.append((hi, lo, hi.apr - lo.apr))
    return max(candidates, key=lambda candidate: candidate[2], default=None)


async def check_dislocations(
    storage: Storage,
    notifier: DiscordNotifier,
    state: dict[str, str],
    registry: SymbolRegistry,
    threshold_apr: float,
    min_oi_usd: float,
    scrapers: dict[str, BaseExchangeScraper],
    fx_cache: UsdcUsdtQuoteCache,
    confirmation: DislocationConfirmation,
) -> None:
    """Alert only after current funding stays wide across fresh snapshots,
    between markets holding at least `min_oi_usd` of open interest: a wide
    rate on a thin book cannot take size."""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=30)
    try:
        rows = await storage.latest_current_funding_rows(cutoff)
    except Exception:
        log.exception("current funding dislocation check failed")
        return

    legs: dict[str, list[FundingLeg]] = {}
    for row in rows:
        asset = registry.asset_for(row["symbol"]) or row["symbol"]
        apr = float(row["rate"]) * (8760 / row["interval_hours"]) * 100
        venue = _venue_for_leg(
            registry, scrapers, asset, row["exchange"], row["symbol"]
        )
        legs.setdefault(asset, []).append(
            FundingLeg(
                row["exchange"],
                venue,
                row["symbol"],
                apr,
                row["ts"],
                row["next_funding_at"],
                float(row["oi_notional"]),
            )
        )

    pending_assets: set[str] = set()
    for asset, venues in sorted(legs.items()):
        key = f"dislocation:{asset}"
        liquid = [leg for leg in venues if leg.oi_notional >= min_oi_usd]
        aligned = _best_aligned_dislocation(liquid, now)
        if aligned is None:
            confirmation.reset(asset)
            if state.get(key) == "wide":
                state[key] = "ok"
                reason = (
                    f"a leg's open interest fell below {_fmt_usd(min_oi_usd)}"
                    if _best_aligned_dislocation(venues, now) is not None
                    else "next settlements no longer align"
                )
                await notifier.digest(
                    f"↩️ **{asset}** funding opportunity ended: {reason}", Channel.FUNDING
                )
            continue
        hi, lo, spread = aligned
        prev = state.get(key, "ok")
        if spread >= threshold_apr and prev != "wide":
            pending_assets.add(asset)
            if not confirmation.observe(asset, hi, lo):
                continue
            state[key] = "wide"
            execution = await _execution_details(hi, lo, scrapers, fx_cache)
            assert hi.next_funding_at is not None
            assert lo.next_funding_at is not None
            settlement = max(hi.next_funding_at, lo.next_funding_at)
            await notifier.digest(
                f"📈 **{asset}** current funding spread {spread:.1f}% APR "
                f"confirmed for {confirmation.minutes:g}m · "
                f"settles {settlement:%d %b %H:%M UTC}"
                + execution,
                Channel.FUNDING,
            )
        else:
            confirmation.reset(asset)
            if spread < threshold_apr * 0.8 and prev == "wide":
                state[key] = "ok"
                await notifier.digest(
                    f"↩️ **{asset}** current funding spread narrowed to "
                    f"{spread:.1f}% APR",
                    Channel.FUNDING,
                )
    confirmation.retain(pending_assets)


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