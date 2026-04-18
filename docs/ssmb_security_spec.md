# SSMB Security Layer Specification

## Overview

This document specifies the security architecture for the SSMB trading system. The system handles live broker credentials, executes real trades, and exposes Flask endpoints that must be hardened against unauthorized access, replay attacks, and abuse.

**Threat model priorities:**
1. Prevent unauthorized trade execution via forged webhooks
2. Prevent unauthorized access to Admin UI / Lucas (can close positions, change config)
3. Prevent credential exposure via logs, error messages, or git history
4. Prevent abuse via rate limiting and request validation
5. Maintain full audit trail for forensic analysis

---

## 1. Webhook Authentication Middleware

### Problem
TradingView and Pine Script alerts POST to public Flask endpoints. Anyone who discovers the URL can send forged payloads to trigger trades, close positions, or manipulate agent state.

### Solution: HMAC Signature + Shared Secret

Each webhook source gets its own shared secret. Payloads are authenticated via HMAC-SHA256 signature verification.

#### Environment Variables
```bash
# Render env vars — one secret per webhook source
WEBHOOK_SECRET_TRADINGVIEW=<random-64-char-hex>
WEBHOOK_SECRET_LUCAS=<random-64-char-hex>
WEBHOOK_SECRET_ADMIN_UI=<random-64-char-hex>
```

Generate secrets:
```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

#### Implementation: `middleware/auth.py`

```python
import hmac
import hashlib
import time
import functools
from flask import request, jsonify, g
import os
import logging

logger = logging.getLogger(__name__)

# ──────────────────────────────────────
# Webhook signature verification
# ──────────────────────────────────────

def verify_webhook_signature(payload_body: bytes, signature: str, secret: str) -> bool:
    """
    Verify HMAC-SHA256 signature against payload.
    Signature header format: sha256=<hex-digest>
    """
    if not signature or not signature.startswith("sha256="):
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        payload_body,
        hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", signature)


def require_webhook_auth(secret_env_key: str):
    """
    Decorator for Flask routes that require webhook authentication.
    
    Usage:
        @app.route("/webhook", methods=["POST"])
        @require_webhook_auth("WEBHOOK_SECRET_TRADINGVIEW")
        def handle_webhook():
            ...
    """
    def decorator(f):
        @functools.wraps(f)
        def decorated(*args, **kwargs):
            secret = os.environ.get(secret_env_key)
            if not secret:
                logger.error(f"Missing webhook secret: {secret_env_key}")
                return jsonify({"error": "Server configuration error"}), 500

            signature = request.headers.get("X-Signature-256", "")
            payload = request.get_data()

            if not verify_webhook_signature(payload, signature, secret):
                logger.warning(
                    f"Webhook auth failed | "
                    f"IP: {request.remote_addr} | "
                    f"Path: {request.path} | "
                    f"Signature present: {bool(signature)}"
                )
                return jsonify({"error": "Unauthorized"}), 401

            return f(*args, **kwargs)
        return decorated
    return decorator


# ──────────────────────────────────────
# Simple token auth (for TradingView)
# ──────────────────────────────────────

def require_token_auth(secret_env_key: str, token_field: str = "auth_token"):
    """
    Simpler auth for sources that can't send custom headers (like TradingView).
    Token is included in the JSON payload body.
    
    Usage:
        @app.route("/webhook", methods=["POST"])
        @require_token_auth("WEBHOOK_SECRET_TRADINGVIEW")
        def handle_webhook():
            ...
    
    TradingView alert message format:
        {
            "auth_token": "your-secret-here",
            "ticker": "MNQM6",
            "action": "buy",
            ...
        }
    """
    def decorator(f):
        @functools.wraps(f)
        def decorated(*args, **kwargs):
            secret = os.environ.get(secret_env_key)
            if not secret:
                logger.error(f"Missing auth secret: {secret_env_key}")
                return jsonify({"error": "Server configuration error"}), 500

            data = request.get_json(silent=True)
            if not data:
                return jsonify({"error": "Invalid payload"}), 400

            token = data.get(token_field, "")
            if not hmac.compare_digest(str(token), secret):
                logger.warning(
                    f"Token auth failed | "
                    f"IP: {request.remote_addr} | "
                    f"Path: {request.path}"
                )
                return jsonify({"error": "Unauthorized"}), 401

            # Remove token from payload before passing to handler
            # so it doesn't leak into logs or downstream processing
            data.pop(token_field, None)
            g.webhook_payload = data

            return f(*args, **kwargs)
        return decorated
    return decorator
