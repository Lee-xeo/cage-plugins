"""Run once inside the selected environment before its account browser opens."""
import json
import base64
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time


def private_directory(home, *parts):
    path = home
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError('Invalid account directory')
        path.mkdir(mode=0o700, exist_ok=True)
    return path


def encoded_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True).encode()


def publish(path, data, replace=False):
    if path.is_symlink():
        raise ValueError('Invalid account file')
    fd, name = tempfile.mkstemp(prefix='.import-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        if replace:
            os.replace(name, path)
        elif path.exists():
            if path.read_bytes() != data:
                raise RuntimeError('Existing authorization was preserved')
        else:
            os.link(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def restore_code(auth, home, account):
    if not auth:
        return 'missing'
    if not re.fullmatch('[0-9a-f]{24}', account):
        raise ValueError('Invalid Code account')
    data = '.local/share/workbench'
    if not os.path.lexists(home / data) and (home / '.local/share/cage').is_dir():
        data = '.local/share/cage'
    base = private_directory(home, *data.split('/'), 'claude-accounts', account)
    config = private_directory(base, 'config')
    digest = hashlib.sha256(encoded_json(auth)).hexdigest()
    marker = base / '.authorization-imported.json'
    if marker.exists() and json.loads(marker.read_bytes()).get('digest') == digest:
        return 'restored'
    publish(config / '.credentials.json', encoded_json(auth['credentials']))
    if auth.get('global'):
        path = config / '.claude.json'
        current = json.loads(path.read_bytes()) if path.exists() else {}
        if not isinstance(current, dict):
            raise ValueError('Invalid existing account metadata')
        current.update(auth['global'])
        publish(path, encoded_json(current), replace=True)
    publish(marker, encoded_json({'digest': digest}))
    return 'restored'


def restore_desktop(auth, home, account):
    if not auth:
        return 'missing'
    base = private_directory(home, '.local', 'share', 'desktop-profiles', account)
    digest = hashlib.sha256(encoded_json(auth)).hexdigest()
    marker = base / '.authorization-imported.json'
    if marker.exists() and json.loads(marker.read_bytes()).get('digest') == digest:
        return 'restored'
    data = private_directory(base, 'data')
    for name, content in auth.get('files', {}).items():
        parts = name.split('/')
        if any(p in ('', '.', '..') or '\\' in p for p in parts):
            raise ValueError('Invalid application data path')
        parent = private_directory(data, *parts[:-1])
        publish(parent / parts[-1], base64.b64decode(content, validate=True))
    publish(base / 'authorization.json', encoded_json(dict(auth, digest=digest)))
    return 'queued'


def restore_account(config, home):
    account = config['account']
    if not re.fullmatch('[0-9a-f]{24}', account):
        raise ValueError('Invalid account')
    home.mkdir(mode=0o700, exist_ok=True)
    result = {'cookie_count': restore_profile(config, home) if config.get('cookies') else 0,
              'code': 'missing', 'desktop': 'missing'}
    for name, operation in [('code', restore_code), ('desktop', restore_desktop)]:
        try:
            result[name] = operation(config.get(name + '_auth'), home, config.get('code_account', account) if name == 'code' else account)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            result[name] = 'failed'
    return result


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
    result = restore_account(config, home)
    if 'failed' in (result['code'], result['desktop']):
        raise RuntimeError('Application authorization restore did not finish')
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
        result = restore_account(json.load(sys.stdin), Path.home())
        print(json.dumps(result), flush=True)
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
