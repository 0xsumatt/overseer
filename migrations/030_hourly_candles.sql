-- ---------------------------------------------------------------------------
-- Hourly candles, ready made, for charts of more than a month.
--
-- Merging one market's five months of 1-minute rows took the server half a
-- second, so four charts of ten venues took ten, near the twelve the page waits,
-- and longer every month. These take a twentieth of that. (001 had such a view and
-- 022 dropped it: nothing read it while charts stopped at seven days.)
--
-- The view adds the newest minutes itself (materialized_only = false), so it is
-- never behind ohlcv. The policy first fills it, in the background and within
-- minutes, and the view is right meanwhile, only slower. Then it refreshes hourly
-- whichever hours have changed, however old: a new market's backfill reaches days back.
-- ---------------------------------------------------------------------------
CREATE MATERIALIZED VIEW IF NOT EXISTS ohlcv_1h
WITH (timescaledb.continuous, timescaledb.materialized_only = false,
      timescaledb.create_group_indexes = false) AS
SELECT exchange, market_type, symbol, time_bucket(INTERVAL '1 hour', ts) AS ts,
       first(open, ts) AS open, max(high) AS high, min(low) AS low,
       last(close, ts) AS close, sum(volume) AS volume
FROM ohlcv
WHERE interval = '1m'
GROUP BY 1, 2, 3, 4
WITH NO DATA;

CREATE INDEX IF NOT EXISTS ohlcv_1h_market_ts ON ohlcv_1h (exchange, market_type, symbol, ts DESC);

SELECT add_continuous_aggregate_policy('ohlcv_1h',
    start_offset      => NULL,
    end_offset        => INTERVAL '1 hour',
    schedule_interval => INTERVAL '1 hour',
    if_not_exists     => TRUE);

ALTER MATERIALIZED VIEW ohlcv_1h SET (timescaledb.compress,
    timescaledb.compress_segmentby = 'exchange, market_type, symbol');
SELECT add_compression_policy('ohlcv_1h', INTERVAL '30 days', if_not_exists => TRUE);
