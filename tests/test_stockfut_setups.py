"""Tests for stock futures setups, bias, matrix permissions, and watchlist."""

from src.stockfut.levels import Zone
from src.stockfut.setups import (
    stock_bias,
    bias_label,
    matrix_permission,
    calculate_setup_score,
    is_daily_reversal,
    open_check,
    prepare_entry_quote,
    midday_recheck,
    is_retryable_skip,
    WatchRow,
)


def test_cumulative_depth_uses_the_worst_eligible_level_and_keeps_an_exit_check():
    from dataclasses import replace

    row = WatchRow(
        scan_date="2026-12-18", scan_time="19:30:00", symbol="RELIANCE",
        tradingsymbol="RELIANCE26DECFUT", expiry="2026-12-29", side="LONG", bias="BULL",
        score=90, planned_entry=1000.0, sl=980.0, t1=1040.0, t2=1060.0,
        lots=2, lot_size=250, r_multiple=2.0,
    )
    limits = dict(max_spread_pct=0.10, hard_max_spread_pct=0.20, max_spread_sl_ratio=0.10)
    quote = {
        "price": 1000.0, "bid": 999.8, "ask": 1000.2, "bid_qty": 250, "ask_qty": 250,
        "depth": {
            "buy": [{"price": 999.8, "quantity": 250}, {"price": 999.2, "quantity": 250}],
            "sell": [{"price": 1000.2, "quantity": 250}, {"price": 1000.8, "quantity": 250}],
        },
    }
    result, reason = prepare_entry_quote(row, quote, **limits)
    assert reason == "OK"
    assert result["entry_limit_price"] == 1000.8
    result, reason = prepare_entry_quote(replace(row, side="SHORT", sl=1020.0), quote, **limits)
    assert reason == "OK"
    assert result["entry_limit_price"] == 999.2
    assert "entry_limit_price" not in quote

    quote["depth"]["sell"][1]["price"] = 1003.0
    result, reason = prepare_entry_quote(row, quote, **limits)
    assert not result and reason == "INSUFFICIENT_ENTRY_DEPTH" and is_retryable_skip(reason)
    result, reason = prepare_entry_quote(replace(row, side="SHORT", sl=1020.0), quote, **limits)
    assert not result and reason == "INSUFFICIENT_EXIT_DEPTH" and is_retryable_skip(reason)
    quote["depth"] = {}
    result, reason = prepare_entry_quote(row, quote, **limits)
    assert not result and reason == "MISSING_OR_INVALID_DEPTH" and is_retryable_skip(reason)


def test_matrix_permission_cells():
    # Countertrend entries require score >= 90
    perm = matrix_permission("STRONG_BEAR", "RISK_ON")
    assert perm == ("SHORT", 90)

    assert matrix_permission("BULL", "RISK_OFF") == ("LONG", 90)

    # STRONG_BULL in RISK_ON requires score >= 65
    assert matrix_permission("STRONG_BULL", "RISK_ON") == ("LONG", 65)


def test_neutral_bias_never_trades():
    assert matrix_permission("NEUTRAL", "RISK_ON") is None
    assert matrix_permission("NEUTRAL", "NEUTRAL") is None
    assert matrix_permission("NEUTRAL", "RISK_OFF") is None


def test_stock_bias_scoring():
    # Bull conditions: EMA20>50 rising (+1), RS>=70 (+1), OI 20d Long Buildup (+1), Sector RS>=66 (+1) = +4
    f_strong_bull = {
        "close": 1500.0,
        "ema20": 1480.0,
        "ema50": 1420.0,
        "ema20_slope": 0.5,
        "ema50_slope": 0.3,
        "adx14": 25.0,
        "rs_rank_index": 75.0,
        "rs_rank_sector": 72.0,
        "oi_flow_20d": "LONG_BUILDUP",
    }
    score = stock_bias(f_strong_bull)
    assert score == 4
    assert bias_label(score) == "STRONG_BULL"

    # Bear conditions
    f_bear = {
        "close": 900.0,
        "ema20": 920.0,
        "ema50": 960.0,
        "ema20_slope": -0.4,
        "ema50_slope": -0.2,
        "adx14": 22.0,
        "rs_rank_index": 25.0,
        "rs_rank_sector": 28.0,
        "oi_flow_20d": "SHORT_BUILDUP",
    }
    score_b = stock_bias(f_bear)
    assert score_b == -4
    assert bias_label(score_b) == "STRONG_BEAR"


