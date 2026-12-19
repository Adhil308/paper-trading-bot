"""Weekly leader re-scores and the 6-monthly KEEP/SWITCH review.
Run after the cycle: python -m zbot.rotation (acts once per ISO week).

It only RECOMMENDS: the traded assets are fixed in config.py and schema.sql.
Every candidate gets neutral news and no forecast, so neither can force a switch."""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone

import requests

from . import config, db, health, scoring
from .data_sources import (Bar, BinanceClient, BudgetExceeded, DbBudget,
                           TwelveDataClient)
from .forecast import get_kv, load_daily, set_kv

log = logging.getLogger("zbot.rotation")
UTC = timezone.utc
MARGIN = 1.0              # points on leader_score's 0..100 scale
WEEKS = 3
EARLY_WEEKS = 2           # ASSUMPTION: one bad week may be a transient fault
REVIEW_WINDOW_DAYS = 28   # formal review in the last 4 weeks of each half-year
FEED_MAX_AGE_DAYS = 7
# ASSUMPTION: survey universe. slot -> (name, provider, symbol)
CHALLENGERS = {
    "BTC": (("ETH", "binance", "ETHUSDT"),),
    "GLD": (("SLV", "twelvedata", "SLV"),),
    "EURUSD": (("GBPUSD", "twelvedata", "GBP/USD"),),
    "SPY": (("QQQ", "twelvedata", "QQQ"),),
}


def fetch_challengers(settings: config.Settings, now: datetime) -> dict[str, list[Bar]]:
    """Raises BudgetExceeded so that the review is retried, not marked feed loss."""
    session = requests.Session()
    binance = BinanceClient(session)
    twelve = TwelveDataClient(session, settings.twelvedata_api_key, DbBudget(
        settings.db_path, "twelvedata", config.TWELVEDATA_CREDITS_PER_DAY,
        config.TWELVEDATA_CREDITS_PER_MIN))
    out: dict[str, list[Bar]] = {}
    for name, provider, symbol in (c for group in CHALLENGERS.values() for c in group):
        try:
            if provider == "binance":
                out[name] = [b for b in binance.klines(symbol, "1d", 500)
                             if b.close_time <= now]
                continue
            bars = []
            for row in twelve.series(symbol, "1day", 400):
                opened = datetime.fromisoformat(row["datetime"][:10]).replace(tzinfo=UTC)
                if opened.date() < now.date() and opened.weekday() < 5:
                    bars.append(Bar(
                        opened, opened + timedelta(days=1), float(row["open"]),
                        float(row["high"]), float(row["low"]), float(row["close"]),
                        float(row.get("volume") or 0)))
            out[name] = bars
        except BudgetExceeded:
            raise
        except Exception as exc:
            log.warning("no data for %s: %s", name, type(exc).__name__)
            out[name] = []
    return out


def score_all(bars: dict[str, list[Bar]], now: datetime) -> dict[str, dict]:
    result = {}
    for slot, group in CHALLENGERS.items():
        for name in (slot, *(c[0] for c in group)):
            data = bars.get(name) or []
            lost = (len(data) < 200
                    or now - data[-1].close_time > timedelta(days=FEED_MAX_AGE_DAYS))
            # slot picks the volatility gate, window and volume rule.
            s = None if lost else scoring.leader_score(slot, data, 0.0, None)
            result[name] = {"slot": slot, "score": s.score if s else 0.0,
                            "eligible": bool(s and s.eligible), "lost": lost}
    return result


def _beats(history: list[dict], leader: str, name: str) -> bool:
    return len(history) == WEEKS and all(
        name in week and week[name]["eligible"] and not week[leader]["lost"]
        and week[name]["score"] - week[leader]["score"] >= MARGIN
        for week in history)


