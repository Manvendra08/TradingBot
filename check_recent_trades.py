import sqlite3
from datetime import datetime, date, timedelta

conn = sqlite3.connect('data/nsebot.db')
cursor = conn.cursor()

# Check latest dates in each table
for table, date_col in [
    ('paper_trades', 'opened_at'),
    ('live_trades', 'opened_at'),
    ('multi_leg_trades', 'opened_at'),
    ('stockfut_trades', 'entry_time'),
    ('decision_audit', 'timestamp'),
]:
    cursor.execute(f'SELECT MAX(date({date_col})) FROM {table}')
    result = cursor.fetchone()
    print(f"Latest {table} ({date_col}): {result[0]}")

# Check last 7 days of multi_leg_trades
cursor.execute('''
    SELECT id, symbol, structure, net_premium, total_pnl, opened_at, closed_at, status, reason, exit_reason, trade_mode
    FROM multi_leg_trades
    WHERE date(opened_at) >= date('now', '-7 days')
    ORDER BY opened_at DESC
''')
ml = cursor.fetchall()
print(f"\n=== MULTI-LEG TRADES LAST 7 DAYS ({len(ml)}) ===")
for m in ml:
    print(m)

# Check last 7 days of paper_trades
cursor.execute('''
    SELECT id, symbol, side, option_type, strike, entry_premium, exit_premium, pnl_rupees, opened_at, closed_at, status, reason, exit_reason
    FROM paper_trades
    WHERE date(opened_at) >= date('now', '-7 days')
    ORDER BY opened_at DESC
''')
paper = cursor.fetchall()
print(f"\n=== PAPER TRADES LAST 7 DAYS ({len(paper)}) ===")
for p in paper:
    print(p)

# Check last 7 days of live_trades
cursor.execute('''
    SELECT id, symbol, side, option_type, strike, entry_premium, exit_premium, pnl_rupees, opened_at, closed_at, status, reason, exit_reason
    FROM live_trades
    WHERE date(opened_at) >= date('now', '-7 days')
    ORDER BY opened_at DESC
''')
live = cursor.fetchall()
print(f"\n=== LIVE TRADES LAST 7 DAYS ({len(live)}) ===")
for l in live:
    print(l)

# Check last 7 days of stockfut_trades
cursor.execute('''
    SELECT id, symbol, side, entry_price, exit_price, pnl, entry_time, exit_time, status, exit_reason
    FROM stockfut_trades
    WHERE date(entry_time) >= date('now', '-7 days')
    ORDER BY entry_time DESC
''')
sf = cursor.fetchall()
print(f"\n=== STOCKFUT TRADES LAST 7 DAYS ({len(sf)}) ===")
for s in sf:
    print(s)

conn.close()