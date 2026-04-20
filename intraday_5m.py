"""
Mando — intraday 5m signal engine.

Subscribes to 5m and 3m bars from a BarAggregator.
Calls on_signal(payload) on every confirmed signal.

The payload dict is byte-for-byte compatible with the TradingView /webhook
format so it can be routed through app.py's existing handler unchanged in a
future phase without any structural changes.

Usage:
    agg    = BarAggregator()
    engine = MandoEngine("MNQ1!", on_signal=my_handler)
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


class MandoEngine:
    """
    5m Mando signal detector — mirrors SSMB_Intraday_5m.pine logic.

    Hard entry filters: 5/13 EMA crossover, MACD direction, VWAP proximity
    (within 1×ATR), 3m EMA HTF alignment, ADX ≥ 20, session window, cooldown.

    Signal strength (0–4): volume above 20-bar avg (+1), MACD expanding (+1),
    near VWAP (within 0.3×ATR, +1), HTF aligned with cross (+1, always 1 on signal).
    Gate: strength ≥ 3.

    Sessions (ET): 08:00–11:00  and  13:00–15:00.  Hard close 15:30.
    """

    # ── Pine-default parameters ───────────────────────────────────────────────
    FAST_LEN      = 5
    SLOW_LEN      = 13
    HTF_LEN       = 8        # 3m EMA
    MACD_FAST     = 12
    MACD_SLOW     = 26
    MACD_SIG      = 9
    ATR_LEN       = 14
    ADX_LEN       = 14
    ADX_MIN       = 20
    VWAP_ATR_MULT = 1.0      # hard proximity filter (atr × this)
    KEY_ATR_MULT  = 0.3      # near-key-level / near-vwap score (atr × this)
    VOL_MA_LEN    = 20
    RISK_MULT     = 1.0
    T1_R          = 0.75
    T2_R          = 1.50
    MIN_STRENGTH  = 3        # of 4
    COOLDOWN      = 3        # bars
    # Session windows as (start_hour_inclusive, end_hour_exclusive) ET
    SESSIONS      = [(8, 11), (13, 15)]
    HARD_CLOSE    = (15, 30) # (hour, minute) ET

    def __init__(self, ticker: str, on_signal: Callable[[dict], None]) -> None:
        self.ticker    = ticker
        self.on_signal = on_signal

        # 5m indicators
        self._fast = EMA(self.FAST_LEN)
        self._slow = EMA(self.SLOW_LEN)
        self._macd = MACD(self.MACD_FAST, self.MACD_SLOW, self.MACD_SIG)
        self._atr  = ATR(self.ATR_LEN)
        self._vwap = VWAP()
        self._adx  = ADX(self.ADX_LEN)
        self._vma  = SMA(self.VOL_MA_LEN)  # volume moving average

        # 3m HTF — updated by _on_3m, read by _on_5m
        self._htf_ema  = EMA(self.HTF_LEN)
        self._htf_val: float | None = None

        # Previous-bar state for crossover / MACD-expansion detection
        self._p_fast: float | None = None
        self._p_slow: float | None = None
        self._p_hist: float | None = None

        # Previous day H/L (populated by daily bar callback)
        self._pdh: float | None = None
        self._pdl: float | None = None

        # Cooldown tracking
        self._bar_idx  = 0
        self._last_sig = -999

    # ── BarAggregator wiring ──────────────────────────────────────────────────

    def attach(self, agg: BarAggregator) -> None:
        """Subscribe to 3m, 5m, and D bars on *agg*."""
        agg.subscribe("3m", self._on_3m)
        agg.subscribe("5m", self._on_5m)
        agg.subscribe("D",  self._on_daily)

    # ── Bar callbacks ─────────────────────────────────────────────────────────

    def _on_3m(self, bar: Bar) -> None:
        self._htf_val = self._htf_ema.update(bar.close)

    def _on_daily(self, bar: Bar) -> None:
        self._pdh = bar.high
        self._pdl = bar.low

    def _on_5m(self, bar: Bar) -> None:  # noqa: C901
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
        vwap_ok   = abs(bar.close - vwap) <= atr * self.VWAP_ATR_MULT
        htf_bull  = bar.close > self._htf_val
        htf_bear  = bar.close < self._htf_val
        adx_ok    = adx_r.adx >= self.ADX_MIN

        ts_et    = bar.ts.astimezone(ET)
        h, m     = ts_et.hour, ts_et.minute
        past_hc  = h > self.HARD_CLOSE[0] or (h == self.HARD_CLOSE[0] and m >= self.HARD_CLOSE[1])
        in_sess  = any(s <= h < e for s, e in self.SESSIONS) and not past_hc
        cool_ok  = (self._bar_idx - self._last_sig) >= self.COOLDOWN

        # ── Strength scoring ──────────────────────────────────────────────────
        macd_exp     = self._p_hist is not None and abs(macd_r.hist) > abs(self._p_hist)
        near_vwap_kl = abs(bar.close - vwap) <= atr * self.KEY_ATR_MULT
        near_pdh     = self._pdh is not None and abs(bar.close - self._pdh) <= atr * self.KEY_ATR_MULT
        near_pdl     = self._pdl is not None and abs(bar.close - self._pdl) <= atr * self.KEY_ATR_MULT
        vol_up       = vol_avg is not None and bar.volume > vol_avg

        # ── Signal gate ───────────────────────────────────────────────────────
        base_bull = cross_up   and macd_bull and vwap_ok and htf_bull and adx_ok and in_sess and cool_ok
        base_bear = cross_down and macd_bear and vwap_ok and htf_bear and adx_ok and in_sess and cool_ok

        if base_bull:
            # htfScore always 1 on signal; vwapScore uses KEY_ATR_MULT
            strength = sum([vol_up, macd_exp, near_vwap_kl, True])  # True = htfScore
            if strength >= self.MIN_STRENGTH:
                key = "Prev Day High" if near_pdh else ("Prev Day Low" if near_pdl else ("VWAP" if near_vwap_kl else ""))
                self._emit("BUY", bar, fast, slow, atr, vwap, adx_r.adx, macd_r, strength, key)
                self._last_sig = self._bar_idx

        elif base_bear:
            strength = sum([vol_up, macd_exp, near_vwap_kl, True])
            if strength >= self.MIN_STRENGTH:
                key = "Prev Day High" if near_pdh else ("Prev Day Low" if near_pdl else ("VWAP" if near_vwap_kl else ""))
                self._emit("SELL", bar, fast, slow, atr, vwap, adx_r.adx, macd_r, strength, key)
                self._last_sig = self._bar_idx

        self._p_fast = fast
        self._p_slow = slow
        self._p_hist = macd_r.hist

    # ── Payload builder ───────────────────────────────────────────────────────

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
            "interval":        "5",
        }
        log.info(
            "Mando %s %s @ %.2f  strength=%d  key=%r  adx=%.1f",
            side, self.ticker, entry, strength, key_level, adx,
        )
        try:
            self.on_signal(payload)
        except Exception:
            log.exception("Mando: on_signal callback raised")
