import sqlite3
conn = sqlite3.connect('data/nsebot.db')
conn.row_factory = sqlite3.Row
c = conn.cursor()

# Multi-leg legs for today's trades (no leg_order column)
c.execute("""
    SELECT ml.* FROM multi_leg_legs ml
    JOIN multi_leg_trades mt ON ml.trade_id = mt.id
    WHERE date(mt.opened_at) = '2026-12-03'
    ORDER BY mt.opened_at, ml.id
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

# Live trades full
c.execute("SELECT * FROM live_trades WHERE date(opened_at) = '2026-12-03' ORDER BY opened_at")
print('\n=== LIVE TRADES TODAY (FULL) ===')
for row in c.fetchall():
    print(dict(row))

# Paper trades full
c.execute("SELECT * FROM paper_trades WHERE date(opened_at) = '2026-12-03' ORDER BY opened_at")
print('\n=== PAPER TRADES TODAY (FULL) ===')
for row in c.fetchall():
    print(dict(row))

conn.close()