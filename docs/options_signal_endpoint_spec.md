# `/options-signal` Flask Endpoint — Technical Specification
**SSMB Options Intelligence Agent — API Layer**
Version: 1.0 | Status: Ready for Implementation

---

## Purpose

Receive Pine Script webhook alerts for options signals, invoke the Options
Intelligence Agent, and return the structured recommendation. Acts as the
entry point for the entire options agent pipeline.

---

## Location

Add to existing `app.py`. No new file required.

---

## Endpoint

| Property | Value |
|---|---|
| Route | `/options-signal` |
| Method | `POST` |
| Content-Type | `application/json` |
| Auth | Shared secret header (see Security section) |

---

## Dependencies

The following must be imported in `app.py`:

```python
from options_agent import run_options_agent
```

---

## Environment Variables

| Variable | Description |
|---|---|
| `OPTIONS_WEBHOOK_SECRET` | Shared secret for request validation |

---

## Request

### Headers

```
Content-Type: application/json
X-Webhook-Secret: <OPTIONS_WEBHOOK_SECRET>
```

### Body

Pine Script fires this JSON payload on signal:

```json
{
    "ticker":           "SPY",
    "side":             "BUY",
    "option_type":      "CALL",
    "entry":            512.0,
    "stop":             508.5,
    "target1":          517.25,
    "target2":          520.75,
    "suggested_strike": 512,
    "delta_tier":       "ATM",
    "dte_min":          30,
    "dte_max":          45,
    "vol_regime":       "Expanding",
    "signal_strength":  4,
    "volume":           98234521,
    "time":             1748000000,
    "interval":         "240"
}
```

---

## Implementation

```python
@app.route("/options-signal", methods=["POST"])
def options_signal():
    # ── 1. Secret validation ──────────────────────────────────────────
    secret = os.environ.get("OPTIONS_WEBHOOK_SECRET")
    if secret:
        incoming = request.headers.get("X-Webhook-Secret", "")
        if incoming != secret:
            logger.warning("Options signal rejected — invalid secret")
            return jsonify({"error": "Unauthorized"}), 401

    # ── 2. Parse body ─────────────────────────────────────────────────
    payload = request.get_json(silent=True)
    if not payload:
        logger.warning("Options signal rejected — empty or invalid JSON body")
        return jsonify({"error": "Invalid JSON body"}), 400

    # ── 3. Required field validation ──────────────────────────────────
    required_fields = [
        "ticker", "side", "option_type", "entry", "stop",
        "target1", "target2", "suggested_strike", "delta_tier",
        "dte_min", "dte_max", "vol_regime", "signal_strength"
    ]
    missing = [f for f in required_fields if f not in payload]
    if missing:
        logger.warning(f"Options signal rejected — missing fields: {missing}")
        return jsonify({"error": f"Missing fields: {missing}"}), 400

    # ── 4. Ticker validation ──────────────────────────────────────────
    ticker = payload.get("ticker", "").upper()
    if ticker not in ["SPY", "QQQ", "DIA"]:
        logger.warning(f"Options signal rejected — unsupported ticker: {ticker}")
        return jsonify({"error": f"Unsupported ticker: {ticker}"}), 400

    # ── 5. Run agent ──────────────────────────────────────────────────
    logger.info(f"Options signal received — {ticker} {payload.get('option_type')} "
                f"strength={payload.get('signal_strength')}")

    result = run_options_agent(payload)

    if result is None:
        logger.error(f"Options agent returned None for {ticker}")
        return jsonify({"error": "Agent failed to produce recommendation"}), 500

    logger.info(f"Options agent completed — {ticker} "
                f"strike={result.get('recommended_strike')} "
                f"expiry={result.get('recommended_expiry')} "
                f"confidence={result.get('confidence')}")

    return jsonify(result), 200
```

---

## Response

### 200 OK — Successful recommendation

