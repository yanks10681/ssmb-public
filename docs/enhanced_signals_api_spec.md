# SSMB API Spec: Enhanced Signals API

## Overview

| Field            | Value                                                                  |
|------------------|------------------------------------------------------------------------|
| **Name**         | SSMB Enhanced Signals API                                              |
| **Purpose**      | Expose AI-enriched trading signals with tiered access to TradingView signal data, agent context, and Claude analysis |
| **Delivery**     | REST API (polling, historical, account mgmt) + WebSocket (real-time signal push) |
| **Auth**         | API key per subscriber, scoped to tier                                 |
| **Base URL**     | `https://api.ssmb.io/v1` (production) · `https://api-staging.ssmb.io/v1` (staging) |
| **Rate Limits**  | Tier-dependent (see Subscription Tiers)                                |
| **Format**       | JSON request/response, WebSocket JSON frames                           |

---

## Subscription Tiers

### Tier 1 — Signals Basic

Entry-level access. Directional signals with confidence scores and instrument metadata. No context about *why* the signal fired.

| Feature                          | Included |
|----------------------------------|----------|
| Signal direction (LONG/SHORT/FLAT) | ✅      |
| Instrument + timeframe            | ✅      |
| Confidence score (0–100)          | ✅      |
| Signal timestamp                  | ✅      |
| Signal status (ACTIVE/CLOSED/EXPIRED) | ✅   |
| Historical signals (30 days)      | ✅      |
| REST API                          | ✅      |
| WebSocket real-time push          | ❌      |
| Market regime/tone                | ❌      |
| Agent context                     | ❌      |
| Claude analysis                   | ❌      |
| Rate limit                        | 60 req/min |
| WebSocket connections             | 0        |

**Use case**: Discretionary traders who want a second opinion, signal aggregators, backtesting researchers.

---

### Tier 2 — Signals + Context

Mid-tier. Everything in Tier 1, plus the market context that shaped the signal — regime classification, market tone, news state, and session bias. Enough to understand *why* a signal fired without revealing *how* it was generated.

| Feature                          | Included |
|----------------------------------|----------|
| Everything in Tier 1              | ✅      |
| Market regime (TRENDING/RANGING/VOLATILE/QUIET) | ✅ |
| Market tone (BULLISH/BEARISH/NEUTRAL) | ✅   |
| Session bias + confidence         | ✅      |
| News suppression state            | ✅      |
| Active risk flags                 | ✅      |
| Economic calendar context         | ✅      |
| Historical signals (90 days)      | ✅      |
| REST API                          | ✅      |
| WebSocket real-time push          | ✅      |
| Claude analysis                   | ❌      |
| Rate limit                        | 120 req/min |
| WebSocket connections             | 1        |

**Use case**: Systematic traders who want context-enriched signals to feed their own models, portfolio managers overlaying macro context.

---

### Tier 3 — Signals + Intelligence

Premium tier. Full signal pipeline including Claude's reasoning, session guidance, and risk-adjusted recommendations. The subscriber sees what the operator sees (minus protected strategy parameters).

| Feature                          | Included |
|----------------------------------|----------|
| Everything in Tier 2              | ✅      |
| Claude analysis narrative         | ✅      |
| Session guidance (S1/S2)          | ✅      |
| Size recommendation (full/half/quarter) | ✅ |
| Risk-adjusted confidence          | ✅      |
| Options flow context (IV rank, sentiment) | ✅ |
| Intraday performance updates      | ✅      |
| Historical signals (1 year)       | ✅      |
| REST API                          | ✅      |
| WebSocket real-time push          | ✅      |
| Priority WebSocket (lower latency) | ✅     |
| Rate limit                        | 300 req/min |
| WebSocket connections             | 3        |

**Use case**: Fund allocators, signal-following traders, AI/ML teams training on enriched signal data, prop desks evaluating signal providers.

---

### Tier Comparison Matrix

| Capability               | Basic | Context | Intelligence |
|---------------------------|-------|---------|--------------|
| Signal direction          | ✅    | ✅      | ✅           |
| Confidence score          | ✅    | ✅      | ✅           |
| Historical depth          | 30d   | 90d     | 1yr          |
| Market regime/tone        | ❌    | ✅      | ✅           |
| Session bias              | ❌    | ✅      | ✅           |
| News/risk context         | ❌    | ✅      | ✅           |
| Claude analysis           | ❌    | ❌      | ✅           |
| Session guidance          | ❌    | ❌      | ✅           |
| Size recommendation       | ❌    | ❌      | ✅           |
| Options context           | ❌    | ❌      | ✅           |
| WebSocket                 | ❌    | ✅      | ✅ (priority) |
| Rate limit                | 60/min| 120/min | 300/min      |

---

## Protected Information (Never Exposed at Any Tier)

Regardless of subscription level, the API **never** reveals:

