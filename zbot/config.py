"""Static configuration. PAPER ONLY. Lines marked ASSUMPTION are adjustable defaults."""
from __future__ import annotations

import os
from dataclasses import dataclass
from types import MappingProxyType

# --- Portfolio and limits -------------------------------------------------
STARTING_EQUITY_USD = 10_000.0
CASH_RESERVE_USD = 2_000.0
MAX_OPEN_POSITIONS = 2          # also enforced by a trigger in schema.sql
MAX_POSITIONS_PER_ASSET = 1     # also enforced by a unique index
MAX_SIZE_PCT = 10.0
MAX_EXPOSURE_PCT = 20.0
RISK_PER_TRADE_PCT = 1.0

# --- Halts ----------------------------------------------------------------
DAILY_LOSS_HALT_PCT = 2.0
WEEKLY_LOSS_HALT_PCT = 4.0
DRAWDOWN_HALT_PCT = 10.0        # from peak equity; cleared only by /resume
COOLDOWN_HOURS = 24             # ASSUMPTION: per asset, after a stop-out
# ASSUMPTION: day and ISO-week boundaries for halts are UTC.

# --- Data and cycles ------------------------------------------------------
CYCLE_MINUTES = 30
ENTRY_TIMEFRAME = "4h"          # closed bars only
REGIME_TIMEFRAME = "1d"
# Age of the latest price sample, NOT of the last closed 4h/daily bar.
STALE_DATA_MAX_AGE_S = 75 * 60
BINANCE_BASE_URL = "https://data-api.binance.vision"
TWELVEDATA_BASE_URL = "https://api.twelvedata.com"
TWELVEDATA_CREDITS_PER_MIN = 8
TWELVEDATA_CREDITS_PER_DAY = 800

# --- LLM (news scoring only) ----------------------------------------------
LLM_MAX_CALLS_PER_DAY = 48      # one batched call per cycle, fallback included
LLM_PROVIDERS = ("groq", "openrouter")

# --- Briefing -------------------------------------------------------------
BRIEFING_HOUR = 22
BRIEFING_MINUTE = 0
DEFAULT_TZ = "Asia/Dubai"

# --- Strategy specs (used by later parts) ---------------------------------
MIN_OPPORTUNITY_SCORE = 65      # 0..100
MIN_NET_SENTIMENT = -0.2        # -1..1
ATR_STOP_MULT = 2.0
ATR_TARGET_MULT = 3.0
BREAKEVEN_AT_R = 1.0
TRAIL_AFTER_R = 2.0
TRAIL_ATR_MULT = 2.0
EXIT_EMA_PERIOD = 50            # exit on 4h close beyond EMA50
MAX_HOLD_DAYS = 10
TEST_TRADE_MAX_SIZE_PCT = 10.0
TEST_TRADE_MIN_CONFIDENCE = 70  # strictly greater than; confidence is 0..100
TEST_TRADE_LIMIT = 1

# --- Activity: tiered size, shadow near-misses, exploration ---------------
# Added 2026-12-26 after a 7-day test with zero trades: the gates were never
# the problem on their own, but nothing was learned from near-misses and no
# controlled activity existed to judge the strategy by.
FULL_SIZE_SCORE = 75            # score >= this: full size; 65..74: half size
SHADOW_MIN_SCORE = 55           # near-miss shadow tracking floor
SHADOW_MAX_GATES = 3            # shadow-log up to 3 failed gates (incl. REGIME)
RUNS_EXPECTED_PER_DAY = 48      # one cycle slot every CYCLE_MINUTES
RUNS_ALERT_BELOW_PER_DAY = 12   # wake-up collapse alert threshold (24h)
EXPLORE_IDLE_HOURS = 72         # no entry for this long => exploration armed
EXPLORE_MIN_SCORE = 55          # still needs regime/EMA/ATR/sentiment gates
EXPLORE_SIZE_FACTOR = 0.25      # quarter of the normal risk-based size
EXPLORE_MAX_PER_DAY = 1

VETO_CODES = (
    "STALE_DATA", "MISSING_FIELD", "ABNORMAL_RANGE", "LLM_INVALID",
    "EVENT_RISK", "EXPOSURE_CAP", "POSITION_CAP", "DAILY_HALT",
    "WEEKLY_HALT", "DRAWDOWN_HALT", "COOLDOWN",
)

# --- Asset registry and costs ---------------------------------------------
LEADER_PERIOD = ("2027-01-01", "2027-06-30")  # provisional


@dataclass(frozen=True)
class Asset:
    key: str
    provider: str                 # "binance" | "twelvedata"
    data_symbol: str
    calendar: str                 # "24_7" | "fx" | "us_equity"
    cap_usd: float
    shortable: bool = False
    fee_rate: float = 0.0         # fraction of notional, per side
    slippage_rate: float = 0.0    # fraction of notional, per side
    pip_size: float = 0.0
    spread_pips: float = 0.0      # full bid/ask spread; half is paid per side
    slippage_pips: float = 0.0    # per side
    max_bar_move_pct: float = 10.0  # ASSUMPTION: ABNORMAL_RANGE, one 4h bar

    def cost_per_side_usd(self, notional_usd: float, price: float) -> float:
        if notional_usd < 0 or price <= 0:
            raise ValueError("notional must be >= 0 and price > 0")
        pips = self.spread_pips / 2 + self.slippage_pips
        rate = self.fee_rate + self.slippage_rate + pips * self.pip_size / price
        return notional_usd * rate


ASSETS = MappingProxyType({
    "BTC": Asset("BTC", "binance", "BTCUSDT", "24_7", 1_500.0,
                 fee_rate=0.001, slippage_rate=0.0005, max_bar_move_pct=15.0),
    "GLD": Asset("GLD", "twelvedata", "GLD", "us_equity", 2_000.0,
                 slippage_rate=0.0003, max_bar_move_pct=5.0),
    "EURUSD": Asset("EURUSD", "twelvedata", "EUR/USD", "fx", 2_000.0,
                    shortable=True, pip_size=0.0001, spread_pips=1.0,
                    slippage_pips=0.5, max_bar_move_pct=2.0),
    "SPY": Asset("SPY", "twelvedata", "SPY", "us_equity", 2_500.0,
                 slippage_rate=0.0003, max_bar_move_pct=5.0),
})


# --- Environment ----------------------------------------------------------
@dataclass(frozen=True, repr=False)   # repr off so secrets never reach logs
class Settings:
    mode: str
    db_path: str
    tz: str
    telegram_bot_token: str
    telegram_chat_id: str
    twelvedata_api_key: str
    groq_api_key: str
    openrouter_api_key: str


def load_settings() -> Settings:
    env = os.environ.get
    mode = env("ZBOT_MODE", "paper")
    if mode != "paper":
        raise RuntimeError("ZBOT_MODE must be 'paper'")
    return Settings(
        mode=mode,
        db_path=env("ZBOT_DB_PATH") or "data/zbot.db",
        tz=env("ZBOT_TZ") or DEFAULT_TZ,
        telegram_bot_token=env("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=env("TELEGRAM_CHAT_ID", ""),
        twelvedata_api_key=env("TWELVEDATA_API_KEY", ""),
        groq_api_key=env("GROQ_API_KEY", ""),
        openrouter_api_key=env("OPENROUTER_API_KEY", ""),
    )
