"""Deterministic entries and exits. The LLM only feeds sentiment and event risk;
it never closes a trade. Pure functions: the caller persists the outcomes."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Mapping

from . import calendars, config, indicators, risk, scoring
from .data_sources import Snapshot
from .models import Decision
from .sentiment import NetSentiment, NewsBatch

ATR_BANDS = {"BTC": (0.4, 6.0), "GLD": (0.15, 2.0),
             "SPY": (0.15, 2.0), "EURUSD": (0.05, 0.8)}       # 4h ATR %
MIN_BREAKOUT_REL_VOLUME = 1.2
PULLBACK_RSI = {1: 45.0, -1: 55.0}
DATA_CODES = ("STALE_DATA", "MISSING_FIELD", "ABNORMAL_RANGE")


@dataclass(frozen=True)
class ActivityState:
    """How long since the last entry, and today's exploration count.
    Supplied by the caller from the DB; defaults keep exploration disarmed."""
    idle_hours: float = 0.0
    explored_today: int = 0


@dataclass(frozen=True)
class Outcome:
    decision: Decision
    score: float = 0.0
    rank: int = 0
    position_id: int | None = None
    new_stop: float | None = None      # persist on the position
    exit_price: float | None = None    # set only when closing
    exit_reason: str = ""              # STOP|TARGET|EMA50|TIME
    stopped_out: bool = False          # caller: risk.record_stop_out
    gate_codes: tuple[str, ...] = ()   # failed entry gates, machine-readable
    near_miss: bool = False
    shadow: bool = False               # caller: record a shadow trade


# Failed-gate labels (human, in the reason text) paired with stable codes
# (machine, for briefing counts). Order is the gate order in _candidate.
GATE_CODES = ("REGIME", "EMA_TREND", "NO_TRIGGER", "ATR_BAND",
              "SENTIMENT_GATE", "SCORE_BELOW_THRESHOLD")
# Exploration may waive only these two gates; regime, trend, ATR and
# sentiment must still pass, so it can never trade against the daily trend
# or into hostile news.
EXPLORE_WAIVABLE = frozenset({"NO_TRIGGER", "SCORE_BELOW_THRESHOLD"})


@dataclass(frozen=True)
class _Candidate:
    asset: str
    direction: int
    features: scoring.Features
    score: float
    trigger: str                       # "" = no signal
    missing: tuple[str, ...]           # failed gates, human labels
    missing_codes: tuple[str, ...] = ()  # failed gates, GATE_CODES values


def _decision(snap: Snapshot, sent: NetSentiment, action: str, reason: str,
              **values) -> Decision:
    closed = action == "MARKET_CLOSED"
    stamp = snap.sample_time if not closed else None
    base = dict(
        asset=snap.asset, action=action, side="NONE", reason=reason[:140],
        entry_price=0.0, stop_loss=0.0, take_profit=0.0, size_pct=0.0,
        size_usd=0.0, risk_usd=0.0, confidence=0.0, net_sentiment=sent.value,
        sentiment_explanation=sent.explanation,
        data_timestamp=stamp.isoformat() if stamp else "",
        data_source=snap.source, data_age_s=0 if closed else snap.age_s or 0,
        next_trigger="", veto_codes=[], levels_are_hypothetical=False,
        is_test_trade=False)
    base.update(values)
    return Decision(**base)


def _levels(price: float, atr: float, direction: int) -> tuple[float, float]:
    return (price - direction * config.ATR_STOP_MULT * atr,
            price + direction * config.ATR_TARGET_MULT * atr)


def _trigger(asset: str, f: scoring.Features, direction: int) -> str:
    low, high = scoring.RSI_LONG if direction > 0 else scoring.RSI_SHORT
    # ASSUMPTION: FX has no volume, so range expansion confirms its breakouts.
    confirmed = (f.range_expanding if asset == "EURUSD"
                 else (f.rel_volume or 0) >= MIN_BREAKOUT_REL_VOLUME)
    if scoring.breakout(f, direction) and low <= f.rsi <= high and confirmed:
        return "breakout"
    level = PULLBACK_RSI[direction]
    crossed = (direction * (f.rsi_prev - level) < 0
               and direction * (f.rsi - level) >= 0)
    if crossed and abs(f.close - f.ema20) <= f.atr14:
        return "pullback"
    return ""


def _candidate(asset: str, f: scoring.Features, sent: NetSentiment,
               forecast: scoring.Forecast | None, price: float,
               direction: int) -> _Candidate:
    score = scoring.opportunity_score(asset, f, sent.value, forecast, price,
                                      direction).value
    trigger = _trigger(asset, f, direction)
    low, high = ATR_BANDS[asset]
    gates = (
        (direction * (f.daily_close - f.daily_ema50) > 0, "daily regime"),
        (direction * (f.ema20 - f.ema50) > 0, "4h EMA20/50"),
        (bool(trigger), "breakout/pullback"),
        (low <= f.atr_pct <= high, "ATR band"),
        (direction * sent.value >= config.MIN_NET_SENTIMENT, "sentiment"),
        (score >= config.MIN_OPPORTUNITY_SCORE,
         f"score {score:.0f}<{config.MIN_OPPORTUNITY_SCORE}"),
    )
    missing = tuple(label for (ok, label) in gates if not ok)
    codes = tuple(code for (ok, _), code in zip(gates, GATE_CODES) if not ok)
    return _Candidate(asset, direction, f, score, trigger, missing, codes)


def _near_miss(c: _Candidate) -> bool:
    """Close enough to learn from (shadow only, never a real entry):
    decent score and at most SHADOW_MAX_GATES gates short. REGIME/ATR
    failures are shadow-tracked too since 2026-12-29 — otherwise a quiet
    week produces zero evidence about whether those gates are too strict.
    Exploration is separately restricted to waivable gates only."""
    return (c.score >= config.SHADOW_MIN_SCORE
            and len(c.missing) <= config.SHADOW_MAX_GATES)


def _manage(snap: Snapshot, pos: risk.Position, sent: NetSentiment,
            news: NewsBatch, now: datetime) -> Outcome:
    """Exits and stop moves for an open position."""
    side = pos.side
    held = dict(side=side, entry_price=pos.entry_price, stop_loss=pos.stop_loss,
                take_profit=pos.take_profit, size_usd=pos.size_usd,
                risk_usd=pos.risk_usd, is_test_trade=pos.is_test_trade)
    if snap.price is None or "STALE_DATA" in snap.veto_codes:
        codes = [c for c in snap.veto_codes if c in DATA_CODES] or ["STALE_DATA"]
        return Outcome(_decision(snap, sent, "VETO", "Exits not evaluated: no fresh data",
                                 veto_codes=codes, next_trigger="fresh data", **held),
                       position_id=pos.id)

    d, price = pos.direction, snap.price
    bar = snap.bars_4h[-1] if snap.bars_4h else None
    worst = best = price
    if bar and bar.open_time >= pos.opened_at:
        worst, best = (bar.low, bar.high) if d > 0 else (bar.high, bar.low)

    exit_price, why, text = None, "", ""
    closes = [b.close for b in snap.bars_4h]
    ema = indicators.ema(closes, config.EXIT_EMA_PERIOD)[-1] if closes else None
    if d * (price - pos.stop_loss) <= 0:
        exit_price, why, text = price, "STOP", "Stop hit"
    elif d * (worst - pos.initial_stop) <= 0:   # intrabar, between cycles
        exit_price, why, text = pos.initial_stop, "STOP", "Initial stop hit intrabar"
    elif d * (best - pos.take_profit) >= 0:
        exit_price, why, text = pos.take_profit, "TARGET", "Target reached"
    elif ema is not None and bar.close_time > pos.opened_at and d * (bar.close - ema) < 0:
        exit_price, why, text = price, "EMA50", "4h close beyond EMA50"
    elif now - pos.opened_at >= timedelta(days=config.MAX_HOLD_DAYS):
        exit_price, why, text = price, "TIME", f"{config.MAX_HOLD_DAYS}-day limit"

    if why:
        action = "SELL" if d > 0 else "BUY"
        return Outcome(
            _decision(snap, sent, action, f"Close {side}: {text}", **held),
            position_id=pos.id, exit_price=exit_price, exit_reason=why,
            stopped_out=why == "STOP" and d * (exit_price - pos.entry_price) <= 0)

    stop, note = pos.stop_loss, "Holding; exits not triggered"
    r = abs(pos.entry_price - pos.initial_stop)
    gain = d * (price - pos.entry_price)
    tighter = max if d > 0 else min
    if gain >= config.BREAKEVEN_AT_R * r:
        stop = tighter(stop, pos.entry_price)
    atr = indicators.atr([b.high for b in snap.bars_4h], [b.low for b in snap.bars_4h],
                         closes)[-1] if closes else None
    if atr and gain >= config.TRAIL_AFTER_R * r:
        stop = tighter(stop, price - d * config.TRAIL_ATR_MULT * atr)
    # Only when in profit: moving a losing trade's stop to entry would close it.
    if news.known and news.event_risk == "high" and gain > 0:
        stop = tighter(stop, pos.entry_price)
    if stop != pos.stop_loss:
        note = "Holding; stop tightened"
    held["stop_loss"] = stop
    return Outcome(
        _decision(snap, sent, "HOLD", note,
                  next_trigger=f"stop {stop:.5g} / target {pos.take_profit:.5g} / "
                               "4h close vs EMA50", **held),
        position_id=pos.id, new_stop=stop if stop != pos.stop_loss else None)


def evaluate_cycle(snapshots: Mapping[str, Snapshot], news: NewsBatch,
                   sentiments: Mapping[str, NetSentiment],
                   forecasts: Mapping[str, scoring.Forecast | None],
                   state: risk.PortfolioState, now: datetime,
                   activity: ActivityState | None = None) -> list[Outcome]:
    """Exactly one outcome per asset. Flat assets are ranked by score and the
    best passing ones take the free slots (2 open at most)."""
    held = {p.asset: p for p in state.positions}
    outcomes: list[Outcome] = []
    candidates: list[_Candidate] = []
    for asset, snap in snapshots.items():
        sent = sentiments[asset]
        if not snap.market_open and not snap.error and not snap.veto_codes:
            opens = calendars.status(asset, now).next_change
            pos = held.get(asset)
            outcomes.append(Outcome(_decision(
                snap, sent, "MARKET_CLOSED", "Market closed",
                side=pos.side if pos else "NONE",
                next_trigger=f"market opens {opens:%Y-%m-%d %H:%M} UTC"),
                position_id=pos.id if pos else None))
            continue
        if asset in held:
            outcomes.append(_manage(snap, held[asset], sent, news, now))
            continue
        codes = [c for c in snap.veto_codes if c in DATA_CODES]
        f = scoring.features(snap.bars_4h, snap.bars_1d)
        if f is None and "MISSING_FIELD" not in codes:
            codes.append("MISSING_FIELD")
        if snap.price is None and "STALE_DATA" not in codes:
            codes.append("STALE_DATA")
        if codes:
            outcomes.append(Outcome(_decision(
                snap, sent, "VETO", f"Data unusable: {', '.join(codes)}",
                veto_codes=codes, next_trigger="next cycle with valid data")))
            continue
        options = [_candidate(asset, f, sent, forecasts.get(asset), snap.price, d)
                   for d in ((1, -1) if config.ASSETS[asset].shortable else (1,))]
        candidates.append(min(options, key=lambda c: (len(c.missing), -c.score)))

    working = replace(state, positions=list(state.positions))
    activity = activity or ActivityState()
    explored = activity.explored_today
    for c in sorted(candidates, key=lambda c: -c.score):
        outcome = _enter(c, snapshots[c.asset], sentiments[c.asset], news,
                         working, now,
                         replace(activity, explored_today=explored))
        if outcome.decision.reason.startswith("EXPLORE"):
            explored += 1
        outcomes.append(outcome)

    # Rank all leaders by score (assets without a score rank last).
    ordered = sorted(outcomes, key=lambda o: -o.score)
    return [replace(o, rank=n) for n, o in enumerate(ordered, 1)]


def _scaled(sizing: risk.Sizing, equity: float, factor: float) -> risk.Sizing:
    """Tier/exploration size factor applied to the risk-based size."""
    if factor >= 1.0:
        return sizing
    import math
    size = math.floor(sizing.size_usd * factor)
    if size < risk.MIN_ORDER_USD:
        return risk.Sizing(veto_codes=("EXPOSURE_CAP",))
    return risk.Sizing(float(size),
                       math.floor(size / equity * 10_000) / 100,
                       math.floor(sizing.risk_usd * factor * 100) / 100)


def _enter(c: _Candidate, snap: Snapshot, sent: NetSentiment, news: NewsBatch,
           state: risk.PortfolioState, now: datetime,
           activity: ActivityState | None = None) -> Outcome:
    """Gate one flat asset. Accepted entries are added to `state` so that lower
    ranked candidates see the used slot and exposure."""
    activity = activity or ActivityState()
    price, side = snap.price, "LONG" if c.direction > 0 else "SHORT"
    stop, target = _levels(price, c.features.atr14, c.direction)
    conf = scoring.confidence(c.score, llm_invalid=not news.known)
    levels = dict(entry_price=price, stop_loss=stop, take_profit=target,
                  confidence=conf, levels_are_hypothetical=True)
    near = _near_miss(c)
    explore = bool(
        c.missing and near
        and set(c.missing_codes) <= EXPLORE_WAIVABLE
        and c.score >= config.EXPLORE_MIN_SCORE
        and activity.idle_hours >= config.EXPLORE_IDLE_HOURS
        and activity.explored_today < config.EXPLORE_MAX_PER_DAY
        # Clean read: no STRATEGY position open. The one legacy TEST
        # position no longer blocks exploration (caps still count it).
        and not any(not p.is_test_trade for p in state.positions)
        and news.known and news.event_risk != "high")
    if c.missing and not explore:
        codes = ",".join(c.missing_codes)
        return Outcome(_decision(
            snap, sent, "HOLD",
            f"No {side} entry [{codes}]: {', '.join(c.missing)}",
            next_trigger=f"next 4h close; need {', '.join(c.missing)}"[:200],
            **levels), score=c.score, gate_codes=c.missing_codes,
            near_miss=near, shadow=near)

    codes = risk.entry_vetoes(c.asset, state)
    if not news.known:
        codes.append("LLM_INVALID")
    elif news.event_risk == "high":
        codes.append("EVENT_RISK")
    sizing = risk.position_size(c.asset, price, stop, state.equity,
                                sum(p.size_usd for p in state.positions))
    if explore:
        factor, tier = config.EXPLORE_SIZE_FACTOR, "explore"
    elif c.score >= config.FULL_SIZE_SCORE:
        factor, tier = 1.0, "full"
    else:
        factor, tier = 0.5, "half"
    sizing = _scaled(sizing, state.equity, factor)
    # With all slots used, zero headroom is expected; report POSITION_CAP only.
    codes += [v for v in sizing.veto_codes
              if not (v == "EXPOSURE_CAP" and "POSITION_CAP" in codes)]
    if codes:
        # Shadow-track vetoed would-be entries too: caps/news blocks are
        # exactly the missed-opportunity evidence the briefing needs.
        return Outcome(_decision(
            snap, sent, "VETO", f"{side} {c.trigger} blocked: {', '.join(codes)}",
            veto_codes=codes, next_trigger="when blocking condition clears",
            **levels), score=c.score,
            gate_codes=c.missing_codes + tuple(codes),
            near_miss=near, shadow=near or not c.missing)

    levels["levels_are_hypothetical"] = False
    if explore:
        reason = (f"EXPLORE {side} score {c.score:.0f} "
                  f"(idle {activity.idle_hours:.0f}h, quarter size, "
                  f"waived {','.join(c.missing_codes)})")
    else:
        reason = f"{side} {c.trigger}, score {c.score:.0f} ({tier} size)"
    decision = _decision(
        snap, sent, "BUY" if c.direction > 0 else "SELL", reason, side=side,
        size_usd=sizing.size_usd, size_pct=sizing.size_pct,
        risk_usd=sizing.risk_usd,
        next_trigger="exit: stop, target, 4h EMA50 or 10 days", **levels)
    state.positions.append(risk.Position(
        0, c.asset, side, now, price, sizing.size_usd / price, sizing.size_usd,
        sizing.risk_usd, stop, stop, target, 0.0))
    return Outcome(decision, score=c.score, gate_codes=c.missing_codes,
                   near_miss=near)
