# `options_data.py` — Technical Specification
**SSMB Options Intelligence Agent — Data Layer**
Version: 1.1 | Status: Ready for Implementation

---

## Purpose

Fetch live options chain data for SPY, QQQ, and DIA via the Tradier API, including
real Greeks returned directly from the feed. Serves as the data layer for the Options
Intelligence Agent (`options_agent.py`). Read-only — no state, no DB writes.

---

## Location

```
ssmb/
└── options_data.py
```

---

## Dependencies

```
requests
numpy
```

No Black-Scholes computation needed — Greeks are returned directly by Tradier.
`numpy` is used only for IV rank calculation (rolling HV).

---

## Environment Variables

```
TRADIER_API_TOKEN=<your_token>
TRADIER_BASE_URL=https://api.tradier.com   # Production
                                            # https://sandbox.tradier.com for testing
```

Read via `os.environ`. Raise `RuntimeError` at module load if `TRADIER_API_TOKEN`
is not set.

---

## Constants

```python
SUPPORTED_TICKERS = ["SPY", "QQQ", "DIA"]
MAX_SPREAD_PCT    = 0.15    # Filter contracts with bid/ask spread > 15%
IV_RANK_WINDOW    = 252     # Trading days for IV rank calculation
```

---

## Tradier API Reference

### Base Headers (all requests)

```python
headers = {
    "Authorization": f"Bearer {TRADIER_API_TOKEN}",
    "Accept": "application/json"
}
```

### Endpoint 1 — Get Expirations

```
GET {TRADIER_BASE_URL}/v1/markets/options/expirations
    ?symbol=SPY
    &includeAllRoots=true
    &strikes=false
```

**Response shape:**
```json
{
  "expirations": {
    "date": ["2025-05-16", "2025-05-23", "2025-06-20", ...]
  }
}
```

### Endpoint 2 — Get Options Chain

```
GET {TRADIER_BASE_URL}/v1/markets/options/chains
    ?symbol=SPY
    &expiration=2025-06-20
    &greeks=true
```

**Response shape:**
```json
{
  "options": {
    "option": [
      {
        "symbol": "SPY250620C00512000",
        "description": "SPY Jun 20 2025 $512.00 Call",
        "option_type": "call",
        "strike": 512.0,
        "expiration_date": "2025-06-20",
        "bid": 4.10,
        "ask": 4.22,
        "last": 4.15,
        "volume": 8420,
        "open_interest": 18400,
        "implied_volatility": 0.214,
        "greeks": {
          "delta": 0.48,
          "gamma": 0.012,
          "theta": -0.043,
          "vega": 0.31,
          "rho": 0.09,
          "phi": -0.08,
          "mid_iv": 0.213,
          "bid_iv": 0.211,
          "ask_iv": 0.215,
          "smv_vol": 0.212
        }
      }
    ]
  }
}
```

### Endpoint 3 — Get Quote (spot price)

```
GET {TRADIER_BASE_URL}/v1/markets/quotes
    ?symbols=SPY
    &greeks=false
```

**Response shape:**
```json
{
  "quotes": {
    "quote": {
      "symbol": "SPY",
      "last": 512.34,
      "bid": 512.33,
      "ask": 512.35
    }
  }
}
```

### Endpoint 4 — Get Historical Prices (for IV rank)

```
GET {TRADIER_BASE_URL}/v1/markets/history
    ?symbol=SPY
    &interval=daily
    &start=2024-01-01
    &end=2025-04-17
```

---

## Public API

### `get_snapshot(ticker, option_type, dte_min, dte_max) -> dict | None`

Top-level function called by the agent. Orchestrates all other functions.

**Parameters:**
- `ticker` (str): Must be in `SUPPORTED_TICKERS`. Raises `ValueError` otherwise.
- `option_type` (str): `"call"` or `"put"` (case-insensitive).
- `dte_min` (int): Minimum days to expiration (inclusive).
- `dte_max` (int): Maximum days to expiration (inclusive).

