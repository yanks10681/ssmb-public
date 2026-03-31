import os
import logging
import requests
import json
from datetime import datetime, timezone, timedelta

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────
DEMO     = os.getenv("TRADOVATE_DEMO", "true").lower() == "true"
BASE_URL = "https://demo.tradovateapi.com/v1" if DEMO else "https://live.tradovateapi.com/v1"
AUTH_URL = BASE_URL  # auth against same environment

USERNAME    = os.getenv("TRADOVATE_USERNAME")
PASSWORD    = os.getenv("TRADOVATE_PASSWORD")
DEVICE_ID   = os.getenv("TRADOVATE_DEVICE_ID")
APP_ID      = os.getenv("TRADOVATE_APP_ID", "Sample App")
APP_VERSION = os.getenv("TRADOVATE_APP_VERSION", "1.0")
CID         = int(os.getenv("TRADOVATE_CID", 0))
SECRET      = os.getenv("TRADOVATE_SECRET", "")

logger.info(f"Tradovate config — USERNAME:{USERNAME} APP_ID:{APP_ID} DEVICE_ID:{DEVICE_ID}")


# ─────────────────────────────────────────────
# TOKEN CACHE
# Tradovate tokens expire after 24 hours
# We refresh 30 minutes before expiry
# ─────────────────────────────────────────────
_token_cache = {
    "access_token": None,
    "expires_at":   None,
}

_account_id_cache = None


def _is_token_valid() -> bool:
    if not _token_cache["access_token"]:
        return False
    if not _token_cache["expires_at"]:
        return False
    return datetime.now(tz=timezone.utc) < _token_cache["expires_at"] - timedelta(minutes=30)


def authenticate() -> str:
    """
    Authenticate with Tradovate and return an access token.
    Always authenticates against live endpoint even for demo trading.
    Uses cached token if still valid.
    """
    if _is_token_valid():
        logger.info("Using cached Tradovate token")
        return _token_cache["access_token"]

    logger.info(f"Authenticating with Tradovate ({'DEMO' if DEMO else 'LIVE'})")

    payload = {
        "name":       USERNAME,
        "password":   PASSWORD,
        "appId":      APP_ID,
        "appVersion": APP_VERSION,
        "deviceId":   DEVICE_ID,
        "cid":        int(os.getenv("TRADOVATE_CID", 0)),
        "sec":        os.getenv("TRADOVATE_SECRET", ""),
    }

    try:
        logger.info(f"Auth payload: {json.dumps({**payload, 'password': '***', 'sec': payload['sec'][:8] + '...'})}")
        resp = requests.post(
            f"{AUTH_URL}/auth/accesstokenrequest",
            json=payload,
            timeout=10
        )
        resp.raise_for_status()
        data = resp.json()

        if "errorText" in data:
            raise Exception(f"Tradovate auth error: {data['errorText']}")

        token = data.get("accessToken")
        if not token:
            raise Exception(f"No access token in response: {data}")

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
    """Fetch and cache the first account ID for the authenticated user."""
    global _account_id_cache
    if _account_id_cache:
        return _account_id_cache

    resp = requests.get(
        f"{BASE_URL}/account/list",
        headers=get_headers(),
        timeout=10
    )
    resp.raise_for_status()
    accounts = resp.json()
    if not accounts:
        raise Exception("No accounts found")

    _account_id_cache = accounts[0]["id"]
    logger.info(f"Using account ID: {_account_id_cache}")
    return _account_id_cache


def get_contract_id(symbol: str) -> int:
    """
    Look up the contract ID for a symbol.
    Tradovate uses continuous contract names like MNQM5, MYMM5
    Strip the '1!' suffix if present e.g. MNQ1! -> find active contract
    """
    # Strip TradingView continuous contract suffix
    clean = symbol.replace("1!", "").replace("!", "")

    resp = requests.get(
        f"{BASE_URL}/contract/find?name={clean}",
        headers=get_headers(),
        timeout=10
    )
    resp.raise_for_status()
    data = resp.json()
    if not data or "id" not in data:
        raise Exception(f"Contract not found: {clean}")
    logger.info(f"Contract {clean} → ID {data['id']}")
    return data["id"]


