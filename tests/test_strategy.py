"""Offline entry and exit gates on synthetic bars."""
import unittest
from datetime import datetime, timedelta, timezone

from zbot import risk, strategy
from zbot.data_sources import Bar, Snapshot
from zbot.sentiment import NetSentiment, NewsBatch

NOW = datetime(2026, 12, 16, 16, 5, tzinfo=timezone.utc)
ASSETS = ("BTC", "GLD", "SPY")
H4 = timedelta(hours=4)


def bars(count, step, drift, last=None):
    out, price = [], 100.0
    for i in range(count):
        close = price + drift + (0.5 if i % 2 else -0.4)
        if i == count - 1 and last:
            close = price + last
        start = NOW - step * (count - i) - timedelta(minutes=5)
        out.append(Bar(start, start + step, price, max(price, close) + 0.3,
                       min(price, close) - 0.3, close, 300 if i == count - 1 else 100))
        price = close
    return out


def snapshot(asset):
    four_hour = bars(120, H4, 0.05, last=1.2)
    return Snapshot(asset, "fake", True, four_hour[-1].close, NOW, 0, four_hour,
                    bars(250, timedelta(days=1), 0.2))


def run(snaps, state=None, news=NewsBatch(True), sentiment=0.6):
    sent = {a: NetSentiment(sentiment, "test", news.known) for a in snaps}
    out = strategy.evaluate_cycle(snaps, news, sent, {},
                                  state or risk.PortfolioState(10_000), NOW)
    return {o.decision.asset.value: o for o in out}


def entries(result):
    return [o for o in result.values() if o.decision.is_entry]


class Entries(unittest.TestCase):
    def setUp(self):
        self.snaps = {a: snapshot(a) for a in ASSETS}

    def test_two_best_enter_third_is_capped(self):
        result = run(self.snaps)
        self.assertEqual(len(entries(result)), 2)
        vetoed = [o for o in result.values() if o.decision.action.value == "VETO"]
        self.assertEqual([c.value for c in vetoed[0].decision.veto_codes],
                         ["POSITION_CAP"])

    def test_news_and_event_and_halt_block_entries(self):
        for kwargs in (dict(news=NewsBatch(False)),
                       dict(news=NewsBatch(True, event_risk="high")),
                       dict(state=risk.PortfolioState(10_000, [], {"DAILY_HALT"}))):
            self.assertEqual(entries(run(self.snaps, **kwargs)), [])

    def test_sentiment_gate_is_hold_with_hypothetical_levels(self):
        d = run(self.snaps, sentiment=-0.5)["SPY"].decision
        self.assertEqual(d.action.value, "HOLD")
        self.assertTrue(d.levels_are_hypothetical and d.next_trigger)

    def test_stale_data_vetoes(self):
        self.snaps["SPY"].veto("STALE_DATA")
        d = run(self.snaps)["SPY"].decision
        self.assertEqual(d.action.value, "VETO")


class Exits(unittest.TestCase):
    def setUp(self):
        self.snaps = {"SPY": snapshot("SPY")}
        self.price = self.snaps["SPY"].price

    def manage(self, news=NewsBatch(True), **over):
        p = self.price
        values = dict(id=1, asset="SPY", side="LONG",
                      opened_at=NOW - timedelta(hours=1), entry_price=p, qty=1,
                      size_usd=900, risk_usd=20, initial_stop=p - 2, stop_loss=p - 2,
                      take_profit=p + 3, entry_cost_usd=0.3)
        values.update(over)
        state = risk.PortfolioState(10_000, [risk.Position(**values)])
        return run(self.snaps, state, news)["SPY"]

    def test_stop_target_time(self):
        hit = self.manage(stop_loss=self.price + 0.1)
        self.assertEqual((hit.exit_reason, hit.stopped_out), ("STOP", True))
        self.assertEqual(self.manage(take_profit=self.price - 0.1).exit_reason, "TARGET")
        old = NOW - timedelta(days=11)
        self.assertEqual(self.manage(opened_at=old).exit_reason, "TIME")

    def test_breakeven_after_one_r(self):
        entry = self.price - 2.5
        o = self.manage(entry_price=entry, initial_stop=entry - 2, stop_loss=entry - 2)
        self.assertEqual(o.new_stop, entry)

    def test_event_risk_never_closes_a_loser(self):
        o = self.manage(NewsBatch(True, event_risk="high"), entry_price=self.price + 1,
                        initial_stop=self.price - 1, stop_loss=self.price - 1,
                        take_profit=self.price + 4)
        self.assertIsNone(o.exit_price)
        self.assertIsNone(o.new_stop)


if __name__ == "__main__":
    unittest.main()
