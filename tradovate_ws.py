import os
import json
import time
import logging
import threading
import websocket
from dotenv import load_dotenv
from datetime import datetime
from zoneinfo import ZoneInfo

load_dotenv()

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────
DEMO   = os.getenv("TRADOVATE_DEMO", "true").lower() == "true"
WS_URL = "wss://demo.tradovateapi.com/v1/websocket" if DEMO else "wss://live.tradovateapi.com/v1/websocket"

RECONNECT_DELAY     = 30   # start at 30s to avoid 429
MAX_RECONNECT_DELAY = 300  # max 5 minutes
HEARTBEAT_INTERVAL  = 2.5  # seconds

# ─────────────────────────────────────────────
# CALLBACKS
# ─────────────────────────────────────────────
_on_fill_callbacks = []

def register_fill_callback(fn):
    _on_fill_callbacks.append(fn)

def _notify_fill(fill_data: dict):
    for fn in _on_fill_callbacks:
        try:
            fn(fill_data)
        except Exception as e:
            logger.error(f"Fill callback error: {e}")

# ─────────────────────────────────────────────
# MODULE-LEVEL SHARED STATE
# Using module-level dicts ensures all threads
# share the same objects regardless of import order
# ─────────────────────────────────────────────
_tracked_orders = {}  # {order_id: {symbol, side, entry, order_type}}
_fill_buffer    = []  # fills that arrived before tracking was set up
_state_lock     = threading.Lock()  # guards _tracked_orders and _fill_buffer


def track_order(order_id: int, symbol: str, side: str, entry: float, order_type: str):
    """Register an order for fill tracking. Called from Flask thread."""
    order_id = int(order_id)  # normalize — WS may send orderId as str or int
    with _state_lock:
        _tracked_orders[order_id] = {
            "symbol":     symbol,
            "side":       side,
            "entry":      entry,
            "order_type": order_type,
        }
        logger.info(f"Tracking order {order_id} ({order_type}) for {symbol} | total tracked: {len(_tracked_orders)} | buffer size: {len(_fill_buffer)}")

        # Reprocess buffered fills that match this order ID
        remaining = []
        for buffered in list(_fill_buffer):
            matched = False

            if buffered.get("_type") == "fill":
                fill_data = buffered["_data"]
                buffered_id = int(fill_data.get("orderId", -1))
                logger.info(f"Buffer replay: buffered_id={buffered_id} vs order_id={order_id} match={buffered_id == order_id}")
                if buffered_id == order_id:
                    logger.info(f"Reprocessing buffered fill entity for order {order_id}")
                    _process_fill_entity_locked(fill_data)  # already holding lock
                    matched = True
            else:
                for fill_id in [int(buffered.get("buyFillId", -1)), int(buffered.get("sellFillId", -1))]:
                    if fill_id == -1:
                        continue
                    if fill_id == order_id:
                        logger.info(f"Reprocessing buffered fillPair for order {order_id}")
                        buy_fid  = int(buffered.get("buyFillId",  -1))
                        sell_fid = int(buffered.get("sellFillId", -1))
                        bqty     = buffered.get("qty", 0)
                        _process_fill_pair_locked(buffered, buy_fid, buffered.get("buyPrice", 0), sell_fid, buffered.get("sellPrice", 0), bqty)  # already holding lock
                        matched = True
                        break

            if not matched:
                remaining.append(buffered)

        _fill_buffer.clear()
        _fill_buffer.extend(remaining)


def _process_fill_entity_locked(fill: dict):
    """Inner fill entity processor — caller must hold _state_lock."""
    order_id   = int(fill.get("orderId", -1))
    price      = fill.get("price", 0)
    qty        = fill.get("qty", 0)
    order_info = _tracked_orders.get(order_id)
    if not order_info:
        return False
    fill_data = {
        "order_id":   order_id,
        "symbol":     order_info["symbol"],
        "side":       order_info["side"],
        "entry":      order_info["entry"],
        "order_type": order_info["order_type"],
        "fill_price": price,
        "fill_qty":   qty,
        "time":       datetime.now(tz=ET).isoformat(),
    }
    logger.info(f"Tracked fill: {fill_data['order_type']} for {fill_data['symbol']} @ {price}")
    _notify_fill(fill_data)
    _tracked_orders.pop(order_id, None)
    return True