- EMA periods, ADX thresholds, or any indicator parameters
- Entry/exit logic or signal generation rules
- Pine Script source code or indicator formulas
- Position sizing algorithms or Kelly criterion inputs
- Daily loss limits, circuit breaker thresholds, or risk parameters
- Opening range filter times or exact suppression windows
- Tradovate/Tradier account details, contract quantities, or fill data
- Broker API credentials or webhook configurations
- Internal agent-to-agent communication or decision matrix logic
- Operator's actual P&L, positions, or account balance

The API exposes the *output* of the system's intelligence, never the *mechanics*.

---

## REST API Endpoints

### Authentication

All requests require an `Authorization` header:
```
Authorization: Bearer <api_key>
```

API keys are scoped to a tier and include rate limit metadata in the response headers:
```
X-RateLimit-Limit: 120
X-RateLimit-Remaining: 118
X-RateLimit-Reset: 1719849600
X-Tier: context
```

---

### Signals

#### `GET /signals/latest`

Returns the most recent signal for each active instrument.

**Query Parameters:**
| Parameter    | Type   | Required | Description                                |
|-------------|--------|----------|--------------------------------------------|
| `instrument` | string | No      | Filter by instrument (e.g., `MNQ`, `MYM`)  |
| `strategy`   | string | No      | Filter by strategy (`intraday_5m`, `swing_30m`, `options_4h`) |
| `status`     | string | No      | Filter by status (`active`, `closed`, `expired`) |

**Response — Tier 1 (Basic):**
```json
{
  "signals": [
    {
      "id": "sig_20260418_mnq_001",
      "instrument": "MNQ",
      "strategy": "intraday_5m",
      "direction": "LONG",
      "confidence": 78,
      "status": "ACTIVE",
      "timestamp": "2026-04-17T14:32:15Z",
      "expires_at": "2026-04-17T19:30:00Z"
    }
  ],
  "meta": {
    "count": 1,
    "as_of": "2026-04-17T14:35:00Z"
  }
}
```

**Response — Tier 2 (Context) — additional fields:**
```json
{
  "signals": [
    {
      "id": "sig_20260418_mnq_001",
      "instrument": "MNQ",
      "strategy": "intraday_5m",
      "direction": "LONG",
      "confidence": 78,
      "status": "ACTIVE",
      "timestamp": "2026-04-17T14:32:15Z",
      "expires_at": "2026-04-17T19:30:00Z",
      "context": {
        "regime": "TRENDING",
        "tone": "BULLISH",
        "session_bias": "LONG",
        "bias_confidence": 72,
        "news_suppressed": false,
        "risk_flags": [],
        "econ_events_ahead": [
          {
            "event": "FOMC Minutes",
            "time": "2026-04-17T18:00:00Z",
            "impact": "HIGH"
          }
        ]
      }
    }
  ]
}
```

**Response — Tier 3 (Intelligence) — additional fields:**
```json
{
  "signals": [
    {
      "id": "sig_20260418_mnq_001",
      "instrument": "MNQ",
      "strategy": "intraday_5m",
      "direction": "LONG",
      "confidence": 78,
      "risk_adjusted_confidence": 65,
      "status": "ACTIVE",
      "timestamp": "2026-04-17T14:32:15Z",
      "expires_at": "2026-04-17T19:30:00Z",
      "context": {
        "regime": "TRENDING",
        "tone": "BULLISH",
        "session_bias": "LONG",
        "bias_confidence": 72,
        "news_suppressed": false,
        "risk_flags": [],
        "econ_events_ahead": [
          {
            "event": "FOMC Minutes",
            "time": "2026-04-17T18:00:00Z",
            "impact": "HIGH"
          }
        ]
      },
      "intelligence": {
        "analysis": "Strong momentum continuation setup. Overnight session held above prior day's high with increasing volume into the European open. Regime is trending with confirmation. Bias aligns with morning read. Primary risk is FOMC minutes at 2pm — consider reducing exposure 15 minutes prior.",
        "session_guidance": {
          "session_1": "Favor long setups in NQ/YM. Gap up aligns with overnight momentum.",
          "session_2": "Reduce size post-FOMC minutes at 2:00pm. Expect vol expansion."
        },
        "size_recommendation": "FULL",
        "options_context": {
          "iv_rank": 42,
          "put_call_ratio": 0.85,
          "sentiment": "MODERATELY_BULLISH"
        }
      }
    }
  ]
}
```

---

#### `GET /signals/history`

Returns historical signals with pagination.

**Query Parameters:**
| Parameter    | Type   | Required | Description                                |
|-------------|--------|----------|--------------------------------------------|
| `instrument` | string | No      | Filter by instrument                        |
| `strategy`   | string | No      | Filter by strategy                          |
| `from`       | string | No      | ISO 8601 start date                         |
| `to`         | string | No      | ISO 8601 end date                           |
| `status`     | string | No      | Filter by final status                      |
| `limit`      | int    | No      | Results per page (default 50, max 200)      |
| `cursor`     | string | No      | Pagination cursor                           |

