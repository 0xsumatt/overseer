from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from functools import cache
from types import UnionType
from typing import Any, NamedTuple, get_type_hints

import asyncpg

from core.depth import DepthSnapshot
from core.enums import Exchange, MarketType, Timeframe
from core.execution_history import ExecutionSample
from core.models import (OHLCV, FundingRate, Liquidation, LiquiditySnapshot,
                         MarketBook, MarketSnapshot, StockDividend, TopOfBook, Trade,
                         TradeFlow, UptimeMinute, VenueTvl, VenueVolume, WalletAccount,
                         WalletFill, WalletPosition)

log = logging.getLogger("overseer.storage")

# Column type by field type. Strings and the string enums are text.
_PG_TYPES = {
    datetime: "timestamptz", date: "date", Decimal: "numeric", int: "int4", float: "real", bool: "bool",
    tuple[float, ...]: "real[]",
}


@cache
def _columns(record_type: type) -> dict[str, str]:
    """Name and Postgres type of each column a record fills: its fields, which
    are named as their table's columns."""
    columns = {}
    for name, hint in get_type_hints(record_type).items():
        if isinstance(hint, UnionType):     # `Decimal | None`
            hint = hint.__args__[0]
        columns[name] = _PG_TYPES.get(hint, "text")
    return columns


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
        await self.pool.close()

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("Storage.connect() has not been called")
        return self._pool

    # -- writes -------------------------------------------------------------------

    async def write_ohlcv(self, records: Sequence[OHLCV]) -> int:
        return await self._bulk_upsert(
            "ohlcv", ("exchange", "market_type", "symbol", "interval", "ts"), records, update=True)

    async def write_trades(self, records: Sequence[Trade]) -> int:
        # ts joins the conflict key because a hypertable's unique index must contain the
        # partitioning column; dedup-safe since a trade_id maps to exactly one ts.
        return await self._bulk_upsert(
            "trades", ("exchange", "market_type", "symbol", "trade_id", "ts"), records,
            not_stored=("buyer", "seller", "liquidation"))

    async def write_wallet_fills(self, records: Sequence[WalletFill]) -> int:
        return await self._bulk_upsert(
            "wallet_fills", ("exchange", "symbol", "trade_id", "wallet", "ts"), records)

    async def write_large_trades(self, records: Sequence[Trade]) -> int:
        return await self._bulk_upsert("large_trades", ("exchange", "symbol", "trade_id", "ts"), records,
                                       not_stored=("liquidation",))

    async def write_wallet_positions(self, records: Sequence[WalletPosition]) -> int:
        return await self._bulk_upsert("wallet_positions", ("exchange", "wallet", "symbol", "ts"), records)

    async def write_wallet_accounts(self, records: Sequence[WalletAccount]) -> int:
        return await self._bulk_upsert("wallet_accounts", ("exchange", "wallet", "ts"), records)

    async def write_liquidations(self, records: Sequence[Liquidation]) -> int:
        return await self._bulk_upsert(
            "liquidations", ("exchange", "symbol", "liquidation_id", "ts"), records)

    async def _bulk_upsert(
        self,
        table: str,
        conflict: tuple[str, ...],
        records: Sequence[Any],
        *,
        update: bool = False,
        not_stored: tuple[str, ...] = (),
    ) -> int:
        """Insert records of one type, each field but `not_stored` into its
        column; returns how many rows were new."""
        if not records:
            return 0
        columns = {name: kind for name, kind in _columns(type(records[0])).items() if name not in not_stored}
        unnest = ", ".join(f"${i}::{kind}[]" for i, kind in enumerate(columns.values(), 1))
        if update:
            changing = [c for c in columns if c not in conflict]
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
            f"INSERT INTO {table} ({', '.join(columns)}) "
            f"SELECT * FROM unnest({unnest}) "
            f"ON CONFLICT ({', '.join(conflict)}) {action}"
        )
        # one parallel array per column, expanded row-wise by unnest()
        arrays = [[getattr(r, name) for r in records] for name in columns]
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
        return await self._bulk_upsert("funding_rates", ("exchange", "symbol", "ts"), records)

    async def write_liquidity(self, records: Sequence[LiquiditySnapshot]) -> int:
        return await self._bulk_upsert("liquidity", ("exchange", "symbol", "ts"), records)

    async def write_orderbook_snapshots(self, records: Sequence[TopOfBook]) -> int:
        return await self._bulk_upsert(
            "orderbook_snapshots", ("exchange", "market_type", "symbol", "ts"), records)

    async def prices_since(self, since: datetime) -> list[asyncpg.Record]:
        """Every one-minute candle (its close, low and high), best bid and ask
        (their middle, bid and ask) and mark price from `since` on, for
        scheduler/wrong_prices.py."""
        return await self.pool.fetch(
            "SELECT exchange, market_type, symbol, 'candle' AS kind, ts, close AS value, low, high "
            "FROM ohlcv WHERE interval = '1m' AND ts >= $1 "
            "UNION ALL SELECT exchange, market_type, symbol, 'order book', ts, "
            "(bid_price + ask_price) / 2, bid_price, ask_price "
            "FROM orderbook_snapshots WHERE ts >= $1 "
            "UNION ALL SELECT exchange, 'perp', symbol, 'mark price', ts, mark_price, mark_price, mark_price "
            "FROM liquidity WHERE ts >= $1",
            since,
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
        return await self._bulk_upsert("venue_volume", ("exchange", "ts"), records)

    async def write_venue_tvl(self, records: Sequence[VenueTvl]) -> int:
        return await self._bulk_upsert("venue_tvl", ("exchange", "ts"), records)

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

    # -- time-limited data (migration 028, scheduler/recorders.py) ----------------

    async def write_market_snapshots(self, records: Sequence[MarketSnapshot]) -> int:
        return await self._bulk_upsert("market_snapshots", ("exchange", "symbol", "ts"), records)

    async def write_market_books(self, records: Sequence[MarketBook]) -> int:
        return await self._insert_rows("market_books", ("exchange", "symbol", "ts"), records)

    async def write_market_rules(self, venue: str, seen_at: datetime, rules: Mapping[str, Any]) -> int:
        """Add a row for each market whose rules differ from its last row's, and
        an empty one for each no longer among them. Returns how many it added."""
        rows = await self.pool.fetch(
            """
            WITH latest AS (
                SELECT DISTINCT ON (symbol) symbol, rules FROM market_rules
                WHERE venue = $1 ORDER BY symbol, seen_at DESC
            )
            INSERT INTO market_rules (venue, symbol, seen_at, rules)
            SELECT $1, symbol, $2, published.rules
            FROM unnest($3::text[], $4::jsonb[]) AS published (symbol, rules)
            FULL JOIN latest USING (symbol)
            WHERE published.rules IS DISTINCT FROM latest.rules
            RETURNING TRUE
            """,
            venue, seen_at, list(rules), [json.dumps(terms) for terms in rules.values()],
        )
        return len(rows)

    async def write_uptime(self, records: Sequence[UptimeMinute]) -> int:
        return await self._bulk_upsert("exchange_uptime", ("exchange", "kind", "ts"), records)

    # -- dividends ----------------------------------------------------------------

    async def write_dividends(self, stocks: Sequence[str], dividends: Sequence[StockDividend],
                              checked_at: datetime) -> int:
        """Store the calendar as it stands: the stocks it covers and the dividends it
        has for them. Returns how many of those are new."""
        new = await self._bulk_upsert("dividends", ("stock", "ex_date"), dividends, update=True)
        await self.pool.execute(
            "INSERT INTO dividend_calendar (stock, checked_at) SELECT unnest($1::text[]), $2 "
            "ON CONFLICT (stock) DO UPDATE SET checked_at = EXCLUDED.checked_at",
            list(stocks), checked_at,
        )
        return new

    async def dividend_calendar(self, stocks: Sequence[str], since: date) -> list[asyncpg.Record]:
        """Those of `stocks` the calendar covers, each with its dividends from
        `since` on: a row for every one, or a single row without a date. One the
        calendar has not had for a day was called off."""
        return await self.pool.fetch(
            """
            SELECT c.stock, c.checked_at, d.ex_date, d.per_share
            FROM dividend_calendar c
            LEFT JOIN dividends d ON d.stock = c.stock AND d.ex_date >= $2
                                 AND d.seen_at >= c.checked_at - INTERVAL '1 day'
            WHERE c.stock = ANY($1::text[])
            """,
            list(stocks), since,
        )

    # -- execution history --------------------------------------------------------

    async def write_execution_samples(self, records: Sequence[ExecutionSample]) -> int:
        return await self._bulk_upsert(
            "execution_samples", ("asset", "side", "notional_usd", "venue", "ts"), records)

    async def refresh_usual_costs(self, asset: str, since: datetime) -> int:
        """Rewrite one asset's usual_costs from its captures since `since`. Per
        venue and size: the median gap in bps, before fees, between what one
        capture's buy and sell filled at, and the median distance of the price
        halfway between them from the middle venue's. `filled` of `captures`
        priced both sides, and `problem` is the commonest reason the others
        did not. Returns how many rows it wrote."""
        rows = await self.pool.fetch(
            """
            WITH captured AS (
                SELECT venue, notional_usd, ts,
                       max(average_price_usd) FILTER (WHERE side = 'buy')  AS bought,
                       max(average_price_usd) FILTER (WHERE side = 'sell') AS sold,
                       max(status) FILTER (WHERE status <> 'ok')           AS problem,
                       max(fee_factor)                                     AS fee_factor
                FROM execution_samples
                WHERE asset = $1 AND ts >= $2
                GROUP BY venue, notional_usd, ts
            ),
            middles AS (
                SELECT notional_usd, ts,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY ((bought + sold) / 2)::float8) AS middle
                FROM captured
                WHERE bought + sold IS NOT NULL
                GROUP BY notional_usd, ts
                HAVING count(*) >= 2
            )
            INSERT INTO usual_costs (asset, venue, notional_usd, updated_at, captures, filled,
                                     spread_bps, gap_bps, fee_factor, problem)
            SELECT $1, venue, notional_usd, now(), count(*), count(bought + sold),
                   percentile_cont(0.5) WITHIN GROUP (
                       ORDER BY ((bought - sold) * 20000 / (bought + sold))::float8),
                   percentile_cont(0.5) WITHIN GROUP (
                       ORDER BY (((bought + sold) / 2)::float8 / middle - 1) * 10000),
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY fee_factor::float8),
                   mode() WITHIN GROUP (ORDER BY problem)
            FROM captured
            LEFT JOIN middles USING (notional_usd, ts)
            GROUP BY venue, notional_usd
            ON CONFLICT (asset, venue, notional_usd) DO UPDATE SET
                updated_at = EXCLUDED.updated_at, captures = EXCLUDED.captures, filled = EXCLUDED.filled,
                spread_bps = EXCLUDED.spread_bps, gap_bps = EXCLUDED.gap_bps,
                fee_factor = EXCLUDED.fee_factor, problem = EXCLUDED.problem
            RETURNING TRUE
            """,
            asset, since,
        )
        return len(rows)

    async def usual_costs(self, asset: str) -> list[asyncpg.Record]:
        """Where each venue's price of one asset usually sits, and how often it had
        one (refresh_usual_costs), unless that describes another day."""
        return await self.pool.fetch(
            "SELECT venue, notional_usd::int8 AS notional_usd, captures, filled, gap_bps FROM usual_costs "
            "WHERE asset = $1 AND updated_at > now() - interval '1 day'",
            asset,
        )

    async def recent_fills(self, asset: str, notional_usd: int, since: datetime) -> list[asyncpg.Record]:
        """What one order bought and sold at on every venue, before fees, in each
        of an asset's captures since `since`."""
        return await self.pool.fetch(
            "SELECT ts, venue, side, status, average_price_usd::float8 AS average_price_usd, "
            "fee_factor::float8 AS fee_factor FROM execution_samples "
            "WHERE asset = $1 AND side IN ('buy', 'sell') AND notional_usd = $2 AND ts >= $3",
            asset, notional_usd, since,
        )

    async def write_depth_snapshots(self, records: Sequence[DepthSnapshot]) -> int:
        return await self._insert_rows("depth_snapshots", ("asset", "venue", "source", "ts"), records)

    async def _insert_rows(self, table: str, conflict: tuple[str, ...], records: Sequence[Any]) -> int:
        """_bulk_upsert for records with array columns, which its unnest() would
        flatten: a few dozen rows go in one multi-row VALUES insert. A replay
        inserts nothing."""
        if not records:
            return 0
        columns = _columns(type(records[0]))
        width = len(columns)
        values = ", ".join(
            "(" + ", ".join(f"${row * width + i}::{kind}" for i, kind in enumerate(columns.values(), 1)) + ")"
            for row in range(len(records))
        )
        sql = (
            f"INSERT INTO {table} ({', '.join(columns)}) "
            f"VALUES {values} ON CONFLICT ({', '.join(conflict)}) DO NOTHING RETURNING TRUE"
        )
        args = [getattr(record, name) for record in records for name in columns]
        return len(await self.pool.fetch(sql, *args))

    async def write_trade_flow(self, records: Sequence[TradeFlow]) -> int:
        # DO NOTHING, not UPDATE: a minute is written once, sealed, and the
        # trades it was built from are mostly never stored — so a second write
        # for the same bucket is a replay, and the first value is the complete
        # one. Overwriting would let a partial replay clobber a good row.
        return await self._bulk_upsert(
            "trades_1m", ("exchange", "market_type", "symbol", "bucket"), records)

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

    async def settled_funding(self, symbols: Sequence[str], since: datetime) -> list[asyncpg.Record]:
        """Every settled payment of the given native symbols since `since`."""
        return await self.pool.fetch(
            "SELECT exchange, symbol, ts, rate FROM funding_rates WHERE symbol = ANY($1::text[]) AND ts >= $2",
            list(symbols), since,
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

    # -- personal alerts (scheduler/telegram.py) ----------------------------------

    async def telegram_alerts(self, kind: str, assets: Sequence[str]) -> list[dict[str, Any]]:
        """Everyone's alerts of one kind on any of `assets`, or on every asset ('')."""
        rows = await self.pool.fetch(
            "SELECT chat_id, asset, level, told FROM telegram_alerts "
            "WHERE kind = $1 AND (asset = '' OR asset = ANY($2::text[]))",
            kind, list(assets),
        )
        return [{**row, "told": json.loads(row["told"])} for row in rows]

    async def chat_alerts(self, chat_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT kind, asset, level FROM telegram_alerts WHERE chat_id = $1 ORDER BY kind DESC, asset",
            chat_id,
        )

    async def save_chat_alert(self, chat_id: int, kind: str, asset: str, level: float, most: int) -> bool:
        """Set an alert, or give it a new level to be reported afresh. False, and
        nothing saved, where the chat would then have more than `most`."""
        return bool(await self.pool.fetchval(
            """
            INSERT INTO telegram_alerts (chat_id, kind, asset, level)
            SELECT $1::int8, $2::text, $3::text, $4::float8
            WHERE (SELECT count(*) FROM telegram_alerts
                   WHERE chat_id = $1::int8 AND (kind, asset) <> ($2::text, $3::text)) < $5::int
            ON CONFLICT (chat_id, kind, asset) DO UPDATE SET level = EXCLUDED.level, told = '{}'
            RETURNING TRUE
            """,
            chat_id, kind, asset, level, most,
        ))

    async def delete_chat_alert(self, chat_id: int, kind: str, asset: str) -> None:
        await self.pool.execute(
            "DELETE FROM telegram_alerts WHERE chat_id = $1 AND kind = $2 AND asset = $3", chat_id, kind, asset)

    async def mark_told(self, chat_id: int, kind: str, told: Mapping[str, Mapping[str, Sequence[float]]]) -> None:
        """Remember what each of a chat's alerts has just said: asset -> when, in
        epoch seconds, and what it left after costs. Other assets' stay as they are."""
        await self.pool.executemany(
            "UPDATE telegram_alerts SET told = told || $4::jsonb WHERE chat_id = $1 AND kind = $2 AND asset = $3",
            [(chat_id, kind, asset, json.dumps(said)) for asset, said in told.items()],
        )

    async def forget_chat(self, chat_id: int) -> None:
        """Everything kept about a person is their alerts, so this is all of it."""
        await self.pool.execute("DELETE FROM telegram_alerts WHERE chat_id = $1", chat_id)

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