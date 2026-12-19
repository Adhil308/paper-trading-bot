"""Market hours and holidays, all taken from exchange_calendars (nothing hand-coded).

FX uses the library's "24/5" calendar (Mon-Fri UTC). It omits the Sunday evening
open (conservative) and includes late Friday and FX holidays, where the
STALE_DATA check is what blocks trading."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from functools import lru_cache

import exchange_calendars as xcals
import pandas as pd

from . import config

CALENDAR_NAMES = {"24_7": "24/7", "fx": "24/5", "us_equity": "XNYS"}
MARKET_CLOSED = "MARKET_CLOSED"


class MarketState(str, Enum):
    OPEN = "OPEN"
    CLOSED = MARKET_CLOSED


@dataclass(frozen=True)
class MarketStatus:
    state: MarketState
    next_change: datetime   # next close if open, next open if closed


@lru_cache(maxsize=None)
def _calendar(name: str):
    start = date.today() - timedelta(days=900)
    return xcals.get_calendar(name, start=start.isoformat())


def _cal(asset: str):
    return _calendar(CALENDAR_NAMES[config.ASSETS[asset].calendar])


def _ts(moment: datetime) -> pd.Timestamp:
    if moment.tzinfo is None:
        raise ValueError("naive datetime; UTC-aware required")
    return pd.Timestamp(moment.astimezone(timezone.utc))


def is_open(asset: str, moment: datetime) -> bool:
    return bool(_cal(asset).is_open_on_minute(_ts(moment).floor("min")))


def status(asset: str, moment: datetime) -> MarketStatus:
    cal, ts = _cal(asset), _ts(moment).floor("min")
    if cal.is_open_on_minute(ts):
        change = cal.session_close(cal.minute_to_session(ts))
        return MarketStatus(MarketState.OPEN, change.to_pydatetime())
    return MarketStatus(MarketState.CLOSED, cal.next_open(ts).to_pydatetime())


def session_bounds(asset: str, moment: datetime) -> tuple[datetime, datetime] | None:
    """(open, close) of the session containing moment, or None if closed."""
    cal, ts = _cal(asset), _ts(moment).floor("min")
    if not cal.is_open_on_minute(ts):
        return None
    session = cal.minute_to_session(ts)
    return (cal.session_open(session).to_pydatetime(),
            cal.session_close(session).to_pydatetime())


def session_close(asset: str, day: date) -> datetime | None:
    """Close of the session dated `day`, or None if it is not a session."""
    cal, label = _cal(asset), pd.Timestamp(day)
    if not cal.is_session(label):
        return None
    return cal.session_close(label).to_pydatetime()


def last_closed_session(asset: str, moment: datetime) -> date:
    cal = _cal(asset)
    session = cal.date_to_session(
        pd.Timestamp(_ts(moment).date()), direction="previous")
    while cal.session_close(session) > _ts(moment):
        session = cal.previous_session(session)
    return session.date()
