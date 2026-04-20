"""
Stateful streaming technical indicators (Pine Script-compatible).

Each indicator accepts values one bar at a time and returns the current
computed value, or None until warmed up (enough bars seen).

All smoothing matches Pine Script / TradingView conventions:
  - EMA:  k = 2/(period+1), seeded on first bar
  - ATR:  Wilder's RMA  (k = 1/period)
  - RSI:  Wilder's RMA  (k = 1/period), SMA-seeded over first `period` bars
  - ADX:  Wilder's non-normalised smoothing  s = s - s/period + new
  - VWAP: typical-price * volume cumsum, resets at midnight ET each session

Usage:
    ema9  = EMA(9)
    macd  = MACD(12, 26, 9)
    atr14 = ATR(14)

    for bar in closed_bars:
        print(ema9.update(bar.close))
        m, sig, hist = macd.update(bar.close)
        print(atr14.update(bar.high, bar.low, bar.close))
"""
import zoneinfo
from collections import deque
from datetime import datetime
from typing import NamedTuple

ET = zoneinfo.ZoneInfo("America/New_York")


# ── EMA ───────────────────────────────────────────────────────────────────────

class EMA:
    """Exponential Moving Average.  k = 2/(period+1).  Seeded on the first bar."""

    def __init__(self, period: int) -> None:
        self.period = period
        self._k     = 2.0 / (period + 1)
        self._val:  float | None = None
        self._count = 0

    def update(self, price: float) -> float | None:
        self._count += 1
        if self._val is None:
            self._val = price
        else:
            self._val = self._k * price + (1.0 - self._k) * self._val
        return self._val if self._count >= self.period else None

    @property
    def value(self) -> float | None:
        return self._val if self._count >= self.period else None


# ── SMA ───────────────────────────────────────────────────────────────────────

class SMA:
    """Simple Moving Average over a rolling window.  Accepts any float (composable)."""

    def __init__(self, period: int) -> None:
        self.period = period
        self._buf   = deque(maxlen=period)

    def update(self, value: float) -> float | None:
        self._buf.append(value)
        if len(self._buf) < self.period:
            return None
        return sum(self._buf) / self.period

    @property
    def value(self) -> float | None:
        if len(self._buf) < self.period:
            return None
        return sum(self._buf) / self.period


# ── MACD ──────────────────────────────────────────────────────────────────────

class MACDResult(NamedTuple):
    macd:   float | None
    signal: float | None
    hist:   float | None


class MACD:
    """MACD — fast EMA minus slow EMA, signal line EMA of MACD."""

    def __init__(self, fast: int = 12, slow: int = 26, signal: int = 9) -> None:
        self._fast   = EMA(fast)
        self._slow   = EMA(slow)
        self._signal = EMA(signal)

    def update(self, price: float) -> MACDResult:
        f = self._fast.update(price)
        s = self._slow.update(price)
        if f is None or s is None:
            return MACDResult(None, None, None)
        macd_val = f - s
        sig_val  = self._signal.update(macd_val)
        if sig_val is None:
            return MACDResult(macd_val, None, None)
        return MACDResult(macd_val, sig_val, macd_val - sig_val)


# ── ATR ───────────────────────────────────────────────────────────────────────

class ATR:
    """Average True Range using Wilder's RMA (k = 1/period)."""

    def __init__(self, period: int = 14) -> None:
        self.period      = period
        self._prev_close: float | None = None
        self._rma:        float | None = None
        self._count       = 0

    def update(self, high: float, low: float, close: float) -> float | None:
        tr = (high - low) if self._prev_close is None else max(
            high - low,
            abs(high - self._prev_close),
            abs(low  - self._prev_close),
        )
        self._prev_close = close
        self._count += 1
        if self._rma is None:
            self._rma = tr
        else:
            self._rma = (self._rma * (self.period - 1) + tr) / self.period
        return self._rma if self._count >= self.period else None

    @property
    def value(self) -> float | None:
        return self._rma if self._count >= self.period else None


# ── RSI ───────────────────────────────────────────────────────────────────────

