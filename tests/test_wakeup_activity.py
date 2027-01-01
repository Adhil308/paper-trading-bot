"""Offline tests for 2026-12-29 fixes: wake-up run-rate alert, exploration
not blocked by the legacy TEST position, broader shadow logging, score
storage (migration 3) and briefing runs/score/sentiment evidence."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from zbot import briefing, config, cycle, db, health, portfolio, risk, strategy
from zbot.sentiment import NetSentiment, NewsBatch

from test_news_activity import NOW, run, snapshot


class WakeupAlert(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "zbot.db")
        db.migrate(self.path)

    def _cycle(self, when, status="OK"):
        stamp = when.strftime(risk.FMT)
        with db.writer(self.path) as conn:
            conn.execute(
                "INSERT INTO cycles (cycle_id, started_at, finished_at, status)"
                " VALUES (?, ?, ?, ?)",
                (when.strftime("%Y-%m-%dT%H:%MZ"), stamp, stamp, status))

    def test_run_stats_counts_and_gap(self):
        self._cycle(NOW - timedelta(hours=30))
        self._cycle(NOW - timedelta(hours=10))
        self._cycle(NOW - timedelta(hours=1))
        conn = db.connect(self.path, readonly=True)
        try:
            stats = health.run_stats(conn, NOW)
        finally:
            conn.close()
        self.assertEqual(stats["ok"], 2)
        self.assertEqual(stats["largest_gap_min"], 9 * 60)

    def test_alert_below_12_runs_once_per_day(self):
        self._cycle(NOW - timedelta(hours=30))   # history > 24h
        self._cycle(NOW - timedelta(hours=2))
        sent = []
        send = lambda text: sent.append(text) or len(sent)
        health.check_run_rate(self.path, NOW, send)
        health.check_run_rate(self.path, NOW, send)   # deduped
        self.assertEqual(len(sent), 1)
        self.assertIn("only 1 successful cycles in 24h", sent[0])

    def test_no_alert_on_first_day_or_healthy_rate(self):
        self._cycle(NOW - timedelta(hours=2))    # bot younger than 24h
        sent = []
        health.check_run_rate(self.path, NOW,
                              lambda t: sent.append(t) or 1)
        self.assertEqual(sent, [])
        self._cycle(NOW - timedelta(hours=30))
        for n in range(12):
            self._cycle(NOW - timedelta(minutes=30 * n + 5))
        health.check_run_rate(self.path, NOW,
                              lambda t: sent.append(t) or 1)
        self.assertEqual(sent, [])


class ExploreWithTestOpen(unittest.TestCase):
    def test_exploration_not_blocked_by_test_position(self):
        snaps = {"SPY": snapshot("SPY")}
        sent = {"SPY": NetSentiment(0.6, "test", True)}
        test_pos = risk.Position(
            1, "EURUSD", "SHORT", NOW - timedelta(days=1), 1.0681, 936.0,
            1000.0, 40.0, 1.0728, 1.0728, 1.061, 0.5, True)
        state = risk.PortfolioState(10_000, [test_pos])
        activity = strategy.ActivityState(idle_hours=100, explored_today=0)
        with mock.patch.object(config, "MIN_OPPORTUNITY_SCORE", 99):
            out = strategy.evaluate_cycle(snaps, NewsBatch(True), sent, {},
                                          state, NOW, activity)
        self.assertTrue(out[0].decision.is_entry)
        self.assertTrue(out[0].decision.reason.startswith("EXPLORE"))
        self.assertFalse(out[0].decision.is_test_trade)

    def test_shadow_broader_regime_failure(self):
        # Hostile sentiment + raised score bar + no trigger would be 3
        # gates; at minimum a 2-gate miss incl. sentiment shadow-logs.
        outcome = run({"SPY": snapshot("SPY")}, sentiment=-0.9)["SPY"]
        self.assertFalse(outcome.decision.is_entry)
        if outcome.score >= config.SHADOW_MIN_SCORE:
            self.assertTrue(outcome.shadow)


class ScoreStorageAndBriefing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "zbot.db")

    def test_migration_3_adds_score_and_briefing_shows_evidence(self):
        self.assertEqual(db.migrate(self.path), 3)
        self.assertEqual(db.migrate(self.path), 3)   # idempotent
        stamp = NOW.strftime(risk.FMT)
        with db.writer(self.path) as conn:
            conn.execute(
                "INSERT INTO cycles (cycle_id, started_at, finished_at, status)"
                " VALUES ('c1', ?, ?, 'OK')", (stamp, stamp))
            conn.execute(
                "INSERT INTO decisions (cycle_id, asset, action, side, reason,"
                " entry_price, stop_loss, take_profit, size_pct, size_usd,"
                " risk_usd, confidence, net_sentiment, sentiment_explanation,"
                " data_timestamp, data_source, data_age_s, next_trigger,"
                " veto_codes, levels_are_hypothetical, is_test_trade, score,"
                " created_at) VALUES ('c1', 'BTC', 'HOLD', 'NONE',"
                " 'No LONG entry [REGIME]: daily regime', 100, 98, 103, 0, 0,"
                " 0, 50, -0.35, 'test', '2026-12-26T16:00:00Z', 'fake', 0,"
                " 'next', '[]', 1, 0, 60, ?)", (stamp,))
            lines = briefing.compose(conn, NOW, NOW - timedelta(hours=24),
                                     None)
        text = "\n".join(lines)
        self.assertIn("Runs (last 24h): 1 OK cycles", text)
        self.assertIn("WARNING: wake-ups dropped", text)
        self.assertIn("BTC (1 checks, score 60, sentiment -0.35)", text)
        self.assertIn("strategy-equivalent incl. TEST", text)
        # Missed-opportunity audit: closest approach + named shadows.
        self.assertIn("closest today: best score 60/65, "
                      "fewest gates failed 1 [REGIME]", text)

    def test_briefing_names_shadow_trades(self):
        db.migrate(self.path)
        stamp = NOW.strftime(risk.FMT)
        with db.writer(self.path) as conn:
            conn.execute(
                "INSERT INTO shadow_trades (asset, side, opened_at,"
                " entry_price, stop_loss, take_profit, score, gate_codes,"
                " status) VALUES ('EURUSD', 'SHORT', ?, 1.054, 1.058,"
                " 1.048, 58, 'NO_TRIGGER,SCORE_BELOW_THRESHOLD', 'OPEN')",
                (stamp,))
            conn.execute(
                "INSERT INTO shadow_trades (asset, side, opened_at,"
                " entry_price, stop_loss, take_profit, score, gate_codes,"
                " status, closed_at, exit_price, r_multiple) VALUES"
                " ('BTC', 'LONG', ?, 49000, 48000, 50500, 57, 'REGIME',"
                " 'CLOSED', ?, 48500, -0.5)", (stamp, stamp))
            lines = briefing.compose(conn, NOW, NOW - timedelta(hours=24),
                                     None)
        text = "\n".join(lines)
        self.assertIn("shadow open: SHORT EURUSD @ 1.054 score 58 "
                      "blocked [NO_TRIGGER,SCORE_BELOW_THRESHOLD]", text)
        self.assertIn("shadow closed 24h: LONG BTC -0.50R "
                      "blocked [REGIME]", text)


if __name__ == "__main__":
    unittest.main()
