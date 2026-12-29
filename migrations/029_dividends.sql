-- ---------------------------------------------------------------------------
-- When stocks pay dividends (README, "Dividends").
--
-- Both tables are filled hourly from Backpack's calendar of US-listed stocks.
-- The dates it lacks are in symbols.toml instead, as `ex_dates`.
-- ---------------------------------------------------------------------------

-- The stocks the calendar covers. A company here with no dividend below has none
-- coming, for as long as the calendar is being read.
CREATE TABLE IF NOT EXISTS dividend_calendar (
    stock      TEXT        PRIMARY KEY,    -- its US ticker, which is also our asset id: NVDA
    checked_at TIMESTAMPTZ NOT NULL        -- when the calendar last listed it
);

CREATE TABLE IF NOT EXISTS dividends (
    stock     TEXT        NOT NULL,
    ex_date   DATE        NOT NULL,        -- the first day it trades without the dividend
    per_share NUMERIC     NOT NULL,        -- in dollars, all of that day's together
    seen_at   TIMESTAMPTZ NOT NULL,        -- when the calendar last had it; one it dropped was called off
    PRIMARY KEY (stock, ex_date)
);
