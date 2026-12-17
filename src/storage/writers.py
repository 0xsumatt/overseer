from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, NamedTuple

import asyncpg

from core.depth import DepthSnapshot
from core.enums import Exchange, MarketType, Timeframe
from core.execution_history import ExecutionSample
from core.models import (OHLCV, FundingRate, LargeTrade, Liquidation, LiquiditySnapshot,
                         OrderBookSnapshot, Trade, TradeFlow, VenueTvl, VenueVolume, WalletAccount,
                         WalletFill, WalletPosition)

log = logging.getLogger("overseer.storage")

# (db column, postgres array cast, value extractor)
_Col = tuple[str, str, Callable[[Any], Any]]

_OHLCV_COLS: tuple[_Col, ...] = (
    ("exchange",    "text",        lambda r: r.exchange.value),
    ("market_type", "text",        lambda r: r.market_type.value),
    ("symbol",      "text",        lambda r: r.symbol),
    ("interval",    "text",        lambda r: r.interval.value),
    ("ts",          "timestamptz", lambda r: r.ts),
    ("open",        "numeric",     lambda r: r.open),
    ("high",        "numeric",     lambda r: r.high),
    ("low",         "numeric",     lambda r: r.low),
    ("close",       "numeric",     lambda r: r.close),
    ("volume",      "numeric",     lambda r: r.volume),
)
_OHLCV_CONFLICT = ("exchange", "market_type", "symbol", "interval", "ts")

_TRADE_COLS: tuple[_Col, ...] = (
    ("exchange",       "text",        lambda r: r.exchange.value),
    ("market_type",    "text",        lambda r: r.market_type.value),
    ("symbol",         "text",        lambda r: r.symbol),
    ("trade_id",       "text",        lambda r: r.trade_id),
    ("ts",             "timestamptz", lambda r: r.ts),
    ("price",          "numeric",     lambda r: r.price),
    ("amount",         "numeric",     lambda r: r.amount),
    ("side",           "text",        lambda r: r.side.value),
)
# ts joins the conflict key because a hypertable's unique index must contain the
# partitioning column; dedup-safe since a trade_id maps to exactly one ts.
_TRADE_CONFLICT = ("exchange", "market_type", "symbol", "trade_id", "ts")

_WALLET_FILL_COLS: tuple[_Col, ...] = (
    ("exchange",    "text",        lambda r: r.exchange.value),
    ("market_type", "text",        lambda r: r.market_type.value),
    ("symbol",      "text",        lambda r: r.symbol),
    ("trade_id",    "text",        lambda r: r.trade_id),
    ("wallet",      "text",        lambda r: r.wallet),
    ("ts",          "timestamptz", lambda r: r.ts),
    ("side",        "text",        lambda r: r.side.value),
    ("maker",       "bool",        lambda r: r.maker),
    ("price",       "numeric",     lambda r: r.price),
    ("amount",      "numeric",     lambda r: r.amount),
)
_WALLET_FILL_CONFLICT = ("exchange", "symbol", "trade_id", "wallet", "ts")

_LARGE_TRADE_COLS: tuple[_Col, ...] = (
    ("exchange",    "text",        lambda r: r.exchange.value),
    ("market_type", "text",        lambda r: r.market_type.value),
    ("symbol",      "text",        lambda r: r.symbol),
    ("trade_id",    "text",        lambda r: r.trade_id),
    ("ts",          "timestamptz", lambda r: r.ts),
    ("side",        "text",        lambda r: r.side.value),
    ("price",       "numeric",     lambda r: r.price),
    ("amount",      "numeric",     lambda r: r.amount),
    ("buyer",       "text",        lambda r: r.buyer),
    ("seller",      "text",        lambda r: r.seller),
)
_LARGE_TRADE_CONFLICT = ("exchange", "symbol", "trade_id", "ts")

