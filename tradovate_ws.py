import os
import json
import time
import logging
import threading
import websocket
from dotenv import load_dotenv
from datetime import datetime, timezone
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
        self.tracked_orders  = {}  # {order_id: {symbol, side, entry, order_type}}
        self._fill_buffer    = []  # buffer fills that arrive before tracking is set up

    def set_token(self, token: str):
        self.token = token

    def track_order(self, order_id: int, symbol: str, side: str, entry: float, order_type: str):
        self.tracked_orders[order_id] = {
            "symbol":     symbol,
            "side":       side,
            "entry":      entry,
            "order_type": order_type,
        }
        logger.info(f"Tracking order {order_id} ({order_type}) for {symbol}")

        # Reprocess buffered fills that match this order ID
        remaining = []
        for buffered in self._fill_buffer:
            matched = False

            # fill entity type — has orderId directly
            if buffered.get("_type") == "fill":
                fill_data = buffered["_data"]
                if fill_data.get("orderId") == order_id:
                    logger.info(f"Reprocessing buffered fill entity for order {order_id}")
                    self._handle_fill_entity(fill_data)
                    matched = True

            # fillPair type — has buyFillId/sellFillId
            else:
                for fill_id in [buffered.get("buyFillId"), buffered.get("sellFillId")]:
                    if fill_id == order_id:
                        logger.info(f"Reprocessing buffered fillPair for order {order_id}")
                        self._handle_fill_pair(buffered)
                        matched = True
                        break

            if not matched:
                remaining.append(buffered)
        self._fill_buffer = remaining

    def _next_id(self) -> int:
        with self._lock:
            self.request_id += 1
            return self.request_id

    def _send_text(self, msg: str):
        """Send a plain text message."""
        if self.ws and self.connected:
            try:
                self.ws.send(msg)
            except Exception as e:
                logger.error(f"WS send error: {e}")

    def _send_request(self, endpoint: str, body: dict = None):
        """
        Send a request in Tradovate WS format:
        endpoint\nid\n\nbody
        """
        req_id = self._next_id()
        body_str = json.dumps(body) if body else ""
        msg = f"{endpoint}\n{req_id}\n\n{body_str}"
        self._send_text(msg)

    def _authenticate(self):
        """Send auth using Tradovate's plain text format."""
        if not self.token:
            logger.error("No token for WS auth")
            return
        # Tradovate WS auth format: authorize\nid\n\ntoken
        req_id = self._next_id()
        self._send_text(f"authorize\n{req_id}\n\n{self.token}")
        logger.info("WS auth request sent")

    def _subscribe_to_fills(self):
        """Subscribe to all user events via user/syncrequest."""
        req_id = self._next_id()
        # Build message without f-string to avoid brace escaping issues
        msg = "user/syncrequest\n" + str(req_id) + "\n\n{}"
        self._send_text(msg)
        logger.info(f"Sent user/syncrequest (id={req_id}) msg={repr(msg)}")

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

    # ─────────────────────────────────────────────
    # MESSAGE HANDLERS
    # ─────────────────────────────────────────────
    def _on_open(self, ws):
        logger.info(f"Tradovate WS connected ({'DEMO' if DEMO else 'LIVE'})")
        self.connected       = True
        self.reconnect_delay = RECONNECT_DELAY

    def _on_message(self, ws, message):
        if not message:
            return

        # Tradovate WS message types:
        # 'o' = socket opened
        # 'h' = heartbeat
        # 'a' = data array
        # 'c' = closed
        msg_type = message[0]

        if msg_type == "o":
            # Socket opened — send auth
            logger.info("WS open frame received — authenticating")
            self._authenticate()
            self._start_heartbeat()
            return

        if msg_type == "h":
            # Heartbeat from server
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
        """Process a single response frame."""
        event  = frame.get("e")
        data   = frame.get("d", {})
        status = frame.get("s")

        # Log all frames for debugging
        logger.info(f"WS frame: e={event} s={status} data={str(data)[:200]}")

        # Auth response — s=200 means authorized
        if status == 200 and not event:
            if not self.authenticated:
                self.authenticated = True
                logger.info("WS authenticated successfully")
                self._subscribe_to_fills()
            return

        # Props event — real-time entity updates
        if event == "props":
            entity_type  = data.get("entityType", "")
            event_type   = data.get("eventType", "")
            entity       = data.get("entity", {})

            if entity_type == "fill" and event_type == "Created":
                self._handle_fill_entity(entity)
            elif entity_type == "fillPair" and event_type == "Created":
                self._handle_fill_pair(entity)
            elif entity_type == "order" and event_type in ("Updated", "Created"):
                self._handle_order_update(entity)

        # Sync response — initial state loaded
        if event == "sync":
            logger.info("WS sync received — real-time updates active")

    def _handle_fill_entity(self, fill: dict):
        """
        Handle a 'fill' entity event — contains orderId directly.
        This is the most reliable way to match fills to tracked orders.
        """
        order_id   = fill.get("orderId")
        price      = fill.get("price", 0)
        qty        = fill.get("qty", 0)

        logger.info(f"Fill entity handler called: orderId={order_id} price={price} qty={qty} tracked_keys={list(self.tracked_orders.keys())}")

        order_info = self.tracked_orders.get(order_id)
        if not order_info:
            # Buffer for reprocessing after tracking is set up
            logger.info(f"Fill entity not matched — buffering orderId={order_id}")
            self._fill_buffer.append({"_type": "fill", "_data": fill})
            return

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
        self.tracked_orders.pop(order_id, None)

    def _handle_fill_pair(self, fill_pair: dict):
        buy_fill_id  = fill_pair.get("buyFillId")
        sell_fill_id = fill_pair.get("sellFillId")
        qty          = fill_pair.get("qty", 0)
        buy_price    = fill_pair.get("buyPrice", 0)
        sell_price   = fill_pair.get("sellPrice", 0)

        logger.info(f"FillPair: buyFillId={buy_fill_id} sellFillId={sell_fill_id} qty={qty}")

        matched = False
        for fill_id, fill_price in [(buy_fill_id, buy_price), (sell_fill_id, sell_price)]:
            if not fill_id:
                continue
            order_info = self.tracked_orders.get(fill_id)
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
                self.tracked_orders.pop(fill_id, None)

        # Buffer unmatched fills — tracking may not be set up yet in demo
        if not matched:
            logger.info(f"Fill not matched — buffering for later: buyFillId={buy_fill_id} sellFillId={sell_fill_id}")
            self._fill_buffer.append(fill_pair)

    def _handle_fill(self, fill: dict):
        """Legacy handler — kept for compatibility."""
        order_id = fill.get("orderId")
        qty      = fill.get("qty", 0)
        price    = fill.get("price", 0)
        logger.info(f"Fill: order_id={order_id} qty={qty} price={price}")
        order_info = self.tracked_orders.get(order_id)
        if not order_info:
            return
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
        self.tracked_orders.pop(order_id, None)

    def _handle_order_update(self, order: dict):
        order_id = order.get("id")
        status   = order.get("ordStatus", "")
        if status in ("Filled", "Canceled", "Cancelled", "Rejected"):
            self.tracked_orders.pop(order_id, None)
            logger.debug(f"Order {order_id} {status} — removed from tracking")

    def _on_error(self, ws, error):
        logger.error(f"WS error: {error}")

    def _on_close(self, ws, close_status_code, close_msg):
        self.connected     = False
        self.authenticated = False
        self._stop_heartbeat.set()
        logger.warning(f"WS closed: {close_status_code} {close_msg}")

    # ─────────────────────────────────────────────
    # CONNECTION MANAGEMENT
    # ─────────────────────────────────────────────
    def connect(self):
        first_attempt = True
        while True:
            try:
                # Add initial delay on reconnects to avoid 429
                if not first_attempt:
                    delay = self.reconnect_delay
                    logger.info(f"Reconnecting in {delay}s...")
                    time.sleep(delay)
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
