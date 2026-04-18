# SSMB News Intelligence Agent — Technical Specification

**Version:** 1.0  
**Date:** April 17, 2026  
**Status:** Draft  
**Author:** Armando / Claude  

---

## 1. Purpose

The News Intelligence Agent is a real-time news monitoring and alerting system that continuously scans financial news sources for market-moving events, classifies their severity using Claude's API, and takes two actions:

1. **Alert** — pushes structured notifications to Discord (`#breaking-news` channel)
2. **Integrate** — signals the SSMB risk module to suppress entries, tighten stops, or trigger circuit breakers based on news severity

The agent fills the gap between the Morning Intelligence Agent (pre-market snapshot) and the EoD Agent (post-session review) by providing continuous intraday coverage of breaking developments.

---

## 2. Architecture Overview

```
┌──────────────────────────────────────────────────────────────┐
│                     NEWS INTELLIGENCE AGENT                   │
│                                                              │
│  ┌─────────────┐   ┌──────────────┐   ┌──────────────────┐  │
│  │  INGESTION   │──▶│   FILTER &   │──▶│   CLASSIFIER     │  │
│  │  LAYER       │   │   DEDUP      │   │   (Claude API)   │  │
│  └─────────────┘   └──────────────┘   └───────┬──────────┘  │
│                                                │              │
│                          ┌─────────────────────┼──────────┐  │
│                          │                     │          │  │
│                     ┌────▼─────┐        ┌──────▼──────┐   │  │
│                     │ DISCORD  │        │ RISK MODULE │   │  │
│                     │ ALERTER  │        │ INTEGRATION │   │  │
│                     └──────────┘        └─────────────┘   │  │
│                                                           │  │
│  ┌─────────────────────────────────────────────────────┐  │  │
│  │                  SQLite (news_events)                │  │  │
│  └─────────────────────────────────────────────────────┘  │  │
└──────────────────────────────────────────────────────────────┘
```

---

## 3. Ingestion Layer

### 3.1 Source Strategy (Tiered)

The agent uses a tiered source strategy. Start with the free tier; upgrade as needed.

#### Tier 1 — Free / Low-Cost (MVP)

| Source | Type | Latency | Coverage | Notes |
|--------|------|---------|----------|-------|
| **Finnhub Market News** | REST poll (30s interval) | ~30–60s | General market, forex, crypto, M&A | Free tier: 60 calls/min. Includes `category`, `headline`, `summary`, `url` |
| **Alpha Vantage News Sentiment** | REST poll (60s interval) | ~60–120s | Equity-specific, sentiment scored | Free tier: 25 calls/day — use as supplement, not primary |
| **Marketaux** | REST poll (30s interval) | ~30–60s | Global markets, entity-tagged, sentiment | Free tier available; good entity recognition |
| **RapidAPI Econ Calendar** | REST poll (5m interval) | Event-based | Scheduled econ events | Already integrated for Morning Agent; reuse for intraday event windows |

#### Tier 2 — Premium (Future Upgrade)

| Source | Type | Latency | Coverage | Notes |
|--------|------|---------|----------|-------|
| **Benzinga Newswire** | WebSocket / TCP stream | ~1–5s | Institutional-grade, market-moving focus | Free tier on AWS Marketplace (headline + teaser). Full API starts ~$100+/mo |
| **Newsfilter.io** | WebSocket | ~1–5s | Multi-source aggregation, real-time stream | Open-source client available (`realtime-newsapi` npm package) |

#### Tier 3 — Supplemental / Experimental

| Source | Type | Latency | Notes |
|--------|------|---------|-------|
| **RSS feeds** (Reuters, CNBC, Bloomberg) | Poll (60s) | ~60–300s | Free but slow; good for redundancy |
| **Social media monitoring** (X/Twitter accounts like @DeItaone, @unusual_whales) | Custom scraper or API | ~5–30s | Fast but noisy; requires careful filtering. Terms of service considerations |

### 3.2 Polling Architecture