def decide(history: list[dict], formal: bool) -> dict[str, str]:
    """history: newest first. Returns slot -> 'KEEP' or 'SWITCH:<name> (why)'."""
    verdicts = {}
    latest = history[0]
    for slot, group in CHALLENGERS.items():
        names = [c[0] for c in group]
        failing = (len(history) >= EARLY_WEEKS and all(
            not week[slot]["eligible"] for week in history[:EARLY_WEEKS]))
        options = []
        if failing:
            options = [n for n in names if latest[n]["eligible"]]
            why = "feed loss" if latest[slot]["lost"] else "volatility gate failed"
        elif formal:
            options = [n for n in names if _beats(history[:WEEKS], slot, n)]
            why = f"ahead by >={MARGIN} for {WEEKS} weeks"
        if options:
            best = max(options, key=lambda n: latest[n]["score"])
            verdicts[slot] = f"SWITCH:{best} ({why})"
        else:
            verdicts[slot] = "KEEP" + (" (failing, no eligible replacement)"
                                       if failing else "")
    return verdicts


def half_year(day: date) -> tuple[str, date]:
    """(label, last day) of the half containing `day`."""
    second = day.month > 6
    end = date(day.year, 12, 31) if second else date(day.year, 6, 30)
    return f"{day.year}-H{2 if second else 1}", end


def run(settings: config.Settings, now: datetime | None = None, send=None,
        bars: dict[str, list[Bar]] | None = None) -> dict[str, str] | None:
    now = now or datetime.now(UTC)
    path = settings.db_path
    db.migrate(path)
    year, week, _ = now.isocalendar()
    week_id = f"{year}-W{week:02d}"
    conn = db.connect(path, readonly=True)
    try:
        done = conn.execute("SELECT 1 FROM rotation_reviews WHERE review_date = ?",
                            (week_id,)).fetchone()
    finally:
        conn.close()
    if done:
        return None
    if bars is None:
        try:
            bars = {**fetch_challengers(settings, now), **load_daily(path, now)}
        except BudgetExceeded:
            log.info("credit budget busy; review retried next run")
            return None
    scores = score_all(bars, now)
    period, end = half_year(now.date())
    with db.writer(path) as conn:
        earlier = [json.loads(r[0])["scores"] for r in conn.execute(
            "SELECT summary FROM rotation_reviews ORDER BY id DESC LIMIT ?",
            (WEEKS - 1,))]
        history = [scores, *earlier]
        formal = (0 <= (end - now.date()).days < REVIEW_WINDOW_DAYS
                  and len(history) == WEEKS
                  and not get_kv(conn, f"rotation:decided:{period}"))
        verdicts = decide(history, formal)
        review_id = conn.execute(
            "INSERT INTO rotation_reviews (review_date, period, provisional, summary) "
            "VALUES (?, ?, ?, ?)",
            (week_id, period, int(not formal),
             json.dumps({"scores": scores, "verdicts": verdicts}))).lastrowid
        ranked = sorted(scores, key=lambda n: -scores[n]["score"])
        conn.executemany(
            "INSERT INTO leader_scores (review_id, asset, score, rank, is_leader) "
            "VALUES (?, ?, ?, ?, ?)",
            [(review_id, n, scores[n]["score"], i, int(n in config.ASSETS))
             for i, n in enumerate(ranked, 1)])
        if formal:
            set_kv(conn, f"rotation:decided:{period}", verdicts)
    if formal or any(v.startswith("SWITCH") or "failing" in v for v in verdicts.values()):
        lines = [f"PAPER {'6-month review' if formal else 'early warning'} {week_id} "
                 "(recommendation only)"]
        lines += [f"{slot} {scores[slot]['score']:.1f}: {v}"
                  for slot, v in verdicts.items()]
        health.notify(path, f"rotation:{week_id}", "ROTATION", "\n".join(lines),
                      send or health.telegram_sender(settings))
    return verdicts


if __name__ == "__main__":
    from .cycle import checkpoint

    logging.basicConfig(level=logging.INFO)
    loaded = config.load_settings()
    try:
        run(loaded)
    finally:
        checkpoint(loaded.db_path)
