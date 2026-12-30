"""Tests for trade plan and lot sizing math in stock futures."""

from src.engine.trade_plan import calculate_future_sl_target
from src.engine.capital_allocator import calculate_future_lots, split_lots
from src.stockfut.levels import Zone


def test_split_lots():
    assert split_lots(5) == (2, 3)
    assert split_lots(2) == (1, 1)
    assert split_lots(4) == (2, 2)
    assert split_lots(3) == (1, 2)


def test_calculate_future_lots_sizing():
    capital = 10000000.0  # 1 Cr
    budget_pct = 0.75     # ₹75,000 budget
    # Case 1: Moderate risk per lot = 20 pts * 500 = ₹10,000
    # floor(75k / 10k) = 7 lots
    lots, skip_reason = calculate_future_lots(
        sl_distance=20.0, lot_size=500, capital=capital, budget_pct=budget_pct
    )
    assert skip_reason is None
    assert lots == 7

    # Case 2: Budget gives 1 lot, but minimum 2 lots applies
    # sl_dist = 50, lot_size = 1000 -> risk_per_lot = 50k
    # floor(75k / 50k) = 1 lot -> bumped to 2 lots
    # 2 lots * 50k = 100k > hard cap (75k * 1.25 = 93.75k) -> skips with MIN_LOTS_BREACH
    lots_breach, skip_breach = calculate_future_lots(
        sl_distance=50.0, lot_size=1000, capital=capital, budget_pct=budget_pct
    )
    assert lots_breach == 0
    assert skip_breach == "MIN_LOTS_BREACH"

    # Case 3: 2 lots fits within 1.25x hard cap
    # sl_dist = 40, lot_size = 1000 -> risk_per_lot = 40k
    # 2 lots * 40k = 80k <= 93.75k -> succeeds with 2 lots
    lots_2, skip_2 = calculate_future_lots(
        sl_distance=40.0, lot_size=1000, capital=capital, budget_pct=budget_pct
    )
    assert skip_2 is None
    assert lots_2 == 2


def test_t1_under_1_6r_returns_none():
    # Long setup: entry = 1000, ATR = 20.
    # Support at 980 -> sl = 980 - 0.25*20 = 975 -> sl_dist = 25 (1.25x ATR).
    # Resistance at 1030 -> t1 = 1030 - 0.05*20 = 1029 -> t1_dist = 29 -> R:R = 29/25 = 1.16 < 1.6R
    # Should fail geometry gate
    zones = [
        Zone(low=978.0, high=980.0, kind="SUPPORT", strength=3),
        Zone(low=1030.0, high=1032.0, kind="RESISTANCE", strength=3),
    ]
    res = calculate_future_sl_target(entry=1000.0, side="LONG", zones=zones, atr=20.0)
    assert res is None


def test_sl_outside_atr_band_returns_none():
    # Long setup: ATR = 20. Permitted SL dist: 15 to 40 (0.75 - 2.0x ATR).
    # Support way too far at 940 -> sl_dist = 1000 - (940 - 5) = 65 > 40
    zones = [
        Zone(low=938.0, high=940.0, kind="SUPPORT", strength=3),
        Zone(low=1200.0, high=1205.0, kind="RESISTANCE", strength=3),
    ]
    res = calculate_future_sl_target(entry=1000.0, side="LONG", zones=zones, atr=20.0)
    assert res is None


def test_opposing_zone_too_close_returns_none():
    # Long setup: entry = 1000, ATR = 20.
    # Support at 980 -> sl = 975 -> sl_dist = 25.
    # Opposing zone buffer = 0.5 * sl_dist = 12.5.
    # If a resistance zone is at 1008 (distance 8 < 12.5), it must fail.
    zones = [
        Zone(low=978.0, high=980.0, kind="SUPPORT", strength=3),
        Zone(low=1008.0, high=1010.0, kind="RESISTANCE", strength=3),
        Zone(low=1100.0, high=1105.0, kind="RESISTANCE", strength=3),
    ]
    res = calculate_future_sl_target(entry=1000.0, side="LONG", zones=zones, atr=20.0)
    assert res is None


