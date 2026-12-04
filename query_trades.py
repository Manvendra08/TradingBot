import sqlite3
conn = sqlite3.connect('data/nsebot.db')
conn.row_factory = sqlite3.Row
c = conn.cursor()

print('=== PAPER TRADES TODAY ===')
c.execute("SELECT * FROM paper_trades WHERE date(opened_at) = '2026-12-03' ORDER BY opened_at")
for row in c.fetchall():
    print(dict(row))

print('\n=== LIVE TRADES TODAY ===')
c.execute("SELECT * FROM live_trades WHERE date(opened_at) = '2026-12-03' ORDER BY opened_at")
for row in c.fetchall():
    print(dict(row))

print('\n=== MULTI_LEG TRADES TODAY ===')
c.execute("SELECT * FROM multi_leg_trades WHERE date(opened_at) = '2026-12-03' ORDER BY opened_at")
for row in c.fetchall():
    print(dict(row))

print('\n=== STOCKFUT TRADES TODAY ===')
c.execute("SELECT * FROM stockfut_trades WHERE date(opened_at) = '2026-12-03' ORDER BY opened_at")
for row in c.fetchall():
    print(dict(row))

print('\n=== DECISION AUDIT TODAY ===')
c.execute("SELECT * FROM decision_audit WHERE date(created_at) = '2026-12-03' ORDER BY created_at")
for row in c.fetchall():
    print(dict(row))

conn.close()