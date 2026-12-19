"""Volatility-cone forecasts: create, resolve against the actual close, and
down-weight or remove poor sources. Run: python -m zbot.forecast

Outcomes are judged on the raw cone. A halved source stores a cone twice as wide
around the same midpoint, which halves its tilt in scoring.forecast_part."""
from __future__ import annotations

import json
import logging
import math
from datetime import date, datetime, timedelta, timezone
from statistics import fmean

import requests

from . import calendars, config, db, indicators
from .data_sources import Bar, BinanceClient

log = logging.getLogger("zbot.forecast")
UTC = timezone.utc
SOURCE = "vol_cone"
HORIZON_DAYS = 7
# ASSUMPTIONS below: the spec gives no numbers.
Z_SCORE, CONFIDENCE = 1.28, 80.0        # nominal 80% cone
DRIFT_DAMPING = 0.5
BAD_MISS_WIDTHS = 0.5                   # beyond a bound by > half the cone width
REVIEW_LAST, REVIEW_MIN = 8, 4
HALVE_HIT_RATE, HALVE_BAD = 0.50, 2
REMOVE_HIT_RATE, REMOVE_BAD = 0.35, 3   # removal is permanent


def get_kv(conn, key: str, default=None):
    row = conn.execute("SELECT detail FROM heartbeat WHERE component = ?",
                       (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_kv(conn, key: str, value) -> None:
    db.heartbeat(conn, key, json.dumps(value))


def cached_daily(conn, asset: str) -> list[Bar]:
    """Daily bars the cycle cached in the DB (Twelve Data assets; no credits)."""
    cached = get_kv(conn, f"cache:{asset}_1d.json", {"bars": []})
    return [Bar(**{**b, "open_time": datetime.fromisoformat(b["open_time"]),
                   "close_time": datetime.fromisoformat(b["close_time"])})
            for b in cached["bars"]]


def load_daily(db_path: str, now: datetime, binance=None) -> dict[str, list[Bar]]:
    """Closed daily bars per leader. An asset with no data is left empty."""
    binance = binance or BinanceClient(requests.Session())
    out: dict[str, list[Bar]] = {}
    for key, spec in config.ASSETS.items():
        try:
            if spec.provider == "binance":
                bars = binance.klines(spec.data_symbol, "1d", 500)
            else:
                conn = db.connect(db_path, readonly=True)
                try:
                    bars = cached_daily(conn, key)
                finally:
                    conn.close()
            out[key] = [b for b in bars if b.close_time <= now]
        except Exception as exc:
            log.warning("daily bars unavailable for %s: %s", key, type(exc).__name__)
            out[key] = []
    return out


def cone(closes: list[float], asset: str) -> tuple[float, float] | None:
    sigma = indicators.realised_vol(closes)
    if not sigma or len(closes) < 61:
        return None
    steps = HORIZON_DAYS if asset == "BTC" else HORIZON_DAYS * 5 / 7
    tail = closes[-61:]
    drift = DRIFT_DAMPING * fmean(math.log(b / a) for a, b in zip(tail, tail[1:]))
    centre = drift * steps
    spread = Z_SCORE * sigma * math.sqrt(steps)
    return closes[-1] * math.exp(centre - spread), closes[-1] * math.exp(centre + spread)


def source_weight(conn, source: str, persist: bool = True) -> float:
    """1, 0.5 or 0 from the latest resolved forecasts."""
    if get_kv(conn, f"source_removed:{source}"):
        return 0.0
    rows = conn.execute(
        "SELECT id, outcome FROM forecasts WHERE source = ? AND outcome IS NOT NULL "
        "ORDER BY resolved_at DESC, id DESC LIMIT ?", (source, REVIEW_LAST)).fetchall()
    if len(rows) < REVIEW_MIN:
        return 1.0
    hits = sum(r[1] == "HIT" for r in rows) / len(rows)
    bad = sum(bool(get_kv(conn, f"forecast_actual:{r[0]}", {}).get("bad")) for r in rows)
    if hits < REMOVE_HIT_RATE or bad >= REMOVE_BAD:
        if persist:
            set_kv(conn, f"source_removed:{source}", True)
        return 0.0
    return 0.5 if hits < HALVE_HIT_RATE or bad >= HALVE_BAD else 1.0


def record(conn, source: str, asset: str, day: date, low: float, high: float,
           confidence: float) -> bool:
    """Entry point for any source. False if removed or already recorded."""
    weight = source_weight(conn, source)
    if not weight or not 0 < low < high:
        return False
    mid, half = (low + high) / 2, (high - low) / 2 / weight
    cur = conn.execute(
        "INSERT OR IGNORE INTO forecasts (source, asset, forecast_date, low, high, "
        "confidence) VALUES (?, ?, ?, ?, ?, ?)",
        (source, asset, day.isoformat(), mid - half, mid + half, confidence))
    if cur.rowcount:
        set_kv(conn, f"forecast_raw:{cur.lastrowid}", [low, high])
    return bool(cur.rowcount)


def resolve(conn, daily: dict[str, list[Bar]], now: datetime) -> int:
    done = 0
    pending = conn.execute("SELECT id, asset, forecast_date, low, high FROM forecasts "
                           "WHERE outcome IS NULL").fetchall()
    for row in pending:
        target = date.fromisoformat(row["forecast_date"][:10]) + timedelta(HORIZON_DAYS)
        if target >= now.date():
            continue
        end = datetime(target.year, target.month, target.day, 23, 59, tzinfo=UTC)
        # A 24/7 or FX day closes at the next midnight.
        session = calendars.last_closed_session(row["asset"], end + timedelta(minutes=2))
        actual = next((b.close for b in daily.get(row["asset"], [])
                       if b.open_time.date() == session), None)
        if actual is None:
            continue
        low, high = get_kv(conn, f"forecast_raw:{row['id']}", [row["low"], row["high"]])
        outcome = ("MISS_LOW" if actual < low else
                   "MISS_HIGH" if actual > high else "HIT")
        beyond = max(low - actual, actual - high, 0.0)
        conn.execute("UPDATE forecasts SET outcome = ?, resolved_at = ? WHERE id = ?",
                     (outcome, now.strftime("%Y-%m-%dT%H:%M:%SZ"), row["id"]))
        set_kv(conn, f"forecast_actual:{row['id']}",
               {"actual": actual, "bad": beyond > BAD_MISS_WIDTHS * (high - low)})
        done += 1
    return done


def create(conn, daily: dict[str, list[Bar]], now: datetime) -> int:
    """One live cone per leader: a new one only when none is pending."""
    made = 0
    for asset, bars in daily.items():
        if not bars or now - bars[-1].close_time > timedelta(days=5):
            continue
        pending = conn.execute("SELECT 1 FROM forecasts WHERE source = ? AND asset = ? "
                               "AND outcome IS NULL", (SOURCE, asset)).fetchone()
        bounds = None if pending else cone([b.close for b in bars], asset)
        if bounds:
            made += record(conn, SOURCE, asset, now.date(), *bounds, CONFIDENCE)
    return made


def run(settings: config.Settings, now: datetime | None = None, daily=None) -> None:
    now = now or datetime.now(UTC)
    db.migrate(settings.db_path)
    daily = daily or load_daily(settings.db_path, now)
    with db.writer(settings.db_path) as conn:
        log.info("resolved %d, created %d",
                 resolve(conn, daily, now), create(conn, daily, now))


if __name__ == "__main__":
    from .cycle import checkpoint

    logging.basicConfig(level=logging.INFO)
    loaded = config.load_settings()
    try:
        run(loaded)
    finally:
        checkpoint(loaded.db_path)
