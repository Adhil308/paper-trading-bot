"""Daily 22:00 (ZBOT_TZ) briefing. Run after each cycle: python -m zbot.briefing
Parts are frozen in the DB and each is sent at most once."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import config, db, health, portfolio, risk
from .forecast import SOURCE, get_kv, set_kv, source_weight

UTC = timezone.utc
CATCH_UP_H = 8          # ASSUMPTION: GitHub cron can be late
PART_LIMIT = 3900       # Telegram allows 4096


def marks(conn) -> dict[str, float]:
    return {name[5:]: float(value) for name, value in conn.execute(
        "SELECT component, detail FROM heartbeat WHERE component LIKE 'mark:%'")}


def split(lines: list[str]) -> list[str]:
    parts, current = [], ""
    for line in lines:
        line = line[:PART_LIMIT]
        if current and len(current) + len(line) + 1 > PART_LIMIT:
            parts.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    return parts + [current] if current else parts


def asset_totals(summary: dict) -> dict[str, float]:
    return {a: v["realised"] + v["unrealised"] for a, v in summary["assets"].items()}


def status_lines(conn, now: datetime) -> list[str]:
    positions, prices = risk.open_positions(conn), marks(conn)
    equity = risk.current_equity(conn, positions, prices)
    lines = [f"Portfolio: ${equity:,.2f} "
             f"({equity - config.STARTING_EQUITY_USD:+,.2f} since start)",
             "", "Open positions:"]
    for p in positions:
        mark = prices.get(p.asset, p.entry_price)
        lines.append(
            f"{'TEST ' if p.is_test_trade else ''}{p.side} {p.asset} "
            f"${p.size_usd:.0f} @ {p.entry_price:.5g}, now {mark:.5g}, stop "
            f"{p.stop_loss:.5g}, target {p.take_profit:.5g}, "
            f"P&L ${risk.unrealised_usd(p, mark):+.2f}")
    if not positions:
        lines.append("none")
    halts = conn.execute(
        "SELECT code, asset, ends_at FROM halts WHERE cleared_at IS NULL AND "
        "(ends_at IS NULL OR ends_at > ?)", (now.strftime(risk.FMT),)).fetchall()
    for code, asset, ends in halts:
        lines.append(f"Halt: {code} {asset} until {ends or '/resume'}".replace("  ", " "))
    last = health.last_success(conn)
    age = f"{int((now - last).total_seconds() // 60)} min ago" if last else "never"
    lines.append(f"Health: last good cycle {age}, "
                 f"{len(health.failure_streak(conn))} failed in a row")
    return lines


def compose(conn, now: datetime, since: datetime,
            baseline: dict[str, float] | None) -> list[str]:
    prices = marks(conn)
    summary = portfolio.pnl_summary(conn, prices)
    totals = asset_totals(summary)
    lines = [f"PAPER briefing {now:%Y-%m-%d %H:%M} UTC", ""]
    lines += status_lines(conn, now)

    lines += ["", f"Strategy P&L total: ${summary['total']:+.2f} "
                  f"(TEST, excluded: ${summary['test_total']:+.2f}; "
                  f"strategy-equivalent incl. TEST: "
                  f"${summary.get('strategy_equivalent_total', summary['total']):+.2f})"]
    lines += [f"{a}: ${totals[a]:+.2f} ({v['trades']} closed)"
              for a, v in summary["assets"].items()]
    change = {a: totals[a] - (baseline or {}).get(a, 0.0) for a in totals}
    label = "today" if baseline is not None else "since start"
    if any(abs(v) >= 0.005 for v in change.values()):
        best, worst = max(change, key=change.get), min(change, key=change.get)
        lines.append(f"Best {label}: {best} ${change[best]:+.2f}. "
                     f"Worst: {worst} ${change[worst]:+.2f}")
    else:
        lines.append(f"Best/worst {label}: no P&L change")

    stats = health.run_stats(conn, now)
    warn = (" WARNING: wake-ups dropped"
            if stats["ok"] < config.RUNS_ALERT_BELOW_PER_DAY else "")
    lines += ["", f"Runs (last 24h): {stats['ok']} OK cycles "
                  f"(expected ~{config.RUNS_EXPECTED_PER_DAY}), largest gap "
                  f"{stats['largest_gap_min']} min{warn}"]

    lines += ["", "Decisions (last 24h):"]
    stamp = since.strftime(risk.FMT)
    has_score = conn.execute(
        "SELECT 1 FROM pragma_table_info('decisions') WHERE name = 'score'"
    ).fetchone()
    for asset in config.ASSETS:
        rows = conn.execute(
            "SELECT action, reason, next_trigger, net_sentiment"
            + (", score" if has_score else ", NULL")
            + " FROM decisions WHERE asset = ? "
            "AND created_at >= ? ORDER BY id", (asset, stamp)).fetchall()
        if not rows:
            lines.append(f"{asset}: none")
            continue
        seen: dict[str, int] = {}
        for action, reason, *_ in rows:
            if action in ("BUY", "SELL", "VETO"):
                key = f"{action}: {reason}"
                seen[key] = seen.pop(key, 0) + 1     # keep most recent last
        score = f"{rows[-1][4]:.0f}" if rows[-1][4] is not None else "-"
        lines.append(f"{asset} ({len(rows)} checks, score {score}, "
                     f"sentiment {rows[-1][3]:+.2f}), latest "
                     f"{rows[-1][0]}: {rows[-1][1]}")
        # Missed-opportunity audit: latest score alone hides how close the
        # asset came during the window. Show the best score seen and the
        # fewest gates failed, so "did we skip a real setup?" is answerable
        # from the briefing itself.
        scored = [r[4] for r in rows if r[4] is not None]
        gate_counts = []
        for action, reason, *_ in rows:
            if action == "HOLD" and reason.startswith("No ") \
                    and " entry [" in reason:
                codes = reason.split("[", 1)[1].split("]", 1)[0]
                gate_counts.append((len([c for c in codes.split(",") if c]),
                                    codes))
        if scored or gate_counts:
            audit = []
            if scored:
                audit.append(f"best score {max(scored):.0f}/"
                             f"{config.MIN_OPPORTUNITY_SCORE}")
            if gate_counts:
                fewest, codes = min(gate_counts)
                audit.append(f"fewest gates failed {fewest} [{codes}]")
            lines.append("  closest today: " + ", ".join(audit))
        lines += [f"  {key} x{n}" for key, n in list(seen.items())[-4:]]
        lines.append(f"  next: {rows[-1][2] or '-'}")

    lines += ["", "Activity (last 24h):"]
    entries = conn.execute(
        "SELECT COUNT(*) FROM decisions WHERE created_at >= ? "
        "AND ((action = 'BUY' AND side = 'LONG') "
        "OR (action = 'SELL' AND side = 'SHORT'))", (stamp,)).fetchone()[0]
    explores = conn.execute(
        "SELECT COUNT(*) FROM decisions WHERE created_at >= ? "
        "AND reason LIKE 'EXPLORE%'", (stamp,)).fetchone()[0]
    lines.append(f"Entries: {entries} (exploration: {explores})")
    blockers: dict[str, int] = {}
    for (reason,) in conn.execute(
            "SELECT reason FROM decisions WHERE created_at >= ? "
            "AND action = 'HOLD' AND reason LIKE 'No % entry [%]%'", (stamp,)):
        codes = reason.split("[", 1)[1].split("]", 1)[0]
        for code in codes.split(","):
            if code:
                blockers[code] = blockers.get(code, 0) + 1
    if blockers:
        top = sorted(blockers.items(), key=lambda kv: -kv[1])[:4]
        lines.append("Top entry blockers: "
                     + ", ".join(f"{code} x{n}" for code, n in top))
    else:
        lines.append("Top entry blockers: none recorded")
    unknown = conn.execute(
        "SELECT COUNT(*) FROM decisions WHERE created_at >= ? "
        "AND sentiment_explanation LIKE '%news UNKNOWN%'", (stamp,)).fetchone()[0]
    total_decisions = conn.execute(
        "SELECT COUNT(*) FROM decisions WHERE created_at >= ?",
        (stamp,)).fetchone()[0]
    lines.append(f"News: unknown in {unknown}/{total_decisions} checks")
    has_shadow = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'shadow_trades'").fetchone()
    if has_shadow:
        open_n = conn.execute(
            "SELECT COUNT(*) FROM shadow_trades WHERE status = 'OPEN'"
        ).fetchone()[0]
        closed = conn.execute(
            "SELECT COUNT(*), COALESCE(AVG(r_multiple), 0) "
            "FROM shadow_trades WHERE status = 'CLOSED'").fetchone()
        lines.append(
            f"Shadow near-misses: {open_n} open, {closed[0]} closed "
            f"(avg {closed[1]:+.2f}R)")
        shadow_gates: dict[str, int] = {}
        for (codes,) in conn.execute(
                "SELECT gate_codes FROM shadow_trades WHERE gate_codes != ''"):
            for code in codes.split(","):
                if code:
                    shadow_gates[code] = shadow_gates.get(code, 0) + 1
        if shadow_gates:
            top = sorted(shadow_gates.items(), key=lambda kv: -kv[1])[:4]
            lines.append("Shadow blocked by: "
                         + ", ".join(f"{c} x{n}" for c, n in top))
        # Name the shadow trades: an aggregate count cannot show which
        # skipped setup is being tracked or what it would have done.
        for asset, side, entry, score, codes in conn.execute(
                "SELECT asset, side, entry_price, score, gate_codes "
                "FROM shadow_trades WHERE status = 'OPEN' ORDER BY asset"):
            lines.append(f"  shadow open: {side} {asset} @ {entry:.5g} "
                         f"score {score:.0f} blocked [{codes}]")
        for asset, side, r_mult, codes in conn.execute(
                "SELECT asset, side, r_multiple, gate_codes "
                "FROM shadow_trades WHERE status = 'CLOSED' "
                "AND closed_at >= ? ORDER BY closed_at", (stamp,)):
            lines.append(f"  shadow closed 24h: {side} {asset} "
                         f"{r_mult:+.2f}R blocked [{codes}]")

    lines += ["", f"Forecast vs actual (cone weight "
                  f"{source_weight(conn, SOURCE, persist=False):g}):"]
    for asset in config.ASSETS:
        done = conn.execute(
            "SELECT id, forecast_date, outcome FROM forecasts WHERE asset = ? AND "
            "outcome IS NOT NULL ORDER BY forecast_date DESC LIMIT 1", (asset,)).fetchone()
        live = conn.execute(
            "SELECT low, high FROM forecasts WHERE asset = ? AND outcome IS NULL "
            "ORDER BY forecast_date DESC LIMIT 1", (asset,)).fetchone()
        text = f"{asset}: "
        if done:
            low, high = get_kv(conn, f"forecast_raw:{done[0]}", [0, 0])
            actual = get_kv(conn, f"forecast_actual:{done[0]}", {}).get("actual", 0)
            text += f"{done[1]} {low:.5g}-{high:.5g}, actual {actual:.5g} {done[2]}; "
        text += f"live {live[0]:.5g}-{live[1]:.5g}" if live else "no live cone"
        lines.append(text)
    return split(lines)


def due_date(now: datetime, tz: str) -> str | None:
    local = now.astimezone(ZoneInfo(tz))
    boundary = local.replace(hour=config.BRIEFING_HOUR, minute=config.BRIEFING_MINUTE,
                             second=0, microsecond=0)
    if local < boundary:
        boundary -= timedelta(days=1)
    late = local - boundary
    return boundary.date().isoformat() if late <= timedelta(hours=CATCH_UP_H) else None


def run(settings: config.Settings, now: datetime | None = None, send=None) -> bool:
    now = now or datetime.now(UTC)
    path = settings.db_path
    db.migrate(path)
    send = send or health.telegram_sender(settings)
    day = due_date(now, settings.tz)
    if day is None or send is None:
        return False
    with db.writer(path) as conn:
        frozen = get_kv(conn, "briefing:frozen", {})
        if frozen.get("date") != day:
            parts = compose(conn, now, now - timedelta(hours=24),
                            get_kv(conn, "briefing:baseline"))
            frozen = {"date": day, "parts": parts}
            set_kv(conn, "briefing:frozen", frozen)
            set_kv(conn, "briefing:baseline",
                   asset_totals(portfolio.pnl_summary(conn, marks(conn))))
    sent = [health.notify(path, f"briefing:{day}:{n}", "BRIEFING", part, send)
            for n, part in enumerate(frozen["parts"])]
    return any(sent)


if __name__ == "__main__":
    from .cycle import checkpoint

    logging.basicConfig(level=logging.INFO)
    loaded = config.load_settings()
    try:
        run(loaded)
    finally:
        checkpoint(loaded.db_path)
