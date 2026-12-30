from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Sequence

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

Row = dict[str, Any]


class ReadStorage:

    def __init__(self, dsn: str, max_size: int = 4) -> None:
        self._pool = ConnectionPool(
            dsn,
            min_size=1,
            max_size=max_size,
            kwargs={"row_factory": dict_row},
            open=True,
        )

    def _fetch(self, sql: str, params: tuple = ()) -> list[Row]:
        with self._pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    def candles(
        self,
        exchange: str,
        market_type: str,
        symbol: str,
        interval: str,
        *,
        since: datetime,
        limit: int,
        until: datetime | None = None,
        bucket_seconds: int | None = None,
    ) -> list[Row]:
        """The newest `limit` bars in [since, until], oldest first. With
        `bucket_seconds` the bars are merged into buckets that long (first
        open, highest high, lowest low, last close, summed volume), so a long
        window fits in `limit` bars rather than losing its start. Whole hours of
        1-minute bars are merged from ohlcv_1h (migration 030)."""
        until = until or datetime.now(timezone.utc)
        if bucket_seconds is None:
            return self._fetch(
                """
                SELECT ts, open, high, low, close, volume FROM (
                    SELECT ts, open, high, low, close, volume
                    FROM ohlcv
                    WHERE exchange=%s AND market_type=%s AND symbol=%s
                      AND interval=%s AND ts >= %s AND ts <= %s
                    ORDER BY ts DESC
                    LIMIT %s
                ) recent ORDER BY ts ASC
                """,
                (exchange, market_type, symbol, interval, since, until, limit),
            )
        hourly = interval == "1m" and bucket_seconds % 3600 == 0
        return self._fetch(
            f"""
            SELECT ts, open, high, low, close, volume FROM (
                SELECT time_bucket(make_interval(secs => %s), ts) AS ts,
                       first(open, ts) AS open, max(high) AS high, min(low) AS low,
                       last(close, ts) AS close, sum(volume) AS volume
                FROM {"ohlcv_1h" if hourly else "ohlcv"}
                WHERE exchange=%s AND market_type=%s AND symbol=%s
                  {"" if hourly else "AND interval=%s"} AND ts >= %s AND ts <= %s
                GROUP BY 1
                ORDER BY 1 DESC
                LIMIT %s
            ) recent ORDER BY ts ASC
            """,
            (bucket_seconds, exchange, market_type, symbol, *(() if hourly else (interval,)), since, until, limit),
        )

    def orderbook_spreads(
        self,
        market_type: str,
        symbols: list[str],
        exchanges: list[str],
        since: datetime,
        bucket_minutes: int,
    ) -> list[Row]:
        """Average bid/ask spread per bucket for one canonical asset, in basis
        points of the midpoint."""
        if not symbols or not exchanges:
            return []
        return self._fetch(
            """
            SELECT exchange, symbol,
                   date_bin(%s::interval, ts, TIMESTAMPTZ '1970-01-01') AS ts,
                   avg((ask_price - bid_price)
                       / NULLIF((ask_price + bid_price) / 2, 0) * 10000)
                       AS spread_bps
            FROM orderbook_snapshots
            WHERE market_type=%s
              AND symbol = ANY(%s)
              AND exchange = ANY(%s)
              AND ts >= %s
            GROUP BY exchange, symbol, 3
            ORDER BY ts ASC, exchange ASC
            """,
            (
                f"{bucket_minutes} minutes",
                market_type,
                symbols,
                exchanges,
                since,
            ),
        )

    # -- spot-perp basis (the analysis this project exists for) ----------------

    def basis(
        self,
        spot_exchange: str,
        spot_symbol: str,
        perp_exchange: str,
        perp_symbol: str,
        interval: str,
        since: datetime,
        limit: int,
    ) -> list[Row]:
        return self._fetch(
            """
            SELECT ts, spot_close, perp_close,
                   perp_close - spot_close                              AS basis,
                   (perp_close - spot_close) / spot_close * 100         AS basis_pct
            FROM (
                SELECT s.ts, s.close AS spot_close, p.close AS perp_close
                FROM ohlcv s
                JOIN ohlcv p
                  ON p.ts = s.ts AND p.interval = s.interval
                 AND p.exchange=%s AND p.market_type='perp' AND p.symbol=%s
                WHERE s.exchange=%s AND s.market_type='spot' AND s.symbol=%s
                  AND s.interval=%s AND s.ts >= %s
                ORDER BY s.ts DESC
                LIMIT %s
            ) joined ORDER BY ts ASC
            """,
            (perp_exchange, perp_symbol, spot_exchange, spot_symbol,
             interval, since, limit),
        )



    def funding_table(self) -> list[Row]:
        """Latest venue-published funding with settled funding as the fallback.

        Current rates ride on the five-minute liquidity snapshot and are the
        trader-facing value. Settled funding remains available in explicit
        columns and continues to anchor cadence/history consumers.

        Only markets reporting within the last day are listed: snapshots arrive
        every five minutes and settlements at least every eight hours, so a
        quieter market is no longer collected. The bounds keep each scan to the
        newest chunks; unbounded, every request read (and decompressed) every
        row ever stored. The 24h OI change compares with the newest snapshot in
        the hour before that mark, and is unknown without one.

        apr_pct = rate * (8760 / interval_hours) * 100
        oi_notional = open_interest (base units) * mark_price
        """
        return self._fetch(
            """
            WITH latest_funding AS (
                SELECT DISTINCT ON (exchange, symbol)
                       exchange, symbol, ts, rate, interval_hours
                FROM funding_rates
                WHERE ts > now() - interval '1 day'
                ORDER BY exchange, symbol, ts DESC
            ),
            latest_liq AS (
                SELECT DISTINCT ON (exchange, symbol)
                       exchange, symbol, ts, open_interest, volume_24h, mark_price,
                       index_price, current_funding_rate, funding_interval_hours,
                       next_funding_at, funding_premium
                FROM liquidity
                WHERE ts > now() - interval '1 day'
                ORDER BY exchange, symbol, ts DESC
            ),
            liq_24h_ago AS (
                SELECT DISTINCT ON (exchange, symbol)
                       exchange, symbol, open_interest AS oi_24h_ago
                FROM liquidity
                WHERE ts <= now() - interval '24 hours'
                  AND ts > now() - interval '25 hours'
                ORDER BY exchange, symbol, ts DESC
            )
            SELECT
                COALESCE(f.exchange, l.exchange)                 AS exchange,
                COALESCE(f.symbol, l.symbol)                     AS symbol,
                f.ts                                            AS funding_ts,
                COALESCE(l.current_funding_rate, f.rate)         AS rate,
                COALESCE(l.funding_interval_hours,
                         f.interval_hours)                       AS interval_hours,
                COALESCE(
                    l.current_funding_rate
                        * (8760.0 / l.funding_interval_hours) * 100,
                    f.rate * (8760.0 / f.interval_hours) * 100
                )                                               AS apr_pct,
                CASE WHEN l.current_funding_rate IS NOT NULL
                          AND l.funding_interval_hours IS NOT NULL
                     THEN 'current' ELSE 'settled' END           AS rate_kind,
                CASE WHEN l.current_funding_rate IS NOT NULL
                          AND l.funding_interval_hours IS NOT NULL
                     THEN l.ts ELSE f.ts END                     AS rate_ts,
                f.rate                                          AS settled_rate,
                f.interval_hours                                AS settled_interval_hours,
                f.rate * (8760.0 / f.interval_hours) * 100      AS settled_apr_pct,
                l.open_interest,
                l.open_interest * l.mark_price                  AS oi_notional,
                l.volume_24h, l.mark_price, l.index_price,
                l.next_funding_at, l.funding_premium,
                l.current_funding_rate,
                l.funding_interval_hours                        AS current_interval_hours,
                l.ts                                            AS liq_ts,
                CASE WHEN a.oi_24h_ago IS NOT NULL AND a.oi_24h_ago != 0
                     THEN (l.open_interest - a.oi_24h_ago) / a.oi_24h_ago * 100
                     ELSE NULL END                               AS oi_delta_pct
            FROM latest_funding f
            FULL OUTER JOIN latest_liq l
              ON l.exchange = f.exchange AND l.symbol = f.symbol
            LEFT JOIN liq_24h_ago a
              ON a.exchange = COALESCE(f.exchange, l.exchange)
             AND a.symbol = COALESCE(f.symbol, l.symbol)
            WHERE (l.current_funding_rate IS NOT NULL
                   AND l.funding_interval_hours IS NOT NULL)
               OR f.rate IS NOT NULL
            ORDER BY symbol, exchange
            """
        )



    def funding_series(self, exchange: str, symbol: str, hours: int) -> list[Row]:
        """Settled funding history for one perp — the carry overlay on the
        basis chart. apr_pct annualizes across venue intervals (1h/4h/8h)."""
        return self._fetch(
            """
            SELECT ts, rate, interval_hours,
                   (rate * (8760.0 / interval_hours) * 100)::numeric AS apr_pct
            FROM funding_rates
            WHERE exchange = %s AND symbol = %s
              AND ts >= now() - make_interval(hours => %s)
            ORDER BY ts
            LIMIT 2000
            """,
            (exchange, symbol, hours),
        )

    def funding_series_multi(self, symbols: list[str], hours: int) -> list[Row]:
        """Settled funding history across every venue that lists any of the
        given native symbols — the historic multi-venue overlay on the
        funding page. Unscoped by exchange: the caller (api layer) already
        resolved which native symbols belong to one asset via SymbolRegistry,
        so any (exchange, symbol) match here IS a real series for that asset.
        The window alone bounds the rows (the API allows 30 days, about 7,400
        rows for BTC); a row limit would drop whole venues, last by name."""
        if not symbols:
            return []
        return self._fetch(
            """
            SELECT exchange, symbol, ts, rate, interval_hours,
                   (rate * (8760.0 / interval_hours) * 100)::numeric AS apr_pct
            FROM funding_rates
            WHERE symbol = ANY(%s)
              AND ts >= now() - make_interval(hours => %s)
            ORDER BY exchange, symbol, ts
            """,
            (symbols, hours),
        )

    def every_market(self) -> list[Row]:
        """The latest reading of every perp the exchanges list, tracked or not
        (market_snapshots): what its exchange calls the underlying (`name`, None until
        the daily listings check has seen it), its price, live funding, 24h volume and
        open interest, and how that changed in a day. Readings come every five minutes;
        a market without one for twenty is left out. Binance gives no open interest here."""
        return self._fetch(
            """
            WITH latest AS (
                SELECT DISTINCT ON (exchange, symbol) *
                FROM market_snapshots
                WHERE ts > now() - interval '20 minutes'
                  AND mark_price > 0 AND funding_rate IS NOT NULL AND funding_interval_hours > 0
                ORDER BY exchange, symbol, ts DESC
            ),
            day_ago AS (
                SELECT DISTINCT ON (exchange, symbol) exchange, symbol, open_interest
                FROM market_snapshots
                WHERE ts > now() - interval '24 hours 20 minutes' AND ts <= now() - interval '24 hours'
                  AND open_interest > 0
                ORDER BY exchange, symbol, ts DESC
            ),
            names AS (
                SELECT DISTINCT ON (exchange, symbol) split_part(venue, '_', 1) AS exchange, symbol, base
                FROM venue_listings
                WHERE venue NOT LIKE '%%spot'
            )
            SELECT exchange, symbol, latest.ts, base AS name, mark_price, index_price,
                   funding_rate AS rate, funding_interval_hours AS interval_hours, volume_24h,
                   latest.open_interest * mark_price AS oi_notional,
                   (latest.open_interest / day_ago.open_interest - 1) * 100 AS oi_delta_pct
            FROM latest
            LEFT JOIN day_ago USING (exchange, symbol)
            LEFT JOIN names USING (exchange, symbol)
            """
        )

    def market_kinds(self) -> list[Row]:
        """What Binance, Bybit and Extended say each of their perps is on, a coin or a
        stock, and its full name where they give one, from their rules (market_rules)."""
        return self._fetch(
            """
            SELECT DISTINCT ON (venue, symbol) split_part(venue, '_', 1) AS exchange, symbol,
                   COALESCE(rules->>'underlyingType', rules->>'symbolType', rules->>'category') AS kind,
                   rules->>'description' AS label
            FROM market_rules
            WHERE venue IN ('binance_perp', 'bybit_perp', 'extended') AND symbol <> '' AND rules IS NOT NULL
            ORDER BY venue, symbol, seen_at DESC
            """
        )

    def market_history(self, markets: list[tuple[str, str]], hours: int, bucket_minutes: int) -> list[Row]:
        """The live rate at the end of each bucket and the open interest in it, for
        (exchange, symbol) pairs whose settled funding is not collected."""
        return self._fetch(
            """
            SELECT exchange, symbol, time_bucket(%s::interval, ts) AS ts,
                   last(funding_rate, ts) AS rate, last(funding_interval_hours, ts) AS interval_hours,
                   avg(open_interest * mark_price) AS oi_notional
            FROM market_snapshots
            WHERE (exchange, symbol) IN (SELECT * FROM unnest(%s::text[], %s::text[]))
              AND ts >= now() - make_interval(hours => %s)
              AND funding_rate IS NOT NULL AND funding_interval_hours > 0
            GROUP BY exchange, symbol, 3
            ORDER BY exchange, symbol, 3
            """,
            (f"{bucket_minutes} minutes", [exchange for exchange, _ in markets],
             [symbol for _, symbol in markets], hours),
        )

    def dividend_calendar(self, stocks: list[str], since: date) -> list[Row]:
        """Those of `stocks` the calendar covers, each with its dividends from
        `since` on, as Storage.dividend_calendar has them for alerts."""
        return self._fetch(
            """
            SELECT c.stock, c.checked_at, d.ex_date, d.per_share
            FROM dividend_calendar c
            LEFT JOIN dividends d ON d.stock = c.stock AND d.ex_date >= %s
                                 AND d.seen_at >= c.checked_at - INTERVAL '1 day'
            WHERE c.stock = ANY(%s)
            """,
            (since, stocks),
        )

    def current_funding_rates(self, exchanges: list[str], symbols: list[str]) -> list[Row]:
        """Newest venue-published rate per market within the last day, for the
        given exchanges and native symbols. Callers match exact (exchange,
        symbol) pairs and judge freshness themselves."""
        return self._fetch(
            """
            SELECT DISTINCT ON (exchange, symbol)
                   exchange, symbol, ts, current_funding_rate AS rate,
                   funding_interval_hours AS interval_hours
            FROM liquidity
            WHERE exchange = ANY(%s) AND symbol = ANY(%s)
              AND ts >= now() - interval '1 day'
              AND current_funding_rate IS NOT NULL
              AND funding_interval_hours > 0
            ORDER BY exchange, symbol, ts DESC
            """,
            (exchanges, symbols),
        )

    def settled_funding_rates(self, exchanges: list[str], symbols: list[str],
                              since: datetime) -> list[Row]:
        """Settled funding since `since` for the given exchanges and native
        symbols, oldest first. Callers match exact (exchange, symbol) pairs."""
        return self._fetch(
            """
            SELECT exchange, symbol, ts, rate, interval_hours
            FROM funding_rates
            WHERE exchange = ANY(%s) AND symbol = ANY(%s) AND ts >= %s
            ORDER BY exchange, symbol, ts
            """,
            (exchanges, symbols, since),
        )

    def liquidity_series_multi(self, symbols: list[str], hours: int, bucket_minutes: int) -> list[Row]:
        """OI-notional history across every venue that lists any of the given
        native symbols — the volume-style bar pane under the funding history
        chart. Liquidity samples every 5min, so long windows at fine bucket
        sizes get dense fast; bucket_minutes is caller-controlled (the funding
        page exposes it directly, and the API keeps each venue to a bounded
        number of bars) so a 30d view can ask for hourly/daily bars instead of
        drowning in 5min noise."""
        if not symbols:
            return []
        bucket = f"{bucket_minutes} minutes"
        return self._fetch(
            """
            SELECT exchange, symbol, time_bucket(%s::interval, ts) AS ts,
                   avg(open_interest * mark_price) AS oi_notional
            FROM liquidity
            WHERE symbol = ANY(%s)
              AND ts >= now() - make_interval(hours => %s)
            GROUP BY exchange, symbol, 3
            ORDER BY exchange, symbol, 3
            """,
            (bucket, symbols, hours),
        )

    def volume_oi_ratio(self, hours: int, bucket_minutes: int) -> list[Row]:
        """Reported 24h perp volume divided by OI notional, per exchange, from each
        exchange's totals at every reading (venue_turnover, migration 031).

        The last reading inside a bucket counts. Totals are added up before
        division so small markets cannot carry the same weight as large ones.
        """
        return self._fetch(
            """
            WITH readings AS (
                SELECT exchange, dex, time_bucket(%s::interval, ts) AS bucket,
                       last(volume_24h, ts) AS volume_24h,
                       last(oi_notional, ts) AS oi_notional
                FROM venue_turnover
                WHERE ts >= now() - make_interval(hours => %s)
                GROUP BY exchange, dex, 3
            )
            SELECT exchange, bucket AS ts,
                   sum(volume_24h) AS volume_24h,
                   sum(oi_notional) AS oi_notional,
                   sum(volume_24h) / sum(oi_notional) AS ratio
            FROM readings
            GROUP BY exchange, bucket
            ORDER BY exchange, bucket
            LIMIT 20000
            """,
            (f"{bucket_minutes} minutes", hours),
        )

    def trade_flow_multi(self, symbols: list[str], hours: int, bucket_minutes: int) -> list[Row]:
        """Per-venue order flow for one canonical asset, from the trades_1m
        continuous aggregate (migration 007) — never from the raw tape, which
        is millions of rows a day.

        Re-buckets the 1m aggregate up to `bucket_minutes`; the caller resolves
        which venue-native symbols belong to one asset via SymbolRegistry, same
        contract as funding_series_multi and liquidity_series_multi.

        imbalance_pct is (buys - sells) / total volume: the directional
        pressure measure, positive when takers are lifting offers. It is the
        headline number for settlement behaviour, so it is computed here rather
        than left to every caller to get right.
        """
        if not symbols:
            return []
        bucket = f"{bucket_minutes} minutes"
        return self._fetch(
            """
            SELECT exchange, symbol,
                   time_bucket(%s::interval, bucket) AS ts,
                   sum(trades)       AS trades,
                   sum(volume)       AS volume,
                   sum(buy_volume)   AS buy_volume,
                   sum(sell_volume)  AS sell_volume,
                   sum(notional)     AS notional,
                   sum(large_trades) AS large_trades,
                   sum(large_buy_volume)  AS large_buy_volume,
                   sum(large_sell_volume) AS large_sell_volume,
                   max(max_trade_notional) AS max_trade_notional,
                   CASE WHEN sum(volume) > 0
                        THEN (sum(buy_volume) - sum(sell_volume))
                             / sum(volume) * 100
                        ELSE NULL END AS imbalance_pct,
                   CASE WHEN sum(large_buy_volume) + sum(large_sell_volume) > 0
                        THEN (sum(large_buy_volume) - sum(large_sell_volume))
                             / (sum(large_buy_volume) + sum(large_sell_volume)) * 100
                        ELSE NULL END AS large_imbalance_pct
            FROM trades_1m
            WHERE symbol = ANY(%s)
              AND bucket >= now() - make_interval(hours => %s)
            GROUP BY exchange, symbol, 3
            ORDER BY exchange, symbol, 3
            LIMIT 20000
            """,
            (bucket, symbols, hours),
        )

    # -- venue-wide volume (daily sweep) ----------------------------------------

    def venue_volume(self) -> dict:
        """Latest per-venue totals + the daily CEX-share series.
        cex = binance + bybit; share is of TRACKED venues, not the whole market."""
        latest = self._fetch(
            """
            SELECT DISTINCT ON (exchange)
                   exchange, ts, volume_total, volume_spot, volume_perp
            FROM venue_volume
            ORDER BY exchange, ts DESC
            """
        )
        series = self._fetch(
            """
            SELECT ts,
                   sum(volume_total) FILTER (WHERE exchange IN ('binance','bybit'))
                     / NULLIF(sum(volume_total), 0) * 100    AS cex_share_pct,
                   sum(volume_total)                         AS total
            FROM venue_volume
            WHERE ts >= now() - make_interval(days => 30)
            GROUP BY ts ORDER BY ts
            """
        )
        return {"latest": latest, "series": series}

    # -- health (the internal soak-monitoring page) -----------------------------

    def freshness(self, series: Sequence[tuple[str, str, str, str]]) -> list[Row]:
        """Age of the newest bar of each (exchange, market_type, symbol,
        interval) series — the leading is-it-alive signal. stale_factor = age
        / interval length; > ~3 means the series has stopped, and None means
        it has no bar at all. One newest-first primary-key probe per series,
        so the cost does not grow with history."""
        if not series:
            return []
        exchanges, market_types, symbols, intervals = (list(column) for column in zip(*series))
        return self._fetch(
            """
            SELECT s.exchange, s.market_type, s.symbol, s.interval,
                   newest.ts                                    AS last_ts,
                   now() - newest.ts                            AS age,
                   EXTRACT(EPOCH FROM (now() - newest.ts))
                     / EXTRACT(EPOCH FROM s.interval::interval) AS stale_factor
            FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[])
                 AS s(exchange, market_type, symbol, interval)
            LEFT JOIN LATERAL (
                SELECT o.ts FROM ohlcv o
                WHERE o.exchange = s.exchange AND o.market_type = s.market_type
                  AND o.symbol = s.symbol AND o.interval = s.interval
                ORDER BY o.ts DESC
                LIMIT 1
            ) newest ON TRUE
            ORDER BY stale_factor DESC NULLS FIRST
            """,
            (exchanges, market_types, symbols, intervals),
        )

    def ingest_freshness(self) -> Row | None:
        """Age of the newest bar anywhere — the 'is ingest alive at all' signal
        behind the public-page stale banner. Per-series staleness (one venue
        quietly dead) stays the health page's job via freshness()."""
        rows = self._fetch(
            "SELECT max(ts) AS last_ts, "
            "EXTRACT(EPOCH FROM (now() - max(ts))) AS age_seconds FROM ohlcv"
        )
        return rows[0] if rows and rows[0]["last_ts"] is not None else None

    def job_health(self) -> list[Row]:
        """Current heartbeat state of every scheduled job (job_runs table)."""
        return self._fetch(
            """
            SELECT job_id, last_run_at, last_success_at, last_status,
                   fetched, new_rows, last_error,
                   now() - last_success_at AS since_success
            FROM job_runs
            ORDER BY (last_status = 'fail') DESC, job_id
            """
        )

    def count_view(self, page: str, source: str) -> None:
        """Add one to today's (UTC) tally of `page` opened from `source`. A
        source is whatever the request claims, so once a day holds more tallies
        than real visits make, the rest count as 'other'."""
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO page_views AS tally (day, page, source, views)
                SELECT today.day, %s::text,
                       CASE WHEN (SELECT count(*) FROM page_views AS held WHERE held.day = today.day) < 5000
                            THEN %s::text ELSE 'other' END, 1
                FROM (SELECT (now() AT TIME ZONE 'UTC')::date AS day) AS today
                ON CONFLICT (day, page, source) DO UPDATE SET views = tally.views + 1
                """,
                (page, source),
            )

    def page_views(self, since: date) -> list[Row]:
        """Every daily tally from `since` on (migration 025)."""
        return self._fetch("SELECT day, page, source, views FROM page_views WHERE day >= %s", (since,))

    def wallet_fills(self, addresses: list[str], since: datetime) -> list[Row]:
        """Fills and base-unit totals per tracked wallet, market and side (the
        wallet's own) since `since`, most active first: the wallets page coin
        selector and fill history. Bounded because an all-time rollup reads
        every fill ever stored."""
        return self._fetch(
            """
            SELECT wallet, exchange, symbol, market_type, side,
                   count(*) AS fills, sum(amount) AS total_amount
            FROM wallet_fills
            WHERE wallet = ANY(%s) AND ts >= %s
            GROUP BY 1, 2, 3, 4, 5
            ORDER BY fills DESC
            """,
            (addresses, since),
        )

    def wallet_flows(
        self, symbol: str, addresses: list[str], since: datetime
    ) -> list[Row]:
        """5-minute net signed flow (buys − sells, base units) per wallet for
        one symbol. The wallets page cumulates client-side, so a bucket with no
        fills simply doesn't emit a row."""
        return self._fetch(
            """
            SELECT wallet, time_bucket('5 minutes', ts) AS bucket,
                   sum(CASE WHEN side = 'buy' THEN amount ELSE -amount END) AS net
            FROM wallet_fills
            WHERE symbol = %s AND wallet = ANY(%s) AND ts >= %s
            GROUP BY 1, 2 ORDER BY 2
            """,
            (symbol, addresses, since),
        )

    def wallet_volume_24h(self, addresses: list[str]) -> list[Row]:
        """Quote notional each tracked wallet filled in the last 24h — the
        numerator for the wallet-share meters."""
        return self._fetch(
            "SELECT wallet, sum(price * amount) AS notional, count(*) AS fills "
            "FROM wallet_fills "
            "WHERE wallet = ANY(%s) AND ts >= now() - interval '24 hours' "
            "GROUP BY 1",
            (addresses,),
        )

    def large_trades(self, since: datetime, limit: int) -> list[Row]:
        """Trades at or above each venue's large-trade threshold since `since`,
        newest first, with each Lighter account's owner address once known."""
        return self._fetch(
            """
            SELECT t.ts, t.exchange, t.market_type, t.symbol, t.side, t.price, t.amount,
                   t.price * t.amount AS notional, t.buyer, t.seller,
                   b.l1_address AS buyer_address, s.l1_address AS seller_address
            FROM large_trades t
            LEFT JOIN lighter_accounts b ON t.exchange = 'lighter' AND b.account_index = t.buyer
            LEFT JOIN lighter_accounts s ON t.exchange = 'lighter' AND s.account_index = t.seller
            WHERE t.ts >= %s
            ORDER BY t.ts DESC
            LIMIT %s
            """,
            (since, limit),
        )

    def large_trade_sides(self, since: datetime) -> list[Row]:
        """Large trades since `since` per aggressor side: how many, and their
        notional, over the whole window rather than a page of it."""
        return self._fetch(
            "SELECT side, count(*) AS count, sum(price * amount) AS notional "
            "FROM large_trades WHERE ts >= %s GROUP BY side",
            (since,),
        )

    def wallet_feed(self, addresses: list[str], since: datetime, min_notional: float,
                    limit: int) -> list[Row]:
        """Tracked wallets' newest fills of at least `min_notional` since
        `since`, newest first: the wallets page's live feed. `since` bounds the
        scan when few fills are that large."""
        return self._fetch(
            """
            SELECT ts, wallet, exchange, market_type, symbol, trade_id, side, maker,
                   price, amount, price * amount AS notional
            FROM wallet_fills
            WHERE wallet = ANY(%s) AND ts >= %s AND price * amount >= %s
            ORDER BY ts DESC, trade_id DESC
            LIMIT %s
            """,
            (addresses, since, min_notional, limit),
        )

    def wallet_taker_mix(self, addresses: list[str], since: datetime) -> list[Row]:
        """Each tracked wallet's fills and filled notional per 15 minutes since
        `since`, and the part that took liquidity. Fills whose role is unknown
        are left out of both notionals."""
        return self._fetch(
            """
            SELECT wallet, time_bucket('15 minutes', ts) AS bucket, count(*) AS fills,
                   coalesce(sum(price * amount) FILTER (WHERE maker IS NOT NULL), 0) AS notional,
                   coalesce(sum(price * amount) FILTER (WHERE NOT maker), 0) AS taker_notional
            FROM wallet_fills
            WHERE wallet = ANY(%s) AND ts >= %s
            GROUP BY 1, 2 ORDER BY 2
            """,
            (addresses, since),
        )

    def wallet_taking(self, addresses: list[str], since: datetime) -> list[Row]:
        """Notional each tracked wallet took liquidity for since `since`, per
        market and side: where it crossed the spread."""
        return self._fetch(
            """
            SELECT wallet, exchange, symbol, side, sum(price * amount) AS notional
            FROM wallet_fills
            WHERE wallet = ANY(%s) AND ts >= %s AND NOT maker
            GROUP BY 1, 2, 3, 4
            """,
            (addresses, since),
        )

    def large_trade_accounts(self, since: datetime, limit: int) -> list[Row]:
        """Accounts ranked by the notional of their large trades since `since`,
        on either side: per account its trades, the notional it bought and
        took liquidity for, its latest trade, its three biggest markets and, on
        Lighter, its owner's address once known."""
        return self._fetch(
            """
            WITH parties AS (
                SELECT exchange, buyer AS account, symbol, ts, price * amount AS notional,
                       true AS bought, side = 'buy' AS took
                FROM large_trades WHERE ts >= %s AND buyer IS NOT NULL
                UNION ALL
                SELECT exchange, seller, symbol, ts, price * amount, false, side = 'sell'
                FROM large_trades WHERE ts >= %s AND seller IS NOT NULL
            ), markets AS (
                SELECT exchange, account, symbol, count(*) AS trades,
                       sum(notional) AS notional,
                       coalesce(sum(notional) FILTER (WHERE bought), 0) AS bought,
                       coalesce(sum(notional) FILTER (WHERE took), 0) AS taker_notional,
                       max(ts) AS last_ts
                FROM parties GROUP BY 1, 2, 3
            ), ranked AS (
                SELECT exchange, account, sum(trades)::int AS trades, sum(notional) AS notional,
                       sum(bought) AS bought, sum(taker_notional) AS taker_notional,
                       max(last_ts) AS last_ts,
                       (array_agg(symbol ORDER BY notional DESC))[1:3] AS markets
                FROM markets
                GROUP BY 1, 2
                ORDER BY notional DESC, account
                LIMIT %s
            )
            SELECT r.*, a.l1_address AS address
            FROM ranked r
            LEFT JOIN lighter_accounts a ON r.exchange = 'lighter' AND a.account_index = r.account
            ORDER BY r.notional DESC, r.account
            """,
            (since, since, limit),
        )

    def wallet_accounts_between(self, addresses: list[str], since: datetime,
                                until: datetime) -> list[Row]:
        """Each tracked account's newest snapshot summary between `since` and
        `until`: the positions section reads the latest, and the one about an
        hour earlier for the change."""
        return self._fetch(
            """
            SELECT DISTINCT ON (exchange, wallet) exchange, wallet, ts, equity, positions
            FROM wallet_accounts
            WHERE wallet = ANY(%s) AND ts >= %s AND ts <= %s
            ORDER BY exchange, wallet, ts DESC
            """,
            (addresses, since, until),
        )

    def wallet_positions_at(self, snapshots: list[tuple[str, str, datetime]]) -> list[Row]:
        """The open positions of the given (exchange, wallet, ts) snapshots."""
        if not snapshots:
            return []
        exchanges, wallets, stamps = map(list, zip(*snapshots))
        return self._fetch(
            """
            SELECT p.exchange, p.wallet, p.ts, p.symbol, p.size, p.mark_price, p.entry_price,
                   p.unrealized_pnl
            FROM wallet_positions p
            JOIN unnest(%s::text[], %s::text[], %s::timestamptz[]) AS s(exchange, wallet, ts)
              ON p.exchange = s.exchange AND p.wallet = s.wallet AND p.ts = s.ts
            """,
            (exchanges, wallets, stamps),
        )

    def wallet_position_history(self, symbol: str, addresses: list[str], since: datetime) -> list[Row]:
        """Each tracked account's position in `symbol` at every snapshot since
        `since`, oldest first: zero where the snapshot holds none of it."""
        return self._fetch(
            """
            SELECT a.wallet, a.ts, coalesce(p.size, 0) AS size
            FROM wallet_accounts a
            LEFT JOIN wallet_positions p
              ON p.exchange = a.exchange AND p.wallet = a.wallet AND p.ts = a.ts AND p.symbol = %s
            WHERE a.wallet = ANY(%s) AND a.ts >= %s
            ORDER BY a.ts
            """,
            (symbol, addresses, since),
        )

    def liquidations(self, since: datetime, min_notional: float, limit: int) -> list[Row]:
        """Liquidations of at least `min_notional` since `since`, newest first,
        with a Lighter account's owner address once known."""
        return self._fetch(
            """
            SELECT l.ts, l.exchange, l.symbol, l.side, l.price, l.amount,
                   l.price * l.amount AS notional, l.account, a.l1_address AS address
            FROM liquidations l
            LEFT JOIN lighter_accounts a ON l.exchange = 'lighter' AND a.account_index = l.account
            WHERE l.ts >= %s AND l.price * l.amount >= %s
            ORDER BY l.ts DESC
            LIMIT %s
            """,
            (since, min_notional, limit),
        )

    def liquidation_sides(self, since: datetime, min_notional: float) -> list[Row]:
        """Liquidations of at least `min_notional` since `since` per liquidated
        side: how many, and their notional, over the whole window."""
        return self._fetch(
            "SELECT side, count(*) AS count, sum(price * amount) AS notional "
            "FROM liquidations WHERE ts >= %s AND price * amount >= %s GROUP BY side",
            (since, min_notional),
        )

    def liquidation_totals(self, since: datetime) -> list[Row]:
        """Every stored liquidation since `since`, counted and summed per
        market and liquidated side."""
        return self._fetch(
            "SELECT exchange, symbol, side, count(*) AS count, sum(price * amount)::float8 AS notional "
            "FROM liquidations WHERE ts >= %s GROUP BY exchange, symbol, side",
            (since,),
        )

    def venue_volume_latest(self, exchanges: list[str]) -> dict[str, Any]:
        """Latest daily-sweep total per exchange, keyed — the wallet-share
        denominator. A venue with no sweep yet is simply absent from the dict
        rather than raising, so the meter reads '—' instead of erroring."""
        rows = self._fetch(
            "SELECT DISTINCT ON (exchange) exchange, volume_total FROM venue_volume "
            "WHERE exchange = ANY(%s) ORDER BY exchange, ts DESC",
            (exchanges,),
        )
        return {r["exchange"]: r["volume_total"] for r in rows}

    def execution_samples(self, asset: str, sides: list[str], since: datetime) -> list[Row]:
        """Pre-fee cheapest-venue samples for one coin and the given sides since
        `since`. Floats suffice: the history ranks venues, it does not quote prices."""
        return self._fetch(
            """
            SELECT ts, side, notional_usd::int8 AS notional_usd, venue, status,
                   average_price_usd::float8 AS average_price_usd, fee_factor::float8 AS fee_factor
            FROM execution_samples
            WHERE asset = %s AND side = ANY(%s) AND ts >= %s
            """,
            (asset, sides, since),
        )

    def usual_costs(self, assets: list[str]) -> list[Row]:
        """What opening and closing a position usually costs, before fees, and
        how far the price usually sits from the middle venue's, per asset,
        venue and size, as the scheduler last worked them out (hourly:
        Storage.refresh_usual_costs). Rows it has not touched for a day are left
        out: they describe another day."""
        return self._fetch(
            "SELECT asset, venue, notional_usd::int8 AS notional_usd, captures, filled, spread_bps, gap_bps, "
            "fee_factor, problem "
            "FROM usual_costs WHERE asset = ANY(%s) AND updated_at > now() - interval '1 day'",
            (assets,),
        )

    def recent_fills(self, assets: list[str], notional_usd: int, since: datetime) -> list[Row]:
        """What one order of `notional_usd` bought and sold at on every venue in
        each capture since `since`, before fees. Rows of one asset sharing a
        `ts` were read at the same moment."""
        return self._fetch(
            """
            SELECT asset, ts, venue, side, status, average_price_usd::float8 AS average_price_usd,
                   fee_factor::float8 AS fee_factor
            FROM execution_samples
            WHERE asset = ANY(%s) AND notional_usd = %s AND ts >= %s
            """,
            (assets, notional_usd, since),
        )

    def depth_snapshots(self, asset: str, venue: str, since: datetime, step_seconds: int) -> list[Row]:
        """The latest stored book in each step_seconds slot since `since`,
        oldest first: one real snapshot per heatmap column, never an average."""
        return self._fetch(
            """
            SELECT DISTINCT ON (slot)
                   date_bin(make_interval(secs => %s), ts, TIMESTAMPTZ '2000-01-01 00:00:00+00') AS slot,
                   ts, source, bucket_bps, mid::float8 AS mid, quote_currency,
                   usd_rate::float8 AS usd_rate, book_age_seconds::float8 AS book_age_seconds,
                   bid_reach_bps, ask_reach_bps, bid_levels, ask_levels, bids, asks
            FROM depth_snapshots
            WHERE asset = %s AND venue = %s AND ts >= %s
            ORDER BY slot, ts DESC
            """,
            (step_seconds, asset, venue, since),
        )

    def usual_depth(self, asset: str, bps: int, since: datetime) -> list[Row]:
        """What usually rested within `bps` of the price since `since`, both
        sides together, in USD per venue, and how far the shorter side of the
        venue's book usually reached: less than `bps` makes the figure a
        minimum. Buckets are 1 bp wide, nearest the price first."""
        return self._fetch(
            """
            SELECT venue,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY resting_usd) AS usd,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY reach_bps)   AS reach_bps
            FROM (
                SELECT venue, least(bid_reach_bps, ask_reach_bps)::float8 AS reach_bps,
                       (mid * usd_rate)::float8
                           * (SELECT sum(size) FROM unnest(bids[1:%s] || asks[1:%s]) AS size) AS resting_usd
                FROM depth_snapshots
                WHERE asset = %s AND ts >= %s AND bucket_bps = 1
            ) AS books
            WHERE resting_usd IS NOT NULL
            GROUP BY venue
            """,
            (bps, bps, asset, since),
        )