"""Run once inside the selected environment before its account browser opens."""
import json
import base64
import hashlib
import os
from pathlib import Path
import re
import sqlite3
from contextlib import closing
import sys
import tempfile
import time
import subprocess

# Keep the native encrypted grants and sign-out records together. Settings,
# MCP commands, projects and proxy configuration stay in the source profile.
DESKTOP_AUTH_KEYS = ('oauth:tokenCache', 'oauth:tokenCacheV2', 'oauth:staleSessionLatch',
                     'oauth:everydayRevokeOwed', 'oauth:everydayRevokeOwedUnreadable')


def login_config(name, content):
    # Only the browser encryption metadata and Desktop grants belong to a
    # login transfer. Other configuration can contain proxy and command settings.
    data = json.loads(content)
    if not isinstance(data, dict):
        raise ValueError('Invalid application configuration')
    keys = ('os_crypt',) if name == 'Local State' else DESKTOP_AUTH_KEYS
    selected = {key: data[key] for key in keys if key in data}
    return encoded_json(selected) if selected else None


def login_file(name, engine):
    """The portable data boundary, shared by export and import validation."""
    parts = name.split('/')
    if any(p in ('', '.', '..') or '\\' in p for p in parts):
        return False
    if engine == 'firefox':
        site = parts[2] if len(parts) > 2 else ''
        return (name in ('cookies.sqlite', 'webappsstore.sqlite', 'storage.sqlite', 'sessionstore.jsonlz4')
                or name.startswith('sessionstore-backups/') and name.endswith('.jsonlz4')
                or (name.startswith('storage/default/') and site.startswith(('https+++', 'http+++'))
                    and (len(parts) == 4 and parts[3].startswith('.metadata')
                         or len(parts) > 4 and parts[3] in ('ls', 'idb')))) and not name.endswith(('-wal', '-shm'))
    if engine in ('chrome', 'desktop'):
        if engine == 'desktop' and (name == 'config.json' or re.fullmatch(r'wipe-owed-oauth-tokenCache(?:V2)?\.[0-9a-f]{64}', name)):
            return True
        if engine == 'chrome':
            if name == 'Local State':
                return True
            if not name.startswith('Default/'):
                return False
            name = name.removeprefix('Default/')
        return (name in ('Cookies', 'Network/Cookies') or name.startswith(
            ('Local Storage/', 'Session Storage/', 'IndexedDB/', 'WebStorage/', 'Sessions/'))) and name.rsplit('/', 1)[-1] != 'LOCK'
    return False


def validate_browser(state):
    if not isinstance(state, dict) or state.get('engine') not in ('firefox', 'chrome'):
        raise ValueError('Invalid browser state')
    files = state.get('files')
    if not isinstance(files, dict) or len(files) > 10000:
        raise ValueError('Invalid browser files')
    for name, encoded in files.items():
        if not login_file(name, state['engine']):
            raise ValueError('Invalid browser login file')
        base64.b64decode(encoded, validate=True)
    return state


def read_login_files(root, engine, boundary=None):
    result, size = {}, 0
    if not root.exists():
        return result
    path = root
    while path != (boundary or root.parent):
        if path.is_symlink():
            raise ValueError('Linked login directory cannot be exported')
        path = path.parent
    for folder, dirs, files in os.walk(root, followlinks=False):
        # Do not traverse caches, extensions, downloads or linked project data.
        def selected_directory(name):
            path = Path(folder) / name
            rel = path.relative_to(root).as_posix() + '/'
            prefixes = ('storage/default/', 'sessionstore-backups/') if engine == 'firefox' else (
                tuple('Default/' + p for p in ('Network/', 'Local Storage/', 'Session Storage/', 'IndexedDB/', 'WebStorage/', 'Sessions/'))
                if engine == 'chrome' else ('Network/', 'Local Storage/', 'Session Storage/', 'IndexedDB/', 'WebStorage/', 'Sessions/'))
            if not any(p.startswith(rel) or rel.startswith(p) for p in prefixes):
                return False
            if path.is_symlink():
                raise ValueError('Linked login data cannot be exported')
            return True
        dirs[:] = [name for name in dirs if selected_directory(name)]
        for name in sorted(files):
            path = Path(folder) / name
            relative = path.relative_to(root).as_posix()
            if not login_file(relative, engine):
                continue
            if path.is_symlink() or not path.is_file():
                raise ValueError('Linked login data cannot be exported')
            content = path.read_bytes()
            if content.startswith(b'SQLite format 3\0'):
                # A normal process close can leave committed rows in a WAL.
                # SQLite's backup API includes those rows in one portable file.
                with tempfile.TemporaryDirectory(prefix='.login-snapshot-') as snapshot_folder:
                    target = Path(snapshot_folder) / 'data.sqlite'
                    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as source, \
                            closing(sqlite3.connect(target)) as copy:
                        source.backup(copy)
                        copy.execute('PRAGMA journal_mode=DELETE')
                    content = target.read_bytes()
            if relative in ('Local State', 'config.json'):
                content = login_config(relative, content)
                if not content:
                    continue
            size += len(content)
            if size > 40 << 20:
                raise ValueError('Login data exceeds the lightweight package limit')
            result[relative] = base64.b64encode(content).decode()
    return result


