-- ---------------------------------------------------------------------------
-- A captured market's taker rate relative to its venue's tier rate, where a
-- venue's markets differ: trade[XYZ]'s HIP-3 markets pay a tenth in growth
-- mode, and their deployer fee scale can change. The cheapest-venue history
-- applies fees when read, so it needs each sample's factor; NULL where the
-- venue's tier rate applies as published, or for samples captured before this.
-- ---------------------------------------------------------------------------
ALTER TABLE execution_samples ADD COLUMN IF NOT EXISTS fee_factor NUMERIC;