_WALLET_POSITION_COLS: tuple[_Col, ...] = (
    ("exchange",       "text",        lambda r: r.exchange.value),
    ("wallet",         "text",        lambda r: r.wallet),
    ("symbol",         "text",        lambda r: r.symbol),
    ("ts",             "timestamptz", lambda r: r.ts),
    ("size",           "numeric",     lambda r: r.size),
    ("mark_price",     "numeric",     lambda r: r.mark_price),
    ("entry_price",    "numeric",     lambda r: r.entry_price),
    ("unrealized_pnl", "numeric",     lambda r: r.unrealized_pnl),
)
_WALLET_POSITION_CONFLICT = ("exchange", "wallet", "symbol", "ts")

_WALLET_ACCOUNT_COLS: tuple[_Col, ...] = (
    ("exchange",  "text",        lambda r: r.exchange.value),
    ("wallet",    "text",        lambda r: r.wallet),
    ("ts",        "timestamptz", lambda r: r.ts),
    ("equity",    "numeric",     lambda r: r.equity),
    ("positions", "int",         lambda r: r.positions),
)
_WALLET_ACCOUNT_CONFLICT = ("exchange", "wallet", "ts")

_LIQUIDATION_COLS: tuple[_Col, ...] = (
    ("exchange",       "text",        lambda r: r.exchange.value),
    ("symbol",         "text",        lambda r: r.symbol),
    ("liquidation_id", "text",        lambda r: r.liquidation_id),
    ("ts",             "timestamptz", lambda r: r.ts),
    ("side",           "text",        lambda r: r.side),
    ("price",          "numeric",     lambda r: r.price),
    ("amount",         "numeric",     lambda r: r.amount),
    ("account",        "text",        lambda r: r.account),
)
_LIQUIDATION_CONFLICT = ("exchange", "symbol", "liquidation_id", "ts")



_FUNDING_COLS: tuple[_Col, ...] = (
    ("exchange",       "text",        lambda r: r.exchange.value),
    ("symbol",         "text",        lambda r: r.symbol),
    ("ts",             "timestamptz", lambda r: r.ts),
    ("rate",           "numeric",     lambda r: r.rate),
    ("interval_hours", "int4",        lambda r: r.interval_hours),
)
_FUNDING_CONFLICT = ("exchange", "symbol", "ts")

_LIQ_COLS: tuple[_Col, ...] = (
    ("exchange",      "text",        lambda r: r.exchange.value),
    ("symbol",        "text",        lambda r: r.symbol),
    ("ts",            "timestamptz", lambda r: r.ts),
    ("open_interest", "numeric",     lambda r: r.open_interest),
    ("volume_24h",    "numeric",     lambda r: r.volume_24h),
    ("mark_price",    "numeric",     lambda r: r.mark_price),
    ("index_price",                  "numeric",     lambda r: r.index_price),
    ("current_funding_rate",         "numeric",     lambda r: r.current_funding_rate),
    ("funding_interval_hours",       "int4",        lambda r: r.funding_interval_hours),
    ("next_funding_at",              "timestamptz", lambda r: r.next_funding_at),
    ("funding_premium",              "numeric",     lambda r: r.funding_premium),
)
_LIQ_CONFLICT = ("exchange", "symbol", "ts")

_ORDERBOOK_COLS: tuple[_Col, ...] = (
    ("exchange",       "text",        lambda r: r.exchange.value),
    ("market_type",    "text",        lambda r: r.market_type.value),
    ("symbol",         "text",        lambda r: r.symbol),
    ("quote_currency", "text",        lambda r: r.quote_currency.value),
    ("ts",             "timestamptz", lambda r: r.ts),
    ("bid_price",      "numeric",     lambda r: r.bid_price),
    ("bid_size",       "numeric",     lambda r: r.bid_size),
    ("ask_price",      "numeric",     lambda r: r.ask_price),
    ("ask_size",       "numeric",     lambda r: r.ask_size),
)
_ORDERBOOK_CONFLICT = ("exchange", "market_type", "symbol", "ts")

