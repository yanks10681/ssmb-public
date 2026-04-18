# SSMB Spec: Mila — Social Sentiment Extension

**Version:** 1.0  
**Date:** April 18, 2026  
**Status:** Draft  
**Author:** Armando / Claude  

---

## 1. Purpose

Extend Mila's ingestion layer to include social media sentiment and trend data. News APIs capture what happened; social APIs capture what traders *feel* about it in real time. The two signals are complementary: a breaking headline may be old news by the time institutional players react, but a spike in retail sentiment on StockTwits or Reddit can precede or amplify a move that affects our open positions.

**Goals:**
1. Add StockTwits and Reddit as polling sources alongside Finnhub and Marketaux
2. Feed social signals through the same classify → alert → suppress pipeline as news events
3. Give Cynthia richer pre-market context (overnight Reddit sentiment, trending tickers)
4. Surface notable social spikes on the dashboard without disrupting trading logic

---

## 2. New Data Sources

### 2.1 StockTwits (Primary)

**Why:** Purpose-built for trading sentiment. Every message is tagged `bullish` or `bearish` by the poster. Provides a clean sentiment ratio per ticker without requiring NLP classification. Free, no approval required.

**API:** `https://api.stocktwits.com/api/2/`  
**Auth:** None required for public streams (up to ~200 req/hour before throttling). Optional OAuth app registration for higher limits.  
**Rate limit:** ~200 req/hour unauthenticated; register a free app for 400 req/hour.  

**Key endpoints:**

| Endpoint | Use |
|----------|-----|
| `GET /streams/symbol/{ticker}.json` | Latest messages + sentiment for a ticker |
| `GET /trending/symbols.json` | Currently trending tickers (no auth needed) |
| `GET /streams/home.json` | General market stream |

**Response fields used:**

```json
{
  "messages": [
    {
      "id": 12345678,
      "body": "MNQ looking strong above VWAP, staying long",
      "created_at": "2026-04-18T09:45:00Z",
      "entities": { "sentiment": { "basic": "Bullish" } },
      "user": { "followers": 1200 }
    }
  ],
  "symbol": {
    "symbol": "MNQ",
    "watchlist_count": 8420
  }
}
```

**Derived metrics per poll:**
- `bull_count` / `bear_count` — raw bullish/bearish message counts in last N messages
- `sentiment_ratio` — `bull_count / (bull_count + bear_count)`, range 0–1
- `message_velocity` — messages per minute (compare to rolling baseline to detect spikes)
- `watchlist_count` — proxy for retail attention on the instrument

---

### 2.2 Reddit (Secondary)

**Why:** r/wallstreetbets and r/stocks are the loudest retail voices in the room. Meme stock moves, macro sentiment shifts, and unusual options activity discussions often surface on Reddit hours before they hit price. Useful as an early-warning signal, not a trading trigger.

**API:** Official Reddit API (OAuth2)  
**Auth:** Free Reddit app registration → `client_id` + `client_secret` + user-agent  
**Rate limit:** 60 req/min (per OAuth app)  
**Env vars:** `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`, `REDDIT_USER_AGENT`

**Subreddits monitored:**

| Subreddit | Signal type | Poll interval |
|-----------|-------------|---------------|
| `r/wallstreetbets` | Retail FOMO, meme activity, unusual options interest | 60s |
| `r/stocks` | Broader retail sentiment, earnings reactions | 60s |
| `r/investing` | Slower-moving macro sentiment | 120s |
| `r/options` | Options flow discussion, IV commentary | 60s |

**Key endpoints:**

| Endpoint | Use |
|----------|-----|
| `GET /r/{subreddit}/new.json` | Latest posts |
| `GET /r/{subreddit}/hot.json` | High-engagement posts |
| `GET /search.json?q={ticker}&restrict_sr=1` | Ticker-specific search within subreddit |

**Derived metrics per poll:**
- `mention_count` — ticker mentions in titles + bodies of posts from last N minutes
- `upvote_velocity` — total upvotes on ticker-related posts vs. rolling baseline
- `comment_velocity` — comment activity as engagement proxy
- `top_post_score` — upvote score of highest-ranked ticker post (viral indicator)

