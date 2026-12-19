-- Migration 1. All timestamps are UTC ISO-8601 text ending in 'Z'.
-- Applied by zbot/db.py inside one transaction: no BEGIN/COMMIT here.

CREATE TABLE cycles (
    cycle_id     TEXT PRIMARY KEY,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    status       TEXT NOT NULL DEFAULT 'RUNNING'
                 CHECK (status IN ('RUNNING','OK','FAILED')),
    error        TEXT
);

CREATE TABLE heartbeat (
    component    TEXT PRIMARY KEY,
    last_beat_at TEXT NOT NULL,
    detail       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE decisions (
    id                      INTEGER PRIMARY KEY,
    cycle_id                TEXT NOT NULL REFERENCES cycles(cycle_id),
    asset                   TEXT NOT NULL CHECK (asset IN ('BTC','GLD','EURUSD','SPY')),
    action                  TEXT NOT NULL CHECK (action IN ('BUY','SELL','HOLD','VETO','MARKET_CLOSED')),
    side                    TEXT NOT NULL CHECK (side IN ('LONG','SHORT','NONE')),
    reason                  TEXT NOT NULL CHECK (length(reason) <= 140),
    entry_price             REAL NOT NULL,
    stop_loss               REAL NOT NULL,
    take_profit             REAL NOT NULL,
    size_pct                REAL NOT NULL,
    size_usd                REAL NOT NULL,
    risk_usd                REAL NOT NULL,
    confidence              REAL NOT NULL,
    net_sentiment           REAL NOT NULL,
    sentiment_explanation   TEXT NOT NULL,
    data_timestamp          TEXT NOT NULL,
    data_source             TEXT NOT NULL,
    data_age_s              INTEGER NOT NULL,
    next_trigger            TEXT NOT NULL,
    veto_codes              TEXT NOT NULL CHECK (json_valid(veto_codes)),
    levels_are_hypothetical INTEGER NOT NULL CHECK (levels_are_hypothetical IN (0,1)),
    is_test_trade           INTEGER NOT NULL CHECK (is_test_trade IN (0,1)),
    created_at              TEXT NOT NULL,
    UNIQUE (cycle_id, asset)
);

CREATE TABLE positions (
    id               INTEGER PRIMARY KEY,
    open_decision_id INTEGER NOT NULL UNIQUE REFERENCES decisions(id),
    asset            TEXT NOT NULL CHECK (asset IN ('BTC','GLD','EURUSD','SPY')),
    side             TEXT NOT NULL CHECK (side = 'LONG' OR (side = 'SHORT' AND asset = 'EURUSD')),
    status           TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','CLOSED')),
    opened_at        TEXT NOT NULL,
    entry_price      REAL NOT NULL CHECK (entry_price > 0),
    qty              REAL NOT NULL CHECK (qty > 0),
    size_usd         REAL NOT NULL CHECK (size_usd > 0),
    risk_usd         REAL NOT NULL,
    initial_stop     REAL NOT NULL,   -- defines 1R
    stop_loss        REAL NOT NULL,   -- moves with breakeven/trailing
    take_profit      REAL NOT NULL,
    entry_cost_usd   REAL NOT NULL,
    is_test_trade    INTEGER NOT NULL DEFAULT 0 CHECK (is_test_trade IN (0,1))
);
CREATE UNIQUE INDEX ux_open_per_asset ON positions(asset) WHERE status = 'OPEN';
CREATE UNIQUE INDEX ux_single_test_trade ON positions(is_test_trade) WHERE is_test_trade = 1;
CREATE TRIGGER trg_max_open BEFORE INSERT ON positions
WHEN NEW.status = 'OPEN'
 AND (SELECT COUNT(*) FROM positions WHERE status = 'OPEN') >= 2
BEGIN
    SELECT RAISE(ABORT, 'POSITION_CAP');
END;

CREATE TABLE trades (
    id            INTEGER PRIMARY KEY,
    position_id   INTEGER NOT NULL UNIQUE REFERENCES positions(id),
    asset         TEXT NOT NULL,
    side          TEXT NOT NULL CHECK (side IN ('LONG','SHORT')),
    opened_at     TEXT NOT NULL,
    closed_at     TEXT NOT NULL,
    entry_price   REAL NOT NULL,
    exit_price    REAL NOT NULL,
    qty           REAL NOT NULL,
    gross_pnl_usd REAL NOT NULL,
    costs_usd     REAL NOT NULL,      -- both sides
    net_pnl_usd   REAL NOT NULL,
    exit_reason   TEXT NOT NULL,
    is_test_trade INTEGER NOT NULL CHECK (is_test_trade IN (0,1))
);
CREATE VIEW strategy_trades AS SELECT * FROM trades WHERE is_test_trade = 0;
CREATE VIEW test_trades     AS SELECT * FROM trades WHERE is_test_trade = 1;

-- Append-only cash movements. TEST is a separate ledger starting at 0.
CREATE TABLE ledger (
    id          INTEGER PRIMARY KEY,
    entry_key   TEXT NOT NULL UNIQUE,   -- e.g. 'trade:12:close'
    ledger      TEXT NOT NULL CHECK (ledger IN ('STRATEGY','TEST')),
    ts          TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('DEPOSIT','PNL','COST')),
    amount_usd  REAL NOT NULL,
    trade_id    INTEGER REFERENCES trades(id)
);
INSERT INTO ledger (entry_key, ledger, ts, kind, amount_usd)
VALUES ('initial', 'STRATEGY', strftime('%Y-%m-%dT%H:%M:%SZ','now'), 'DEPOSIT', 10000);

