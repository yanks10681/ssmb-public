import os
import json
import logging
import requests
from flask import Flask, request, jsonify
from dotenv import load_dotenv
from datetime import datetime, timezone

load_dotenv()

app = Flask(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
WEBHOOK_SECRET      = os.getenv("WEBHOOK_SECRET")

TRADERSPOST_WEBHOOKS = {
    "MES1!": os.getenv("TRADERSPOST_MES"),
    "MYM1!": os.getenv("TRADERSPOST_MYM"),
}


# ─────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────

def parse_signal_time(ts) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(int(ts) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return str(ts)


def verify_secret() -> bool:
    if not WEBHOOK_SECRET:
        return True
    incoming = request.headers.get("X-Webhook-Secret") or request.args.get("secret")
    return incoming == WEBHOOK_SECRET


# ─────────────────────────────────────────────
# DISCORD
# ─────────────────────────────────────────────

def format_discord_embed(data: dict) -> dict:
    side       = data.get("side", "UNKNOWN")
    ticker     = data.get("ticker", "?")
    price      = data.get("price")
    entry      = data.get("entry")
    stop       = data.get("stop")
    target1    = data.get("target1")
    target2    = data.get("target2")
    strength   = data.get("signal_strength")
    volume     = data.get("volume")
    interval   = data.get("interval", "?")
    adx        = data.get("adx", "—")
    key_level  = data.get("key_level", "")
    ts         = data.get("time")

    is_buy   = side.upper() == "BUY"
    color    = 0x00C851 if is_buy else 0xFF4444
    arrow    = "🟢" if is_buy else "🔴"
    stars    = {5: "★★★★★", 4: "★★★★", 3: "★★★", 2: "★★", 1: "★"}.get(int(strength), "—") if strength is not None else "—"
    time_str = parse_signal_time(ts)

    fields = [
        {"name": "Entry",    "value": str(entry),   "inline": True},
        {"name": "Stop",     "value": str(stop),    "inline": True},
        {"name": "T1",       "value": str(target1), "inline": True},
        {"name": "T2",       "value": str(target2), "inline": True},
        {"name": "ADX",      "value": str(adx),     "inline": True},
        {"name": "Strength", "value": stars,        "inline": True},
    ]

    if key_level:
        fields.append({"name": "Key Level", "value": key_level, "inline": True})

    fields.append({"name": "Time", "value": time_str, "inline": False})

    return {
        "embeds": [{
            "title":  f"{arrow}  {side} — {ticker}  ({interval}m)",
            "color":  color,
            "fields": fields,
            "footer": {"text": "SSMB • TradingView"}
        }]
    }


def send_to_discord(embed: dict) -> bool:
    if not DISCORD_WEBHOOK_URL:
        app.logger.error("DISCORD_WEBHOOK_URL is not set")
        return False
    try:
        resp = requests.post(DISCORD_WEBHOOK_URL, json=embed, timeout=5)
        resp.raise_for_status()
        return True
    except requests.RequestException as e:
        app.logger.error(f"Discord delivery failed: {e}")
        return False


# ─────────────────────────────────────────────
# TRADERSPOST
# ─────────────────────────────────────────────

def forward_to_traderspost(data: dict) -> bool:
    ticker = data.get("ticker", "")
    url    = TRADERSPOST_WEBHOOKS.get(ticker)

    if not url:
        app.logger.info(f"No TradersPost webhook configured for {ticker} — skipping")
        return False

    side    = data.get("side", "").upper()
    stop    = data.get("stop")
    target1 = data.get("target1")

    payload = {
    "ticker":     ticker,
    "action":     "buy" if side == "BUY" else "sell",
    "orderType":  "market",
    "quantity":   1,
    "stopLoss":   {"type": "stop",  "stopPrice": float(stop)},
    "takeProfit": {"type": "limit", "limitPrice": float(target1)},
    }

    try:
        resp = requests.post(url, json=payload, timeout=5)
        resp.raise_for_status()
        app.logger.info(f"Forwarded to TradersPost: {ticker} {side}")
        return True
    except requests.RequestException as e:
        app.logger.error(f"TradersPost forward failed: {e}")
        return False


# ─────────────────────────────────────────────
# ROUTES
# ─────────────────────────────────────────────

@app.route("/webhook", methods=["POST"])
def webhook():
    if not verify_secret():
        app.logger.warning("Rejected — invalid secret")
        return jsonify({"error": "unauthorized"}), 401

    try:
        data = request.get_json(force=True)
        if not data:
            raise ValueError("Empty body")
    except Exception as e:
        app.logger.error(f"Failed to parse JSON: {e}")
        return jsonify({"error": "invalid JSON"}), 400

    app.logger.info(f"Received alert: {json.dumps(data)}")

    embed = format_discord_embed(data)
    ok    = send_to_discord(embed)
    forward_to_traderspost(data)

    return jsonify({"status": "ok" if ok else "discord_error"}), 200 if ok else 502


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200


# ─────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────
if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)