```python
# news_agent.py — Ingestion loop

import threading
import time
from datetime import datetime

class NewsIngestionEngine:
    def __init__(self):
        self.sources = {
            'finnhub': {'interval': 30, 'last_poll': None, 'last_id': None},
            'marketaux': {'interval': 30, 'last_poll': None, 'last_id': None},
            'econ_calendar': {'interval': 300, 'last_poll': None, 'last_id': None},
        }
        self.raw_queue = []  # thread-safe queue in production

    def poll_finnhub(self):
        """GET https://finnhub.io/api/v1/news?category=general&token={key}"""
        # Returns: id, category, datetime, headline, image, source, summary, url
        # Filter by datetime > last_poll to get only new articles
        pass

    def poll_marketaux(self):
        """GET https://api.marketaux.com/v1/news/all?api_token={key}&filter_entities=true"""
        # Returns: uuid, title, description, snippet, published_at, source, entities[]
        # entities[].symbol, entities[].sentiment_score
        pass

    def poll_econ_calendar(self):
        """Reuse existing RapidAPI Ultimate Economic Calendar integration"""
        # Check for upcoming events within 15-minute window
        # Cross-reference with news suppression logic in risk.py
        pass

    def run(self):
        """Main polling loop — runs in background thread"""
        while True:
            now = time.time()
            for source_name, config in self.sources.items():
                if config['last_poll'] is None or (now - config['last_poll']) >= config['interval']:
                    articles = getattr(self, f'poll_{source_name}')()
                    if articles:
                        self.raw_queue.extend(articles)
                    config['last_poll'] = now
            time.sleep(5)  # check loop every 5s
```

### 3.3 Environment Variables

```bash
# News API keys
FINNHUB_API_KEY=
MARKETAUX_API_KEY=
BENZINGA_API_KEY=              # Future: Tier 2
NEWSFILTER_API_KEY=            # Future: Tier 2

# Polling config
NEWS_POLL_INTERVAL_FINNHUB=30
NEWS_POLL_INTERVAL_MARKETAUX=30
NEWS_POLL_INTERVAL_ECON=300

# Discord
DISCORD_WEBHOOK_BREAKING_NEWS=  # New webhook for #breaking-news channel
```

---

## 4. Filter & Deduplication Layer

### 4.1 Instrument Relevance Filter

Before sending anything to Claude for classification, apply a fast keyword filter to discard irrelevant articles.

```python
INSTRUMENT_KEYWORDS = {
    'MNQ': ['nasdaq', 'nq', 'tech stocks', 'big tech', 'magnificent seven', 'semiconductor', 'ai stocks', 'nasdaq 100', 'qqq', 'nasdaq futures'],
    'MYM': ['dow', 'djia', 'dow jones', 'industrial', 'blue chip', 'dym', 'dia'],
    'MES': ['s&p', 'sp500', 's&p 500', 'spy', 'spx', 'es futures', 'broad market'],
    'MCL': ['crude', 'oil', 'wti', 'opec', 'energy', 'petroleum', 'barrel', 'drilling'],
    'MGC': ['gold', 'precious metal', 'bullion', 'safe haven', 'xau'],
    '_MACRO': ['fed', 'fomc', 'rate cut', 'rate hike', 'inflation', 'cpi', 'ppi', 'jobs', 'nonfarm', 'gdp', 'treasury', 'yield', 'tariff', 'trade war', 'geopolitical', 'sanctions', 'recession', 'employment', 'consumer confidence', 'retail sales', 'housing starts', 'ism', 'pmi'],
}

def is_relevant(headline: str, summary: str) -> list[str]:
    """Returns list of matched instrument keys, or empty if irrelevant."""
    text = f"{headline} {summary}".lower()
    matched = []
    for instrument, keywords in INSTRUMENT_KEYWORDS.items():
        if any(kw in text for kw in keywords):
            matched.append(instrument)
    return matched
```

### 4.2 Deduplication

News APIs often return the same story from multiple sources. Deduplicate using:

