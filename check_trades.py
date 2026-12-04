import sqlite3
import os

conn = sqlite3.connect('data/nsebot.db')
conn.row_factory = sqlite3.Row
c = conn.cursor()

# Check for the book_id mentioned in user's message
c.execute('SELECT * FROM multi_leg_trades WHERE book_id LIKE ?', ('%d92f1bdb%',))
print('Multi-leg trades with book_id d92f1bdb:')
for row in c.fetchall():
    print(dict(row))

# Check paper_trades with leg_group_id containing TFSS or NAT
c.execute('SELECT * FROM paper_trades WHERE leg_group_id LIKE ? OR leg_group_id LIKE ?', ('%NAT%', '%TFSS%'))
print('\nPaper trades with NAT/TFSS leg_group_id:')
for row in c.fetchall():
    print(dict(row))

# Check all multi_leg_trades
c.execute('SELECT * FROM multi_leg_trades')
print('\nAll multi_leg_trades:')
for row in c.fetchall():
    print(dict(row))

# Check all paper_trades
c.execute('SELECT * FROM paper_trades')
print('\nAll paper_trades:')
for row in c.fetchall():
    print(dict(row))

# Check live_trades
c.execute('SELECT * FROM live_trades')
print('\nAll live_trades:')
for row in c.fetchall():
    print(dict(row))

# Check if there's a different database file
for root, dirs, files in os.walk('.'):
    for f in files:
        if f.endswith('.db') or f.endswith('.sqlite'):
            print(f'\nFound DB: {os.path.join(root, f)}')

conn.close()