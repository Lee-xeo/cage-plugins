"""Offline Fontconfig overlay for Debian 13. Only the three fixed operations below are public."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
from struct import error as StructError, iter_unpack, pack, pack_into, unpack_from
import subprocess
import sys
import tempfile


ROOT_UID = 0
SYSTEM = Path("/usr/share/fonts/truetype")
STORE = Path("/usr/local/share/color-emoji")
RULE = Path("/etc/fonts/conf.d/55-color-emoji.conf")
TEXT = "TextGlyphs.ttf"
FACES = {
    "DejaVuSans.ttf", "DejaVuSans-Bold.ttf", "DejaVuSerif.ttf", "DejaVuSerif-Bold.ttf",
    "DejaVuSansMono.ttf", "DejaVuSansMono-Bold.ttf",
    "DejaVuSansMono-Oblique.ttf", "DejaVuSansMono-BoldOblique.ttf",
}
# Emoji_Presentation=Yes in the eight Debian 13 faces (Unicode 15.1).
# Recheck actual coverage in *both* installed fonts, never whole emoji blocks.
EMOJI = {
    0x25FD, 0x25FE, 0x2614, 0x2615, *range(0x2648, 0x2654), 0x267F, 0x2693,
    0x26A1, 0x26AA, 0x26AB, 0x27BF, 0x1F0CF, *range(0x1F311, 0x1F319),
    0x1F42D, 0x1F42E, 0x1F431, 0x1F435, *range(0x1F600, 0x1F624),
    *range(0x1F625, 0x1F62C), *range(0x1F62D, 0x1F641), 0x1F643,
}


def tables(font):
    version, n = unpack_from(">IH", font)
    if version != 0x10000:
        raise ValueError
    return {tag: (12 + 16 * i, start, size)
            for i, (tag, _, start, size) in enumerate(iter_unpack(">4sIII", font[12:12 + n * 16]))}


def cmap(font):
    _, start, size = tables(font)[b"cmap"]
    data = font[start:start + size]
    count = unpack_from(">H", data, 2)[0]
    offsets = {(p, e): offset for p, e, offset in iter_unpack(">HHI", data[4:4 + 8 * count])}
    return data, offsets


def unicode_map(data, offset):
    fmt, _, size, _, count = unpack_from(">HHIII", data, offset)
    if fmt != 12 or size != 16 + count * 12 or offset + size > len(data):
        raise ValueError
    result = {}
    for first, last, glyph in iter_unpack(">III", data[offset + 16:offset + size]):
        if not first <= last <= 0x10FFFF:
            raise ValueError
        for code in range(first, last + 1):
            index = glyph + code - first
            if index:
                result[code] = index
    return result


def bmp_map(data, offset):
    fmt, size, _, twice = unpack_from(">4H", data, offset)
    if fmt != 4:
        raise ValueError
    n = twice // 2
    words = unpack_from(f">{4*n+1}H", data, offset + 14)
    result = {}
    for i, last in enumerate(words[:n]):
        first, delta, skip = words[n + 1 + i], words[2*n + 1 + i], words[3*n + 1 + i]
        for code in range(first, last + 1):
            index = code
            if skip:
                pos = 16 + 6*n + 2*i + skip + 2*(code - first)
                if pos + 2 > size:
                    raise ValueError
                index = unpack_from(">H", data, offset + pos)[0]
                if not index:
                    continue
            if glyph := (index + delta) & 0xFFFF:
                result[code] = glyph
    return result


def encode_cmap(mapping, legacy):
    # Consecutive code points with consecutive glyph IDs form one group.
    # The same groups fit in format 4 using only idDelta, no glyph array.
    groups = []
    for code, glyph in sorted(mapping.items()):
        if groups and groups[-1][1] + 1 == code and glyph - code == groups[-1][2] - groups[-1][0]:
            groups[-1][1] = code
        else:
            groups.append([code, code, glyph])
    wide = pack(">HHIII", 12, 0, 16 + len(groups)*12, 0, len(groups))
    wide += b"".join(pack(">III", *g) for g in groups)
    bmp = [(a, min(b, 0xFFFE), g) for a, b, g in groups if a < 0xFFFF]
    bmp.append((0xFFFF, 0xFFFF, 0))
    n = len(bmp)
    power = n.bit_length() - 1
    search = 2 << power
    short = pack(">7H", 4, 16 + 8*n, 0, 2*n, search, power, 2*n - search)
    short += pack(f">{n}H2x{n}H{n}H", *(b for a, b, g in bmp), *(a for a, b, g in bmp),
                  *((g - a) & 0xFFFF for a, b, g in bmp)) + bytes(2*n)
    # Preserve the shared Unicode/Windows subtables and the original Mac cmap.
    middle = 44 + len(short)
    return (pack(">HH", 0, 5) + pack(">HHI", 0, 3, 44) + pack(">HHI", 0, 4, middle)
            + pack(">HHI", 1, 0, middle + len(wide)) + pack(">HHI", 3, 1, 44)
            + pack(">HHI", 3, 10, middle) + short + wide + legacy)


def checksum(data):
    return sum(word for word, in iter_unpack(">I", data)) & 0xFFFFFFFF


def shadow(font, covered):
    data, offsets = cmap(font)
    short, wide, mac = offsets[3, 1], offsets[3, 10], offsets[1, 0]
    if offsets != {(0, 3): short, (0, 4): wide, (1, 0): mac, (3, 1): short, (3, 10): wide}:
        raise ValueError
    fmt, length = unpack_from(">HH", data, mac)
    mapping = unicode_map(data, wide)
    if fmt != 6 or bmp_map(data, short) != {c: g for c, g in mapping.items() if c <= 0xFFFF}:
        raise ValueError
    remove = mapping.keys() & covered
    if not remove:
        return None, remove
    for code in remove:
        del mapping[code]
    new = encode_cmap(mapping, data[mac:mac + length])
    entries = tables(font)
    record, start, size = entries[b"cmap"]
    end = start + size + (-size % 4)
    padded = new + bytes(-len(new) % 4)
    out = bytearray(font)
    out[start:end] = padded
    pack_into(">III", out, record + 4, checksum(padded), start, len(new))
    for pos, offset, _ in entries.values():
        if offset >= end:
            pack_into(">I", out, pos + 8, offset + len(padded) - (end - start))
    adjust = tables(out)[b"head"][1] + 8
    pack_into(">I", out, adjust, 0)
    pack_into(">I", out, adjust, (0xB1B0AFBA - checksum(out)) & 0xFFFFFFFF)
    return out, remove


class Conflict(Exception):
    """A path or file cannot be attributed to this plugin."""


INVALID_SOURCE = (FileNotFoundError, Conflict, StructError, ValueError, KeyError)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def trusted(path, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022:
        raise Conflict
    return path


def font_bytes(path):
    data = trusted(path).read_bytes()
    if checksum(data) != 0xB1B0AFBA:
        raise ValueError
    return data


def plan():
    noto = font_bytes(SYSTEM / "noto/NotoColorEmoji.ttf")
    data, offsets = cmap(noto)
    if not {b"CBDT", b"CBLC"} <= tables(noto).keys():
        raise ValueError
    covered = EMOJI & unicode_map(data, offsets[3, 10]).keys()
    sources, copies, text = {"noto": digest(noto)}, {}, []
    for name in sorted(FACES):
        path = SYSTEM / "dejavu" / name
        if path.exists():
            font = font_bytes(path)
            copy, removed = shadow(font, covered)
            if copy:
                sources[name] = digest(font)
                copies[name] = copy
                if name == "DejaVuSans.ttf":
                    # A separate text face keeps explicit VS15 requests legible.
                    text = sorted(code for code in removed if code <= 0xFFFF)
                    if text:
                        copies[TEXT] = font
    if "DejaVuSans.ttf" not in copies:
        raise ValueError
    return {"owner": "color-emoji/1", "sources": sources, "text": text,
            "files": {name: digest(data) for name, data in copies.items()}}, copies


def manifest(doc):
    return json.dumps(doc, sort_keys=True).encode()


def rule(doc):
    names = sorted(doc["files"].keys() & FACES)
    entries = "".join(f"    <glob>{SYSTEM}/dejavu/{name}</glob>\n" for name in names)
    scan = ""
    if TEXT in doc["files"]:
        chars = [f"<int>{code}</int>" for code in doc["text"] if code in EMOJI]
        scan = f"""  <match target="scan">
    <test name="file"><string>{STORE}/{TEXT}</string></test>
    <edit name="family" mode="assign_replace"><string>ZZ Text Glyphs</string></edit>
    <edit name="fullname" mode="assign_replace"><string>ZZ Text Glyphs</string></edit>
    <edit name="postscriptname" mode="assign_replace"><string>ZZTextGlyphs</string></edit>
    <edit name="charset" mode="assign_replace"><charset>{"".join(chars)}</charset></edit>
  </match>
