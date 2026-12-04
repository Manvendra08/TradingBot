import sqlite3
from datetime import datetime, date

conn = sqlite3.connect('data/nsebot.db')
cursor = conn.cursor()

today = date.today().isoformat()
print(f"Today: {today}")

# Check schemas
for table in ['paper_trades', 'live_trades', 'multi_leg_trades', 'multi_leg_legs', 'stockfut_trades', 'decision_audit']:
    cursor.execute(f'PRAGMA table_info({table})')
    cols = cursor.fetchall()
    print(f"\n=== {table} columns ===")
    for c in cols:
        print(f"  {c[1]} ({c[2]})")

conn.close()