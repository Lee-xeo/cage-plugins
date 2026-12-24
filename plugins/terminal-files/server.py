"""Page-only file operations. Runs as the signed-in Linux user over stdio."""
import ctypes
import errno
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

HOME = os.path.expanduser("~")
PAGE = 120
CALL_SECONDS = 50  # Includes time in the queue. Leave 10 seconds for cleanup.
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW


class Operation:
    def __init__(self):
        self.deadline = time.monotonic() + CALL_SECONDS
        self.cancelled = threading.Event()

    def check(self):
        if self.cancelled.is_set() or time.monotonic() >= self.deadline:
            raise TimeoutError()


def tool(name, description, fields, required=()):
    return {
        "name": name,
        "description": description,
        "_meta": {"ui": {"visibility": ["app"]}},
        "inputSchema": {
            "type": "object", "properties": fields, "required": list(required),
            "additionalProperties": False,
        },
    }


TEXT = {"type": "string"}
SOURCE = {"path": TEXT, "stamp": TEXT}
TARGET = {"directory": TEXT, "directoryStamp": TEXT}
TOOLS = [
    tool("list_folder", "List a folder with optional sorting and name filtering.", {
        "path": TEXT, "query": TEXT, "hidden": {"type": "boolean"},
        "offset": {"type": "integer", "minimum": 0},
        "sort": {"type": "string", "enum": ["name", "size", "path", "modified"]},
        "desc": {"type": "boolean"},
    }),
    tool("new_folder", "Create a folder without replacing any item.",
         {**TARGET, "name": TEXT}, (*TARGET, "name")),
    tool("rename_entry", "Rename a file or folder in place.",
         {**SOURCE, "name": TEXT}, (*SOURCE, "name")),
    tool("copy_entry", "Copy a selected file or folder without overwriting existing files.",
         {**SOURCE, **TARGET}, (*SOURCE, *TARGET)),
]


def mounts():
    # Only the mount points visible here. Never interpret the source field as a path.
    points = {}
    with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as stream:
        for line in stream:
            fields, filesystem = line.split(" - ", 1)
            path = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields.split()[4])
            points[path] = filesystem.split()[0]
    return points


