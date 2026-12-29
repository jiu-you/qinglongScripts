"""Qinglong PushPlus digest: planned slots, real completions, persistent outbox."""
import contextlib
import functools
import html
import importlib.abc
import importlib.machinery
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = Path(os.getenv('dir_data', '/ql/data'))
CST = timezone(timedelta(hours=8))
HOUR = 3600000


def settings():
    policy = json.loads((ROOT / 'settings.json').read_text())
    mode = (os.getenv('NOTIFY_DIGEST_MODE') or os.getenv('QL_NOTIFY_MODE')
            or policy.get('mode', 'instant')).strip().lower()
    if mode != 'digest' or not os.getenv('PUSH_PLUS_TOKEN'):
        return 0
    try:
        hours = int(os.getenv('NOTIFY_DIGEST_INTERVAL_HOURS') or os.getenv('QL_NOTIFY_INTERVAL_HOURS')
                    or policy.get('interval_hours', 2))
    except ValueError:
        hours = 2
    return hours if 1 <= hours <= 24 else 2


@contextlib.contextmanager
def connection(path, readonly=False):
    name = Path(path).resolve().as_uri() + '?mode=ro' if readonly else path
    conn = sqlite3.connect(name, uri=readonly, timeout=8)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def panel():
    return connection(DATA / 'db' / 'database.sqlite', True)


def spool():
    return connection(ROOT / 'state' / 'outbox.sqlite')


