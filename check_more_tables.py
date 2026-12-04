import sqlite3
from datetime import datetime, date, timedelta

conn = sqlite3.connect('data/nsebot.db')
cursor = conn.cursor()

# Check sentinel_scan_runs for recent activity
cursor.execute('''
    SELECT * FROM sentinel_scan_runs
    ORDER BY id DESC
    LIMIT 20
''')
sr = cursor.fetchall()
print(f"=== SENTINEL SCAN RUNS (last 20) ===")
for s in sr:
    print(s)

# Check sentinel_incidents
cursor.execute('''
    SELECT * FROM sentinel_incidents
    ORDER BY id DESC
    LIMIT 20
''')
si = cursor.fetchall()
print(f"\n=== SENTINEL INCIDENTS (last 20) ===")
for s in si:
    print(s)

# Check decision_audit for all dates
cursor.execute('''
    SELECT * FROM decision_audit
    ORDER BY timestamp DESC
    LIMIT 20
''')
da = cursor.fetchall()
print(f"\n=== DECISION AUDIT (last 20) ===")
for d in da:
    print(d)

# Check anomaly_alerts
cursor.execute('''
    SELECT * FROM anomaly_alerts
    ORDER BY id DESC
    LIMIT 20
''')
aa = cursor.fetchall()
print(f"\n=== ANOMALY ALERTS (last 20) ===")
for a in aa:
    print(a)

# Check ng_parity_log
cursor.execute('''
    SELECT * FROM ng_parity_log
    ORDER BY id DESC
    LIMIT 20
''')
ng = cursor.fetchall()
print(f"\n=== NG PARITY LOG (last 20) ===")
for n in ng:
    print(n)

# Check shadow_decisions
cursor.execute('''
    SELECT * FROM shadow_decisions
    ORDER BY id DESC
    LIMIT 20
''')
sd = cursor.fetchall()
print(f"\n=== SHADOW DECISIONS (last 20) ===")
for s in sd:
    print(s)

# Check shadow_predictions
cursor.execute('''
    SELECT * FROM shadow_predictions
    ORDER BY id DESC
    LIMIT 20
''')
sp = cursor.fetchall()
print(f"\n=== SHADOW PREDICTIONS (last 20) ===")
for s in sp:
    print(s)

conn.close()