**Response:**
```json
{
  "signals": [ ... ],
  "meta": {
    "count": 50,
    "total": 342,
    "cursor_next": "cur_abc123",
    "period": {
      "from": "2026-03-18T00:00:00Z",
      "to": "2026-04-17T23:59:59Z"
    }
  }
}
```

Historical depth is tier-dependent: Basic = 30 days, Context = 90 days, Intelligence = 1 year.

---

#### `GET /signals/{signal_id}`

Returns a single signal with full detail for the subscriber's tier.

---

### Market State

#### `GET /market/state`

Returns current market context. **Tier 2+ only.**

```json
{
  "regime": "TRENDING",
  "tone": "BULLISH",
  "session_bias": "LONG",
  "bias_confidence": 72,
  "session": "RTH_1",
  "news_suppressed_instruments": [],
  "active_risk_flags": [],
  "econ_calendar": [
    {
      "event": "FOMC Minutes",
      "time": "2026-04-17T18:00:00Z",
      "impact": "HIGH",
      "suppression_window": {
        "start": "2026-04-17T17:45:00Z",
        "end": "2026-04-17T18:15:00Z"
      }
    }
  ],
  "updated_at": "2026-04-17T14:35:00Z"
}
```

---

#### `GET /market/briefing`

Returns the current session's morning briefing. **Tier 2+ only.** Tier 3 includes full Claude analysis and session guidance.

---

### Performance

#### `GET /signals/performance`

Returns aggregate signal performance metrics. Available at all tiers (transparency builds trust).

**Query Parameters:**
| Parameter    | Type   | Required | Description                                |
|-------------|--------|----------|--------------------------------------------|
| `period`     | string | No      | `7d`, `30d`, `90d`, `ytd`, `1y` (default: `30d`) |
| `instrument` | string | No      | Filter by instrument                        |
| `strategy`   | string | No      | Filter by strategy                          |

```json
{
  "performance": {
    "period": "30d",
    "total_signals": 142,
    "win_rate": 0.634,
    "avg_confidence_at_entry": 71.2,
    "signals_by_direction": {
      "LONG": 89,
      "SHORT": 53
    },
    "signals_by_instrument": {
      "MNQ": 52,
      "MYM": 48,
      "MES": 22,
      "MCL": 10,
      "MGC": 10
    },
    "avg_signal_duration_min": 47.3,
    "regime_distribution": {
      "TRENDING": 0.45,
      "RANGING": 0.30,
      "VOLATILE": 0.15,
      "QUIET": 0.10
    }
  }
}
```

**Note**: Performance metrics reflect signal quality, not P&L. The API reports directional accuracy and confidence calibration, never dollar amounts or account performance.

---

### Account

#### `GET /account`

Returns subscriber account info, tier, usage, and rate limit status.

```json
{
  "account": {
    "id": "acct_abc123",
    "email": "subscriber@example.com",
    "tier": "context",
    "status": "active",
    "created_at": "2026-03-01T00:00:00Z",
    "api_key_prefix": "sk_ctx_...7f3a"
  },
  "usage": {
    "current_period": {
      "requests": 4521,
      "period_start": "2026-04-01T00:00:00Z",
      "period_end": "2026-04-30T23:59:59Z"
    },
    "rate_limit": {
      "limit": 120,
      "remaining": 118,
      "reset": "2026-04-17T14:36:00Z"
    },
    "websocket_connections": {
      "active": 1,
      "max": 1
    }
  }
}
```

---

## WebSocket API

### Connection

**Tier 2+ only.** Tier 3 gets priority routing (lower latency).

```
wss://api.ssmb.io/v1/ws?token=<api_key>
```

### Authentication

On connect, the server validates the API key and responds:

```json
{
  "type": "auth",
  "status": "ok",
  "tier": "context",
  "subscriptions_available": ["signals", "market_state"]
}
```

### Subscriptions

After auth, subscribe to channels:

```json
{
  "type": "subscribe",
  "channels": ["signals", "market_state"]
}
```

**Available channels by tier:**

| Channel         | Tier 2 | Tier 3 | Description                             |
|-----------------|--------|--------|-----------------------------------------|
| `signals`       | ✅     | ✅     | Real-time signal events                 |
| `market_state`  | ✅     | ✅     | Regime/tone/bias changes                |
| `risk_alerts`   | ✅     | ✅     | News suppressions, risk flag changes    |
| `intelligence`  | ❌     | ✅     | Claude analysis updates, session guidance changes |
| `performance`   | ❌     | ✅     | Intraday performance metric updates     |

### Message Types

#### Signal Event
```json
{
  "type": "signal",
  "event": "new",
  "data": {
    "id": "sig_20260418_mnq_002",
    "instrument": "MNQ",
    "strategy": "intraday_5m",
    "direction": "LONG",
    "confidence": 82,
    "timestamp": "2026-04-17T15:02:30Z",
    "context": { ... },
    "intelligence": { ... }
  }
}
```

