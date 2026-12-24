"""Offline compatibility with AI Butler's authenticated v1 envelope."""
import base64
import gzip
import hashlib
import hmac
import io
import json
import re
import secrets
import sqlite3
from contextlib import closing
import stat
import time
import zlib
from urllib.parse import urlsplit
from restore import validate_browser, login_file, login_config

MAX_FILE = 32 << 20
MAX_CONTENT = 64 << 20
FORMAT = "ai-butler-cage-bundle"
AUTH_ERROR = "密码错误或文件已损坏，请检查后重新选择。"


class ImportFailure(Exception):
    pass


OPTIONAL_AUTH_ERRORS = (ImportFailure, KeyError, ValueError, TypeError, AttributeError, OverflowError)


HARDWARE_KEYS = ("hostname", "uuid", "macAddress", "gatewayMacAddress",
                 "systemSerial", "boardSerial", "chassisSerial")


def device_settings(identity, width, height):
    device = identity.get("vmGuestIdentity")
    if device is None and not any(k in identity for k in ("vmGuestIdentity", "vmMachineId", "vmHostname")):
        return dict(migration=None, country="", timezone="", display={})
    if not isinstance(device, dict) or identity.get("browserEngine", "vm") != "vm":
        raise ImportFailure("包内设备信息不完整或运行方式不受支持。")
    hardware = {key: device[key] for key in HARDWARE_KEYS if key in device}
    mid = device.get("machineId", identity.get("vmMachineId"))
    if (not all(isinstance(v, str) and 0 < len(v) <= 64 for v in hardware.values())
            or not all(k in hardware for k in HARDWARE_KEYS[:4]) or not isinstance(mid, str)):
        raise ImportFailure("包内设备标识不完整，未创建新设备。")
    if (identity.get("vmHostname", hardware["hostname"]) != hardware["hostname"]
            or identity.get("vmMachineId", mid) != mid):
        raise ImportFailure("包内两处设备信息不一致，请核对后重新导出。")
    country = identity.get("boundCountry") or ""
    timezone = identity.get("boundTimezone") or ""
    if ((country and not re.fullmatch("[A-Z]{2}", country))
            or (timezone and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+){0,3}", timezone))):
        raise ImportFailure("包内地区或时区无效。")
    # Only native display preferences can be applied by the local browser.
    prefs = identity.get("display") or {}
    display = dict(browser_width=prefs.get("browserWidth", min(1280, width)),
                   browser_height=prefs.get("browserHeight", min(800, height)),
                   webgl=prefs.get("webgl", "native"), canvas=prefs.get("canvas", "native"))
    return dict(migration=dict(hardware=hardware, machineId=mid), country=country,
                timezone=timezone, display=display)


def crypt_blocks(data, key, nonce):
    prefix = key + nonce
    output = bytearray(len(data))
    for start in range(0, len(data), 32):
        stream = hashlib.sha256(prefix + (start // 32).to_bytes(4, "big")).digest()
        output[start:start+32] = bytes(a ^ b for a, b in zip(data[start:start+32], stream))
    return output


def pack(payload, password):
    if len(password) < 10:
        raise ImportFailure("导出密码至少需要 10 个字符。")
    # Older importers must reject full browser snapshots, rather than silently
    # importing only the account label and losing the session.
    if payload.get('browserState'):
        payload = dict(payload, bundleVersion=2)
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    if len(data) > MAX_CONTENT:
        raise ImportFailure("导出内容超过轻量包大小限制。")
    iterations = 600000
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(16)
    aad = b"ai-butler-cage-bundle:v1"
    keys = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations, 64)
    encrypted = crypt_blocks(gzip.compress(data), keys[:32], nonce)
    tag = hmac.new(keys[32:], aad + salt + nonce, "sha256")
    tag.update(encrypted)
    fields = dict(salt=salt, nonce=nonce, aad=aad, ciphertext=encrypted, mac=tag.digest())
    envelope = dict(format=FORMAT, version=1, kdf="pbkdf2-sha256", iterations=iterations,
                    cipher="sha256-ctr-hmac-sha256-v1", compression="gzip",
                    **{k: base64.b64encode(v).decode("ascii") for k, v in fields.items()})
    raw = json.dumps(envelope).encode()
    if len(raw) > MAX_FILE:
        raise ImportFailure("导出包超过 32 MiB。")
    return raw


def export_payload(snapshot, original=None):
    device = snapshot["migration"]
    hardware = {key: device["hardware"][key] for key in HARDWARE_KEYS if key in device["hardware"]}
    mid = device["machineId"]
    identity = dict(vmHostname=hardware["hostname"], vmMachineId=mid,
                    vmGuestIdentity=dict(hardware, machineId=mid), browserEngine="vm",
                    boundCountry=snapshot["country"], boundTimezone=snapshot["timezone"],
                    camoufoxProfile={"config": {"screen.width": snapshot["width"], "screen.height": snapshot["height"]}},
                    display={k: snapshot[k] for k in ("browserWidth", "browserHeight", "webgl", "canvas")})
    payload = {"bundleVersion": 1, "cageIdentity": identity, "deviceOnly": True,
               "cage": {"engineType": "claude", "displayName": "我的容器"}}
    if original is not None:
        if original["settings"]["migration"] != device or original["settings"]["device_only"]:
            raise ImportFailure("原包与当前设备不匹配或不含账号，请核对原包。")
        payload.update(original["account"])
        payload["deviceOnly"] = False
    return payload


def account_data(payload, settings):
    # The user selects an existing encrypted file. Never read a live browser,
    # keyring, disk or project. Carry only the original portable account fields.
    account = {"engineType": "claude", "displayName": settings["label"], "email": settings["email"]}
    result = {"cage": account}
    if settings.get("browser_state"):
        result["browserState"] = settings["browser_state"]
    if settings["cookies"]:
        result["portableBrowserCookies"] = payload.get("portableBrowserCookies", [])
    files = {}
    if settings["code_auth"]:
        for name, value in ((".credentials.json", settings["code_auth"]["credentials"]),
                            (".claude.json", settings["code_auth"]["global"])):
            files[".claude/" + name] = base64.b64encode(json.dumps(value).encode()).decode()
    desktop = settings["desktop_auth"]
    if desktop:
        state = payload.get("portableDesktopState") or {}
        result["portableDesktopState"] = {"cookies": state.get("cookies", []), "safeStorageSecrets": desktop["secrets"]}
        files.update({".config/Claude/" + k: v for k, v in desktop["files"].items()})
    if files:
        result["vmDesktopExtras"] = {"files": files}
    if not (settings["cookies"] or settings.get("browser_state") or settings["code_auth"] or desktop):
        raise ImportFailure("原包没有可迁移的账号数据。")
    return result


def unpack(raw, password, *, for_export=False):
    try:
        if not isinstance(password, str) or len(password) < 6:
            raise ImportFailure(AUTH_ERROR)
        f = json.loads(raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw.lstrip("\ufeff"))
        if (not isinstance(f, dict) or f.get("format") != FORMAT or type(f.get("version")) is not int or f["version"] != 1
                or f.get("kdf") != "pbkdf2-sha256" or type(f.get("iterations")) is not int
                or not 10000 <= f["iterations"] <= 2000000
                or f.get("cipher") != "sha256-ctr-hmac-sha256-v1" or f.get("compression") != "gzip"):
            raise ImportFailure("仅支持 .cagepkg v1 文件。")
        salt, nonce, aad, data, mac = (base64.b64decode(f[key], validate=True)
                                      for key in ("salt", "nonce", "aad", "ciphertext", "mac"))
        if len(salt) != 16 or len(nonce) != 16 or len(mac) != 32 or aad != b"ai-butler-cage-bundle:v1":
            raise ImportFailure(AUTH_ERROR)
        keys = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, f["iterations"], 64)
        tag = hmac.new(keys[32:], aad + salt + nonce, "sha256")
        tag.update(data)
        if not hmac.compare_digest(tag.digest(), mac):
            raise ImportFailure(AUTH_ERROR)

        # Verify before decoding. No paths, node definitions or executable files
        # from the payload ever become instructions to the importer.
        compressed = crypt_blocks(data, keys[:32], nonce)
        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as src:
            content = src.read(MAX_CONTENT + 1)
        if len(content) > MAX_CONTENT:
            raise ImportFailure("解压后的数据超过 64 MiB，请使用轻量环境包。")
        payload = json.loads(content)
        if not isinstance(payload, dict) or type(payload.get("bundleVersion")) is not int or payload["bundleVersion"] not in (1, 2):
            raise ImportFailure("环境数据版本不受支持。")
        check_paths(payload)
        node, line = package_line(payload)
        auth, oauth = authorizations(payload)
        settings = dict(preferences(payload, oauth), node=node, line=line,
                    needs_front=bool(node), browser_state=browser_state(payload), **browser_cookies(payload), **auth)
        if for_export:
            return {"settings": settings, "account": account_data(payload, settings)}
        return settings
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError, EOFError, OSError, zlib.error):
        raise ImportFailure("环境包内容不完整或格式错误，请重新导出。") from None


