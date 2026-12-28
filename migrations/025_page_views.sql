-- ---------------------------------------------------------------------------
-- How often each page is opened, and from where, as a daily tally.
--
-- One row per day, page and source, counting up. Nothing else about a visit is
-- written down: no address, browser, country or time of day, so a row cannot
-- be traced to anyone and no two visits can be tied together (web/visits.py).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS page_views (
    day    DATE    NOT NULL,   -- UTC
    page   TEXT    NOT NULL,   -- its path, e.g. /perps/nvda
    source TEXT    NOT NULL,   -- a site's name, or one of web/visits.py's: '' is another page here
    views  INTEGER NOT NULL,
    PRIMARY KEY (day, page, source)
);
