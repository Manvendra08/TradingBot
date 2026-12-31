from datetime import date

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from src.engine.accounting import (
    calculate_leg_pnl,
    calculate_single_trade_pnl,
    calculate_transaction_costs,
    calculate_book_pnl,
)

def test_calculate_leg_pnl_base():
    """Verify basic BUY and SELL calculations for profit, loss, and breakeven."""
    # BUY long: profit
    assert calculate_leg_pnl(entry_premium=100.0, current_or_exit_premium=120.0, side='BUY', lots=1, lot_size=25) == 500.0
    # BUY long: loss
    assert calculate_leg_pnl(entry_premium=120.0, current_or_exit_premium=100.0, side='BUY', lots=1, lot_size=25) == -500.0
    # BUY long: breakeven
    assert calculate_leg_pnl(entry_premium=100.0, current_or_exit_premium=100.0, side='BUY', lots=2, lot_size=25) == 0.0

    # SELL short: profit
    assert calculate_leg_pnl(entry_premium=120.0, current_or_exit_premium=100.0, side='SELL', lots=1, lot_size=25) == 500.0
    # SELL short: loss
    assert calculate_leg_pnl(entry_premium=100.0, current_or_exit_premium=120.0, side='SELL', lots=1, lot_size=25) == -500.0
    # SELL short: breakeven
    assert calculate_leg_pnl(entry_premium=100.0, current_or_exit_premium=100.0, side='SELL', lots=2, lot_size=25) == 0.0


def test_calculate_leg_pnl_zero_ltp_and_edge_cases():
    """Verify edge cases: zero LTP (worthless expiration), zero lots, zero lot sizes, and fractions."""
    # Zero LTP: BUY long expires worthless -> full premium loss
    assert calculate_leg_pnl(entry_premium=150.0, current_or_exit_premium=0.0, side='BUY', lots=2, lot_size=25) == -7500.0
    # Zero LTP: SELL short expires worthless -> full premium profit
    assert calculate_leg_pnl(entry_premium=150.0, current_or_exit_premium=0.0, side='SELL', lots=2, lot_size=25) == 7500.0

    # Zero lots -> 0 P&L
    assert calculate_leg_pnl(entry_premium=100.0, current_or_exit_premium=150.0, side='BUY', lots=0, lot_size=25) == 0.0
    assert calculate_leg_pnl(entry_premium=100.0, current_or_exit_premium=50.0, side='SELL', lots=0, lot_size=25) == 0.0

    # Zero lot size -> 0 P&L
    assert calculate_leg_pnl(entry_premium=100.0, current_or_exit_premium=150.0, side='BUY', lots=2, lot_size=0) == 0.0

    # Fractional premiums and precision
    assert calculate_leg_pnl(entry_premium=100.55, current_or_exit_premium=102.30, side='BUY', lots=2, lot_size=30) == round((102.30 - 100.55) * 2 * 30, 2)
    assert calculate_leg_pnl(entry_premium=105.75, current_or_exit_premium=102.25, side='SELL', lots=1, lot_size=50) == round((105.75 - 102.25) * 1 * 50, 2)

    # String normalization and whitespace
    assert calculate_leg_pnl(entry_premium=100.0, current_or_exit_premium=120.0, side=' buy ', lots=1, lot_size=25) == 500.0
    assert calculate_leg_pnl(entry_premium=120.0, current_or_exit_premium=100.0, side=' sell ', lots=1, lot_size=25) == 500.0
    assert calculate_leg_pnl(entry_premium=100.0, current_or_exit_premium=90.0, side='', lots=1, lot_size=10) == 100.0


