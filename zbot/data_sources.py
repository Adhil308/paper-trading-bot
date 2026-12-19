"""Price data: Binance (BTC) and Twelve Data (GLD, EUR/USD, SPY).

Budget: one 30-min Twelve Data request per open asset per cycle (at most 3
credits), resampled locally to closed 4h bars. Daily bars are cached on disk and
refetched only when a new session has closed."""
from __future__ import annotations

import json
import logging
import os
import random
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import requests

from . import calendars, config, db

log = logging.getLogger(__name__)
UTC = timezone.utc
H4 = timedelta(hours=4)
M30 = timedelta(minutes=30)
MIN_4H_BARS = 60
MIN_DAILY_BARS = 200
INTRADAY_SIZE = 1600      # 30-min bars in one credit
DAILY_SIZE = 400
DAILY_RETRY_S = 3600      # provider has not yet published the new daily bar
RETRY_STATUS = {429, 500, 502, 503, 504}


class DataError(Exception):
    def __init__(self, message: str, veto: str = "STALE_DATA"):
        super().__init__(message)
        self.veto = veto


class BudgetExceeded(DataError):
    pass


@dataclass(frozen=True)
class Bar:
    open_time: datetime
    close_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class Snapshot:
    asset: str
    source: str
    market_open: bool
    price: float | None = None
    sample_time: datetime | None = None
    age_s: int | None = None
    bars_4h: list[Bar] = field(default_factory=list)   # closed only
    bars_1d: list[Bar] = field(default_factory=list)   # closed only, regime use
    veto_codes: list[str] = field(default_factory=list)
    error: str = ""

    def veto(self, code: str) -> None:
        if code not in self.veto_codes:
            self.veto_codes.append(code)


class DbBudget:
    """Cross-process rate limit kept in api_usage. Reserve before each attempt."""

    def __init__(self, db_path: str, provider: str, per_day: int,
                 per_minute: int | None = None):
        self.db_path, self.provider = db_path, provider
        self.per_day, self.per_minute = per_day, per_minute

    def reserve(self, credits: int = 1) -> bool:
        now = datetime.now(UTC)
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        windows = [(now.strftime("%Y-%m-%dT00:00:00Z"), self.per_day)]
        if self.per_minute:
            windows.append(((now - timedelta(seconds=60)).strftime(fmt), self.per_minute))
        with db.writer(self.db_path) as conn:
            for since, limit in windows:
                used = conn.execute(
                    "SELECT COALESCE(SUM(credits), 0) FROM api_usage "
                    "WHERE provider = ? AND ts >= ?", (self.provider, since)).fetchone()[0]
                if used + credits > limit:
                    return False
            conn.execute(
                "INSERT INTO api_usage (provider, ts, credits, ok) VALUES (?, ?, ?, 1)",
                (self.provider, now.strftime(fmt), credits))
        return True


def get_json(session: requests.Session, url: str, *, params: dict,
             headers: dict | None = None, budget: DbBudget | None = None,
             attempts: int = 3, sleep=time.sleep):
    """GET with exponential backoff and jitter. Error text never holds secrets."""
    problem = "no attempt"
    for attempt in range(attempts):
        if budget and not budget.reserve():
            raise BudgetExceeded(f"{budget.provider} credit budget exhausted")
        delay = 2 ** attempt + random.random()
        try:
            response = session.get(url, params=params, headers=headers, timeout=15)
            code = response.status_code
            if code == 200:
                payload = response.json()
                if not (isinstance(payload, dict) and payload.get("status") == "error"):
                    return payload
                code = int(payload.get("code", 0))
            problem = f"HTTP {code}"
            if code not in RETRY_STATUS:
                break
            if code == 429:
                retry_after = response.headers.get("Retry-After", "")
                delay = float(retry_after) if retry_after.isdigit() else 20.0
        except (requests.RequestException, ValueError) as exc:
            problem = type(exc).__name__
        if attempt + 1 < attempts:
            sleep(min(delay, 60.0))
    raise DataError(f"request failed: {problem}")


