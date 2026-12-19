"""Walk-forward replay of the live strategy code over history.

Signals use only bars closed by time t; market orders fill at that asset's NEXT
bar open; stops and targets rest intrabar (stop first, gaps at the open).
Differences from live: no headlines (news neutral), no TEST trade, no /resume,
exits are checked on 4h bars rather than every 30 minutes.

  python -m zbot.backtest --download --data data/history
  python -m zbot.backtest --data data/history --folds 4
"""
from __future__ import annotations

import argparse
import csv
import json
import time
from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from . import config, data_sources as ds, forecast, risk, scoring, strategy
from .sentiment import NewsBatch, net_sentiment

UTC = timezone.utc
FIELDS = ("open_time", "close_time", "open", "high", "low", "close", "volume")
WINDOW_4H, WINDOW_1D = 400, 500


def save(path: Path, bars: list[ds.Bar]) -> None:
    with path.open("w", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(FIELDS)
        for b in bars:
            out.writerow([b.open_time.isoformat(), b.close_time.isoformat(),
                          b.open, b.high, b.low, b.close, b.volume])


def load(path: Path) -> list[ds.Bar]:
    with path.open(newline="") as handle:
        return [ds.Bar(datetime.fromisoformat(r["open_time"]),
                       datetime.fromisoformat(r["close_time"]),
                       *(float(r[k]) for k in FIELDS[2:]))
                for r in csv.DictReader(handle)]


# --- download --------------------------------------------------------------
def _binance(session, symbol: str, interval: str, start: datetime) -> list[ds.Bar]:
    out, cursor, now = [], int(start.timestamp() * 1000), datetime.now(UTC)
    while True:
        rows = ds.get_json(session, f"{config.BINANCE_BASE_URL}/api/v3/klines",
                           params={"symbol": symbol, "interval": interval,
                                   "startTime": cursor, "limit": 1000})
        for r in rows:
            closed = datetime.fromtimestamp((r[6] + 1) / 1000, UTC)
            if closed <= now:
                out.append(ds.Bar(datetime.fromtimestamp(r[0] / 1000, UTC), closed,
                                  *(float(x) for x in r[1:6])))
        if len(rows) < 1000:
            return out
        cursor = rows[-1][6] + 1


def _twelve(session, key: str, symbol: str, interval: str, start: datetime) -> list[dict]:
    rows: dict[str, dict] = {}
    end = None
    while True:
        params = {"symbol": symbol, "interval": interval, "outputsize": 5000,
                  "timezone": "UTC", "order": "ASC"}
        if end:
            params["end_date"] = end
        page = ds.get_json(session, f"{config.TWELVEDATA_BASE_URL}/time_series",
                           params=params,
                           headers={"Authorization": f"apikey {key}"}).get("values", [])
        time.sleep(8)          # stay under 8 credits/min next to the live bot
        added = [r for r in page if r["datetime"] not in rows]
        rows.update((r["datetime"], r) for r in added)
        if not added or datetime.fromisoformat(page[0]["datetime"]).replace(
                tzinfo=UTC) <= start:
            return [rows[k] for k in sorted(rows)]
        end = page[0]["datetime"]


def download(folder: Path, days: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    settings, session = config.load_settings(), requests.Session()
    now = datetime.now(UTC)
    start = now - timedelta(days=days)
    warmup = start - timedelta(days=320)     # daily EMA200
    for key, spec in config.ASSETS.items():
        if spec.provider == "binance":
            four = _binance(session, spec.data_symbol, "4h", start)
            daily = _binance(session, spec.data_symbol, "1d", warmup)
        else:
            api = settings.twelvedata_api_key
            half = []
            for r in _twelve(session, api, spec.data_symbol, "30min", start):
                opened = datetime.fromisoformat(r["datetime"]).replace(tzinfo=UTC)
                if opened >= start:
                    half.append(ds._parse_row(r, opened, opened + ds.M30))
            four = ds.resample_4h(key, half, now)
            daily = []
            for r in _twelve(session, api, spec.data_symbol, "1day", warmup):
                day = datetime.fromisoformat(r["datetime"][:10]).replace(tzinfo=UTC)
                closes = day + timedelta(days=1)   # conservative: next midnight
                if closes <= now and day.weekday() < 5:
                    daily.append(ds._parse_row(r, day, closes))
        save(folder / f"{key}_4h.csv", four)
        save(folder / f"{key}_1d.csv", daily)
        print(f"{key}: {len(four)} 4h bars, {len(daily)} daily bars")


# --- simulation ------------------------------------------------------------
@dataclass
class Trade:
    asset: str
    side: str
    opened: datetime
    closed: datetime
    net: float
    r: float
    reason: str


class Simulator:
    def __init__(self, bars_4h: dict, bars_1d: dict):
        self.h4, self.d1 = bars_4h, bars_1d
        self.d1_close = {a: [b.close_time for b in v] for a, v in bars_1d.items()}
        self.cash = self.peak = config.STARTING_EQUITY_USD
        self.positions: dict[str, risk.Position] = {}
        self.orders: dict[str, tuple] = {}
        self.marks: dict[str, float] = {}
        self.cones: dict[str, tuple] = {}
        self.cooldown: dict[str, datetime] = {}
        self.trades: list[Trade] = []
        self.curve: list[tuple[datetime, float]] = []
        self.refs: dict[str, tuple] = {}
        self.halted: dict[str, object] = {}
        self.drawdown_at: datetime | None = None

    def equity(self) -> float:
        return self.cash + sum(
            risk.unrealised_usd(p, self.marks.get(a, p.entry_price))
            for a, p in self.positions.items())

    def close(self, asset: str, price: float, when: datetime, reason: str) -> None:
        p = self.positions.pop(asset)
        net = (p.direction * (price - p.entry_price) * p.qty - p.entry_cost_usd
               - config.ASSETS[asset].cost_per_side_usd(p.qty * price, price))
        self.cash += net
        self.trades.append(Trade(asset, p.side, p.opened_at, when, net,
                                 net / p.risk_usd if p.risk_usd else 0.0, reason))
        if reason == "STOP" and p.direction * (price - p.entry_price) <= 0:
            self.cooldown[asset] = when + timedelta(hours=config.COOLDOWN_HOURS)

    def fill(self, asset: str, bar: ds.Bar) -> None:
        order = self.orders.pop(asset, None)
        if not order:
            return
        if order[0] == "EXIT":
            if asset in self.positions:
                self.close(asset, bar.open, bar.open_time, order[1])
            return
        _, direction, stop_gap, target_gap = order
        price = bar.open
        stop, target = price - direction * stop_gap, price + direction * target_gap
        sizing = risk.position_size(asset, price, stop, self.equity(),
                                    sum(p.size_usd for p in self.positions.values()))
        if sizing.veto_codes or len(self.positions) >= config.MAX_OPEN_POSITIONS:
            return
        self.positions[asset] = risk.Position(
            len(self.trades) + 1, asset, "LONG" if direction > 0 else "SHORT",
            bar.open_time, price, sizing.size_usd / price, sizing.size_usd,
            sizing.risk_usd, stop, stop, target,
            config.ASSETS[asset].cost_per_side_usd(sizing.size_usd, price))

    def resting(self, asset: str, bar: ds.Bar) -> None:
        p = self.positions.get(asset)
        if not p:
            return
        d = p.direction
        adverse, favourable = (bar.low, bar.high) if d > 0 else (bar.high, bar.low)
        if d * (bar.open - p.stop_loss) <= 0:
            self.close(asset, bar.open, bar.open_time, "STOP")
        elif d * (adverse - p.stop_loss) <= 0:
            self.close(asset, p.stop_loss, bar.close_time, "STOP")
        elif d * (favourable - p.take_profit) >= 0:
            self.close(asset, p.take_profit, bar.close_time, "TARGET")

    def halts(self, t: datetime) -> set[str]:
        equity = self.equity()
        self.peak = max(self.peak, equity)
        day = t.date()
        for code, period, limit, until in (
                ("DAILY_HALT", day, config.DAILY_LOSS_HALT_PCT,
                 day + timedelta(1)),
                ("WEEKLY_HALT", day - timedelta(day.weekday()),
                 config.WEEKLY_LOSS_HALT_PCT, day + timedelta(7 - day.weekday()))):
            last = self.curve[-1][1] if self.curve else config.STARTING_EQUITY_USD
            if self.refs.get(code, (None,))[0] != period:
                self.refs[code] = (period, last)
            if equity <= self.refs[code][1] * (1 - limit / 100):
                self.halted[code] = until
        if equity <= self.peak * (1 - config.DRAWDOWN_HALT_PCT / 100):
            self.drawdown_at = self.drawdown_at or t
        self.curve.append((t, equity))
        active = {c for c, until in self.halted.items() if day < until}
        return active | ({"DRAWDOWN_HALT"} if self.drawdown_at else set())

    def snapshot(self, asset: str, i: int, t: datetime) -> ds.Snapshot | None:
        four = self.h4[asset][max(0, i + 1 - WINDOW_4H):i + 1]
        n = bisect_right(self.d1_close[asset], t)        # closed by t only
        daily = self.d1[asset][max(0, n - WINDOW_1D):n]
        if len(four) < ds.MIN_4H_BARS or len(daily) < ds.MIN_DAILY_BARS:
            return None
        snap = ds.Snapshot(asset, "backtest", True, four[-1].close, t, 0, four, daily)
        move = abs(four[-1].close / four[-2].close - 1) * 100
        if move > config.ASSETS[asset].max_bar_move_pct:
            snap.veto("ABNORMAL_RANGE")
        return snap

    def cone(self, asset: str, snap: ds.Snapshot, t: datetime):
        made = self.cones.get(asset)
        if not made or t - made[0] >= timedelta(days=forecast.HORIZON_DAYS):
            bounds = forecast.cone([b.close for b in snap.bars_1d], asset)
            made = (t, scoring.Forecast(*bounds, forecast.CONFIDENCE) if bounds else None)
            self.cones[asset] = made
        return made[1]

    def run(self) -> None:
        events: dict[datetime, list] = {}
        for asset, bars in self.h4.items():
            for i, bar in enumerate(bars):
                events.setdefault(bar.close_time, []).append((asset, i))
        for t in sorted(events):
            snaps = {}
            for asset, i in events[t]:
                bar = self.h4[asset][i]
                self.fill(asset, bar)
                self.resting(asset, bar)
                self.marks[asset] = bar.close
                snap = self.snapshot(asset, i, t)
                if snap:
                    snaps[asset] = snap
            halts = self.halts(t)
            if not snaps:
                continue
            # Unfilled entries hold their slot and exposure.
            pending = [risk.Position(0, a, "LONG", t, 1, 1, 1000, 10, 1, 1, 1, 0)
                       for a, o in self.orders.items() if o[0] == "ENTRY"]
            state = risk.PortfolioState(
                self.equity(), [*self.positions.values(), *pending], halts,
                {a for a, until in self.cooldown.items() if t < until})
            news = NewsBatch(True)
            sentiments = {a: net_sentiment(s, news, t) for a, s in snaps.items()}
            cones = {a: self.cone(a, s, t) for a, s in snaps.items()}
            for o in strategy.evaluate_cycle(snaps, news, sentiments, cones, state, t):
                d = o.decision
                asset = d.asset.value
                if d.is_entry:
                    self.orders[asset] = (
                        "ENTRY", 1 if d.side.value == "LONG" else -1,
                        abs(d.entry_price - d.stop_loss),
                        abs(d.take_profit - d.entry_price))
                elif o.exit_price is not None:
                    self.orders[asset] = ("EXIT", o.exit_reason)
                elif o.new_stop is not None:
                    self.positions[asset] = replace(self.positions[asset],
                                                    stop_loss=o.new_stop)
        for asset in list(self.positions):
            last = self.h4[asset][-1]
            self.close(asset, last.close, last.close_time, "END")


def metrics(trades: list[Trade]) -> dict:
    wins = sum(t.net for t in trades if t.net > 0)
    losses = -sum(t.net for t in trades if t.net < 0)
    n = len(trades)
    return {"trades": n, "net_usd": round(sum(t.net for t in trades), 2),
            "win_rate": round(sum(t.net > 0 for t in trades) / n, 3) if n else None,
            "profit_factor": round(wins / losses, 2) if losses else None,
            "avg_r": round(sum(t.r for t in trades) / n, 3) if n else None}


def report(sim: Simulator, folds: int) -> dict:
    peak, worst = config.STARTING_EQUITY_USD, 0.0
    for _, value in sim.curve:
        peak = max(peak, value)
        worst = max(worst, 1 - value / peak)
    out = {"pooled": metrics(sim.trades), "max_drawdown_pct": round(worst * 100, 2),
           "final_equity": round(sim.equity(), 2),
           "drawdown_halt_at": sim.drawdown_at.isoformat() if sim.drawdown_at else None,
           "by_asset": {a: metrics([t for t in sim.trades if t.asset == a])
                        for a in config.ASSETS}}
    if sim.curve:
        start, span = sim.curve[0][0], (sim.curve[-1][0] - sim.curve[0][0]) / folds
        out["by_fold"] = [
            {"from": (start + span * i).date().isoformat(),
             **metrics([t for t in sim.trades if span and
                        min(int((t.opened - start) / span), folds - 1) == i])}
            for i in range(folds)]
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data/history"))
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--days", type=int, default=540)
    parser.add_argument("--folds", type=int, default=4)
    args = parser.parse_args()
    if args.download:
        download(args.data, args.days)
    found = [a for a in config.ASSETS if (args.data / f"{a}_4h.csv").exists()]
    if not found:
        parser.error("no history found; run with --download")
    sim = Simulator({a: load(args.data / f"{a}_4h.csv") for a in found},
                    {a: load(args.data / f"{a}_1d.csv") for a in found})
    sim.run()
    print(json.dumps(report(sim, args.folds), indent=2))


if __name__ == "__main__":
    main()
