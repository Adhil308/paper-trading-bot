"""Offline tests: free news provider, gate codes, shadow near-misses,
exploration floor, migration 2 and the briefing activity section."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from zbot import briefing, config, cycle, db, risk, strategy
from zbot.data_sources import Bar, Snapshot
from zbot.news_provider import (RssHeadlineProvider, classify, parse_gdelt,
                                parse_rss)
from zbot.sentiment import Headline, LLMScorer, NetSentiment, NewsBatch

NOW = datetime(2026, 12, 26, 16, 5, tzinfo=timezone.utc)
H4 = timedelta(hours=4)

RSS = """<?xml version="1.0"?>
<rss version="2.0"><channel>
<item><title>Bitcoin rallies as spot ETF inflows jump</title>
<pubDate>Sat, 26 Dec 2026 15:00:00 GMT</pubDate></item>
<item><title>Gold steadies ahead of Federal Reserve decision</title>
<pubDate>Sat, 26 Dec 2026 14:00:00 GMT</pubDate></item>
<item><title>Local bakery wins award</title>
<pubDate>Sat, 26 Dec 2026 13:00:00 GMT</pubDate></item>
<item><title>Euro slips as ECB officials push back</title></item>
</channel></rss>"""


class FakeResponse:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


class FakeSession:
    def __init__(self, pages):
        self.pages = pages

    def get(self, url, timeout=None, headers=None):
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return FakeResponse(page)


def bars(count, step, drift, last=None):
    out, price = [], 100.0
    for i in range(count):
        close = price + drift + (0.5 if i % 2 else -0.4)
        if i == count - 1 and last:
            close = price + last
        start = NOW - step * (count - i) - timedelta(minutes=5)
        out.append(Bar(start, start + step, price, max(price, close) + 0.3,
                       min(price, close) - 0.3, close,
                       300 if i == count - 1 else 100))
        price = close
    return out


def snapshot(asset):
    four_hour = bars(120, H4, 0.05, last=1.2)
    return Snapshot(asset, "fake", True, four_hour[-1].close, NOW, 0,
                    four_hour, bars(250, timedelta(days=1), 0.2))


def run(snaps, activity=None, news=NewsBatch(True), sentiment=0.6):
    sent = {a: NetSentiment(sentiment, "test", news.known) for a in snaps}
    out = strategy.evaluate_cycle(snaps, news, sent, {},
                                  risk.PortfolioState(10_000), NOW, activity)
    return {o.decision.asset.value: o for o in out}


class NewsProvider(unittest.TestCase):
    def test_classify_assets_and_market(self):
        self.assertEqual(classify("Bitcoin ETF inflows surge"), ["BTC"])
        self.assertEqual(classify("Gold price hits record"), ["GLD"])
        self.assertEqual(classify("Euro falls after ECB remarks"), ["EURUSD"])
        self.assertEqual(classify("S&P 500 closes higher"), ["SPY"])
        self.assertEqual(classify("Inflation cools, Fed seen cutting"),
                         ["MARKET"])
        self.assertEqual(classify("Bakery wins award"), [])
        self.assertEqual(classify("Bakery wins award", hint="BTC"), ["BTC"])

    def test_parse_rss_drops_undated_and_unclassified(self):
        items = parse_rss(RSS, "test")
        self.assertEqual([i.asset for i in items], ["BTC", "GLD"])
        self.assertTrue(all(i.published_at.tzinfo for i in items))

    def test_parse_rss_rejects_dtd(self):
        with self.assertRaises(ValueError):
            parse_rss('<!DOCTYPE rss [<!ENTITY x "y">]><rss/>', "test")

    def test_parse_gdelt(self):
        text = ('{"articles":[{"title":"Bitcoin miners expand",'
                '"seendate":"20261226T150000Z"},'
                '{"title":"No date here"}]}')
        items = parse_gdelt(text)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].asset, "BTC")

    def test_fetch_isolates_dead_feeds_and_filters_age(self):
        feeds = (("good", "https://x.test/rss", ""),
                 ("dead", "https://x.test/dead", ""))
        session = FakeSession({"https://x.test/rss": RSS,
                               "https://x.test/dead": OSError("down")})
        provider = RssHeadlineProvider(session=session, feeds=feeds,
                                       gdelt=False)
        items = provider.fetch(NOW - timedelta(hours=48))
        self.assertEqual({i.asset for i in items}, {"BTC", "GLD"})
        self.assertEqual(provider.last_errors, ["dead: OSError"])
        # Age filter: nothing is fresh enough for a 30-minute window.
        self.assertEqual(provider.fetch(NOW - timedelta(minutes=30)), [])


class Activity(unittest.TestCase):
    def setUp(self):
        self.snaps = {"SPY": snapshot("SPY")}

    def test_gate_codes_and_shadow_on_near_miss(self):
        # Raise the score bar so the only failed gate is the score.
        with mock.patch.object(config, "MIN_OPPORTUNITY_SCORE", 99):
            outcome = run(self.snaps)["SPY"]
        self.assertEqual(outcome.decision.action.value, "HOLD")
        self.assertEqual(outcome.gate_codes, ("SCORE_BELOW_THRESHOLD",))
        self.assertIn("[SCORE_BELOW_THRESHOLD]", outcome.decision.reason)
        self.assertTrue(outcome.near_miss and outcome.shadow)

    def test_exploration_after_idle_quarter_size(self):
        activity = strategy.ActivityState(idle_hours=100, explored_today=0)
        with mock.patch.object(config, "MIN_OPPORTUNITY_SCORE", 99):
            outcome = run(self.snaps, activity)["SPY"]
        d = outcome.decision
        self.assertTrue(d.is_entry)
        self.assertTrue(d.reason.startswith("EXPLORE"))
        self.assertFalse(outcome.shadow)
        # Quarter of the normal risk budget, still inside every cap.
        self.assertLessEqual(d.risk_usd,
                             10_000 * config.RISK_PER_TRADE_PCT / 100 / 4 + 0.01)
        self.assertLessEqual(d.size_pct, config.MAX_SIZE_PCT)

    def test_exploration_disarmed_cases(self):
        cases = (
            strategy.ActivityState(idle_hours=10, explored_today=0),
            strategy.ActivityState(idle_hours=100, explored_today=1),
        )
        for activity in cases:
            with mock.patch.object(config, "MIN_OPPORTUNITY_SCORE", 99):
                outcome = run(self.snaps, activity)["SPY"]
            self.assertEqual(outcome.decision.action.value, "HOLD")
        # News unknown: exploration never trades blind.
        activity = strategy.ActivityState(idle_hours=100, explored_today=0)
        with mock.patch.object(config, "MIN_OPPORTUNITY_SCORE", 99):
            outcome = run(self.snaps, activity, news=NewsBatch(False))["SPY"]
        self.assertFalse(outcome.decision.is_entry)

    def test_exploration_never_waives_sentiment_gate(self):
        activity = strategy.ActivityState(idle_hours=100, explored_today=0)
        outcome = run(self.snaps, activity, sentiment=-0.9)["SPY"]
        self.assertFalse(outcome.decision.is_entry)
        self.assertIn("SENTIMENT_GATE", outcome.gate_codes)

    def test_tiered_size_labels(self):
        outcome = run(self.snaps)["SPY"]
        self.assertTrue(outcome.decision.is_entry)
        self.assertRegex(outcome.decision.reason, r"\((full|half) size\)")


class ShadowPersistence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "zbot.db")
        db.migrate(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_migration_2_idempotent(self):
        self.assertEqual(db.migrate(self.path), 2)
        conn = db.connect(self.path, readonly=True)
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            conn.close()
        self.assertIn("shadow_trades", tables)

    def test_shadow_record_and_resolve(self):
        snaps = {"SPY": snapshot("SPY")}
        with mock.patch.object(config, "MIN_OPPORTUNITY_SCORE", 99):
            outcome = run(snaps)["SPY"]
        with db.writer(self.path) as conn:
            cycle._record_shadows(conn, [outcome], NOW)
            cycle._record_shadows(conn, [outcome], NOW)  # no duplicate
            rows = conn.execute("SELECT * FROM shadow_trades").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "OPEN")
            # Price reaches the target: closes at +1.5R (3 ATR / 2 ATR).
            snap = snaps["SPY"]
            snap.price = rows[0]["take_profit"] + 0.01
            cycle._update_shadows(conn, snaps, NOW + H4)
            row = conn.execute("SELECT * FROM shadow_trades").fetchone()
        self.assertEqual((row["status"], row["exit_reason"]),
                         ("CLOSED", "TARGET"))
        self.assertAlmostEqual(row["r_multiple"], 1.5, places=2)

    def test_activity_idle_and_explored_count(self):
        with db.writer(self.path) as conn:
            conn.execute(
                "INSERT INTO cycles (cycle_id, started_at, status) "
                "VALUES ('c1', ?, 'OK')",
                ((NOW - timedelta(hours=100)).strftime(risk.FMT),))
            activity = cycle._activity(conn, NOW)
        self.assertAlmostEqual(activity.idle_hours, 100, places=1)
        self.assertEqual(activity.explored_today, 0)

    def test_briefing_activity_section(self):
        with db.writer(self.path) as conn:
            conn.execute(
                "INSERT INTO cycles (cycle_id, started_at, status) "
                "VALUES ('c1', ?, 'OK')", (NOW.strftime(risk.FMT),))
            conn.execute(
                "INSERT INTO decisions (cycle_id, asset, action, side, reason,"
                " entry_price, stop_loss, take_profit, size_pct, size_usd,"
                " risk_usd, confidence, net_sentiment, sentiment_explanation,"
                " data_timestamp, data_source, data_age_s, next_trigger,"
                " veto_codes, levels_are_hypothetical, is_test_trade,"
                " created_at) VALUES ('c1', 'SPY', 'HOLD', 'NONE',"
                " 'No LONG entry [NO_TRIGGER,SCORE_BELOW_THRESHOLD]: x',"
                " 100, 98, 103, 0, 0, 0, 50, 0.1, 'news UNKNOWN',"
                " '2026-12-26T16:00:00Z', 'fake', 0, 'next', '[]', 1, 0, ?)",
                (NOW.strftime(risk.FMT),))
            lines = briefing.compose(conn, NOW, NOW - timedelta(hours=24),
                                     None)
        text = "\n".join(lines)
        self.assertIn("Activity (last 24h):", text)
        self.assertIn("NO_TRIGGER x1", text)
        self.assertIn("News: unknown in 1/1 checks", text)
        self.assertIn("Shadow near-misses: 0 open, 0 closed", text)


class ScorerIntegration(unittest.TestCase):
    """Headlines -> one batched LLM call -> news_known, all offline."""

    def test_provider_headlines_reach_scorer(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / "zbot.db")
        db.migrate(path)
        settings = config.Settings("paper", path, "Asia/Dubai",
                                   "", "", "", "test-groq-key", "")

        class LlmSession:
            def post(self, url, json=None, timeout=None, headers=None):
                import json as _json
                items = _json.loads(json["messages"][1]["content"])
                reply = {"items": [{"id": i["id"], "sentiment": 0.5,
                                    "relevance": 0.9, "type": "market-wide"}
                                   for i in items],
                         "event_risk": "none", "event_risk_reason": ""}

                class Resp:
                    def raise_for_status(self):
                        pass

                    def json(self):
                        return {"choices": [{"message": {
                            "content": _json.dumps(reply)}}]}
                return Resp()

        class Provider:
            def fetch(self, since):
                return [Headline("BTC", "Bitcoin ETF inflows surge",
                                 NOW - timedelta(hours=1), "test"),
                        Headline("MARKET", "Inflation cools", NOW, "test")]

        batch = LLMScorer(settings, session=LlmSession()).score(Provider(), NOW)
        self.assertTrue(batch.known)
        self.assertEqual(len(batch.items), 2)
        self.assertEqual(batch.event_risk, "none")


if __name__ == "__main__":
    unittest.main()