Signal events: `new`, `update` (confidence/status change), `closed`, `expired`.

#### Market State Change
```json
{
  "type": "market_state",
  "event": "regime_change",
  "data": {
    "previous": "TRENDING",
    "current": "VOLATILE",
    "timestamp": "2026-04-17T14:58:00Z",
    "trigger": "VIX spike above 22"
  }
}
```

#### Risk Alert
```json
{
  "type": "risk_alert",
  "event": "news_suppression",
  "data": {
    "instruments_affected": ["MNQ", "MES"],
    "reason": "Breaking: Fed governor unscheduled remarks",
    "severity": "HIGH",
    "suppression_until": "2026-04-17T15:30:00Z",
    "timestamp": "2026-04-17T15:12:00Z"
  }
}
```

### Heartbeat

Server sends heartbeat every 30 seconds:
```json
{ "type": "heartbeat", "timestamp": "2026-04-17T15:00:30Z" }
```

Client must respond within 10 seconds or the connection is dropped:
```json
{ "type": "pong" }
```

### Reconnection

On disconnect, clients should implement exponential backoff:
- Initial: 1 second
- Max: 30 seconds
- Jitter: ±500ms
- After reconnect, re-subscribe to channels

The server maintains a 60-second message buffer per connection. On reconnect, the client can request missed messages:
```json
{
  "type": "replay",
  "since": "2026-04-17T15:10:00Z"
}
```

---

## Architecture

### Signal Enrichment Pipeline

```
TradingView Alert (webhook)
       │
       ▼
  Signal Ingestion (app.py /webhook)
       │
       ├── Raw signal parsed
       │
       ▼
  Enrichment Engine
       │
       ├── Cynthia  → session bias, confidence
       ├── Andres   → size recommendation, session config
       ├── Mila     → news state, suppression flags
       ├── Nieves   → risk status, circuit breaker state
       ├── Adrienne → options context (if applicable)
       ├── Pine     → regime, tone (from webhook state)
       │
       ▼
  Enriched Signal Object
       │
       ├──► Internal execution (Tradovate/Tradier)
       │
       ├──► Signal Store (SQLite: api_signals table)
       │
       └──► API Distribution Layer
              │
              ├── REST: available on next poll
              └── WebSocket: pushed to subscribers
                     │
                     ├── Tier filter (strip fields by tier)
                     └── Deliver to connected clients
```

### Implementation: `api_signals.py`

```python
class SignalAPI:
    def __init__(self, db, agents, config):
        """
        db: SQLite connection
        agents: dict of agent references
        config: API configuration (tiers, rate limits, keys)
        """
        self.db = db
        self.agents = agents
        self.config = config
        self.ws_connections = {}  # api_key -> [websocket connections]

    def enrich_signal(self, raw_signal: dict) -> dict:
        """
        Take a raw TradingView signal and enrich it with agent context.
        Returns the full enriched signal (Tier 3 level).
        Tier filtering happens at the delivery layer.
        """
        pass

    def store_signal(self, enriched_signal: dict) -> str:
        """Store enriched signal in api_signals table. Returns signal_id."""
        pass

    def filter_for_tier(self, signal: dict, tier: str) -> dict:
        """
        Strip fields based on subscriber tier.
        Tier 1: signal core only
        Tier 2: signal + context
        Tier 3: signal + context + intelligence
        """
        pass

    async def push_to_subscribers(self, signal: dict):
        """Push signal to all connected WebSocket subscribers with tier filtering."""
        pass

    def get_signals(self, filters: dict, tier: str) -> list:
        """Query signals from store with filters, tier-scoped."""
        pass

    def get_performance(self, filters: dict) -> dict:
        """Aggregate signal performance metrics."""
        pass

    def validate_api_key(self, key: str) -> dict:
        """Validate API key and return tier, rate limit info."""
        pass

    def check_rate_limit(self, key: str) -> bool:
        """Check and decrement rate limit for the API key."""
        pass
```

---

## Data Model

### `api_signals` Table

| Column                  | Type     | Description                              |
|-------------------------|----------|------------------------------------------|
| `id`                    | TEXT     | Signal ID (e.g., `sig_20260418_mnq_001`) |
| `instrument`            | TEXT     | Instrument code                          |
| `strategy`              | TEXT     | Strategy identifier                      |
| `direction`             | TEXT     | LONG / SHORT / FLAT                      |
| `confidence`            | INTEGER  | Raw confidence (0–100)                   |
| `risk_adjusted_confidence` | INTEGER | After risk/news/regime adjustment      |
| `status`                | TEXT     | ACTIVE / CLOSED / EXPIRED                |
| `timestamp`             | TEXT     | ISO 8601 signal generation time          |
| `expires_at`            | TEXT     | ISO 8601 expiration time                 |
| `closed_at`             | TEXT     | ISO 8601 close time (if closed)          |
| `regime`                | TEXT     | Market regime at signal time             |
| `tone`                  | TEXT     | Market tone at signal time               |
| `session_bias`          | TEXT     | Session directional bias                 |
| `bias_confidence`       | INTEGER  | Bias confidence score                    |
| `news_suppressed`       | BOOLEAN  | Whether news suppression was active      |
| `risk_flags`            | TEXT     | JSON array of active risk flags          |
| `econ_events`           | TEXT     | JSON array of upcoming econ events       |
| `analysis`              | TEXT     | Claude analysis narrative                |
| `session_guidance`      | TEXT     | JSON with S1/S2 guidance                 |
| `size_recommendation`   | TEXT     | FULL / HALF / QUARTER / OFF              |
| `options_context`       | TEXT     | JSON with IV rank, P/C ratio, sentiment  |
| `outcome`               | TEXT     | WIN / LOSS / SCRATCH (post-close)        |
| `created_at`            | TEXT     | Row creation timestamp                   |