```json
{
    "ticker":                "SPY",
    "option_type":           "CALL",
    "recommended_strike":    513.0,
    "recommended_expiry":    "2025-06-20",
    "dte":                   34,
    "delta":                 0.48,
    "iv":                    0.214,
    "iv_rank":               32.4,
    "mid":                   4.16,
    "spread_pct":            0.029,
    "open_interest":         18400,
    "rationale":             "Selected 513 strike at 0.48 delta — near ATM with strong liquidity...",
    "risk_notes":            "IV rank is moderate; premium is fairly priced. Watch for Fed...",
    "confidence":            "high",
    "pine_suggested_strike": 512.0
}
```

### Error Responses

| Status | Condition | Body |
|---|---|---|
| 400 | Invalid/empty JSON body | `{"error": "Invalid JSON body"}` |
| 400 | Missing required fields | `{"error": "Missing fields: [...]"}` |
| 400 | Unsupported ticker | `{"error": "Unsupported ticker: XYZ"}` |
| 401 | Invalid webhook secret | `{"error": "Unauthorized"}` |
| 500 | Agent returned None | `{"error": "Agent failed to produce recommendation"}` |

---

## Security

### Shared Secret Validation

Pine Script sends the secret in the `X-Webhook-Secret` header. Set the same
value in both:

- TradingView alert webhook header configuration
- Render environment variable `OPTIONS_WEBHOOK_SECRET`

If `OPTIONS_WEBHOOK_SECRET` is not set in the environment, the endpoint skips
validation and accepts all requests. This allows local development without
needing the secret configured. Always set it in production (Render).

### TradingView Webhook Header Configuration

In the TradingView alert dialog, set the webhook URL and add the header:

```
https://ssmb-o8kl.onrender.com/options-signal
```

Header (in TradingView alert message or via supported header config):
```
X-Webhook-Secret: <your-secret>
```

Note: TradingView does not natively support custom headers on webhooks.
As a fallback, embed the secret in the JSON payload instead:

```json
{
    "secret": "{{OPTIONS_WEBHOOK_SECRET}}",
    "ticker": "{{ticker}}",
    ...
}
```

And validate via `payload.get("secret")` in the endpoint instead of the header.

---

## Logging

All log lines should include enough context to trace a signal end-to-end.

| Level | Message |
|---|---|
| `INFO` | Signal received — ticker, option_type, signal_strength |
| `INFO` | Agent completed — ticker, strike, expiry, confidence |
| `WARNING` | Rejected request — reason (missing fields, bad ticker, bad secret) |
| `ERROR` | Agent returned None — ticker |

---

## Testing

### Local curl test (no secret set):

```bash
curl -X POST http://localhost:5000/options-signal \
  -H "Content-Type: application/json" \
  -d '{
    "ticker": "SPY",
    "side": "BUY",
    "option_type": "CALL",
    "entry": 512.0,
    "stop": 508.5,
    "target1": 517.25,
    "target2": 520.75,
    "suggested_strike": 512,
    "delta_tier": "ATM",
    "dte_min": 30,
    "dte_max": 45,
    "vol_regime": "Expanding",
    "signal_strength": 4,
    "volume": 98234521,
    "time": 1748000000,
    "interval": "240"
  }'
```

### Expected local response:
- `200` with full recommendation JSON if `ANTHROPIC_API_KEY` is set
- `500` with error message if Claude API is unavailable
- `400` if required fields are missing

---

## Build Order

This endpoint should be added to `app.py` **after** both `options_data.py` and
`options_agent.py` are complete and individually tested.

Suggested validation sequence before wiring to TradingView:
1. Test `options_data.get_snapshot("SPY", "call", 30, 45)` in isolation
2. Test `run_options_agent(sample_payload)` with a hardcoded payload
3. Test the Flask endpoint via curl locally
4. Deploy to Render and test with curl against production URL
5. Wire TradingView Pine Script alert to production webhook URL

---

## Notes

- This endpoint is **fire-and-wait** — Pine alerts are infrequent (4H bar close),
  so synchronous execution is fine. No async or queue needed in v1.
- Render free tier spins down after inactivity. UptimeRobot ping (pending setup)
  will prevent cold starts causing missed signals.
- The endpoint does not write to SQLite in v1. Performance tracking of
  recommendations is a v2 concern.
- One Pine Script alert fires per signal — no deduplication logic needed.
