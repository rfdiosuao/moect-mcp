"""Only the window worker and the private setup dialog use this module."""
import hashlib
import http.client
import json
import re
import sqlite3
import time
from contextlib import closing
from urllib.parse import urlsplit


def parse_summary(name, raw):
    lines = raw.splitlines()
    if len(lines) < 3 or lines[0] != name:
        return None
    fields = lines[1:-1]
    if fields[0].strip() in ('已置顶', '置顶', '，置顶', ',置顶'):
        fields.pop(0)
    count = 0
    if len(fields) == 2:
        badge = re.fullmatch(r'\[(\d{1,6})条\]', fields.pop(0).strip())
        if not badge:
            return None
        count = int(badge[1])
    if len(fields) != 1 or not fields[0].strip():
        return None
    return count, fields[0], lines[-1].strip()


def incoming(name, old, new, now):
    prev = parse_summary(name, old)
    cur = parse_summary(name, new)
    if not prev or not cur or cur[0] <= prev[0] or cur[1:] == prev[1:]:
        return None
    if not re.fullmatch(r'(?:[01]?\d|2[0-3]):[0-5]\d', cur[2]):
        return None
    hour, minute = map(int, cur[2].split(':'))
    age = ((now.hour-hour)*3600 + (now.minute-minute)*60 + now.second) % 86400
    if age > 90:
        return None
    key = [name, cur[1], (int(now.timestamp())-age)//60]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def enqueue(db, before, entries, now):
    if not entries or not db.execute('SELECT 1 FROM alert_config').fetchone():
        return
    stamp = now.timestamp()
    db.execute('DELETE FROM alert_seen WHERE created < ?', (stamp-86400,))
    batches = []
    for event_id, name, body in entries:
        key = incoming(name, before[name, 'summary'], body, now)
        if not key or not db.execute('INSERT OR IGNORE INTO alert_seen VALUES(?,?)',
                                     (key, stamp)).rowcount:
            continue
        # Keep every range contiguous and readable with one existing MCP call.
        if batches and batches[-1][1]+1 == event_id and event_id-batches[-1][0] < 50:
            batches[-1][1] = event_id
        else:
            batches.append([event_id, event_id, stamp])
    db.executemany('INSERT INTO alert_queue(first_id,last_id,created) VALUES(?,?,?)', batches)


def post(address, after, cursor, test):
    if any(ord(c) <= 32 for c in address) or '\\' in address:
        raise ValueError()
    u = urlsplit(address)
    if u.scheme != 'https' or not u.hostname or u.username is not None or u.fragment:
        raise ValueError()
    path = (u.path or '/') + ('?' + u.query if u.query else '')
    body = json.dumps(dict(source='moect_wechat_v1', after=after, cursor=cursor, test=test))
    with closing(http.client.HTTPSConnection(u.hostname, u.port, timeout=5)) as conn:
        conn.request('POST', path, body, {'Content-Type': 'application/json'})
        return conn.getresponse().status


def configure(path, address):
    import win32crypt
    sealed = win32crypt.CryptProtectData(address.encode(), 'Moect', None, None, None, 1)
    with closing(sqlite3.connect(path)) as db:
        cursor = db.execute('SELECT coalesce(max(id),0) FROM events').fetchone()[0]
        if not 200 <= post(address, cursor, cursor, True) < 300:
            return False
        with db:
            db.execute('DELETE FROM alert_queue')
            db.execute('INSERT OR REPLACE INTO alert_config VALUES(1,?)', (sealed,))
    return True


def deliver(path):
    # One pass per existing capture. Reserve attempts before I/O, never hold
    # the event writer lock during HTTPS. A lost response may cause a retry.
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute('SELECT first_id,last_id FROM alert_queue ORDER BY first_id LIMIT 20').fetchall()
        for first, last in rows:
            with db:
                claim = db.execute("""UPDATE alert_queue SET attempts=attempts+1
                    WHERE first_id=? AND created>=? AND attempts<3
                    AND (SELECT enabled FROM state)=1
                    AND (SELECT count(*) FROM events WHERE id BETWEEN ? AND ?)=?""",
                    (first, time.time()-90, first, last, last-first+1))
                if not claim.rowcount:
                    db.execute('DELETE FROM alert_queue WHERE first_id=?', (first,))
                    continue
                config = db.execute('SELECT sealed FROM alert_config WHERE id=1').fetchone()
            if not config:
                return
            try:
                import win32crypt
                address = win32crypt.CryptUnprotectData(config[0], None, None, None, 1)[1].decode()
                status = post(address, first-1, last, False)
            except Exception:
                continue  # Never log transport exceptions containing the private URL.
            if status < 500 and status not in (408, 425, 429):
                with db:
                    db.execute('DELETE FROM alert_queue WHERE first_id=?', (first,))