"""
        # Exactly one code point, never a mixed text request. Fontconfig
        # does not support multiple charset values in a single test.
        scan += "".join(
            f'  <match target="pattern"><test name="charset" compare="eq"><charset>{char}</charset></test>'
            '<edit name="family" mode="append_last" binding="strong"><string>Noto Color Emoji</string></edit></match>\n'
            for char in chars)
    return (f'<?xml version="1.0"?>\n<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">\n'
            f'<!-- color-emoji {digest(manifest(doc))} -->\n<fontconfig>\n  <dir>{STORE}</dir>\n'
            f'  <selectfont><rejectfont>\n{entries}  </rejectfont></selectfont>\n{scan}</fontconfig>\n').encode()


def matches(path, checksum):
    try:
        return digest(trusted(path).read_bytes()) == checksum
    except (Conflict, FileNotFoundError):
        return False


def installed():
    # Bind the rule to the exact manifest. Never interpret a path from disk.
    trusted(STORE.parent, True)
    trusted(RULE.parent, True)
    active = os.path.lexists(RULE)
    if not os.path.lexists(STORE) and not active:
        return None, False, False
    try:
        trusted(STORE, True)
        raw = trusted(STORE / "manifest.json").read_bytes()
        doc = json.loads(raw)
        files = doc["files"]
        if (doc.get("owner") != "color-emoji/1" or not isinstance(files, dict) or not files
                or not files.keys() <= FACES | {TEXT} or raw != manifest(doc)
                or (active and trusted(RULE).read_bytes() != rule(doc))):
            raise Conflict
    except (KeyError, TypeError, ValueError, FileNotFoundError) as exc:
        raise Conflict from exc
    changed = (set(os.listdir(STORE)) != {*files, "manifest.json"}
               or any(not matches(STORE / name, value) for name, value in files.items()))
    return doc, active, changed


def remove(doc):
    # Drop both the extra directory and the original-file exclusions at once.
    # The original fonts and their caches have never been changed.
    if os.path.lexists(RULE):
        if trusted(RULE).read_bytes() != rule(doc):
            raise Conflict
        RULE.unlink()
    for name, value in doc["files"].items():
        path = STORE / name
        if matches(path, value):
            path.unlink()
    index = STORE / "manifest.json"
    if trusted(index).read_bytes() == manifest(doc):
        index.unlink()
    if not any(STORE.iterdir()):
        STORE.rmdir()


def install(old, doc, copies):
    # No normal font path includes STORE. A failed refresh cannot mask a font.
    with tempfile.TemporaryDirectory(dir=STORE.parent, prefix=".color-emoji-") as tmp:
        stage = Path(tmp)
        (stage / "manifest.json").write_bytes(manifest(doc))
        for name, data in copies.items():
            (stage / name).write_bytes(data)
        stage.chmod(0o755)
        if old:
            remove(old)
        if os.path.lexists(STORE):
            raise Conflict
        stage.rename(STORE)
    try:
        with tempfile.NamedTemporaryFile(dir=RULE.parent, prefix=".color-emoji-") as file:
            file.write(rule(doc))
            file.flush()
            os.fchmod(file.fileno(), 0o644)
            # Prime this directory with the pending scan rule before exposing it.
            with tempfile.NamedTemporaryFile(dir=STORE.parent, prefix=".color-emoji-") as config:
                config.write((f"<fontconfig><include>/etc/fonts/fonts.conf</include>"
                              f"<include>{file.name}</include></fontconfig>").encode())
                config.flush()
                subprocess.run(["/usr/bin/fc-cache", "-f", str(STORE)],
                               env={"FONTCONFIG_FILE": config.name}, check=True, timeout=20,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            os.link(file.name, RULE)  # Atomic publish, refusing any intervening file.
    except Exception:
        remove(doc)
        raise


def status():
    try:
        old, active, changed = installed()
    except Conflict:
        return {"state": "conflict", "active": False, "restorable": False}
    try:
        current, _ = plan()
        state = "ready"
        if active:
            state = "applied" if current == old else "outdated"
    except INVALID_SOURCE:
        state = "missing"
    return {"state": "conflict" if changed else state, "active": active, "restorable": bool(old)}


def change(action):
    old, active, changed = installed()
    if action == "restore":
        if old:
            remove(old)
        return
    if action != "apply" or changed:
        raise Conflict
    try:
        doc, copies = plan()
    except INVALID_SOURCE:
        if active:
            remove(old)
        return "missing"
    if not active or doc != old:
        install(old, doc, copies)


def run(action):
    error = None
    try:
        if action != "status":
            lock = os.open(RULE.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                error = change(action)
            finally:
                os.close(lock)
    except Conflict:
        error = "conflict"
    except subprocess.SubprocessError:
        error = "cache"
    except OSError:
        error = "failed"
    try:
        result = status()
    except OSError:
        return {"state": "failed", "error": "failed"}
    if error:
        result["error"] = error
    return result


if __name__ == "__main__":
    os.umask(0o022)
    print(json.dumps(run(sys.argv[1])))
