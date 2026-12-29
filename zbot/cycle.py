"""One short-lived cycle: `python -m zbot.cycle`. All state is in the DB file.

Network work happens first; then decisions, fills and the cycle's OK mark are
committed in ONE transaction, so a killed run leaves nothing half done."""
from __future__ import annotations

import logging
import signal
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, db, health, portfolio, risk, scoring, strategy
from .data_sources import MarketData
from .models import Decision
from .news_provider import RssHeadlineProvider
from .sentiment import (HeadlineProvider, LLMScorer, NetSentiment, NewsBatch,
                        net_sentiment)

log = logging.getLogger("zbot.cycle")
UTC = timezone.utc
HARD_TIMEOUT_S = 240
NOTIFY_WINDOW_H = 24


class CycleTimeout(BaseException):
    """BaseException so per-asset `except Exception` cannot swallow it."""


def _on_alarm(signum, frame):
    raise CycleTimeout(f"cycle exceeded {HARD_TIMEOUT_S}s")


def cycle_id_for(now: datetime) -> str:
    slot = now.astimezone(UTC).replace(
        minute=now.minute - now.minute % config.CYCLE_MINUTES, second=0, microsecond=0)
    return slot.strftime("%Y-%m-%dT%H:%MZ")


def _restore_cache(db_path: str) -> None:
    """The daily-bar cache is a file; its durable copy lives in the DB."""
    folder = Path(db_path).parent / "cache"
    folder.mkdir(parents=True, exist_ok=True)
    conn = db.connect(db_path, readonly=True)
    try:
        for name, body in conn.execute("SELECT component, detail FROM heartbeat "
                                       "WHERE component LIKE 'cache:%'"):
            path = folder / Path(name[6:]).name
            if not path.exists():
                path.write_text(body)
    finally:
        conn.close()


def _save_cache(conn, db_path: str) -> None:
    for path in (Path(db_path).parent / "cache").glob("*_1d.json"):
        db.heartbeat(conn, f"cache:{path.name}", path.read_text())


def _marks(conn, snapshots) -> dict[str, float]:
    """Latest known prices, so closed markets are not marked at entry price."""
    for asset, snap in snapshots.items():
        if snap.price is not None:
            db.heartbeat(conn, f"mark:{asset}", repr(float(snap.price)))
    return {name[5:]: float(value) for name, value in conn.execute(
        "SELECT component, detail FROM heartbeat WHERE component LIKE 'mark:%'")}


def _failed_asset(snap, now: datetime) -> strategy.Outcome:
    return strategy.Outcome(Decision(
        asset=snap.asset, action="VETO", side="NONE",
        reason="Evaluation failed for this asset", entry_price=0, stop_loss=0,
        take_profit=0, size_pct=0, size_usd=0, risk_usd=0, confidence=0,
        net_sentiment=0, sentiment_explanation="unavailable", data_timestamp="",
        data_source=snap.source, data_age_s=0, next_trigger="next cycle",
        veto_codes=["MISSING_FIELD"], levels_are_hypothetical=False,
        is_test_trade=False))


def _evaluate(snapshots, news, sentiments, forecasts, state, now, activity=None):
    """Returns (outcomes, failed assets). One bad asset cannot sink the rest."""
    try:
        return strategy.evaluate_cycle(snapshots, news, sentiments, forecasts,
                                       state, now, activity), []
    except Exception:
        log.exception("evaluation failed; isolating")
    good, failed = {}, []
    for asset, snap in snapshots.items():
        try:
            strategy.evaluate_cycle({asset: snap}, news, sentiments, forecasts,
                                    state, now, activity)
            good[asset] = snap
        except Exception:
            log.exception("evaluation failed for %s", asset)
            failed.append(asset)
    outcomes = strategy.evaluate_cycle(good, news, sentiments, forecasts,
                                       state, now, activity)
    return outcomes + [_failed_asset(snapshots[a], now) for a in failed], failed


def _activity(conn, now: datetime) -> strategy.ActivityState:
    """Idle time since the last entry (or the first cycle, if none ever)
    and today's exploration count, for the exploration floor."""
    # TEST entries don't reset the exploration idle clock.
    row = conn.execute("SELECT MAX(opened_at) FROM positions "
                       "WHERE is_test_trade = 0").fetchone()
    stamp = row[0] if row else None
    if not stamp:
        row = conn.execute("SELECT MIN(started_at) FROM cycles").fetchone()
        stamp = row[0] if row else None
    idle_h = 0.0
    if stamp:
        since = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        idle_h = max(0.0, (now - since).total_seconds() / 3600)
    explored = conn.execute(
        "SELECT COUNT(*) FROM decisions WHERE reason LIKE 'EXPLORE%' "
        "AND action IN ('BUY','SELL') AND substr(created_at, 1, 10) = ?",
        (now.strftime("%Y-%m-%d"),)).fetchone()[0]
    return strategy.ActivityState(idle_hours=idle_h, explored_today=explored)