```

#### TradingView Alert Format (Updated)

Current Pine Script alerts should include the auth token in the JSON payload:

```json
{
    "auth_token": "{{strategy.account_auth_token}}",
    "ticker": "{{ticker}}",
    "action": "{{strategy.order.action}}",
    "type": "5m_intraday",
    "mode": "live",
    "contracts": {{strategy.order.contracts}},
    "price": {{close}}
}
```

Since TradingView doesn't support custom strategy variables natively, set the token as a literal string in the alert message:

```json
{
    "auth_token": "YOUR_SECRET_HERE",
    "ticker": "{{ticker}}",
    "action": "{{strategy.order.action}}",
    "type": "5m_intraday",
    "mode": "live"
}
```

**Important:** The `auth_token` value in TradingView alerts must match `WEBHOOK_SECRET_TRADINGVIEW` in Render env vars.

#### Applying to Existing Routes

```python
# app.py — before (INSECURE)
@app.route("/webhook", methods=["POST"])
def handle_webhook():
    data = request.get_json()
    # process signal...

# app.py — after (SECURED)
from middleware.auth import require_token_auth

@app.route("/webhook", methods=["POST"])
@require_token_auth("WEBHOOK_SECRET_TRADINGVIEW")
def handle_webhook():
    data = g.webhook_payload  # token already stripped
    # process signal...
```

---

## 2. Admin UI & Lucas Authentication

### Problem
The Admin UI and Lucas endpoints allow position closure, config changes, and parameter tuning. These must be restricted to the operator only.

### Solution: Session-Based Auth with API Key Fallback

#### 2a. API Key Authentication (Lucas Discord + Programmatic Access)

```python
# middleware/auth.py (continued)

def require_api_key(secret_env_key: str = "ADMIN_API_KEY"):
    """
    Decorator for admin endpoints requiring API key auth.
    Key passed via X-API-Key header.
    """
    def decorator(f):
        @functools.wraps(f)
        def decorated(*args, **kwargs):
            api_key = os.environ.get(secret_env_key)
            if not api_key:
                logger.error(f"Missing API key: {secret_env_key}")
                return jsonify({"error": "Server configuration error"}), 500

            provided_key = request.headers.get("X-API-Key", "")
            if not hmac.compare_digest(provided_key, api_key):
                logger.warning(
                    f"API key auth failed | "
                    f"IP: {request.remote_addr} | "
                    f"Path: {request.path}"
                )
                return jsonify({"error": "Unauthorized"}), 401

            return f(*args, **kwargs)
        return decorated
    return decorator
```

#### 2b. Session Authentication (Admin UI Browser Access)

```python
# middleware/session_auth.py

import secrets
import time
from functools import wraps
from flask import request, jsonify, session, redirect
import os
import hashlib

# Session config for Flask
SESSION_CONFIG = {
    "SECRET_KEY": os.environ.get("FLASK_SECRET_KEY", secrets.token_hex(32)),
    "SESSION_COOKIE_HTTPONLY": True,
    "SESSION_COOKIE_SECURE": True,       # HTTPS only
    "SESSION_COOKIE_SAMESITE": "Strict",
    "PERMANENT_SESSION_LIFETIME": 28800,  # 8 hours (one trading day)
}


def check_password(provided: str) -> bool:
    """
    Verify admin password against hashed value in env.
    Store ADMIN_PASSWORD_HASH in Render, not the plaintext password.
    
    Generate hash:
        python -c "import hashlib; print(hashlib.sha256('your-password'.encode()).hexdigest())"
    """
    stored_hash = os.environ.get("ADMIN_PASSWORD_HASH", "")
    provided_hash = hashlib.sha256(provided.encode()).hexdigest()
    return hmac.compare_digest(provided_hash, stored_hash)


