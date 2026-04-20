"""
Fredo — swing 30m signal engine.

Subscribes to 30m and 1H bars from a BarAggregator.
Calls on_signal(payload) on every confirmed signal.

The payload dict is byte-for-byte compatible with the TradingView /webhook
format so it can be routed through app.py's existing handler unchanged in a
future phase without any structural changes.

Usage:
    agg    = BarAggregator()
    engine = FredoEngine("MES1!", on_signal=my_handler)
    engine.attach(agg)
    # feed agg.update(...) from a market data stream
"""
import logging
import zoneinfo
from typing import Callable

from bar_aggregator import Bar, BarAggregator
from indicators import ADX, ATR, EMA, MACD, SMA, VWAP

log = logging.getLogger(__name__)
ET = zoneinfo.ZoneInfo("America/New_York")


class FredoEngine:
    """
    30m Fredo signal detector — mirrors SSMB_30m.pine logic.

    Hard entry filters: 9/21 EMA crossover, MACD direction, 1H EMA(20) HTF
    alignment, ADX ≥ 20, session 06:00–16:00 ET, cooldown 5 bars.
    No hard VWAP filter (VWAP is a strength point only).

    Signal strength (0–5): volume above 20-bar avg (+1), MACD expanding (+1),
    near VWAP within 0.5×ATR (+1), HTF aligned with cross (+1, always 1 on
    signal), near key level — prev day/week H/L or VWAP — within 0.5×ATR (+1).
    Gate: strength ≥ 3.

    Key levels tracked: prev day H/L and prev week H/L (derived from daily bars).
    Session (ET): 06:00–16:00.
    """

    # ── Pine-default parameters ───────────────────────────────────────────────
    FAST_LEN     = 9
    SLOW_LEN     = 21
    HTF_LEN      = 20       # 1H EMA
    MACD_FAST    = 12
    MACD_SLOW    = 26
    MACD_SIG     = 9
    ATR_LEN      = 14
    ADX_LEN      = 14
    ADX_MIN      = 20
    KEY_ATR_MULT = 0.5      # proximity to key levels and VWAP (atr × this)
    VOL_MA_LEN   = 20
    RISK_MULT    = 1.0
    T1_R         = 1.50
    T2_R         = 2.50
    MIN_STRENGTH = 3        # of 5
    COOLDOWN     = 5        # bars
    SESSION_H    = (6, 16)  # (start_hour_inclusive, end_hour_exclusive) ET

    def __init__(self, ticker: str, on_signal: Callable[[dict], None]) -> None:
        self.ticker    = ticker
        self.on_signal = on_signal

        # 30m indicators
        self._fast = EMA(self.FAST_LEN)
        self._slow = EMA(self.SLOW_LEN)
        self._macd = MACD(self.MACD_FAST, self.MACD_SLOW, self.MACD_SIG)
        self._atr  = ATR(self.ATR_LEN)
        self._vwap = VWAP()
        self._adx  = ADX(self.ADX_LEN)
        self._vma  = SMA(self.VOL_MA_LEN)

        # 1H HTF — updated by _on_1h, read by _on_30m
        self._htf_ema  = EMA(self.HTF_LEN)
        self._htf_val: float | None = None

        # Previous-bar state
        self._p_fast: float | None = None
        self._p_slow: float | None = None
        self._p_hist: float | None = None

        # Key levels — updated by daily bar callback
        self._pdh: float | None = None
        self._pdl: float | None = None
        self._pwh: float | None = None   # prev week high
        self._pwl: float | None = None   # prev week low

        # Weekly accumulator (to derive prev week H/L from daily bars)
        self._tw_high: float | None = None
        self._tw_low:  float | None = None
        self._tw_key:  tuple | None = None  # (iso_year, iso_week)

        # Cooldown
        self._bar_idx  = 0
        self._last_sig = -999

    # ── BarAggregator wiring ──────────────────────────────────────────────────

    def attach(self, agg: BarAggregator) -> None:
        """Subscribe to 1H, 30m, and D bars on *agg*."""
        agg.subscribe("1H", self._on_1h)
        agg.subscribe("30m", self._on_30m)
        agg.subscribe("D",  self._on_daily)

    # ── Bar callbacks ─────────────────────────────────────────────────────────

    def _on_1h(self, bar: Bar) -> None:
        self._htf_val = self._htf_ema.update(bar.close)

    def _on_daily(self, bar: Bar) -> None:
        # Derive prev week H/L by accumulating daily bars into an ISO-week bucket.
        # When the week rolls over, the completed week becomes "prev week".
        iso = bar.ts.astimezone(ET).date().isocalendar()
        week_key = (iso.year, iso.week)

        if self._tw_key is None:
            self._tw_key  = week_key
            self._tw_high = bar.high
            self._tw_low  = bar.low
        elif week_key != self._tw_key:
            # New week started — save completed week as prev
            self._pwh    = self._tw_high
            self._pwl    = self._tw_low
            self._tw_key  = week_key
            self._tw_high = bar.high
            self._tw_low  = bar.low
        else:
            self._tw_high = max(self._tw_high, bar.high)
            self._tw_low  = min(self._tw_low,  bar.low)

        self._pdh = bar.high
        self._pdl = bar.low

    def _on_30m(self, bar: Bar) -> None:  # noqa: C901
        self._bar_idx += 1

        fast    = self._fast.update(bar.close)
        slow    = self._slow.update(bar.close)
        macd_r  = self._macd.update(bar.close)
        atr     = self._atr.update(bar.high, bar.low, bar.close)
        vwap    = self._vwap.update(bar.high, bar.low, bar.close, bar.volume, bar.ts)
        adx_r   = self._adx.update(bar.high, bar.low, bar.close)
        vol_avg = self._vma.update(bar.volume)

        # Gate: all indicators warm + HTF ready
        if None in (fast, slow, atr, vwap, self._htf_val) or macd_r.hist is None or adx_r.adx is None:
            self._p_fast = fast
            self._p_slow = slow
            self._p_hist = macd_r.hist
            return

        if self._p_fast is None:
            self._p_fast = fast
            self._p_slow = slow
            self._p_hist = macd_r.hist
            return

        # ── Crossover ────────────────────────────────────────────────────────
        cross_up   = fast > slow  and self._p_fast <= self._p_slow
        cross_down = fast < slow  and self._p_fast >= self._p_slow

        # ── Conditions ───────────────────────────────────────────────────────
        macd_bull = macd_r.hist > 0 and macd_r.macd > macd_r.signal
        macd_bear = macd_r.hist < 0 and macd_r.macd < macd_r.signal
        htf_bull  = bar.close > self._htf_val
        htf_bear  = bar.close < self._htf_val
        adx_ok    = adx_r.adx >= self.ADX_MIN

        h        = bar.ts.astimezone(ET).hour
        in_sess  = self.SESSION_H[0] <= h < self.SESSION_H[1]
        cool_ok  = (self._bar_idx - self._last_sig) >= self.COOLDOWN

        # ── Strength scoring ──────────────────────────────────────────────────
        prox = atr * self.KEY_ATR_MULT
        macd_exp  = self._p_hist is not None and abs(macd_r.hist) > abs(self._p_hist)
        near_vwap = abs(bar.close - vwap) <= prox
        near_pdh  = self._pdh is not None and abs(bar.close - self._pdh) <= prox
        near_pdl  = self._pdl is not None and abs(bar.close - self._pdl) <= prox
        near_pwh  = self._pwh is not None and abs(bar.close - self._pwh) <= prox
        near_pwl  = self._pwl is not None and abs(bar.close - self._pwl) <= prox
        near_key  = near_pdh or near_pdl or near_pwh or near_pwl or near_vwap
        vol_up    = vol_avg is not None and bar.volume > vol_avg

        # ── Signal gate (no hard VWAP filter for Fredo) ───────────────────────
        base_bull = cross_up   and macd_bull and htf_bull and adx_ok and in_sess and cool_ok
        base_bear = cross_down and macd_bear and htf_bear and adx_ok and in_sess and cool_ok

        if base_bull:
            strength = sum([vol_up, macd_exp, near_vwap, True, near_key])  # True = htfScore always 1
            if strength >= self.MIN_STRENGTH:
                key = self._key_name(near_pwh, near_pwl, near_pdh, near_pdl, near_vwap)
                self._emit("BUY", bar, fast, slow, atr, vwap, adx_r.adx, macd_r, strength, key)
                self._last_sig = self._bar_idx

        elif base_bear:
            strength = sum([vol_up, macd_exp, near_vwap, True, near_key])
            if strength >= self.MIN_STRENGTH:
                key = self._key_name(near_pwh, near_pwl, near_pdh, near_pdl, near_vwap)
                self._emit("SELL", bar, fast, slow, atr, vwap, adx_r.adx, macd_r, strength, key)
                self._last_sig = self._bar_idx

        self._p_fast = fast
        self._p_slow = slow
        self._p_hist = macd_r.hist

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _key_name(near_pwh: bool, near_pwl: bool, near_pdh: bool, near_pdl: bool, near_vwap: bool) -> str:
        if near_pwh:   return "Prev Week High"
        if near_pwl:   return "Prev Week Low"
        if near_pdh:   return "Prev Day High"
        if near_pdl:   return "Prev Day Low"
        if near_vwap:  return "VWAP"
        return ""

    def _emit(
        self, side: str, bar: Bar,
        fast: float, slow: float, atr: float, vwap: float,
        adx: float, macd_r, strength: int, key_level: str,
    ) -> None:
        entry = bar.close
        risk  = atr * self.RISK_MULT
        if side == "BUY":
            stop, t1, t2 = entry - risk, entry + risk * self.T1_R, entry + risk * self.T2_R
        else:
            stop, t1, t2 = entry + risk, entry - risk * self.T1_R, entry - risk * self.T2_R

        payload = {
            "ticker":          self.ticker,
            "side":            side,
            "price":           round(entry, 4),
            "entry":           round(entry, 4),
            "stop":            round(stop, 4),
            "target1":         round(t1, 4),
            "target2":         round(t2, 4),
            "signal_strength": strength,
            "adx":             round(adx, 2),
            "fast_ema":        round(fast, 2),
            "slow_ema":        round(slow, 2),
            "htf_ema":         round(self._htf_val, 2),
            "vwap":            round(vwap, 2),
            "atr":             round(atr, 2),
            "macd_hist":       round(macd_r.hist, 4),
            "key_level":       key_level,
            "volume":          bar.volume,
            "time":            int(bar.ts.timestamp() * 1000),
            "interval":        "30",
        }
        log.info(
            "Fredo %s %s @ %.2f  strength=%d  key=%r  adx=%.1f",
            side, self.ticker, entry, strength, key_level, adx,
        )
        try:
            self.on_signal(payload)
        except Exception:
            log.exception("Fredo: on_signal callback raised")
