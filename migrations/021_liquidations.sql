-- ---------------------------------------------------------------------------
-- Liquidations at or above each venue's liquidation_usd (symbols.toml), from
-- Binance's and Bybit's public liquidation streams and the liquidation trades
-- in Lighter's trade stream. Hyperliquid publishes no liquidation feed.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS liquidations (
    exchange       TEXT        NOT NULL,
    symbol         TEXT        NOT NULL,   -- canonical, e.g. BTC/USDT; Lighter's own
    liquidation_id TEXT        NOT NULL,   -- the venue's event key
    ts             TIMESTAMPTZ NOT NULL,
    side           TEXT        NOT NULL,   -- the liquidated position: long or short
    price          NUMERIC     NOT NULL,   -- fill price; Bybit's bankruptcy price
    amount         NUMERIC     NOT NULL,   -- base units
    account        TEXT,                   -- the liquidated account, where named (Lighter)
    PRIMARY KEY (exchange, symbol, liquidation_id, ts)
);
SELECT create_hypertable('liquidations', 'ts', if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS idx_liquidations_ts ON liquidations (ts DESC);
ALTER TABLE liquidations SET (timescaledb.compress, timescaledb.compress_segmentby = 'exchange');
SELECT add_compression_policy('liquidations', INTERVAL '30 days', if_not_exists => TRUE);
