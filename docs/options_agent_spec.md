# `options_agent.py` — Technical Specification
**SSMB Options Intelligence Agent — Reasoning Layer**
Version: 1.0 | Status: Ready for Implementation

---

## Purpose

Consume a Pine Script webhook payload and a live options chain snapshot
(from `options_data.py`) to produce a structured, Claude-powered strike/DTE
recommendation. Routes the final recommendation to Discord `#options-alerts`.

---

## Location

```
ssmb/
└── options_agent.py
```

---

## Dependencies

```
anthropic>=0.25.0
requests
logging
json
os
```

`options_data` module must be present and functional before this module is built.

---

## Constants

```python
CLAUDE_MODEL       = "claude-opus-4-5-20251101"  # Or latest Sonnet — confirm in env
MAX_TOKENS         = 1024
MIN_OPEN_INTEREST  = 500       # Filter chain before sending to agent
MIN_DELTA_CALL     = 0.20      # Exclude deep OTM calls
MAX_DELTA_CALL     = 0.70      # Exclude deep ITM calls
MIN_DELTA_PUT      = -0.70     # Exclude deep ITM puts (delta is negative)
MAX_DELTA_PUT      = -0.20     # Exclude deep OTM puts
MAX_CONTRACTS_IN_PROMPT = 20   # Cap chain rows sent to Claude to manage token usage
```

---

## Environment Variables

| Variable | Description |
|---|---|
| `ANTHROPIC_API_KEY` | Claude API key |
| `DISCORD_WEBHOOK_OPTIONS` | Discord webhook URL for `#options-alerts` |

---

## Public API

### `run_options_agent(payload: dict) -> dict | None`

Top-level function. Called by the `/options-signal` Flask endpoint in `app.py`.

**Parameters:**
- `payload` (dict): Parsed JSON from Pine Script webhook alert.

**Expected payload fields (from Pine Script alert JSON):**
```python
{
    "ticker":           str,   # "SPY", "QQQ", or "DIA"
    "side":             str,   # "BUY" or "SELL"
    "option_type":      str,   # "CALL" or "PUT"
    "entry":            float, # Underlying price at signal
    "stop":             float,
    "target1":          float,
    "target2":          float,
    "suggested_strike": float, # Pine Script geometric suggestion
    "delta_tier":       str,   # "ATM", "Slight OTM", or "OTM"
    "dte_min":          int,   # Default 30
    "dte_max":          int,   # Default 45
    "vol_regime":       str,   # "Expanding" or "Contracting"
    "signal_strength":  int,   # 1–4
    "volume":           float,
    "time":             int,   # Unix timestamp from Pine
    "interval":         str    # "240" (4H)
}
```

**Behaviour:**
1. Validates `ticker` is supported. Returns `None` and logs error if not.
2. Calls `options_data.get_snapshot()` with ticker, option_type, dte_min, dte_max.
3. Returns `None` and logs warning if snapshot is `None` or chain is empty.
4. Calls `_prepare_chain_for_prompt()` to filter and truncate chain.
5. Builds system prompt and user prompt via `_build_prompt()`.
6. Calls Claude API via `_call_claude()`.
7. Parses JSON response via `_parse_response()`.
8. Calls `send_options_alert()` to post to Discord.
9. Returns the parsed recommendation dict.

**Returns:**
```python
{
    "ticker":               str,
    "option_type":          str,
    "recommended_strike":   float,
    "recommended_expiry":   str,    # "YYYY-MM-DD"
    "dte":                  int,
    "delta":                float,
    "iv":                   float,
    "iv_rank":              float,
    "mid":                  float,  # Option mid price
    "spread_pct":           float,
    "open_interest":        int,
    "rationale":            str,    # Claude's plain-English explanation
    "risk_notes":           str,    # Warnings or cautions
    "confidence":           str,    # "high", "medium", or "low"
    "pine_suggested_strike": float  # Original Pine suggestion for comparison
}
```

Returns `None` on any unrecoverable failure.

---

### `_prepare_chain_for_prompt(chain, option_type) -> list[dict]`

Filters and truncates the chain before sending to Claude.