def account_base(home, identifier):
    if not re.fullmatch('[0-9a-f]{24}', identifier):
        raise ValueError('Invalid account')
    path = home
    for part in ('.local', 'share', 'desktop-profiles', identifier):
        path = path / part
        if path.is_symlink():
            raise ValueError('Linked account directory')
    return path


def snapshot_account(config, home):
    browser = account_base(home, config['browser']) if config.get('browser') else None
    desktop = home if config.get('desktop') == 'default' else account_base(home, config['desktop']) if config.get('desktop') else None
    result = {}
    for identifier in set(i for i in (config.get('browser'), config.get('desktop')) if i):
        unit = 'desktop-session.service' if identifier == 'default' else 'desktop-' + identifier + '.service'
        state = subprocess.run(['systemctl', 'show', '--property=ActiveState', '--value', unit],
                               capture_output=True, text=True, timeout=5)
        if state.stdout.strip() not in ('', 'inactive', 'failed'):
            raise RuntimeError('Close the account browser and Desktop before taking a snapshot')
    if browser:
        options = json.loads((browser / 'browser.json').read_bytes()) if (browser / 'browser.json').exists() else {}
        engine = options.get('engine', 'firefox')
        relative = '.mozilla/firefox/default' if engine == 'firefox' else '.config/google-chrome'
        root = browser / 'home' / relative
        result['browserState'] = dict(engine=engine, files=read_login_files(root, engine, home))
    if desktop:
        files = read_login_files(home / '.config/Claude' if config.get('desktop') == 'default' else desktop / 'data', 'desktop', home)
        if files:
            result['vmDesktopExtras'] = {'files': {'.config/Claude/' + k: v for k, v in files.items()}}
    code = config.get('code')
    if code:
        if code != 'default' and not re.fullmatch('[0-9a-f]{24}', code):
            raise ValueError('Invalid Code account')
        root = home / '.local/share/workbench'
        if not root.exists():
            root = home / '.local/share/cage'  # Read-only compatibility with older environments.
        root = home / '.claude' if code == 'default' else root / 'claude-accounts' / code / 'config'
        credentials = root / '.credentials.json'
        if credentials.exists():
            oauth = json.loads(credentials.read_bytes()).get('claudeAiOauth')
            files = result.setdefault('vmDesktopExtras', {}).setdefault('files', {})
            files['.claude/.credentials.json'] = base64.b64encode(encoded_json({'claudeAiOauth': oauth})).decode()
            global_file = home / '.claude.json' if code == 'default' else root / '.claude.json'
            if global_file.exists():
                data = json.loads(global_file.read_bytes())
                data = {k: data[k] for k in ('oauthAccount', 'hasCompletedOnboarding', 'lastOnboardingVersion') if k in data}
                files['.claude/.claude.json'] = base64.b64encode(encoded_json(data)).decode()
    return result


def login_inventory(config, home):
    keyrings = []
    browser = config.get('browser')
    if browser:
        base = account_base(home, browser)
        options = json.loads((base / 'browser.json').read_bytes()) if (base / 'browser.json').exists() else {}
        if options.get('engine') == 'chrome' and (base / 'home/.config/google-chrome/Default').exists():
            keyrings.append(browser)
    desktop = config.get('desktop')
    if desktop:
        data = home / '.config/Claude' if desktop == 'default' else account_base(home, desktop) / 'data'
        if data.exists() and any(data.iterdir()):
            keyrings.append(desktop)
    return {'keyrings': list(dict.fromkeys(keyrings))}