def test_calculate_transaction_costs_options():
    """Verify options transaction costs for Index (NIFTY) and Stock (RELIANCE)."""
    # 1. Index Option (NIFTY) SELL side
    cost_nifty_sell = calculate_transaction_costs(
        option_type='CE',
        side='SELL',
        entry_premium=200.0,
        entry_underlying=0.0,
        exit_premium=210.0,
        exit_underlying=0.0,
        lot_size=25,
        lots=2,
        symbol='NIFTY',
    )
    assert cost_nifty_sell == 71.13

    # 2. Stock Option (RELIANCE) BUY side
    cost_rel_buy = calculate_transaction_costs(
        option_type='PE',
        side='BUY',
        entry_premium=1000.0,
        entry_underlying=0.0,
        exit_premium=950.0,
        exit_underlying=0.0,
        lot_size=50,
        lots=1,
        symbol='RELIANCE',
    )
    assert cost_rel_buy == 160.94


def test_calculate_transaction_costs_futures_and_mcx():
    """Verify futures transaction costs (Index, Stock, MCX) and MCX commodity options."""
    # 1. Futures NIFTY SELL side
    cost_fut_sell = calculate_transaction_costs(
        option_type='FUT',
        side='SELL',
        entry_premium=0.0,
        entry_underlying=22000.0,
        exit_premium=0.0,
        exit_underlying=22100.0,
        lot_size=25,
        lots=2,
        symbol='NIFTY',
    )
    assert cost_fut_sell == 669.52

    # 2. MCX Commodity Option (NATURALGAS)
    cost_mcx_opt = calculate_transaction_costs(
        option_type='CE',
        side='SELL',
        entry_premium=500.0,
        entry_underlying=0.0,
        exit_premium=520.0,
        exit_underlying=0.0,
        lot_size=250,
        lots=1,
        symbol='NATURALGAS',
    )
    assert cost_mcx_opt == 239.68

    # 3. MCX Commodity Futures (CRUDEOIL) SELL side
    cost_mcx_fut = calculate_transaction_costs(
        option_type='FUT',
        side='SELL',
        entry_premium=0.0,
        entry_underlying=6000.0,
        exit_premium=0.0,
        exit_underlying=5900.0,
        lot_size=100,
        lots=1,
        symbol='CRUDEOIL',
    )
    assert cost_mcx_fut == 149.89


def test_zerodha_published_nse_option_charge_example():
    # Uses the rates published at https://zerodha.com/charges/.
    # Per-trade estimates retain fractional STT instead of contract-note rounding.
    assert calculate_transaction_costs(
        "CE", "BUY", 150, 0, 165, 0, 65, 10, "NIFTY"
    ) == 297.08


def test_zerodha_brokerage_calculator_mcx_futures_example():
    # Default MCX futures example at https://zerodha.com/brokerage-calculator/.
    assert calculate_transaction_costs(
        "FUT", "BUY", 0, 250, 0, 252, 1000, 1, "NATURALGAS"
    ) == 90.43


def test_stock_futures_side_aliases_use_date_of_sell_and_per_order_brokerage():
    dates = {"entry_date": date(2026, 3, 31), "exit_date": date(2026, 4, 1)}
    for side in ("LONG", "BUY"):
        assert calculate_transaction_costs("FUT", side, 0, 100, 0, 200, 10, 1, "TCS", **dates) == 2.15
    for side in ("SHORT", "SELL"):
        assert calculate_transaction_costs("FUT", side, 0, 100, 0, 200, 10, 1, "TCS", **dates) == 1.37


def test_index_settlement_charges_intrinsic_stt_only_for_exercise():
    # No second market trade. ITM longs pay STT on intrinsic value, ITM shorts
    # already paid on the sale premium, and OTM expires with entry fees only.
    assert calculate_transaction_costs(
        "CE", "BUY", 100, 0, 999, 0, 50, 1, "NIFTY", settlement_intrinsic=300,
    ) == 71.95
    assert calculate_transaction_costs(
        "CE", "SELL", 100, 0, 999, 0, 50, 1, "NIFTY", settlement_intrinsic=300,
    ) == 56.80
    assert calculate_transaction_costs(
        "CE", "BUY", 100, 0, 999, 0, 50, 1, "NIFTY", settlement_intrinsic=0,
    ) == 25.85
    assert calculate_single_trade_pnl(
        "CE", "BUY", 0, 0, 100, 999, 1, 50, "NIFTY", settlement_intrinsic=300,
    ) == (200.0, 10_000.0, 9_928.05, 71.95)