def require_session_auth(f):
    """Decorator requiring active admin session."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authenticated"):
            if request.is_json:
                return jsonify({"error": "Session expired"}), 401
            return redirect("/admin/login")
        
        # Check session expiry
        login_time = session.get("login_time", 0)
        if time.time() - login_time > 28800:  # 8 hours
            session.clear()
            if request.is_json:
                return jsonify({"error": "Session expired"}), 401
            return redirect("/admin/login")
        
        return f(*args, **kwargs)
    return decorated
```

#### Admin Login Endpoint

```python
# routes/admin.py

from flask import Blueprint, request, jsonify, session, render_template
from middleware.session_auth import check_password, require_session_auth
from middleware.auth import require_api_key
import time

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("login.html")
    
    data = request.get_json(silent=True) or request.form
    password = data.get("password", "")
    
    if check_password(password):
        session["authenticated"] = True
        session["login_time"] = time.time()
        session.permanent = True
        return jsonify({"status": "ok"})
    
    return jsonify({"error": "Invalid password"}), 401


@admin_bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"status": "logged out"})


# ── Protected Admin UI routes ──

@admin_bp.route("/", methods=["GET"])
@require_session_auth
def admin_dashboard():
    return render_template("admin.html")


@admin_bp.route("/lucas", methods=["GET"])
@require_session_auth
def lucas_ui():
    return render_template("lucas.html")


# ── Protected API routes (support both session and API key) ──

@admin_bp.route("/api/lucas", methods=["POST"])
def lucas_api():
    """Lucas prompt endpoint — accepts session auth OR API key."""
    # Try session auth first (browser)
    if session.get("authenticated"):
        login_time = session.get("login_time", 0)
        if time.time() - login_time <= 28800:
            return _handle_lucas_prompt()
    
    # Fall back to API key (Discord bot, programmatic)
    api_key = os.environ.get("ADMIN_API_KEY")
    provided_key = request.headers.get("X-API-Key", "")
    if api_key and hmac.compare_digest(provided_key, api_key):
        return _handle_lucas_prompt()
    
    return jsonify({"error": "Unauthorized"}), 401


def _handle_lucas_prompt():
    data = request.get_json()
    prompt = data.get("prompt", "")
    # Route to Lucas agent...
    return jsonify({"status": "ok", "response": "..."})
```

#### Environment Variables for Auth

```bash
# Add to Render env vars
WEBHOOK_SECRET_TRADINGVIEW=<64-char-hex>     # Token in TradingView alert JSON
ADMIN_API_KEY=<64-char-hex>                   # For Lucas Discord bot + API access
ADMIN_PASSWORD_HASH=<sha256-of-password>      # For Admin UI browser login
FLASK_SECRET_KEY=<64-char-hex>                # Flask session signing
```

---

## 3. Rate Limiting

### Implementation: `middleware/rate_limit.py`

```python
import time
from functools import wraps
from flask import request, jsonify
import logging
from collections import defaultdict
import threading

logger = logging.getLogger(__name__)


class RateLimiter:
    """
    In-memory sliding window rate limiter.
    Suitable for single-worker deployment on Render.
    """
    
    def __init__(self):
        self.requests = defaultdict(list)  # key -> [timestamps]
        self.lock = threading.Lock()
    
    def is_allowed(self, key: str, max_requests: int, window_seconds: int) -> bool:
        now = time.time()
        cutoff = now - window_seconds
        
        with self.lock:
            # Remove expired entries
            self.requests[key] = [t for t in self.requests[key] if t > cutoff]
            
            if len(self.requests[key]) >= max_requests:
                return False
            
            self.requests[key].append(now)
            return True
    
    def cleanup(self):
        """Periodic cleanup of stale entries. Call from scheduler."""
        now = time.time()
        with self.lock:
            stale = [k for k, v in self.requests.items() if not v or v[-1] < now - 3600]
            for k in stale:
                del self.requests[k]


# Global instance
limiter = RateLimiter()


# ── Rate limit presets ──

RATE_LIMITS = {
    "webhook":     {"max_requests": 30,  "window_seconds": 60},   # 30/min
    "admin_api":   {"max_requests": 60,  "window_seconds": 60},   # 60/min
    "login":       {"max_requests": 5,   "window_seconds": 300},  # 5 per 5min
    "lucas":       {"max_requests": 20,  "window_seconds": 60},   # 20/min
    "regime":      {"max_requests": 10,  "window_seconds": 60},   # 10/min
}


def rate_limit(preset: str):
    """
    Rate limiting decorator.
    
    Usage:
        @app.route("/webhook", methods=["POST"])
        @rate_limit("webhook")
        def handle_webhook():
            ...
    """
    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            config = RATE_LIMITS.get(preset, {"max_requests": 60, "window_seconds": 60})
            key = f"{preset}:{request.remote_addr}"
            
            if not limiter.is_allowed(key, config["max_requests"], config["window_seconds"]):
                logger.warning(
                    f"Rate limit hit | "
                    f"Preset: {preset} | "
                    f"IP: {request.remote_addr} | "
                    f"Path: {request.path}"
                )
                return jsonify({"error": "Rate limit exceeded"}), 429
            
            return f(*args, **kwargs)
        return decorated
    return decorator
```

#### Applying Rate Limits

```python
# app.py
from middleware.rate_limit import rate_limit

@app.route("/webhook", methods=["POST"])
@rate_limit("webhook")
@require_token_auth("WEBHOOK_SECRET_TRADINGVIEW")
def handle_webhook():
    ...

@app.route("/regime", methods=["POST"])
@rate_limit("regime")
@require_token_auth("WEBHOOK_SECRET_TRADINGVIEW")
def handle_regime():
    ...
```

**Note:** Rate limit decorator goes BEFORE auth decorator in the decorator stack (outermost first). This ensures brute-force auth attempts are rate-limited before hitting the auth check.

---

## 4. Request Validation

### Implementation: `middleware/validation.py`

```python
import logging

logger = logging.getLogger(__name__)


# ── Schema definitions ──

WEBHOOK_SCHEMA = {
    "required_fields": ["ticker", "action", "type"],
    "valid_actions": ["buy", "sell", "close", "flat"],
    "valid_types": ["5m_intraday", "30m_swing", "options", "regime", "tone"],
    "valid_tickers": None,  # Loaded from env at runtime
    "max_payload_size": 4096,  # bytes
}

REGIME_SCHEMA = {
    "required_fields": ["type", "regime"],
    "valid_types": ["regime", "tone"],
    "valid_regimes": ["TRENDING_UP", "TRENDING_DOWN", "RANGE_BOUND", "VOLATILE", "QUIET"],
    "max_payload_size": 2048,
}

LUCAS_SCHEMA = {
    "required_fields": ["prompt"],
    "max_prompt_length": 2000,
    "max_payload_size": 4096,
}


def validate_webhook_payload(data: dict) -> tuple[bool, str]:
    """
    Validate incoming webhook payload against expected schema.
    Returns (is_valid, error_message).
    """
    if not isinstance(data, dict):
        return False, "Payload must be a JSON object"
    
    # Required fields
    for field in WEBHOOK_SCHEMA["required_fields"]:
        if field not in data:
            return False, f"Missing required field: {field}"
    
    # Action validation
    if data.get("action") not in WEBHOOK_SCHEMA["valid_actions"]:
        return False, f"Invalid action: {data.get('action')}"
    
    # Type validation
    if data.get("type") not in WEBHOOK_SCHEMA["valid_types"]:
        return False, f"Invalid type: {data.get('type')}"
    
    # Contracts must be positive integer if present
    contracts = data.get("contracts")
    if contracts is not None:
        try:
            c = int(contracts)
            if c <= 0 or c > 100:  # Sanity upper bound
                return False, f"Invalid contracts value: {contracts}"
        except (ValueError, TypeError):
            return False, f"Contracts must be an integer: {contracts}"
    
    return True, ""


def validate_lucas_prompt(data: dict) -> tuple[bool, str]:
    """Validate Lucas prompt payload."""
    if not isinstance(data, dict):
        return False, "Payload must be a JSON object"
    
    prompt = data.get("prompt", "")
    if not prompt or not isinstance(prompt, str):
        return False, "Missing or empty prompt"
    
    if len(prompt) > LUCAS_SCHEMA["max_prompt_length"]:
        return False, f"Prompt exceeds max length ({LUCAS_SCHEMA['max_prompt_length']} chars)"
    
    return True, ""
```

#### Applying Validation

```python
# app.py
from middleware.validation import validate_webhook_payload

@app.route("/webhook", methods=["POST"])
@rate_limit("webhook")
@require_token_auth("WEBHOOK_SECRET_TRADINGVIEW")
def handle_webhook():
    data = g.webhook_payload
    
    is_valid, error = validate_webhook_payload(data)
    if not is_valid:
        logger.warning(f"Validation failed: {error} | Payload: {data}")
        return jsonify({"error": error}), 400
    
    # Safe to process...
```

---

## 5. Audit Logging

### Implementation: `middleware/audit.py`

```python
import time
import json
import logging
from flask import request, g

logger = logging.getLogger(__name__)


def log_request(event_type: str, details: dict = None, success: bool = True):
    """
    Log security-relevant events to structured audit log.
    
    Event types:
        webhook_received, webhook_rejected, login_success, login_failed,
        admin_action, lucas_prompt, lucas_action, param_change,
        position_closed, rate_limited, auth_failed
    """
    entry = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "event": event_type,
        "ip": request.remote_addr if request else "system",
        "path": request.path if request else None,
        "method": request.method if request else None,
        "success": success,
        "details": details or {},
    }
    
    # Scrub sensitive fields
    scrubbed = _scrub_sensitive(entry)
    
    if success:
        logger.info(f"AUDIT | {json.dumps(scrubbed)}")
    else:
        logger.warning(f"AUDIT | {json.dumps(scrubbed)}")


def _scrub_sensitive(entry: dict) -> dict:
    """Remove sensitive data from audit log entries."""
    sensitive_keys = {
        "auth_token", "password", "api_key", "secret",
        "access_token", "refresh_token", "X-API-Key",
    }
    
    if "details" in entry and isinstance(entry["details"], dict):
        entry["details"] = {
            k: "***REDACTED***" if k.lower() in {s.lower() for s in sensitive_keys} else v
            for k, v in entry["details"].items()
        }
    
    return entry
```

#### SQLite Audit Table

```python
# Add to db.py

def create_audit_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS security_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            event_type TEXT NOT NULL,
            ip_address TEXT,
            path TEXT,
            success BOOLEAN NOT NULL,
            details TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_audit_event 
        ON security_audit(event_type, timestamp)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_audit_ip 
        ON security_audit(ip_address, timestamp)
    """)