---

### 2.3 Google Trends (Supplemental — Cynthia only)

**Why:** Not real-time enough for intraday signal suppression, but useful context for Cynthia's morning briefing. A spike in Google searches for "MNQ futures" or "NQ crash" overnight suggests elevated retail anxiety going into the session.

**Library:** `pytrends` (unofficial but stable)  
**Auth:** None  
**Rate limit:** Aggressive throttling — poll max once per hour, cache aggressively  
**Use:** Morning briefing context only. Not fed into Mila's real-time pipeline.

**Data points:**
- Relative search interest (0–100) for tracked tickers/terms over the past 24h
- Breakout detection: current interest > 2× 7-day average = "trending"

---

## 3. Architecture Extension

Mila's existing pipeline is extended minimally — new sources plug into the same ingestion layer, and social signals pass through a slightly modified classifier.

```
┌──────────────────────────────────────────────────────────────────┐
│                     MILA — EXTENDED PIPELINE                      │
│                                                                  │
│  Existing sources:                New sources:                   │
│  ┌────────────┐                   ┌──────────────────────────┐   │
│  │ Finnhub    │                   │ StockTwits (30s poll)    │   │
│  │ Marketaux  │                   │ Reddit      (60s poll)   │   │
│  └─────┬──────┘                   │ Google Trends (1h, Cynthia│   │
│        │                          └────────────┬─────────────┘   │
│        │                                       │                 │
│        └───────────────┬───────────────────────┘                 │
│                        ▼                                         │
│              ┌──────────────────┐                                │
│              │  Unified Filter  │  dedup + relevance filter      │
│              │  & Dedup Engine  │  (existing MD5 logic + social  │
│              └────────┬─────────┘   spike detection)             │
│                       │                                          │
│                       ▼                                          │
│              ┌──────────────────┐                                │
│              │    Classifier    │  Claude Haiku for news         │
│              │                  │  Rule-based for social         │
│              └────────┬─────────┘  (sentiment ratio thresholds) │
│                       │                                          │
│          ┌────────────┴────────────┐                             │
│          ▼                         ▼                             │
│   ┌─────────────┐         ┌─────────────────┐                   │
│   │   Discord   │         │   Risk Module   │                   │
│   │   Alerts    │         │   Integration   │                   │
│   └─────────────┘         └─────────────────┘                   │
│                                                                  │
│  ┌────────────────────────────────────────────────────────────┐  │
│  │     SQLite: news_events (existing) + social_sentiment      │  │
│  └────────────────────────────────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────────┘
```

---

## 4. New Module: `social_sources.py`

Mirrors the structure of `news_sources.py`. Returns `[]` gracefully when API keys are absent.

```python
def fetch_stocktwits_sentiment(tickers: list[str]) -> list[dict]:
    """
    Poll StockTwits for sentiment on each ticker.
    Returns list of social_event dicts.
    Graceful degradation: returns [] if STOCKTWITS_APP_KEY absent or throttled.
    """

def fetch_stocktwits_trending() -> list[dict]:
    """
    Fetch trending tickers on StockTwits.
    Returns list of trending symbols with watchlist counts.
    """

def fetch_reddit_mentions(tickers: list[str], subreddits: list[str]) -> list[dict]:
    """
    Poll subreddits for ticker mentions in recent posts.
    Returns list of social_event dicts.
    Graceful degradation: returns [] if Reddit env vars absent.
    """

def fetch_google_trends(tickers: list[str]) -> list[dict]:
    """
    Fetch relative search interest for tickers (last 24h).
    Intended for Cynthia morning briefing use only.
    Returns [] if pytrends throttled — cached heavily.
    """
```

**Unified social event dict:**

```python
{
    "source":       "stocktwits",          # stocktwits | reddit | google_trends
    "ticker":       "MNQ",
    "event_type":   "sentiment_spike",     # sentiment_spike | trending | mention_surge | viral_post
    "sentiment":    "bullish",             # bullish | bearish | neutral | mixed
    "sentiment_ratio": 0.74,              # 0–1 (bull / total), None if not applicable
    "intensity":    "high",               # low | medium | high (vs. rolling baseline)
    "headline":     "MNQ sentiment spiking bullish — 74% bull ratio, 3× avg volume",
    "detail":       "142 messages in last 30min vs. 47 baseline. Top post: ...",
    "url":          "https://stocktwits.com/symbol/MNQ",
    "timestamp":    "2026-04-18T09:45:00Z",
    "raw_metrics":  { "bull_count": 105, "bear_count": 37, "message_velocity": 4.7 }
}
```