def inside(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def absolute(path):
    if not isinstance(path, str) or not path.startswith("/") or "\0" in path:
        raise ValueError("invalid")
    path = os.path.normpath("/" + path.lstrip("/"))
    if any(inside(path, root) for root in ("/proc", "/dev", "/sys")):
        raise PermissionError()
    return path


def check_name(name):
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\0" in name:
        raise ValueError("invalid")
    return name


@contextmanager
def directory(path):
    # Resolve every component relative to the last opened folder. A link cannot
    # redirect a later rename or paste into another directory.
    fd = os.open("/", os.O_PATH | DIRECTORY)
    try:
        for part in path.split("/")[1:]:
            if part:
                child = os.open(part, os.O_PATH | DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = child
        yield fd
    finally:
        os.close(fd)


def stamp(info):
    # Folder timestamps change as soon as the first item in a batch is pasted.
    value = f"{info.st_dev}:{info.st_ino}"
    if not stat.S_ISDIR(info.st_mode):
        value += f":{info.st_ctime_ns}:{info.st_size}"
    return value


def on_share(path, shares):
    return any(inside(path, mount) for mount in shares)


def writable(path, shares):
    return (inside(path, HOME) or on_share(path, shares)) and os.access(path, os.W_OK)


def kind_of(mode):
    if stat.S_ISDIR(mode):
        return "folder"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISLNK(mode):
        return "link"
    return "other"


def describe(parent, name, info, points):
    path = os.path.join(parent, name)
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        # JSON cannot represent non-UTF-8 names. Keep the actual bytes usable in Bash.
        raw = os.fsencode(path)
        return {"name": os.fsencode(name).decode("utf-8", "backslashreplace"), "kind": "other",
                "argument": "$'" + "".join(f"\\{b:03o}" for b in raw) + "'"}
    item = {"name": name, "kind": "other"}
    if info:
        kind = kind_of(info.st_mode)
        item.update(kind=kind, modified=info.st_mtime_ns // 1_000_000)
        if kind == "file":
            item["size"] = info.st_size
        if kind in ("file", "folder") and path != HOME and path not in points:
            item["stamp"] = stamp(info)
    return item


def metadata(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except OSError:
        return None


def list_folder(args, points, shares, check):
    path = absolute(args.get("path") or HOME)
    order = args.get("sort", "name")
    query = args.get("query", "").casefold()
    offset = args.get("offset", 0)
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("invalid")
    with directory(path) as fd:
        # For name and path sorting, only stat the visible page. Network shares
        # should not need a round trip for every off-screen file.
        rows = []
        with os.scandir(f"/proc/self/fd/{fd}") as entries:
            for entry in entries:
                check()
                name = entry.name
                if (name.startswith(".") and not args.get("hidden")) or query not in name.casefold():
                    continue
                key, info = 0, None
                if order in ("size", "modified"):
                    info = metadata(fd, name)
                    if order == "modified":
                        key = info.st_mtime_ns if info else -1
                    else:
                        key = info.st_size if info and stat.S_ISREG(info.st_mode) else -1
                rows.append((key, name.casefold(), name, info))
        rows.sort(reverse=bool(args.get("desc")))
        # The ordered names determine page boundaries, even on mounts with
        # coarse timestamps. Keep the destination stamp stable for batch writes.
        listing = None
        if offset or len(rows) > PAGE:
            digest = hashlib.sha256()
            for _, _, name, _ in rows:
                digest.update(os.fsencode(name) + b"\0")
            listing = digest.hexdigest()
        items = [describe(path, name, info or metadata(fd, name), points)
                 for _, _, name, info in rows[offset:offset + PAGE]]
        return {"path": path, "home": HOME, "shares": shares, "items": items, "total": len(rows),
                "stamp": stamp(os.fstat(fd)), "listing": listing, "writable": writable(path, shares),
                "canRename": not on_share(path, shares)}


def rename_new(parent, old, dest, new):
    # Linux RENAME_NOREPLACE. A plain rename after an existence check could
    # overwrite a concurrent edit. Some network filesystems cannot do this.
    if ctypes.CDLL(None, use_errno=True).renameat2(parent, os.fsencode(old), dest, os.fsencode(new), 1):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


@contextmanager
def directory_at(parent, name):
    fd = os.open(name, os.O_PATH | DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def source_file(parent, name):
    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if kind_of(info.st_mode) not in ("file", "folder"):
            raise ValueError("unsafe")
        yield fd, info
    finally:
        os.close(fd)


def copy_item(src, info, dest, name, check):
    check()
    source = f"/proc/self/fd/{src}"
    if stat.S_ISREG(info.st_mode):
        with open(source, "rb") as reader:
            out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                          info.st_mode & 0o777, dir_fd=dest)
            with os.fdopen(out, "wb") as writer:
                while chunk := reader.read(1024 * 1024):
                    check()
                    writer.write(chunk)
            if stamp(os.fstat(reader.fileno())) != stamp(info):
                raise FileNotFoundError()
        return
    os.mkdir(name, 0o700, dir_fd=dest)
    with directory_at(dest, name) as folder:
        with os.scandir(source) as entries:
            for entry in entries:
                with source_file(src, entry.name) as (child, meta):
                    if meta.st_dev != info.st_dev:
                        raise PermissionError()
                    copy_item(child, meta, folder, entry.name, check)


def paste(src, info, path, dest, target, sshfs, check):
    folder = stat.S_ISDIR(info.st_mode)
    if folder and inside(target, path):
        raise ValueError("nested")
    if folder and info.st_dev != os.fstat(dest).st_dev:
        raise ValueError("cross")
    if folder and sshfs:
        raise OSError(errno.EOPNOTSUPP, "unsupported")
    name = os.path.basename(path)
    base, ext = (name, "") if folder else os.path.splitext(name)
    # Publish only complete copies. The private staging directory and the
    # destination are on the same filesystem, even for a mounted project.
    check()
    with tempfile.TemporaryDirectory(dir=f"/proc/self/fd/{dest}", prefix=".copy-") as staging:
        with directory_at(dest, os.path.basename(staging)) as temp:
            copy_item(src, info, temp, "item", check)
            for n in range(1, 10001):
                candidate = name if n == 1 else f"{base} ({n}){ext}"
                check()
                try:
                    if sshfs:
                        # SSHFS lacks RENAME_NOREPLACE. Link the completed file
                        # before cleaning up its temporary name, never the source.
                        os.link("item", candidate, src_dir_fd=temp, dst_dir_fd=dest,
                                follow_symlinks=False)
                    else:
                        rename_new(temp, "item", dest, candidate)
                    return {"name": candidate}
                except FileExistsError:
                    continue
    raise FileExistsError()


def handle(name, args, check):
    check()
    points = mounts()
    shares = sorted(path for path, fs in points.items() if fs == "fuse.sshfs")
    if name == "list_folder":
        return list_folder(args, points, shares, check)

    if name in ("new_folder", "copy_entry"):
        target = absolute(args["directory"])
        with directory(target) as dest:
            if stamp(os.fstat(dest)) != args["directoryStamp"]:
                raise FileNotFoundError()
            if not writable(target, shares):
                raise PermissionError()
            if name == "new_folder":
                leaf = check_name(args["name"])
                check()
                os.mkdir(leaf, dir_fd=dest)
                return {"name": leaf}
            return use_selection(args, points, shares, check, dest, target)
    if name == "rename_entry":
        return use_selection(args, points, shares, check)
    raise ValueError("invalid")


def use_selection(args, points, shares, check, dest=None, target=None):
    path = absolute(args["path"])
    parent, leaf = os.path.split(path)
    with directory(parent) as fd, source_file(fd, check_name(leaf)) as (src, info):
        if stamp(info) != args["stamp"]:
            raise FileNotFoundError()
        if path == HOME or path in points or (stat.S_ISDIR(info.st_mode) and
                any(inside(mount, path) for mount in (*points, HOME))):
            raise PermissionError()
        if dest is not None:
            return paste(src, info, path, dest, target, on_share(target, shares), check)
        if not writable(parent, shares):
            raise PermissionError()
        if on_share(parent, shares):
            raise OSError(errno.EOPNOTSUPP, "unsupported")
        new = check_name(args["name"])
        if new != leaf:
            check()
            rename_new(fd, leaf, fd, new)
        return {"name": new}


def failure(error):
    if isinstance(error, (FileNotFoundError, NotADirectoryError)):
        return "changed"
    if isinstance(error, FileExistsError):
        return "exists"
    if isinstance(error, PermissionError) or getattr(error, "errno", None) == errno.EROFS:
        return "denied"
    if getattr(error, "errno", None) in (errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL):
        return "unsupported"
    if isinstance(error, ValueError) and str(error) in ("nested", "cross", "unsafe", "invalid"):
        return str(error)
    return "failed"


def respond(request, check):
    method, params = request.get("method"), request.get("params", {})
    if method == "initialize":
        return {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                "serverInfo": {"name": "terminal-files", "version": "0.1.1"}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "ping":
        return {}
    if method != "tools/call":
        return None
    try:
        result = handle(params["name"], params.get("arguments", {}), check)
        return {"content": [{"type": "text", "text": json.dumps(result)}], "structuredContent": result}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
        return {"isError": True, "content": [{"type": "text", "text": failure(error)}]}


def serve(lines):
    # Keep stdin responsive to cancellation while both views share a single
    # worker. Only the worker writes to stdout or touches the filesystem.
    pending = {}
    lock = threading.Lock()
    invalid = {"code": -32600, "message": "Invalid request"}

    def send(reply):
        print(json.dumps(reply, separators=(",", ":")), flush=True)

    def execute(request, operation):
        ident = request["id"]
        reply = {"jsonrpc": "2.0", "id": ident}
        try:
            result = respond(request, operation.check)
            if result is None:
                reply["error"] = {"code": -32601, "message": "Unknown method"}
            else:
                reply["result"] = result
        except (ValueError, TypeError, KeyError, AttributeError):
            reply["error"] = invalid
        finally:
            with lock:
                pending.pop(ident, None)
        if not operation.cancelled.is_set():
            send(reply)

    with ThreadPoolExecutor(max_workers=1) as worker:
        for line in lines:
            try:
                request = json.loads(line)
            except ValueError:
                worker.submit(send, {"jsonrpc": "2.0", "id": None, "error": invalid})
                continue
            if not isinstance(request, dict):
                continue
            if request.get("method") == "notifications/cancelled":
                params = request.get("params")
                ident = params.get("requestId") if isinstance(params, dict) else None
                with lock:
                    if isinstance(ident, (int, str)) and ident in pending:
                        pending[ident].cancelled.set()
                continue
            ident = request.get("id")
            if isinstance(ident, (int, str)):
                operation = Operation()
                with lock:
                    pending[ident] = operation
                worker.submit(execute, request, operation)


if __name__ == "__main__":
    serve(sys.stdin.buffer)
