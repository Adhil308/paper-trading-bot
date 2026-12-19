"""Leader scores for every incumbent and challenger, computed from fresh daily
bars. Read-only for bot state. Costs 6 Twelve Data credits.

  python scripts/refresh_scores.py [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from zbot import config, db, rotation  # noqa: E402
from zbot.data_sources import (Bar, BinanceClient, DbBudget,  # noqa: E402
                               TwelveDataClient)


def incumbents(settings: config.Settings, now: datetime) -> dict[str, list[Bar]]:
    session = requests.Session()
    twelve = TwelveDataClient(session, settings.twelvedata_api_key, DbBudget(
        settings.db_path, "twelvedata", config.TWELVEDATA_CREDITS_PER_DAY,
        config.TWELVEDATA_CREDITS_PER_MIN))
    out: dict[str, list[Bar]] = {}
    for key, spec in config.ASSETS.items():
        try:
            if spec.provider == "binance":
                out[key] = [b for b in BinanceClient(session).klines(
                    spec.data_symbol, "1d", 500) if b.close_time <= now]
                continue
            bars = []
            for row in twelve.series(spec.data_symbol, "1day", 400):
                day = datetime.fromisoformat(row["datetime"][:10]).replace(
                    tzinfo=timezone.utc)
                if day.date() < now.date() and day.weekday() < 5:
                    bars.append(Bar(
                        day, day + timedelta(days=1), float(row["open"]),
                        float(row["high"]), float(row["low"]), float(row["close"]),
                        float(row.get("volume") or 0)))
            out[key] = bars
        except Exception as exc:
            print(f"{key}: no data ({type(exc).__name__})", file=sys.stderr)
            out[key] = []
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as folder:
        # Scratch DB for the rate limiter only; real state is never touched.
        settings = replace(config.load_settings(), db_path=f"{folder}/budget.db")
        db.migrate(settings.db_path)
        bars = {**incumbents(settings, now),
                **rotation.fetch_challengers(settings, now)}
    scores = rotation.score_all(bars, now)
    if args.json:
        print(json.dumps({"as_of": now.isoformat(), "scores": scores}, indent=2))
    else:
        print(f"{'candidate':<10}{'slot':<8}{'score':>7}  status")
        for name, s in sorted(scores.items(), key=lambda kv: -kv[1]["score"]):
            status = ("FEED LOST" if s["lost"] else
                      "eligible" if s["eligible"] else "gated")
            print(f"{name:<10}{s['slot']:<8}{s['score']:>7.1f}  {status}")
    return 1 if all(s["lost"] for s in scores.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
