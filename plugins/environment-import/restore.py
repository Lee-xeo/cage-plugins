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
    data = source / 'browser-data.json'
    receipt = source / '.restored'
    if receipt.is_symlink():
        raise ValueError('Invalid receipt path')
    if receipt.exists():
        data.unlink(missing_ok=True)
        return
    if data.is_symlink():
        raise ValueError('Invalid browser data path')
    data.chmod(0o600)
    config = json.loads(data.read_bytes())
    restore_profile(config, home)
    # The sync digest is separate. Restarting this helper needs only a
    # receipt, never a second copy of the imported browser data.
    receipt.touch(mode=0o600, exist_ok=False)
    data.unlink()


def restore_profile(config, home):
    account = config['account']
    if not re.fullmatch('[0-9a-f]{24}', account):
        raise ValueError('Invalid account')
    home.mkdir(mode=0o700, exist_ok=True)
    profile = home
    for part in ('.local', 'share', 'desktop-profiles', account, 'home', '.mozilla', 'firefox', 'default'):
        profile = profile / part
        if profile.is_symlink():
            raise ValueError('Invalid profile path')
        profile.mkdir(mode=0o700, exist_ok=True)
    marker = profile / '.imported'
    target = profile / 'cookies.sqlite'
    if target.is_symlink() or marker.is_symlink():
        raise ValueError('Invalid database path')
    if marker.exists():
        return cookie_count(target)
    if target.exists():
        with sqlite3.connect(target.as_uri() + '?mode=ro', uri=True) as existing:
            try:
                if existing.execute('SELECT complete FROM browser_data_import').fetchone() == (1,):
                    marker.touch(mode=0o600)
                    return cookie_count(target)
            except sqlite3.OperationalError:
                pass
    if target.exists() or any(os.path.lexists(profile / name) for name in ('lock', '.parentlock', 'parent.lock')):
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
                schemeMap INTEGER DEFAULT 0,
                isPartitionedAttributeSet INTEGER DEFAULT 0, updateTime INTEGER,
                CONSTRAINT moz_uniqueid UNIQUE (name,host,path,originAttributes))''')
            db.execute('PRAGMA user_version=17')
            db.execute('CREATE TABLE browser_data_import (complete INTEGER)')
            db.execute('INSERT INTO browser_data_import VALUES (1)')
            columns = ['name','value','host','path','expiry','lastAccessed','creationTime',
                       'isSecure','isHttpOnly','sameSite','updateTime','originAttributes','isPartitionedAttributeSet','schemeMap']
            for c in config['cookies']:
                if c['expiry'] > time.time_ns() // 1000000:
                    db.execute('INSERT INTO moz_cookies (' + ','.join(columns) +
                               ') VALUES (' + ','.join('?' for _ in columns) + ')', [c[k] for k in columns])
            db.commit()
        # Link publishes without replacing an existing database.
        os.link(temporary, target)
        marker.touch(mode=0o600)
        return cookie_count(target)
    finally:
        os.unlink(temporary)


def cookie_count(target):
    with sqlite3.connect(target.as_uri() + '?mode=ro', uri=True) as db:
        return db.execute('SELECT count(*) FROM moz_cookies').fetchone()[0]


def main():
    if sys.argv[1:] == ['--stdin']:
        count = restore_profile(json.load(sys.stdin), Path.home())
        print(json.dumps({'cookie_count': count}), flush=True)
        return
    restore(Path(__file__).resolve().parent, Path.home())
    for line in sys.stdin:
        msg = json.loads(line)
        if 'id' not in msg:
            continue
        method = msg.get('method')
        if method == 'initialize':
            result = dict(protocolVersion=msg['params']['protocolVersion'], capabilities={'tools': {}},
                          serverInfo={'name': 'browser-restore', 'version': '0.2.1'})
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
