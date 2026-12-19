"""Offline, read-only compatibility with AI Butler's authenticated v1 envelope."""
import base64
import gzip
import hashlib
import hmac
import io
import json
import re
import stat
import zlib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_FILE = 32 << 20
MAX_CONTENT = 64 << 20
FORMAT = "ai-butler-cage-bundle"
AUTH_ERROR = "密码错误或文件已损坏，请检查后重新选择。"


class ImportFailure(Exception):
    pass


def unpack(raw, password):
    try:
        f = json.loads(raw)
        if (not isinstance(f, dict) or f.get("format") != FORMAT or f.get("version") != 1
                or f.get("kdf") != "pbkdf2-sha256" or f.get("iterations") != 200000
                or f.get("cipher") != "sha256-ctr-hmac-sha256-v1" or f.get("compression") != "gzip"):
            raise ImportFailure("仅支持 AI Butler 导出的 .cagepkg v1 文件。")
        salt, nonce, aad, data, mac = (base64.b64decode(f[key], validate=True)
                                      for key in ("salt", "nonce", "aad", "ciphertext", "mac"))
        if len(salt) != 16 or len(nonce) != 16 or aad != b"ai-butler-cage-bundle:v1":
            raise ImportFailure(AUTH_ERROR)
        keys = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200000, 64)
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
        if not isinstance(payload, dict) or payload.get("bundleVersion") != 1:
            raise ImportFailure("环境数据版本不受支持。")
        return dict(preferences(payload), cookies=browser_cookies(payload))
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError, EOFError, OSError, zlib.error):
        raise ImportFailure("环境包内容不完整或格式错误，请重新导出。") from None


def preferences(payload):
    account = payload["cage"]
    if account.get("engineType") != "claude":
        raise ImportFailure("当前仅支持 Claude 环境。")
    label = account.get("displayName") or account.get("email") or "Claude"
    if not isinstance(label, str) or not label.isprintable() or len(label) > 64:
        label = "Claude"
    settings = payload.get("cageIdentity", {}).get("camoufoxProfile", {}).get("config", {})
    zone = account.get("boundTimezone") or settings.get("timezone") or "Etc/UTC"
    if not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+){0,3}", zone) or zone == "Local":
        raise ImportFailure("环境包中的时区格式无效。")
    try:
        ZoneInfo(zone)
    except ZoneInfoNotFoundError:
        # Windows often lacks system tzdata. The desktop uses embedded IANA data.
        try:
            ZoneInfo("Etc/UTC")
        except ZoneInfoNotFoundError:
            pass
        else:
            raise ImportFailure("无法识别环境包中的时区，请核对供应商配置。") from None
    lang = settings.get("navigator.language", "en-US")
    if not re.fullmatch(r"[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})*", lang) or len(lang) > 32:
        lang = "en-US"
    width, height = settings.get("screen.width"), settings.get("screen.height")
    if not (type(width) is int and type(height) is int and 800 <= width <= 3840 and 600 <= height <= 2160):
        width, height = 1920, 1080
    return dict(label=label.strip() or "Claude", timezone=zone, language=lang, width=width, height=height)


def read_package(path):
    if path.suffix.lower() != ".cagepkg" or not stat.S_ISREG(path.lstat().st_mode):
        raise ImportFailure("请选择本机的 .cagepkg 普通文件。")
    with path.open("rb") as f:
        raw = f.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        raise ImportFailure("文件超过 32 MiB，请使用轻量环境包。")
    return raw


def browser_cookies(payload):
    cookies = payload.get("portableBrowserCookies", [])
    if not isinstance(cookies, list) or len(cookies) > 10000:
        raise ImportFailure("浏览器 Cookie 数据格式无效。")
    result = []
    for c in cookies:
        host, name, path = c["hostKey"], c["name"], c["path"]
        value = base64.b64decode(c["valueBase64"], validate=True).decode("utf-8")
        if not re.fullmatch(r"\.?[A-Za-z0-9.-]+", host) or not name or not path.startswith("/"):
            raise ImportFailure("浏览器 Cookie 的域名、名称或路径无效。")
        if not c.get("isPersistent"):
            raise ImportFailure("此包包含会话期 Cookie，当前版本需要供应商导出可持久化的浏览器数据。")
        # Chromium uses microseconds since 1601; Firefox v13 stores expiry seconds.
        expiry = int(c["expiresUtc"]) // 1000000 - 11644473600
        origin = ""
        if c.get("topFrameSiteKey"):
            from urllib.parse import urlsplit
            site = urlsplit(c["topFrameSiteKey"])
            if site.scheme not in ("http", "https") or not site.hostname:
                raise ImportFailure("浏览器 Cookie 分区格式无效。")
            origin = "^partitionKey=(" + site.scheme + "," + site.hostname + (",f" if c.get("hasCrossSiteAncestor") else "") + ")"
        result.append(dict(name=name, value=value, host=host, path=path, expiry=expiry,
                           originAttributes=origin, isPartitionedAttributeSet=int(bool(origin)), schemeMap=int(c.get("sourceScheme", 0)), isSecure=int(bool(c["isSecure"])),
                           isHttpOnly=int(bool(c["isHttpOnly"])), sameSite={-1: 1, 0: 0, 1: 1, 2: 2}[c["sameSite"]],
                           rawSameSite={-1: 0, 0: 0, 1: 1, 2: 2}[c["sameSite"]],
                           creationTime=max(1, int(c["creationUtc"])-11644473600000000),
                           lastAccessed=max(1, int(c["lastAccessUtc"])-11644473600000000)))
    return result
