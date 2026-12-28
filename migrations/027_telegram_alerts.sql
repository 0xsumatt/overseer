-- ---------------------------------------------------------------------------
-- The alerts people have set with our Telegram bot (scheduler/telegram.py).
--
-- This is everything kept about a person: the number of their chat with the
-- bot, which only the bot can write to, and what they asked to be told. No name,
-- username or message. Sending /stop, or blocking the bot, deletes their rows.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS telegram_alerts (
    chat_id BIGINT           NOT NULL,
    kind    TEXT             NOT NULL,                -- gap | funding
    asset   TEXT             NOT NULL,                -- '' is every asset
    level   DOUBLE PRECISION NOT NULL,                -- bps left after costs
    told    JSONB            NOT NULL DEFAULT '{}',   -- asset -> [when last reported, bps it left then]
    PRIMARY KEY (chat_id, kind, asset)
);
