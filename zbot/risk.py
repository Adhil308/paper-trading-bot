"""Sizing, caps, halts and cooldowns.

Ledger convention (execution must follow it): closing a trade writes ONE
STRATEGY 'PNL' row with net_pnl (after both sides' costs). Open positions are
marked here net of entry and estimated exit cost. TEST positions never affect
equity or halts, but do count toward position and exposure caps."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Mapping

from . import config

FMT = "%Y-%m-%dT%H:%M:%SZ"
MIN_ORDER_USD = 10.0                      # ASSUMPTION


@dataclass(frozen=True)
class Position:
    id: int
    asset: str
    side: str
    opened_at: datetime
    entry_price: float
    qty: float
    size_usd: float
    risk_usd: float
    initial_stop: float
    stop_loss: float
    take_profit: float
    entry_cost_usd: float
    is_test_trade: bool = False

    @property
    def direction(self) -> int:
        return 1 if self.side == "LONG" else -1


@dataclass
class PortfolioState:
    equity: float
    positions: list[Position] = field(default_factory=list)
    halts: set[str] = field(default_factory=set)      # active portfolio halts
    cooldowns: set[str] = field(default_factory=set)  # assets


@dataclass(frozen=True)
class Sizing:
    size_usd: float = 0.0
    size_pct: float = 0.0
    risk_usd: float = 0.0
    veto_codes: tuple[str, ...] = ()


def cost_fraction(asset: str, entry: float, exit_price: float) -> float:
    """Round-trip cost per dollar of notional."""
    spec = config.ASSETS[asset]
    return spec.cost_per_side_usd(1.0, entry) + spec.cost_per_side_usd(1.0, exit_price)


def position_size(asset: str, entry: float, stop: float, equity: float,
                  open_exposure: float = 0.0) -> Sizing:
    """Loss at the stop, costs included, is at most 1% of equity."""
    if entry <= 0 or stop <= 0 or entry == stop or equity <= 0:
        return Sizing(veto_codes=("MISSING_FIELD",))
    loss_frac = abs(entry - stop) / entry + cost_fraction(asset, entry, stop)
    headroom = equity * config.MAX_EXPOSURE_PCT / 100 - open_exposure
    size = math.floor(max(0.0, min(
        equity * config.RISK_PER_TRADE_PCT / 100 / loss_frac,
        equity * config.MAX_SIZE_PCT / 100,
        config.ASSETS[asset].cap_usd,
        equity - open_exposure - config.CASH_RESERVE_USD,
        headroom)))
    if size < MIN_ORDER_USD:
        return Sizing(veto_codes=("EXPOSURE_CAP",))
    return Sizing(float(size), math.floor(size / equity * 10_000) / 100,
                  math.floor(size * loss_frac * 100) / 100)


def entry_vetoes(asset: str, state: PortfolioState) -> list[str]:
    codes = sorted(state.halts)
    if asset in state.cooldowns:
        codes.append("COOLDOWN")
    held = sum(p.asset == asset for p in state.positions)
    if (len(state.positions) >= config.MAX_OPEN_POSITIONS
            or held >= config.MAX_POSITIONS_PER_ASSET):
        codes.append("POSITION_CAP")
    return codes


def unrealised_usd(position: Position, mark: float) -> float:
    exit_cost = config.ASSETS[position.asset].cost_per_side_usd(position.qty * mark, mark)
    gross = position.direction * (mark - position.entry_price) * position.qty
    return gross - position.entry_cost_usd - exit_cost


def open_positions(conn) -> list[Position]:
    rows = conn.execute("SELECT * FROM positions WHERE status = 'OPEN' ORDER BY id")
    return [Position(
        r["id"], r["asset"], r["side"],
        datetime.fromisoformat(r["opened_at"].replace("Z", "+00:00")),
        r["entry_price"], r["qty"], r["size_usd"], r["risk_usd"],
        r["initial_stop"], r["stop_loss"], r["take_profit"],
        r["entry_cost_usd"], bool(r["is_test_trade"])) for r in rows]


def current_equity(conn, positions: list[Position],
                   marks: Mapping[str, float]) -> float:
    cash = conn.execute("SELECT COALESCE(SUM(amount_usd), 0) FROM ledger "
                        "WHERE ledger = 'STRATEGY'").fetchone()[0]
    return cash + sum(unrealised_usd(p, marks.get(p.asset, p.entry_price))
                      for p in positions if not p.is_test_trade)


def _period_bounds(now: datetime) -> tuple[datetime, datetime, datetime, datetime]:
    day = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    week = day - timedelta(days=day.weekday())
    return day, day + timedelta(days=1), week, week + timedelta(days=7)


def _reference(conn, since: datetime, fallback: float) -> float:
    """Equity carried into the period: last snapshot before it, else its first."""
    stamp = since.strftime(FMT)
    row = conn.execute("SELECT equity_usd FROM equity_snapshots WHERE ts < ? "
                       "ORDER BY ts DESC LIMIT 1", (stamp,)).fetchone()
    row = row or conn.execute("SELECT equity_usd FROM equity_snapshots WHERE ts >= ? "
                              "ORDER BY ts LIMIT 1", (stamp,)).fetchone()
    return row[0] if row else fallback


def _active(conn, now: datetime) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT code, asset FROM halts WHERE cleared_at IS NULL "
        "AND (ends_at IS NULL OR ends_at > ?)", (now.strftime(FMT),))]


def _add_halt(conn, code: str, asset: str, now: datetime,
              ends: datetime | None) -> None:
    if (code, asset) not in _active(conn, now):
        conn.execute(
            "INSERT OR IGNORE INTO halts (code, asset, starts_at, ends_at) "
            "VALUES (?, ?, ?, ?)",
            (code, asset, now.strftime(FMT), ends.strftime(FMT) if ends else None))


def refresh_state(conn, marks: Mapping[str, float], now: datetime) -> PortfolioState:
    """Call inside db.writer(): snapshots equity and raises any new halt."""
    positions = open_positions(conn)
    equity = current_equity(conn, positions, marks)
    last = conn.execute("SELECT peak_usd FROM equity_snapshots "
                        "ORDER BY ts DESC LIMIT 1").fetchone()
    peak = max(last[0] if last else config.STARTING_EQUITY_USD, equity)
    day, next_day, week, next_week = _period_bounds(now)
    day_ref = _reference(conn, day, config.STARTING_EQUITY_USD)
    week_ref = _reference(conn, week, config.STARTING_EQUITY_USD)
    for code, reference, limit, ends in (
            ("DAILY_HALT", day_ref, config.DAILY_LOSS_HALT_PCT, next_day),
            ("WEEKLY_HALT", week_ref, config.WEEKLY_LOSS_HALT_PCT, next_week),
            ("DRAWDOWN_HALT", peak, config.DRAWDOWN_HALT_PCT, None)):
        if equity <= reference * (1 - limit / 100):
            _add_halt(conn, code, "", now, ends)
    conn.execute("INSERT OR REPLACE INTO equity_snapshots (ts, equity_usd, peak_usd) "
                 "VALUES (?, ?, ?)", (now.strftime(FMT), equity, peak))
    active = _active(conn, now)
    return PortfolioState(
        equity, positions,
        {code for code, _ in active if code != "COOLDOWN"},
        {asset for code, asset in active if code == "COOLDOWN"})


def record_stop_out(conn, asset: str, now: datetime) -> None:
    _add_halt(conn, "COOLDOWN", asset, now,
              now + timedelta(hours=config.COOLDOWN_HOURS))


def resume(conn, now: datetime) -> bool:
    """/resume: clear the drawdown halt and restart the peak at current equity.
    Daily/weekly halts still run to the end of their period."""
    cur = conn.execute("UPDATE halts SET cleared_at = ? WHERE code = 'DRAWDOWN_HALT' "
                       "AND cleared_at IS NULL", (now.strftime(FMT),))
    if not cur.rowcount:
        return False
    last = conn.execute("SELECT equity_usd FROM equity_snapshots "
                        "ORDER BY ts DESC LIMIT 1").fetchone()
    if last:
        conn.execute("INSERT OR REPLACE INTO equity_snapshots (ts, equity_usd, "
                     "peak_usd) VALUES (?, ?, ?)", (now.strftime(FMT), last[0], last[0]))
    return True