**Returns:**
```python
{
    "ticker": "SPY",
    "spot": 512.34,
    "iv_rank": 32.4,          # 0–100 scale
    "iv_percentile": 28.1,    # 0–100 scale
    "hv_current": 0.18,       # Annualised 30-day realised HV
    "hv_mean": 0.21,          # Mean HV over IV_RANK_WINDOW
    "chain": [...]             # List of enriched contract dicts (see schema below)
}
```

Returns `None` on network failure. Returns snapshot with empty `chain` list if
chain fetch succeeds but no contracts survive filtering (log a warning).

---

### `get_expirations(ticker, dte_min, dte_max) -> list[str]`

Fetches all available expiration dates for a ticker and filters to the DTE window.

**Behaviour:**
- Calls Tradier expirations endpoint.
- Parses response dates, computes DTE for each (calendar days from today).
- Returns only dates where `dte_min <= DTE <= dte_max`.
- Returns sorted list of date strings `"YYYY-MM-DD"`.
- Returns empty list if no expirations fall in window (log a warning).

---

### `get_chain(ticker, option_type, dte_min, dte_max) -> list[dict]`

Fetches raw options chain from Tradier across all qualifying expirations.

**Behaviour:**
- Calls `get_expirations()` to get qualifying expiration dates.
- For each expiration, calls Tradier chain endpoint with `greeks=true`.
- Filters returned contracts to the requested `option_type` (`"call"` or `"put"`).
- Concatenates all expirations into a single list of raw contract dicts.
- Maps Tradier response fields to internal schema (see mapping table below).

**Tradier → Internal Field Mapping:**

| Tradier Field | Internal Field | Notes |
|---|---|---|
| `strike` | `strike` | float |
| `expiration_date` | `expiry` | "YYYY-MM-DD" |
| computed | `dte` | calendar days from today |
| `bid` | `bid` | float |
| `ask` | `ask` | float |
| computed | `mid` | `(bid + ask) / 2` |
| computed | `spread_pct` | `(ask - bid) / mid`, None if mid == 0 |
| `volume` | `volume` | int |
| `open_interest` | `open_interest` | int |
| `implied_volatility` | `iv` | float, annualised |
| `greeks.delta` | `delta` | float or None |
| `greeks.gamma` | `gamma` | float or None |
| `greeks.theta` | `theta` | float or None (daily decay) |
| `greeks.vega` | `vega` | float or None |

**Note:** Tradier theta is already expressed as daily decay. Do not divide by 365.

---

### `get_enriched_chain(ticker, option_type, dte_min, dte_max) -> list[dict]`

Calls `get_chain()` then applies liquidity filtering. Greeks are already populated
from Tradier — no additional computation step required.

**Filtering — drop contracts where:**
- `open_interest` is 0 or None
- `volume` is 0 or None
- `bid` is 0 or None
- `spread_pct > MAX_SPREAD_PCT`
- `iv` is 0 or None
- `greeks` object is missing from Tradier response (log a warning per contract)

**Returns:** List of filtered, enriched contract dicts.

---

### `get_spot(ticker) -> float | None`

Fetches current spot price for the underlying via Tradier quotes endpoint.

**Returns:** `float` (last price) or `None` on failure.

---

### `get_iv_rank(ticker, window_days=IV_RANK_WINDOW) -> dict | None`

Computes IV rank and percentile using historical volatility as a proxy.

**Implementation:**
- Fetches ~2 years of daily closes via Tradier history endpoint.
- Computes 30-day rolling HV: `HV = std(log_returns) * sqrt(252)`.
- `hv_current` = most recent 30-day HV value.
- `hv_52w_high` = max HV over last `window_days`.
- `hv_52w_low`  = min HV over last `window_days`.
- `iv_rank` = `(hv_current - hv_52w_low) / (hv_52w_high - hv_52w_low) * 100`
- `iv_percentile` = percentile rank of `hv_current` within the `window_days` window.
- `hv_mean` = mean HV over `window_days`.

**Note:** Uses HV as IV proxy. Tradier does not provide a historical IV series on
the free tier. For SPY/QQQ/DIA, HV and IV are highly correlated and sufficient
for rank calculation. Can be replaced with VIX-based rank later if needed.

