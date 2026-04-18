"""
Mila — News Filter
Keyword-based instrument relevance filter and headline deduplication.
"""

import hashlib
import logging

log = logging.getLogger(__name__)

INSTRUMENT_KEYWORDS: dict[str, list[str]] = {
    "MNQ": [
        "nasdaq", "nasdaq 100", "nasdaq futures", "qqq",
        "tech stocks", "big tech", "magnificent seven", "semiconductor",
        "ai stocks", "artificial intelligence stock",
    ],
    "MYM": [
        "dow", "djia", "dow jones", "dow industrials", "blue chip", "dia ",
    ],
    "MES": [
        "s&p", "s&p 500", "sp500", "spy", "spx", "es futures",
        "broad market", "stock market", "equity market",
    ],
    "MCL": [
        "crude", "crude oil", "wti", "opec", "energy stocks",
        "petroleum", "barrel", "oil price", "brent",
    ],
    "MGC": [
        "gold", "precious metal", "bullion", "safe haven", "xau",
        "gold price", "gold futures",
    ],
    "_MACRO": [
        "fed ", "federal reserve", "fomc", "rate cut", "rate hike",
        "interest rate", "inflation", "cpi", "ppi", "core cpi", "core pce",
        "pce deflator", "jobs report", "nonfarm", "non-farm payroll",
        "gdp", "treasury", "10-year yield", "yield curve",
        "tariff", "trade war", "trade deficit", "geopolit",
        "sanctions", "recession", "unemployment", "consumer confidence",
        "retail sales", "housing starts", "ism manufacturing", "ism services",
        "pmi", "jolts", "adp employment", "beige book", "durable goods",
        "bank failure", "debt ceiling", "government shutdown",
    ],
}


def is_relevant(headline: str, summary: str) -> list[str]:
    """
    Returns list of matched instrument/macro keys for a news article.
    Empty list means irrelevant — skip without sending to Claude.
    """
    text    = f"{headline} {summary}".lower()
    matched = [key for key, kws in INSTRUMENT_KEYWORDS.items() if any(kw in text for kw in kws)]
    return matched


class DeduplicationEngine:
    """
    Prevents the same story from being classified multiple times.
    Uses MD5 of normalized headline; window defaults to 10 minutes.
    """

    def __init__(self, window_minutes: int = 10):
        self._seen:   dict[str, float] = {}  # hash → published_ts
        self._window: float            = window_minutes * 60

    def is_duplicate(self, headline: str, published_ts: float) -> bool:
        h      = self._hash(headline)
        cutoff = published_ts - self._window
        self._seen = {k: v for k, v in self._seen.items() if v > cutoff}
        if h in self._seen:
            return True
        self._seen[h] = published_ts
        return False

    @staticmethod
    def _hash(headline: str) -> str:
        normalized = " ".join(headline.lower().strip().split())
        return hashlib.md5(normalized.encode()).hexdigest()
