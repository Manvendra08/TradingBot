import sqlite3
from datetime import datetime, date, timedelta

conn = sqlite3.connect('data/nsebot.db')
cursor = conn.cursor()

# Check heavyweight_scans data
cursor.execute('SELECT * FROM heavyweight_scans ORDER BY id DESC LIMIT 10')
hw = cursor.fetchall()
print(f"=== HEAVYWEIGHT SCANS LAST 10 ===")
for h in hw:
    print(h)

# Check scan_summaries data
cursor.execute('SELECT * FROM scan_summaries ORDER BY id DESC LIMIT 10')
ss = cursor.fetchall()
print(f"\n=== SCAN SUMMARIES LAST 10 ===")
for s in ss:
    print(s)

# Check the most recent paper trades in detail (2026-11-13)
cursor.execute('''
    SELECT id, symbol, side, option_type, strike, entry_premium, exit_premium, pnl_rupees, opened_at, closed_at, status, reason, exit_reason, setup_type, decision_reason, confidence_score
    FROM paper_trades
    WHERE date(opened_at) = '2026-11-13'
    ORDER BY opened_at
''')
paper = cursor.fetchall()
print(f"\n=== PAPER TRADES ON 2026-11-13 ({len(paper)}) ===")
for p in paper:
    print(p)

# Check multi_leg_trades for the most recent date
cursor.execute('SELECT MAX(date(opened_at)) FROM multi_leg_trades')
max_date = cursor.fetchone()[0]
print(f"\nLatest multi_leg_trades date: {max_date}")

if max_date:
    cursor.execute('''
        SELECT * FROM multi_leg_trades
        WHERE date(opened_at) = ?
        ORDER BY opened_at
    ''', (max_date,))
    ml = cursor.fetchall()
    print(f"\n=== MULTI-LEG TRADES ON {max_date} ({len(ml)}) ===")
    for m in ml:
        print(m)

conn.close()