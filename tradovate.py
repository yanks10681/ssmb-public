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

    # Clear cache before re-authenticating
    _token_cache["access_token"] = None
    _token_cache["expires_at"]   = None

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


def force_reauth():
    """Force token refresh by clearing the cache."""
    _token_cache["access_token"] = None
    _token_cache["expires_at"]   = None
    global _account_id_cache
    _account_id_cache = None
    logger.info("Forced token refresh")
    return authenticate()


def get_account_id() -> int:
    global _account_id_cache
    if _account_id_cache:
        return _account_id_cache

    try:
        resp = requests.get(f"{BASE_URL}/account/list", headers=get_headers(), timeout=10)
        if resp.status_code == 401:
            logger.warning("401 on account/list — forcing token refresh")
            force_reauth()
            resp = requests.get(f"{BASE_URL}/account/list", headers=get_headers(), timeout=10)
        resp.raise_for_status()
    except requests.RequestException as e:
        logger.error(f"get_account_id failed: {e}")
        raise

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


def get_active_contract_name(symbol: str) -> str:
    """
    Resolve TradingView continuous contract to active Tradovate contract.
    Uses env vars for mapping, updated quarterly at rollover.
    Falls back to contract/find if not configured.
    e.g. MNQ1! -> MNQM6, MYM1! -> MYMM6
    """
    clean = symbol.replace("1!", "").replace("!", "")

    # Check env var override first e.g. TRADOVATE_CONTRACT_MNQ=MNQM6
    env_key  = f"TRADOVATE_CONTRACT_{clean.upper()}"
    override = os.getenv(env_key)
    if override:
        logger.info(f"Using contract override {env_key}={override}")
        return override

    # Fallback — try contract/find directly with full name
    # This works if caller passes full contract name e.g. MNQM6
    resp = requests.get(
        f"{BASE_URL}/contract/find?name={clean}",
        headers=get_headers(),
        timeout=10
    )
    if resp.ok and resp.text.strip():
        data = resp.json()
        if data and "name" in data:
            logger.info(f"Resolved contract: {data['name']}")
            return data["name"]

    # Last resort — return clean symbol and let Tradovate reject if wrong
    logger.warning(f"Could not resolve active contract for {clean} — using as-is")
    return clean


