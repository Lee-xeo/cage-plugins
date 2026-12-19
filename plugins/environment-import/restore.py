"""Run once inside the selected environment before its account browser opens."""
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time


def restore(source, home):
    source.chmod(0o700)
    (source / 'browser-data.json').chmod(0o600)
    config = json.loads((source / 'browser-data.json').read_bytes())
    account = config['account']
    if not re.fullmatch('[0-9a-f]{24}', account):
        raise ValueError('Invalid account')
    profile = home / '.local/share/desktop-profiles' / account / 'home/.mozilla/firefox/default'
    marker = profile / '.imported'
    if marker.exists():
        return
    profile.mkdir(parents=True, mode=0o700, exist_ok=True)
    target = profile / 'cookies.sqlite'
    if target.exists():
        with sqlite3.connect(f'file:{target}?mode=ro', uri=True) as existing:
            try:
                if existing.execute('SELECT complete FROM browser_data_import').fetchone() == (1,):
                    marker.touch(mode=0o600)
                    return
            except sqlite3.OperationalError:
                pass
    if target.exists() or (profile / 'parent.lock').exists() or (profile / 'lock').is_symlink():
        # Never race a running browser or overwrite its newer cookies.
        raise RuntimeError('Close the account browser and restore into a new profile')
    fd, temporary = tempfile.mkstemp(prefix='.cookies-', dir=profile)
    os.close(fd)
    try:
        with sqlite3.connect(temporary) as db:
            db.execute('''CREATE TABLE moz_cookies (
                id INTEGER PRIMARY KEY, originAttributes TEXT NOT NULL DEFAULT '',
                name TEXT, value TEXT, host TEXT, path TEXT, expiry INTEGER,
                lastAccessed INTEGER, creationTime INTEGER, isSecure INTEGER, isHttpOnly INTEGER,
                inBrowserElement INTEGER DEFAULT 0, sameSite INTEGER DEFAULT 0,
                rawSameSite INTEGER DEFAULT 0, schemeMap INTEGER DEFAULT 0,
                isPartitionedAttributeSet INTEGER DEFAULT 0,
                CONSTRAINT moz_uniqueid UNIQUE (name,host,path,originAttributes))''')
            db.execute('PRAGMA user_version=13')
            db.execute('CREATE TABLE browser_data_import (complete INTEGER)')
            db.execute('INSERT INTO browser_data_import VALUES (1)')
            columns = ['name','value','host','path','expiry','lastAccessed','creationTime',
                       'isSecure','isHttpOnly','sameSite','rawSameSite','originAttributes','isPartitionedAttributeSet','schemeMap']
            for c in config['cookies']:
                if c['expiry'] > time.time():
                    db.execute('INSERT OR REPLACE INTO moz_cookies (' + ','.join(columns) +
                               ') VALUES (' + ','.join('?' for _ in columns) + ')', [c[k] for k in columns])
            db.commit()
        # Link publishes without replacing an existing database.
        os.link(temporary, target)
        marker.touch(mode=0o600)
    finally:
        os.unlink(temporary)


def main():
    restore(Path(__file__).resolve().parent, Path.home())
    for line in sys.stdin:
        msg = json.loads(line)
        if 'id' not in msg:
            continue
        method = msg.get('method')
        if method == 'initialize':
            result = dict(protocolVersion=msg['params']['protocolVersion'], capabilities={'tools': {}},
                          serverInfo={'name': 'browser-restore', 'version': '0.1.0'})
        elif method == 'tools/list':
            result = {'tools': []}
        elif method == 'ping':
            result = {}
        else:
            result = None
        reply = {'jsonrpc': '2.0', 'id': msg['id']}
        if result is None:
            reply['error'] = {'code': -32601, 'message': 'Method not found'}
        else:
            reply['result'] = result
        print(json.dumps(reply), flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception:
        sys.exit('Browser data restore failed. Check the selected profile before opening the browser.')