def _check(bar: Bar) -> Bar:
    if not (bar.low > 0 and bar.low <= min(bar.open, bar.close)
            and bar.high >= max(bar.open, bar.close) and bar.volume >= 0):
        raise DataError("inconsistent OHLCV bar", "ABNORMAL_RANGE")
    return bar


def resample_4h(asset: str, bars: list[Bar], now: datetime) -> list[Bar]:
    """30-min bars to closed 4h bars anchored at each session open. The last
    bucket of a session is truncated at the session close."""
    if not bars:
        return []
    latest = bars[-1].open_time
    buckets: dict[tuple[datetime, datetime], list[Bar]] = {}
    for bar in bars:
        bounds = calendars.session_bounds(asset, bar.open_time)
        if bounds is None:
            continue
        opened, closes = bounds
        start = opened + H4 * ((bar.open_time - opened) // H4)
        buckets.setdefault((start, min(start + H4, closes)), []).append(bar)
    out = []
    for (start, end), group in sorted(buckets.items()):
        # Closed by the clock AND the provider has published its final slice.
        if end <= now and latest >= end - M30:
            out.append(Bar(start, end, group[0].open, max(b.high for b in group),
                           min(b.low for b in group), group[-1].close,
                           sum(b.volume for b in group)))
    return out


class BinanceClient:
    def __init__(self, session: requests.Session):
        self.session = session

    def klines(self, symbol: str, interval: str, limit: int) -> list[Bar]:
        rows = get_json(self.session, f"{config.BINANCE_BASE_URL}/api/v3/klines",
                        params={"symbol": symbol, "interval": interval, "limit": limit})
        try:
            return [_check(Bar(
                datetime.fromtimestamp(r[0] / 1000, UTC),
                datetime.fromtimestamp((r[6] + 1) / 1000, UTC),
                float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])))
                for r in rows]
        except (TypeError, ValueError, IndexError, KeyError) as exc:
            raise DataError("malformed Binance response", "MISSING_FIELD") from exc


class TwelveDataClient:
    def __init__(self, session: requests.Session, api_key: str, budget: DbBudget):
        self.session, self.api_key, self.budget = session, api_key, budget

    def series(self, symbol: str, interval: str, size: int) -> list[dict]:
        if not self.api_key:
            raise DataError("TWELVEDATA_API_KEY not set", "MISSING_FIELD")
        payload = get_json(
            self.session, f"{config.TWELVEDATA_BASE_URL}/time_series",
            params={"symbol": symbol, "interval": interval, "outputsize": size,
                    "timezone": "UTC", "order": "ASC"},
            headers={"Authorization": f"apikey {self.api_key}"}, budget=self.budget)
        values = payload.get("values") if isinstance(payload, dict) else None
        if not values:
            raise DataError("Twelve Data returned no values", "MISSING_FIELD")
        return values


def _parse_row(row: dict, opened: datetime, closed: datetime) -> Bar:
    return _check(Bar(opened, closed, float(row["open"]), float(row["high"]),
                      float(row["low"]), float(row["close"]),
                      float(row.get("volume") or 0)))