1. **Exact match** — hash of normalized headline
2. **Fuzzy match** — if two headlines share >80% token overlap within a 10-minute window, treat as duplicate
3. **Story clustering** — group articles about the same event (e.g., multiple sources reporting same Fed decision) and send only the first + a count

```python
import hashlib
from collections import defaultdict

class DeduplicationEngine:
    def __init__(self, window_minutes=10):
        self.seen_hashes = {}  # hash -> timestamp
        self.window = window_minutes * 60

    def normalize(self, headline: str) -> str:
        return ' '.join(headline.lower().strip().split())

    def is_duplicate(self, headline: str, timestamp: float) -> bool:
        normalized = self.normalize(headline)
        h = hashlib.md5(normalized.encode()).hexdigest()

        # Clean old entries
        cutoff = timestamp - self.window
        self.seen_hashes = {k: v for k, v in self.seen_hashes.items() if v > cutoff}

        if h in self.seen_hashes:
            return True

        # Fuzzy check: token overlap with recent headlines
        new_tokens = set(normalized.split())
        for existing_hash, existing_ts in self.seen_hashes.items():
            # Would need stored tokens for proper fuzzy match
            pass

        self.seen_hashes[h] = timestamp
        return False
```

---

## 5. Classification Layer (Claude API)

### 5.1 Classification Request

Each relevant, non-duplicate article is sent to Claude for severity classification.

```python
import requests
import json

def classify_news_event(headline: str, summary: str, matched_instruments: list[str], 
                         active_positions: dict, current_regime: str) -> dict:
    """
    Call Claude API to classify a news event.
    Returns structured JSON with severity, affected instruments, and recommended action.
    """
    prompt = f"""You are a real-time news classifier for a systematic futures trading system.
    
ACTIVE INSTRUMENTS: MNQ (Nasdaq micro), MYM (Dow micro), MES (S&P micro), MCL (Crude micro), MGC (Gold micro)
CURRENT REGIME: {current_regime}
ACTIVE POSITIONS: {json.dumps(active_positions)}
MATCHED INSTRUMENTS: {', '.join(matched_instruments)}

HEADLINE: {headline}
SUMMARY: {summary}

Classify this news event. Respond ONLY with JSON, no preamble or markdown:
{{
    "severity": "critical|high|medium|low|noise",
    "affected_instruments": ["MNQ", "MES", ...],
    "direction_bias": "bullish|bearish|mixed|unclear",
    "confidence": 0.0-1.0,
    "recommended_action": "suppress_all|suppress_affected|tighten_stops|monitor|ignore",
    "suppress_duration_minutes": 0-60,
    "reasoning": "one sentence explanation",
    "alert_headline": "concise rewritten headline for Discord"
}}

SEVERITY DEFINITIONS:
- critical: Market-wide shock. Fed emergency action, major geopolitical event, systemic risk. Suppress ALL entries immediately.
- high: Significant single-asset or sector event. Major earnings miss, OPEC surprise, unexpected data print >2 sigma. Suppress affected instruments.
- medium: Notable but expected-range event. Scheduled data slightly off consensus, sector rotation signal. Tighten stops on affected instruments.
- low: Mild relevance. Analyst upgrades, minor corporate news, expected data inline with consensus. Monitor only.
- noise: No trading relevance despite keyword match. Ignore completely.

Be conservative — when in doubt, classify higher. False positives (unnecessary suppression) are cheaper than false negatives (unexpected loss)."""

    response = requests.post(
        'https://api.anthropic.com/v1/messages',
        headers={
            'x-api-key': os.environ['ANTHROPIC_API_KEY'],
            'anthropic-version': '2023-06-01',
            'content-type': 'application/json',
        },
        json={
            'model': 'claude-sonnet-4-20250514',
            'max_tokens': 500,
            'messages': [{'role': 'user', 'content': prompt}]
        }
    )

    data = response.json()
    text = data['content'][0]['text']
    return json.loads(text.strip())
```

### 5.2 Classification Schema

