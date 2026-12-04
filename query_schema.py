import sqlite3
conn = sqlite3.connect('data/nsebot.db')
conn.row_factory = sqlite3.Row
c = conn.cursor()

# Check decision_audit schema
c.execute("PRAGMA table_info(decision_audit)")
print("=== DECISION_AUDIT SCHEMA ===")
for row in c.fetchall():
    print(dict(row))

# Decision audit - find the timestamp column
c.execute("SELECT * FROM decision_audit LIMIT 5")
print('\n=== DECISION_AUDIT SAMPLE ===')
for row in c.fetchall():
    print(dict(row))

conn.close()