**Filtering:**
- Remove contracts where `delta` is `None`
- Remove contracts where `open_interest < MIN_OPEN_INTEREST`
- For calls: keep only contracts where `MIN_DELTA_CALL <= delta <= MAX_DELTA_CALL`
- For puts: keep only contracts where `MIN_DELTA_PUT <= delta <= MAX_DELTA_PUT`
- Sort by `abs(delta - 0.35)` ascending (bias toward liquid near-the-money strikes)
- Truncate to `MAX_CONTRACTS_IN_PROMPT` rows

**Returns:** Filtered, sorted, truncated list of contract dicts.

---

### `_build_prompt(payload, snapshot, filtered_chain) -> tuple[str, str]`

Constructs the system prompt and user prompt for the Claude API call.

**Returns:** `(system_prompt, user_prompt)`

**System prompt:**
```
You are an options trading assistant for the SSMB trading system. Your job is to
recommend the best strike and expiration for a directional options trade given a
momentum signal and live chain data.

You must respond ONLY with a valid JSON object. No preamble, no explanation outside
the JSON, no markdown code fences.

The JSON must match this exact schema:
{
  "recommended_strike": <float>,
  "recommended_expiry": "<YYYY-MM-DD>",
  "dte": <int>,
  "delta": <float>,
  "iv": <float>,
  "mid": <float>,
  "spread_pct": <float>,
  "open_interest": <int>,
  "rationale": "<string — 2-3 sentences explaining the selection>",
  "risk_notes": "<string — key risks or cautions for this trade>",
  "confidence": "<high|medium|low>"
}
```

**User prompt — include the following sections:**

1. **Signal context** — from Pine payload:
   - Ticker, direction (CALL/PUT), signal strength (1–4 stars)
   - Entry price, stop, target1, target2
   - Vol regime (Expanding/Contracting)
   - Pine Script's geometric strike suggestion and delta tier
   - DTE window requested (dte_min to dte_max)

2. **Market vol context** — from snapshot:
   - Current spot price
   - IV rank (0–100) and percentile
   - Current HV vs mean HV
   - Interpretation guidance: IV rank < 30 = cheap premium (buying favourable),
     IV rank > 70 = expensive premium (consider spreads), 30–70 = neutral

3. **Options chain** — filtered_chain formatted as a compact table:
   ```
   strike | expiry     | dte | delta | iv    | mid  | spread_pct | OI
   510    | 2025-06-20 | 34  | 0.48  | 0.214 | 4.16 | 0.029      | 18400
   ...
   ```

4. **Instructions to Claude:**
   - Select the contract that best expresses the directional view
   - Prefer delta 0.35–0.50 for directional trades (reasonable leverage + probability)
   - Prefer OI > 1000 and spread_pct < 0.05 for liquidity
   - If vol regime is Expanding, slightly higher delta (0.45–0.55) is acceptable
   - If vol regime is Contracting, prefer closer to 0.35 delta (more defined risk)
   - Prefer expirations with highest OI (standard monthly expirations)
   - Flag if IV rank > 70 (overpaying for premium)
   - Compare recommendation to Pine's geometric suggestion and note any difference

---

### `_call_claude(system_prompt, user_prompt) -> str | None`

Calls the Anthropic Claude API.

**Implementation:**
```python
client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

message = client.messages.create(
    model=CLAUDE_MODEL,
    max_tokens=MAX_TOKENS,
    system=system_prompt,
    messages=[{"role": "user", "content": user_prompt}]
)

return message.content[0].text
```

Returns `None` on API failure. Log the error with full exception.

---

### `_parse_response(raw_response) -> dict | None`

Parses the Claude API response into a structured dict.

**Implementation:**
- Strip any accidental markdown fences (` ```json `, ` ``` `)
- Parse with `json.loads()`
- Validate that all required keys are present
- Return `None` and log warning if parsing fails

**Required keys:**
`recommended_strike`, `recommended_expiry`, `dte`, `delta`, `iv`, `mid`,
`spread_pct`, `open_interest`, `rationale`, `risk_notes`, `confidence`

