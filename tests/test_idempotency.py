"""Offline duplicate-cycle, crash, TEST trade, gap fill and alert safety."""
import itertools
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

from zbot import config, cycle, db, portfolio
from zbot.data_sources import Bar
from zbot.sentiment import NewsBatch

from test_strategy import ASSETS, NOW, snapshot


class Market:
    def __init__(self, fail=False):
        self.fail = fail
        self.snaps = {a: snapshot(a) for a in ASSETS}

    def fetch_all(self, now):
        if self.fail:
            raise RuntimeError("offline")
        return self.snaps


class Scorer:
    def score(self, provider, now):
        return NewsBatch(True)


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = config.Settings(
            "paper", f"{folder.name}/z.db", "Asia/Dubai", "", "", "", "", "")
        self.sent, ids = [], itertools.count(1)
        self.send = lambda text: self.sent.append(text) or next(ids)

    def run_once(self, now=NOW, market=None):
        return cycle.run_cycle(self.settings, now, market or Market(), Scorer(),
                               send=self.send)

    def count(self, table, where="1"):
        conn = db.connect(self.settings.db_path, readonly=True)
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]
        finally:
            conn.close()


class Idempotency(Base):
    def test_rerun_adds_nothing(self):
        self.assertTrue(self.run_once())
        first = (self.count("positions"), self.count("decisions"), len(self.sent))
        self.assertEqual(first, (2, 3, 2))
        self.assertTrue(self.run_once(NOW + timedelta(minutes=1)))
        self.assertEqual(
            (self.count("positions"), self.count("decisions"), len(self.sent)), first)

    def test_crash_before_commit_leaves_nothing_then_recovers(self):
        with mock.patch.object(db, "finish_cycle",
                               side_effect=[RuntimeError("killed"), None]):
            self.assertFalse(self.run_once())
        self.assertEqual((self.count("positions"), self.count("decisions")), (0, 0))
        self.assertTrue(self.run_once())
        self.assertEqual(self.count("positions"), 2)

    def test_no_new_test_trade_tagging(self):
        # Disabled 2026-12-29: qualifying entries count as strategy.
        self.assertFalse(portfolio.TEST_TRADE_ARMED)
        self.run_once()
        self.assertEqual(self.count("positions", "is_test_trade = 1"), 0)
        with db.writer(self.settings.db_path) as conn:
            conn.execute("UPDATE positions SET opened_at = '2026-12-01T00:00:00Z'")
        self.run_once(NOW + timedelta(minutes=30))     # 10-day exit closes both
        self.assertEqual(self.count("trades"), 2)
        self.assertEqual(self.count("ledger", "ledger = 'TEST'"), 0)
        self.assertEqual(self.count("ledger", "ledger = 'STRATEGY' AND kind = 'PNL'"), 2)
        self.assertEqual(self.count("strategy_trades"), 2)
        conn = db.connect(self.settings.db_path)
        self.addCleanup(conn.close)
        self.assertFalse(portfolio.test_armed(conn))
        summary = portfolio.pnl_summary(conn, {})
        self.assertLess(summary["total"], 0)           # costs only
        self.assertEqual(summary["test_total"], 0)
        self.assertEqual(summary["strategy_equivalent_total"],
                         summary["total"])

    def test_gap_through_stop_fills_at_session_open(self):
        self.run_once()
        with db.writer(self.settings.db_path) as conn:
            conn.execute("UPDATE positions SET opened_at = '2026-12-15T15:00:00Z'")
        market = Market()
        later = NOW + timedelta(days=1)
        opened = later.replace(hour=14, minute=30)     # NYSE open, December
        conn = db.connect(self.settings.db_path, readonly=True)
        asset, stop = conn.execute("SELECT asset, stop_loss FROM positions "
                                   "WHERE asset != 'BTC'").fetchone()
        conn.close()
        snap = market.snaps[asset]
        snap.bars_4h.append(Bar(opened, opened + timedelta(hours=4), stop - 3,
                                stop + 1, stop - 3, stop + 0.5, 100))
        self.run_once(later, market)
        self.assertEqual(self.count(
            "trades", f"asset = '{asset}' AND abs(exit_price - {stop - 3}) < 1e-9"), 1)


class Health(Base):
    def test_one_alert_per_failure_streak(self):
        for n in range(3):
            self.assertFalse(self.run_once(NOW + timedelta(minutes=30 * n),
                                           Market(fail=True)))
        self.assertEqual(sum("in a row" in text for text in self.sent), 1)


if __name__ == "__main__":
    unittest.main()
