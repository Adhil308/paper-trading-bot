# Acceptance tests

Run from the repository root. All are paper only.

## A. Automated
`python -m pytest -q tests` — expect **20 passed**. Covers sizing from stop distance, caps, halts, cooldown, entry and exit gates, stale-data veto, duplicate and crashed cycles, TEST ledger, gap fill and failure alert.

## B. Offline spot checks

**B1 Market closed** — expect `MARKET_CLOSED False`:
```bash
python -c "from datetime import datetime,timezone as z; from zbot import calendars as c; t=datetime(2026,12,25,16,tzinfo=z.utc); print(c.status('SPY',t).state.value, c.is_open('SPY',t))"
```
Live: on a weekend, `/why` shows `MARKET_CLOSED` for SPY, GLD and EURUSD (after that weekend's first run), while BTC is still evaluated.

**B2 Stale data veto**
`python -m pytest -q tests -k stale` — passes. Live: any `STALE_DATA` decision has action `VETO` (or blocks exit evaluation on a held position) and never opens a trade.

**B3 Bad LLM JSON** — expect `False False False`:
```bash
python -c "from zbot.models import parse_llm_output as p; print(p('not json',['1']).known, p('{\"items\":[]}',['1']).known, p('{\"items\":[],\"event_risk\":\"none\",\"event_risk_reason\":\"\"}',['1']).known)"
```
Unknown news blocks entries (`LLM_INVALID`, covered in A) and never blocks exits. This cannot be seen live until a headline source is connected.

**B4 Duplicate-run safety**
`python -m pytest -q tests -k "rerun or crash"` — passes. Live: run the workflow twice within one half-hour; trade count and messages do not change.

## C. Briefing recount
Restore the database (README section 7), then:
```bash
python - <<'PY'
from datetime import datetime, timezone
from zbot import briefing, db, portfolio, risk
c = db.connect("data/zbot.db", readonly=True)
q = lambda s: c.execute(s).fetchone()[0]
cash = q("SELECT SUM(amount_usd) FROM ledger WHERE ledger='STRATEGY'")
open_pnl = sum(risk.unrealised_usd(p, briefing.marks(c).get(p.asset, p.entry_price))
               for p in risk.open_positions(c) if not p.is_test_trade)
trades = q("SELECT COALESCE(SUM(net_pnl_usd),0) FROM strategy_trades")
print("equity", round(cash + open_pnl, 2))
print("ledger matches trades:", abs(cash - 10000 - trades) < 0.01)
print("strategy P&L", round(portfolio.pnl_summary(c, briefing.marks(c))["total"], 2))
PY
```
Pass: the ledger matches the trades; equity minus 10,000 equals strategy P&L; and both match a `/report` sent from the same state (the run that answers `/report` reads prices from before its own cycle).

## D. 7-day soak criteria
All must hold:
1. At least 80% of the 336 half-hour slots have an `OK` cycle, and no unexplained gap exceeds 3 hours.
2. Zero duplicate positions, trades or Telegram messages.
3. 7 briefings, one per Dubai date.
4. Twelve Data use stays under 800 credits on every UTC day.
5. No position breaks the limits: 2 open, 1 per asset, 10% size, 20% exposure.
6. No entry was made from stale or missing data.
7. `/halt` and `/resume` took effect.
8. No secret appears in any log or commit.
9. Every state save succeeded and the database decrypts.

Queries for 1, 2, 4 and 6 (restored database):
```bash
python - <<'PY'
import sqlite3
c = sqlite3.connect("data/zbot.db")
for name, sql in {
  "cycles by status": "SELECT status, COUNT(*) FROM cycles WHERE started_at >= strftime('%Y-%m-%dT%H:%M:%SZ','now','-7 days') GROUP BY status",
  "duplicate open assets": "SELECT asset, COUNT(*) FROM positions WHERE status='OPEN' GROUP BY asset HAVING COUNT(*)>1",
  "unsent or unclear messages": "SELECT dedupe_key, status FROM sent_messages WHERE status!='SENT'",
  "credits per day": "SELECT substr(ts,1,10), SUM(credits) FROM api_usage WHERE provider='twelvedata' GROUP BY 1 ORDER BY 1 DESC LIMIT 7",
  "entries on old data": "SELECT d.id FROM positions p JOIN decisions d ON d.id=p.open_decision_id WHERE d.data_age_s > 4500",
}.items():
    print(name, c.execute(sql).fetchall())
PY
```