| Field | Type | Values | Description |
|-------|------|--------|-------------|
| `severity` | string | `critical`, `high`, `medium`, `low`, `noise` | Impact severity level |
| `affected_instruments` | string[] | `MNQ`, `MYM`, `MES`, `MCL`, `MGC` | Which instruments are impacted |
| `direction_bias` | string | `bullish`, `bearish`, `mixed`, `unclear` | Expected directional impact |
| `confidence` | float | 0.0–1.0 | Classification confidence score |
| `recommended_action` | string | `suppress_all`, `suppress_affected`, `tighten_stops`, `monitor`, `ignore` | Action for risk module |
| `suppress_duration_minutes` | int | 0–60 | How long to suppress entries |
| `reasoning` | string | — | One-sentence explanation |
| `alert_headline` | string | — | Clean headline for Discord |

### 5.3 Rate Limiting & Cost Management

- **Batch low-priority articles**: If 3+ `low` or `noise` articles queue up within 60s, batch them into a single Claude call
- **Skip classification for exact duplicates**: Only classify first occurrence
- **Estimated usage**: ~50–150 classifications/day × ~500 tokens/call ≈ 25K–75K tokens/day on Sonnet
- **Fallback**: If Claude API is down, apply keyword-only severity (conservative: treat all macro keywords as `high`)

---

## 6. Action Layer

### 6.1 Discord Alerting

Route alerts to a new `#breaking-news` Discord channel (separate from existing `#market-briefings`, `#intraday-signals`, `#swing-signals`, `#options-alerts`).

```python
def format_discord_alert(classification: dict, source: str, url: str) -> dict:
    """Format classification result as Discord embed."""

    SEVERITY_COLORS = {
        'critical': 0xFF0000,   # Red
        'high': 0xFF8C00,       # Orange
        'medium': 0xFFD700,     # Yellow
        'low': 0x4169E1,        # Blue
        'noise': 0x808080,      # Gray (shouldn't be sent)
    }

    SEVERITY_EMOJI = {
        'critical': '🚨',
        'high': '⚠️',
        'medium': '📊',
        'low': 'ℹ️',
    }

    emoji = SEVERITY_EMOJI.get(classification['severity'], '')
    instruments_str = ' | '.join(classification['affected_instruments'])

    embed = {
        'embeds': [{
            'title': f"{emoji} {classification['alert_headline']}",
            'color': SEVERITY_COLORS[classification['severity']],
            'fields': [
                {'name': 'Severity', 'value': classification['severity'].upper(), 'inline': True},
                {'name': 'Bias', 'value': classification['direction_bias'].title(), 'inline': True},
                {'name': 'Confidence', 'value': f"{classification['confidence']:.0%}", 'inline': True},
                {'name': 'Instruments', 'value': instruments_str, 'inline': True},
                {'name': 'Action', 'value': classification['recommended_action'].replace('_', ' ').title(), 'inline': True},
                {'name': 'Suppress', 'value': f"{classification['suppress_duration_minutes']}m", 'inline': True},
                {'name': 'Analysis', 'value': classification['reasoning'], 'inline': False},
            ],
            'footer': {'text': f"Source: {source}"},
            'url': url,
            'timestamp': datetime.utcnow().isoformat(),
        }]
    }
    return embed
```

**Alert routing rules:**
- `critical` and `high` → always alert
- `medium` → alert during active trading sessions only (Session 1: 9:30am–12:00pm ET, Session 2: 1:30pm–3:30pm ET)
- `low` → alert only if it matches an instrument with an active open position
- `noise` → never alert

### 6.2 Risk Module Integration

The news agent communicates with `risk.py` via a shared state mechanism (similar to the existing regime/tone webhook pattern).

