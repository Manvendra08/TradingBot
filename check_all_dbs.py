import sqlite3
import os

# Check trades.db in root
for db_path in ['trades.db', 'data/trades.db', 'data/bot.db', 'data/trading.db', 'data/trading_bot.db']:
    if os.path.exists(db_path):
        print(f"\n{'='*80}")
        print(f"Checking {db_path}")
        print(f"{'='*80}")
        try:
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            c = conn.cursor()
            
            # Get all tables
            c.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [row[0] for row in c.fetchall()]
            print(f"Tables: {tables}")
            
            for table in tables:
                c.execute(f"PRAGMA table_info({table})")
                cols = [row[1] for row in c.fetchall()]
                print(f"\n  {table} columns: {cols}")
                
                c.execute(f"SELECT * FROM {table} LIMIT 5")
                rows = c.fetchall()
                if rows:
                    print(f"  Sample data:")
                    for row in rows:
                        print(f"    {dict(row)}")
                else:
                    print(f"  (empty)")
            
            conn.close()
        except Exception as e:
            print(f"  Error: {e}")