def check_paths(payload):
    # VM extras use a separate tree. A workspace file can also appear in
    # the sandbox snapshot, provided both entries agree byte for byte.
    extras = (payload.get("vmDesktopExtras") or {}).get("files") or {}
    sandbox = payload.get("sandboxFiles") or []
    workspace = payload.get("workspaceFiles") or []
    if not isinstance(extras, dict) or not isinstance(sandbox, list) or not isinstance(workspace, list):
        raise ImportFailure("环境包文件清单无效。")
    if len(extras) + len(sandbox) + len(workspace) > 100000:
        raise ImportFailure("环境包文件数量超出限制。")
    files = {}
    for prefix, items in (("", sandbox), ("workspace/", workspace)):
        for item in items:
            path = prefix + item["relPath"]
            key = path.casefold()
            if key in files and not (prefix and files[key] == (path, item["base64"], "")):
                raise ImportFailure("环境包文件路径冲突。")
            files[key] = (path, item["base64"], prefix)
    check_tree(files)
    check_tree(extras)


def check_tree(paths):
    reserved = {"vault.enc", "vault.enc.bak", ".vault-key", "fingerprint.json",
                "native-instance.json", "launch-terminal.command"}
    names = {path.casefold() for path in paths}
    if len(names) != len(paths):
        raise ImportFailure("环境包文件路径冲突。")
    for path in names:
        parts = path.split("/")
        if (not 1 <= len(path) <= 512 or re.search(r"[\x00-\x1f\x7f:\\]", path)
                or parts[0] in reserved or parts[0].endswith(".sb")
                or any(not part or len(part.encode()) > 255 or part.endswith((" ", "."))
                       or re.match(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)", part) for part in parts)):
            raise ImportFailure("环境包包含不安全的文件路径。")
        parent = path.rpartition("/")[0]
        while parent:
            if parent in names:
                raise ImportFailure("环境包文件路径冲突。")
            parent = parent.rpartition("/")[0]


def package_line(payload):
    # A v1 file can describe a single node or refer to other hops not
    # included in the export. Never shorten a chain to the final node.
    config = payload.get("proxyConfig")
    if not config:
        return None, "包内没有网络线路"
    unavailable = None, "包内线路不完整或格式暂不支持"
    if not isinstance(config, dict):
        return unavailable
    # v1.2 exports only the final residential exit. The sender's middle
    # proxy and historical bindings never become part of the local route.
    if "exitProxy" in config or config.get("protocol") in ("socks5", "http", "https"):
        source = config.get("exitProxy") if "exitProxy" in config else config
        if config.get("exportExitCredentials") is False or not isinstance(source, dict):
            return unavailable
        protocol = source.get("protocol")
        host, port = source.get("host"), source.get("port")
        if (protocol not in ("socks5", "http", "https")
                or not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host)
                or type(port) is not int or not 1 <= port <= 65535):
            return unavailable
        country = source.get("country")
        title = protocol.upper() + (" · " + country if isinstance(country, str) and re.fullmatch("[A-Z]{2}", country) else "")
        node = {"name": title, "type": "http" if protocol == "https" else protocol,
                "server": host, "port": port}
        if protocol == "https":
            node["tls"] = True
        for key in ("username", "password"):
            value = source.get(key, "")
            if not isinstance(value, str) or len(value) > 4096 or re.search(r"[\x00-\x1f\x7f]", value):
                return unavailable
            if value:
                node[key] = value
        return node, title + "（包内出口）"
    if not isinstance(config.get("mihomoNode"), dict):
        return unavailable
    source = config["mihomoNode"]
    extras = source.get("extraFields") or {}
    if not isinstance(extras, dict):
        return unavailable
    for obj in (config, source, extras):
        if any(value and re.search(r"relay|chain|hops|dialer|upstream|proxies", key, re.I)
               for key, value in obj.items()):
            return None, "检测到多跳配置，无法确认完整链路"
    if (source.get("type") != "vmess" or source.get("network", "tcp") != "tcp"
            or source.get("tls") or source.get("alterId", 0) != 0
            or source.get("cipher", "auto") != "auto"):
        return unavailable
    host, port, uuid = source.get("server"), source.get("port"), source.get("uuid")
    if (not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9.-]{1,253}", host)
            or type(port) is not int or not 1 <= port <= 65535
            or not isinstance(uuid, str) or not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", uuid)):
        return unavailable
    # Rebuild supported fields only. Never forward arbitrary core options,
    # subscription URLs, source labels or historical exit bindings.
    country = config.get("country")
    title = "VMess" + (" · " + country if isinstance(country, str) and re.fullmatch("[A-Z]{2}", country) else "")
    return {"name": title, "type": "vmess", "server": host, "port": port, "uuid": uuid,
            "network": "tcp", "alterId": 0, "cipher": "auto"}, title


def preferences(payload, oauth):
    account = payload["cage"]
    if account.get("engineType", "claude") != "claude":
        raise ImportFailure("当前仅支持 Claude 环境。")
    email = (account.get("email") or "").strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email) or len(email) > 254 or not email.isprintable():
        email = ""
    label = account.get("displayName") or account.get("name") or email or "Claude"
    if not isinstance(label, str) or not label.isprintable() or len(label) > 64:
        label = "Claude"
    identity = payload.get("cageIdentity") or {}
    settings = (identity.get("camoufoxProfile") or {}).get("config") or {}
    width, height = settings.get("screen.width"), settings.get("screen.height")
    if not (type(width) is int and type(height) is int and 800 <= width <= 3840 and 600 <= height <= 2160):
        width, height = 1920, 1080
    plans = {"max": "Max", "pro": "Pro", "free": "Free", "team": "Team", "enterprise": "Enterprise"}
    plan = plans.get(str(oauth.get("subscriptionType")).lower()) or plans.get(str(account.get("plan")).lower(), "")
    tier = oauth.get("rateLimitTier")
    if plan == "Max" and tier in ("default_claude_max_5x", "default_claude_max_20x"):
        plan += " " + tier.rsplit("_", 1)[1]
    def title(key, limit=64):
        value = account.get(key)
        return value.strip() if isinstance(value, str) and value.isprintable() and len(value) <= limit else ""
    return dict(label=label.strip() or "Claude", email=email, plan=plan, code_present=bool(oauth),
                browser_label=title("browserLabel"), desktop_label=title("desktopLabel", 100), organization=title("organization"),
                width=width, height=height, device_only=payload.get("deviceOnly") is True,
                **device_settings(identity, width, height))