def test_reversal_upper_35_close_arms_long():
    # Zone at 980 (Support). Low touches 980. High is 1000. Close is 995 (upper 25% of range).
    daily = [
        {"high": 1010.0, "low": 990.0, "close": 992.0},
        {"high": 1000.0, "low": 980.0, "close": 995.0},
    ]
    zones = [Zone(low=978.0, high=980.0, kind="SUPPORT", strength=3)]
    rev = is_daily_reversal(
        side="LONG", daily=daily, zones=zones, atr=20.0, oi_flow_20d="NONE"
    )
    assert rev == "UPPER_35"


def test_reversal_requires_zone_touch():
    # Low at 995, support zone at 980 -> distance = 15 > 0.3*20 (6.0) -> No touch!
    daily = [
        {"high": 1010.0, "low": 990.0, "close": 992.0},
        {"high": 1005.0, "low": 995.0, "close": 1002.0},
    ]
    zones = [Zone(low=978.0, high=980.0, kind="SUPPORT", strength=3)]
    rev = is_daily_reversal(
        side="LONG", daily=daily, zones=zones, atr=20.0, oi_flow_20d="LONG_BUILDUP"
    )
    assert rev is None


def test_prior_close_branch_needs_20d_long_buildup():
    # Touches 980. Bar close = 993 > prev close (990). Range = 980 to 1010 (close in middle, not upper 35%).
    daily = [
        {"high": 1010.0, "low": 990.0, "close": 990.0},
        {"high": 1010.0, "low": 980.0, "close": 993.0},
    ]
    zones = [Zone(low=978.0, high=980.0, kind="SUPPORT", strength=3)]

    # With Long Buildup in 20d OI flow -> passes branch (b)
    rev_ok = is_daily_reversal(
        side="LONG", daily=daily, zones=zones, atr=20.0, oi_flow_20d="LONG_BUILDUP"
    )
    assert rev_ok == "PRIOR_CLOSE_OI"

    # Without Long Buildup -> None
    rev_fail = is_daily_reversal(
        side="LONG", daily=daily, zones=zones, atr=20.0, oi_flow_20d="SHORT_BUILDUP"
    )
    assert rev_fail is None


def test_open_check_gates():
    row = WatchRow(
        scan_date="2026-11-23",
        scan_time="19:30:00",
        symbol="RELIANCE",
        tradingsymbol="RELIANCE26NOVFUT",
        expiry="2026-11-26",
        side="LONG",
        bias="STRONG_BULL",
        score=85,
        planned_entry=1300.0,
        sl=1260.0,
        t1=1370.0,
        t2=1410.0,
        lots=2,
        lot_size=250,
        r_multiple=1.75,
    )
    atr = 30.0  # max drift = 0.3 * 30 = 9.0

    # OK case: open at 1304.0, tight spread
    ok, reason = open_check(row, quote={"price": 1304.0, "bid": 1303.9, "ask": 1304.1}, atr=atr)
    assert ok is True

    # Drift too wide: open at 1315.0 (> 9.0 drift)
    ok_drift, reason_drift = open_check(row, quote={"price": 1315.0, "bid": 1314.9, "ask": 1315.1}, atr=atr)
    assert ok_drift is False
    assert "PRICE_DRIFT_EXCEEDED" in reason_drift

    # SL breached: open at 1255.0 (< 1260.0)
    ok_sl, reason_sl = open_check(row, quote={"price": 1255.0, "bid": 1254.9, "ask": 1255.1}, atr=atr)
    assert ok_sl is False
    assert "SL_BREACHED_AT_OPEN" in reason_sl

    # Wide spread: bid 1290, ask 1310 (spread > 0.05%)
    ok_spread, reason_spread = open_check(row, quote={"price": 1300.0, "bid": 1290.0, "ask": 1310.0}, atr=atr)
    assert ok_spread is False
    assert "WIDE_SPREAD" in reason_spread

    # Configured wider tolerances (0.6x ATR drift, 0.10% spread) allow typical overnight gap & open spread
    ok_cfg_drift, reason_cfg_drift = open_check(
        row,
        quote={"price": 1315.0, "bid": 1314.5, "ask": 1315.5},
        atr=atr,
        max_drift_atr=0.6,
        max_spread_pct=0.10,
    )
    assert ok_cfg_drift is True, reason_cfg_drift


