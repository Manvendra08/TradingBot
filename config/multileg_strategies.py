"""
Configuration for Multi-Leg Short Options Strategies.

Strategy types, allowed symbols, book-level risk caps, and constraints.
LLM decides the strategy; this config defines the guardrails.
"""

# ── Strategy Types ──────────────────────────────────────────────────
STRATEGY_TYPES = {
    "IRON_CONDOR": "Iron Condor",
    "SHORT_STRANGLE": "Short Strangle",
    "SHORT_STRADDLE": "Short Straddle",
    "BEAR_CALL_SPREAD": "Bear Call Spread",
    "BULL_PUT_SPREAD": "Bull Put Spread",
    "JADE_LIZARD": "Jade Lizard",
    "TFSS_LEGACY": "Short Strangle (Trend)",
    "CUSTOM": "Custom",
}

# ── Allowed Symbols (NSE indices & MCX commodities) ─────────────────────────────
ALLOWED_SYMBOLS = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"}

# ── Book-Level & Symbol-Level Risk Caps ────────────────────────────
# MAX_BOOK_MARGIN: documented combined margin cap per multi-leg book (₹6L),
# consistent with the TFSS tranche risk engine (TFSS_MAX_BOOK_MARGIN ₹5L).
# Entry validation rejects any book whose estimated margin exceeds it.
MAX_BOOK_MARGIN = 600_000.0       # Maximum combined margin per book (₹6L / 600K)
# MAX_SYMBOL_MARGIN: combined open margin per symbol across all books. Must
# remain strictly GREATER than MAX_BOOK_MARGIN so the per-book cap is the
# binding constraint and multi-book symbol exposure stays governed separately.
MAX_SYMBOL_MARGIN = 7_500_000.0   # Maximum combined open margin per symbol across all books (₹75L)
MAX_NET_DELTA = 0.60              # Maximum absolute net delta per book
MAX_NET_VEGA = 500.0              # Maximum net vega exposure
MAX_LEGS_PER_BOOK = 6             # Maximum legs in a single book
MIN_NET_PREMIUM = 2.0             # Minimum net premium collected (₹)

# ── Defined-Risk Wing & Spread Guardrails ───────────────────────────
# Minimum wing width as a percentage of underlying price (prevents ultra-narrow spreads that bleed premium)
MIN_WING_WIDTH_PCT = {
    "NIFTY": 0.005,       # >= 0.50% (~120 pts)
    "BANKNIFTY": 0.006,   # >= 0.60% (~340 pts at 56k spot)
    "FINNIFTY": 0.005,    # >= 0.50% (~120 pts)
    "MIDCPNIFTY": 0.005,  # >= 0.50% (~60 pts)
    "SENSEX": 0.0055,     # >= 0.55% (~396 pts at 72k spot, aligns with 400-500 pt wings)
    "GOLD": 0.005,        # >= 0.50%
    "SILVER": 0.005,      # >= 0.50%
    "DEFAULT": 0.005,     # >= 0.50%
}

# Absolute minimum wing width points per symbol
MIN_WING_WIDTH_POINTS = {
    "NIFTY": 100.0,
    "BANKNIFTY": 250.0,
    "FINNIFTY": 100.0,
    "MIDCPNIFTY": 50.0,
    "SENSEX": 400.0,      # SENSEX 200 pt wings are too narrow; require >= 400 pts (ideally 500+)
    "NATURALGAS": 5.0,    # Natural Gas strike interval is 5.0 pts
    "CRUDEOIL": 50.0,     # Crude Oil strike interval is 50-100 pts
    "GOLD": 500.0,        # Gold wing floor aligned with decision_matrix.json
    "SILVER": 1000.0,     # Silver wing floor aligned with decision_matrix.json
    "DEFAULT": 50.0,
}

# Minimum net credit collected as a fraction of wing width (e.g. 0.25 = collect at least 25% of spread width)
MIN_CREDIT_TO_WIDTH_RATIO = 0.20

# Maximum insurance cost: Long hedge legs cannot consume more than 60% of gross premium collected on short legs (55% for NATURALGAS).
# Per-symbol overrides live in MAX_HEDGE_COST_RATIO_BY_SYMBOL.
MAX_HEDGE_COST_RATIO = 0.60
MAX_HEDGE_COST_RATIO_BY_SYMBOL: dict[str, float] = {
    "NATURALGAS": 0.55,
    "NIFTY": 0.60,
    "BANKNIFTY": 0.60,
    "SENSEX": 0.60,
}


def get_max_hedge_cost_ratio(symbol: str = "") -> float:
    """Return the insurance-debit ceiling (fraction of gross credit) for *symbol*.

    Falls back to MAX_HEDGE_COST_RATIO (0.60) for unlisted symbols.
    """
    base = str(symbol or "").upper().strip().split()[0]
    return MAX_HEDGE_COST_RATIO_BY_SYMBOL.get(base, MAX_HEDGE_COST_RATIO)

# ── Strategy-Specific Constraints ───────────────────────────────────
STRATEGY_CONSTRAINTS = {
    "IRON_CONDOR":     {"min_legs": 4, "max_legs": 4, "all_sell": False},
    "SHORT_STRANGLE":  {"min_legs": 2, "max_legs": 2, "all_sell": True},
    "SHORT_STRADDLE":  {"min_legs": 2, "max_legs": 2, "all_sell": True},
    "BEAR_CALL_SPREAD": {"min_legs": 2, "max_legs": 2, "all_sell": False},
    "BULL_PUT_SPREAD": {"min_legs": 2, "max_legs": 2, "all_sell": False},
    "JADE_LIZARD":     {"min_legs": 3, "max_legs": 3, "all_sell": False},
    "TFSS_LEGACY":     {"min_legs": 2, "max_legs": 6, "all_sell": True},
    "CUSTOM":          {"min_legs": 2, "max_legs": 6, "all_sell": False},
}

# ── Conflicting Strategies ──────────────────────────────────────────
# Don't open conflicting books on the same symbol simultaneously.
CONFLICTING_STRATEGIES = {
    "BULL_PUT_SPREAD":  {"conflicts_with": ["BEAR_CALL_SPREAD"]},
    "BEAR_CALL_SPREAD": {"conflicts_with": ["BULL_PUT_SPREAD"]},
}

# ── Exit Defaults ───────────────────────────────────────────────────
DEFAULT_PROFIT_TARGET_PCT = 0.50   # Close book at 50% of max profit
DEFAULT_STOP_LOSS_PCT = 2.0        # Close book at 200% of max loss (premium sold)
DEFAULT_TIME_DECAY_EXIT_DTE = 0    # 0 = hold through expiry day until 15:25 IST market close square-off

# ── IV Thresholds for Strategy Selection ────────────────────────────
IV_HIGH_THRESHOLD = 20.0     # IV above this = high premium environment
IV_LOW_THRESHOLD = 12.0      # IV below this = low premium, avoid selling


def is_bullish_strategy(strategy: str) -> bool:
    """Return True if the multi-leg strategy has bullish directional bias.

    CUSTOM is not classified (bias depends on legs) and bypasses the direction lock.
    """
    return str(strategy or "").upper() in {"BULL_PUT_SPREAD", "JADE_LIZARD"}


def is_bearish_strategy(strategy: str) -> bool:
    """Return True if the multi-leg strategy has bearish directional bias."""
    return str(strategy or "").upper() in {"BEAR_CALL_SPREAD"}