def code_metadata(payload):
    # Read Claude OAuth only from known credential files. Other service grants
    # and executable settings do not belong to this authorization.
    extras = (payload.get("vmDesktopExtras") or {}).get("files") or {}
    candidates = [extras.get(".claude/.credentials.json")]
    for item in payload.get("sandboxFiles") or []:
        if item.get("relPath") in ("claude-home/.credentials.json", "claude-home/.claude/.credentials.json"):
            candidates.append(item["base64"])
    for encoded in candidates:
        if encoded:
            content = base64.b64decode(encoded.replace("\r", "").replace("\n", ""), validate=True)
            oauth = json.loads(content).get("claudeAiOauth")
            if isinstance(oauth, dict) and oauth:
                return oauth
    return {}


def authorizations(payload):
    result, oauth = {}, {}
    for kind in ("code", "desktop"):
        try:
            if kind == "code":
                oauth = code_metadata(payload)
                auth = code_authorization(payload, oauth)
            else:
                auth = desktop_authorization(payload)
            result[kind + "_auth"] = auth
            result[kind + "_auth_status"] = "available" if auth else "missing"
        except OPTIONAL_AUTH_ERRORS:
            # Optional application data must never reject a usable browser or
            # the other application's authorization. Do not expose raw errors:
            # decoder messages may include credentials from the package.
            result[kind + "_auth"] = None
            result[kind + "_auth_status"] = "unsupported"
            if kind == "code":
                oauth = {}
    return result, oauth