### `api_subscribers` Table

| Column          | Type     | Description                              |
|-----------------|----------|------------------------------------------|
| `id`            | TEXT     | Account ID (e.g., `acct_abc123`)         |
| `email`         | TEXT     | Subscriber email                         |
| `api_key_hash`  | TEXT     | Hashed API key (never store plaintext)   |
| `api_key_prefix`| TEXT     | First 8 chars for display (e.g., `sk_ctx_...`) |
| `tier`          | TEXT     | basic / context / intelligence           |
| `status`        | TEXT     | active / suspended / cancelled           |
| `rate_limit`    | INTEGER  | Requests per minute                      |
| `ws_max`        | INTEGER  | Max WebSocket connections                |
| `created_at`    | TEXT     | Account creation timestamp               |
| `expires_at`    | TEXT     | Subscription expiration                  |

### `api_usage` Table

| Column          | Type     | Description                              |
|-----------------|----------|------------------------------------------|
| `id`            | INTEGER  | Auto-increment                           |
| `subscriber_id` | TEXT    | Foreign key to api_subscribers           |
| `endpoint`      | TEXT     | Endpoint called                          |
| `method`        | TEXT     | GET / WS                                 |
| `timestamp`     | TEXT     | Request timestamp                        |
| `response_code` | INTEGER  | HTTP status code                         |
| `latency_ms`    | INTEGER  | Response time in milliseconds            |

---

## Security

### API Key Management
- Keys are generated as `sk_{tier_prefix}_{random_32_chars}`
- Tier prefixes: `bas` (Basic), `ctx` (Context), `int` (Intelligence)
- Keys are hashed (SHA-256 + salt) before storage — plaintext shown once at creation
- Keys can be rotated via the subscriber dashboard
- Revoked keys return `401` immediately

### Rate Limiting
- Implemented via sliding window counter (Redis or in-memory)
- Rate limit headers included on every response
- Exceeding limit returns `429 Too Many Requests` with `Retry-After` header
- Persistent abuse triggers automatic key suspension

### IP Allowlisting (Optional)
- Subscribers can optionally restrict their API key to specific IP addresses
- Configured via subscriber dashboard
- Requests from non-allowlisted IPs return `403`

### Data Isolation
- Tier filtering happens at the response layer, never at the query layer
- All signals are stored at full fidelity internally
- The `filter_for_tier()` function strips fields before serialization
- No tier can access fields above its level, even with manipulated requests

---

## Error Responses

All errors follow a consistent format:

```json
{
  "error": {
    "code": "RATE_LIMIT_EXCEEDED",
    "message": "Rate limit of 120 requests per minute exceeded.",
    "retry_after": 12
  }
}
```

| HTTP Code | Error Code              | Description                        |
|-----------|-------------------------|------------------------------------|
| 400       | `INVALID_REQUEST`       | Malformed request or parameters    |
| 401       | `UNAUTHORIZED`          | Missing or invalid API key         |
| 403       | `FORBIDDEN`             | Tier insufficient for endpoint     |
| 403       | `IP_NOT_ALLOWED`        | Request from non-allowlisted IP    |
| 404       | `NOT_FOUND`             | Signal or resource not found       |
| 429       | `RATE_LIMIT_EXCEEDED`   | Too many requests                  |
| 500       | `INTERNAL_ERROR`        | Server error                       |
| 503       | `SERVICE_UNAVAILABLE`   | System in maintenance or degraded  |

---

## Latency Targets

| Path                          | Target     | Notes                             |
|-------------------------------|------------|-----------------------------------|
| REST signal query             | < 200ms    | SQLite indexed queries            |
| WebSocket signal push         | < 500ms    | From TradingView webhook receipt  |
| WebSocket priority (Tier 3)   | < 250ms    | Prioritized in push queue         |
| Market state update           | < 1s       | From regime/tone change detection |

---

## Monitoring & Observability

### Metrics to Track
- Requests per minute by tier, endpoint, and subscriber
- WebSocket connection count and message throughput
- Signal enrichment latency (webhook receipt → API availability)
- Error rate by endpoint and error code
- Subscriber churn and tier migration