def test_calculate_book_pnl_single_and_multi_leg():
    """Verify single-leg and multi-leg open and closed positions."""
    # Single leg open BUY
    legs = [{'side': 'BUY', 'option_type': 'CE', 'entry_premium': 100.0, 'lots': 1, 'status': 'OPEN', 'cmp': 110.0}]
    total, enriched = calculate_book_pnl(legs, lot_size=25, symbol='NIFTY')
    assert total == 250.0
    assert enriched[0]['pnl'] == 250.0
    assert enriched[0]['cmp'] == 110.0

    # Single leg closed SELL
    legs2 = [{'side': 'SELL', 'option_type': 'PE', 'entry_premium': 120.0, 'exit_premium': 100.0, 'lots': 2, 'status': 'CLOSED'}]
    total2, enriched2 = calculate_book_pnl(legs2, lot_size=30, symbol='BANKNIFTY')
    assert total2 == 1200.0
    assert enriched2[0]['pnl'] == 1200.0

    # Mixed open and closed
    legs3 = [
        {'side': 'BUY', 'option_type': 'CE', 'entry_premium': 100.0, 'lots': 1, 'status': 'OPEN', 'cmp': 90.0},
        {'side': 'SELL', 'option_type': 'PE', 'entry_premium': 120.0, 'exit_premium': 130.0, 'lots': 2, 'status': 'CLOSED'},
    ]
    total3, enriched3 = calculate_book_pnl(legs3, lot_size=25, symbol='NIFTY')
    # leg1: (90 - 100) * 1 * 25 = -250
    # leg2: (120 - 130) * 2 * 25 = -500
    assert total3 == -750.0
    assert enriched3[0]['pnl'] == -250.0
    assert enriched3[1]['pnl'] == -500.0


def test_calculate_book_pnl_zero_ltp():
    """Verify zero LTP handling: expired worthless positions must register full loss/profit."""
    # BUY call expires worthless (cmp=0.0) -> full loss of 100 pts * 25 = -2500
    legs_buy_zero = [{'side': 'BUY', 'entry_premium': 100.0, 'cmp': 0.0, 'lots': 1, 'status': 'OPEN'}]
    total_buy, enriched_buy = calculate_book_pnl(legs_buy_zero, lot_size=25, symbol='NIFTY')
    assert total_buy == -2500.0
    assert enriched_buy[0]['pnl'] == -2500.0
    assert enriched_buy[0]['cmp'] == 0.0

    # SELL put expires worthless (cmp=0.0) -> full gain of 80 pts * 25 = +2000
    legs_sell_zero = [{'side': 'SELL', 'entry_premium': 80.0, 'cmp': 0.0, 'lots': 1, 'status': 'OPEN'}]
    total_sell, enriched_sell = calculate_book_pnl(legs_sell_zero, lot_size=25, symbol='NIFTY')
    assert total_sell == 2000.0
    assert enriched_sell[0]['pnl'] == 2000.0
    assert enriched_sell[0]['cmp'] == 0.0

    # CLOSED leg settled at 0.0
    legs_closed_zero = [{'side': 'SELL', 'entry_premium': 60.0, 'exit_premium': 0.0, 'lots': 2, 'status': 'CLOSED'}]
    total_cz, enriched_cz = calculate_book_pnl(legs_closed_zero, lot_size=25, symbol='NIFTY')
    assert total_cz == 3000.0  # 60 * 2 * 25
    assert enriched_cz[0]['pnl'] == 3000.0