def code_authorization(payload, oauth):
    code = None
    if oauth.get("accessToken") or oauth.get("refreshToken"):
        for key in ("accessToken", "refreshToken"):
            value = oauth.get(key)
            if value is not None and (not isinstance(value, str) or len(value) > 32768 or re.search(r"[\x00-\x1f\x7f]", value)):
                raise ImportFailure("Claude Code 授权格式无效。")
        code = {"credentials": {"claudeAiOauth": oauth}, "global": {}}

    files = dict((payload.get("vmDesktopExtras") or {}).get("files") or {})
    for item in payload.get("sandboxFiles") or []:
        path = item["relPath"]
        if path == "claude-home/.claude.json" and code:
            data = json.loads(base64.b64decode(item["base64"], validate=True))
            if isinstance(data, dict):
                code["global"] = {k: data[k] for k in ("oauthAccount", "hasCompletedOnboarding", "lastOnboardingVersion") if k in data}
    if code and not code["global"] and files.get(".claude/.claude.json"):
        data = json.loads(base64.b64decode(files[".claude/.claude.json"], validate=True))
        if isinstance(data, dict):
            code["global"] = {k: data[k] for k in ("oauthAccount", "hasCompletedOnboarding", "lastOnboardingVersion") if k in data}

    return code


def desktop_authorization(payload):
    files = dict((payload.get("vmDesktopExtras") or {}).get("files") or {})
    for item in payload.get("sandboxFiles") or []:
        path = item["relPath"]
        if path.startswith("claude-desktop/"):
            files.setdefault(".config/Claude/" + path.removeprefix("claude-desktop/"), item["base64"])
    source = payload.get("portableDesktopState") or {}
    desktop_files = {}
    for path, encoded in files.items():
        if not path.startswith(".config/Claude/"):
            continue
        relative = path.removeprefix(".config/Claude/")
        if login_file(relative, 'desktop') or relative == 'Local State':
            if any(p in ('', '.', '..') or '\\' in p for p in relative.split('/')):
                raise ImportFailure("Claude Desktop 授权路径无效。")
            content = base64.b64decode(encoded, validate=True)
            if relative in ('Local State', 'config.json'):
                content = login_config(relative, content)
                if not content:
                    continue
                encoded = base64.b64encode(content).decode()
            desktop_files[relative] = encoded
    cookies = []
    for row in source.get("cookies") or []:
        host, name = row["hostKey"].lower(), row["name"]
        value = base64.b64decode(row["valueBase64"], validate=True).decode("utf-8")
        path = row.get("path", "/")
        if (not re.fullmatch(r"\.?[a-z0-9-]+(?:\.[a-z0-9-]+)*", host) or not name or not path.startswith("/")
                or any(re.search(r"[\x00-\x1f\x7f]", field) for field in (name, value, path))):
            raise ImportFailure("Claude Desktop Cookie 格式无效。")
        cookie = {"name": name, "value": value, "url": ("https://" if row.get("isSecure") else "http://") + host.lstrip('.') + path, "path": path,
                  "secure": bool(row.get("isSecure")), "httpOnly": bool(row.get("isHttpOnly"))}
        if host.startswith('.'):
            cookie['domain'] = host
        if row.get("isPersistent") and row.get("expiresUtc"):
            expires = timestamp(row["expiresUtc"]) / 1000000
            if expires <= time.time():
                continue
            cookie["expires"] = expires
        same_site = {-1: None, 0: "None", 1: "Lax", 2: "Strict"}.get(row.get("sameSite", -1))
        if same_site:
            cookie["sameSite"] = same_site
        top = row.get("topFrameSiteKey")
        if top:
            url = urlsplit(top)
            if url.scheme not in ("https", "http") or not url.hostname or url.username or url.password:
                raise ImportFailure("Claude Desktop Cookie 分区格式无效。")
            cookie['partitionKey'] = {'topLevelSite': top, 'hasCrossSiteAncestor': bool(row.get('hasCrossSiteAncestor'))}
        cookies.append(cookie)
    secrets = []
    for item in source.get("safeStorageSecrets") or []:
        if not isinstance(item, dict):
            raise ImportFailure("Claude Desktop 授权密钥格式无效。")
        attributes = item.get("attributes")
        if attributes is None and isinstance(item.get("service"), str) and isinstance(item.get("account"), str):
            attributes = {"service": item["service"], "account": item["account"]}
        if not isinstance(attributes, dict) or not attributes or not all(isinstance(k, str) and isinstance(v, str) for k, v in attributes.items()):
            raise ImportFailure("Claude Desktop 授权密钥缺少属性。请使用包含可迁移授权的导出格式。")
        encoded = item.get("secretBase64") or item.get("valueBase64")
        if not encoded and isinstance(item.get("secret"), str):
            encoded = base64.b64encode(item["secret"].encode()).decode()
        if not isinstance(encoded, str):
            raise ImportFailure("Claude Desktop 授权密钥缺少内容。")
        base64.b64decode(encoded, validate=True)
        secrets.append({"label": str(item.get("label") or item.get("service") or "Application login"),
                        "attributes": attributes, "secretBase64": encoded,
                        "contentType": item.get("contentType") or "text/plain"})
    return {"cookies": cookies, "secrets": secrets, "files": desktop_files} if cookies or secrets or desktop_files else None


