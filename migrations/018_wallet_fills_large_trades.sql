-- ---------------------------------------------------------------------------
-- Tracked wallets and large trades, both read from the trade streams.
--
-- Hyperliquid's and Lighter's public trade streams name both accounts of every
-- trade, so one stream of every market serves both: each trade involving a
-- tracked account ([[wallets]] in symbols.toml) is a fill here, and each trade
-- at or above a venue's large_trade_usd is kept with both accounts. This
-- replaces the 30-second REST polling of tracked accounts, which wrote into
-- `trades` with the wallet's own side in a column meant for the aggressor's.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS wallet_fills (
    exchange    TEXT        NOT NULL,
    market_type TEXT        NOT NULL,
    symbol      TEXT        NOT NULL,      -- venue-native, e.g. BTC, xyz:NVDA
    trade_id    TEXT        NOT NULL,
    wallet      TEXT        NOT NULL,      -- the tracked account
    ts          TIMESTAMPTZ NOT NULL,
    side        TEXT        NOT NULL,      -- the wallet's own side
    maker       BOOLEAN,                   -- its order was resting; NULL if unknown
    price       NUMERIC     NOT NULL,
    amount      NUMERIC     NOT NULL,      -- base units
    -- A trade between two tracked accounts is a fill for each.
    PRIMARY KEY (exchange, symbol, trade_id, wallet, ts)
);
SELECT create_hypertable('wallet_fills', 'ts', if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS idx_wallet_fills_wallet ON wallet_fills (wallet, ts DESC);
ALTER TABLE wallet_fills SET (timescaledb.compress, timescaledb.compress_segmentby = 'wallet');
SELECT add_compression_policy('wallet_fills', INTERVAL '7 days', if_not_exists => TRUE);

CREATE TABLE IF NOT EXISTS large_trades (
    exchange    TEXT        NOT NULL,
    market_type TEXT        NOT NULL,
    symbol      TEXT        NOT NULL,
    trade_id    TEXT        NOT NULL,
    ts          TIMESTAMPTZ NOT NULL,
    side        TEXT        NOT NULL,      -- the aggressor's
    price       NUMERIC     NOT NULL,
    amount      NUMERIC     NOT NULL,      -- base units; notional is price * amount
    buyer       TEXT,                      -- NULL where the venue names no accounts
    seller      TEXT,
    PRIMARY KEY (exchange, symbol, trade_id, ts)
);
SELECT create_hypertable('large_trades', 'ts', if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS idx_large_trades_ts ON large_trades (ts DESC);
ALTER TABLE large_trades SET (timescaledb.compress, timescaledb.compress_segmentby = 'exchange');
SELECT add_compression_policy('large_trades', INTERVAL '30 days', if_not_exists => TRUE);

-- The polling jobs are gone; their heartbeat rows would stay on /health and in
-- the daily digest for ever, since nothing else prunes job_runs.
DELETE FROM job_runs WHERE job_id LIKE 'fills:%';

-- Fills the polling jobs wrote stay in `trades` (wallet_address set) but
-- nothing reads them now. Deleting them rewrites compressed chunks, so it is
-- left for a quiet moment:
--   DELETE FROM trades WHERE wallet_address IS NOT NULL;
--   DROP INDEX IF EXISTS idx_trades_wallet;