def test_retryable_skip_classification():
    assert is_retryable_skip("PRICE_DRIFT_EXCEEDED (15.30 > 13.49)") is True
    assert is_retryable_skip("WIDE_SPREAD (0.120% > 0.100%)") is True
    assert is_retryable_skip("MAX_POSITIONS_REACHED (6 >= 6)") is True
    assert is_retryable_skip("SL_BREACHED_AT_OPEN (1255.0 <= 1260.0)") is False
    assert is_retryable_skip("IN_BAN_LIST") is False
    assert is_retryable_skip("ALREADY_OPEN") is False


def test_midday_recheck_gates():
    row = WatchRow(
        scan_date="2026-11-25",
        scan_time="19:30:00",
        symbol="RELIANCE",
        tradingsymbol="RELIANCE26DECFUT",
        expiry="2026-12-31",
        side="LONG",
        bias="STRONG_BULL",
        score=85,
        planned_entry=1300.0,
        sl=1260.0,
        t1=1364.0,
        t2=1400.0,
        lots=2,
        lot_size=250,
        r_multiple=1.6,
    )
    atr = 30.0

    # Valid pullback with intraday low safely above SL: R = (1364-1304)/(1304-1260) = 1.36R >= 1.25R
    ok, reason = midday_recheck(
        row,
        quote={"price": 1304.0, "bid": 1303.9, "ask": 1304.1, "ohlc": {"low": 1285.0, "high": 1310.0}},
        atr=atr,
    )
    assert ok is True, reason

    # SL touched earlier in morning session even though LTP recovered
    ok_touch, reason_touch = midday_recheck(
        row,
        quote={"price": 1300.0, "bid": 1299.9, "ask": 1300.1, "ohlc": {"low": 1259.5, "high": 1305.0}},
        atr=atr,
    )
    assert ok_touch is False and "SL_TOUCHED_INTRADAY" in reason_touch

    # Too close to SL (cushion < 0.4 * 30 = 12.0): rejects falling knife despite high R
    ok_knife, reason_knife = midday_recheck(
        row,
        quote={"price": 1265.0, "bid": 1264.9, "ask": 1265.1, "ohlc": {"low": 1263.0, "high": 1290.0}},
        atr=atr,
    )
    assert ok_knife is False and "TOO_CLOSE_TO_SL" in reason_knife

    # Chased too high (LTP 1320 -> R = 44/60 = 0.73R < 1.25R)
    ok_chase, reason_chase = midday_recheck(
        row,
        quote={"price": 1320.0, "bid": 1319.9, "ask": 1320.1, "ohlc": {"low": 1295.0, "high": 1322.0}},
        atr=atr,
    )
    assert ok_chase is False and "REWARD_RISK_INSUFFICIENT" in reason_chase

    # Regime flipped against BULL LONG (BULL x RISK_OFF is disallowed in matrix)
    bull_row = WatchRow(
        scan_date="2026-11-25",
        scan_time="19:30:00",
        symbol="RELIANCE",
        tradingsymbol="RELIANCE26DECFUT",
        expiry="2026-12-31",
        side="LONG",
        bias="BULL",
        score=78,
        planned_entry=1300.0,
        sl=1260.0,
        t1=1364.0,
        t2=1400.0,
        lots=2,
        lot_size=250,
        r_multiple=1.6,
    )
    ok_reg, reason_reg = midday_recheck(
        bull_row,
        quote={"price": 1304.0, "bid": 1303.9, "ask": 1304.1, "ohlc": {"low": 1290.0, "high": 1310.0}},
        atr=atr,
        current_regime="RISK_OFF",
    )
    assert ok_reg is False and "REGIME_FLIPPED" in reason_reg


