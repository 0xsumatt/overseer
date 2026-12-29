-- ---------------------------------------------------------------------------
-- What cannot be fetched again later.
--
-- Most data here could be read back from the exchanges tomorrow. These four
-- records could not: the exchanges do not serve their history (README,
-- "Time-limited data"). They cover every market a venue lists, not only the
-- assets in symbols.toml, and no page reads them yet.
--
-- Figures are REAL: right to seven digits, a thousandth of a basis point.
-- ---------------------------------------------------------------------------

-- Every market's price, funding, open interest and volume, every five minutes.
CREATE TABLE IF NOT EXISTS market_snapshots (
    exchange               TEXT        NOT NULL,
    symbol                 TEXT        NOT NULL,   -- as in the other tables: BTC/USDT, xyz:NVDA
    ts                     TIMESTAMPTZ NOT NULL,   -- our clock
    mark_price             REAL,       -- QFEX publishes none: its index stands in
    index_price            REAL,
    funding_rate           REAL,       -- the next payment's, as a fraction, as it stood
    funding_interval_hours SMALLINT,
    open_interest          REAL,       -- base units; NULL on Binance, which archives its own
    volume_24h             REAL,       -- in the quote currency
    PRIMARY KEY (exchange, symbol, ts)
);
SELECT create_hypertable('market_snapshots', 'ts', chunk_time_interval => INTERVAL '1 day',
                         if_not_exists => TRUE);
ALTER TABLE market_snapshots SET (timescaledb.compress,
    timescaledb.compress_segmentby = 'exchange, symbol');
SELECT add_compression_policy('market_snapshots', INTERVAL '2 days', if_not_exists => TRUE);

-- Whole order books, best price first, out to 10% from the middle, every fifteen
-- minutes, on the venues whose books no archive we found keeps. An empty side is
-- an empty array: nothing was resting there.
CREATE TABLE IF NOT EXISTS market_books (
    exchange   TEXT        NOT NULL,
    symbol     TEXT        NOT NULL,
    ts         TIMESTAMPTZ NOT NULL,   -- when this book was read
    bid_prices REAL[]      NOT NULL,
    bid_sizes  REAL[]      NOT NULL,   -- base units
    ask_prices REAL[]      NOT NULL,
    ask_sizes  REAL[]      NOT NULL,
    PRIMARY KEY (exchange, symbol, ts)
);
SELECT create_hypertable('market_books', 'ts', chunk_time_interval => INTERVAL '1 day',
                         if_not_exists => TRUE);
ALTER TABLE market_books SET (timescaledb.compress,
    timescaledb.compress_segmentby = 'exchange, symbol');
SELECT add_compression_policy('market_books', INTERVAL '2 days', if_not_exists => TRUE);

-- Leverage and margin limits, fees, funding caps, order sizes, hours and status,
-- as each venue publishes them, checked hourly. A row is written only when a
-- market's rules differ from its last row, so each holds until the next.
CREATE TABLE IF NOT EXISTS market_rules (
    venue   TEXT        NOT NULL,   -- symbols.toml venue id, as in venue_listings
    symbol  TEXT        NOT NULL,   -- '' holds what applies to the whole venue
    seen_at TIMESTAMPTZ NOT NULL,   -- when they were first seen, up to an hour late
    rules   JSONB,                  -- NULL: the venue stopped publishing this market
    PRIMARY KEY (venue, symbol, seen_at)
);

-- How each exchange answered, minute by minute. No row means nobody was asking.
-- An exchange is down where most tries failed while others' did not: when every
-- exchange fails at once, the fault is our own connection.
CREATE TABLE IF NOT EXISTS exchange_uptime (
    exchange   TEXT        NOT NULL,
    kind       TEXT        NOT NULL,   -- 'api': our requests; 'stream': checks on our open connections
    ts         TIMESTAMPTZ NOT NULL,   -- the minute's start
    tries      INT         NOT NULL,
    failed     INT         NOT NULL,   -- no answer, a server error, or a dropped connection
    refused    INT         NOT NULL,   -- told to slow down (HTTP 429): our doing, not an outage
    median_ms  REAL,                   -- of the requests it answered
    slowest_ms REAL,
    PRIMARY KEY (exchange, kind, ts)
);
SELECT create_hypertable('exchange_uptime', 'ts', if_not_exists => TRUE);
ALTER TABLE exchange_uptime SET (timescaledb.compress,
    timescaledb.compress_segmentby = 'exchange, kind');
SELECT add_compression_policy('exchange_uptime', INTERVAL '7 days', if_not_exists => TRUE);

-- The 1-minute flow now covers every Hyperliquid and Lighter market, several
-- times the rows: compress it after two days instead of thirty (see 023).
SELECT set_chunk_time_interval('trades_1m', INTERVAL '1 day');
SELECT remove_compression_policy('trades_1m', if_exists => TRUE);
SELECT add_compression_policy('trades_1m', INTERVAL '2 days', if_not_exists => TRUE);
SELECT compress_chunk(chunk, if_not_compressed => TRUE)
FROM show_chunks('trades_1m', older_than => INTERVAL '2 days') AS chunk;
