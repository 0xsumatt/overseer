-- ---------------------------------------------------------------------------
-- What each exchange's perps traded in 24 hours and had open, added up at every
-- reading, for the volume / open interest chart.
--
-- Finding every market's last reading in each step of two days took the server 2.3
-- seconds, half of all the work of a front page nobody had opened lately, and 30 days
-- took 15. These totals take a thirtieth of that, in 4,000 small rows a day.
--
-- An exchange's markets are read in one go and share a time, so a minute holds one
-- reading. Hyperliquid's deployers, known by their markets' prefix, are each read on
-- their own and kept apart as `dex`: a step's total is the last reading of each.
--
-- As with ohlcv_1h (030), the view adds the newest readings itself, and the policy
-- first fills it in the background, within minutes. It is right meanwhile, only slower.
-- ---------------------------------------------------------------------------
CREATE MATERIALIZED VIEW IF NOT EXISTS venue_turnover
WITH (timescaledb.continuous, timescaledb.materialized_only = false,
      timescaledb.create_group_indexes = false) AS
SELECT exchange,
       CASE WHEN strpos(symbol, ':') > 0 THEN split_part(symbol, ':', 1) ELSE '' END AS dex,
       time_bucket(INTERVAL '1 minute', ts) AS ts,
       sum(volume_24h) AS volume_24h,
       sum(open_interest * mark_price) AS oi_notional
FROM liquidity
WHERE volume_24h >= 0 AND open_interest > 0 AND mark_price > 0
GROUP BY 1, 2, 3
WITH NO DATA;

SELECT add_continuous_aggregate_policy('venue_turnover',
    start_offset      => NULL,
    end_offset        => INTERVAL '10 minutes',
    schedule_interval => INTERVAL '10 minutes',
    if_not_exists     => TRUE);

ALTER MATERIALIZED VIEW venue_turnover SET (timescaledb.compress,
    timescaledb.compress_segmentby = 'exchange, dex');
SELECT add_compression_policy('venue_turnover', INTERVAL '30 days', if_not_exists => TRUE);