def test_risk_adjusted_spread_gate():
    # PRESTIGE case: 0.156% spread (~2.74 on 1754) vs 47.23 SL = 5.8% of 1R -> allowed under 0.20% hard cap & 10% 1R cap
    prestige = WatchRow(
        scan_date="2026-12-11",
        scan_time="19:30:00",
        symbol="PRESTIGE",
        tradingsymbol="PRESTIGE26DECFUT",
        expiry="2026-12-31",
        side="LONG",
        bias="STRONG_BULL",
        score=90,
        planned_entry=1754.0,
        sl=1706.77,
        t1=1885.80,
        t2=1960.0,
        lots=2,
        lot_size=225,
        r_multiple=2.79,
    )
    q_prestige = {"price": 1754.0, "bid": 1752.63, "ask": 1755.37, "ohlc": {"low": 1740.0, "high": 1765.0}}
    ok_open, reason_open = open_check(
        prestige, q_prestige, atr=35.0, max_drift_atr=0.6,
        max_spread_pct=0.10, hard_max_spread_pct=0.20, max_spread_sl_ratio=0.10,
    )
    assert ok_open is True, reason_open
    ok_mid, reason_mid = midday_recheck(
        prestige, q_prestige, atr=35.0,
        max_spread_pct=0.10, hard_max_spread_pct=0.20, max_spread_sl_ratio=0.10,
    )
    assert ok_mid is True, reason_mid

    # Tight-SL setup (1% SL = 10 pts) with 0.15% spread (1.5 pts = 15% of 1R > 10%) -> rejected
    tight_sl = WatchRow(
        scan_date="2026-12-11",
        scan_time="19:30:00",
        symbol="TIGHTSL",
        tradingsymbol="TIGHTSL26DECFUT",
        expiry="2026-12-31",
        side="LONG",
        bias="STRONG_BULL",
        score=85,
        planned_entry=1000.0,
        sl=990.0,
        t1=1025.0,
        t2=1040.0,
        lots=2,
        lot_size=500,
        r_multiple=2.5,
    )
    ok_tight, reason_tight = open_check(
        tight_sl, {"price": 1000.0, "bid": 999.25, "ask": 1000.75}, atr=15.0,
        max_drift_atr=0.6, max_spread_pct=0.10, hard_max_spread_pct=0.20, max_spread_sl_ratio=0.10,
    )
    assert ok_tight is False and "WIDE_SPREAD" in reason_tight

    # Hard ceiling (>0.20%) rejected even when SL is huge (5% SL)
    wide_sl = WatchRow(
        scan_date="2026-12-11",
        scan_time="19:30:00",
        symbol="ILLIQUID",
        tradingsymbol="ILLIQUID26DECFUT",
        expiry="2026-12-31",
        side="LONG",
        bias="STRONG_BULL",
        score=85,
        planned_entry=1000.0,
        sl=950.0,
        t1=1100.0,
        t2=1150.0,
        lots=2,
        lot_size=500,
        r_multiple=2.0,
    )
    ok_hard, reason_hard = open_check(
        wide_sl, {"price": 1000.0, "bid": 998.75, "ask": 1001.25}, atr=40.0,
        max_drift_atr=0.6, max_spread_pct=0.10, hard_max_spread_pct=0.20, max_spread_sl_ratio=0.10,
    )
    assert ok_hard is False and "WIDE_SPREAD" in reason_hard


def test_setup_score_directional_oi():
    base = {
        "adx14": 25.0,
        "ema20_slope": 0.5,
        "rs_rank_index": 75.0,
        "rs_rank_sector": 72.0,
        "vol_vs_avg": 1.0,
    }
    bull_long_oi = calculate_setup_score({**base, "oi_flow_20d": "LONG_BUILDUP", "oi_flow_5d": "LONG_BUILDUP"}, "STRONG_BULL", "RISK_ON")
    bull_short_oi = calculate_setup_score({**base, "oi_flow_20d": "SHORT_BUILDUP", "oi_flow_5d": "SHORT_BUILDUP"}, "STRONG_BULL", "RISK_ON")
    assert bull_long_oi - bull_short_oi >= 20

    bull_covering_no_5d = calculate_setup_score({**base, "oi_flow_20d": "SHORT_COVERING", "oi_flow_5d": "NONE"}, "STRONG_BULL", "RISK_ON")
    bull_covering_with_5d = calculate_setup_score({**base, "oi_flow_20d": "SHORT_COVERING", "oi_flow_5d": "LONG_BUILDUP"}, "STRONG_BULL", "RISK_ON")
    assert bull_covering_with_5d > bull_covering_no_5d

    bear_short_oi = calculate_setup_score({**base, "rs_rank_index": 25.0, "rs_rank_sector": 25.0, "oi_flow_20d": "SHORT_BUILDUP", "oi_flow_5d": "SHORT_BUILDUP"}, "STRONG_BEAR", "RISK_OFF")
    bear_long_oi = calculate_setup_score({**base, "rs_rank_index": 25.0, "rs_rank_sector": 25.0, "oi_flow_20d": "LONG_BUILDUP", "oi_flow_5d": "LONG_BUILDUP"}, "STRONG_BEAR", "RISK_OFF")
    assert bear_short_oi - bear_long_oi >= 20