### Health Endpoint

`GET /health` — unauthenticated, returns system status:

```json
{
  "status": "ok",
  "components": {
    "signal_pipeline": "ok",
    "websocket_server": "ok",
    "database": "ok",
    "agent_connectivity": {
      "cynthia": "ok",
      "andres": "ok",
      "nieves": "ok",
      "mila": "ok",
      "adrienne": "ok",
      "cathy": "ok"
    }
  },
  "last_signal": "2026-04-17T15:02:30Z",
  "uptime_seconds": 86423
}
```

---

## Integration with Existing Agents

| Agent    | API Contribution                                      | Trigger                           |
|----------|-------------------------------------------------------|-----------------------------------|
| Cynthia  | Session bias, confidence, briefing narrative          | Morning briefing generation       |
| Andres   | Size recommendation, session config context           | Pre-session config run            |
| Nieves   | Risk flags, circuit breaker status, suppression state | Continuous (5s monitoring)        |
| Mila     | News suppression flags, breaking news context         | Continuous (30s polling)          |
| Adrienne | Options context (IV rank, Greeks, sentiment)          | On-demand via webhook             |
| Cathy    | Signal outcome grading (WIN/LOSS/SCRATCH)             | EoD reconciliation                |
| Lucas    | Admin: subscriber management, API key ops             | On-demand                         |

---

## Build Dependencies

- Flask REST routes (extend existing `app.py`)
- WebSocket server (flask-socketio or standalone via `websockets` library)
- API key generation and validation module
- Rate limiting middleware
- Signal enrichment pipeline (new module: `api_signals.py`)
- Subscriber management (new module: `api_subscribers.py`)
- Database migrations for `api_signals`, `api_subscribers`, `api_usage` tables

### Suggested Build Order

1. `api_signals.py` — signal enrichment + storage + tier filtering
2. REST endpoints — `/signals/latest`, `/signals/history`, `/signals/{id}`
3. API key auth middleware + rate limiting
4. `/market/state` and `/market/briefing` endpoints (Tier 2+)
5. `/signals/performance` endpoint
6. WebSocket server — auth, subscribe, push
7. Signal pipeline integration — hook into existing webhook handler
8. `/account` endpoint + subscriber management
9. Priority WebSocket routing for Tier 3
10. Monitoring, health endpoint, usage logging

---

## Broker Partnership & Execution Routing

### Partnership Model

SSMB operates as an **Introducing Broker (IB)** or **referral partner**, routing subscriber order flow to a partner broker in exchange for a per-contract commission rebate. The API delivers the signal; the broker handles execution, custody, and regulatory compliance.

```
Subscriber receives signal (API/WebSocket)
       │
       ▼
  "Execute" action in subscriber UI
       │
       ▼
  SSMB Execution Router
       │
       ├── Attach attribution (subscriber_id, signal_id, partner_code)
       │
       ▼
  Partner Broker API
       │
       ├── Order placed in subscriber's brokerage account
       ├── Fill confirmation returned
       │
       ▼
  SSMB records fill attribution
       │
       ├── broker_fills table (signal_id ↔ fill linkage)
       └── Commission accrual logged
```

### Integration Models

#### Option A — Introducing Broker (IB) Agreement
- SSMB registered as IB with partner broker
- Subscribers open brokerage accounts under SSMB's IB code
- All trading activity in those accounts generates commission rebate to SSMB
- Broker handles KYC, compliance, margin, custody
- SSMB handles signal delivery and subscriber experience
- **Revenue**: Per-contract rebate on every fill (typical: $0.10–$0.50/contract for micros)

#### Option B — Affiliate / Referral Program
- Lighter regulatory footprint than IB
- Subscriber clicks referral link → opens broker account with tracking code
- SSMB earns rebate on trading activity from referred accounts
- Less control over execution UX, but faster to launch
- **Revenue**: Per-contract rebate or flat monthly per-active-account fee

#### Option C — White-Label Execution (Future)
- Broker provides execution infrastructure as API
- Trading happens inside the SSMB UI — subscriber never leaves the platform
- Deepest integration, highest margin, highest regulatory complexity
- **Revenue**: Full spread on commissions minus broker infrastructure fee

**Recommended launch path**: Start with Option A (IB) for a single broker partner, prove volume and conversion metrics, then negotiate better rates or explore Option C.

### Execution Routing API

#### `POST /execute`

Routes a signal-based order to the partner broker. Available at all tiers for broker-linked accounts.

**Request:**
```json
{
  "signal_id": "sig_20260418_mnq_001",
  "instrument": "MNQ",
  "direction": "LONG",
  "quantity": 2,
  "order_type": "MARKET",
  "broker_account_id": "brk_sub_789"
}
```

