"""
Streaming OHLCV bar builder.

Feed tick/quote data via update(price, volume, ts).
Register per-resolution callbacks that fire when a bar closes.

Supported resolutions: "3m", "5m", "30m", "1H", "4H", "D"

Example:
    agg = BarAggregator()
    agg.subscribe("5m",  on_5m_bar)
    agg.subscribe("30m", on_30m_bar)
    agg.update(price=580.25, volume=10, ts=datetime.now(tz=UTC))
"""
import logging
import threading
import zoneinfo
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

log = logging.getLogger(__name__)

ET = zoneinfo.ZoneInfo("America/New_York")

_RES_SECONDS: dict[str, int] = {
    "3m":  3 * 60,
    "5m":  5 * 60,
    "30m": 30 * 60,
    "1H":  3600,
    "4H":  4 * 3600,
}
RESOLUTIONS: list[str] = list(_RES_SECONDS) + ["D"]


@dataclass(frozen=True)
class Bar:
    """A closed OHLCV bar."""
    resolution: str
    open:       float
    high:       float
    low:        float
    close:      float
    volume:     float
    ts:         datetime  # bar open timestamp


class _OpenBar:
    __slots__ = ("key", "ts", "open", "high", "low", "close", "volume")

    def __init__(self, key: object, ts: datetime, price: float, volume: float) -> None:
        self.key    = key
        self.ts     = ts
        self.open   = price
        self.high   = price
        self.low    = price
        self.close  = price
        self.volume = volume

    def update(self, price: float, volume: float) -> None:
        if price > self.high:
            self.high = price
        elif price < self.low:
            self.low = price
        self.close   = price
        self.volume += volume

    def to_bar(self, resolution: str) -> Bar:
        return Bar(
            resolution=resolution,
            open=self.open,  high=self.high,
            low=self.low,    close=self.close,
            volume=self.volume, ts=self.ts,
        )


class BarAggregator:
    """
    Builds OHLCV bars at multiple resolutions from a tick stream.

    Thread-safe: update() may be called from any thread.
    Daily bars key on ET calendar date and reset at midnight ET.
    Minute-based bars use UTC-aligned unix timestamp buckets.
    """

    def __init__(self) -> None:
        self._lock        = threading.Lock()
        self._minute_bars: dict[str, _OpenBar | None] = {r: None for r in _RES_SECONDS}
        self._daily_bar:   _OpenBar | None = None
        self._daily_date:  str | None      = None
        self._callbacks:   dict[str, list[Callable[[Bar], None]]] = {
            r: [] for r in RESOLUTIONS
        }

    # ── Public API ────────────────────────────────────────────────────────────

    def subscribe(self, resolution: str, callback: Callable[[Bar], None]) -> None:
        """Register a callback invoked with a closed Bar whenever a bar at this resolution closes."""
        if resolution not in self._callbacks:
            raise ValueError(f"Unknown resolution '{resolution}'. Valid: {RESOLUTIONS}")
        self._callbacks[resolution].append(callback)

    def update(self, price: float, volume: float, ts: datetime) -> None:
        """
        Feed one tick/quote into the aggregator.
        ts must be timezone-aware (use UTC or ET).
        volume may be 0 for mid-price quotes.
        """
        with self._lock:
            for res, seconds in _RES_SECONDS.items():
                self._tick_minute(res, seconds, price, volume, ts)
            self._tick_daily(price, volume, ts)

    def current_bar(self, resolution: str) -> Bar | None:
        """Return the current (incomplete) bar snapshot, or None before the first tick."""
        with self._lock:
            ob = self._daily_bar if resolution == "D" else self._minute_bars.get(resolution)
            return ob.to_bar(resolution) if ob is not None else None

    def flush(self) -> None:
        """
        Close all open bars and fire their callbacks.
        Call at session end to ensure the final bar is processed.
        """
        with self._lock:
            for res in _RES_SECONDS:
                ob = self._minute_bars[res]
                if ob is not None:
                    self._fire(res, ob.to_bar(res))
                    self._minute_bars[res] = None
            if self._daily_bar is not None:
                self._fire("D", self._daily_bar.to_bar("D"))
                self._daily_bar  = None
                self._daily_date = None

    # ── Internal ──────────────────────────────────────────────────────────────

    @staticmethod
    def _bar_key(ts: datetime, seconds: int) -> int:
        return int(ts.timestamp()) // seconds

    def _tick_minute(self, res: str, seconds: int, price: float, volume: float, ts: datetime) -> None:
        key = self._bar_key(ts, seconds)
        ob  = self._minute_bars[res]
        if ob is None:
            self._minute_bars[res] = _OpenBar(key, ts, price, volume)
        elif ob.key != key:
            self._fire(res, ob.to_bar(res))
            self._minute_bars[res] = _OpenBar(key, ts, price, volume)
        else:
            ob.update(price, volume)

    def _tick_daily(self, price: float, volume: float, ts: datetime) -> None:
        day_key = ts.astimezone(ET).strftime("%Y-%m-%d")
        if self._daily_bar is None:
            self._daily_bar  = _OpenBar(day_key, ts, price, volume)
            self._daily_date = day_key
        elif self._daily_date != day_key:
            self._fire("D", self._daily_bar.to_bar("D"))
            self._daily_bar  = _OpenBar(day_key, ts, price, volume)
            self._daily_date = day_key
        else:
            self._daily_bar.update(price, volume)

    def _fire(self, resolution: str, bar: Bar) -> None:
        for cb in self._callbacks[resolution]:
            try:
                cb(bar)
            except Exception:
                log.exception(f"BarAggregator: error in '{resolution}' callback")