def test_stock_bias_missing_sector_no_double_vote():
    # Without sector data, NIFTY RS=75 should give +1 (RS criterion), NOT +2 (Sector RS criterion stays 0)
    f_no_sector = {
        "close": 1500.0,
        "ema20": 1480.0,
        "ema50": 1420.0,
        "ema20_slope": 0.5,
        "ema50_slope": 0.3,
        "adx14": 25.0,
        "rs_rank_index": 75.0,
        "rs_rank_sector": 50.0,
        "has_sector_rs": False,
        "oi_flow_20d": "LONG_BUILDUP",
    }
    assert stock_bias(f_no_sector) == 3  # +1 trend, +1 RS, +1 OI, 0 sector


def test_open_check_parity_hygiene_and_live_rr():
    row = WatchRow(
        scan_date="2026-12-11",
        scan_time="19:30:00",
        symbol="RELIANCE",
        tradingsymbol="RELIANCE26DECFUT",
        expiry="2026-12-31",
        side="LONG",
        bias="BULL",
        score=78,
        planned_entry=1000.0,
        sl=980.0,
        t1=1030.0,
        t2=1050.0,
        lots=2,
        lot_size=250,
        r_multiple=1.50,
    )
    q_ok = {"price": 1000.0, "bid": 999.8, "ask": 1000.2}

    ok_ban, rsn_ban = open_check(row, q_ok, atr=25.0, ban_list={"RELIANCE"})
    assert ok_ban is False and rsn_ban == "IN_BAN_LIST"

    ok_evt, rsn_evt = open_check(row, q_ok, atr=25.0, events_dict={"RELIANCE": ["EARNINGS"]})
    assert ok_evt is False and rsn_evt == "EVENT_BLACKOUT"

    ok_reg, rsn_reg = open_check(row, q_ok, atr=25.0, current_regime="RISK_OFF")
    assert ok_reg is False and "REGIME_FLIPPED" in rsn_reg

    # Gap up to 1010 within 0.6*ATR (15) drift shrinks R:R to (1030-1010)/(1010-980) = 0.67R < 1.25R
    ok_rr, rsn_rr = open_check(
        row, {"price": 1010.0, "bid": 1009.8, "ask": 1010.2}, atr=25.0,
        max_drift_atr=0.6, min_r_multiple=1.25,
    )
    assert ok_rr is False and "REWARD_RISK_INSUFFICIENT" in rsn_rr


def test_open_check_rejects_missing_depth_mwpl_and_near_expiry():
    from datetime import date
    row = WatchRow(
        scan_date="2026-12-11", scan_time="19:30:00", symbol="RELIANCE",
        tradingsymbol="RELIANCE26DECFUT", expiry="2026-12-15", side="LONG", bias="BULL",
        score=80, planned_entry=1000.0, sl=980.0, t1=1030.0, t2=1050.0,
        lots=2, lot_size=250, r_multiple=1.50,
    )
    ok_d, rsn_d = open_check(row, {"price": 1000.0}, atr=25.0, require_depth=True)
    assert ok_d is False and ("INVALID_DEPTH" in rsn_d or "MISSING_OR_INVALID_DEPTH" in rsn_d)

    q_ok = {"price": 1000.0, "bid": 999.8, "ask": 1000.2}
    ok_m, rsn_m = open_check(row, q_ok, atr=25.0, mwpl_dict={"RELIANCE": 85.0}, mwpl_max=80.0)
    assert ok_m is False and "HIGH_MWPL" in rsn_m

    ok_e, rsn_e = open_check(row, q_ok, atr=25.0, asof=date(2026, 12, 15), min_sessions_near=1)
    assert ok_e is False and "NEAR_EXPIRY" in rsn_e


