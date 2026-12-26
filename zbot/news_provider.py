"""Free headline source for LLMScorer: public RSS feeds + GDELT (best effort).

No API keys. Every source is isolated: a dead feed is logged and skipped, and
fetch() never raises, so a news outage degrades to "news UNKNOWN" in the
scorer (entries blocked, exits unaffected) instead of killing the cycle.
Headlines are classified to BTC / GLD / EURUSD / SPY / MARKET by keyword;
unclassified headlines are dropped so the LLM batch stays relevant.
Adapted from Claude's pbot/news.py (2026-12-26), retargeted to zbot assets.
"""
from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Sequence
from urllib.parse import quote

import requests

from .sentiment import MARKET, Headline

log = logging.getLogger(__name__)
UTC = timezone.utc
TIMEOUT_S = 10
MAX_BYTES = 2_000_000
MAX_PER_ASSET = 12
MAX_MARKET = 8
USER_AGENT = "zbot-paper/1.0 (personal paper-trading bot; RSS reader)"

# (name, url, hint asset when no keyword matches, "" = drop unclassified)
FEEDS = (
    ("coindesk", "https://www.coindesk.com/arc/outboundfeeds/rss/", "BTC"),
    ("cointelegraph", "https://cointelegraph.com/rss", "BTC"),
    ("decrypt", "https://decrypt.co/feed", "BTC"),
    ("cnbc", "https://www.cnbc.com/id/100003114/device/rss/rss.html", ""),
    ("marketwatch",
     "https://feeds.content.dowjones.io/public/rss/mw_topstories", ""),
    ("fxstreet", "https://www.fxstreet.com/rss/news", ""),
)

KEYWORDS = {
    "BTC": ("bitcoin", "btc", "crypto", "cryptocurrency", "ethereum",
            "spot bitcoin etf", "digital asset"),
    "GLD": ("gold", "bullion", "precious metal", "gld"),
    "EURUSD": ("euro", "eur/usd", "eurusd", "ecb", "european central bank",
               "eurozone"),
    "SPY": ("s&p", "s&p 500", "sp500", "wall street", "dow jones", "nasdaq",
            "stock market", "equities", "spy"),
    MARKET: ("federal reserve", "the fed", "inflation", "cpi",
             "jobs report", "unemployment", "recession", "tariff",
             "treasury yield", "interest rate", "rate cut", "rate hike",
             "oil prices", "geopolitical"),
}
_PATTERNS = {
    asset: re.compile(r"\b(" + "|".join(map(re.escape, words)) + r")\b", re.I)
    for asset, words in KEYWORDS.items()
}

GDELT_URL = ("https://api.gdeltproject.org/api/v2/doc/doc?mode=artlist"
             "&format=json&timespan=48h&maxrecords=75&sort=datedesc&query="
             + quote('(bitcoin OR gold OR euro OR "stock market" OR '
                     'inflation OR "federal reserve") sourcelang:english'))


def _clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()[:200]


def classify(title: str, hint: str = "") -> list[str]:
    """Assets a headline applies to. Keyword hits win; hint is the fallback
    for single-topic feeds; macro-only headlines go to MARKET."""
    hits = [a for a in ("BTC", "GLD", "EURUSD", "SPY")
            if _PATTERNS[a].search(title)]
    if hits:
        return hits
    if _PATTERNS[MARKET].search(title):
        return [MARKET]
    return [hint] if hint else []


def parse_rss(xml_text: str, source: str, hint: str = "") -> list[Headline]:
    """RSS 2.0 <item> and Atom <entry>. Items without a usable date are
    dropped: freshness cannot be proved. DTDs are rejected outright."""
    if "<!DOCTYPE" in xml_text or "<!ENTITY" in xml_text:
        raise ValueError("DTD not accepted")
    root = ET.fromstring(xml_text.strip())
    out: list[Headline] = []
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] not in ("item", "entry"):
            continue
        fields = {child.tag.rsplit("}", 1)[-1]: child.text for child in node}
        title = _clean(fields.get("title"))
        when = None
        for key in ("pubDate", "published", "updated", "date"):
            raw = (fields.get(key) or "").strip()
            if not raw:
                continue
            try:
                when = parsedate_to_datetime(raw)
            except (TypeError, ValueError):
                try:
                    when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                except ValueError:
                    when = None
            if when is not None:
                break
        if not title or when is None:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        for asset in classify(title, hint):
            out.append(Headline(asset, title, when.astimezone(UTC), source))
    return out


def parse_gdelt(text: str) -> list[Headline]:
    out: list[Headline] = []
    for article in json.loads(text).get("articles", []):
        try:
            when = datetime.strptime(article["seendate"], "%Y%m%dT%H%M%SZ")
            title = _clean(article["title"])
        except (KeyError, ValueError, TypeError):
            continue
        if not title:
            continue
        for asset in classify(title):
            out.append(Headline(asset, title, when.replace(tzinfo=UTC),
                                "gdelt"))
    return out


class RssHeadlineProvider:
    """HeadlineProvider for sentiment.LLMScorer. `session` is injectable
    for tests; anything with .get(url, timeout=, headers=) -> response
    with .text and .raise_for_status() works."""

    def __init__(self, session=None, feeds=FEEDS, gdelt: bool = True):
        self.session = session or requests.Session()
        self.feeds = feeds
        self.gdelt = gdelt
        self.last_errors: list[str] = []   # diagnostics for logs/briefing

    def _get(self, url: str) -> str:
        response = self.session.get(
            url, timeout=TIMEOUT_S, headers={"User-Agent": USER_AGENT})
        response.raise_for_status()
        return response.text[:MAX_BYTES]

    def fetch(self, since: datetime) -> Sequence[Headline]:
        self.last_errors = []
        items: list[Headline] = []
        sources = [(name, url, hint, parse_rss) for name, url, hint in self.feeds]
        if self.gdelt:
            sources.append(("gdelt", GDELT_URL, "", parse_gdelt))
        for name, url, hint, parser in sources:
            try:
                text = self._get(url)
                items += (parser(text) if parser is parse_gdelt
                          else parser(text, name, hint))
            except Exception as exc:  # one dead feed must not sink the rest
                self.last_errors.append(f"{name}: {type(exc).__name__}")
                log.warning("news feed %s failed: %s", name, type(exc).__name__)
        fresh = [h for h in items if h.published_at >= since]
        fresh.sort(key=lambda h: h.published_at, reverse=True)
        capped: list[Headline] = []
        counts: dict[str, int] = {}
        for item in fresh:
            cap = MAX_MARKET if item.asset == MARKET else MAX_PER_ASSET
            if counts.get(item.asset, 0) >= cap:
                continue
            counts[item.asset] = counts.get(item.asset, 0) + 1
            capped.append(item)
        log.info("news: %d headlines (%s), errors: %s", len(capped),
                 ", ".join(f"{a}={n}" for a, n in sorted(counts.items())),
                 "; ".join(self.last_errors) or "none")
        return capped