def place_bracket_order(
    symbol:  str,
    side:    str,
    qty:     int,
    entry:   float,
    stop:    float,
    target1: float,
    target2: float,
) -> dict:
    """
    Place entry + T1 limit + stop as separate orders.
    Tradovate placeoso does not support partial qty on brackets
    so we place them independently for full control.
    Entry: qty contracts
    T1:    1 contract limit (partial exit)
    Stop:  qty contracts (full protection)
    """
    account_id    = get_account_id()
    active_symbol = get_active_contract_name(symbol)
    action        = "Buy"  if side.upper() == "BUY"  else "Sell"
    exit_action   = "Sell" if side.upper() == "BUY"  else "Buy"

    # 1 — Entry order (limit by default to avoid slippage and order hunting)
    #     Set TRADOVATE_ENTRY_ORDER_TYPE=Market in env to revert to market orders
    entry_order_type = os.getenv("TRADOVATE_ENTRY_ORDER_TYPE", "Limit")
    logger.info(f"Placing orders: {action} {qty} {active_symbol} @ {entry_order_type} {entry} | stop={stop} T1={target1} T2={target2}")
    entry_order = {
        "accountSpec": USERNAME,
        "accountId":   account_id,
        "action":      action,
        "symbol":      active_symbol,
        "orderQty":    qty,
        "orderType":   entry_order_type,
        "timeInForce": "GTC",
        "isAutomated": True,
    }
    if entry_order_type == "Limit":
        entry_order["price"] = entry
    resp = requests.post(f"{BASE_URL}/order/placeorder", headers=get_headers(), json=entry_order, timeout=10)
    resp.raise_for_status()
    entry_result = resp.json()
    order_id = entry_result.get("orderId") or entry_result.get("id")
    logger.info(f"Entry order placed ({entry_order_type}): {entry_result}")

    # 2 — T1 limit order (half position)
    t1_qty   = max(1, qty // 2)
    t1_order = {
        "accountSpec": USERNAME,
        "accountId":   account_id,
        "action":      exit_action,
        "symbol":      active_symbol,
        "orderQty":    t1_qty,
        "orderType":   "Limit",
        "price":       target1,
        "timeInForce": "GTC",
        "isAutomated": True,
    }
    resp = requests.post(f"{BASE_URL}/order/placeorder", headers=get_headers(), json=t1_order, timeout=10)
    resp.raise_for_status()
    t1_result = resp.json()
    oso1_id = t1_result.get("orderId") or t1_result.get("id")
    logger.info(f"T1 limit order placed: {t1_result}")

    # 3 — Stop loss order (all contracts)
    stop_order = {
        "accountSpec": USERNAME,
        "accountId":   account_id,
        "action":      exit_action,
        "symbol":      active_symbol,
        "orderQty":    qty,
        "orderType":   "Stop",
        "stopPrice":   stop,
        "timeInForce": "GTC",
        "isAutomated": True,
    }
    resp = requests.post(f"{BASE_URL}/order/placeorder", headers=get_headers(), json=stop_order, timeout=10)
    resp.raise_for_status()
    stop_result = resp.json()
    oso2_id = stop_result.get("orderId") or stop_result.get("id")
    logger.info(f"Stop order placed: {stop_result}")

    return {
        "orderId": order_id,
        "oso1Id":  oso1_id,
        "oso2Id":  oso2_id,
    }


def place_t2_order(
    symbol:  str,
    side:    str,
    qty:     int,
    target2: float,
    stop:    float,
) -> dict:
    """
    Place T2 limit and breakeven stop as separate orders.
    Called after T1 fills.
    Returns orderId (T2 limit) and oso1Id (breakeven stop).
    """
    account_id    = get_account_id()
    active_symbol = get_active_contract_name(symbol)
    exit_action   = "Sell" if side.upper() == "BUY" else "Buy"

    logger.info(f"Placing T2 order: {exit_action} {qty} {active_symbol} @ {target2} | breakeven stop={stop}")

    # T2 limit order
    t2_order = {
        "accountSpec": USERNAME,
        "accountId":   account_id,
        "action":      exit_action,
        "symbol":      active_symbol,
        "orderQty":    qty,
        "orderType":   "Limit",
        "price":       target2,
        "timeInForce": "GTC",
        "isAutomated": True,
    }
    resp = requests.post(f"{BASE_URL}/order/placeorder", headers=get_headers(), json=t2_order, timeout=10)
    resp.raise_for_status()
    t2_result  = resp.json()
    t2_order_id = t2_result.get("orderId") or t2_result.get("id")
    logger.info(f"T2 limit placed: {t2_result}")

    # Breakeven stop order
    be_stop = {
        "accountSpec": USERNAME,
        "accountId":   account_id,
        "action":      exit_action,
        "symbol":      active_symbol,
        "orderQty":    qty,
        "orderType":   "Stop",
        "stopPrice":   stop,
        "timeInForce": "GTC",
        "isAutomated": True,
    }
    resp = requests.post(f"{BASE_URL}/order/placeorder", headers=get_headers(), json=be_stop, timeout=10)
    resp.raise_for_status()
    be_result  = resp.json()
    be_stop_id = be_result.get("orderId") or be_result.get("id")
    logger.info(f"Breakeven stop placed: {be_result}")

    return {
        "orderId": t2_order_id,
        "oso1Id":  be_stop_id,
    }


def place_runner_trailing_stop(
    symbol:       str,
    side:         str,
    trail_points: float,
    breakeven:    float,
) -> dict:
    """
    Place a trailing stop for the runner contract (1 contract).
    Uses Tradovate's native TrailingStop order type when trail_points > 0.
    Falls back to a fixed Stop at breakeven when trail_points == 0.
    trail_points is the absolute price distance the stop trails behind the market.
    """
    account_id    = get_account_id()
    active_symbol = get_active_contract_name(symbol)
    exit_action   = "Sell" if side.upper() == "BUY" else "Buy"

    use_trailing = trail_points > 0
    order = {
        "accountSpec": USERNAME,
        "accountId":   account_id,
        "action":      exit_action,
        "symbol":      active_symbol,
        "orderQty":    1,
        "orderType":   "TrailingStop" if use_trailing else "Stop",
        "stopPrice":   trail_points if use_trailing else breakeven,
        "timeInForce": "GTC",
        "isAutomated": True,
    }

    resp = requests.post(f"{BASE_URL}/order/placeorder", headers=get_headers(), json=order, timeout=10)
    resp.raise_for_status()
    result = resp.json()
    logger.info(
        f"Runner {'trailing ' if use_trailing else 'breakeven '}stop placed "
        f"for {active_symbol}: trail={trail_points} breakeven={breakeven} | {result}"
    )
    return result


def get_overnight_quotes() -> list[dict]:
    """
    Fetch current quotes for NQ, ES, YM, CL, GC from Tradovate.
    Returns list of dicts: {symbol, price, change, change_pct}
    Used by Cynthia (morning agent) for overnight futures context.
    """
    symbols  = ["NQ", "ES", "YM", "CL", "GC"]
    results  = []

    for symbol in symbols:
        try:
            resp = requests.get(
                f"{BASE_URL}/quote/find?name={symbol}",
                headers=get_headers(),
                timeout=10,
            )
            if not resp.ok:
                logger.warning(f"Quote fetch failed for {symbol}: {resp.status_code}")
                results.append({"symbol": symbol, "price": None, "change": None, "change_pct": None})
                continue

            data       = resp.json()
            price      = data.get("trade", {}).get("price") or data.get("ask") or data.get("bid")
            prev_close = data.get("prevClose")
            change     = round(price - prev_close, 2) if price and prev_close else None
            change_pct = round((change / prev_close) * 100, 2) if change and prev_close else None

            results.append({
                "symbol":     symbol,
                "price":      price,
                "change":     change,
                "change_pct": change_pct,
            })
            logger.info(f"Quote {symbol}: {price} ({change:+.2f})" if change else f"Quote {symbol}: {price}")
        except Exception as e:
            logger.warning(f"Overnight quote error for {symbol}: {e}")
            results.append({"symbol": symbol, "price": None, "change": None, "change_pct": None})

    return results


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
    account_id = get_account_id()
    resp       = requests.get(f"{BASE_URL}/position/list", headers=get_headers(), timeout=10)
    resp.raise_for_status()
    return [p for p in resp.json() if p.get("accountId") == account_id]


def get_contract_name_by_id(contract_id: int) -> str | None:
    """Resolve a Tradovate contractId to its contract name (e.g. 'MNQM6')."""
    try:
        resp = requests.get(
            f"{BASE_URL}/contract/item?id={contract_id}",
            headers=get_headers(),
            timeout=10,
        )
        if resp.ok:
            return resp.json().get("name")
    except Exception as e:
        logger.warning(f"Could not resolve contract name for id {contract_id}: {e}")
    return None


def get_live_position_symbols() -> list[str]:
    """
    Return contract names for all positions with a non-zero net position.
    Used by _cancel_and_close_all as a safety net for untracked positions.
    """
    symbols = []
    for p in get_positions():
        if p.get("netPos", 0) == 0:
            continue
        contract_id = p.get("contractId")
        if not contract_id:
            continue
        try:
            resp = requests.get(
                f"{BASE_URL}/contract/item?id={contract_id}",
                headers=get_headers(),
                timeout=10,
            )
            if resp.ok:
                name = resp.json().get("name")
                if name:
                    symbols.append(name)
        except Exception as e:
            logger.warning(f"Could not resolve symbol for contractId {contract_id}: {e}")
    return symbols


def get_open_orders() -> list:
    account_id = get_account_id()
    resp       = requests.get(f"{BASE_URL}/order/list", headers=get_headers(), timeout=10)
    resp.raise_for_status()
    return [o for o in resp.json() if o.get("accountId") == account_id]


def move_stop_to_breakeven(symbol: str, entry: float, side: str) -> dict:
    active_symbol = get_active_contract_name(symbol)
    orders        = get_open_orders()
    exit_action   = "Sell" if side.upper() == "BUY" else "Buy"

    stop_order = None
    for order in orders:
        if order.get("action") == exit_action and order.get("orderType") == "Stop":
            stop_order = order
            break

    if not stop_order:
        logger.warning(f"No stop order found for {active_symbol} — cannot move to breakeven")
        return {}

    cancel_order(stop_order["id"])
    logger.info(f"Cancelled stop order {stop_order['id']} for {active_symbol}")

    account_id = get_account_id()
    new_stop = {
        "accountSpec":  USERNAME,
        "accountId":    account_id,
        "action":       exit_action,
        "symbol":       active_symbol,
        "orderQty":     1,
        "orderType":    "Stop",
        "stopPrice":    entry,
        "timeInForce":  "GTC",
        "isAutomated":  True,
    }

    resp = requests.post(f"{BASE_URL}/order/placeorder", headers=get_headers(), json=new_stop, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    logger.info(f"Breakeven stop placed at {entry} for {active_symbol}: {data}")
    return data


def close_position(symbol: str, contract_id: int | None = None) -> dict:
    account_id   = get_account_id()
    clean_symbol = symbol.replace("1!", "").replace("!", "")
    body = {"accountId": account_id, "isAutomated": True, "admin": False}
    if contract_id:
        body["contractId"] = contract_id
    else:
        body["symbol"] = clean_symbol
    resp = requests.post(
        f"{BASE_URL}/order/liquidateposition",
        headers=get_headers(),
        json=body,
        timeout=10
    )
    resp.raise_for_status()
    return resp.json()