def test_short_is_mirror_of_long():
    # Short setup: entry = 1000.0, ATR = 20.0
    # Resistance at 1020 -> sl = 1020 + 0.25*20 = 1025 -> sl_dist = 25 (1.25x ATR)
    # Support at 950 -> t1 = 950 + 0.05*20 = 951 -> t1_dist = 49 -> R:R = 49/25 = 1.96 >= 1.6R
    # Second support at 900 -> t2 = 900 + 1 = 901
    zones = [
        Zone(low=1020.0, high=1022.0, kind="RESISTANCE", strength=3),
        Zone(low=948.0, high=950.0, kind="SUPPORT", strength=3),
        Zone(low=898.0, high=900.0, kind="SUPPORT", strength=3),
    ]
    plan = calculate_future_sl_target(entry=1000.0, side="SHORT", zones=zones, atr=20.0)
    assert plan is not None
    assert plan["sl"] == 1027.0
    assert plan["t1"] == 951.0
    assert plan["t2"] == 901.0
    assert plan["r_t1"] >= 1.4


def test_t2_always_beyond_t1_when_single_opposing_zone_exceeds_2_5r():
    # Single resistance far enough that T1 > 2.5R (mirrors ITC 10-Dec: entry=300.95, sl=296.45, t1=312.47)
    zones = [
        Zone(low=297.5, high=299.0, kind="SUPPORT", strength=3),
        Zone(low=312.67, high=314.0, kind="RESISTANCE", strength=3),
    ]
    plan_long = calculate_future_sl_target(entry=300.95, side="LONG", zones=zones, atr=4.0)
    assert plan_long is not None
    assert plan_long["t2"] > plan_long["t1"] > 300.95

    zones_short = [
        Zone(low=301.0, high=302.5, kind="RESISTANCE", strength=3),
        Zone(low=286.0, high=287.5, kind="SUPPORT", strength=3),
    ]
    plan_short = calculate_future_sl_target(entry=299.0, side="SHORT", zones=zones_short, atr=4.0)
    assert plan_short is not None
    assert plan_short["t2"] < plan_short["t1"] < 299.0


def test_tight_support_sl_and_bluesky_fallback():
    # Entry tight to support (0.55x ATR) with no overhead resistance (breakout)
    zones = [Zone(low=994.0, high=998.0, kind="SUPPORT", strength=3)]
    # sl = 994 - 0.25*20 = 989 -> sl_dist = 11 (0.55x ATR)
    plan = calculate_future_sl_target(entry=1000.0, side="LONG", zones=zones, atr=20.0)
    assert plan is not None
    assert plan["sl"] == 989.0
    assert plan["r_t1"] == 1.4
    assert plan["t1"] == 1015.4
    assert plan["t2"] == 1027.5

    # Shorter than 0.55x ATR (e.g. 0.45x ATR) still rejected
    too_tight = [Zone(low=996.0, high=999.0, kind="SUPPORT", strength=3)]
    assert calculate_future_sl_target(entry=1000.0, side="LONG", zones=too_tight, atr=20.0) is None


def test_t2_capped_at_max_t2_r_when_second_zone_is_far():
    # Mirrors MARUTI 2026-12-29 SHORT: second support zone is 7.24R away -> capped at 4.0R
    zones_short = [
        Zone(low=13169.25, high=13198.04, kind="RESISTANCE", strength=3),
        Zone(low=12577.60, high=12606.40, kind="SUPPORT", strength=5),
        Zone(low=11167.60, high=11196.40, kind="SUPPORT", strength=4),
    ]
    plan_short = calculate_future_sl_target(entry=13020.0, side="SHORT", zones=zones_short, atr=287.9)
    assert plan_short is not None
    assert plan_short["sl"] == 13270.02
    assert plan_short["t1"] == 12620.80
    assert plan_short["t2"] == 12019.94  # unrounded sl_dist = 250.015 -> 13020 - 4*250.015

    # Mirror LONG: distant second resistance capped at 4.0R
    zones_long = [
        Zone(low=975.0, high=980.0, kind="SUPPORT", strength=3),
        Zone(low=1050.0, high=1055.0, kind="RESISTANCE", strength=3),
        Zone(low=1250.0, high=1255.0, kind="RESISTANCE", strength=3),
    ]
    plan_long = calculate_future_sl_target(entry=1000.0, side="LONG", zones=zones_long, atr=20.0)
    assert plan_long is not None
    assert plan_long["t2"] == 1120.0  # sl=970 -> sl_dist=30 -> 1000 + 4*30

