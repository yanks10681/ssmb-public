"""
Andres — backtested parameter bounds, size matrices, and decision thresholds.
All hard limits live here. andres.py reads these; never hardcodes them.
"""

# Contract sizes per instrument per size mode
# Keys match TRADOVATE_INSTRUMENTS without the "1!" suffix
INSTRUMENT_SIZES = {
    "MNQ": {"full": 2, "reduced": 1, "minimal": 1, "stand_down": 0},
    "MYM": {"full": 4, "reduced": 2, "minimal": 1, "stand_down": 0},
    "MES": {"full": 1, "reduced": 1, "minimal": 1, "stand_down": 0},
    "MCL": {"full": 1, "reduced": 1, "minimal": 0, "stand_down": 0},
    "MGC": {"full": 1, "reduced": 1, "minimal": 0, "stand_down": 0},
}

# Daily loss limit multipliers applied to the base DAILY_LOSS_LIMIT
LOSS_LIMIT_MULTIPLIERS = {
    "full":       1.0,
    "reduced":    0.6,
    "minimal":    0.4,
    "stand_down": 0.0,
}

# VIX thresholds
VIX_REDUCED_THRESHOLD    = 25
VIX_STAND_DOWN_THRESHOLD = 35

# Confidence thresholds
CONFIDENCE_STAND_DOWN = 0.30  # below this → stand_down
CONFIDENCE_FULL       = 0.75  # at or above + trending → full
CONFIDENCE_REDUCED    = 0.55  # at or above → at minimum reduced

# Cynthia briefing staleness window
STALE_HOURS = 2

# Tier 1 events — trigger stand_down when within 30min of market open
TIER1_KEYWORDS = frozenset({
    "fomc", "fed rate", "federal reserve", "nfp", "non-farm", "nonfarm",
    "cpi", "core cpi", "pce", "core pce",
})

# Tier 2 events — trigger size reduction when within 60min of market open
TIER2_KEYWORDS = frozenset({
    "ppi", "retail sales", "gdp", "ism", "pmi",
    "housing", "jolts", "adp", "beige book", "unemployment claims",
    "initial claims", "durable goods",
})

# Prior session losing streak threshold (out of last 3 sessions)
CIRCUIT_BREAKER_STREAK_THRESHOLD = 2  # ≥ 2 CB hits in last 3 sessions → reduced

# Prior 5-session win rate threshold
WIN_RATE_MINIMAL_THRESHOLD = 0.40  # < 40% → minimal

# Cathy session grade feedback
WEAK_GRADES = frozenset({"WEAK", "REVIEW"})
WEAK_GRADE_STREAK_THRESHOLD = 2  # ≥ N consecutive WEAK/REVIEW → cap at reduced

# Nieves intraday regime tighten
REGIME_FLIP_SCORE_THRESHOLD = 2   # abs(intraday_score) must exceed this to trigger tighten
REGIME_TIGHTEN_FACTOR       = 0.5 # tightened limit = original_limit * factor

# ─────────────────────────────────────────────
# EXT-1: Runner Contract
# ─────────────────────────────────────────────

# VIX thresholds for 3:30pm runner overnight decision (spec §EXT-1)
RUNNER_VIX_HOLD_THRESHOLD    = 20   # below → hold with wider trailing stop
RUNNER_VIX_FLATTEN_THRESHOLD = 30   # above → flatten runner at 3:30pm

# Minimum base qty for runner to activate (need ≥ 2 so T1 takes half and runner gets 1)
RUNNER_MIN_QTY = 2

# Per-instrument trail distance in price points — TBD via backtest (spec marks these as open questions)
# These are conservative starting values based on approximate 1x 5m ATR estimates
RUNNER_TRAIL_POINTS: dict[str, float] = {
    "MNQ": 15.0,
    "MYM": 100.0,
    "MES": 5.0,
    "MCL": 0.30,
    "MGC": 5.0,
}

# ─────────────────────────────────────────────
# EXT-2: Second Day Play
# ─────────────────────────────────────────────

# Prior day must be breakeven or better (gross P&L >= this) for second day mode
SECOND_DAY_MIN_PRIOR_PNL = 0.0

# ─────────────────────────────────────────────
# EXT-3: Gap and Go
# ─────────────────────────────────────────────

# Minimum gap size (as decimal fraction of price) to qualify for opening range bypass
GAP_AND_GO_THRESHOLD = 0.005  # 0.5%