**Response:**
```json
{
  "execution": {
    "id": "exec_20260418_001",
    "signal_id": "sig_20260418_mnq_001",
    "status": "FILLED",
    "instrument": "MNQ",
    "direction": "LONG",
    "quantity": 2,
    "fill_price": 21452.50,
    "commission": 1.04,
    "ssmb_rebate": 0.40,
    "timestamp": "2026-04-17T14:32:18Z",
    "broker_order_id": "BRK-9928471"
  }
}
```

#### `GET /executions`

Returns execution history for the subscriber, with signal attribution.

#### `GET /executions/summary`

Returns aggregate execution metrics — total contracts, total commissions, signal-to-execution conversion rate.

### Attribution & Tracking

Every execution is linked back to the originating signal for revenue attribution and performance measurement.

#### `broker_fills` Table

| Column            | Type     | Description                                |
|-------------------|----------|--------------------------------------------|
| `id`              | TEXT     | Execution ID                               |
| `subscriber_id`   | TEXT     | Foreign key to api_subscribers             |
| `signal_id`       | TEXT     | Foreign key to api_signals                 |
| `broker_account_id`| TEXT    | Subscriber's broker account                |
| `instrument`      | TEXT     | Instrument traded                          |
| `direction`       | TEXT     | LONG / SHORT                               |
| `quantity`        | INTEGER  | Contracts filled                           |
| `fill_price`      | REAL     | Execution price                            |
| `commission`      | REAL     | Total commission charged to subscriber     |
| `ssmb_rebate`     | REAL     | SSMB's commission rebate                   |
| `broker_order_id` | TEXT     | Broker's internal order ID                 |
| `timestamp`       | TEXT     | Fill timestamp                             |
| `attributed`      | BOOLEAN  | Whether rebate has been reconciled/paid    |

#### `commission_ledger` Table

| Column            | Type     | Description                                |
|-------------------|----------|--------------------------------------------|
| `id`              | INTEGER  | Auto-increment                             |
| `period`          | TEXT     | Monthly period (e.g., `2026-04`)           |
| `total_contracts` | INTEGER  | Total contracts routed                     |
| `total_commission`| REAL     | Total subscriber commissions               |
| `ssmb_rebate`     | REAL     | Total SSMB rebate earned                   |
| `broker_paid`     | BOOLEAN  | Whether broker has settled                 |
| `settled_at`      | TEXT     | Settlement timestamp                       |

### Broker-Subsidized Free Tier

With a broker partnership in place, Tier 1 (Basic) can be offered **free** — the commission rebate from routed executions subsidizes signal delivery. This creates a powerful acquisition funnel:

```
Free signals (Tier 1) → Subscriber opens broker account → Trades on signals
       │                                                        │
       ├── Conversion to Tier 2/3 (subscription revenue)        │
       └── Commission rebate on every fill (broker revenue) ◄───┘
```

---

## Revenue Model (Sample Projections)

> **Disclaimer**: All numbers below are illustrative projections for planning purposes only. Actual revenue depends on subscriber acquisition, conversion rates, trading activity, broker terms, and market conditions.

### Assumptions

| Variable                        | Conservative    | Moderate        | Aggressive      |
|---------------------------------|-----------------|-----------------|-----------------|
| Total subscribers (Month 12)    | 200             | 1,000           | 5,000           |
| Tier 1 (Free/Basic) %          | 70%             | 65%             | 60%             |
| Tier 2 (Context) %             | 20%             | 25%             | 25%             |
| Tier 3 (Intelligence) %        | 10%             | 10%             | 15%             |
| Tier 2 monthly price            | $49             | $49             | $49             |
| Tier 3 monthly price            | $149            | $149            | $149            |
| Broker-linked accounts %       | 40%             | 50%             | 60%             |
| Avg contracts/day (active acct) | 4               | 6               | 8               |
| Trading days/month              | 21              | 21              | 21              |
| SSMB rebate per contract        | $0.15           | $0.25           | $0.35           |

### Monthly Subscription Revenue

| Tier          | Conservative         | Moderate              | Aggressive             |
|---------------|----------------------|-----------------------|------------------------|
| Tier 1 (Free) | 140 × $0 = $0       | 650 × $0 = $0        | 3,000 × $0 = $0       |
| Tier 2        | 40 × $49 = $1,960   | 250 × $49 = $12,250  | 1,250 × $49 = $61,250 |
| Tier 3        | 20 × $149 = $2,980  | 100 × $149 = $14,900 | 750 × $149 = $111,750 |
| **Subtotal**  | **$4,940/mo**        | **$27,150/mo**        | **$173,000/mo**        |

### Monthly Commission Rebate Revenue

| Metric                | Conservative         | Moderate              | Aggressive             |
|-----------------------|----------------------|-----------------------|------------------------|
| Broker-linked accounts| 200 × 40% = 80      | 1,000 × 50% = 500   | 5,000 × 60% = 3,000  |
| Contracts/month       | 80 × 4 × 21 = 6,720 | 500 × 6 × 21 = 63,000| 3,000 × 8 × 21 = 504,000|
| Rebate revenue        | 6,720 × $0.15 = **$1,008** | 63,000 × $0.25 = **$15,750** | 504,000 × $0.35 = **$176,400** |

