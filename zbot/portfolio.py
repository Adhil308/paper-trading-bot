"""Paper broker and ledger. Every function runs inside the caller's db.writer().

Fills are at the quoted price; spread, slippage and fees are booked as costs.
One net P&L ledger row per closed trade (see risk.py)."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from . import calendars, config, db, risk
from .data_sources import Snapshot
from .models import Decision
from .strategy import Outcome

# Disabled 2026-12-29: the pipeline is proven (EURUSD score-82 entry), and
# tagging hid real strategy activity from P&L. Existing TEST position stays
# in its own ledger; briefing also shows strategy-equivalent P&L incl. it.
TEST_TRADE_ARMED = False


def test_armed(conn) -> bool:
    """Disarms permanently once a TEST position exists (open or closed)."""
    used = conn.execute("SELECT 1 FROM positions WHERE is_test_trade = 1").fetchone()
    return TEST_TRADE_ARMED and used is None


def tag_test_trade(conn, outcomes: list[Outcome]) -> list[Outcome]:
    """Relabel the best ranked entry that passed all rules with confidence > 70."""
    if not test_armed(conn):
        return outcomes
    out = list(outcomes)
    for i, o in enumerate(out):
        d = o.decision
        if (d.is_entry and d.confidence > config.TEST_TRADE_MIN_CONFIDENCE
                and d.size_pct <= config.TEST_TRADE_MAX_SIZE_PCT):
            data = d.model_dump(mode="json")
            data.update(is_test_trade=True, reason=f"TEST: {d.reason}"[:140])
            out[i] = replace(o, decision=Decision.model_validate(data))
            break
    return out


def gap_exit(position: risk.Position, snap: Snapshot,
             last_seen: datetime | None, outcome: Outcome) -> Outcome:
    """Stop gapped at a session open: fill at that open, not at the stop.

    Applies once the session's first 4h bar is closed. An earlier cycle fills at
    the first price it observes (the strategy's ordinary stop rule)."""
    if (last_seen is None or not snap.market_open or not snap.bars_4h
            or config.ASSETS[position.asset].calendar == "24_7"):
        return outcome
    d = position.direction
    for bar in snap.bars_4h:
        if bar.open_time <= last_seen or bar.open_time < position.opened_at:
            continue
        bounds = calendars.session_bounds(position.asset, bar.open_time)
        if not bounds or bounds[0] != bar.open_time:
            continue
        # The stop cannot have moved since last_seen, so it applied at this open.
        if d * (bar.open - position.stop_loss) <= 0:
            data = outcome.decision.model_dump(mode="json")
            data.update(
                action="SELL" if d > 0 else "BUY", side=position.side,
                reason=f"Close {position.side}: stop gapped at session open",
                entry_price=position.entry_price, stop_loss=position.stop_loss,
                take_profit=position.take_profit, size_usd=position.size_usd,
                risk_usd=position.risk_usd, veto_codes=[], next_trigger="",
                levels_are_hypothetical=False,
                is_test_trade=position.is_test_trade)
            return replace(
                outcome, decision=Decision.model_validate(data), new_stop=None,
                position_id=position.id, exit_price=bar.open, exit_reason="STOP",
                stopped_out=d * (bar.open - position.entry_price) <= 0)
        break
    return outcome


def open_position(conn, decision_id: int, decision: Decision, now: datetime) -> int:
    spec = config.ASSETS[decision.asset.value]
    price = decision.entry_price
    cur = conn.execute(
        "INSERT INTO positions (open_decision_id, asset, side, opened_at, "
        "entry_price, qty, size_usd, risk_usd, initial_stop, stop_loss, "
        "take_profit, entry_cost_usd, is_test_trade) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (decision_id, spec.key, decision.side.value, now.strftime(risk.FMT), price,
         decision.size_usd / price, decision.size_usd, decision.risk_usd,
         decision.stop_loss, decision.stop_loss, decision.take_profit,
         spec.cost_per_side_usd(decision.size_usd, price),
         int(decision.is_test_trade)))
    return cur.lastrowid


