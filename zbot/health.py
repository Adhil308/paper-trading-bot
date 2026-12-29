"""Heartbeat, failure streak, overdue alarm and de-duplicated Telegram sends.

A run that never starts cannot alert about itself: the overdue alarm fires on
the next run. `python -m zbot.health` exits 1 when overdue, for an outside
watchdog."""
from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta, timezone
from typing import Callable

import requests

from . import config, db

log = logging.getLogger(__name__)
FAILURE_ALERT_AFTER = 2
OVERDUE_S = 75 * 60
Sender = Callable[[str], "int | None"]   # message id; None = definitely rejected


def telegram_sender(settings: config.Settings) -> Sender | None:
    if not (settings.telegram_bot_token and settings.telegram_chat_id):
        return None

    def send(text: str) -> int | None:
        url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
        response = requests.post(
            url, json={"chat_id": settings.telegram_chat_id, "text": text}, timeout=15)
        if 400 <= response.status_code < 500:
            return None
        response.raise_for_status()
        return response.json()["result"]["message_id"]

    return send


def notify(db_path: str, key: str, kind: str, text: str, send: Sender | None) -> bool:
    """At most once per key. Never raises; never logs the URL (holds the token)."""
    if send is None:
        return False
    try:
        with db.writer(db_path) as conn:
            if not db.claim_message(conn, key, kind):
                return False
        message_id = send(text)            # ambiguous failure leaves PENDING
        with db.writer(db_path) as conn:
            db.finish_message(conn, key, message_id)
        return message_id is not None
    except Exception as exc:
        log.warning("notify %s failed: %s", key, type(exc).__name__)
        return False


def last_success(conn) -> datetime | None:
    row = conn.execute("SELECT MAX(finished_at) FROM cycles "
                       "WHERE status = 'OK'").fetchone()
    return datetime.fromisoformat(row[0].replace("Z", "+00:00")) if row[0] else None


def failure_streak(conn, current: str | None = None) -> list[str]:
    """Newest first: cycles since the last OK one. An unfinished RUNNING cycle
    other than `current` was killed, so it counts as failed."""
    streak = []
    for cycle_id, status in conn.execute(
            "SELECT cycle_id, status FROM cycles ORDER BY cycle_id DESC LIMIT 100"):
        if cycle_id == current:
            continue
        if status == "OK":
            break
        streak.append(cycle_id)
    return streak


def is_overdue(conn, now: datetime) -> bool:
    last = last_success(conn)
    return last is not None and (now - last).total_seconds() > OVERDUE_S


def check_overdue(db_path: str, now: datetime, send: Sender | None) -> None:
    conn = db.connect(db_path, readonly=True)
    try:
        last = last_success(conn) if is_overdue(conn, now) else None
    finally:
        conn.close()
    if last:
        minutes = int((now - last).total_seconds() // 60)
        notify(db_path, f"alert:overdue:{last.isoformat()}", "ALERT",
               f"PAPER zbot: no successful cycle for {minutes} min "
               f"(last {last:%Y-%m-%d %H:%M} UTC)", send)


def run_stats(conn, now: datetime, hours: int = 24) -> dict:
    """OK cycles in the window, largest gap between them (incl. the tail
    gap to `now`), and when the bot first ever cycled. Wake-up evidence:
    GitHub cron silently dropped to 2-4 runs/day on 2026-12-28/29."""
    since = (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stamps = [datetime.fromisoformat(r[0].replace("Z", "+00:00"))
              for r in conn.execute(
                  "SELECT finished_at FROM cycles WHERE status = 'OK' "
                  "AND finished_at >= ? ORDER BY finished_at", (since,))]
    gaps = [(b - a).total_seconds() / 60
            for a, b in zip(stamps, stamps[1:])]
    if stamps:
        gaps.append((now - stamps[-1]).total_seconds() / 60)
    first = conn.execute("SELECT MIN(started_at) FROM cycles").fetchone()[0]
    return {"ok": len(stamps),
            "largest_gap_min": int(max(gaps)) if gaps else None,
            "first_cycle": (datetime.fromisoformat(
                first.replace("Z", "+00:00")) if first else None)}


def check_run_rate(db_path: str, now: datetime, send: Sender | None) -> None:
    """Alert once per UTC day if wake-ups collapsed below the floor.
    Only once the bot has a full day of history, so day one stays quiet."""
    conn = db.connect(db_path, readonly=True)
    try:
        stats = run_stats(conn, now)
    finally:
        conn.close()
    first = stats["first_cycle"]
    if first is None or now - first < timedelta(hours=24):
        return
    if stats["ok"] < config.RUNS_ALERT_BELOW_PER_DAY:
        notify(db_path, f"alert:runrate:{now:%Y-%m-%d}", "ALERT",
               f"PAPER zbot: only {stats['ok']} successful cycles in 24h "
               f"(expected ~{config.RUNS_EXPECTED_PER_DAY}, largest gap "
               f"{stats['largest_gap_min']} min) - wake-ups are being "
               f"dropped", send)


def check_failures(db_path: str, send: Sender | None) -> None:
    """Call after the cycle has been marked OK or FAILED. One alert per streak."""
    conn = db.connect(db_path, readonly=True)
    try:
        streak = failure_streak(conn)
    finally:
        conn.close()
    if len(streak) >= FAILURE_ALERT_AFTER:
        notify(db_path, f"alert:failures:{streak[-1]}", "ALERT",
               f"PAPER zbot: {len(streak)} cycles failed in a row "
               f"(latest {streak[0]})", send)


if __name__ == "__main__":
    settings = config.load_settings()
    connection = db.connect(settings.db_path, readonly=True)
    late = last_success(connection) is None or is_overdue(
        connection, datetime.now(timezone.utc))
    print("OVERDUE" if late else "OK")
    sys.exit(1 if late else 0)
