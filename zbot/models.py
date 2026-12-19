"""Decision and LLM JSON schemas. Invalid LLM output means news UNKNOWN."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Iterable

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from . import config


class AssetKey(str, Enum):
    BTC = "BTC"
    GLD = "GLD"
    EURUSD = "EURUSD"
    SPY = "SPY"


class Action(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"
    VETO = "VETO"
    MARKET_CLOSED = "MARKET_CLOSED"


class Side(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"
    NONE = "NONE"


VetoCode = Enum("VetoCode", {code: code for code in config.VETO_CODES}, type=str)


class Decision(BaseModel):
    """Every field is required. side is the POSITION side:
    BUY+LONG / SELL+SHORT open; SELL+LONG / BUY+SHORT close."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    asset: AssetKey
    action: Action
    side: Side
    reason: str = Field(min_length=1, max_length=140)
    entry_price: float = Field(ge=0)
    stop_loss: float = Field(ge=0)
    take_profit: float = Field(ge=0)
    size_pct: float = Field(ge=0, le=config.MAX_SIZE_PCT)
    size_usd: float = Field(ge=0)
    risk_usd: float = Field(ge=0)
    confidence: float = Field(ge=0, le=100)
    net_sentiment: float = Field(ge=-1, le=1)
    sentiment_explanation: str
    data_timestamp: str          # "" only when there is no data (VETO/closed)
    data_source: str
    data_age_s: int = Field(ge=0)
    next_trigger: str
    veto_codes: list[VetoCode]
    levels_are_hypothetical: bool
    is_test_trade: bool

    @property
    def is_entry(self) -> bool:
        return (self.action, self.side) in {(Action.BUY, Side.LONG), (Action.SELL, Side.SHORT)}

    @field_validator("data_timestamp")
    @classmethod
    def _utc(cls, value: str) -> str:
        if not value:
            return value
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.utcoffset() != timedelta(0):
            raise ValueError("data_timestamp must be UTC")
        return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @model_validator(mode="after")
    def _consistency(self) -> "Decision":
        trade = self.action in (Action.BUY, Action.SELL)
        if trade and self.side is Side.NONE:
            raise ValueError("BUY/SELL require side LONG or SHORT")
        if self.side is Side.SHORT and not config.ASSETS[self.asset.value].shortable:
            raise ValueError("asset is long-only")
        if self.action is Action.VETO and not self.veto_codes:
            raise ValueError("VETO requires veto_codes")
        if not self.data_timestamp and self.action not in (Action.VETO, Action.MARKET_CLOSED):
            raise ValueError("data_timestamp is required")
        if self.is_entry:
            self._check_entry()
        return self

    def _check_entry(self) -> None:
        if self.veto_codes or self.levels_are_hypothetical:
            raise ValueError("entry cannot be vetoed or hypothetical")
        if self.data_age_s > config.STALE_DATA_MAX_AGE_S or not self.data_source:
            raise ValueError("entry needs a fresh, named data source")
        if min(self.entry_price, self.stop_loss, self.take_profit,
               self.size_pct, self.size_usd, self.risk_usd) <= 0:
            raise ValueError("entry levels and sizes must be positive")
        low, high = self.stop_loss, self.take_profit
        if self.side is Side.SHORT:
            low, high = high, low
        if not low < self.entry_price < high:
            raise ValueError("stop/target on wrong side of entry")
        equity = self.size_usd / self.size_pct * 100
        if self.risk_usd > equity * config.RISK_PER_TRADE_PCT / 100 * 1.001:
            raise ValueError("risk_usd exceeds risk per trade")
        if self.is_test_trade and self.confidence <= config.TEST_TRADE_MIN_CONFIDENCE:
            raise ValueError("test trade confidence too low")


class ItemType(str, Enum):
    MARKET_WIDE = "market-wide"
    SINGLE_COMPANY = "single-company"
    PRICE_MOVE = "price-move"


class EventRisk(str, Enum):
    NONE = "none"
    ELEVATED = "elevated"
    HIGH = "high"


class LLMItem(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str = Field(min_length=1)
    sentiment: float = Field(ge=-1, le=1)
    relevance: float = Field(ge=0, le=1)
    type: ItemType


class LLMResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[LLMItem]
    event_risk: EventRisk
    event_risk_reason: str = Field(max_length=300)


@dataclass(frozen=True)
class NewsResult:
    """response is None => news UNKNOWN: block new entries, never block exits."""
    response: LLMResponse | None
    error: str = ""

    @property
    def known(self) -> bool:
        return self.response is not None


def parse_llm_output(raw: str | None, expected_ids: Iterable[str]) -> NewsResult:
    """Never raises on bad model output. The ids must match the request exactly."""
    text = (raw or "").strip()
    if text.startswith("```") and text.endswith("```"):
        text = text[3:-3].removeprefix("json").strip()
    try:
        response = LLMResponse.model_validate_json(text, strict=True)
    except ValidationError as exc:
        return NewsResult(None, f"schema: {exc.error_count()} error(s)")
    got = [item.id for item in response.items]
    if len(got) != len(set(got)) or set(got) != set(expected_ids):
        return NewsResult(None, "ids do not match request")
    return NewsResult(response)
