-- Migration 2 (2026-12-26). Shadow near-miss trades: hypothetical entries
-- recorded when an asset nearly passed the entry gates, resolved against
-- later prices. No money, no ledger rows: pure learning signal so a quiet
-- week still says whether the gates are too strict or correctly strict.
-- Applied by zbot/db.py inside one transaction: no BEGIN/COMMIT here.

CREATE TABLE shadow_trades (
    id           INTEGER PRIMARY KEY,
    asset        TEXT NOT NULL CHECK (asset IN ('BTC','GLD','EURUSD','SPY')),
    side         TEXT NOT NULL CHECK (side IN ('LONG','SHORT')),
    opened_at    TEXT NOT NULL,
    entry_price  REAL NOT NULL CHECK (entry_price > 0),
    stop_loss    REAL NOT NULL CHECK (stop_loss > 0),
    take_profit  REAL NOT NULL CHECK (take_profit > 0),
    score        REAL NOT NULL,
    gate_codes   TEXT NOT NULL DEFAULT '',   -- gates that blocked the entry
    status       TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','CLOSED')),
    closed_at    TEXT,
    exit_price   REAL,
    exit_reason  TEXT,                        -- STOP|TARGET|TIME
    r_multiple   REAL                         -- (exit-entry)/|entry-stop|, signed
);
CREATE UNIQUE INDEX ux_shadow_open_per_asset
    ON shadow_trades(asset) WHERE status = 'OPEN';
