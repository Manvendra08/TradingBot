import sqlite3
conn = sqlite3.connect('data/nsebot.db')
conn.row_factory = sqlite3.Row
c = conn.cursor()

# Decision audit for today
c.execute("SELECT * FROM decision_audit WHERE date(timestamp) = '2026-12-03' ORDER BY timestamp")
print('\n=== DECISION AUDIT TODAY ===')
for row in c.fetchall():
    print(dict(row))

conn.close()