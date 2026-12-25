"""MCP server for the File Directory page.

Lists folder entries, resolves a typed path and quotes paths for Bash. It never
opens a file, runs a program, uses the network or changes anything on disk.
Every tool is for the plugin's own page (_meta.ui.visibility: ["app"]).

Paths are bytes in here. On the wire a path is its text when it is valid UTF-8,
and "hex:<bytes>" otherwise: JSON cannot carry other names unchanged. An
absolute path starts with "/", so the two forms cannot be confused.
"""
import json
import os
import re
import stat
import sys
import threading
import unicodedata

VERSION = "0.1.0"
PAGE_SIZE = 200
MAX_PAGE_SIZE = 500
MAX_SCAN = 100000        # entries read from one folder
MAX_QUOTED = 5000        # paths quoted in one call
COPY_LIMIT = 64 * 1024   # bytes the page may put on the clipboard at once
MAX_WORKERS = 8          # folder reads at a time; the page sends fewer
HEX = "hex:"


class Refused(Exception):
    """A failure reported to the page: a code it translates, and plain text."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def refused(error):
    """The Refused for an OSError."""
    if isinstance(error, PermissionError):
        return Refused("denied", "Permission denied")
    if isinstance(error, FileNotFoundError):
        return Refused("missing", "No such file or folder")
    if isinstance(error, NotADirectoryError):
        return Refused("not_folder", "Not a folder")
    return Refused("io", error.strerror or "The folder could not be read")


# ---------------------------------------------------------------- paths

def to_wire(path):
    try:
        return path.decode("utf-8")
    except UnicodeDecodeError:
        return HEX + path.hex()


def normalize(path):
    if not path.startswith(b"/") or b"\0" in path:
        raise Refused("invalid", "Not an absolute path")
    # normpath keeps a leading "//", which Linux treats as "/".
    return os.path.normpath(b"/" + path.lstrip(b"/"))


def from_wire(value):
    if not isinstance(value, str):
        raise Refused("invalid", "A path must be text")
    try:
        path = bytes.fromhex(value[len(HEX):]) if value.startswith(HEX) else value.encode("utf-8")
    except ValueError:
        raise Refused("invalid", "Not a valid path") from None
    return normalize(path)


def home():
    try:
        return normalize(os.path.expanduser(b"~"))
    except Refused:
        return b"/"


def shown(name):
    """A name as text to display; bytes that are not UTF-8 become U+FFFD."""
    return name.decode("utf-8", "replace")


# ---------------------------------------------------------------- arguments

def integer(args, name, default, low, high):
    value = args.get(name, default)
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise Refused("invalid", f"{name} must be a whole number from {low} to {high}")
    return value


def flag(args, name, default):
    value = args.get(name, default)
    if not isinstance(value, bool):
        raise Refused("invalid", f"{name} must be true or false")
    return value


def text(args, name, default=""):
    value = args.get(name, default)
    if not isinstance(value, str):
        raise Refused("invalid", f"{name} must be text")
    return value


# ---------------------------------------------------------------- listing

def fold(value):
    """Text for matching: ignores case and how accents are composed."""
    return unicodedata.normalize("NFC", value).casefold()


def name_key(name):
    """Natural order: "file2" before "file10". Splitting on a group alternates
    text and digits, so keys always compare text with text, number with number."""
    parts = re.split(r"([0-9]+)", fold(shown(name)))
    return [int(part) if index % 2 else part for index, part in enumerate(parts)], name


def classify(entry):
    """(kind, is a link). Only links need a stat; other kinds come with the scan."""
    link = False
    try:
        link = entry.is_symlink()
        if entry.is_dir():
            return "folder", link
        if entry.is_file():
            return "file", link
    except OSError:
        return "broken" if link else "unknown", link
    return "broken" if link and not os.path.exists(entry.path) else "other", link


def describe(entry, kind, link):
    item = {"name": shown(entry.name), "path": to_wire(entry.path), "kind": kind, "link": link}
    try:
        info = entry.stat(follow_symlinks=kind != "broken")
    except OSError:
        return item
    item["modified"] = int(info.st_mtime)
    if kind == "file":
        item["size"] = info.st_size
    return item


def browse_directory(args):
    folder = home() if args.get("path") is None else from_wire(args["path"])
    limit = integer(args, "limit", PAGE_SIZE, 1, MAX_PAGE_SIZE)
    offset = integer(args, "offset", 0, 0, MAX_SCAN)
    needle = fold(text(args, "query"))
    hidden = flag(args, "hidden", False)
    folders_first = flag(args, "folders_first", True)
    descending = flag(args, "descending", False)
    reveal = None if args.get("reveal") is None else from_wire(args["reveal"])

    rows, concealed, truncated = [], 0, False
    try:
        with os.scandir(folder) as scan:
            for count, entry in enumerate(scan):
                if count >= MAX_SCAN:
                    truncated = True
                    break
                if needle and needle not in fold(shown(entry.name)):
                    continue
                if entry.name.startswith(b".") and not hidden:
                    concealed += 1
                    continue
                rows.append((entry, *classify(entry)))
    except OSError as error:
        raise refused(error) from None

    rows.sort(key=lambda row: name_key(row[0].name), reverse=descending)
    if folders_first:
        rows.sort(key=lambda row: row[1] != "folder")  # stable: names stay in order

    if reveal is not None:
        for index, row in enumerate(rows):
            if row[0].path == reveal:
                offset = index
                break
    # Start on a page boundary, and on the last page if the folder has shrunk.
    offset = min(offset, max(0, len(rows) - 1)) // limit * limit
    return {
        "path": to_wire(folder),
        "home": to_wire(home()),
        "total": len(rows),
        "concealed": concealed,
        "truncated": truncated,
        "offset": offset,
        "limit": limit,
        "entries": [describe(*row) for row in rows[offset:offset + limit]],
    }


# ---------------------------------------------------------------- typed paths

def expand(typed, base):
    if typed == "~" or typed.startswith("~/"):
        path = home() + b"/" + typed[2:].encode("utf-8")
    elif typed.startswith("/"):
        path = typed.encode("utf-8")
    else:
        path = base + b"/" + typed.encode("utf-8")
    return normalize(path)


def is_folder(path):
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except OSError:
        os.lstat(path)  # raises if there is nothing here; a broken link is an item
        return False


def resolve_path(args):
    typed = text(args, "text")
    base = home() if args.get("base") is None else from_wire(args["base"])
    failure = Refused("invalid", "Type a path")
    # Names may start or end with spaces, so the text as typed goes first.
    for number, candidate in enumerate(dict.fromkeys((typed, typed.strip()))):
        if not candidate:
            continue
        try:
            path = expand(candidate, base)
            if is_folder(path):
                return {"folder": to_wire(path), "reveal": None, "hidden": False}
        except UnicodeEncodeError:
            raise Refused("invalid", "Not a valid path") from None
        except OSError as error:
            if number == 0:
                failure = refused(error)
            continue
        parent, name = os.path.split(path)
        return {"folder": to_wire(parent), "reveal": to_wire(path), "hidden": name.startswith(b".")}
    raise failure


# ---------------------------------------------------------------- Bash

PLAIN = re.compile(rb"[A-Za-z0-9_@%+=:,./-]+")
ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t", "\\": "\\\\"}


def bash_argument(path):
    """One Bash word that expands to exactly these bytes.

    Printable text goes in single quotes, where nothing is special. Anything
    else goes in $'…' with escapes, so a pasted name has no control characters
    for the terminal to act on and no invisible ones. A quote and "!" are
    escaped there too: older versions of Bash end $'…' at \\' when they look for
    history expansions.
    """
    if PLAIN.fullmatch(path):
        return path.decode("ascii")
    characters = path.decode("utf-8", "surrogateescape")
    if characters.isprintable():
        return "'" + characters.replace("'", "'\\''") + "'"
    out = []
    for character in characters:
        if character in ESCAPES:
            out.append(ESCAPES[character])
        elif character.isprintable() and character not in "'!":
            out.append(character)
        else:
            out.extend(f"\\{byte:03o}" for byte in character.encode("utf-8", "surrogateescape"))
    return "$'" + "".join(out) + "'"


def quote_paths(args):
    paths = args.get("paths")
    if not isinstance(paths, list) or not 0 < len(paths) <= MAX_QUOTED:
        raise Refused("invalid", f"paths must list 1 to {MAX_QUOTED} paths")
    words, size = [], -1
    for path in paths:
        word = bash_argument(from_wire(path))
        size += 1 + len(word.encode("utf-8"))
        if size > COPY_LIMIT:
            raise Refused("too_long", "The result is over 64 KiB")
        words.append(word)
    return {"text": " ".join(words), "count": len(words)}


# ---------------------------------------------------------------- tools

PATH = {"type": "string", "description": "Absolute path, or hex: and the path's bytes when it is not UTF-8."}


def tool(name, description, properties, required=()):
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": list(required),
                        "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    }


TOOLS = [
    tool("browse_directory", "List one page of a folder's entries, sorted by name. Reads names and basic details only.", {
        "path": {**PATH, "description": PATH["description"] + " The home folder when omitted."},
        "offset": {"type": "integer", "minimum": 0, "maximum": MAX_SCAN, "description": "Index of the first entry."},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE, "description": "Entries per page."},
        "query": {"type": "string", "description": "Keep names that contain this text, ignoring case."},
        "hidden": {"type": "boolean", "description": "Include names that start with a dot."},
        "folders_first": {"type": "boolean", "description": "Put folders before files."},
        "descending": {"type": "boolean", "description": "Sort names from Z to A."},
        "reveal": {**PATH, "description": "Return the page that holds this entry instead of the one at offset."},
    }),
    tool("resolve_path", "Find the folder to show for a typed path, and the entry to select when it names a file.", {
        "text": {"type": "string", "description": "Absolute path, path relative to base, or path starting with ~."},
        "base": PATH,
    }, ["text"]),
    tool("quote_paths", "Quote paths as Bash arguments separated by spaces.", {
        "paths": {"type": "array", "items": PATH, "minItems": 1, "maxItems": MAX_QUOTED},
    }, ["paths"]),
]
HANDLERS = {"browse_directory": browse_directory, "resolve_path": resolve_path, "quote_paths": quote_paths}
READS_DISK = ("browse_directory", "resolve_path")


def failure(code, message):
    return {"content": [{"type": "text", "text": message}],
            "structuredContent": {"error": code, "message": message}, "isError": True}


def call(name, args):
    handler = HANDLERS.get(name) if isinstance(name, str) else None
    if handler is None:
        return failure("invalid", "Unknown tool")
    try:
        result = handler(args if isinstance(args, dict) else {})
    except Refused as error:
        return failure(error.code, str(error))
    except Exception as error:  # one bad request must not end the server
        print(f"{name}: {type(error).__name__}", file=sys.stderr)
        return failure("io", "The request could not be completed")
    return {"content": [{"type": "text", "text": "ok"}], "structuredContent": result}


# ---------------------------------------------------------------- protocol

OUTPUT = threading.Lock()
WORKERS = threading.BoundedSemaphore(MAX_WORKERS)


def send(message):
    data = json.dumps(message).encode("ascii") + b"\n"
    with OUTPUT:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


def reply(request_id, result):
    send({"jsonrpc": "2.0", "id": request_id, "result": result})


def work(request_id, name, args):
    try:
        result = call(name, args)
    finally:
        WORKERS.release()
    reply(request_id, result)


def handle(message):
    """Answers one request; returns the thread when a folder read was started."""
    request_id, method = message["id"], message.get("method")
    params = message.get("params")
    params = params if isinstance(params, dict) else {}
    if method == "initialize":
        reply(request_id, {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                           "capabilities": {"tools": {}},
                           "serverInfo": {"name": "file-directory", "version": VERSION}})
    elif method == "ping":
        reply(request_id, {})
    elif method == "tools/list":
        reply(request_id, {"tools": TOOLS})
    elif method == "tools/call":
        name, args = params.get("name"), params.get("arguments")
        if name not in READS_DISK:
            reply(request_id, call(name, args))
        elif not WORKERS.acquire(blocking=False):
            reply(request_id, failure("busy", "Other folders are still being read"))
        else:
            # A folder on a mount that stopped responding can block for good.
            # On its own thread it does not hold up the others.
            thread = threading.Thread(target=work, args=(request_id, name, args), daemon=True)
            thread.start()
            return thread
    else:
        send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "method not found"}})
    return None


def main():
    running = []
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or "id" not in message:
            continue  # notifications need no reply
        thread = handle(message)
        running = [other for other in running if other.is_alive()]
        if thread:
            running.append(thread)
    for thread in running:
        thread.join(timeout=2)


if __name__ == "__main__":
    main()