_VENUE_VOL_COLS: tuple[_Col, ...] = (
    ("exchange",     "text",        lambda r: r.exchange.value),
    ("ts",           "timestamptz", lambda r: r.ts),
    ("volume_total", "numeric",     lambda r: r.volume_total),
    ("volume_spot",  "numeric",     lambda r: r.volume_spot),
    ("volume_perp",  "numeric",     lambda r: r.volume_perp),
)
_VENUE_VOL_CONFLICT = ("exchange", "ts")

_VENUE_TVL_COLS: tuple[_Col, ...] = (
    ("exchange", "text",        lambda r: r.exchange.value),
    ("ts",       "timestamptz", lambda r: r.ts),
    ("tvl_usd",  "numeric",     lambda r: r.tvl_usd),
)
_VENUE_TVL_CONFLICT = ("exchange", "ts")

_FLOW_COLS: tuple[_Col, ...] = (
    ("exchange",    "text",        lambda r: r.exchange.value),
    ("market_type", "text",        lambda r: r.market_type.value),
    ("symbol",      "text",        lambda r: r.symbol),
    ("bucket",      "timestamptz", lambda r: r.bucket),
    ("trades",      "int4",        lambda r: r.trades),
    ("volume",      "numeric",     lambda r: r.volume),
    ("buy_volume",  "numeric",     lambda r: r.buy_volume),
    ("sell_volume", "numeric",     lambda r: r.sell_volume),
    ("notional",    "numeric",     lambda r: r.notional),
    ("large_trades",       "int4",    lambda r: r.large_trades),
    ("large_buy_volume",   "numeric", lambda r: r.large_buy_volume),
    ("large_sell_volume",  "numeric", lambda r: r.large_sell_volume),
    ("max_trade_notional", "numeric", lambda r: r.max_trade_notional),
    ("open",        "numeric",     lambda r: r.open),
    ("high",        "numeric",     lambda r: r.high),
    ("low",         "numeric",     lambda r: r.low),
    ("close",       "numeric",     lambda r: r.close),
)
_FLOW_CONFLICT = ("exchange", "market_type", "symbol", "bucket")

_EXEC_SAMPLE_COLS: tuple[_Col, ...] = (
    ("ts",                "timestamptz", lambda r: r.ts),
    ("asset",             "text",        lambda r: r.asset),
    ("side",              "text",        lambda r: r.side),
    ("notional_usd",      "numeric",     lambda r: r.notional_usd),
    ("venue",             "text",        lambda r: r.venue),
    ("status",            "text",        lambda r: r.status),
    ("average_price_usd", "numeric",     lambda r: r.average_price_usd),
    ("book_age_seconds",  "numeric",     lambda r: r.book_age_seconds),
    ("fee_factor",        "numeric",     lambda r: r.fee_factor),
)
_EXEC_SAMPLE_CONFLICT = ("asset", "side", "notional_usd", "venue", "ts")

# (db column, postgres type of one value, value extractor)
_DEPTH_COLS: tuple[_Col, ...] = (
    ("ts",               "timestamptz", lambda r: r.ts),
    ("asset",            "text",        lambda r: r.asset),
    ("venue",            "text",        lambda r: r.venue),
    ("source",           "text",        lambda r: r.source),
    ("bucket_bps",       "real",        lambda r: r.bucket_bps),
    ("mid",              "numeric",     lambda r: r.mid),
    ("quote_currency",   "text",        lambda r: r.quote_currency),
    ("usd_rate",         "numeric",     lambda r: r.usd_rate),
    ("book_age_seconds", "numeric",     lambda r: r.book_age_seconds),
    ("bid_reach_bps",    "real",        lambda r: r.bid_reach_bps),
    ("ask_reach_bps",    "real",        lambda r: r.ask_reach_bps),
    ("bid_levels",       "int",         lambda r: r.bid_levels),
    ("ask_levels",       "int",         lambda r: r.ask_levels),
    ("bids",             "real[]",      lambda r: list(r.bids)),
    ("asks",             "real[]",      lambda r: list(r.asks)),
)


