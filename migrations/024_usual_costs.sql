-- ---------------------------------------------------------------------------
-- What opening and closing a position usually costs, ready for the asset pages.
--
-- One row per asset, venue and trade size, overwritten every hour by the
-- scheduler (usual_costs:hourly) from the past day of execution_samples: half a
-- million rows, too slow a read for a visitor to wait on. Costs are before
-- fees, like the samples, so a fee change never rewrites them. Nothing here is
-- original: the samples stay, and the table can be rebuilt from them.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS usual_costs (
    asset        TEXT             NOT NULL,
    venue        TEXT             NOT NULL,
    notional_usd NUMERIC          NOT NULL,
    updated_at   TIMESTAMPTZ      NOT NULL,
    captures     INT              NOT NULL,   -- in that day
    filled       INT              NOT NULL,   -- of them, how many priced both a buy and a sell
    spread_bps   DOUBLE PRECISION,            -- median gap between the two; NULL when none did
    fee_factor   DOUBLE PRECISION,            -- the market's own fee factor (HIP-3 only)
    problem      TEXT,                        -- commonest reason the others did not
    PRIMARY KEY (asset, venue, notional_usd)
);