def browser_state(payload):
    state = payload.get('browserState')
    if state is None:
        return None
    validate_browser(state)
    if state['engine'] == 'chrome' and 'Local State' in state['files']:
        raw = base64.b64decode(state['files'].pop('Local State'), validate=True)
        local = login_config('Local State', raw)
        if local:
            state['files']['Local State'] = base64.b64encode(local).decode()
    # Reuse the same Secret Service record validation as Desktop.
    secrets = desktop_authorization({'portableDesktopState': {'safeStorageSecrets': state.get('secrets', [])}})
    if not state['files'] and not secrets:
        return None
    return dict(engine=state['engine'], files=state['files'], secrets=secrets['secrets'] if secrets else [])


def read_package(path):
    if path.suffix.lower() != ".cagepkg" or not stat.S_ISREG(path.lstat().st_mode):
        raise ImportFailure("请选择本机的 .cagepkg 普通文件。")
    with path.open("rb") as f:
        raw = f.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        raise ImportFailure("文件超过 32 MiB，请使用轻量环境包。")
    return raw


CHROMIUM_EPOCH = 11644473600000000


def timestamp(value):
    # Chromium microseconds can exceed the exact range of a double.
    if type(value) not in (int, str) or not re.fullmatch(r"-?[0-9]{1,20}", str(value)):
        raise ImportFailure("Cookie 时间格式无效。")
    micros = int(value)
    if not -(1 << 63) <= micros < 1 << 63:
        raise ImportFailure("Cookie 时间超出范围。")
    return micros - CHROMIUM_EPOCH