class RSI:
    """Relative Strength Index — Wilder's smoothing, SMA-seeded over first period bars."""

    def __init__(self, period: int = 14) -> None:
        self.period       = period
        self._prev_close: float | None = None
        self._avg_gain:   float | None = None
        self._avg_loss:   float | None = None
        self._init_g:     list[float]  = []
        self._init_l:     list[float]  = []

    def update(self, close: float) -> float | None:
        if self._prev_close is None:
            self._prev_close = close
            return None

        change = close - self._prev_close
        self._prev_close = close
        gain = max(change,  0.0)
        loss = max(-change, 0.0)

        if self._avg_gain is None:
            self._init_g.append(gain)
            self._init_l.append(loss)
            if len(self._init_g) >= self.period:
                self._avg_gain = sum(self._init_g) / self.period
                self._avg_loss = sum(self._init_l) / self.period
        else:
            self._avg_gain = (self._avg_gain * (self.period - 1) + gain) / self.period
            self._avg_loss = (self._avg_loss * (self.period - 1) + loss) / self.period

        if self._avg_gain is None:
            return None
        if self._avg_loss == 0.0:
            return 100.0
        rs = self._avg_gain / self._avg_loss
        return 100.0 - 100.0 / (1.0 + rs)


# ── VWAP ──────────────────────────────────────────────────────────────────────

class VWAP:
    """
    Session-anchored VWAP using typical price (H+L+C)/3.
    Resets at midnight ET (new calendar date), matching Pine's daily anchor.
    Requires volume > 0 to advance; returns last value when volume is 0.
    """

    def __init__(self) -> None:
        self._cum_pv:  float       = 0.0
        self._cum_vol: float       = 0.0
        self._day:     str | None  = None
        self._val:     float | None = None

    def update(
        self, high: float, low: float, close: float, volume: float, ts: datetime
    ) -> float | None:
        day_key = ts.astimezone(ET).strftime("%Y-%m-%d")
        if day_key != self._day:
            self._cum_pv  = 0.0
            self._cum_vol = 0.0
            self._day     = day_key

        if volume > 0.0:
            tp             = (high + low + close) / 3.0
            self._cum_pv  += tp * volume
            self._cum_vol += volume
            if self._cum_vol > 0.0:
                self._val = self._cum_pv / self._cum_vol

        return self._val

    @property
    def value(self) -> float | None:
        return self._val


# ── ADX / DMI ─────────────────────────────────────────────────────────────────

class ADXResult(NamedTuple):
    di_plus:  float | None
    di_minus: float | None
    adx:      float | None


class ADX:
    """
    ADX/DMI using Wilder's non-normalised smoothing (matches Pine ta.dmi).

    Smoothing formula:  s_new = s_old - s_old/period + new_value
    Returns None for all fields until `period` bars have been seen.
    """

    def __init__(self, period: int = 14) -> None:
        self.period       = period
        self._prev_high:  float | None = None
        self._prev_low:   float | None = None
        self._prev_close: float | None = None
        self._s_tr:  float | None = None
        self._s_dmp: float | None = None
        self._s_dmm: float | None = None
        self._adx:   float | None = None
        self._count  = 0

    def update(self, high: float, low: float, close: float) -> ADXResult:
        if self._prev_high is None:
            self._prev_high  = high
            self._prev_low   = low
            self._prev_close = close
            return ADXResult(None, None, None)

        tr = max(
            high - low,
            abs(high - self._prev_close),
            abs(low  - self._prev_close),
        )
        up   = high - self._prev_high
        down = self._prev_low - low
        dm_plus  = up   if (up > down   and up   > 0.0) else 0.0
        dm_minus = down if (down > up   and down > 0.0) else 0.0

        self._prev_high  = high
        self._prev_low   = low
        self._prev_close = close
        self._count     += 1

        p = self.period
        if self._s_tr is None:
            self._s_tr  = tr
            self._s_dmp = dm_plus
            self._s_dmm = dm_minus
        else:
            self._s_tr  = self._s_tr  - self._s_tr  / p + tr
            self._s_dmp = self._s_dmp - self._s_dmp / p + dm_plus
            self._s_dmm = self._s_dmm - self._s_dmm / p + dm_minus

        if self._count < p or self._s_tr == 0.0:
            return ADXResult(None, None, None)

        di_plus  = 100.0 * self._s_dmp / self._s_tr
        di_minus = 100.0 * self._s_dmm / self._s_tr
        di_sum   = di_plus + di_minus
        dx = 100.0 * abs(di_plus - di_minus) / di_sum if di_sum > 0.0 else 0.0

        if self._adx is None:
            self._adx = dx
        else:
            self._adx = self._adx - self._adx / p + dx

        return ADXResult(di_plus, di_minus, self._adx)
