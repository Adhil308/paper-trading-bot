"""Opportunity score (entries) and leader selection score (rotation, Part D).
direction: +1 long, -1 short (mirrored)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Sequence

from . import config, indicators

WEIGHTS = {"trend": 0.40, "volume": 0.25, "sentiment": 0.20, "forecast": 0.15}
LEADER_WEIGHTS = {"trend": 0.40, "volume": 0.25, "news": 0.20, "forecast": 0.15}
RSI_LONG = (50.0, 68.0)
RSI_SHORT = (32.0, 50.0)
FORECAST_MAX_AGE_DAYS = 7                      # ASSUMPTION
# ASSUMPTION: gate is a MINIMUM, on annualised 90-calendar-day realised vol.
VOL_GATE = {"BTC": 0.05, "GLD": 0.03, "SPY": 0.03, "EURUSD": 0.01}


@dataclass(frozen=True)
class Forecast:
    low: float
    high: float
    confidence: float


@dataclass(frozen=True)
class Features:
    close: float
    ema20: float
    ema50: float
    rsi: float
    rsi_prev: float
    atr14: float
    atr50: float
    donchian_high: float
    donchian_low: float
    rel_volume: float | None
    daily_close: float
    daily_ema50: float

    @property
    def atr_pct(self) -> float:
        return self.atr14 / self.close * 100

    @property
    def range_expanding(self) -> bool:
        return self.atr14 >= self.atr50


@dataclass(frozen=True)
class Score:
    value: float                 # 0..100
    parts: dict[str, float]


def features(bars_4h: Sequence, bars_1d: Sequence) -> Features | None:
    """None if any indicator is still warming up."""
    if len(bars_4h) < 51 or len(bars_1d) < 50:
        return None
    highs = [b.high for b in bars_4h]
    lows = [b.low for b in bars_4h]
    closes = [b.close for b in bars_4h]
    daily = [b.close for b in bars_1d]
    upper, lower = indicators.donchian(highs, lows)
    rsi = indicators.rsi(closes)
    values = (
        closes[-1], indicators.ema(closes, 20)[-1], indicators.ema(closes, 50)[-1],
        rsi[-1], rsi[-2], indicators.atr(highs, lows, closes)[-1],
        indicators.atr(highs, lows, closes, 50)[-1], upper[-1], lower[-1],
    )
    daily_ema = indicators.ema(daily, 50)[-1]
    if any(v is None for v in values) or daily_ema is None or values[5] <= 0:
        return None
    return Features(*values, indicators.relative_volume(bars_4h), daily[-1], daily_ema)


def breakout(f: Features, direction: int) -> bool:
    return f.close > f.donchian_high if direction > 0 else f.close < f.donchian_low


def trend_share(f: Features, direction: int) -> float:
    low, high = RSI_LONG if direction > 0 else RSI_SHORT
    checks = (
        direction * (f.close - f.ema20) > 0,
        direction * (f.ema20 - f.ema50) > 0,
        direction * (f.daily_close - f.daily_ema50) > 0,
        low <= f.rsi <= high,
        breakout(f, direction),
    )
    return sum(checks) / len(checks)


def forecast_part(forecast: Forecast | None, price: float,
                  direction: int) -> float | None:
    """0.5 + (cone midpoint - price) / cone width, mirrored for shorts."""
    if forecast is None or forecast.high <= forecast.low:
        return None
    tilt = ((forecast.low + forecast.high) / 2 - price) / (forecast.high - forecast.low)
    return min(1.0, max(0.0, 0.5 + direction * tilt))


def _combine(parts: dict[str, float | None], weights: dict[str, float]) -> Score:
    present = {k: v for k, v in parts.items() if v is not None}
    total = sum(weights[k] for k in present)
    return Score(round(100 * sum(weights[k] * v for k, v in present.items()) / total, 2),
                 present)


def _volume_part(asset: str, rel_volume: float | None, expanding: bool) -> float:
    if asset == "EURUSD":
        return 1.0 if expanding else 0.0
    return min((rel_volume or 0.0) / 2, 1.0)


def opportunity_score(asset: str, f: Features, net_sentiment: float,
                      forecast: Forecast | None, price: float,
                      direction: int = 1) -> Score:
    return _combine({
        "trend": trend_share(f, direction),
        "volume": _volume_part(asset, f.rel_volume, f.range_expanding),
        "sentiment": (direction * net_sentiment + 1) / 2,
        "forecast": forecast_part(forecast, price, direction),
    }, WEIGHTS)


def confidence(score: float, *, fallback_source: bool = False,
               llm_invalid: bool = False) -> int:
    value = round(score) - (10 if fallback_source else 0) - (15 if llm_invalid else 0)
    return min(100, max(0, value))


@dataclass(frozen=True)
class LeaderScore:
    asset: str
    score: float
    realised_vol: float | None
    eligible: bool


def leader_score(asset: str, bars_1d: Sequence, net_sentiment: float,
                 forecast: Forecast | None) -> LeaderScore:
    """Long-biased, daily bars only."""
    if len(bars_1d) < 200:
        return LeaderScore(asset, 0.0, None, False)
    highs = [b.high for b in bars_1d]
    lows = [b.low for b in bars_1d]
    closes = [b.close for b in bars_1d]
    close = closes[-1]
    ema20, ema50, ema200 = (indicators.ema(closes, p)[-1] for p in (20, 50, 200))
    upper = indicators.donchian(highs, lows)[0][-1]
    trend = sum((close > ema20, ema20 > ema50, close > ema50,
                 ema50 > ema200, close > upper)) / 5
    atr14, atr50 = (indicators.atr(highs, lows, closes, p)[-1] for p in (14, 50))
    window, per_year = (90, 365) if asset == "BTC" else (63, 252)
    vol = indicators.realised_vol(closes, window, per_year)
    result = _combine({
        "trend": trend,
        "volume": _volume_part(asset, indicators.relative_volume(bars_1d),
                               atr14 >= atr50),
        "news": (net_sentiment + 1) / 2,
        "forecast": forecast_part(forecast, close, 1),
    }, LEADER_WEIGHTS)
    return LeaderScore(asset, result.value, vol,
                       vol is not None and vol >= VOL_GATE[asset])


def load_forecast(conn, asset: str, now: datetime) -> Forecast | None:
    """Newest pending forecast no older than FORECAST_MAX_AGE_DAYS."""
    if asset not in config.ASSETS:
        raise KeyError(asset)
    oldest = (now - timedelta(days=FORECAST_MAX_AGE_DAYS)).date().isoformat()
    row = conn.execute(
        "SELECT low, high, confidence FROM forecasts WHERE asset = ? "
        "AND outcome IS NULL AND substr(forecast_date, 1, 10) BETWEEN ? AND ? "
        "ORDER BY forecast_date DESC, id DESC LIMIT 1",
        (asset, oldest, now.date().isoformat())).fetchone()
    return Forecast(*row) if row else None