def partition(cookie):
    key = cookie.get("topFrameSiteKey")
    if not key:
        return ""
    site = urlsplit(key)
    if (site.scheme not in ("http", "https") or not site.hostname
            or not re.fullmatch(r"[A-Za-z0-9.-]+", site.hostname) or site.username is not None
            or site.path not in ("", "/") or site.query or site.fragment):
        raise ImportFailure("浏览器 Cookie 分区格式无效。")
    port = "," + str(site.port) if site.port else ""
    ancestor = ",f" if cookie.get("hasCrossSiteAncestor") else ""
    return f"^partitionKey=({site.scheme},{site.hostname}{port}{ancestor})"


def browser_cookies(payload):
    browser = payload.get("portableBrowserCookies", [])
    try:
        desktop = (payload.get("portableDesktopState") or {}).get("cookies", [])
        return collect_browser_cookies(browser, desktop)
    except OPTIONAL_AUTH_ERRORS:
        # Desktop cookies are only a supplemental source. Validate the main
        # browser records again on their own, so their errors remain fatal.
        return collect_browser_cookies(browser, [])


def collect_browser_cookies(browser, desktop):
    if any(not isinstance(rows, list) or len(rows) > 10000 for rows in (browser, desktop)):
        raise ImportFailure("浏览器 Cookie 数据格式无效。")
    now = time.time_ns() // 1000000
    expired = session = duplicates = 0
    desktop_session = False
    result = {}
    for from_desktop, rows in ((False, browser), (True, desktop)):
        for c in rows:
            host = c["hostKey"].lower()
            claude = host == "claude.ai" or host.endswith(".claude.ai")
            if from_desktop and not claude:
                continue
            if c.get("isPersistent") == 0 or c.get("hasExpires") == 0:
                session += 1
                continue
            if c.get("isPersistent") != 1:
                raise ImportFailure("Cookie 持久化标记无效。")
            expiry = timestamp(c["expiresUtc"]) // 1000
            if expiry <= now:
                expired += 1
                continue
            name, path = c["name"], c["path"]
            value = base64.b64decode(c["valueBase64"], validate=True).decode("utf-8")
            if (not re.fullmatch(r"\.?[a-z0-9-]+(?:\.[a-z0-9-]+)*", host) or not name or not path.startswith("/")
                    or any(re.search(r"[\x00-\x1f\x7f]", field) for field in (name, value, path))):
                raise ImportFailure("浏览器 Cookie 的域名、名称或路径无效。")
            origin = partition(c)
            created = max(1, timestamp(c["creationUtc"]))
            accessed = max(1, timestamp(c.get("lastAccessUtc") or c["creationUtc"]))
            if from_desktop and not origin and path == "/" and value.strip() and session_site(host, name) == "claude":
                desktop_session = True
            # Firefox cannot distinguish two unpartitioned records by Chromium
            # source port or ancestor. Prefer recent data, browser first on ties.
            key = host, name, path, origin
            if key in result:
                duplicates += 1
                previous = result[key]
                if (accessed, created) <= (previous["lastAccessed"], previous["creationTime"]):
                    continue
            result[key] = dict(name=name, value=value, host=host, path=path, expiry=expiry,
                               originAttributes=origin, isPartitionedAttributeSet=int(bool(origin)),
                               schemeMap={0: 0, 1: 1, 2: 2}[c.get("sourceScheme", 0)],
                               isSecure=int(bool(c["isSecure"])), isHttpOnly=int(bool(c["isHttpOnly"])),
                               sameSite={-1: 256, 0: 0, 1: 1, 2: 2}[c["sameSite"]],
                               creationTime=created, lastAccessed=accessed, updateTime=accessed)
    cookies = list(result.values())
    return dict(cookies=cookies, session_count=session, expired_count=expired, duplicate_count=duplicates,
                desktop_session=desktop_session)


