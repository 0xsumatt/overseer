-- ---------------------------------------------------------------------------
-- Tracked wallets' open perp positions, snapshotted every five minutes by the
-- scheduler's positions:<venue> jobs from each venue's public account reads.
-- Neither venue serves position history, so it builds from the first snapshot.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS wallet_positions (
    exchange       TEXT        NOT NULL,
    wallet         TEXT        NOT NULL,
    symbol         TEXT        NOT NULL,   -- venue-native, e.g. BTC, xyz:NVDA
    ts             TIMESTAMPTZ NOT NULL,   -- the snapshot, shared by its rows
    size           NUMERIC     NOT NULL,   -- signed base units: + long, - short
    mark_price     NUMERIC,
    entry_price    NUMERIC,
    unrealized_pnl NUMERIC,
    PRIMARY KEY (exchange, wallet, symbol, ts)
);
SELECT create_hypertable('wallet_positions', 'ts', if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS idx_wallet_positions_wallet ON wallet_positions (wallet, ts DESC);
ALTER TABLE wallet_positions SET (timescaledb.compress, timescaledb.compress_segmentby = 'wallet');
SELECT add_compression_policy('wallet_positions', INTERVAL '7 days', if_not_exists => TRUE);

-- One row per account per snapshot, positions or not: a flat account reads as
-- flat rather than missing. equity is NULL where the venue reports none per
-- market (Hyperliquid's shared-balance account modes).
CREATE TABLE IF NOT EXISTS wallet_accounts (
    exchange  TEXT        NOT NULL,
    wallet    TEXT        NOT NULL,
    ts        TIMESTAMPTZ NOT NULL,
    equity    NUMERIC,
    positions INTEGER     NOT NULL,
    PRIMARY KEY (exchange, wallet, ts)
);
SELECT create_hypertable('wallet_accounts', 'ts', if_not_exists => TRUE);
ALTER TABLE wallet_accounts SET (timescaledb.compress, timescaledb.compress_segmentby = 'wallet');
SELECT add_compression_policy('wallet_accounts', INTERVAL '7 days', if_not_exists => TRUE);
