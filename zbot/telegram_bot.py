"""Poll once, handle commands, exit. Run BEFORE the cycle so that /halt applies
to it: python -m zbot.telegram_bot. Never logs URLs or message text."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import requests

from . import briefing, config, db, health, risk
from .forecast import get_kv, set_kv

log = logging.getLogger("zbot.telegram")
UTC = timezone.utc
MANUAL = "MANUAL"   # halts.asset marker; blocks entries like any portfolio halt
HELP = "Commands: /status /halt /resume /why [asset] /report"


def fetch_updates(token: str, offset: int, session=requests) -> list[dict]:
    try:
        response = session.get(f"https://api.telegram.org/bot{token}/getUpdates",
                               params={"offset": offset, "timeout": 0, "limit": 50,
                                       "allowed_updates": '["message"]'}, timeout=20)
        response.raise_for_status()
        return response.json()["result"]
    except (requests.RequestException, ValueError, KeyError) as exc:
        log.warning("getUpdates failed: %s", type(exc).__name__)
        return []


def halt(conn, now: datetime) -> str:
    active = conn.execute("SELECT 1 FROM halts WHERE code = 'DRAWDOWN_HALT' AND "
                          "asset = ? AND cleared_at IS NULL", (MANUAL,)).fetchone()
    if not active:
        conn.execute("INSERT OR REPLACE INTO halts (code, asset, starts_at) "
                     "VALUES ('DRAWDOWN_HALT', ?, ?)", (MANUAL, now.strftime(risk.FMT)))
    return "PAPER: new entries halted until /resume. Exits still run."


def resume(conn, now: datetime) -> str:
    """The drawdown peak is reset only if a real drawdown halt is active."""
    real = conn.execute("SELECT 1 FROM halts WHERE code = 'DRAWDOWN_HALT' AND "
                        "asset = '' AND cleared_at IS NULL").fetchone()
    if real:
        risk.resume(conn, now)
        text = "Drawdown halt cleared; peak reset to current equity."
    else:
        cur = conn.execute(
            "UPDATE halts SET cleared_at = ? WHERE code = 'DRAWDOWN_HALT' AND "
            "asset = ? AND cleared_at IS NULL", (now.strftime(risk.FMT), MANUAL))
        text = "Manual halt cleared." if cur.rowcount else "No halt to clear."
    others = [r[0] for r in conn.execute(
        "SELECT DISTINCT code FROM halts WHERE cleared_at IS NULL AND ends_at > ? "
        "AND code != 'COOLDOWN'", (now.strftime(risk.FMT),))]
    if others:
        text += f" Still active until period end: {', '.join(others)}."
    return f"PAPER: {text}"


def why(conn, argument: str) -> str:
    wanted = argument.upper().replace("/", "")
    assets = [wanted] if wanted in config.ASSETS else list(config.ASSETS)
    lines = []
    for asset in assets:
        row = conn.execute("SELECT * FROM decisions WHERE asset = ? "
                           "ORDER BY id DESC LIMIT 1", (asset,)).fetchone()
        if not row:
            lines.append(f"{asset}: no decision yet")
            continue
        codes = row["veto_codes"].strip("[]").replace('"', "")
        lines.append(f"{asset} {row['action']} ({row['cycle_id']}): {row['reason']}"
                     + (f" [{codes}]" if codes else "")
                     + f"\n  sentiment {row['net_sentiment']:+.2f}: "
                       f"{row['sentiment_explanation']}"
                     + f"\n  next: {row['next_trigger'] or '-'}")
    return "\n".join(lines)


def handle(conn, text: str, now: datetime) -> list[str]:
    words = text.split()
    if not words or not words[0].startswith("/"):
        return []
    command = words[0].split("@")[0].lower()
    if command == "/halt":
        return [halt(conn, now)]
    if command == "/resume":
        return [resume(conn, now)]
    if command == "/status":
        return briefing.split(["PAPER status"] + briefing.status_lines(conn, now))
    if command == "/why":
        return briefing.split(why(conn, words[1] if len(words) > 1 else "").split("\n"))
    if command == "/report":
        return briefing.compose(conn, now, now - timedelta(hours=24),
                                get_kv(conn, "briefing:baseline"))
    return [HELP]


def run(settings: config.Settings, now: datetime | None = None, send=None,
        updates: list[dict] | None = None) -> int:
    """Returns the number of authorised commands handled."""
    now = now or datetime.now(UTC)
    path = settings.db_path
    db.migrate(path)
    send = send or health.telegram_sender(settings)
    if send is None:
        return 0
    conn = db.connect(path, readonly=True)
    try:
        offset = get_kv(conn, "tg:offset", 0)
    finally:
        conn.close()
    if updates is None:
        updates = fetch_updates(settings.telegram_bot_token, offset)
    handled = 0
    for update in updates:
        update_id = update["update_id"]
        if update_id < offset:
            continue
        message = update.get("message") or {}
        allowed = str((message.get("chat") or {}).get("id")) == settings.telegram_chat_id
        replies: list[str] = []
        try:
            with db.writer(path) as conn:     # effect and offset commit together
                if allowed:
                    replies = handle(conn, message.get("text") or "", now)
                set_kv(conn, "tg:offset", update_id + 1)
        except Exception as exc:
            log.warning("command failed: %s", type(exc).__name__)
            replies = ["PAPER: that command failed; please retry."]
            with db.writer(path) as conn:
                set_kv(conn, "tg:offset", update_id + 1)
        handled += bool(replies)
        for n, reply in enumerate(replies):
            health.notify(path, f"tg:{update_id}:{n}", "REPLY", reply, send)
    return handled


if __name__ == "__main__":
    from .cycle import checkpoint

    logging.basicConfig(level=logging.INFO)
    loaded = config.load_settings()
    try:
        run(loaded)
    finally:
        checkpoint(loaded.db_path)