# ─────────────────────────────────────────────
# ORDER PLACEMENT
# ─────────────────────────────────────────────

def place_bracket_order(
    symbol:  str,
    side:    str,    # "BUY" or "SELL"
    qty:     int,
    stop:    float,
    target1: float,
) -> dict:
    """
    Place a market entry with bracket exits on Tradovate.
    Entry: Market order
    Bracket 1: Stop loss
    Bracket 2: T1 limit (partial close handled after fill)
    """
    account_id = get_account_id()
    action     = "Buy"  if side.upper() == "BUY"  else "Sell"
    exit_action = "Sell" if side.upper() == "BUY" else "Buy"

    # Strip TradingView suffix for Tradovate
    clean_symbol = symbol.replace("1!", "").replace("!", "")

    order = {
        "accountSpec": USERNAME,
        "accountId":   account_id,
        "action":      action,
        "symbol":      clean_symbol,
        "orderQty":    qty,
        "orderType":   "Market",
        "isAutomated": True,
        "bracket1": {
            "action":    exit_action,
            "orderType": "Stop",
            "stopPrice": stop,
            "orderQty":  qty,
        },
        "bracket2": {
            "action":    exit_action,
            "orderType": "Limit",
            "price":     target1,
            "orderQty":  qty,
        }
    }

    logger.info(f"Placing bracket order: {action} {qty} {clean_symbol} @ market | stop={stop} T1={target1}")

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


def get_positions() -> list:
    """Get all open positions for the account."""
    account_id = get_account_id()
    resp = requests.get(
        f"{BASE_URL}/position/list",
        headers=get_headers(),
        timeout=10
    )
    resp.raise_for_status()
    positions = resp.json()
    # Filter to current account
    return [p for p in positions if p.get("accountId") == account_id]


def get_open_orders() -> list:
    """Get all open orders for the account."""
    account_id = get_account_id()
    resp = requests.get(
        f"{BASE_URL}/order/list",
        headers=get_headers(),
        timeout=10
    )
    resp.raise_for_status()
    orders = resp.json()
    return [o for o in orders if o.get("accountId") == account_id]


def move_stop_to_breakeven(symbol: str, entry: float, side: str) -> dict:
    """
    Cancel existing stop order and replace with breakeven stop.
    Called after T1 is hit.
    """
    clean_symbol = symbol.replace("1!", "").replace("!", "")
    orders       = get_open_orders()
    exit_action  = "Sell" if side.upper() == "BUY" else "Buy"

    # Find the stop order for this symbol
    stop_order = None
    for order in orders:
        if (order.get("contractId") and
            order.get("action") == exit_action and
            order.get("orderType") == "Stop"):
            stop_order = order
            break

    if not stop_order:
        logger.warning(f"No stop order found for {clean_symbol} — cannot move to breakeven")
        return {}

    # Cancel existing stop
    cancel_order(stop_order["id"])
    logger.info(f"Cancelled stop order {stop_order['id']} for {clean_symbol}")

    # Place new stop at breakeven (entry price)
    account_id = get_account_id()
    new_stop = {
        "accountSpec": USERNAME,
        "accountId":   account_id,
        "action":      exit_action,
        "symbol":      clean_symbol,
        "orderQty":    stop_order.get("orderQty", 1),
        "orderType":   "Stop",
        "stopPrice":   entry,
        "isAutomated": True,
    }

    resp = requests.post(
        f"{BASE_URL}/order/placeorder",
        headers=get_headers(),
        json=new_stop,
        timeout=10
    )
    resp.raise_for_status()
    data = resp.json()
    logger.info(f"Breakeven stop placed at {entry} for {clean_symbol}: {data}")
    return data


def close_position(symbol: str) -> dict:
    """Liquidate all open positions for a symbol."""
    account_id   = get_account_id()
    clean_symbol = symbol.replace("1!", "").replace("!", "")
    resp = requests.post(
        f"{BASE_URL}/order/liquidateposition",
        headers=get_headers(),
        json={
            "accountId":   account_id,
            "symbol":      clean_symbol,
            "isAutomated": True
        },
        timeout=10
    )
    resp.raise_for_status()
    return resp.json()
