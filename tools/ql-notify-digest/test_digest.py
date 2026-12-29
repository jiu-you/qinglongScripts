import importlib
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from ql_notify_digest import CST, HOUR
import ql_notify_digest as q

root = Path(sys.argv[1])
q.DATA = root
os.environ['PUSH_PLUS_TOKEN'] = 'not-a-real-token'
os.environ['QL_NOTIFY_MODE'] = 'digest'
assert q.settings() == 2
os.environ['QL_NOTIFY_INTERVAL_HOURS'] = '3'
assert q.settings() == 3
os.environ['QL_NOTIFY_INTERVAL_HOURS'] = 'invalid'
assert q.settings() == 2
os.environ.pop('QL_NOTIFY_INTERVAL_HOURS')
os.environ['QL_NOTIFY_MODE'] = 'digest'
os.environ['QL_NOTIFY_INTERVAL_HOURS'] = '2'
os.environ['NOTIFY_DIGEST_MODE'] = 'instant'
assert q.settings() == 0
os.environ['NOTIFY_DIGEST_MODE'] = 'digest'
os.environ['NOTIFY_DIGEST_INTERVAL_HOURS'] = '4'
assert q.settings() == 4
os.environ.pop('NOTIFY_DIGEST_MODE')
os.environ.pop('NOTIFY_DIGEST_INTERVAL_HOURS')
os.environ.pop('QL_NOTIFY_INTERVAL_HOURS')
assert q.settings() == 2

(root/'db').mkdir(parents=True)
(root/'state').mkdir()
q.spool = lambda: q.connection(root/'state'/'test.sqlite')
with q.panel.__globals__['connection'](root/'db'/'database.sqlite') as db:
    db.executescript('''CREATE TABLE Crontabs (id INTEGER,schedule TEXT,isDisabled INTEGER);
    CREATE TABLE CronTriggers (id TEXT, cron_id INTEGER, source TEXT, system_dispatch_at INTEGER, finished_at INTEGER);''')
    db.executemany('INSERT INTO Crontabs VALUES(?,?,?)', [(1,'0 7 * * *',0),(2,'30 8 * * *',0),
        (3,'30 8 * * *',0),(4,'0 9 * * *',0),(5,'45 8 * * *',1),(6,'0 12 * * *',0),(7,'0 14 * * *',0)])

def ts(h, m=0):
    return int(datetime(2026,12,30,h,m,tzinfo=CST).timestamp() * 1000)

def start(task, slot):
    key = f'system-{task}-test'
    with q.connection(root/'db'/'database.sqlite') as db:
        db.execute("INSERT INTO CronTriggers VALUES (?,?,'system',?,NULL)", (key,task,slot))
    os.environ['QL_TRIGGER_ID'] = key
    assert q.trigger() == (task,slot)

q.initialize()
assert set(q.project(ts(7),ts(9))) == {(1,ts(7)),(2,ts(8,30)),(3,ts(8,30))}
assert (4,ts(9)) in q.project(ts(7),ts(10))
received = []
def sink(anchor, rows):
    received.append((anchor,rows))

fake_module = root/'notify.py'
fake_module.write_text('def send(title, content):\n    return ("instant", title, content)\n')
sys.path.insert(0,str(root))
start(1,ts(7))
q.install()
from notify import send
assert send('early','A') is None
q.finish((1,ts(7)),2,ts(7,1),sink)
assert not received
start(2,ts(8,30))
assert send('late','B') is None
q.finish((2,ts(8,30)),2,ts(8,32),sink)
assert not received
start(3,ts(8,30))
q.finish((3,ts(8,30)),2,ts(8,36),sink)
assert received == [(ts(7), [('early','A'),('late','B')])]
q.finish((3,ts(8,30)),2,ts(8,37),sink)
assert len(received) == 1
start(4,ts(9))
q.finish((4,ts(9)),2,ts(9,1),sink)
assert len(received) == 1  # empty group
start(6,ts(12))
assert send('retry','C') is None
def reject(*args):
    raise OSError('synthetic')
q.finish((6,ts(12)),2,ts(12,1),reject)
with q.spool() as db:
    assert db.execute('SELECT state FROM batches WHERE anchor=?',(ts(12),)).fetchone() == ('retry',)
start(7,ts(14))
q.finish((7,ts(14)),2,ts(14,1),sink)
assert received[-1] == (ts(12), [('retry','C')])
os.environ['QL_TRIGGER_ID']='manual-test'
assert send('manual','D') == ('instant','manual','D')
os.environ['QL_NOTIFY_MODE']='instant'
start(1,ts(7))
assert send('switched','E') == ('instant','switched','E')
print('PASS: variable interval, schedule boundaries, simultaneous tasks, early flush, empty group, duplicate suppression, retry, manual and instant modes')