def test_build_watchlist_reverses_on_cash_zones_with_basis_shift():
    from src.stockfut.setups import build_watchlist
    from src.stockfut.universe import Contract
    # Cash close = 1000, low = 980 touches raw support [978, 982], upper 35% close
    daily = [{"open": 990.0, "high": 1005.0, "low": 988.0, "close": 995.0, "volume": 100000} for _ in range(29)]
    daily.append({"open": 992.0, "high": 1005.0, "low": 980.0, "close": 1000.0, "volume": 150000})
    contract = Contract(symbol="TEST", tradingsymbol="TEST26DECFUT", expiry="2026-12-31", lot_size=250, sessions_to_expiry=10, token=1)
    feat = {
        "close": 1000.0, "ema20": 980.0, "ema50": 950.0, "ema20_slope": 0.4, "ema50_slope": 0.2,
        "adx14": 25.0, "atr14": 20.0, "rs_rank_index": 75.0, "rs_rank_sector": 75.0,
        "oi_flow_20d": "LONG_BUILDUP", "oi_flow_5d": "LONG_BUILDUP", "vol_vs_avg": 1.3,
    }
    raw_zones = [
        Zone(low=978.0, high=982.0, kind="SUPPORT", strength=3),
        Zone(low=1060.0, high=1070.0, kind="RESISTANCE", strength=3),
    ]
    wl = build_watchlist(
        universe=[contract], features_map={"TEST": feat}, zones_map={"TEST": raw_zones},
        regime="RISK_ON", asof_date="2026-12-14", capital=10_000_000.0,
        daily_candles_map={"TEST": daily}, live_basis_map={"TEST": 20.0}, persist=False,
    )
    assert len(wl) == 1
    assert wl[0].planned_entry == 1020.0


def test_countertrend_permissions_are_symmetric_and_configurable() -> None:
    from config.stockfut_loader import load_stockfut_config
    from src.stockfut.setups import countertrend_config

    baseline = load_stockfut_config()
    trial = countertrend_config(baseline)
    for bias, regime, side in (
        ("BEAR", "RISK_ON", "SHORT"), ("BULL", "RISK_OFF", "LONG"),
    ):
        for label, shadow_minimum in ((bias, 80), ("STRONG_" + bias, 75)):
            assert matrix_permission(label, regime, baseline) == (side, 90)
            assert matrix_permission(label, regime, trial) == (side, shadow_minimum)
            assert calculate_setup_score({}, label, regime, cfg=baseline) == (
                calculate_setup_score({}, label, regime) + 7
            )
    trial["matrix_permissions"]["BEAR"]["RISK_ON"]["min_score"] = 93
    assert matrix_permission("BEAR", "RISK_ON", baseline) == ("SHORT", 90)


def test_setup_score_uses_configured_weights() -> None:
    feature = {"adx14": 30, "ema20_slope": 0.2, "rs_rank_index": 50, "rs_rank_sector": 50}
    cfg = {"scoring_weights": {"trend": 40, "relative_strength": 35, "oi_flow": 25, "regime_fit": 0}}
    assert calculate_setup_score(feature, "BULL", "RISK_ON", cfg=cfg) == 75


def test_rejection_counts_and_read_only_scan(monkeypatch) -> None:
    from src.stockfut import setups
    from src.stockfut.universe import Contract

    def unexpected_write(**kwargs: object) -> None:
        raise AssertionError("Read-only replay attempted a write")

    monkeypatch.setattr(setups, "log_stockfut_decision", unexpected_write)
    monkeypatch.setattr(setups, "is_daily_reversal", lambda **kwargs: "TEST")
    monkeypatch.setattr(setups, "calculate_future_sl_target", lambda **kwargs: None)
    features = {
        "A": {"rs_rank_index": 80, "rs_rank_sector": 80, "oi_flow_20d": "LONG_BUILDUP"},
        "B": {"rs_rank_index": 20, "rs_rank_sector": 20},
        "C": {},
    }
    drops: dict[str, str] = {}
    rows = setups.build_watchlist(
        universe=[Contract(s, s, "2026-12-29", 1, 5) for s in features],
        features_map=features, zones_map={s: [Zone(90, 95, "SUPPORT", 3)] for s in features},
        regime="RISK_ON", asof_date="2026-12-14", persist=False, drop_reasons=drops,
    )
    counts = setups.scan_counts(features, drops, rows)
    assert counts["GEOMETRY_FAILED"]["LONG"] == 1
    assert counts["SCORE_BELOW_MIN"]["SHORT"] == 1
    assert counts["MISSING_FEATURES"]["UNCLASSIFIED"] == 1
    assert sum(sum(group.values()) for group in counts.values()) == 3