```python
# Integration points in risk.py

def apply_news_suppression(classification: dict):
    """Called by news agent when classification warrants action."""

    action = classification['recommended_action']
    duration = classification['suppress_duration_minutes']
    instruments = classification['affected_instruments']
    expiry = datetime.utcnow() + timedelta(minutes=duration)

    if action == 'suppress_all':
        # Block all new entries across all instruments
        state.set('news_suppress_all', True)
        state.set('news_suppress_all_expiry', expiry.isoformat())

    elif action == 'suppress_affected':
        # Block new entries only for affected instruments
        for inst in instruments:
            state.set(f'news_suppress_{inst}', True)
            state.set(f'news_suppress_{inst}_expiry', expiry.isoformat())

    elif action == 'tighten_stops':
        # Reduce stop distance by 50% for affected instruments
        for inst in instruments:
            state.set(f'news_tighten_{inst}', True)
            state.set(f'news_tighten_{inst}_expiry', expiry.isoformat())

    elif action == 'monitor':
        # Log only, no risk action
        pass

def check_news_suppression(instrument: str) -> bool:
    """Called before order entry to check if news suppression is active."""
    now = datetime.utcnow()

    # Check global suppression
    if state.get('news_suppress_all'):
        expiry = datetime.fromisoformat(state.get('news_suppress_all_expiry'))
        if now < expiry:
            return True
        else:
            state.set('news_suppress_all', False)

    # Check instrument-specific suppression
    if state.get(f'news_suppress_{instrument}'):
        expiry = datetime.fromisoformat(state.get(f'news_suppress_{instrument}_expiry'))
        if now < expiry:
            return True
        else:
            state.set(f'news_suppress_{instrument}', False)

    return False
```

### 6.3 Integration with Existing SSMB Components

| Component | Integration Point | Mechanism |
|-----------|-------------------|-----------|
| `risk.py` | Pre-order suppression check | `check_news_suppression(instrument)` called before `place_order()` |
| `state.py` | Shared suppression state | News agent writes suppression flags; order flow reads them |
| `app.py` | `/news-event` webhook endpoint | Receives classifications, updates state, logs to SQLite |
| `scheduler.py` | Expiry cleanup | Periodic task to clear expired suppression flags |
| `db.py` | Event persistence | All classified events stored for Morning Agent context and performance review |
| Morning Agent | Prior event context | Queries last 24h of `high`/`critical` events for pre-market briefing |

---

## 7. Data Persistence

### 7.1 SQLite Schema

```sql
CREATE TABLE IF NOT EXISTS news_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT UNIQUE NOT NULL,          -- Source-specific ID or hash
    source TEXT NOT NULL,                    -- 'finnhub', 'marketaux', 'benzinga', etc.
    headline TEXT NOT NULL,
    summary TEXT,
    url TEXT,
    published_at TIMESTAMP NOT NULL,
    ingested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

    -- Classification results
    severity TEXT NOT NULL,                 -- critical, high, medium, low, noise
    affected_instruments TEXT,              -- JSON array: ["MNQ", "MES"]
    direction_bias TEXT,
    confidence REAL,
    recommended_action TEXT,
    suppress_duration_minutes INTEGER DEFAULT 0,
    reasoning TEXT,
    alert_headline TEXT,

    -- Tracking
    alert_sent BOOLEAN DEFAULT FALSE,
    risk_action_taken TEXT,                 -- What action was actually applied
    regime_at_time TEXT,                    -- Market regime when event occurred
    positions_at_time TEXT                  -- JSON: active positions when event occurred
);

CREATE INDEX idx_news_events_severity ON news_events(severity);
CREATE INDEX idx_news_events_published ON news_events(published_at);
CREATE INDEX idx_news_events_instruments ON news_events(affected_instruments);
```

---

## 8. Flask Endpoints

### 8.1 News Event Webhook (Internal)

```python
@app.route('/news-event', methods=['POST'])
def receive_news_event():
    """
    Internal endpoint called by the news agent after classification.
    Updates risk state and persists event.
    """
    data = request.json
    # Validate classification schema
    # Write to news_events table
    # Call apply_news_suppression() if warranted
    # Send Discord alert if severity meets threshold
    return jsonify({'status': 'ok', 'event_id': data['event_id']})
```

### 8.2 News Status Endpoint