### Total Monthly Revenue

| Stream              | Conservative | Moderate    | Aggressive   |
|---------------------|-------------|-------------|--------------|
| Subscriptions       | $4,940      | $27,150     | $173,000     |
| Commission rebates  | $1,008      | $15,750     | $176,400     |
| **Total monthly**   | **$5,948**  | **$42,900** | **$349,400** |
| **Total annual**    | **$71,376** | **$514,800**| **$4,192,800**|

### Revenue Mix Evolution

At scale, the commission rebate becomes the dominant revenue stream — it grows with trading activity, not just subscriber count:

| Phase         | Subscribers | Sub Rev %  | Comm Rev % | Monthly Total |
|---------------|-------------|------------|------------|---------------|
| Launch (M1-3) | 50-200      | ~80%       | ~20%       | $2K-$6K       |
| Growth (M4-8) | 200-1,000   | ~60%       | ~40%       | $15K-$43K     |
| Scale (M9-12) | 1,000-5,000 | ~45%       | ~55%       | $43K-$350K    |
| Mature (Y2+)  | 5,000+      | ~30%       | ~70%       | $350K+        |

### Unit Economics

| Metric                                | Value                          |
|---------------------------------------|--------------------------------|
| Customer Acquisition Cost (CAC)       | Target: < $50 (content + SEO)  |
| Lifetime Value — Tier 2 (12mo)        | $588 sub + ~$189 comm = **$777** |
| Lifetime Value — Tier 3 (12mo)        | $1,788 sub + ~$189 comm = **$1,977** |
| LTV — Free tier (broker-linked, 12mo) | $0 sub + ~$189 comm = **$189**  |
| LTV:CAC ratio (Tier 2)               | ~15:1                          |
| LTV:CAC ratio (Tier 3)               | ~40:1                          |
| Marginal cost per subscriber          | ~$2/mo (API compute + Claude calls) |
| Gross margin                          | ~90%+ (software + data, no COGS) |

### Cost Structure (Estimated Monthly at Moderate Scale)

| Cost Item                      | Monthly Estimate |
|--------------------------------|-----------------|
| Render hosting (scaled)        | $50-$200        |
| Claude API calls               | $200-$500       |
| TradingView (data)             | $30             |
| RapidAPI / data feeds          | $50-$100        |
| Domain + infrastructure        | $20             |
| **Total operating cost**       | **$350-$850**   |
| **Gross margin at $42.9K rev** | **~98%**        |

### Revenue Accelerators

- **Tiered broker rebates**: Negotiate volume tiers — $0.15 at < 10K contracts/mo, $0.25 at 10-50K, $0.35 at 50K+
- **Multi-broker partnerships**: Add a second broker partner for options (Tradier, tastytrade) — separate rebate stream
- **Annual subscription discounts**: Offer 2 months free on annual plans to improve cash flow predictability
- **Data licensing**: License the enriched signal dataset to quant funds or research firms (separate agreement)
- **Enterprise tier**: Custom integration + dedicated support for prop desks — $500-$2,000/mo

---

## Regulatory Considerations

> **Note**: This section outlines areas to discuss with a securities attorney. SSMB does not provide legal advice.

| Structure                  | Likely Registration           | Complexity | Notes                                    |
|----------------------------|-------------------------------|------------|------------------------------------------|
| Signal provider (no execution) | May qualify as publisher    | Low        | First Amendment protections; no fiduciary duty |
| Introducing Broker (IB)   | FINRA Series 57 or broker-dealer registration | Medium | Required if routing orders or sharing commissions |
| Investment Advisor (RIA)   | SEC or state registration     | High       | Triggered by personalized advice; tiered signals may not qualify |
| Affiliate / Referral       | Depends on broker program     | Low        | Some brokers handle compliance for referral partners |

**Key questions for counsel:**
- Does tier-based signal delivery constitute "investment advice" under the Investment Advisers Act?
- Does the commission rebate structure require broker-dealer registration?
- What disclosures are required for the performance endpoint?
- Does the "Execute" button in the subscriber UI create an agency relationship?
- State-level registration requirements based on subscriber locations?

---

## Future Enhancements

- **Subscriber dashboard**: Self-serve portal for key management, usage analytics, tier upgrades
- **Backtesting API**: `POST /backtest` — run signal history against custom parameters
- **Alerting**: Subscriber-configured alerts (e.g., "notify me on regime change to VOLATILE")
- **Bulk export**: CSV/JSON download of historical signals for research
- **SDKs**: Python and JavaScript client libraries
- **Webhook delivery**: Optional push-to-URL for subscribers who prefer webhooks over WebSocket
- **Strategy-specific subscriptions**: Subscribe to signals from specific strategies only
- **Paper trading mode**: Simulated execution against live signals for subscriber evaluation