class _JobRun(NamedTuple):
    """A job's latest outcome, held for the next heartbeat flush. Fields are in
    the upsert's column order."""
    ran_at: datetime
    status: str                      # 'ok' | 'fail'
    fetched: int
    new_rows: int
    error: str | None
    success_at: datetime | None      # newest success since the last flush


# last_success_at advances only on success and survives failures, so the health
# view can show both 'currently failing' and 'last worked at …'.
_JOB_RUNS_UPSERT = """
    INSERT INTO job_runs (job_id, last_run_at, last_status, fetched, new_rows,
                          last_error, last_success_at, updated_at)
    SELECT r.*, now()
    FROM unnest($1::text[], $2::timestamptz[], $3::text[], $4::int[], $5::int[],
                $6::text[], $7::timestamptz[]) AS r
    ON CONFLICT (job_id) DO UPDATE SET
        last_run_at     = EXCLUDED.last_run_at,
        last_status     = EXCLUDED.last_status,
        fetched         = EXCLUDED.fetched,
        new_rows        = EXCLUDED.new_rows,
        last_error      = EXCLUDED.last_error,
        last_success_at = COALESCE(EXCLUDED.last_success_at, job_runs.last_success_at),
        updated_at      = now()
"""


class Storage:
    """Async write access to the Timescale tables. One per process."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None
        self._job_runs: dict[str, _JobRun] = {}

    async def connect(self) -> None:
        self._pool = await asyncpg.create_pool(
            self._dsn, server_settings={"timezone": "UTC"}
        )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("Storage.connect() has not been called")
        return self._pool

    async def __aenter__(self) -> "Storage":
        await self.connect()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    # -- writes -------------------------------------------------------------------

    async def write_ohlcv(self, records: Sequence[OHLCV]) -> int:
        return await self._bulk_upsert(
            "ohlcv", _OHLCV_COLS, _OHLCV_CONFLICT, records, update=True
        )

    async def write_trades(self, records: Sequence[Trade]) -> int:
        return await self._bulk_upsert("trades", _TRADE_COLS, _TRADE_CONFLICT, records)

    async def write_wallet_fills(self, records: Sequence[WalletFill]) -> int:
        return await self._bulk_upsert("wallet_fills", _WALLET_FILL_COLS, _WALLET_FILL_CONFLICT, records)

    async def write_large_trades(self, records: Sequence[LargeTrade]) -> int:
        return await self._bulk_upsert("large_trades", _LARGE_TRADE_COLS, _LARGE_TRADE_CONFLICT, records)

    async def write_wallet_positions(self, records: Sequence[WalletPosition]) -> int:
        return await self._bulk_upsert(
            "wallet_positions", _WALLET_POSITION_COLS, _WALLET_POSITION_CONFLICT, records)

    async def write_wallet_accounts(self, records: Sequence[WalletAccount]) -> int:
        return await self._bulk_upsert(
            "wallet_accounts", _WALLET_ACCOUNT_COLS, _WALLET_ACCOUNT_CONFLICT, records)

    async def write_liquidations(self, records: Sequence[Liquidation]) -> int:
        return await self._bulk_upsert("liquidations", _LIQUIDATION_COLS, _LIQUIDATION_CONFLICT, records)

    async def _bulk_upsert(
        self,
        table: str,
        cols: tuple[_Col, ...],
        conflict: tuple[str, ...],
        records: Sequence[Any],
        *,
        update: bool = False,
    ) -> int:
        if not records:
            return 0
        col_names = ", ".join(c[0] for c in cols)
        unnest = ", ".join(f"${i + 1}::{c[1]}[]" for i, c in enumerate(cols))
        on_conflict = ", ".join(conflict)
        if update:
            changing = [c[0] for c in cols if c[0] not in conflict]
            sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in changing)
            # A row that would not change is left alone (no dead row version
            # for vacuum). xmax = 0 only on freshly inserted rows, so "new"
            # still means new.
            action = (
                f"DO UPDATE SET {sets} "
                f"WHERE ({', '.join(f'{table}.{c}' for c in changing)}) "
                f"IS DISTINCT FROM ({', '.join(f'EXCLUDED.{c}' for c in changing)}) "
                "RETURNING (xmax = 0) AS is_new"
            )
        else:
            action = "DO NOTHING RETURNING TRUE AS is_new"
        sql = (
            f"INSERT INTO {table} ({col_names}) "
            f"SELECT * FROM unnest({unnest}) "
            f"ON CONFLICT ({on_conflict}) {action}"
        )
        # one parallel array per column, expanded row-wise by unnest()
        arrays = [[extract(r) for r in records] for _, _, extract in cols]
        rows = await self.pool.fetch(sql, *arrays)
        return sum(1 for r in rows if r["is_new"])

    # -- resume points (the scheduler's "where did I leave off") ------------------

    async def latest_ohlcv_ts(
        self,
        exchange: Exchange,
        market_type: MarketType,
        symbol: str,
        interval: Timeframe,
    ) -> datetime | None:
        return await self.pool.fetchval(
            "SELECT max(ts) FROM ohlcv "
            "WHERE exchange=$1 AND market_type=$2 AND symbol=$3 AND interval=$4",
            exchange.value, market_type.value, symbol, interval.value,
        )

    async def latest_wallet_fill_ts(self, exchange: Exchange, wallet: str) -> datetime | None:
        """Where a tracked account's stored fills end: the backfill's start
        after the stream reconnects."""
        return await self.pool.fetchval(
            "SELECT max(ts) FROM wallet_fills WHERE exchange=$1 AND wallet=$2",
            exchange.value, wallet,
        )

    async def unresolved_lighter_accounts(self, since: datetime, limit: int) -> list[str]:
        """Lighter accounts in large trades or liquidations since `since` whose
        owner has not been looked up yet, most recently seen first."""
        rows = await self.pool.fetch(
            """
            SELECT account FROM (
                SELECT buyer AS account, ts FROM large_trades
                WHERE exchange = 'lighter' AND ts >= $1 AND buyer IS NOT NULL
                UNION ALL
                SELECT seller, ts FROM large_trades
                WHERE exchange = 'lighter' AND ts >= $1 AND seller IS NOT NULL
                UNION ALL
                SELECT account, ts FROM liquidations
                WHERE exchange = 'lighter' AND ts >= $1 AND account IS NOT NULL
            ) parties
            WHERE NOT EXISTS (SELECT 1 FROM lighter_accounts a WHERE a.account_index = parties.account)
            GROUP BY account
            ORDER BY max(ts) DESC
            LIMIT $2
            """,
            since, limit,
        )
        return [r["account"] for r in rows]

    async def write_lighter_accounts(self, rows: Sequence[tuple[str, str | None]]) -> None:
        """Store (account_index, l1_address) pairs; an account's owner never
        changes, so a repeat keeps the first."""
        if not rows:
            return
        await self.pool.execute(
            """
            INSERT INTO lighter_accounts (account_index, l1_address)
            SELECT * FROM unnest($1::text[], $2::text[])
            ON CONFLICT (account_index) DO NOTHING
            """,
            *map(list, zip(*rows)),
        )


    async def write_funding(self, records: Sequence[FundingRate]) -> int:
        return await self._bulk_upsert("funding_rates", _FUNDING_COLS, _FUNDING_CONFLICT, records)

    async def write_liquidity(self, records: Sequence[LiquiditySnapshot]) -> int:
        return await self._bulk_upsert("liquidity", _LIQ_COLS, _LIQ_CONFLICT, records)

    async def write_orderbook_snapshots(
        self, records: Sequence[OrderBookSnapshot]
    ) -> int:
        return await self._bulk_upsert(
            "orderbook_snapshots",
            _ORDERBOOK_COLS,
            _ORDERBOOK_CONFLICT,
            records,
        )

    async def perp_quotes_since(self, since: datetime) -> list[asyncpg.Record]:
        """Every perpetual best bid and ask captured since `since`, oldest first:
        the price-gap monitor's history (scheduler/price_gaps.py)."""
        return await self.pool.fetch(
            "SELECT exchange, symbol, ts, bid_price, ask_price FROM orderbook_snapshots "
            "WHERE market_type = 'perp' AND ts >= $1 ORDER BY ts",
            since,
        )

    async def write_venue_volume(self, records: Sequence[VenueVolume]) -> int:
        return await self._bulk_upsert(
            "venue_volume", _VENUE_VOL_COLS, _VENUE_VOL_CONFLICT, records
        )

    async def write_venue_tvl(self, records: Sequence[VenueTvl]) -> int:
        return await self._bulk_upsert(
            "venue_tvl", _VENUE_TVL_COLS, _VENUE_TVL_CONFLICT, records
        )

    async def venue_tvl_since(self, since: datetime) -> list[asyncpg.Record]:
        """Every venue TVL reading since `since`, oldest first per exchange."""
        return await self.pool.fetch(
            "SELECT exchange, ts, tvl_usd FROM venue_tvl WHERE ts >= $1 "
            "ORDER BY exchange, ts",
            since,
        )

    async def venue_listings(self) -> list[asyncpg.Record]:
        """Every market the listings check has seen or expected, with whether
        it is listed now (scheduler/listings.py)."""
        return await self.pool.fetch(
            "SELECT venue, symbol, base, first_seen, last_seen, listed FROM venue_listings"
        )

    async def write_venue_listings(
        self, rows: Sequence[tuple[str, str, str, datetime | None, datetime | None, bool]]
    ) -> None:
        """Upsert (venue, symbol, base, first_seen, last_seen, listed) rows; a
        market keeps the first_seen of its first row."""
        if not rows:
            return
        await self.pool.execute(
            """
            INSERT INTO venue_listings (venue, symbol, base, first_seen, last_seen, listed)
            SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::timestamptz[],
                                 $5::timestamptz[], $6::boolean[])
            ON CONFLICT (venue, symbol) DO UPDATE SET
                base = EXCLUDED.base, last_seen = EXCLUDED.last_seen,
                listed = EXCLUDED.listed
            """,
            *map(list, zip(*rows)),
        )

    async def write_execution_samples(self, records: Sequence[ExecutionSample]) -> int:
        return await self._bulk_upsert(
            "execution_samples", _EXEC_SAMPLE_COLS, _EXEC_SAMPLE_CONFLICT, records
        )

    async def write_depth_snapshots(self, records: Sequence[DepthSnapshot]) -> int:
        """Array columns cannot ride the unnest() bulk path, which would
        flatten them, so a capture's few dozen rows go in one multi-row
        VALUES insert. A replayed capture inserts nothing."""
        if not records:
            return 0
        width = len(_DEPTH_COLS)
        values = ", ".join(
            "(" + ", ".join(f"${row * width + col + 1}::{_DEPTH_COLS[col][1]}" for col in range(width)) + ")"
            for row in range(len(records))
        )
        sql = (
            f"INSERT INTO depth_snapshots ({', '.join(name for name, _, _ in _DEPTH_COLS)}) "
            f"VALUES {values} ON CONFLICT (asset, venue, source, ts) DO NOTHING RETURNING TRUE"
        )
        args = [extract(record) for record in records for _, _, extract in _DEPTH_COLS]
        return len(await self.pool.fetch(sql, *args))

    async def write_trade_flow(self, records: Sequence[TradeFlow]) -> int:
        # DO NOTHING, not UPDATE: a minute is written once, sealed, and the
        # trades it was built from are mostly never stored — so a second write
        # for the same bucket is a replay, and the first value is the complete
        # one. Overwriting would let a partial replay clobber a good row.
        return await self._bulk_upsert(
            "trades_1m", _FLOW_COLS, _FLOW_CONFLICT, records
        )

    async def latest_funding_rows(self, since: datetime) -> list[asyncpg.Record]:
        """Newest settled funding per market since `since`; anchors settlement
        capture. Bounded so it reads recent chunks, not every row ever stored."""
        return await self.pool.fetch(
            "SELECT DISTINCT ON (exchange, symbol) "
            "exchange, symbol, ts, rate, interval_hours "
            "FROM funding_rates WHERE ts >= $1 "
            "ORDER BY exchange, symbol, ts DESC",
            since,
        )

    async def latest_current_funding_rows(self, since: datetime) -> list[asyncpg.Record]:
        """Newest venue-published funding rate per market since `since`, with
        its open interest in USD, for live alerts."""
        return await self.pool.fetch(
            "SELECT DISTINCT ON (exchange, symbol) "
            "exchange, symbol, ts, current_funding_rate AS rate, "
            "funding_interval_hours AS interval_hours, next_funding_at, "
            "open_interest * mark_price AS oi_notional "
            "FROM liquidity "
            "WHERE ts >= $1 "
            "AND current_funding_rate IS NOT NULL "
            "AND funding_interval_hours IS NOT NULL "
            "AND funding_interval_hours > 0 "
            "ORDER BY exchange, symbol, ts DESC",
            since,
        )

    async def latest_funding_ts(self, exchange: Exchange, symbol: str) -> datetime | None:
        return await self.pool.fetchval(
            "SELECT max(ts) FROM funding_rates WHERE exchange=$1 AND symbol=$2",
            exchange.value, symbol,
        )

    # -- heartbeat (job health) ---------------------------------------------------

    def record_job_run(
        self,
        job_id: str,
        status: str,            # 'ok' | 'fail'
        fetched: int,
        new_rows: int,
        error: str | None,
        ran_at: datetime,
    ) -> None:
        """Hold a job's latest outcome for the next flush_job_runs(): one upsert
        per job run was hundreds of statements a minute."""
        held = self._job_runs.get(job_id)
        success_at = ran_at if status == "ok" else held.success_at if held else None
        self._job_runs[job_id] = _JobRun(ran_at, status, fetched, new_rows, error, success_at)

    async def flush_job_runs(self) -> int:
        """Write every held heartbeat in one upsert. If it fails they stay held
        for the next flush, behind any newer outcome."""
        if not self._job_runs:
            return 0
        held, self._job_runs = self._job_runs, {}
        try:
            await self.pool.execute(
                _JOB_RUNS_UPSERT, list(held), *map(list, zip(*held.values()))
            )
        except BaseException:
            for job_id, run in held.items():
                newer = self._job_runs.setdefault(job_id, run)
                if newer.success_at is None and run.success_at is not None:
                    self._job_runs[job_id] = newer._replace(success_at=run.success_at)
            raise
        return len(held)

    async def run_job_runs(self, stop: asyncio.Event, every: float = 30.0) -> None:
        """Flush held heartbeats every `every` seconds until `stop`, then once more."""
        while True:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=every)
            try:
                await self.flush_job_runs()
            except Exception:
                log.exception("heartbeat flush failed; %d job(s) held for the next",
                              len(self._job_runs))
            if stop.is_set():
                return

    async def all_job_runs(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT job_id, last_run_at, last_success_at, last_status, "
            "fetched, new_rows, last_error FROM job_runs ORDER BY job_id"
        )