"""SQLite access: WAL, versioned migrations, single writer via file lock."""
from __future__ import annotations

import fcntl
import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping

ROOT = Path(__file__).resolve().parent.parent
# Append (version, file) pairs here; never edit an applied migration.
MIGRATIONS = ((1, ROOT / "schema.sql"), (2, ROOT / "schema2.sql"),
              (3, ROOT / "schema3.sql"))

DECISION_COLUMNS = (
    "asset", "action", "side", "reason", "entry_price", "stop_loss",
    "take_profit", "size_pct", "size_usd", "risk_usd", "confidence",
    "net_sentiment", "sentiment_explanation", "data_timestamp", "data_source",
    "data_age_s", "next_trigger", "veto_codes", "levels_are_hypothetical",
    "is_test_trade",
)


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: str, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=30)
    else:
        conn = sqlite3.connect(path, isolation_level=None, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def file_lock(path: str, timeout_s: float = 60.0) -> Iterator[None]:
    """Exclusive inter-process lock. Not re-entrant: do not nest writer()."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path + ".lock", "a") as handle:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("database writer lock is busy")
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def writer(path: str) -> Iterator[sqlite3.Connection]:
    """The only way to write: file lock plus one IMMEDIATE transaction.
    Keep it short; never do network calls inside."""
    with file_lock(path):
        conn = connect(path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()


def migrate(path: str) -> int:
    with file_lock(path):
        conn = connect(path)
        try:
            current = conn.execute("PRAGMA user_version").fetchone()[0]
            for version, sql_file in MIGRATIONS:
                if version <= current:
                    continue
                script = sql_file.read_text(encoding="utf-8")
                try:
                    conn.executescript(
                        f"BEGIN IMMEDIATE;\n{script}\n"
                        f"PRAGMA user_version={int(version)};\nCOMMIT;"
                    )
                except sqlite3.Error:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                current = version
            return current
        finally:
            conn.close()


def start_cycle(conn: sqlite3.Connection, cycle_id: str) -> bool:
    cur = conn.execute(
        "INSERT INTO cycles (cycle_id, started_at) VALUES (?, ?) "
        "ON CONFLICT (cycle_id) DO NOTHING",
        (cycle_id, utcnow_iso()),
    )
    return cur.rowcount == 1


def finish_cycle(conn: sqlite3.Connection, cycle_id: str, error: str | None = None) -> None:
    conn.execute(
        "UPDATE cycles SET finished_at = ?, status = ?, error = ? WHERE cycle_id = ?",
        (utcnow_iso(), "FAILED" if error else "OK", error, cycle_id),
    )


def heartbeat(conn: sqlite3.Connection, component: str, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO heartbeat (component, last_beat_at, detail) VALUES (?, ?, ?) "
        "ON CONFLICT (component) DO UPDATE SET "
        "last_beat_at = excluded.last_beat_at, detail = excluded.detail",
        (component, utcnow_iso(), detail),
    )


def insert_decision(conn: sqlite3.Connection, cycle_id: str, decision: Mapping,
                    score: float | None = None) -> bool:
    """Takes Decision.model_dump(mode='json'). False if (cycle_id, asset) exists."""
    row = {name: decision[name] for name in DECISION_COLUMNS}
    row["veto_codes"] = json.dumps(row["veto_codes"])
    row["score"] = score
    row["cycle_id"] = cycle_id
    row["created_at"] = utcnow_iso()
    columns = ", ".join(row)
    params = ", ".join(f":{name}" for name in row)
    cur = conn.execute(
        f"INSERT INTO decisions ({columns}) VALUES ({params}) "
        "ON CONFLICT (cycle_id, asset) DO NOTHING",
        row,
    )
    return cur.rowcount == 1


def claim_message(conn: sqlite3.Connection, dedupe_key: str, kind: str) -> bool:
    """Commit the claim BEFORE sending. At-most-once: a PENDING row left by a
    crash is never resent; only an explicit FAILED row can be reclaimed."""
    cur = conn.execute(
        "INSERT INTO sent_messages (dedupe_key, kind, status, created_at) "
        "VALUES (?, ?, 'PENDING', ?) "
        "ON CONFLICT (dedupe_key) DO UPDATE SET status = 'PENDING' "
        "WHERE sent_messages.status = 'FAILED'",
        (dedupe_key, kind, utcnow_iso()),
    )
    return cur.rowcount == 1


def finish_message(conn: sqlite3.Connection, dedupe_key: str, message_id: int | None) -> None:
    """message_id=None means Telegram definitely rejected it (safe to retry).
    On an ambiguous timeout, do not call this: leave the row PENDING."""
    sent = message_id is not None
    conn.execute(
        "UPDATE sent_messages SET status = ?, sent_at = ?, telegram_message_id = ? "
        "WHERE dedupe_key = ?",
        ("SENT" if sent else "FAILED", utcnow_iso() if sent else None,
         message_id, dedupe_key),
    )


if __name__ == "__main__":
    from .config import load_settings

    print(f"schema version {migrate(load_settings().db_path)}")
