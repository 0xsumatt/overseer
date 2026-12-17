-- ---------------------------------------------------------------------------
-- Drop two database objects nothing reads or writes:
--
-- * leveraged_token_stats (migration 006): Hylo pool stats. No job ever
--   wrote it, and the Hylo adapter is gone.
-- * ohlcv_1h (migration 001): an hourly continuous aggregate refreshed every
--   hour, while every candle is bucketed from the 1-minute ohlcv rows on read.
--   Dropping it also removes its refresh policy.
-- ---------------------------------------------------------------------------
DROP TABLE IF EXISTS leveraged_token_stats;
DROP MATERIALIZED VIEW IF EXISTS ohlcv_1h;