**Returns:**
```python
{
    "iv_rank": float,        # 0–100
    "iv_percentile": float,  # 0–100
    "hv_current": float,
    "hv_mean": float,
    "hv_52w_high": float,
    "hv_52w_low": float
}
```

Returns `None` on failure. Log a warning. Snapshot still returns with
iv_rank fields set to `None` — agent handles gracefully.

---

## Contract Dict Schema

```python
{
    "strike":        float,        # Strike price
    "expiry":        str,          # "YYYY-MM-DD"
    "dte":           int,          # Calendar days to expiration
    "bid":           float,
    "ask":           float,
    "mid":           float,        # (bid + ask) / 2
    "spread_pct":    float,        # (ask - bid) / mid
    "volume":        int,
    "open_interest": int,
    "iv":            float,        # Implied volatility (annualised)
    "delta":         float | None, # From Tradier greeks
    "gamma":         float | None, # From Tradier greeks
    "theta":         float | None, # Daily decay, from Tradier greeks
    "vega":          float | None  # From Tradier greeks
}
```

---

## Error Handling

| Scenario | Behaviour |
|---|---|
| `TRADIER_API_TOKEN` not set | Raise `RuntimeError` at module load |
| Ticker not in `SUPPORTED_TICKERS` | Raise `ValueError` immediately |
| Tradier network failure | Log warning, return `None` from `get_snapshot` |
| Tradier 401 Unauthorized | Log error with message, return `None` |
| Tradier 429 Rate Limited | Log warning, return `None` |
| Empty chain after filtering | Log warning, return snapshot with `chain: []` |
| Missing `greeks` on a contract | Log warning per contract, drop that contract |
| `get_iv_rank` failure | Log warning, set iv_rank fields to `None` in snapshot |
| `get_spot` failure | Log warning, return `None` from `get_snapshot` |

All Tradier calls wrapped in `try/except requests.RequestException`.

---

## Logging

Use `logging.getLogger(__name__)`.

| Level | Event |
|---|---|
| `INFO` | Snapshot fetched successfully (ticker, spot, contract count, iv_rank) |
| `INFO` | Expirations found in DTE window (dates list) |
| `WARNING` | Empty chain after filtering |
| `WARNING` | `get_iv_rank` failed |
| `WARNING` | Missing greeks on a contract (include strike + expiry) |
| `ERROR` | Tradier 401 Unauthorized |
| `DEBUG` | Per-contract details (verbose, off by default) |

---

## Usage Example

```python
from options_data import get_snapshot

snapshot = get_snapshot(
    ticker="SPY",
    option_type="call",
    dte_min=30,
    dte_max=45
)

if snapshot:
    print(f"Spot:      {snapshot['spot']}")
    print(f"IV Rank:   {snapshot['iv_rank']:.1f}")
    print(f"Contracts: {len(snapshot['chain'])}")

    # Find contract closest to 0.50 delta
    atm = min(
        [c for c in snapshot['chain'] if c['delta'] is not None],
        key=lambda c: abs(c['delta'] - 0.50)
    )
    print(f"ATM: strike={atm['strike']} exp={atm['expiry']} "
          f"delta={atm['delta']:.2f} theta={atm['theta']:.3f}")
```

---

## Downstream Consumer

Consumed by `options_agent.py`. The agent passes in the Pine Script webhook payload
(ticker, option_type, dte_min, dte_max, signal_strength, vol_regime, suggested_strike,
delta_tier) and calls `get_snapshot()` to enrich it with live chain data before
constructing the Claude API prompt.

---

## Notes

- No caching in v1. Called on-demand when Pine webhook fires.
- `MAX_SPREAD_PCT = 0.15` may need tuning. DIA is less liquid than SPY/QQQ —
  monitor in production and relax to 0.20 for DIA if too many contracts are filtered.
- This module is **stateless and read-only**. No SQLite writes.
- Tradier sandbox returns simulated data — use for integration testing only.
  Set `TRADIER_BASE_URL=https://sandbox.tradier.com` in dev, production URL in prod.
- Greeks from Tradier are computed by their feed provider (typically ORATS or similar)
  and are more accurate than Black-Scholes approximations, especially near expiration.
- Add `TRADIER_API_TOKEN` to Render environment variables alongside existing secrets.