def close_position(conn, position: risk.Position, exit_price: float, reason: str,
                   stopped_out: bool, now: datetime) -> float:
    """Returns net P&L. Closing an already closed position is a no-op."""
    stamp = now.strftime(risk.FMT)
    done = conn.execute("UPDATE positions SET status = 'CLOSED' "
                        "WHERE id = ? AND status = 'OPEN'", (position.id,))
    if not done.rowcount:
        return 0.0
    spec = config.ASSETS[position.asset]
    gross = position.direction * (exit_price - position.entry_price) * position.qty
    costs = position.entry_cost_usd + spec.cost_per_side_usd(
        position.qty * exit_price, exit_price)
    net = gross - costs
    trade_id = conn.execute(
        "INSERT INTO trades (position_id, asset, side, opened_at, closed_at, "
        "entry_price, exit_price, qty, gross_pnl_usd, costs_usd, net_pnl_usd, "
        "exit_reason, is_test_trade) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (position.id, position.asset, position.side,
         position.opened_at.strftime(risk.FMT), stamp, position.entry_price,
         exit_price, position.qty, gross, costs, net, reason,
         int(position.is_test_trade))).lastrowid
    conn.execute(
        "INSERT INTO ledger (entry_key, ledger, ts, kind, amount_usd, trade_id) "
        "VALUES (?, ?, ?, 'PNL', ?, ?)",
        (f"trade:{position.id}:close",
         "TEST" if position.is_test_trade else "STRATEGY", stamp, net, trade_id))
    if stopped_out and not position.is_test_trade:
        risk.record_stop_out(conn, position.asset, now)
    return net


def apply_outcome(conn, cycle_id: str, outcome: Outcome,
                  positions: dict[int, risk.Position], now: datetime) -> bool:
    """Record the decision and act on it. Nothing happens if (cycle_id, asset)
    was already recorded, so a re-run cannot trade twice."""
    decision = outcome.decision
    if not db.insert_decision(conn, cycle_id, decision.model_dump(mode="json"),
                              score=outcome.score or None):
        return False
    if decision.is_entry:
        row = conn.execute("SELECT id FROM decisions WHERE cycle_id = ? AND asset = ?",
                           (cycle_id, decision.asset.value)).fetchone()
        open_position(conn, row[0], decision, now)
    elif outcome.exit_price is not None:
        close_position(conn, positions[outcome.position_id], outcome.exit_price,
                       outcome.exit_reason, outcome.stopped_out, now)
    elif outcome.new_stop is not None:
        conn.execute("UPDATE positions SET stop_loss = ? WHERE id = ? "
                     "AND status = 'OPEN'", (outcome.new_stop, outcome.position_id))
    return True


def pnl_summary(conn, marks: dict[str, float]) -> dict:
    """Strategy P&L per asset and total; the TEST trade is reported separately."""
    assets = {a: {"realised": 0.0, "unrealised": 0.0, "trades": 0}
              for a in config.ASSETS}
    for row in conn.execute("SELECT asset, SUM(net_pnl_usd), COUNT(*) "
                            "FROM strategy_trades GROUP BY asset"):
        assets[row[0]].update(realised=row[1], trades=row[2])
    test = conn.execute("SELECT COALESCE(SUM(net_pnl_usd), 0) "
                        "FROM test_trades").fetchone()[0]
    for p in risk.open_positions(conn):
        value = risk.unrealised_usd(p, marks.get(p.asset, p.entry_price))
        if p.is_test_trade:
            test += value
        else:
            assets[p.asset]["unrealised"] += value
    total = sum(v["realised"] + v["unrealised"] for v in assets.values())
    # Strategy-equivalent: what P&L would show if the one TEST trade (a real
    # qualifying entry) had counted. Ledger/equity/halts still exclude it.
    return {"assets": assets, "total": total, "test_total": test,
            "strategy_equivalent_total": total + test}
