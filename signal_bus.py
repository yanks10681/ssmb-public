"""
In-memory notification queue for signal engine toasts.

Signal engines call push(); the dashboard polls get_pending() and
calls dismiss() / dismiss_all() when the user interacts with a toast.
"""
import uuid
from datetime import datetime, timezone
from threading import Lock

_lock          = Lock()
_notifications: list[dict] = []
_MAX           = 100  # cap to prevent unbounded growth


def push(payload: dict, source: str) -> str:
    """Store a signal notification. Returns the notification ID."""
    nid = uuid.uuid4().hex[:8]
    entry = {
        "id":             nid,
        "source":         source,
        "ticker":         payload.get("ticker", ""),
        "side":           payload.get("side", ""),
        "interval":       payload.get("interval", ""),
        "entry":          payload.get("entry"),
        "stop":           payload.get("stop"),
        "target1":        payload.get("target1"),
        "target2":        payload.get("target2"),
        "signal_strength": payload.get("signal_strength", 0),
        "key_level":      payload.get("key_level", ""),
        "adx":            payload.get("adx"),
        "atr":            payload.get("atr"),
        "ts":             datetime.now(tz=timezone.utc).isoformat(),
        "dismissed":      False,
    }
    with _lock:
        _notifications.append(entry)
        if len(_notifications) > _MAX:
            del _notifications[: len(_notifications) - _MAX]
    return nid


def get_pending() -> list[dict]:
    with _lock:
        return [dict(n) for n in _notifications if not n["dismissed"]]


def dismiss(nid: str) -> bool:
    with _lock:
        for n in _notifications:
            if n["id"] == nid:
                n["dismissed"] = True
                return True
    return False


def dismiss_all() -> None:
    with _lock:
        for n in _notifications:
            n["dismissed"] = True
