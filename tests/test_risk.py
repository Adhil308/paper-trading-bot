"""Offline. Run: python -m unittest discover -s tests"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from zbot import config, db, risk

NOW = datetime(2026, 12, 16, 16, 5, tzinfo=timezone.utc)


def position(asset="SPY", size=900.0, **over):
    values = dict(id=1, asset=asset, side="LONG", opened_at=NOW, entry_price=100.0,
                  qty=size / 100, size_usd=size, risk_usd=20.0, initial_stop=98.0,
                  stop_loss=98.0, take_profit=103.0, entry_cost_usd=0.3)
    values.update(over)
    return risk.Position(**values)


class Sizing(unittest.TestCase):
    def test_wide_stop_risks_one_percent_including_costs(self):
        s = risk.position_size("BTC", 100, 80, 10_000)
        self.assertLess(s.size_usd, 500)
        self.assertLessEqual(s.risk_usd, 100)
        self.assertGreater(s.risk_usd, 99)

    def test_tight_stop_is_capped_at_ten_percent(self):
        s = risk.position_size("SPY", 100, 99, 10_000)
        self.assertEqual((s.size_usd, s.size_pct), (1000, 10))

    def test_exposure_headroom(self):
        self.assertEqual(risk.position_size("SPY", 100, 99, 10_000, 1500).size_usd, 500)
        self.assertEqual(risk.position_size("SPY", 100, 99, 10_000, 2000).veto_codes,
                         ("EXPOSURE_CAP",))

    def test_bad_stop(self):
        self.assertEqual(risk.position_size("SPY", 100, 100, 10_000).veto_codes,
                         ("MISSING_FIELD",))

    def test_position_caps_and_cooldown(self):
        state = risk.PortfolioState(10_000, [position("SPY")], set(), {"BTC"})
        self.assertIn("POSITION_CAP", risk.entry_vetoes("SPY", state))
        self.assertEqual(risk.entry_vetoes("BTC", state), ["COOLDOWN"])
        state.positions.append(position("GLD", id=2))
        self.assertIn("POSITION_CAP", risk.entry_vetoes("EURUSD", state))


class Halts(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = f"{folder.name}/z.db"
        db.migrate(self.path)

    def refresh(self, when):
        with db.writer(self.path) as conn:
            return risk.refresh_state(conn, {}, when)

    def lose(self, amount, key="x"):
        with db.writer(self.path) as conn:
            conn.execute("INSERT INTO ledger (entry_key, ledger, ts, kind, amount_usd) "
                         "VALUES (?, 'STRATEGY', ?, 'PNL', ?)",
                         (key, NOW.strftime(risk.FMT), -amount))

    def test_daily_then_expiry(self):
        self.refresh(NOW)
        self.lose(250)
        self.assertEqual(self.refresh(NOW + timedelta(minutes=30)).halts, {"DAILY_HALT"})
        self.assertEqual(self.refresh(NOW + timedelta(days=1)).halts, set())

    def test_drawdown_needs_resume(self):
        self.refresh(NOW)
        self.lose(1100)
        halts = self.refresh(NOW + timedelta(minutes=30)).halts
        self.assertEqual(halts, {"DAILY_HALT", "WEEKLY_HALT", "DRAWDOWN_HALT"})
        later = NOW + timedelta(days=8)
        self.assertEqual(self.refresh(later).halts, {"DRAWDOWN_HALT"})
        with db.writer(self.path) as conn:
            self.assertTrue(risk.resume(conn, later))
        self.assertEqual(self.refresh(later + timedelta(minutes=30)).halts, set())

    def test_cooldown_lasts_24h(self):
        with db.writer(self.path) as conn:
            risk.record_stop_out(conn, "BTC", NOW)
        self.assertEqual(self.refresh(NOW + timedelta(hours=23)).cooldowns, {"BTC"})
        hours = config.COOLDOWN_HOURS + 1
        self.assertEqual(self.refresh(NOW + timedelta(hours=hours)).cooldowns, set())


if __name__ == "__main__":
    unittest.main()