```python
@app.route('/news-status', methods=['GET'])
def news_status():
    """Returns current news suppression state and recent events."""
    return jsonify({
        'suppression_active': {
            'global': state.get('news_suppress_all', False),
            'instruments': {
                inst: state.get(f'news_suppress_{inst}', False)
                for inst in ['MNQ', 'MYM', 'MES', 'MCL', 'MGC']
            }
        },
        'recent_events': get_recent_news_events(hours=4),  # from SQLite
        'stats': {
            'events_today': get_event_count_today(),
            'alerts_sent': get_alerts_sent_today(),
            'suppressions_triggered': get_suppressions_today(),
        }
    })
```

---

## 9. Operational Parameters

### 9.1 Trading Hours Awareness

The agent operates on two schedules:

| Mode | Hours (ET) | Behavior |
|------|------------|----------|
| **Active** | 9:15am–4:00pm ET (weekdays) | Full polling at configured intervals, all severity levels classified and alerted |
| **Monitoring** | 4:00pm–9:15am ET + weekends | Reduced polling (5min intervals), only `critical` events trigger alerts |

### 9.2 Startup & Recovery

On app restart:
1. Query each source for articles from the last 30 minutes
2. Classify any that weren't previously seen (check `news_events` table)
3. Re-apply any suppression flags that haven't expired
4. Log recovery summary to `#breaking-news`

---

## 10. Build Order

Following the spec-first, foundational-modules-first pattern:

| Step | Component | Depends On | Estimated Effort |
|------|-----------|------------|------------------|
| 1 | `db.py` — add `news_events` table schema | Existing `db.py` (Morning Agent build) | 30 min |
| 2 | `news_sources.py` — ingestion functions for Finnhub + Marketaux | API keys in env | 2 hrs |
| 3 | `news_filter.py` — keyword filter + dedup engine | — | 1 hr |
| 4 | `news_classifier.py` — Claude API classification wrapper | `ANTHROPIC_API_KEY` in env | 1.5 hrs |
| 5 | `news_agent.py` — main orchestrator (polling loop + pipeline) | Steps 1–4 | 2 hrs |
| 6 | Risk integration — `check_news_suppression()` in `risk.py` | `state.py` | 1.5 hrs |
| 7 | Flask endpoints — `/news-event`, `/news-status` | `app.py`, `db.py` | 1 hr |
| 8 | Discord alerting — `#breaking-news` webhook | Webhook URL in env | 45 min |
| 9 | Scheduler integration — expiry cleanup, polling lifecycle | `scheduler.py` | 45 min |
| 10 | Testing & tuning — keyword lists, severity thresholds, false positive review | All above | Ongoing |

**Prerequisite:** Morning Intelligence Agent `db.py` should be built first, then extend with `news_events` table.

---

## 11. Future Enhancements

- **Benzinga WebSocket upgrade** — move from polling to streaming for sub-5s latency
- **Feedback loop** — track whether suppression events correlated with actual price moves; tune severity thresholds over time
- **Multi-agent coordination** — News Agent can signal Morning Agent to update its briefing if a critical event occurs between the 7am briefing and market open
- **Options impact alerts** — route relevant events to `#options-alerts` for SPY/QQQ/DIA position management
- **Sentiment trend tracking** — aggregate sentiment scores over rolling windows to detect shifts before headlines break
- **Custom keyword tuning UI** — Discord slash command to add/remove keywords without redeploying

---

## 12. Risk & Limitations

- **Latency**: REST polling introduces 30–60s latency vs. true real-time feeds. Acceptable for systematic trading (not HFT), but worth monitoring
- **API rate limits**: Free tiers have call limits. Finnhub allows 60/min which is comfortable for 30s polling; Marketaux free tier may be tighter
- **Classification accuracy**: Claude's severity classification is only as good as the prompt and context. Expect tuning over the first 2–4 weeks of live operation
- **Cost**: Claude API costs for classification are modest (~$0.50–2.00/day on Sonnet) but should be monitored
- **False positives**: Conservative classification (bias toward higher severity) means some unnecessary suppressions. Track suppression count vs. actual price impact to calibrate
- **Single point of failure**: If Render app goes down, news monitoring stops. UptimeRobot setup (already pending) becomes more critical with this agent running