def session_site(host, name):
    if host in ("claude.ai", ".claude.ai") and name in ("sessionKey", "sessionKeyV3"):
        return "claude"
    if (host in (".google.com", "google.com", "accounts.google.com", "mail.google.com")
            and name in ("SID", "__Secure-1PSID", "__Secure-3PSID")):
        return "google"


def preview_sessions(settings):
    # restore_account uses the snapshot instead of the portable rows when present.
    state = settings.get("browser_state")
    if state:
        try:
            sites = snapshot_sessions(state)
        except (sqlite3.Error, UnicodeError, OverflowError):
            return {"google_session": None, "web_session": None}
    else:
        sites = {session_site(c["host"], c["name"]) for c in settings["cookies"]
                 if not c["originAttributes"] and c["path"] == "/" and c["value"].strip()}
    return {"google_session": "google" in sites, "web_session": "claude" in sites}


def snapshot_sessions(state):
    firefox = state["engine"] == "firefox"
    files = state["files"]
    paths = ("cookies.sqlite",) if firefox else ("Default/Network/Cookies", "Default/Cookies")
    encoded = next((files[p] for p in paths if p in files), None)
    if encoded is None:
        return set()
    # Only inspect a real cookie table in a private, read-only, in-memory copy.
    # Older Python builds without deserialize cannot do this without a disk copy.
    with closing(sqlite3.connect(":memory:")) as db:
        if not hasattr(db, "deserialize"):
            raise sqlite3.NotSupportedError()
        db.deserialize(base64.b64decode(encoded, validate=True))
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        deadline = time.monotonic() + 1
        db.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
        table = "moz_cookies" if firefox else "cookies"
        if not any(row[1:3] == (table, "table") for row in db.execute("PRAGMA main.table_list")):
            raise sqlite3.DatabaseError()
        now = time.time_ns() // 1000000
        if firefox:
            # Older Firefox profiles store seconds. Current profiles use milliseconds.
            rows = db.execute("""SELECT host,name FROM moz_cookies NOT INDEXED
                WHERE originAttributes='' AND path='/' AND length(trim(value))>0
                AND typeof(expiry)='integer' AND expiry > CASE WHEN expiry<100000000000 THEN ? ELSE ? END""",
                              (now // 1000, now))
        else:
            columns = {row[1] for row in db.execute("PRAGMA table_info(cookies)")}
            sql = """SELECT host_key,name FROM cookies NOT INDEXED
                WHERE path='/' AND (length(trim(value))>0 OR length(encrypted_value)>0)
                AND typeof(expires_utc)='integer' AND expires_utc>?"""
            if "top_frame_site_key" in columns:
                sql += " AND top_frame_site_key=''"
            if "is_persistent" in columns:
                sql += " AND is_persistent=1"
            rows = db.execute(sql, (now * 1000 + CHROMIUM_EPOCH,))
        return {session_site(host.lower(), name) for host, name in rows if isinstance(host, str)}