---

### `send_options_alert(payload, recommendation, snapshot) -> bool`

Posts the recommendation to Discord `#options-alerts`.

**Discord message format:**

```
📊 OPTIONS SIGNAL — {TICKER} {OPTION_TYPE}

Signal Strength: ★★★★ ({signal_strength}/4)
Direction: {side} | Vol Regime: {vol_regime}
Underlying: ${spot:.2f}

🎯 Recommendation
Strike:     {recommended_strike}
Expiry:     {recommended_expiry} ({dte} DTE)
Delta:      {delta:.2f}
Mid Price:  ${mid:.2f}
IV:         {iv*100:.1f}%
IV Rank:    {iv_rank:.0f}/100
OI:         {open_interest:,}
Spread:     {spread_pct*100:.1f}%

📐 Pine Suggested: {pine_suggested_strike} ({delta_tier})

💬 Rationale
{rationale}

⚠️ Risk Notes
{risk_notes}

Confidence: {confidence_emoji} {confidence.upper()}
```

Confidence emoji mapping: `high` → ✅, `medium` → ⚠️, `low` → 🔴

**Returns:** `True` on success, `False` on failure. Log on failure, do not raise.

---

## Flask Endpoint

Add to `app.py`:

```python
@app.route("/options-signal", methods=["POST"])
def options_signal():
    try:
        payload = request.get_json()
        if not payload:
            return jsonify({"error": "No payload"}), 400

        result = run_options_agent(payload)

        if result is None:
            return jsonify({"error": "Agent failed"}), 500

        return jsonify(result), 200

    except Exception as e:
        logger.error(f"Options signal endpoint error: {e}")
        return jsonify({"error": str(e)}), 500
```

---

## Error Handling

| Scenario | Behaviour |
|---|---|
| Unsupported ticker | Log error, return `None` |
| `get_snapshot()` returns `None` | Log warning, return `None` |
| Chain empty after filtering | Log warning, return `None` |
| Claude API failure | Log error with exception, return `None` |
| JSON parse failure | Log warning with raw response, return `None` |
| Discord post failure | Log warning, do not fail the agent — return recommendation |
| Missing required JSON keys | Log warning, return `None` |

---

## Logging

Use `logging.getLogger(__name__)`.

| Level | When |
|---|---|
| `INFO` | Agent run started (ticker, direction), recommendation produced |
| `WARNING` | Empty chain, parse failure, Discord failure |
| `ERROR` | API key missing, Claude API exception, unhandled exception |
| `DEBUG` | Full prompt sent to Claude, raw response received |

---

## Data Flow

```
Pine Script (4H chart)
    │
    │  Webhook JSON
    ▼
/options-signal  (app.py)
    │
    ▼
run_options_agent(payload)
    │
    ├─► options_data.get_snapshot()  ──► yfinance + Black-Scholes
    │
    ├─► _prepare_chain_for_prompt()  ──► filter + truncate
    │
    ├─► _build_prompt()              ──► system + user prompt
    │
    ├─► _call_claude()               ──► Anthropic API
    │
    ├─► _parse_response()            ──► structured dict
    │
    └─► send_options_alert()         ──► Discord #options-alerts
```

---

## Build Order

This module depends on `options_data.py` being complete and tested first.

Suggested implementation order:
1. `_prepare_chain_for_prompt()` — pure filtering logic, easy to unit test
2. `_build_prompt()` — string construction, verify output looks correct
3. `_call_claude()` — wire API, test with hardcoded prompt first
4. `_parse_response()` — test with sample Claude responses
5. `send_options_alert()` — test against Discord webhook directly
6. `run_options_agent()` — integrate all steps
7. Flask endpoint in `app.py`

---

## Notes

- `options_agent.py` is **stateless** — no SQLite writes in v1.
- Performance tracking (logging outcomes per recommendation) is a v2 concern.
- The Pine Script already fires one alert per signal at 4H bar close —
  no additional deduplication needed at this layer.
- Discord channel: `#options-alerts` (existing channel in SSMB Discord).
- Do not auto-execute trades. This agent is advisory only — human approval required.