def _update_shadows(conn, snapshots, now: datetime) -> None:
    """Resolve open shadow near-misses against current prices (stop, target
    or the same 10-day limit as real trades). Learning signal only."""
    for row in conn.execute(
            "SELECT * FROM shadow_trades WHERE status = 'OPEN'").fetchall():
        snap = snapshots.get(row["asset"])
        if snap is None or snap.price is None:
            continue
        d = 1 if row["side"] == "LONG" else -1
        price, exit_price, why = snap.price, None, ""
        if d * (price - row["stop_loss"]) <= 0:
            exit_price, why = row["stop_loss"], "STOP"
        elif d * (price - row["take_profit"]) >= 0:
            exit_price, why = row["take_profit"], "TARGET"
        else:
            opened = datetime.fromisoformat(
                row["opened_at"].replace("Z", "+00:00"))
            if now - opened >= timedelta(days=config.MAX_HOLD_DAYS):
                exit_price, why = price, "TIME"
        if why:
            risk_dist = abs(row["entry_price"] - row["stop_loss"])
            r_mult = (d * (exit_price - row["entry_price"]) / risk_dist
                      if risk_dist else 0.0)
            conn.execute(
                "UPDATE shadow_trades SET status = 'CLOSED', closed_at = ?, "
                "exit_price = ?, exit_reason = ?, r_multiple = ? WHERE id = ?",
                (now.strftime(risk.FMT), exit_price, why,
                 round(r_mult, 3), row["id"]))



def _record_shadows(conn, outcomes, now: datetime) -> None:
    """One open shadow per asset (unique index enforces it too)."""
    for outcome in outcomes:
        if not outcome.shadow:
            continue
        d = outcome.decision
        side = "SHORT" if "SHORT" in d.reason else "LONG"
        conn.execute(
            "INSERT OR IGNORE INTO shadow_trades (asset, side, opened_at, "
            "entry_price, stop_loss, take_profit, score, gate_codes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (d.asset.value, side, now.strftime(risk.FMT), d.entry_price,
             d.stop_loss, d.take_profit, outcome.score,
             ",".join(outcome.gate_codes)))


def _last_seen(conn, asset: str, cycle_id: str) -> datetime | None:
    row = conn.execute(
        "SELECT data_timestamp FROM decisions WHERE asset = ? AND cycle_id < ? "
        "AND data_timestamp != '' ORDER BY cycle_id DESC LIMIT 1",
        (asset, cycle_id)).fetchone()
    return datetime.fromisoformat(row[0].replace("Z", "+00:00")) if row else None


def _trade(settings, cycle_id, now, snapshots, news, sentiments) -> str | None:
    """The single transaction. Returns an error text if the cycle is degraded."""
    with db.writer(settings.db_path) as conn:
        marks = _marks(conn, snapshots)
        state = risk.refresh_state(conn, marks, now)
        forecasts = {a: scoring.load_forecast(conn, a, now) for a in snapshots}
        activity = _activity(conn, now)
        outcomes, failed = _evaluate(snapshots, news, sentiments, forecasts,
                                     state, now, activity)
        positions = {p.id: p for p in state.positions}
        for i, outcome in enumerate(outcomes):
            pos = positions.get(outcome.position_id)
            if pos:
                asset = pos.asset
                outcomes[i] = portfolio.gap_exit(
                    pos, snapshots[asset], _last_seen(conn, asset, cycle_id), outcome)
        for outcome in portfolio.tag_test_trade(conn, outcomes):
            asset = outcome.decision.asset.value
            conn.execute("SAVEPOINT asset_fill")
            try:
                portfolio.apply_outcome(conn, cycle_id, outcome, positions, now)
            except Exception:
                log.exception("fill failed for %s", asset)
                conn.execute("ROLLBACK TO asset_fill")
                failed.append(asset)
            conn.execute("RELEASE asset_fill")

        _update_shadows(conn, snapshots, now)
        _record_shadows(conn, outcomes, now)
        risk.refresh_state(conn, marks, now)   # halts from this cycle's closes
        _save_cache(conn, settings.db_path)
        open_assets = [s for s in snapshots.values() if s.market_open]
        error = None
        if failed:
            error = f"asset failures: {','.join(failed)}"
        elif open_assets and all(s.error for s in open_assets):
            error = "no data for any open market"
        db.heartbeat(conn, "cycle", cycle_id)
        db.finish_cycle(conn, cycle_id, error)
    return error


