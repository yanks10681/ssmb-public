import os
import logging
import requests
from datetime import datetime, timezone, timedelta

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────
DEMO = os.getenv("TRADOVATE_DEMO", "true").lower() == "true"
AUTH_URL = "https://live.tradovateapi.com/v1"
BASE_URL = "https://demo.tradovateapi.com/v1" if DEMO else "https://live.tradovateapi.com/v1"

USERNAME    = os.getenv("TRADOVATE_USERNAME")
PASSWORD    = os.getenv("TRADOVATE_PASSWORD")
DEVICE_ID   = os.getenv("TRADOVATE_DEVICE_ID")
APP_ID      = os.getenv("TRADOVATE_APP_ID", "Sample App")
APP_VERSION = os.getenv("TRADOVATE_APP_VERSION", "1.0")

# ─────────────────────────────────────────────
# TOKEN CACHE
# Tradovate tokens expire after 24 hours
# We refresh 30 minutes before expiry
# ─────────────────────────────────────────────
_token_cache = {
    "access_token":  None,
    "expires_at":    None,
}


def _is_token_valid() -> bool:
    if not _token_cache["access_token"]:
        return False
    if not _token_cache["expires_at"]:
        return False
    # Refresh 30 minutes before expiry
    return datetime.now(tz=timezone.utc) < _token_cache["expires_at"] - timedelta(minutes=30)


def authenticate() -> str:
    """
    Authenticate with Tradovate and return an access token.
    Uses cached token if still valid.
    """
    if _is_token_valid():
        logger.info("Using cached Tradovate token")
        return _token_cache["access_token"]

    logger.info(f"Authenticating with Tradovate ({'DEMO' if DEMO else 'LIVE'})")

    payload = {
        "name":          USERNAME,
        "password":      PASSWORD,
        "appId":         APP_ID,
        "appVersion":    APP_VERSION,
        "deviceId":      DEVICE_ID,
        "cid":           0,
        "sec":           "",
    }

    try:
        resp = resp = requests.post(f"{AUTH_URL}/auth/accesstokenrequest", json=payload, timeout=10)
        resp.raise_for_status()
        data = resp.json()

        if "errorText" in data:
            raise Exception(f"Tradovate auth error: {data['errorText']}")

        token = data.get("accessToken")
        if not token:
            raise Exception(f"No access token in response: {data}")

        # Tradovate tokens last 24 hours
        _token_cache["access_token"] = token
        _token_cache["expires_at"]   = datetime.now(tz=timezone.utc) + timedelta(hours=24)

        logger.info("Tradovate authentication successful")
        return token

    except requests.RequestException as e:
        logger.error(f"Tradovate auth request failed: {e}")
        raise


def get_headers() -> dict:
    """Return auth headers for Tradovate API calls."""
    token = authenticate()
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type":  "application/json",
    }


def get_account_id() -> int:
    """Fetch the first account ID for the authenticated user."""
    resp = requests.get(f"{BASE_URL}/account/list", headers=get_headers(), timeout=10)
    resp.raise_for_status()
    accounts = resp.json()
    if not accounts:
        raise Exception("No accounts found")
    account_id = accounts[0]["id"]
    logger.info(f"Using account ID: {account_id}")
    return account_id


def get_contract_id(symbol: str) -> int:
    """
    Look up the contract ID for a symbol.
    e.g. 'MESM5' or 'MYMM5'
    """
    resp = requests.get(f"{BASE_URL}/contract/find?name={symbol}", headers=get_headers(), timeout=10)
    resp.raise_for_status()
    data = resp.json()
    if not data or "id" not in data:
        raise Exception(f"Contract not found: {symbol}")
    logger.info(f"Contract {symbol} → ID {data['id']}")
    return data["id"]


# ─────────────────────────────────────────────
# ORDER PLACEMENT
# ─────────────────────────────────────────────

def place_bracket_order(
    symbol:     str,
    side:       str,   # "BUY" or "SELL"
    qty:        int,
    entry:      float,
    stop:       float,
    target1:    float,
    target2:    float,
) -> dict:
    """
    Place a bracket order on Tradovate.
    Entry is a market order.
    Stop and target1 are OCO exits.
    Target2 is handled separately after T1 fills.
    """
    account_id  = get_account_id()
    contract_id = get_contract_id(symbol)
    action      = "Buy" if side.upper() == "BUY" else "Sell"
    stop_action = "Sell" if side.upper() == "BUY" else "Buy"

    order = {
        "accountSpec":    USERNAME,
        "accountId":      account_id,
        "action":         action,
        "symbol":         symbol,
        "orderQty":       qty,
        "orderType":      "Market",
        "isAutomated":    True,
        "bracket1":  {
            "action":    stop_action,
            "orderType": "Stop",
            "stopPrice": stop,
            "orderQty":  qty,
        },
        "bracket2": {
            "action":    stop_action,
            "orderType": "Limit",
            "price":     target1,
            "orderQty":  qty,
        }
    }

    logger.info(f"Placing bracket order: {action} {qty} {symbol} @ market, stop={stop}, T1={target1}")

    try:
        resp = requests.post(
            f"{BASE_URL}/order/placebracketorder",
            headers=get_headers(),
            json=order,
            timeout=10
        )
        resp.raise_for_status()
        data = resp.json()
        logger.info(f"Order placed: {data}")
        return data
    except requests.RequestException as e:
        logger.error(f"Order placement failed: {e}")
        raise


def cancel_order(order_id: int) -> dict:
    """Cancel an open order by ID."""
    resp = requests.post(
        f"{BASE_URL}/order/cancelorder",
        headers=get_headers(),
        json={"orderId": order_id},
        timeout=10
    )
    resp.raise_for_status()
    return resp.json()


def close_position(symbol: str) -> dict:
    """Close all open positions for a symbol."""
    account_id = get_account_id()
    resp = requests.post(
        f"{BASE_URL}/order/liquidateposition",
        headers=get_headers(),
        json={"accountId": account_id, "symbol": symbol, "isAutomated": True},
        timeout=10
    )
    resp.raise_for_status()
    return resp.json()
