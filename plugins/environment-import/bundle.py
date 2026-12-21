"""Offline, read-only compatibility with AI Butler's authenticated v1 envelope."""
import base64
import gzip
import hashlib
import hmac
import io
import json
import re
import stat
import time
import zlib
from urllib.parse import urlsplit

MAX_FILE = 32 << 20
MAX_CONTENT = 64 << 20
FORMAT = "ai-butler-cage-bundle"
AUTH_ERROR = "密码错误或文件已损坏，请检查后重新选择。"


class ImportFailure(Exception):
    pass


def unpack(raw, password):
    try:
        if not isinstance(password, str) or len(password) < 6:
            raise ImportFailure(AUTH_ERROR)
        f = json.loads(raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw.lstrip("\ufeff"))
        if (not isinstance(f, dict) or f.get("format") != FORMAT or type(f.get("version")) is not int or f["version"] != 1
                or f.get("kdf") != "pbkdf2-sha256" or type(f.get("iterations")) is not int
                or not 10000 <= f["iterations"] <= 2000000
                or f.get("cipher") != "sha256-ctr-hmac-sha256-v1" or f.get("compression") != "gzip"):
            raise ImportFailure("仅支持 AI Butler 导出的 .cagepkg v1 文件。")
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
        prefix = keys[:32] + nonce
        compressed = bytearray(len(data))
        for start in range(0, len(data), 32):
            stream = hashlib.sha256(prefix + (start // 32).to_bytes(4, "big")).digest()
            block = data[start:start+32]
            compressed[start:start+32] = bytes(a ^ b for a, b in zip(block, stream))
        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as src:
            content = src.read(MAX_CONTENT + 1)
        if len(content) > MAX_CONTENT:
            raise ImportFailure("解压后的数据超过 64 MiB，请使用轻量环境包。")
        payload = json.loads(content)
        if not isinstance(payload, dict) or type(payload.get("bundleVersion")) is not int or payload["bundleVersion"] != 1:
            raise ImportFailure("环境数据版本不受支持。")
        check_paths(payload)
        node, line = package_line(payload)
        return dict(preferences(payload), node=node, line=line,
                    needs_front=bool(node and node["type"] in ("socks5", "http")), **browser_cookies(payload))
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


def preferences(payload):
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
    oauth = code_metadata(payload)
    plan = plans.get(str(oauth.get("subscriptionType")).lower()) or plans.get(str(account.get("plan")).lower(), "")
    tier = oauth.get("rateLimitTier")
    if plan == "Max" and tier in ("default_claude_max_5x", "default_claude_max_20x"):
        plan += " " + tier.rsplit("_", 1)[1]
    return dict(label=label.strip() or "Claude", email=email, plan=plan, code_present=bool(oauth),
                width=width, height=height)


def code_metadata(payload):
    # Only read the plan from known files. Never extract package paths, settings,
    # keyrings, commands or the source machine's service grants.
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
    desktop = (payload.get("portableDesktopState") or {}).get("cookies", [])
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
            if from_desktop and is_session(host, name, origin, value):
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
    web = any(is_session(c["host"], c["name"], c["originAttributes"], c["value"]) for c in cookies)
    return dict(cookies=cookies, session_count=session, expired_count=expired, duplicate_count=duplicates,
                web_session=web, desktop_session=desktop_session)


def is_session(host, name, origin, value):
    return (host in ("claude.ai", ".claude.ai") and name in ("sessionKey", "sessionKeyV3")
            and not origin and bool(value))
