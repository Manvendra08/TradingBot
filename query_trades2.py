import sqlite3
conn = sqlite3.connect('data/nsebot.db')
conn.row_factory = sqlite3.Row
c = conn.cursor()

# Check stockfut_trades schema
c.execute("PRAGMA table_info(stockfut_trades)")
print("=== STOCKFUT_TRADES SCHEMA ===")
for row in c.fetchall():
    print(dict(row))

# Check multi_leg_legs schema
c.execute("PRAGMA table_info(multi_leg_legs)")
print("\n=== MULTI_LEG_LEGS SCHEMA ===")
for row in c.fetchall():
    print(dict(row))

# Stockfut trades with correct column
c.execute("SELECT * FROM stockfut_trades WHERE date(entry_time) = '2026-12-03' ORDER BY entry_time")
print('\n=== STOCKFUT TRADES TODAY ===')
for row in c.fetchall():
    print(dict(row))

# Multi-leg legs for today's trades
c.execute("""
    SELECT ml.* FROM multi_leg_legs ml
    JOIN multi_leg_trades mt ON ml.trade_id = mt.id
    WHERE date(mt.opened_at) = '2026-12-03'
    ORDER BY mt.opened_at, ml.leg_order
""")
print('\n=== MULTI_LEG LEGS TODAY ===')
for row in c.fetchall():
    print(dict(row))

# Decision audit
c.execute("SELECT * FROM decision_audit WHERE date(created_at) = '2026-12-03' ORDER BY created_at")
print('\n=== DECISION AUDIT TODAY ===')
for row in c.fetchall():
    print(dict(row))

# Also get all multi_leg_trades with full details
c.execute("SELECT * FROM multi_leg_trades WHERE date(opened_at) = '2026-12-03' ORDER BY opened_at")
print('\n=== MULTI_LEG TRADES TODAY (FULL) ===')
for row in c.fetchall():
    print(dict(row))

conn.close()