def test_shadow_short_at_threshold_still_requires_valid_geometry() -> None:
    from config.stockfut_loader import load_stockfut_config
    from src.stockfut.setups import build_watchlist, countertrend_config
    from src.stockfut.universe import Contract

    daily = [{"high": 1010, "low": 990, "close": 1005} for _ in range(29)]
    daily.append({"high": 1020, "low": 995, "close": 1000})
    feat = {
        "close": 1000, "ema20": 1020, "ema50": 1050, "ema20_slope": -0.2,
        "ema50_slope": -0.2, "adx14": 40, "atr14": 20, "rs_rank_index": 0,
        "oi_flow_5d": "SHORT_BUILDUP", "vol_vs_avg": 1.3,
        "rs_rank_sector": 0, "has_sector_rs": True, "oi_flow_20d": "SHORT_BUILDUP",
    }
    zones = [Zone(1018, 1022, "RESISTANCE", 3), Zone(930, 940, "SUPPORT", 3)]
    baseline = load_stockfut_config()
    trial = countertrend_config(baseline)
    drops: dict[str, str] = {}

    def scan(cfg: dict) -> list[WatchRow]:
        drops.clear()
        return build_watchlist(
            [Contract("TEST", "TEST26DECFUT", "2026-12-29", 250, 10)],
            {"TEST": feat}, {"TEST": zones}, "RISK_ON", "2026-12-14",
            cfg=cfg, daily_candles_map={"TEST": daily}, persist=False, drop_reasons=drops,
        )

    assert [(row.side, row.score) for row in scan(baseline)] == [("SHORT", 92)]
    assert [(row.side, row.score) for row in scan(trial)] == [("SHORT", 92)]
    feat["adx14"] = 20
    assert scan(baseline) == []
    assert drops["TEST"] == "SCORE_BELOW_MIN(87<90)"
    assert [(row.side, row.score) for row in scan(trial)] == [("SHORT", 87)]
    feat["adx14"] = 40
    zones[1] = Zone(980, 990, "SUPPORT", 3)
    assert scan(trial) == []
    assert drops["TEST"] == "GEOMETRY_FAILED"


def test_reversal_upper_lower_35_requires_matching_candle_body() -> None:
    zones_sup = [Zone(low=2616.0, high=2623.0, kind="SUPPORT", strength=3)]
    # Red candle with late closing spike (SRF 2026-12-21 unsettled glitch) must NOT pass UPPER_35
    red_daily = [
        {"open": 2680.0, "high": 2680.0, "low": 2620.8, "close": 2666.5},
        {"open": 2663.0, "high": 2664.0, "low": 2631.2, "close": 2655.0},
    ]
    assert is_daily_reversal("LONG", red_daily, zones_sup, atr=60.35, oi_flow_20d="NONE") is None

    # Bullish green candle closing in upper 35% passes
    green_daily = [
        {"open": 2680.0, "high": 2680.0, "low": 2620.8, "close": 2666.5},
        {"open": 2640.0, "high": 2664.0, "low": 2631.2, "close": 2655.0},
    ]
    assert is_daily_reversal("LONG", green_daily, zones_sup, atr=60.35, oi_flow_20d="NONE") == "UPPER_35"

    # Green candle closing in lower 35% must NOT pass LOWER_35 for SHORT
    zones_res = [Zone(low=2660.0, high=2670.0, kind="RESISTANCE", strength=3)]
    green_short_daily = [
        {"open": 2650.0, "high": 2670.0, "low": 2645.0, "close": 2660.0},
        {"open": 2640.0, "high": 2668.0, "low": 2635.0, "close": 2645.0},
    ]
    assert is_daily_reversal("SHORT", green_short_daily, zones_res, atr=30.0, oi_flow_20d="NONE") is None