---

## 5. Classification: Social Signals

Social signals use **rule-based classification** rather than Claude — the sentiment data is already structured (StockTwits labels it; Reddit requires count-based heuristics). Claude is reserved for unstructured news text where NLP adds value.

### 5.1 StockTwits Severity Rules

| Condition | Severity | Action |
|-----------|----------|--------|
| Sentiment ratio > 0.80 or < 0.20 AND velocity > 2× baseline | `high` | Discord alert + suppression consideration |
| Sentiment ratio > 0.70 or < 0.30 AND velocity > 1.5× baseline | `medium` | Discord alert only |
| Ticker appears in trending symbols | `medium` | Discord alert only |
| Sentiment ratio 0.45–0.55 (neutral) | `low` | Log only, no alert |

### 5.2 Reddit Severity Rules

| Condition | Severity | Action |
|-----------|----------|--------|
| Mention count > 3× 7-day baseline in 30min window | `high` | Discord alert |
| Single post score > 1000 upvotes on ticker | `medium` | Discord alert |
| Mention count > 1.5× baseline | `low` | Log only |
| `r/wallstreetbets` viral post (score > 5000) on our instruments | `high` | Discord alert + flag to Cynthia next morning |

### 5.3 Suppression Policy

Social sentiment alone **does not suppress signals** by default. The risk of false positives from retail noise is too high. Instead:

- Social signals **contribute to a composite risk score** alongside news events
- Suppression is triggered only when social signal severity = `high` AND a news event of severity ≥ `medium` is also active for the same instrument
- This "two-factor" gate prevents meme noise from halting execution on good setups

This behavior is configurable via `SOCIAL_SUPPRESS_ENABLED=true` (default: false).

---

## 6. Discord Integration

Social alerts post to `DISCORD_BREAKING_NEWS_URL` (same channel as Mila news alerts) with a distinct embed style to visually differentiate social from news.

**Example embed — StockTwits spike:**
```
📊 SOCIAL SIGNAL — MNQ · StockTwits
─────────────────────────────────
Sentiment Spike Detected

Ratio:     74% Bullish  ████████░░
Velocity:  4.7 msg/min (3.1× baseline)
Messages:  142 in last 30min

Top message: "MNQ breaking out above pre-market high,
              confluence with NQ futs — staying long"

⚡ Intensity: HIGH
🕐 09:45 ET
```

**Example embed — Reddit surge:**
```
🔴 SOCIAL SIGNAL — MES · Reddit
─────────────────────────────────
r/wallstreetbets — Mention Surge

Mentions:  38 in last 30min (baseline: 4)
Top post:  "S&P micros about to rip — anyone else
            loading MES calls here?" [1,247 upvotes]
Subreddit: r/wallstreetbets

⚡ Intensity: HIGH
🕐 10:12 ET
```

---

## 7. Cynthia Integration

Google Trends data (and overnight StockTwits/Reddit summaries) are passed to Cynthia's morning briefing assembly.

**New context block added to Cynthia prompt:**

```
## Overnight Social Sentiment
- MNQ: StockTwits ratio 68% bullish (above 7-day avg of 54%). Watchlist count +12% overnight.
- MES: Reddit mentions elevated in r/stocks (22 posts vs. avg 6). Tone: cautious, macro concerns.
- Google Trends: "NQ futures" search interest at 78/100 (7-day avg: 34) — elevated retail attention.
```

Cynthia may incorporate this into her bias statement and session guidance without it being a hard signal.

---