def session_secrets(identifier, home):
    """Read through the account's unlocked Secret Service, never decrypt its files."""
    session_home = home if identifier == 'default' else account_base(home, identifier) / 'home'
    from gi.repository import Gio, GLib
    address = None
    # The session has a private /tmp. Resolve its bus through its own mount view.
    for process in Path('/proc').iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            env = dict(item.split(b'=', 1) for item in (process / 'environ').read_bytes().split(b'\0') if b'=' in item)
            if env.get(b'HOME') != str(session_home).encode() or b'DBUS_SESSION_BUS_ADDRESS' not in env:
                continue
            units = ('desktop-session.service', 'cage-claude-desktop.service') if identifier == 'default' else ('desktop-' + identifier + '.service',)
            if not any(unit in (process / 'cgroup').read_text() for unit in units):
                continue
            address = env[b'DBUS_SESSION_BUS_ADDRESS'].decode()
            address = address.replace('unix:path=/tmp/', 'unix:path=' + str(process / 'root/tmp') + '/')
            break
        except (OSError, ValueError):
            continue
    if not address:
        raise RuntimeError('Open the account browser before exporting login data')
    connection = Gio.DBusConnection.new_for_address_sync(address,
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
    dest = 'org.freedesktop.secrets'
    interface = 'org.freedesktop.Secret'
    def call(path, iface, method, value=None):
        return connection.call_sync(dest, path, iface, method, value, None, Gio.DBusCallFlags.NONE, 10000, None).unpack()
    _, session = call('/org/freedesktop/secrets', interface + '.Service', 'OpenSession',
                      GLib.Variant('(sv)', ('plain', GLib.Variant('s', ''))))
    try:
        unlocked, locked = call('/org/freedesktop/secrets', interface + '.Service', 'SearchItems', GLib.Variant('(a{ss})', ({},)))
        if locked:
            raise RuntimeError('The account keyring is locked')
        output = []
        for path in unlocked:
            props, = call(path, 'org.freedesktop.DBus.Properties', 'GetAll', GLib.Variant('(s)', (interface + '.Item',)))
            attrs, label = props['Attributes'], props['Label']
            # Only the two clients' application secrets, even in a private keyring.
            names = [label, *attrs.values()]
            if not any(re.search(r'claude|chrom(e|ium)', value, re.I) for value in names):
                continue
            secret, = call(path, interface + '.Item', 'GetSecret', GLib.Variant('(o)', (session,)))
            output.append(dict(label=label, attributes=attrs, secretBase64=base64.b64encode(bytes(secret[2])).decode(), contentType=secret[3]))
        return output
    finally:
        call(session, interface + '.Session', 'Close')
        connection.close_sync(None)


def restore_browser(state, home, account):
    if not state:
        return
    validate_browser(state)
    base = private_directory(home, '.local', 'share', 'desktop-profiles', account)
    digest = hashlib.sha256(encoded_json(state)).hexdigest()
    marker = base / '.browser-state-imported.json'
    if marker.exists():
        if json.loads(marker.read_bytes()).get('digest') != digest:
            raise ValueError('The browser already has other imported data')
        return
    relative = ('.mozilla', 'firefox', 'default') if state['engine'] == 'firefox' else ('.config', 'google-chrome')
    parent = private_directory(base, 'home', *relative[:-1])
    root = parent / relative[-1]
    if root.is_symlink():
        raise ValueError('Linked browser profile')
    receipt = root / '.login-state.json'
    if root.exists() and any(root.iterdir()):
        if not receipt.is_file() or receipt.is_symlink() or json.loads(receipt.read_bytes()).get('digest') != digest:
            raise RuntimeError('Import into an unopened account browser')
    else:
        with tempfile.TemporaryDirectory(prefix='.login-', dir=parent) as temporary:
            staged = Path(temporary) / 'profile'
            staged.mkdir(mode=0o700)
            for name, encoded in state['files'].items():
                parts = name.split('/')
                target = private_directory(staged, *parts[:-1])
                publish(target / parts[-1], base64.b64decode(encoded, validate=True))
            publish(staged / '.login-state.json', encoded_json({'digest': digest}))
            if root.exists():
                root.rmdir()
            staged.rename(root)
    publish(base / 'browser-state.json', encoded_json({'engine': state['engine']}))
    if any(name == 'sessionstore.jsonlz4' or name.startswith(('sessionstore-backups/', 'Default/Sessions/')) for name in state['files']):
        publish(base / 'browser-session.pending', b'1')
    if state.get('secrets'):
        publish(base / 'browser-authorization.json', encoded_json({'secrets': state['secrets']}))
    publish(marker, encoded_json({'digest': digest}))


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
    restore_browser(config.get('browser_state'), home, account)
    count = restore_profile(config, home) if config.get('cookies') and not config.get('browser_state') else 0
    result = {'cookie_count': count or 0, 'code': 'missing', 'desktop': 'missing'}
    if count is None:
        result['browser_kept'] = True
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
        # The browser may have added or removed records since the first import.
        return None
    if target.exists():
        with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as existing:
            try:
                if existing.execute('SELECT complete FROM browser_data_import').fetchone() == (1,):
                    marker.touch(mode=0o600)
                    return None
            except sqlite3.OperationalError:
                pass
    if target.exists() or any(os.path.lexists(profile / name) for name in ('lock', '.parentlock', 'parent.lock')):
        # Never race a running browser or overwrite its newer cookies.
        raise RuntimeError('Close the account browser and restore into a new profile')
    fd, temporary = tempfile.mkstemp(prefix='.cookies-', dir=profile)
    os.close(fd)
    try:
        with closing(sqlite3.connect(temporary)) as db:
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
            imported = db.execute('SELECT count(*) FROM moz_cookies').fetchone()[0]
            db.commit()
        # Link publishes without replacing an existing database.
        os.link(temporary, target)
        marker.touch(mode=0o600)
        return imported
    finally:
        os.unlink(temporary)


def main():
    if sys.argv[1:] == ['--stdin']:
        config = json.load(sys.stdin)
        if config.get('operation') == 'inventory':
            result = login_inventory(config, Path.home())
        elif config.get('operation') == 'snapshot':
            result = snapshot_account(config, Path.home())
        elif config.get('operation') == 'secrets':
            result = {'secrets': session_secrets(config['account'], Path.home())}
        else:
            result = restore_account(config, Path.home())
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