def _handle_fill_entity(fill: dict):
    """Handle fill entity — has orderId directly."""
    order_id = int(fill.get("orderId", -1))  # normalize to int
    price    = fill.get("price", 0)
    qty      = fill.get("qty", 0)

    logger.info(f"Fill entity: orderId={order_id} price={price} qty={qty} tracked_keys={list(_tracked_orders.keys())}")

    with _state_lock:
        matched = _process_fill_entity_locked(fill)
        if not matched:
            logger.info(f"Fill entity not matched — buffering orderId={order_id}")
            _fill_buffer.append({"_type": "fill", "_data": fill})


def _handle_fill_pair(fill_pair: dict):
    """Handle fillPair entity — match via buyFillId/sellFillId."""
    buy_fill_id  = int(fill_pair.get("buyFillId",  -1))  # normalize to int
    sell_fill_id = int(fill_pair.get("sellFillId", -1))  # normalize to int
    qty          = fill_pair.get("qty", 0)
    buy_price    = fill_pair.get("buyPrice", 0)
    sell_price   = fill_pair.get("sellPrice", 0)

    logger.info(f"FillPair: buyFillId={buy_fill_id} sellFillId={sell_fill_id} qty={qty}")

    with _state_lock:
        _process_fill_pair_locked(fill_pair, buy_fill_id, buy_price, sell_fill_id, sell_price, qty)


def _process_fill_pair_locked(fill_pair: dict, buy_fill_id: int = -1, buy_price: float = 0,
                               sell_fill_id: int = -1, sell_price: float = 0, qty: int = 0):
    """Inner fill pair processor — caller must hold _state_lock."""
    matched = False
    for fill_id, fill_price in [(buy_fill_id, buy_price), (sell_fill_id, sell_price)]:
        if fill_id == -1:
            continue
        order_info = _tracked_orders.get(fill_id)
        if order_info:
            matched = True
            fill_data = {
                "order_id":   fill_id,
                "symbol":     order_info["symbol"],
                "side":       order_info["side"],
                "entry":      order_info["entry"],
                "order_type": order_info["order_type"],
                "fill_price": fill_price,
                "fill_qty":   qty,
                "time":       datetime.now(tz=ET).isoformat(),
            }
            logger.info(f"Tracked fill: {fill_data['order_type']} for {fill_data['symbol']} @ {fill_price}")
            _notify_fill(fill_data)
            _tracked_orders.pop(fill_id, None)

    if not matched:
        logger.info(f"FillPair not matched — buffering: buyFillId={buy_fill_id} sellFillId={sell_fill_id}")
        _fill_buffer.append(fill_pair)