def _notify_trades(db_path: str, now: datetime, send) -> None:
    """Rebuilt from the DB each run, so a crash after commit loses no message."""
    since = datetime.fromtimestamp(now.timestamp() - NOTIFY_WINDOW_H * 3600,
                                   UTC).strftime(risk.FMT)
    conn = db.connect(db_path, readonly=True)
    try:
        opened = conn.execute("SELECT * FROM positions WHERE opened_at >= ?",
                              (since,)).fetchall()
        closed = conn.execute("SELECT * FROM trades WHERE closed_at >= ?",
                              (since,)).fetchall()
    finally:
        conn.close()
    for p in opened:
        label = "TEST " if p["is_test_trade"] else ""
        health.notify(
            db_path, f"open:{p['id']}", "TRADE",
            f"PAPER {label}OPEN {p['side']} {p['asset']} ${p['size_usd']:.0f} @ "
            f"{p['entry_price']:.5g}, stop {p['initial_stop']:.5g}, "
            f"target {p['take_profit']:.5g}", send)
    for t in closed:
        label = "TEST " if t["is_test_trade"] else ""
        health.notify(
            db_path, f"close:{t['position_id']}", "TRADE",
            f"PAPER {label}CLOSE {t['side']} {t['asset']} @ {t['exit_price']:.5g} "
            f"({t['exit_reason']}), net ${t['net_pnl_usd']:+.2f}", send)


def run_cycle(settings: config.Settings, now: datetime | None = None,
              market=None, scorer=None, provider: HeadlineProvider | None = None,
              send=None) -> bool:
    """True if this slot succeeded now or earlier. `market`, `scorer`,
    `provider` and `send` exist for tests and later plug-ins."""
    now = now or datetime.now(UTC)
    path = settings.db_path
    db.migrate(path)
    send = send or health.telegram_sender(settings)
    cycle_id = cycle_id_for(now)

    with db.file_lock(path + ".run", timeout_s=5):     # no overlapping runs
        health.check_overdue(path, now, send)
        with db.writer(path) as conn:
            fresh = db.start_cycle(conn, cycle_id)
            status = conn.execute("SELECT status FROM cycles WHERE cycle_id = ?",
                                  (cycle_id,)).fetchone()[0]
            if not fresh and status != "OK":
                conn.execute("UPDATE cycles SET status = 'RUNNING', error = NULL, "
                             "finished_at = NULL WHERE cycle_id = ?", (cycle_id,))
        if not fresh and status == "OK":
            _notify_trades(path, now, send)
            return True

        error: str | None = None
        previous = signal.signal(signal.SIGALRM, _on_alarm)
        signal.alarm(HARD_TIMEOUT_S)
        try:
            _restore_cache(path)
            snapshots = (market or MarketData(settings)).fetch_all(now)
            # Real headlines by default (free RSS + GDELT, no keys). Tests
            # inject their own provider; a news outage degrades inside the
            # scorer to news UNKNOWN, never a crashed cycle.
            news: NewsBatch = (scorer or LLMScorer(settings)).score(
                provider or RssHeadlineProvider(), now)
            sentiments = {}
            for asset, snap in snapshots.items():
                try:
                    sentiments[asset] = net_sentiment(snap, news, now)
                except Exception:
                    log.exception("sentiment failed for %s", asset)
                    snap.veto("MISSING_FIELD")
                    sentiments[asset] = NetSentiment(0.0, "unavailable", False)
            error = _trade(settings, cycle_id, now, snapshots, news, sentiments)
        except (Exception, CycleTimeout) as exc:
            signal.alarm(0)
            log.error("cycle %s failed: %s", cycle_id, type(exc).__name__)
            error = type(exc).__name__
            with db.writer(path) as conn:
                db.finish_cycle(conn, cycle_id, error)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

        _notify_trades(path, now, send)
        health.check_failures(path, send)
        health.check_run_rate(path, now, send)
    return error is None


def checkpoint(db_path: str) -> None:
    """Fold the WAL into the DB file so that one file holds all state."""
    with db.file_lock(db_path):
        conn = db.connect(db_path)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = config.load_settings()
    try:
        return 0 if run_cycle(settings) else 1
    finally:
        checkpoint(settings.db_path)


if __name__ == "__main__":
    sys.exit(main())