def initialize():
    with spool() as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS batches (
                anchor INTEGER PRIMARY KEY, end INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'open', lease INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS members (
                task INTEGER NOT NULL, slot INTEGER NOT NULL, batch INTEGER NOT NULL,
                done INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (task, slot)
            );
            CREATE INDEX IF NOT EXISTS members_batch ON members(batch, done);
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY, batch INTEGER NOT NULL, slot INTEGER NOT NULL,
                task INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL
            );
        ''')


def trigger():
    key = os.getenv('QL_TRIGGER_ID', '')
    if not key.startswith('system-'):
        return None
    with panel() as db:
        row = db.execute('''SELECT cron_id, system_dispatch_at FROM CronTriggers
                            WHERE id=? AND source='system' ''', (key,)).fetchone()
    return row if row and row[1] else None


def project(anchor, end):
    with panel() as db:
        rules = db.execute('SELECT id,schedule FROM Crontabs WHERE isDisabled=0').fetchall()
    result = subprocess.run(['node', str(ROOT / 'slots.cjs')], input=json.dumps(
        {'anchor': anchor, 'end': end, 'rules': rules}), capture_output=True,
        text=True, timeout=8, check=True)
    return [tuple(pair) for pair in json.loads(result.stdout)]


def register(task, slot, hours):
    with spool() as db:
        db.execute('BEGIN IMMEDIATE')
        entry = db.execute('SELECT batch FROM members WHERE task=? AND slot=?', (task, slot)).fetchone()
        if entry:
            return entry[0]
        existing = db.execute('SELECT anchor, state FROM batches WHERE anchor<=? AND end>? ORDER BY anchor DESC LIMIT 1', (slot, slot)).fetchone()
        if existing:
            anchor, state = existing
            if state != 'open':
                return None  # newly scheduled after the frozen batch already closed
            db.execute('INSERT INTO members(task,slot,batch) VALUES (?,?,?)', (task, slot, anchor))
            return anchor
        end = slot + hours * HOUR
        # Do not overlap a batch that already exists if a dispatch arrives late.
        next_batch = db.execute('SELECT MIN(anchor) FROM batches WHERE anchor>?', (slot,)).fetchone()[0]
        if next_batch is not None:
            end = min(end, next_batch)
        members = set(project(slot, end)) | {(task, slot)}
        db.execute('INSERT INTO batches(anchor,end) VALUES (?,?)', (slot, end))
        db.executemany('INSERT INTO members(task,slot,batch) VALUES (?,?,?)',
                       ((i, stamp, slot) for i, stamp in members))
        return slot


def enqueue(title, body):
    hours = settings()
    run = trigger() if hours else None
    if not run:
        return False
    task, slot = run
    anchor = register(task, slot, hours)
    if anchor is None:
        return False
    with spool() as db:
        db.execute('BEGIN IMMEDIATE')
        state = db.execute('SELECT state FROM batches WHERE anchor=?', (anchor,)).fetchone()[0]
        if state != 'open':
            return False
        db.execute('INSERT INTO messages(batch,slot,task,title,body) VALUES (?,?,?,?,?)',
                   (anchor, slot, task, str(title), str(body)))
    return True


def checked_send(original, title, content, *args, **kwargs):
    if not args and not kwargs and content:
        if str(title) not in os.getenv('SKIP_PUSH_TITLE', '').splitlines():
            try:
                if enqueue(title, content):
                    print('[通知] 已加入青龙汇总')
                    return None
            except Exception as exc:
                print(f'[通知] 汇总入队失败，改为直接推送（{type(exc).__name__}）', file=sys.stderr)
    return original(title, content, *args, **kwargs)


class NotifyLoader:
    def __init__(self, original):
        self.original = original

    def create_module(self, spec):
        return self.original.create_module(spec)

    def exec_module(self, module):
        self.original.exec_module(module)
        wrap(module)

    def __getattr__(self, name):
        return getattr(self.original, name)


class NotifyFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname not in ('notify', '__ql_notify__'):
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        if spec and spec.loader and hasattr(spec.loader, 'exec_module'):
            spec.loader = NotifyLoader(spec.loader)
        return spec


def wrap(module):
    original = getattr(module, 'send', None)
    if not callable(original) or getattr(original, '_ql_digest', False):
        return

    @functools.wraps(original)
    def send(title, content, *args, **kwargs):
        return checked_send(original, title, content, *args, **kwargs)
    send._ql_digest = True
    module.send = send


def install():
    if not settings() or not os.getenv('QL_TRIGGER_ID', '').startswith('system-'):
        return
    if not any(isinstance(item, NotifyFinder) for item in sys.meta_path):
        sys.meta_path.insert(0, NotifyFinder())
    for name in ('notify', '__ql_notify__'):
        if name in sys.modules:
            wrap(sys.modules[name])


def reconcile(db, now):
    with panel() as ql:
        for task, slot in db.execute('SELECT task,slot FROM members WHERE done=0 AND slot<=?', (now,)).fetchall():
            if ql.execute('''SELECT 1 FROM CronTriggers WHERE cron_id=? AND source='system'
                              AND system_dispatch_at=? AND finished_at IS NOT NULL LIMIT 1''', (task, slot)).fetchone():
                db.execute('UPDATE members SET done=1 WHERE task=? AND slot=?', (task, slot))


def rendering(anchor, messages):
    stamp = datetime.fromtimestamp(anchor / 1000, CST).strftime('%m-%d %H:%M')
    title = f'青龙任务汇总 · {stamp}（{len(messages)}条）'
    template = os.getenv('PUSH_PLUS_TEMPLATE') or 'html'
    if template == 'html':
        body = '<hr>'.join(f'<b>{html.escape(t)}</b><br>' + html.escape(b).replace('\n', '<br>') for t,b in messages)
    else:
        body = '\n\n'.join(f'【{t}】\n{b}' for t,b in messages)
    return title, body, template


def send_pushplus(anchor, messages):
    title, body, template = rendering(anchor, messages)
    payload = {'token': os.environ['PUSH_PLUS_TOKEN'], 'title': title, 'content': body, 'template': template}
    for field, suffix in (('topic','USER'), ('channel','CHANNEL'), ('webhook','WEBHOOK'),
                          ('callbackUrl','CALLBACKURL'), ('to','TO')):
        if os.getenv('PUSH_PLUS_' + suffix):
            payload[field] = os.environ['PUSH_PLUS_' + suffix]
    request = urllib.request.Request('https://www.pushplus.plus/send', json.dumps(payload).encode(),
                                     {'Content-Type': 'application/json'}, method='POST')
    # Do not redirect a request containing the notification credential.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=10) as response:
        if str(json.load(response).get('code')) != '200':
            raise RuntimeError('PushPlus did not accept the request')


def flush(now, deliver):
    with spool() as db:
        candidates = db.execute('''SELECT anchor FROM batches b WHERE b.state IN ('open','retry','sending')
            AND b.lease<=? AND NOT EXISTS (SELECT 1 FROM members m WHERE m.batch=b.anchor AND m.done=0)
            ORDER BY anchor LIMIT 5''', (now,)).fetchall()
    for (anchor,) in candidates:
        with spool() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('''UPDATE batches SET state='sending',lease=?,attempts=attempts+1
                                 WHERE anchor=? AND lease<=? AND state IN ('open','retry','sending')
                                 AND NOT EXISTS (SELECT 1 FROM members WHERE batch=batches.anchor AND done=0)''',
                              (now + 120000, anchor, now)).rowcount:
                continue
            messages = db.execute('SELECT title,body FROM messages WHERE batch=? ORDER BY slot,task,id', (anchor,)).fetchall()
        try:
            if messages:
                deliver(anchor, messages)
        except Exception as exc:
            print(f'[通知] 汇总推送未获确认，将在后续任务结束时重试（{type(exc).__name__}）', file=sys.stderr)
            with spool() as db:
                db.execute("UPDATE batches SET state='retry',lease=? WHERE anchor=?", (now + 60000, anchor))
        else:
            with spool() as db:
                db.execute("UPDATE batches SET state='done',lease=0 WHERE anchor=?", (anchor,))
                db.execute('DELETE FROM messages WHERE batch=?', (anchor,))
            if messages:
                print(f'[通知] PushPlus 已接收青龙汇总请求（{len(messages)}条）')


def finish(run, hours, now=None, deliver=send_pushplus):
    if run:
        register(*run, hours)
    now = int(time.time() * 1000) if now is None else now
    with spool() as db:
        db.execute('BEGIN IMMEDIATE')
        if run:
            db.execute('UPDATE members SET done=1 WHERE task=? AND slot=?', run)
        reconcile(db, now)
    flush(now, deliver)


def main():
    if sys.argv[1:] == ['init']:
        initialize()
        return
    if sys.argv[1:] not in (['start'], ['finish']):
        raise ValueError('unknown command')
    hours = settings()
    run = trigger() if hours else None
    if not run:
        return
    if sys.argv[1] == 'start':
        register(*run, hours)
    else:
        finish(run, hours)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(f'[通知] 青龙汇总钩子未完成（{type(error).__name__}）', file=sys.stderr)
        sys.exit(1)