CREATE TABLE equity_snapshots (       -- strategy only; drives halts
    ts         TEXT PRIMARY KEY,
    equity_usd REAL NOT NULL,
    peak_usd   REAL NOT NULL
);

CREATE TABLE halts (
    id         INTEGER PRIMARY KEY,
    code       TEXT NOT NULL CHECK (code IN ('DAILY_HALT','WEEKLY_HALT','DRAWDOWN_HALT','COOLDOWN')),
    asset      TEXT NOT NULL DEFAULT '',  -- '' = whole portfolio
    starts_at  TEXT NOT NULL,
    ends_at    TEXT,                      -- NULL = until /resume
    cleared_at TEXT,
    UNIQUE (code, asset, starts_at)
);

CREATE TABLE forecasts (
    id            INTEGER PRIMARY KEY,
    source        TEXT NOT NULL,
    asset         TEXT NOT NULL,
    forecast_date TEXT NOT NULL,
    low           REAL NOT NULL,
    high          REAL NOT NULL,
    confidence    REAL NOT NULL CHECK (confidence BETWEEN 0 AND 100),
    outcome       TEXT CHECK (outcome IN ('HIT','MISS_LOW','MISS_HIGH')),  -- NULL = pending
    resolved_at   TEXT,
    CHECK (low <= high),
    UNIQUE (source, asset, forecast_date)
);

CREATE TABLE rotation_reviews (
    id          INTEGER PRIMARY KEY,
    review_date TEXT NOT NULL UNIQUE,
    period      TEXT NOT NULL,          -- e.g. '2027-H1'
    provisional INTEGER NOT NULL DEFAULT 1 CHECK (provisional IN (0,1)),
    summary     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE leader_scores (
    review_id INTEGER NOT NULL REFERENCES rotation_reviews(id),
    asset     TEXT NOT NULL,
    score     REAL NOT NULL,
    rank      INTEGER NOT NULL,
    is_leader INTEGER NOT NULL CHECK (is_leader IN (0,1)),
    PRIMARY KEY (review_id, asset)
);

CREATE TABLE sent_messages (
    dedupe_key          TEXT PRIMARY KEY,  -- e.g. 'briefing:2027-01-05'
    kind                TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('PENDING','SENT','FAILED')),
    created_at          TEXT NOT NULL,
    sent_at             TEXT,
    telegram_message_id INTEGER
);

CREATE TABLE news_cache (
    headline_id TEXT PRIMARY KEY,          -- hash of normalised headline
    sentiment   REAL NOT NULL,
    relevance   REAL NOT NULL,
    type        TEXT NOT NULL,
    scored_at   TEXT NOT NULL
);

CREATE TABLE api_usage (                   -- LLM and Twelve Data budgets
    id       INTEGER PRIMARY KEY,
    provider TEXT NOT NULL,
    ts       TEXT NOT NULL,
    credits  INTEGER NOT NULL DEFAULT 1,
    ok       INTEGER NOT NULL CHECK (ok IN (0,1))
);
CREATE INDEX ix_api_usage ON api_usage(provider, ts);
