import os
import logging
import requests
from dotenv import load_dotenv
from datetime import datetime, timezone, timedelta

load_dotenv()

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────
DEMO        = os.getenv("TRADOVATE_DEMO", "true").lower() == "true"
BASE_URL    = "https://demo.tradovateapi.com/v1" if DEMO else "https://live.tradovateapi.com/v1"
AUTH_URL    = BASE_URL  # auth against same environment

USERNAME    = os.getenv("TRADOVATE_USERNAME")
PASSWORD    = os.getenv("TRADOVATE_PASSWORD")
DEVICE_ID   = os.getenv("TRADOVATE_DEVICE_ID")
APP_ID      = os.getenv("TRADOVATE_APP_ID", "MandoTrade")
APP_VERSION = os.getenv("TRADOVATE_APP_VERSION", "0.0.1")
CID         = int(os.getenv("TRADOVATE_CID", 0))
SECRET      = os.getenv("TRADOVATE_SECRET", "")

# ─────────────────────────────────────────────
# TOKEN CACHE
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
        "cid":        CID,
        "sec":        SECRET,
    }

    try:
        resp = requests.post(f"{AUTH_URL}/auth/accesstokenrequest", json=payload, timeout=10)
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
    token = authenticate()
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type":  "application/json",
    }


def get_account_id() -> int:
    global _account_id_cache
    if _account_id_cache:
        return _account_id_cache

    resp = requests.get(f"{BASE_URL}/account/list", headers=get_headers(), timeout=10)
    resp.raise_for_status()
    accounts = resp.json()
    if not accounts:
        raise Exception("No accounts found")

    _account_id_cache = accounts[0]["id"]
    logger.info(f"Using account ID: {_account_id_cache}")
    return _account_id_cache


def get_contract_id(symbol: str) -> int:
    clean = symbol.replace("1!", "").replace("!", "")
    resp  = requests.get(f"{BASE_URL}/contract/find?name={clean}", headers=get_headers(), timeout=10)
    resp.raise_for_status()
    data = resp.json()
    if not data or "id" not in data:
        raise Exception(f"Contract not found: {clean}")
    logger.info(f"Contract {clean} -> ID {data['id']}")
    return data["id"]


def place_bracket_order(
    symbol:  str,
    side:    str,
    qty:     int,
    entry:   float,
    stop:    float,
    target1: float,
    target2: float,
) -> dict:
    account_id  = get_account_id()
    clean       = symbol.replace("1!", "").replace("!", "")
    action      = "Buy"  if side.upper() == "BUY"  else "Sell"
    exit_action = "Sell" if side.upper() == "BUY"  else "Buy"

    order = {
        "accountSpec": USERNAME,
        "accountId":   account_id,
        "action":      action,
        "symbol":      clean,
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

    logger.info(f"Placing bracket order: {action} {qty} {clean} @ market | stop={stop} T1={target1} T2={target2}")

    resp = requests.post(f"{BASE_URL}/order/placebracketorder", headers=get_headers(), json=order, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    logger.info(f"Order placed: {data}")
    return data


def cancel_order(order_id: int) -> dict:
    resp = requests.post(
        f"{BASE_URL}/order/cancelorder",
        headers=get_headers(),
        json={"orderId": order_id},
        timeout=10
    )
    resp.raise_for_status()
    return resp.json()


def get_positions() -> list:
    account_id = get_account_id()
    resp       = requests.get(f"{BASE_URL}/position/list", headers=get_headers(), timeout=10)
    resp.raise_for_status()
    return [p for p in resp.json() if p.get("accountId") == account_id]


def get_open_orders() -> list:
    account_id = get_account_id()
    resp       = requests.get(f"{BASE_URL}/order/list", headers=get_headers(), timeout=10)
    resp.raise_for_status()
    return [o for o in resp.json() if o.get("accountId") == account_id]


def move_stop_to_breakeven(symbol: str, entry: float, side: str) -> dict:
    clean_symbol = symbol.replace("1!", "").replace("!", "")
    orders       = get_open_orders()
    exit_action  = "Sell" if side.upper() == "BUY" else "Buy"

    stop_order = None
    for order in orders:
        if order.get("action") == exit_action and order.get("orderType") == "Stop":
            stop_order = order
            break

    if not stop_order:
        logger.warning(f"No stop order found for {clean_symbol} — cannot move to breakeven")
        return {}

    cancel_order(stop_order["id"])
    logger.info(f"Cancelled stop order {stop_order['id']} for {clean_symbol}")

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

    resp = requests.post(f"{BASE_URL}/order/placeorder", headers=get_headers(), json=new_stop, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    logger.info(f"Breakeven stop placed at {entry} for {clean_symbol}: {data}")
    return data


def close_position(symbol: str) -> dict:
    account_id   = get_account_id()
    clean_symbol = symbol.replace("1!", "").replace("!", "")
    resp = requests.post(
        f"{BASE_URL}/order/liquidateposition",
        headers=get_headers(),
        json={"accountId": account_id, "symbol": clean_symbol, "isAutomated": True},
        timeout=10
    )
    resp.raise_for_status()
    return resp.json()