```

---

## 6. Secrets Hygiene

### Checklist

| Item | Status | Action |
|------|--------|--------|
| All secrets in Render env vars, not code | ☐ | Migrate any hardcoded values |
| `.env` in `.gitignore` | ☐ | Verify |
| No secrets in git history | ☐ | Run `git log --all -p \| grep -i "token\|secret\|password\|api_key"` |
| Discord webhook URLs regenerated | ☐ | Previous URLs were exposed in conversation |
| Tradovate credentials rotated | ☐ | Rotate after any potential exposure |
| Error responses don't leak internals | ☐ | Return generic errors, log details server-side |
| Logs don't contain secrets | ☐ | Audit logger scrubs sensitive fields |
| Flask debug mode OFF in production | ☐ | `FLASK_ENV=production`, `debug=False` |

### Rotation Schedule

| Secret | Rotation Frequency | Trigger |
|--------|-------------------|---------|
| Tradovate API credentials | Quarterly (with rollover) | Also rotate on suspected compromise |
| Tradier API token | Quarterly | Also rotate on suspected compromise |
| Discord webhook URLs | Already pending | Regenerate ASAP — previously exposed |
| `WEBHOOK_SECRET_TRADINGVIEW` | Every 6 months | Update in both Render + TradingView alerts |
| `ADMIN_API_KEY` | Every 6 months | Update in Render + Discord bot config |
| `ADMIN_PASSWORD_HASH` | Every 6 months | Rehash and update in Render |
| `FLASK_SECRET_KEY` | Annually | Rotation invalidates all active sessions |
| Claude API key | Annually | Update in Render |
| RapidAPI key | Annually | Update in Render |

---

## 7. Request Processing Order

Every incoming request passes through layers in this order:

```
Request
  │
  ├─ 1. HTTPS (Render handles TLS termination)
  │
  ├─ 2. Rate Limiter
  │     └─ Reject if limit exceeded → 429
  │
  ├─ 3. Authentication
  │     ├─ Webhook: token in payload or HMAC signature
  │     ├─ Admin UI: session cookie
  │     └─ API: X-API-Key header
  │     └─ Reject if invalid → 401
  │
  ├─ 4. Payload Validation
  │     └─ Reject if malformed → 400
  │
  ├─ 5. Audit Log (request received)
  │
  ├─ 6. Business Logic
  │
  └─ 7. Audit Log (action taken)
