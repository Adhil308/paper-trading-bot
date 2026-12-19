"""Pure-Python indicators over closed bars, oldest first. None = warming up."""
from __future__ import annotations

import math
from statistics import fmean, stdev
from typing import Sequence

Series = list[float | None]


def ema(values: Sequence[float], period: int) -> Series:
    out: Series = [None] * len(values)
    if len(values) < period:
        return out
    current = fmean(values[:period])          # SMA seed
    out[period - 1] = current
    alpha = 2 / (period + 1)
    for i in range(period, len(values)):
        current += alpha * (values[i] - current)
        out[i] = current
    return out


def _wilder(values: Sequence[float], period: int) -> Series:
    out: Series = [None] * len(values)
    if len(values) < period:
        return out
    current = fmean(values[:period])
    out[period - 1] = current
    for i in range(period, len(values)):
        current = (current * (period - 1) + values[i]) / period
        out[i] = current
    return out


def rsi(closes: Sequence[float], period: int = 14) -> Series:
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gains = _wilder([max(c, 0.0) for c in changes], period)
    losses = _wilder([max(-c, 0.0) for c in changes], period)
    out: Series = [None] * min(len(closes), 1)
    for gain, loss in zip(gains, losses):
        if gain is None or loss is None:
            out.append(None)
        elif loss == 0:
            out.append(50.0 if gain == 0 else 100.0)
        else:
            out.append(100 - 100 / (1 + gain / loss))
    return out


def atr(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float],
        period: int = 14) -> Series:
    ranges = [max(h - l, abs(h - c), abs(l - c))
              for h, l, c in zip(highs[1:], lows[1:], closes)]
    return [None] * min(len(closes), 1) + _wilder(ranges, period)


def donchian(highs: Sequence[float], lows: Sequence[float],
             period: int = 20) -> tuple[Series, Series]:
    """Channel of the PRIOR `period` bars, so a close can break out of it."""
    upper: Series = [None] * len(highs)
    lower: Series = [None] * len(lows)
    for i in range(period, len(highs)):
        upper[i] = max(highs[i - period:i])
        lower[i] = min(lows[i - period:i])
    return upper, lower


def relative_volume(bars: Sequence, period: int = 20, min_peers: int = 5) -> float | None:
    """Last volume / mean of prior bars of the same duration (session-truncated
    4h bars are not compared with full ones). None if volume is unavailable."""
    if not bars or bars[-1].volume <= 0:
        return None
    length = bars[-1].close_time - bars[-1].open_time
    peers = [b.volume for b in bars[:-1]
             if b.close_time - b.open_time == length and b.volume > 0][-period:]
    return bars[-1].volume / fmean(peers) if len(peers) >= min_peers else None


def realised_vol(closes: Sequence[float], window: int = 20,
                 periods_per_year: int | None = None) -> float | None:
    """Sample stdev of log returns; annualised only if periods_per_year given."""
    if len(closes) < window + 1:
        return None
    tail = closes[-(window + 1):]
    sigma = stdev(math.log(b / a) for a, b in zip(tail, tail[1:]))
    return sigma * math.sqrt(periods_per_year) if periods_per_year else sigma


def entry_indicators(bars_4h: Sequence) -> dict[str, float | None]:
    """Latest values on closed 4h bars."""
    if not bars_4h:
        return {}
    highs = [b.high for b in bars_4h]
    lows = [b.low for b in bars_4h]
    closes = [b.close for b in bars_4h]
    upper, lower = donchian(highs, lows)
    return {
        "close": closes[-1],
        "ema20": ema(closes, 20)[-1],
        "ema50": ema(closes, 50)[-1],
        "rsi14": rsi(closes)[-1],
        "atr14": atr(highs, lows, closes)[-1],
        "donchian_high": upper[-1],
        "donchian_low": lower[-1],
        "rel_volume": relative_volume(bars_4h),
    }


def regime_indicators(bars_1d: Sequence) -> dict[str, float | None]:
    """Latest values on closed daily bars (regime only)."""
    if not bars_1d:
        return {}
    closes = [b.close for b in bars_1d]
    return {
        "close": closes[-1],
        "ema50": ema(closes, 50)[-1],
        "ema200": ema(closes, 200)[-1],
        "sigma_daily": realised_vol(closes),
    }