def test_calculate_book_pnl_rollover():
    """Verify rollover: near-month leg closed with locked P&L, far-month opened with live P&L."""
    rollover_book = [
        # Near-month closed leg: sold at 150, closed at 30 -> +120 profit
        {
            'symbol': 'NIFTY',
            'option_type': 'CE',
            'side': 'SELL',
            'entry_premium': 150.0,
            'exit_premium': 30.0,
            'lots': 2,
            'status': 'CLOSED',
        },
        # Far-month new leg: sold at 160, current cmp 140 -> +20 unrealized profit
        {
            'symbol': 'NIFTY',
            'option_type': 'CE',
            'side': 'SELL',
            'entry_premium': 160.0,
            'cmp': 140.0,
            'lots': 2,
            'status': 'OPEN',
        },
    ]
    total_pnl, enriched = calculate_book_pnl(rollover_book, lot_size=25, symbol='NIFTY')
    # Leg 1: (150 - 30) * 2 * 25 = 6000.0
    # Leg 2: (160 - 140) * 2 * 25 = 1000.0
    assert total_pnl == 7000.0
    assert enriched[0]['pnl'] == 6000.0
    assert enriched[1]['pnl'] == 1000.0


def test_calculate_book_pnl_strategies():
    """Verify standard derivative multi-leg structures: Short Straddle and Iron Condor."""
    # 1. Short Straddle: Sell 22000 CE @ 120, Sell 22000 PE @ 110. CMP: CE @ 90, PE @ 140
    straddle = [
        {'side': 'SELL', 'option_type': 'CE', 'entry_premium': 120.0, 'cmp': 90.0, 'lots': 1, 'status': 'OPEN'},
        {'side': 'SELL', 'option_type': 'PE', 'entry_premium': 110.0, 'cmp': 140.0, 'lots': 1, 'status': 'OPEN'},
    ]
    tot_straddle, _ = calculate_book_pnl(straddle, lot_size=25, symbol='NIFTY')
    # CE PnL: (120 - 90) * 25 = +750
    # PE PnL: (110 - 140) * 25 = -750
    # Net: 0.0
    assert tot_straddle == 0.0

    # 2. Iron Condor (4 legs)
    iron_condor = [
        # Bull Put wing: Sell 21800 PE @ 60, Buy 21600 PE @ 20
        {'side': 'SELL', 'option_type': 'PE', 'entry_premium': 60.0, 'cmp': 10.0, 'lots': 1, 'status': 'OPEN'},
        {'side': 'BUY', 'option_type': 'PE', 'entry_premium': 20.0, 'cmp': 5.0, 'lots': 1, 'status': 'OPEN'},
        # Bear Call wing: Sell 22200 CE @ 50, Buy 22400 CE @ 15
        {'side': 'SELL', 'option_type': 'CE', 'entry_premium': 50.0, 'cmp': 8.0, 'lots': 1, 'status': 'OPEN'},
        {'side': 'BUY', 'option_type': 'CE', 'entry_premium': 15.0, 'cmp': 2.0, 'lots': 1, 'status': 'OPEN'},
    ]
    tot_ic, enriched_ic = calculate_book_pnl(iron_condor, lot_size=25, symbol='NIFTY')
    # Leg 1: (60 - 10) * 25 = +1250
    # Leg 2: (5 - 20) * 25 = -375
    # Leg 3: (50 - 8) * 25 = +1050
    # Leg 4: (2 - 15) * 25 = -325
    # Total = 1250 - 375 + 1050 - 325 = 1600.0
    assert tot_ic == 1600.0
    assert [leg['pnl'] for leg in enriched_ic] == [1250.0, -375.0, 1050.0, -325.0]


def test_calculate_book_pnl_immutability():
    """Verify that calculate_book_pnl is a pure function that does not mutate caller's inputs."""
    original_leg = {'side': 'BUY', 'option_type': 'CE', 'entry_premium': 100.0, 'cmp': 110.0, 'status': 'OPEN'}
    original_legs_list = [original_leg]

    total, enriched = calculate_book_pnl(original_legs_list, lot_size=25, symbol='NIFTY')
    assert 'pnl' not in original_leg
    assert 'pnl' in enriched[0]


