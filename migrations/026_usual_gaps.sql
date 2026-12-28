-- ---------------------------------------------------------------------------
-- Where each venue's price usually sits among the others, beside what it
-- usually costs. Venues price an asset at steady distances from one another
-- (their own index, Tether or dollars, funding), so a gap only means something
-- against its usual size. The same hourly job fills it.
-- ---------------------------------------------------------------------------
ALTER TABLE usual_costs
    ADD COLUMN IF NOT EXISTS gap_bps DOUBLE PRECISION;   -- median distance from the middle venue's price
