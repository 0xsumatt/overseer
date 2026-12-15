-- ---------------------------------------------------------------------------
-- The Ethereum (L1) address that owns each Lighter account seen in a large
-- trade. Lighter's public trades name accounts only by index; the scheduler's
-- accounts:lighter job looks each new one up once, so the wallets page can show
-- the address an owner also uses elsewhere, Hyperliquid included.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS lighter_accounts (
    account_index TEXT        PRIMARY KEY,   -- as large_trades.buyer/seller hold it
    l1_address    TEXT,                      -- lower case; NULL when Lighter has no such account
    resolved_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