def test_dashboard_open_book_pnl_includes_fees_and_zero_premium_exits(monkeypatch):
    import dashboard_server as dashboard
    from config.settings import LOT_SIZES

    monkeypatch.setattr(dashboard, "_q", lambda sql, params: [])
    legs = [
        {"status": "CLOSED", "side": "SELL", "option_type": "CE", "entry_premium": 20, "exit_premium": 0, "lots": 1},
        {"status": "OPEN", "side": "BUY", "option_type": "CE", "entry_premium": 5, "lots": 1},
    ]
    row = {"status": "OPEN", "symbol": "NIFTY", "is_multileg": True, "legs": legs}
    lot_size = LOT_SIZES["NIFTY"]
    expected, _ = calculate_book_pnl(legs, lot_size, "NIFTY", deduct_transaction_costs=True)

    dashboard._enrich_open_trades_with_live_pnl([row])

    assert row["legs"][0]["cmp"] == 0
    assert row["gross_pnl_rupees"] == 20 * lot_size
    assert row["pnl_rupees"] == expected


def test_calculate_book_pnl_premium_fallbacks_and_costs():
    """Verify current_premium and entry_premium fallback paths for OPEN/CLOSED legs and transaction deduction."""
    # Stock futures costs (sell-side STT rate 0.05%)
    c_stock_fut = calculate_transaction_costs(
        option_type='FUT', side='SELL', entry_premium=0, entry_underlying=1000,
        exit_premium=0, exit_underlying=1050, lot_size=100, lots=1, symbol='TCS'
    )
    assert c_stock_fut == 103.97

    # Closed leg with current_premium fallback
    legs_cl_cp = [{'side': 'SELL', 'entry_premium': 100, 'current_premium': 80, 'status': 'CLOSED'}]
    pnl_cl_cp, _ = calculate_book_pnl(legs_cl_cp, lot_size=10)
    assert pnl_cl_cp == 200.0

    # Closed leg with entry_premium fallback
    legs_cl_fb = [{'side': 'SELL', 'entry_premium': 100, 'status': 'CLOSED'}]
    pnl_cl_fb, _ = calculate_book_pnl(legs_cl_fb, lot_size=10)
    assert pnl_cl_fb == 0.0

    # Open leg with current_premium fallback
    legs_op_cp = [{'side': 'BUY', 'entry_premium': 100, 'current_premium': 120, 'status': 'OPEN'}]
    pnl_op_cp, _ = calculate_book_pnl(legs_op_cp, lot_size=10)
    assert pnl_op_cp == 200.0

    # Open leg with entry_premium fallback
    legs_op_fb = [{'side': 'BUY', 'entry_premium': 100, 'status': 'OPEN'}]
    pnl_op_fb, _ = calculate_book_pnl(legs_op_fb, lot_size=10)
    assert pnl_op_fb == 0.0

    # Deduct transaction costs
    legs_tx = [{'side': 'BUY', 'option_type': 'CE', 'entry_premium': 100, 'cmp': 110, 'status': 'OPEN'}]
    net_pnl, _ = calculate_book_pnl(legs_tx, lot_size=25, symbol='NIFTY', deduct_transaction_costs=True)
    assert net_pnl == 196.39


if __name__ == '__main__':
    test_calculate_leg_pnl_base()
    test_calculate_leg_pnl_zero_ltp_and_edge_cases()
    test_calculate_transaction_costs_options()
    test_calculate_transaction_costs_futures_and_mcx()
    test_calculate_book_pnl_single_and_multi_leg()
    test_calculate_book_pnl_zero_ltp()
    test_calculate_book_pnl_rollover()
    test_calculate_book_pnl_strategies()
    test_calculate_book_pnl_immutability()
    test_calculate_book_pnl_premium_fallbacks_and_costs()
    print('All comprehensive accounting test cases passed successfully!')