## 8. New DB Table: `social_sentiment`

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER | Auto-increment |
| `timestamp` | TEXT | ISO 8601 event time |
| `source` | TEXT | `stocktwits`, `reddit`, `google_trends` |
| `ticker` | TEXT | Instrument (e.g., `MNQ`) |
| `event_type` | TEXT | `sentiment_spike`, `trending`, `mention_surge`, `viral_post` |
| `sentiment` | TEXT | `bullish`, `bearish`, `neutral`, `mixed` |
| `sentiment_ratio` | REAL | 0–1 bull ratio (NULL if not applicable) |
| `intensity` | TEXT | `low`, `medium`, `high` |
| `headline` | TEXT | Human-readable summary |
| `raw_metrics` | TEXT | JSON blob of raw counts/scores |
| `alerted` | BOOLEAN | Whether Discord alert was sent |
| `suppression_contributed` | BOOLEAN | Whether this event contributed to a suppression |

---

## 9. New Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `STOCKTWITS_APP_KEY` | None | Optional — increases rate limit from 200 to 400 req/hr. Mila dormant for StockTwits if absent (uses unauthenticated endpoint at lower rate). |
| `REDDIT_CLIENT_ID` | None | Reddit OAuth app client ID. Mila dormant for Reddit if absent. |
| `REDDIT_CLIENT_SECRET` | None | Reddit OAuth app secret. |
| `REDDIT_USER_AGENT` | `ssmb-mila/1.0` | Reddit API user agent string. |
| `SOCIAL_SUPPRESS_ENABLED` | `false` | Enable social signals to contribute to suppression (requires co-occurring news event). |
| `SOCIAL_POLL_INTERVAL_STOCKTWITS` | `30` | Seconds between StockTwits polls. |
| `SOCIAL_POLL_INTERVAL_REDDIT` | `60` | Seconds between Reddit polls. |
| `SOCIAL_SENTIMENT_TICKERS` | All instruments | Comma-separated override list of tickers to monitor (e.g., `MNQ,MES`). |

---

## 10. Graceful Degradation

Matching the pattern established by `news_sources.py`:

- If `REDDIT_CLIENT_ID` or `REDDIT_CLIENT_SECRET` are absent → Reddit polling silently disabled, no errors
- If `STOCKTWITS_APP_KEY` is absent → StockTwits uses unauthenticated endpoint (lower rate limit), still functional
- If StockTwits throttles (429) → back off 5 minutes, log warning, return `[]`
- If `pytrends` throttles → cache last result for up to 4 hours, log warning
- None of the above should ever raise an exception into Mila's main polling loop

---

## 11. Instrument Ticker Mapping

StockTwits and Reddit use equity tickers, not futures symbols. The module maintains a mapping:

```python
FUTURES_TO_SOCIAL = {
    "MNQ1!": ["NQ", "QQQ", "NASDAQ", "NDX"],
    "MES1!": ["SPY", "ES", "SPX", "S&P"],
    "MYM1!": ["DIA", "YM", "DJIA", "DOW"],
    "MCL1!": ["USO", "CL", "OIL", "CRUDE"],
    "MGC1!": ["GLD", "GC", "GOLD"],
}
```

A StockTwits sentiment spike on `QQQ` maps to `MNQ1!` for risk evaluation purposes.

---

## 12. Build Order

1. `social_sources.py` — StockTwits + Reddit polling, returns unified event dicts
2. `social_sentiment` table migration in `db.py`
3. Social severity classifier (rule-based, no Claude needed)
4. Wire into `mila.py` polling loop alongside existing news sources
5. Discord embed formatter for social events
6. Cynthia integration — add overnight social summary to briefing context
7. `SOCIAL_SUPPRESS_ENABLED` two-factor suppression gate
8. Google Trends (`pytrends`) as Cynthia-only supplement
9. Dashboard: surface social signal count in Mila's agent card status

---

## 13. What This Is Not

- **Not a trading signal.** Social sentiment does not generate entries, modify stops, or size positions. It informs context and can contribute to suppression.
- **Not a replacement for news.** Finnhub and Marketaux remain the primary intraday sources. Social is supplemental.
- **Not real-time.** StockTwits at 30s and Reddit at 60s introduces latency. These signals are best used for awareness and morning context, not tick-level reaction.
- **Not meme stock chasing.** The two-factor suppression gate and the absence of any execution hook ensure social noise cannot trigger trades — only help prevent bad ones.
