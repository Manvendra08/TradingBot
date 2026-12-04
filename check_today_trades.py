import sqlite3
from datetime import datetime, date

conn = sqlite3.connect('data/nsebot.db')
cursor = conn.cursor()

today = date.today().isoformat()
print(f"Today: {today}")

# Check paper trades
cursor.execute('SELECT * FROM paper_trades WHERE date(opened_at) = ? ORDER BY opened_at', (today,))
paper = cursor.fetchall()
print(f"\n=== PAPER TRADES TODAY ({len(paper)}) ===")
for p in paper:
    print(p)

# Check live trades
cursor.execute('SELECT * FROM live_trades WHERE date(opened_at) = ? ORDER BY opened_at', (today,))
live = cursor.fetchall()
print(f"\n=== LIVE TRADES TODAY ({len(live)}) ===")
for l in live:
    print(l)

# Check multi-leg trades
cursor.execute('SELECT * FROM multi_leg_trades WHERE date(opened_at) = ? ORDER BY opened_at', (today,))
ml = cursor.fetchall()
print(f"\n=== MULTI-LEG TRADES TODAY ({len(ml)}) ===")
for m in ml:
    print(m)

# Check multi-leg legs - use closed_at or join with multi_leg_trades
cursor.execute('''
    SELECT mll.* FROM multi_leg_legs mll
    JOIN multi_leg_trades mlt ON mll.trade_id = mlt.id
    WHERE date(mlt.opened_at) = ?
    ORDER BY mlt.opened_at
''', (today,))
ml_legs = cursor.fetchall()
print(f"\n=== MULTI-LEG LEGS TODAY ({len(ml_legs)}) ===")
for leg in ml_legs:
    print(leg)

# Check stockfut trades
cursor.execute('SELECT * FROM stockfut_trades WHERE date(entry_time) = ? ORDER BY entry_time', (today,))
sf = cursor.fetchall()
print(f"\n=== STOCKFUT TRADES TODAY ({len(sf)}) ===")
for s in sf:
    print(s)

# Check decision_audit for today
cursor.execute('SELECT * FROM decision_audit WHERE date(timestamp) = ? ORDER BY timestamp', (today,))
da = cursor.fetchall()
print(f"\n=== DECISION AUDIT TODAY ({len(da)}) ===")
for d in da:
    print(d)

conn.close()