```

---

## 8. Endpoint Security Matrix

| Endpoint | Auth Method | Rate Limit | Validation | Audit |
|----------|------------|------------|------------|-------|
| `POST /webhook` | Token in payload | 30/min | Webhook schema | Yes |
| `POST /regime` | Token in payload | 10/min | Regime schema | Yes |
| `POST /tone` | Token in payload | 10/min | Tone schema | Yes |
| `POST /admin/login` | Password | 5/5min | — | Yes (pass/fail) |
| `POST /admin/logout` | Session | — | — | Yes |
| `GET /admin/` | Session | — | — | No |
| `GET /admin/lucas` | Session | — | — | No |
| `POST /admin/api/lucas` | Session OR API key | 20/min | Lucas schema | Yes |
| `POST /admin/api/params` | Session OR API key | 20/min | Param schema | Yes |
| `GET /health` | None (public) | 60/min | — | No |

---

## 9. File Structure

```
ssmb/
├── middleware/
│   ├── __init__.py
│   ├── auth.py              # Webhook + API key auth decorators
│   ├── session_auth.py      # Admin UI session management
│   ├── rate_limit.py        # In-memory rate limiter
│   ├── validation.py        # Payload schema validation
│   └── audit.py             # Structured audit logging
├── routes/
│   ├── __init__.py
│   ├── admin.py             # Admin UI + Lucas API routes
│   └── webhooks.py          # TradingView + regime/tone webhooks
├── templates/
│   ├── login.html           # Admin login page
│   ├── admin.html           # Admin dashboard
│   └── lucas.html           # Lucas chat interface
└── app.py                   # Flask app with middleware wired up
```

---

## 10. Implementation Checklist

### Phase 1 — Immediate (Before Live Trading)
- [ ] Generate all secrets and add to Render env vars
- [ ] Implement `require_token_auth` and apply to `/webhook` endpoint
- [ ] Update TradingView alert messages to include `auth_token`
- [ ] Add `FLASK_ENV=production` and `debug=False` to Render
- [ ] Regenerate exposed Discord webhook URLs
- [ ] Verify `.env` is in `.gitignore`
- [ ] Scan git history for leaked secrets

### Phase 2 — Admin UI Security
- [ ] Implement session auth for Admin UI routes
- [ ] Build login page
- [ ] Implement API key auth for Lucas Discord bot
- [ ] Apply rate limiting to all endpoints
- [ ] Add payload validation middleware

### Phase 3 — Hardening
- [ ] Set up audit logging to SQLite
- [ ] Add security audit table with indexes
- [ ] Configure log rotation (prevent disk fill)
- [ ] Set up secret rotation calendar reminders
- [ ] Run penetration test on webhook endpoints
- [ ] Add IP allowlisting option for Admin UI (if static IP available)

---

## 11. Quick Reference: Decorator Stack Order

```python
@app.route("/webhook", methods=["POST"])
@rate_limit("webhook")                          # 1st — reject floods early
@require_token_auth("WEBHOOK_SECRET_TRADINGVIEW")  # 2nd — authenticate
def handle_webhook():                            # 3rd — validate + process
    data = g.webhook_payload
    is_valid, error = validate_webhook_payload(data)
    if not is_valid:
        log_request("webhook_rejected", {"error": error}, success=False)
        return jsonify({"error": error}), 400
    
    log_request("webhook_received", {"type": data.get("type"), "ticker": data.get("ticker")})
    # Business logic...
```

**Remember:** Flask decorators execute bottom-up but are listed top-down. The outermost decorator (top) runs first. Rate limiting should always be outermost to block floods before they hit auth.
