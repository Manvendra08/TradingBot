import sqlite3
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
DB_PATH = "/home/ubuntu/nsebot/data/nsebot.db"

today_ist = datetime.now(IST).date()
start_utc = datetime(today_ist.year, today_ist.month, today_ist.day, tzinfo=IST).astimezone(timezone.utc)
end_utc = start_utc + timedelta(days=1)

print("Auditing trades for IST date " + str(today_ist) + " (UTC window " + start_utc.isoformat() + " to " + end_utc.isoformat() + ")")
print("=" * 80)

conn = sqlite3.connect(DB_PATH)
conn.row_factory = sqlite3.Row
cur = conn.cursor()

tables = [("paper_trades", "opened_at"), ("live_trades", "opened_at"), ("stockfut_trades", "entry_time"), ("decision_audit", "timestamp")]
for table, ts_col in tables:
    cur.execute("SELECT * FROM " + table + " WHERE datetime(" + ts_col + ") >= datetime(?) AND datetime(" + ts_col + ") < datetime(?) ORDER BY " + ts_col, (start_utc.isoformat(), end_utc.isoformat()))
    rows = cur.fetchall()
    print("\n### " + table + " (" + str(len(rows)) + ")")
    for r in rows:
        print(dict(r))

cur.execute("SELECT * FROM multi_leg_trades WHERE datetime(opened_at) >= datetime(?) AND datetime(opened_at) < datetime(?) ORDER BY opened_at", (start_utc.isoformat(), end_utc.isoformat()))
ml = cur.fetchall()
print("\n### multi_leg_trades (" + str(len(ml)) + ")")
for r in ml:
    print(dict(r))

if ml:
    ids = ",".join(str(r["id"]) for r in ml)
    cur.execute("SELECT * FROM multi_leg_legs WHERE trade_id IN (" + ids + ") ORDER BY trade_id, id")
    legs = cur.fetchall()
    print("\n### multi_leg_legs (" + str(len(legs)) + ")")
    for r in legs:
        print(dict(r))

conn.close()