# ─────────────────────────────────────────────
# WEBSOCKET CLIENT
# ─────────────────────────────────────────────
class TradovateWebSocket:
    def __init__(self):
        self.ws              = None
        self.token           = None
        self.connected       = False
        self.authenticated   = False
        self.request_id      = 0
        self.reconnect_delay = RECONNECT_DELAY
        self._stop_heartbeat = threading.Event()
        self._lock           = threading.Lock()

    def set_token(self, token: str):
        self.token = token

    def _next_id(self) -> int:
        with self._lock:
            self.request_id += 1
            return self.request_id

    def _send_text(self, msg: str):
        if self.ws and self.connected:
            try:
                self.ws.send(msg)
            except Exception as e:
                logger.error(f"WS send error: {e}")

    def _authenticate(self):
        if not self.token:
            logger.error("No token for WS auth")
            return
        req_id = self._next_id()
        self._send_text(f"authorize\n{req_id}\n\n{self.token}")
        logger.info("WS auth request sent")

    def _subscribe_to_fills(self):
        req_id = self._next_id()
        msg = "user/syncrequest\n" + str(req_id) + "\n\n{}"
        self._send_text(msg)
        logger.info(f"Sent user/syncrequest (id={req_id})")

    def _start_heartbeat(self):
        self._stop_heartbeat.clear()
        def heartbeat():
            while not self._stop_heartbeat.is_set():
                time.sleep(HEARTBEAT_INTERVAL)
                if self.connected and self.ws:
                    try:
                        self.ws.send("[]")
                    except Exception:
                        pass
        t = threading.Thread(target=heartbeat, daemon=True)
        t.start()

    def _on_open(self, ws):
        logger.info(f"Tradovate WS connected ({'DEMO' if DEMO else 'LIVE'})")
        self.connected       = True
        self.reconnect_delay = RECONNECT_DELAY

    def _on_message(self, ws, message):
        if not message:
            return

        msg_type = message[0]

        if msg_type == "o":
            logger.info("WS open frame received — authenticating")
            self._authenticate()
            self._start_heartbeat()
            return

        if msg_type == "h":
            return

        if msg_type == "c":
            logger.warning("WS close frame received")
            return

        if msg_type == "a":
            try:
                frames = json.loads(message[1:])
                for frame in frames:
                    self._handle_frame(frame)
            except Exception as e:
                logger.error(f"WS message parse error: {e}")

    def _handle_frame(self, frame: dict):
        event  = frame.get("e")
        data   = frame.get("d", {})
        status = frame.get("s")

        # Auth response
        if status == 200 and not event:
            if not self.authenticated:
                self.authenticated = True
                logger.info("WS authenticated successfully")
                self._subscribe_to_fills()
            return

        # Props events
        if event == "props":
            entity_type = data.get("entityType", "")
            event_type  = data.get("eventType", "")
            entity      = data.get("entity", {})

            if entity_type == "fill" and event_type == "Created":
                _handle_fill_entity(entity)
            elif entity_type == "fillPair" and event_type == "Created":
                _handle_fill_pair(entity)
            elif entity_type == "order" and event_type in ("Updated", "Created"):
                order_id = entity.get("id")
                status   = entity.get("ordStatus", "")
                if status in ("Filled", "Canceled", "Cancelled", "Rejected"):
                    _tracked_orders.pop(order_id, None)

        if event == "sync":
            logger.info("WS sync received — real-time updates active")

    def _on_error(self, ws, error):
        logger.error(f"WS error: {error}")

    def _on_close(self, ws, close_status_code, close_msg):
        self.connected     = False
        self.authenticated = False
        self._stop_heartbeat.set()
        logger.warning(f"WS closed: {close_status_code} {close_msg}")

    def connect(self):
        first_attempt = True
        while True:
            try:
                if not first_attempt:
                    logger.info(f"Reconnecting in {self.reconnect_delay}s...")
                    time.sleep(self.reconnect_delay)
                    if self.reconnect_delay < MAX_RECONNECT_DELAY:
                        self.reconnect_delay = min(self.reconnect_delay * 2, MAX_RECONNECT_DELAY)
                first_attempt = False

                logger.info(f"Connecting to Tradovate WS: {WS_URL}")
                self.ws = websocket.WebSocketApp(
                    WS_URL,
                    on_open    = self._on_open,
                    on_message = self._on_message,
                    on_error   = self._on_error,
                    on_close   = self._on_close,
                )
                self.ws.run_forever()
            except Exception as e:
                logger.error(f"WS connection error: {e}")

    def start(self, token: str):
        self.set_token(token)
        t = threading.Thread(target=self.connect, daemon=True, name="TradovateWS")
        t.start()
        logger.info("Tradovate WS thread started")
        return t


# ─────────────────────────────────────────────
# SINGLETON
# ─────────────────────────────────────────────
tradovate_ws = TradovateWebSocket()