class MarketData:
    def __init__(self, settings: config.Settings,
                 session: requests.Session | None = None):
        session = session or requests.Session()
        self.binance = BinanceClient(session)
        self.twelve = TwelveDataClient(session, settings.twelvedata_api_key, DbBudget(
            settings.db_path, "twelvedata", config.TWELVEDATA_CREDITS_PER_DAY,
            config.TWELVEDATA_CREDITS_PER_MIN))
        self.cache_dir = Path(settings.db_path).parent / "cache"

    def fetch_all(self, now: datetime | None = None,
                  assets: Iterable[str] = tuple(config.ASSETS)) -> dict[str, Snapshot]:
        """Never raises for a single asset."""
        out = {}
        for key in assets:
            moment = now or datetime.now(UTC)
            snap = Snapshot(key, config.ASSETS[key].provider, market_open=False)
            out[key] = snap
            try:
                snap.market_open = calendars.is_open(key, moment)
                if snap.market_open:
                    self._fill(snap, moment)
                    self._validate(snap, moment)
            except DataError as exc:
                snap.error = str(exc)
                snap.veto(exc.veto)
            except Exception as exc:  # isolation boundary
                log.exception("data failure for %s", key)
                snap.error = type(exc).__name__
                snap.veto("MISSING_FIELD")
        return out

    def _fill(self, snap: Snapshot, now: datetime) -> None:
        asset = config.ASSETS[snap.asset]
        symbol = asset.data_symbol
        if asset.provider == "binance":
            latest = self.binance.klines(symbol, "1m", 2)[-1]
            snap.price, snap.sample_time = latest.close, latest.open_time
            snap.bars_4h = [b for b in self.binance.klines(symbol, "4h", 400)
                            if b.close_time <= now]
            snap.bars_1d = [b for b in self.binance.klines(symbol, "1d", 500)
                            if b.close_time <= now]
            return
        bars = []
        try:
            for row in self.twelve.series(symbol, "30min", INTRADAY_SIZE):
                opened = datetime.fromisoformat(row["datetime"]).replace(tzinfo=UTC)
                if opened <= now:
                    bars.append(_parse_row(row, opened, opened + M30))
        except (TypeError, ValueError, KeyError) as exc:
            raise DataError("malformed Twelve Data response", "MISSING_FIELD") from exc
        if not bars:
            raise DataError("no usable intraday bars", "MISSING_FIELD")
        # Bar OPEN time is used as the sample time: conservative for staleness.
        snap.price, snap.sample_time = bars[-1].close, bars[-1].open_time
        snap.bars_4h = resample_4h(snap.asset, bars, now)
        snap.bars_1d = self._daily(snap.asset, symbol, now)

    def _daily(self, asset: str, symbol: str, now: datetime) -> list[Bar]:
        path = self.cache_dir / f"{asset}_1d.json"
        expected = calendars.last_closed_session(asset, now)
        try:
            cached = json.loads(path.read_text())
            bars = [Bar(**{**b, "open_time": datetime.fromisoformat(b["open_time"]),
                           "close_time": datetime.fromisoformat(b["close_time"])})
                    for b in cached["bars"]]
            fetched = float(cached["fetched_at"])
        except (OSError, ValueError, KeyError, TypeError):
            bars, fetched = [], 0.0
        if bars and (bars[-1].open_time.date() >= expected
                     or time.time() - fetched < DAILY_RETRY_S):
            return bars
        fresh = []
        try:
            for row in self.twelve.series(symbol, "1day", DAILY_SIZE):
                day = date.fromisoformat(row["datetime"][:10])
                closes = calendars.session_close(asset, day) if day <= expected else None
                # Older than the loaded calendar, or not a session: skipped.
                if closes:
                    opened = datetime(day.year, day.month, day.day, tzinfo=UTC)
                    fresh.append(_parse_row(row, opened, closes))
        except (TypeError, ValueError, KeyError) as exc:
            raise DataError("malformed daily response", "MISSING_FIELD") from exc
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(
            {"fetched_at": time.time(), "bars": [asdict(b) for b in fresh]},
            default=datetime.isoformat))
        os.replace(tmp, path)
        return fresh

    def _validate(self, snap: Snapshot, now: datetime) -> None:
        snap.age_s = max(0, int((now - snap.sample_time).total_seconds()))
        if snap.age_s > config.STALE_DATA_MAX_AGE_S:
            snap.veto("STALE_DATA")
        if len(snap.bars_4h) < MIN_4H_BARS or len(snap.bars_1d) < MIN_DAILY_BARS:
            snap.veto("MISSING_FIELD")
            return
        expected = calendars.last_closed_session(snap.asset, now)
        if snap.bars_1d[-1].close_time.date() < expected - timedelta(days=1):
            snap.veto("STALE_DATA")
        limit = config.ASSETS[snap.asset].max_bar_move_pct / 100
        prev, last = snap.bars_4h[-2].close, snap.bars_4h[-1].close
        if abs(last / prev - 1) > limit or abs(snap.price / last - 1) > limit:
            snap.veto("ABNORMAL_RANGE")
