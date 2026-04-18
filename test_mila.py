"""
Quick end-to-end test for Mila — injects a fake high-severity article
directly into the pipeline and verifies classification + Discord alert.
"""

from dotenv import load_dotenv
load_dotenv()

import time
from mila import mila_agent

fake_article = {
    "id":           "test_001",
    "source":       "test",
    "headline":     "Federal Reserve announces emergency rate cut of 75bps amid market turmoil",
    "summary":      "The Federal Reserve took emergency action Thursday, cutting the federal funds rate by 75 basis points in an unscheduled move. FOMC chair cited deteriorating financial conditions and rising recession risks.",
    "url":          "https://example.com/test",
    "published_at": "2026-04-17T21:00:00+00:00",
    "published_ts": float(time.time()),
}

print("Injecting fake high-severity article into Mila pipeline...")
mila_agent._process(fake_article)
print("Done — check logs and Discord #breaking-news channel.")
