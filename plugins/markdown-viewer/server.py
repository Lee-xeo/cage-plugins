"""Stdio JSON-RPC 2.0 MCP server for discovering, searching, reading, and saving Markdown files."""

from __future__ import annotations

import base64
import csv
import errno
import hashlib
import json
import lzma
import os
import pathlib
import posixpath
import re
import sys
import tempfile
import zlib

from index_engine import (
    FENCE_RE,
    INLINE_CODE_RE,
    ProjectIndex,
    _strip_leading_dot_slash,
    build_project_graph,
    compile_search_pattern,
    filter_entries_by_scope,
    format_task_metadata,
    inspect_links,
    parse_task_metadata,
    search_entries,
    summarize_tags,
    summarize_tasks,
)
from office_reader import OFFICE_EXTENSIONS, doc_type_for_path, read_office_file

SERVER_NAME = "markdown-viewer"
SERVER_VERSION = "1.10.0"
_INDEX = ProjectIndex()
TASK_TOGGLE_RE = re.compile(r"^(\s*(?:[-*+]|\d{1,9}[.)])\s+\[)([ xX])(\]\s*.*)$")
MARKDOWN_EXTENSIONS = {".md", ".markdown", ".mdx"}
ASSET_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".svg": "image/svg+xml",
}
SKIP_DIRS = {"node_modules", "_output", "__pycache__", "dist", "build", "target"}
MAX_FILES = 500
MAX_READ_BYTES = 512 * 1024
MAX_READ_ASSET_BYTES = 4 * 1024 * 1024
MAX_UPLOAD_ASSET_BYTES = 512 * 1024
EXPORT_EXTENSIONS = {".html", ".svg"}
MAX_PATH_ARG_BYTES = 1024
MAX_SEARCH_MATCHES = 200
MOUNTINFO_PATH = pathlib.Path("/proc/self/mountinfo")
WIKILINK_RE = re.compile(r"\[\[([^\[\]]+)\]\]")
MD_LINK_RE = re.compile(r"\[[^\[\]\n]*\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
MD_LINK_REPLACE_RE = re.compile(r"(!?\[[^\[\]\n]*\]\()([^)\s]+)((?:\s+[\"'][^\"']*[\"'])?\))")

TOOLS = json.loads(pathlib.Path(__file__).with_name("tools.json").read_text(encoding="utf-8"))


def _split_line_ending(raw_line: str) -> tuple[str, str]:
    if raw_line.endswith("\r\n"):
        return raw_line[:-2], "\r\n"
    if raw_line and raw_line[-1] in ("\n", "\r", "\u2028", "\u2029", "\x85"):
        return raw_line[:-1], raw_line[-1]
    return raw_line, ""


def _compute_etag(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:16]


def _is_within_root(root_real: str, target_real: str) -> bool:
    try:
        return os.path.commonpath([root_real, target_real]) == root_real
    except ValueError:
        return False


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _iter_markdown_files(root_real: str, allowed_exts: set[str] | None = None):
    exts = allowed_exts if allowed_exts is not None else MARKDOWN_EXTENSIONS
    for current_root, dirnames, filenames in os.walk(root_real, topdown=True, followlinks=False):
        kept_dirs = []
        for dname in sorted(dirnames):
            if dname.startswith(".") or dname in SKIP_DIRS:
                continue
            full_dir = os.path.join(current_root, dname)
            if os.path.islink(full_dir):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            if os.path.splitext(fname)[1].lower() not in exts:
                continue
            full_file = os.path.join(current_root, fname)
            if os.path.islink(full_file):
                resolved = os.path.realpath(full_file)
                if (
                    not _is_within_root(root_real, resolved)
                    or not os.path.isfile(resolved)
                    or os.path.splitext(resolved)[1].lower() not in exts
                ):
                    continue
            if not os.path.isfile(full_file):
                continue
            rel_path = pathlib.PurePosixPath(
                *pathlib.Path(os.path.relpath(full_file, root_real)).parts
            ).as_posix()
            yield rel_path, full_file


def _resolve_markdown_path(
    root_dir: str,
    rel_path: str,
    must_exist: bool = True,
    allowed_exts: set[str] | None = None,
    reject_symlink: bool = False,
    follow_leaf_symlink: bool = True,
) -> tuple[str, str, str]:
    exts = allowed_exts if allowed_exts is not None else MARKDOWN_EXTENSIONS
    root_real = os.path.realpath(root_dir)
    if not os.path.isdir(root_real):
        raise ValueError("Project root directory does not exist.")

    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError("Parameter 'path' must be a non-empty string.")
    if len(rel_path.encode("utf-8")) > MAX_PATH_ARG_BYTES:
        raise ValueError("Parameter 'path' exceeds maximum allowed length.")
    if _has_control_chars(rel_path):
        raise ValueError("Parameter 'path' contains invalid control characters.")
    if "\\" in rel_path or os.path.isabs(rel_path) or rel_path.startswith("/"):
        raise ValueError("Parameter 'path' must be a relative POSIX path.")

    posix_path = pathlib.PurePosixPath(rel_path)
    if ".." in posix_path.parts or not posix_path.parts:
        raise ValueError("Parent directory traversal ('..') is not allowed.")

    if posix_path.suffix.lower() not in exts:
        if exts is MARKDOWN_EXTENSIONS:
            raise ValueError("Only Markdown files (.md, .markdown, .mdx) are supported.")
        raise ValueError("Unsupported document file extension.")

    joined = os.path.join(root_real, *posix_path.parts)
    if reject_symlink:
        probe = root_real
        for part in posix_path.parts:
            probe = os.path.join(probe, part)
            if os.path.islink(probe):
                raise ValueError("Target path cannot be a symbolic link.")
    if os.path.islink(joined):
        resolved_link = os.path.realpath(joined)
        if not _is_within_root(root_real, resolved_link):
            raise ValueError("Requested path resolves outside the project root.")
        if os.path.splitext(resolved_link)[1].lower() not in exts:
            if exts is MARKDOWN_EXTENSIONS:
                raise ValueError("Only Markdown files (.md, .markdown, .mdx) are supported.")
            raise ValueError("Unsupported document file extension.")
        if follow_leaf_symlink:
            target_real = resolved_link
        else:
            parent_real = os.path.realpath(os.path.dirname(joined))
            if not _is_within_root(root_real, parent_real):
                raise ValueError("Requested path resolves outside the project root.")
            target_real = os.path.join(parent_real, posix_path.name)
    else:
        target_real = os.path.realpath(joined)

    if target_real == root_real or not _is_within_root(root_real, target_real):
        raise ValueError("Requested path resolves outside the project root.")

    if os.path.splitext(target_real)[1].lower() not in exts:
        if exts is MARKDOWN_EXTENSIONS:
            raise ValueError("Only Markdown files (.md, .markdown, .mdx) are supported.")
        raise ValueError("Unsupported document file extension.")

    if must_exist and not os.path.isfile(target_real):
        raise ValueError(f"Document file not found: {posix_path.as_posix()}")

    normalized = pathlib.PurePosixPath(
        *pathlib.Path(os.path.relpath(target_real, root_real)).parts
    ).as_posix()
    return root_real, target_real, normalized


def _mounted_project_roots() -> set[str]:
    try:
        mountinfo = MOUNTINFO_PATH.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return set()

    roots = set()
    for line in mountinfo.split("\n"):
        mount, _, filesystem = line.partition(" - ")
        if not filesystem.startswith("fuse.sshfs "):
            continue
        fields = mount.split(" ")
        if len(fields) >= 5:
            # mountinfo escapes spaces, tabs, newlines and backslashes as octal.
            root = re.sub(r"\\(040|011|012|134)", lambda match: chr(int(match[1], 8)), fields[4])
            roots.add(root)
    return roots


def discover_workspaces(root_dir: str) -> dict[str, str]:
    """Discover sibling project shares from the mount table, without scanning their parent."""
    root_real = os.path.realpath(root_dir)
    if not os.path.isdir(root_real):
        raise ValueError("Project root directory does not exist.")
    current_name = os.path.basename(root_real) or "project"
    workspaces: dict[str, str] = {current_name: root_real}

    mounted_roots = _mounted_project_roots()
    if root_real not in mounted_roots:
        return workspaces

    parent = os.path.dirname(root_real)
    for path in sorted(mounted_roots):
        if os.path.dirname(path) != parent:
            continue
        name = os.path.basename(path)
        if name.startswith(".") or name in SKIP_DIRS or name in workspaces:
            continue
        if os.path.realpath(path) != path or not os.path.isdir(path):
            continue
        workspaces[name] = path
        if len(workspaces) >= 20:
            break
    return workspaces


def _resolve_scoped_markdown_path(
    root_dir: str,
    rel_path: str,
    scope: str = "project",
    must_exist: bool = True,
    allowed_exts: set[str] | None = None,
    reject_symlink: bool = False,
    follow_leaf_symlink: bool = True,
) -> tuple[str, str, str]:
    if scope != "all":
        return _resolve_markdown_path(
            root_dir,
            rel_path,
            must_exist=must_exist,
            allowed_exts=allowed_exts,
            reject_symlink=reject_symlink,
            follow_leaf_symlink=follow_leaf_symlink,
        )

    if not isinstance(rel_path, str) or "/" not in rel_path:
        raise ValueError("Cross-workspace path must be formatted as '<workspace>/<relative-path>'.")
    ws_name, inner_rel = rel_path.split("/", 1)
    workspaces = discover_workspaces(root_dir)
    if ws_name not in workspaces:
        raise ValueError(f"Workspace '{ws_name}' is not in the authorized workspace list.")
    ws_real, target_real, inner_norm = _resolve_markdown_path(
        workspaces[ws_name],
        inner_rel,
        must_exist=must_exist,
        allowed_exts=allowed_exts,
        reject_symlink=reject_symlink,
        follow_leaf_symlink=follow_leaf_symlink,
    )
    return ws_real, target_real, f"{ws_name}/{inner_norm}"


def _refresh_scoped_entries(root_dir: str, scope: str = "project") -> dict[str, dict]:
    root_real = os.path.realpath(root_dir)
    if not os.path.isdir(root_real):
        raise ValueError("Project root directory does not exist.")
    if scope == "all":
        workspaces = discover_workspaces(root_real)
        return _INDEX.refresh_multi(workspaces)
    return _INDEX.refresh(root_real)


def list_markdown_files(root_dir: str, scope: str = "project", include_docs: bool = False) -> dict:
    root_real = os.path.realpath(root_dir)
    if not os.path.isdir(root_real):
        raise ValueError("Project root directory does not exist.")

    workspaces = discover_workspaces(root_real)
    allowed = (MARKDOWN_EXTENSIONS | OFFICE_EXTENSIONS) if include_docs else MARKDOWN_EXTENSIONS
    entries = []
    truncated = False

    if scope == "all":
        for ws_name, ws_real in workspaces.items():
            for rel_path, full_file in _iter_markdown_files(ws_real, allowed_exts=allowed):
                try:
                    st = os.stat(full_file)
                except OSError:
                    continue
                if len(entries) >= MAX_FILES:
                    truncated = True
                    break
                item = {
                    "path": f"{ws_name}/{rel_path}",
                    "workspace": ws_name,
                    "bytes": st.st_size,
                    "mtime": int(st.st_mtime),
                    "mtimeNs": st.st_mtime_ns,
                }
                if include_docs:
                    item["docType"] = doc_type_for_path(rel_path)
                entries.append(item)
            if truncated:
                break
    else:
        for rel_path, full_file in _iter_markdown_files(root_real, allowed_exts=allowed):
            try:
                st = os.stat(full_file)
            except OSError:
                continue
            if len(entries) >= MAX_FILES:
                truncated = True
                break
            item = {
                "path": rel_path,
                "bytes": st.st_size,
                "mtime": int(st.st_mtime),
                "mtimeNs": st.st_mtime_ns,
            }
            if include_docs:
                item["docType"] = doc_type_for_path(rel_path)
            entries.append(item)

    entries.sort(key=lambda item: item["path"])
    return {
        "project": os.path.basename(root_real) or root_real,
        "scope": "all" if scope == "all" else "project",
        "workspaces": list(workspaces.keys()),
        "files": entries,
        "total": len(entries),
        "truncated": truncated,
    }


def read_office_document(root_dir: str, rel_path: str, scope: str = "project") -> dict:
    _, target_real, normalized = _resolve_scoped_markdown_path(
        root_dir,
        rel_path,
        scope=scope,
        must_exist=True,
        allowed_exts=OFFICE_EXTENSIONS,
    )
    payload = read_office_file(target_real)
    payload["path"] = normalized
    return payload


def _decode_utf8_prefix(raw: bytes, limit: int) -> tuple[str, bool]:
    if len(raw) <= limit:
        return raw.decode("utf-8"), False

    for trim in range(4):
        end = limit - trim
        if end <= 0:
            break
        try:
            return raw[:end].decode("utf-8"), True
        except UnicodeDecodeError as exc:
            if exc.start < limit - 4:
                raise
    return raw[:limit].decode("utf-8"), True


def read_markdown_file(root_dir: str, rel_path: str, scope: str = "project") -> dict:
    _, target_real, normalized = _resolve_scoped_markdown_path(root_dir, rel_path, scope=scope, must_exist=True)

    st = os.stat(target_real)
    total_bytes = st.st_size
    with open(target_real, "rb") as handle:
        raw = handle.read(MAX_READ_BYTES + 1)

    if b"\x00" in raw:
        raise ValueError("File appears to be binary and cannot be read as UTF-8 text.")

    try:
        text, truncated = _decode_utf8_prefix(raw, MAX_READ_BYTES)
    except UnicodeDecodeError as exc:
        raise ValueError("File is not valid UTF-8 text.") from exc

    etag = _compute_etag(raw[:MAX_READ_BYTES] if truncated else raw)
    return {
        "path": normalized,
        "content": text,
        "bytes": total_bytes,
        "truncated": truncated,
        "readOnly": truncated,
        "etag": etag,
        "mtimeNs": st.st_mtime_ns,
    }


def search_markdown_files(
    root_dir: str,
    query: str,
    limit: int = 80,
    tags: list[str] | None = None,
    case_sensitive: bool = False,
    whole_word: bool = False,
    regex: bool = False,
    path_prefix: str = "",
    sort_by: str = "relevance",
    include_context: bool = False,
    scope: str = "project",
) -> dict:
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Parameter 'query' must be a non-empty string.")
    if len(query) > 240:
        raise ValueError("Parameter 'query' is too long (max 240 characters).")
    if limit is None:
        limit = 80
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("Parameter 'limit' must be a positive integer.")
    if tags is not None and not isinstance(tags, list):
        raise ValueError("Parameter 'tags' must be a list of tag strings.")
    if path_prefix is not None and not isinstance(path_prefix, str):
        raise ValueError("Parameter 'pathPrefix' must be a string.")
    limit = min(limit, MAX_SEARCH_MATCHES)

    entries = _refresh_scoped_entries(root_dir, scope=scope)
    return search_entries(
        entries,
        query,
        limit=limit,
        tags=tags,
        case_sensitive=bool(case_sensitive),
        whole_word=bool(whole_word),
        regex=bool(regex),
        path_prefix=path_prefix or "",
        sort_by=str(sort_by or "relevance"),
        include_context=bool(include_context),
    )


def _strip_ext(posix_path: str) -> str:
    for ext in MARKDOWN_EXTENSIONS:
        if posix_path.lower().endswith(ext):
            return posix_path[: -len(ext)]
    return posix_path


def get_backlinks(root_dir: str, rel_path: str, scope: str = "project") -> dict:
    _, _, target_norm = _resolve_scoped_markdown_path(root_dir, rel_path, scope=scope, must_exist=True)
    target_ws, target_inner = _split_scoped_norm(target_norm, scope)
    target_norm_low = target_norm.lower()
    target_no_ext = _strip_ext(target_norm).lower()
    target_inner_low = target_inner.lower()
    target_inner_no_ext = _strip_ext(target_inner).lower()
    target_stem = pathlib.PurePosixPath(target_no_ext).name.lower()
    target_name = pathlib.PurePosixPath(target_norm).name.lower()
    entries = _refresh_scoped_entries(root_dir, scope=scope)

    backlinks = []
    for src_path in sorted(entries.keys()):
        if src_path == target_norm:
            continue
        entry = entries[src_path]
        src_ws = str(entry.get("workspace") or "")
        src_dir = pathlib.PurePosixPath(src_path).parent.as_posix()
        lines = entry.get("lines", [])
        seen_lines: set[int] = set()

        for wl in entry.get("wikilinks", []):
            lineno = wl["line"]
            if lineno in seen_lines:
                continue
            target_part = wl["target"].strip().replace("\\", "/")
            if not target_part:
                continue
            matched = False
            if target_part.startswith("./") or target_part.startswith("../"):
                rel_base = src_dir if src_dir not in ("", ".") else ""
                rel_joined = (
                    os.path.normpath(os.path.join(rel_base, target_part)).replace("\\", "/")
                    if rel_base
                    else os.path.normpath(target_part).replace("\\", "/")
                )
                rel_low = rel_joined.lower()
                if rel_low == target_norm_low or _strip_ext(rel_low) == target_no_ext:
                    matched = True
            else:
                clean = target_part.lstrip("/").lower()
                clean_no_ext = _strip_ext(clean)
                if clean == target_norm_low or clean_no_ext == target_no_ext:
                    matched = True
                elif scope == "all" and src_ws and src_ws == target_ws and (
                    clean == target_inner_low or clean_no_ext == target_inner_no_ext
                ):
                    matched = True
                elif "/" not in clean and (clean_no_ext == target_stem or clean == target_name):
                    matched = True

            if matched:
                seen_lines.add(lineno)
                snippet = lines[lineno - 1].strip()[:160] if 1 <= lineno <= len(lines) else ""
                backlinks.append({
                    "path": src_path,
                    "line": lineno,
                    "kind": "wikilink",
                    "linkText": f"[[{wl['raw']}]]",
                    "snippet": snippet,
                })
                if len(backlinks) >= MAX_SEARCH_MATCHES:
                    return {"target": target_norm, "backlinks": backlinks}

        for ml in entry.get("mdLinks", []):
            lineno = ml["line"]
            if lineno in seen_lines:
                continue
            resolved = os.path.normpath(os.path.join(src_dir, ml["href"])).replace("\\", "/")
            if resolved == target_norm:
                seen_lines.add(lineno)
                snippet = lines[lineno - 1].strip()[:160] if 1 <= lineno <= len(lines) else ""
                backlinks.append({
                    "path": src_path,
                    "line": lineno,
                    "kind": "markdown",
                    "linkText": ml["raw"],
                    "snippet": snippet,
                })
                if len(backlinks) >= MAX_SEARCH_MATCHES:
                    return {"target": target_norm, "backlinks": backlinks}

    backlinks.sort(key=lambda item: (item["path"], item["line"]))
    return {"target": target_norm, "backlinks": backlinks}


def _atomic_create_bytes(target_real: str, data: bytes, prefix: str = ".mdsave-") -> bool:
    """Atomically create a new file only if the target path does not already exist."""
    if os.path.lexists(target_real):
        return False

    parent_dir = os.path.dirname(target_real)
    fd, tmp_path = tempfile.mkstemp(prefix=prefix, dir=parent_dir)
    fallback_excl = False
    try:
        try:
            handle = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())

        try:
            os.link(tmp_path, target_real)
            return True
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                return False
            if exc.errno in (
                errno.EPERM,
                errno.EOPNOTSUPP,
                getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
                errno.ENOSYS,
                errno.EXDEV,
            ):
                fallback_excl = True
            else:
                raise
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    if not fallback_excl:
        return False

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        excl_fd = os.open(target_real, flags, 0o644)
    except FileExistsError:
        return False
    except OSError as exc:
        if exc.errno == errno.EEXIST:
            return False
        raise

    try:
        handle = os.fdopen(excl_fd, "wb")
    except Exception:
        os.close(excl_fd)
        try:
            os.unlink(target_real)
        except OSError:
            pass
        raise

    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            os.unlink(target_real)
        except OSError:
            pass
        raise
    return True


def _build_exists_conflict(normalized: str, target_real: str) -> dict:
    """Build a structured conflict payload for an existing target without decoding file contents."""
    result: dict = {
        "path": normalized,
        "saved": False,
        "conflict": True,
        "exists": True,
    }
    try:
        st = os.lstat(target_real)
        result["diskMtimeNs"] = st.st_mtime_ns
        result["diskBytes"] = st.st_size
        if not os.path.islink(target_real) and os.path.isfile(target_real) and st.st_size <= MAX_READ_BYTES:
            with open(target_real, "rb") as handle:
                disk_raw = handle.read(MAX_READ_BYTES + 1)
            if len(disk_raw) <= MAX_READ_BYTES:
                result["diskEtag"] = _compute_etag(disk_raw)
    except OSError:
        pass
    return result


def save_markdown_file(
    root_dir: str,
    rel_path: str,
    content: str,
    expected_etag: str | None = None,
    force: bool = False,
    create_dirs: bool = False,
    scope: str = "project",
    create_only: bool = False,
) -> dict:
    if not isinstance(create_only, bool):
        raise ValueError("Parameter 'createOnly' must be a boolean.")
    if create_only and force:
        raise ValueError("Cannot combine 'createOnly' and 'force'.")

    root_real, target_real, normalized = _resolve_scoped_markdown_path(
        root_dir,
        rel_path,
        scope=scope,
        must_exist=False,
        follow_leaf_symlink=not create_only,
    )
    if not isinstance(content, str):
        raise ValueError("Parameter 'content' must be a string.")
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_READ_BYTES:
        raise ValueError("File content exceeds maximum size of 512 KiB.")
    if b"\x00" in encoded:
        raise ValueError("Content contains invalid NUL bytes.")

    parent_dir = os.path.dirname(target_real)
    if create_dirs and not os.path.exists(parent_dir):
        probe = parent_dir
        while probe and not os.path.exists(probe):
            probe = os.path.dirname(probe)
        if not probe or not _is_within_root(root_real, os.path.realpath(probe)):
            raise ValueError("Target parent directory resolves outside the project root.")
        os.makedirs(parent_dir, exist_ok=True)

    if not os.path.isdir(parent_dir) or not _is_within_root(root_real, os.path.realpath(parent_dir)):
        raise ValueError("Target parent directory does not exist inside the project root.")

    if create_only:
        created = _atomic_create_bytes(target_real, encoded, prefix=".mdsave-")
        if not created:
            return _build_exists_conflict(normalized, target_real)
        _INDEX.invalidate()
        st = os.stat(target_real)
        return {
            "path": normalized,
            "bytes": len(encoded),
            "saved": True,
            "conflict": False,
            "exists": False,
            "etag": _compute_etag(encoded),
            "mtimeNs": st.st_mtime_ns,
        }

    if not force and os.path.isfile(target_real):
        st = os.stat(target_real)
        if st.st_size > MAX_READ_BYTES:
            raise ValueError("Cannot overwrite files larger than 512 KiB without force=true.")
        if expected_etag:
            with open(target_real, "rb") as handle:
                disk_raw = handle.read(MAX_READ_BYTES + 1)
            if len(disk_raw) > MAX_READ_BYTES:
                raise ValueError("Cannot overwrite files larger than 512 KiB without force=true.")
            disk_etag = _compute_etag(disk_raw)
            if disk_etag != expected_etag:
                return {
                    "path": normalized,
                    "saved": False,
                    "conflict": True,
                    "diskEtag": disk_etag,
                    "diskMtimeNs": st.st_mtime_ns,
                    "diskBytes": st.st_size,
                }

    fd, tmp_path = tempfile.mkstemp(prefix=".mdsave-", dir=parent_dir)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_real)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise

    _INDEX.invalidate()
    st = os.stat(target_real)
    return {
        "path": normalized,
        "bytes": len(encoded),
        "saved": True,
        "conflict": False,
        "etag": _compute_etag(encoded),
        "mtimeNs": st.st_mtime_ns,
    }


def read_markdown_asset(root_dir: str, doc_path: str, asset_href: str, scope: str = "project") -> dict:
    root_real, doc_real, doc_norm = _resolve_scoped_markdown_path(root_dir, doc_path, scope=scope, must_exist=True)
    doc_ws, _ = _split_scoped_norm(doc_norm, scope)

    if not isinstance(asset_href, str) or not asset_href.strip():
        raise ValueError("Parameter 'assetHref' must be a non-empty string.")
    clean_href = asset_href.split("#", 1)[0].split("?", 1)[0].strip()
    if not clean_href or len(clean_href.encode("utf-8")) > MAX_PATH_ARG_BYTES:
        raise ValueError("Parameter 'assetHref' is invalid or too long.")
    if _has_control_chars(clean_href):
        raise ValueError("Parameter 'assetHref' contains invalid control characters.")
    if "\\" in clean_href or os.path.isabs(clean_href) or clean_href.startswith("/"):
        raise ValueError("Parameter 'assetHref' must be a relative POSIX path.")
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", clean_href):
        raise ValueError("External URLs are not permitted for local asset loading.")

    doc_dir = os.path.dirname(doc_real)
    candidate = os.path.normpath(os.path.join(doc_dir, *pathlib.PurePosixPath(clean_href).parts))
    target_real = os.path.realpath(candidate)

    if target_real == root_real or not _is_within_root(root_real, target_real):
        raise ValueError("Asset path resolves outside the project root.")
    if not os.path.isfile(target_real):
        raise ValueError(f"Asset file not found: {clean_href}")

    ext = os.path.splitext(target_real)[1].lower()
    mime_type = ASSET_MIME_TYPES.get(ext)
    if not mime_type:
        raise ValueError("Unsupported image format.")

    size = os.path.getsize(target_real)
    if size > MAX_READ_ASSET_BYTES:
        raise ValueError("Image asset exceeds maximum size of 4 MiB.")

    with open(target_real, "rb") as handle:
        raw = handle.read(MAX_READ_ASSET_BYTES + 1)
    if len(raw) > MAX_READ_ASSET_BYTES:
        raise ValueError("Image asset exceeds maximum size of 4 MiB.")

    normalized = pathlib.PurePosixPath(
        *pathlib.Path(os.path.relpath(target_real, root_real)).parts
    ).as_posix()
    if scope == "all" and doc_ws:
        normalized = f"{doc_ws}/{normalized}"

    return {
        "resolvedPath": normalized,
        "mimeType": mime_type,
        "bytes": len(raw),
        "encoding": "base64",
        "data": base64.b64encode(raw).decode("ascii"),
    }


def list_project_tags(root_dir: str, scope: str = "project") -> dict:
    entries = _refresh_scoped_entries(root_dir, scope=scope)
    return summarize_tags(entries)


def list_project_tasks(
    root_dir: str,
    status: str = "all",
    path_prefix: str = "",
    limit: int = 500,
    scope: str = "project",
) -> dict:
    if status not in ("all", "open", "done"):
        status = "all"
    if path_prefix is None:
        path_prefix = ""
    if not isinstance(path_prefix, str):
        raise ValueError("Parameter 'pathPrefix' must be a string.")
    entries = _refresh_scoped_entries(root_dir, scope=scope)
    return summarize_tasks(entries, status=status, path_prefix=path_prefix, limit=limit)


def toggle_markdown_task(
    root_dir: str,
    rel_path: str,
    line: int,
    checked: bool,
    expected_etag: str,
    scope: str = "project",
) -> dict:
    _, target_real, normalized = _resolve_scoped_markdown_path(root_dir, rel_path, scope=scope, must_exist=True)
    if isinstance(line, bool) or not isinstance(line, int) or line < 1:
        raise ValueError("Parameter 'line' must be a positive integer.")
    if not isinstance(expected_etag, str) or not expected_etag.strip():
        raise ValueError("Parameter 'expectedEtag' is required.")

    with open(target_real, "rb") as handle:
        raw = handle.read(MAX_READ_BYTES + 1)
    if len(raw) > MAX_READ_BYTES:
        raise ValueError("Cannot toggle tasks in files larger than 512 KiB.")
    if b"\x00" in raw:
        raise ValueError("File appears to be binary.")

    disk_etag = _compute_etag(raw)
    if disk_etag != expected_etag:
        return {
            "path": normalized,
            "line": line,
            "checked": bool(checked),
            "saved": False,
            "conflict": True,
            "diskEtag": disk_etag,
        }

    text = raw.decode("utf-8")
    lines = text.splitlines(keepends=True)
    if line > len(lines):
        raise ValueError(f"Line {line} is out of range.")

    raw_line = lines[line - 1]
    body, line_ending = _split_line_ending(raw_line)
    m = TASK_TOGGLE_RE.match(body)
    if not m:
        raise ValueError(f"Line {line} is not a Markdown task item.")

    mark = "x" if checked else " "
    lines[line - 1] = f"{m.group(1)}{mark}{m.group(3)}{line_ending}"
    updated = "".join(lines).encode("utf-8")

    parent_dir = os.path.dirname(target_real)
    fd, tmp_path = tempfile.mkstemp(prefix=".mdtask-", dir=parent_dir)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_real)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise

    _INDEX.invalidate()
    return {
        "path": normalized,
        "line": line,
        "checked": bool(checked),
        "etag": _compute_etag(updated),
        "saved": True,
        "conflict": False,
    }


def inspect_project_links(root_dir: str, scope: str = "project") -> dict:
    entries = _refresh_scoped_entries(root_dir, scope=scope)
    result = inspect_links(entries)
    result["graph"] = build_project_graph(entries)
    return result


def update_markdown_task_meta(
    root_dir: str,
    rel_path: str,
    line: int,
    expected_etag: str,
    priority: str | None = None,
    due: str | None = None,
    assignee: str | None = None,
    group: str | None = None,
    color: str | None = None,
    status: str | None = None,
    checked: bool | None = None,
    clean_text: str | None = None,
    scope: str = "project",
) -> dict:
    _, target_real, normalized = _resolve_scoped_markdown_path(root_dir, rel_path, scope=scope, must_exist=True)
    if isinstance(line, bool) or not isinstance(line, int) or line < 1:
        raise ValueError("Parameter 'line' must be a positive integer.")
    if not isinstance(expected_etag, str) or not expected_etag.strip():
        raise ValueError("Parameter 'expectedEtag' is required.")

    with open(target_real, "rb") as handle:
        raw = handle.read(MAX_READ_BYTES + 1)
    if len(raw) > MAX_READ_BYTES:
        raise ValueError("Cannot edit tasks in files larger than 512 KiB.")
    if b"\x00" in raw:
        raise ValueError("File appears to be binary.")

    disk_etag = _compute_etag(raw)
    if disk_etag != expected_etag:
        return {
            "path": normalized,
            "line": line,
            "saved": False,
            "conflict": True,
            "diskEtag": disk_etag,
        }

    text = raw.decode("utf-8")
    lines = text.splitlines(keepends=True)
    if line > len(lines):
        raise ValueError(f"Line {line} is out of range.")

    raw_line = lines[line - 1]
    body, line_ending = _split_line_ending(raw_line)
    m = re.match(r"^(\s*(?:[-*+]|\d{1,9}[.)])\s+\[)([ xX])(\]\s*)(.*)$", body)
    if not m:
        raise ValueError(f"Line {line} is not a Markdown task item.")

    orig_checked = m.group(2).lower() == "x"
    if status is not None:
        norm_status = str(status).strip().lower()
        if norm_status == "done":
            next_checked = True
        elif norm_status in ("todo", "doing", "review"):
            next_checked = False
        elif checked is not None:
            next_checked = bool(checked)
        else:
            next_checked = orig_checked
        eff_status: str | None = "" if next_checked else norm_status
    else:
        if checked is not None:
            next_checked = bool(checked)
            eff_status = "" if next_checked else None
        else:
            next_checked = orig_checked
            eff_status = "" if next_checked else None

    mark = "x" if next_checked else " "
    rewritten_text = format_task_metadata(
        m.group(4),
        priority=priority,
        due=due,
        assignee=assignee,
        group=group,
        color=color,
        status=eff_status,
        clean_text=clean_text,
    )
    lines[line - 1] = f"{m.group(1)}{mark}{m.group(3)}{rewritten_text}{line_ending}"
    updated = "".join(lines).encode("utf-8")
    if len(updated) > MAX_READ_BYTES:
        raise ValueError("Updated file content exceeds maximum size of 512 KiB.")
    if b"\x00" in updated:
        raise ValueError("Updated content contains invalid NUL bytes.")

    parent_dir = os.path.dirname(target_real)
    fd, tmp_path = tempfile.mkstemp(prefix=".mdtaskmeta-", dir=parent_dir)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_real)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise

    _INDEX.invalidate()
    parsed = parse_task_metadata(rewritten_text, checked=next_checked)
    return {
        "path": normalized,
        "line": line,
        "checked": next_checked,
        "status": parsed["status"],
        "text": rewritten_text,
        "cleanText": parsed["cleanText"],
        "priority": parsed["priority"],
        "due": parsed["due"],
        "assignee": parsed["assignee"],
        "group": parsed["group"],
        "color": parsed["color"],
        "etag": _compute_etag(updated),
        "saved": True,
        "conflict": False,
    }


def get_project_graph(root_dir: str, scope: str = "project") -> dict:
    entries = _refresh_scoped_entries(root_dir, scope=scope)
    return build_project_graph(entries)


def _atomic_write_bytes(target_real: str, data: bytes, prefix: str = ".mdwrite-") -> None:
    parent_dir = os.path.dirname(target_real)
    fd, tmp_path = tempfile.mkstemp(prefix=prefix, dir=parent_dir)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_real)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _split_scoped_norm(norm_path: str, scope: str) -> tuple[str, str]:
    if scope == "all" and "/" in norm_path:
        ws_name, inner_rel = norm_path.split("/", 1)
        return ws_name, inner_rel
    return "", norm_path


def _ensure_safe_parent_dir(root_real: str, parent_dir: str, label: str = "Target parent directory") -> str:
    probe = parent_dir
    while probe and not os.path.exists(probe):
        if os.path.islink(probe):
            raise ValueError(f"{label} resolves outside the project root.")
        parent_probe = os.path.dirname(probe)
        if parent_probe == probe:
            break
        probe = parent_probe
    if not probe or os.path.islink(probe) or not _is_within_root(root_real, os.path.realpath(probe)):
        raise ValueError(f"{label} resolves outside the project root.")
    os.makedirs(parent_dir, exist_ok=True)
    parent_real = os.path.realpath(parent_dir)
    if not os.path.isdir(parent_real) or not _is_within_root(root_real, parent_real):
        raise ValueError(f"{label} resolves outside the project root.")
    return parent_real


def _rewrite_links_outside_code(text: str, wiki_replacer, md_replacer) -> str:
    """Apply wikilink and relative Markdown link replacers while skipping fenced code blocks and inline code."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    fence_char = ""
    fence_len = 0

    for line in lines:
        fence_match = FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not fence_char:
                fence_char = marker[0]
                fence_len = len(marker)
                out.append(line)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                fence_char = ""
                fence_len = 0
                out.append(line)
                continue
        if fence_char:
            out.append(line)
            continue

        # Split around inline code spans so code spans are preserved verbatim
        parts: list[str] = []
        last_end = 0
        for code_m in INLINE_CODE_RE.finditer(line):
            seg = line[last_end : code_m.start()]
            if seg:
                seg = WIKILINK_RE.sub(wiki_replacer, seg)
                seg = MD_LINK_REPLACE_RE.sub(md_replacer, seg)
                parts.append(seg)
            parts.append(code_m.group(0))
            last_end = code_m.end()
        tail = line[last_end:]
        if tail:
            tail = WIKILINK_RE.sub(wiki_replacer, tail)
            tail = MD_LINK_REPLACE_RE.sub(md_replacer, tail)
            parts.append(tail)
        out.append("".join(parts))

    return "".join(out)


def _is_entry_case_sensitive(parent_dir: str, entry_name: str) -> bool:
    """Return True if entry_name inside parent_dir is resolved with case-sensitive semantics."""
    alt_name = entry_name.swapcase()
    if alt_name == entry_name:
        return True
    orig_path = os.path.join(parent_dir, entry_name)
    alt_path = os.path.join(parent_dir, alt_name)
    try:
        orig_st = os.lstat(orig_path)
        alt_st = os.lstat(alt_path)
    except OSError:
        return True
    if (orig_st.st_dev, orig_st.st_ino) != (alt_st.st_dev, alt_st.st_ino):
        return True
    try:
        entries = os.listdir(parent_dir)
    except OSError:
        return False
    return entry_name in entries and alt_name in entries


def _build_path_case_profile(root_real: str, rel_posix: str) -> tuple[tuple[str, bool], ...]:
    """Capture per-segment case sensitivity along rel_posix while the original path exists."""
    parts = pathlib.PurePosixPath(rel_posix).parts
    profile: list[tuple[str, bool]] = []
    cur_dir = root_real
    for part in parts:
        profile.append((part, _is_entry_case_sensitive(cur_dir, part)))
        cur_dir = os.path.join(cur_dir, part)
    return tuple(profile)


def _segment_matches(candidate: str, target: str, case_sensitive: bool) -> bool:
    return candidate == target if case_sensitive else candidate.lower() == target.lower()


def _rel_path_matches(candidate_rel: str, target_profile: tuple[tuple[str, bool], ...]) -> bool:
    cand_parts = pathlib.PurePosixPath(candidate_rel).parts
    if len(cand_parts) != len(target_profile):
        return False
    return all(
        _segment_matches(cand_part, target_part, is_cs)
        for cand_part, (target_part, is_cs) in zip(cand_parts, target_profile)
    )


def rename_markdown_file(
    root_dir: str,
    old_path: str,
    new_path: str,
    update_links: bool = True,
    scope: str = "project",
) -> dict:
    old_root_real, old_real, old_norm = _resolve_scoped_markdown_path(
        root_dir, old_path, scope=scope, must_exist=True, reject_symlink=True
    )
    new_root_real, new_real, new_norm = _resolve_scoped_markdown_path(
        root_dir, new_path, scope=scope, must_exist=False, reject_symlink=True
    )

    if old_norm == new_norm:
        return {"oldPath": old_norm, "newPath": new_norm, "updatedFiles": [], "updatedCount": 0}
    if os.path.lexists(new_real):
        raise ValueError(f"Destination already exists: {new_norm}")

    old_ws, old_rel = _split_scoped_norm(old_norm, scope)
    old_rel_case_profile: tuple[tuple[str, bool], ...] = ()
    old_rel_no_ext_profile: tuple[tuple[str, bool], ...] = ()
    scan_workspaces: list[tuple[str, str]] = []
    pre_files: list[tuple[str, str, str, str]] = []
    if update_links:
        old_rel_case_profile = _build_path_case_profile(old_root_real, old_rel)
        if old_rel_case_profile:
            leaf_name, leaf_cs = old_rel_case_profile[-1]
            old_rel_no_ext_profile = old_rel_case_profile[:-1] + ((_strip_ext(leaf_name), leaf_cs),)
        if scope == "all":
            scan_workspaces = list(discover_workspaces(root_dir).items())
        else:
            scan_workspaces = [(old_ws, old_root_real)]
        seen_pre_keys: set[str] = set()
        for ws_name, ws_root in scan_workspaces:
            for rel_path, _full in _iter_markdown_files(ws_root):
                key = f"{ws_name}/{rel_path}" if scope == "all" else rel_path
                if key not in seen_pre_keys:
                    seen_pre_keys.add(key)
                    pre_files.append((key, ws_name, ws_root, rel_path))
        if old_norm not in seen_pre_keys:
            pre_files.append((old_norm, old_ws, old_root_real, old_rel))

    new_parent = os.path.dirname(new_real)
    _ensure_safe_parent_dir(new_root_real, new_parent, label="Destination parent directory")
    try:
        os.replace(old_real, new_real)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        if os.path.getsize(old_real) > MAX_READ_ASSET_BYTES:
            raise ValueError("Cannot move files larger than 4 MiB across filesystems.") from exc
        with open(old_real, "rb") as handle:
            moved_bytes = handle.read(MAX_READ_ASSET_BYTES + 1)
        if len(moved_bytes) > MAX_READ_ASSET_BYTES:
            raise ValueError("Cannot move files larger than 4 MiB across filesystems.") from exc
        _atomic_write_bytes(new_real, moved_bytes, prefix=".mdmove-")
        try:
            os.unlink(old_real)
        except OSError:
            try:
                os.unlink(new_real)
            except OSError:
                pass
            raise

    updated_files = []
    if update_links:
        new_ws, new_rel = _split_scoped_norm(new_norm, scope)
        new_rel_no_ext = _strip_ext(new_rel)
        new_stem = pathlib.PurePosixPath(new_rel_no_ext).name
        new_norm_no_ext = _strip_ext(new_norm)

        # Build pre-rename lookup tables matching the link-opening resolution order:
        # 1) explicit ./ or ../ relative path
        # 2) exact workspace-qualified / workspace-root path (with or without extension)
        # 3) basename / stem fallback only when exact path has no match and target has no '/'
        by_key_lower: dict[str, list[tuple[str, str, str, str]]] = {}
        by_key_no_ext_lower: dict[str, list[tuple[str, str, str, str]]] = {}
        by_base_lower: dict[str, list[tuple[str, str, str, str]]] = {}
        by_stem_lower: dict[str, list[tuple[str, str, str, str]]] = {}
        for entry in pre_files:
            e_key, _e_ws, _e_root, e_rel = entry
            e_key_no_ext = _strip_ext(e_key)
            e_base = pathlib.PurePosixPath(e_rel).name
            e_stem = _strip_ext(e_base)
            by_key_lower.setdefault(e_key.lower(), []).append(entry)
            by_key_no_ext_lower.setdefault(e_key_no_ext.lower(), []).append(entry)
            by_base_lower.setdefault(e_base.lower(), []).append(entry)
            by_stem_lower.setdefault(e_stem.lower(), []).append(entry)

        profile_cache: dict[str, tuple[tuple[tuple[str, bool], ...], tuple[tuple[str, bool], ...]]] = {
            old_norm: (old_rel_case_profile, old_rel_no_ext_profile)
        }

        def _get_profiles(entry: tuple[str, str, str, str]):
            e_key, _e_ws, e_root, e_rel = entry
            cached = profile_cache.get(e_key)
            if cached is not None:
                return cached
            rel_prof = _build_path_case_profile(e_root, e_rel)
            if rel_prof:
                leaf_name, leaf_cs = rel_prof[-1]
                no_ext_prof = rel_prof[:-1] + ((_strip_ext(leaf_name), leaf_cs),)
            else:
                no_ext_prof = ()
            pair = (rel_prof, no_ext_prof)
            profile_cache[e_key] = pair
            return pair

        def _entry_matches_rel(entry: tuple[str, str, str, str], cand_rel: str, has_ext: bool) -> bool:
            rel_prof, no_ext_prof = _get_profiles(entry)
            prof = rel_prof if has_ext else no_ext_prof
            return bool(prof) and _rel_path_matches(cand_rel, prof)

        def _entry_matches_leaf(entry: tuple[str, str, str, str], cand_leaf: str, has_ext: bool) -> bool:
            rel_prof, no_ext_prof = _get_profiles(entry)
            prof = rel_prof if has_ext else no_ext_prof
            if not prof:
                return False
            leaf_name, leaf_cs = prof[-1]
            return _segment_matches(cand_leaf, leaf_name, leaf_cs)

        def _match_exact_key(cand: str, has_ext: bool, ws_filter: Optional[str] = None) -> list[str]:
            bucket = (by_key_lower if has_ext else by_key_no_ext_lower).get(cand.lower(), [])
            matched: list[str] = []
            for entry in bucket:
                c_key, c_ws, _c_root, _c_rel = entry
                if ws_filter is not None and c_ws != ws_filter:
                    continue
                if scope == "all":
                    if "/" not in cand:
                        continue
                    cand_ws, cand_inner = cand.split("/", 1)
                    if cand_ws != c_ws:
                        continue
                    if _entry_matches_rel(entry, cand_inner, has_ext):
                        matched.append(c_key)
                else:
                    if _entry_matches_rel(entry, cand, has_ext):
                        matched.append(c_key)
            return matched

        def _resolve_pre_wiki(raw_target: str, ws_name: str, src_dir: str) -> tuple[list[str], bool]:
            has_ext = _strip_ext(raw_target) != raw_target
            if raw_target.startswith("./") or raw_target.startswith("../"):
                rel_resolved = (
                    posixpath.normpath(posixpath.join(src_dir, raw_target))
                    if src_dir not in ("", ".")
                    else posixpath.normpath(raw_target)
                )
                if rel_resolved and rel_resolved != "." and not rel_resolved.startswith(".."):
                    cand = f"{ws_name}/{rel_resolved}" if scope == "all" else rel_resolved
                    hits = _match_exact_key(cand, has_ext, ws_filter=ws_name if scope == "all" else None)
                    if hits:
                        return hits, False
                if raw_target.startswith("./"):
                    stripped = _strip_leading_dot_slash(raw_target)
                    if stripped:
                        if scope == "all" and "/" in stripped:
                            hits = _match_exact_key(stripped, has_ext)
                            if hits:
                                return hits, True
                        cand = f"{ws_name}/{stripped}" if scope == "all" else stripped
                        hits = _match_exact_key(cand, has_ext, ws_filter=ws_name if scope == "all" else None)
                        if hits:
                            return hits, False
                return [], False

            clean_target = raw_target.lstrip("/")
            if not clean_target:
                return [], False

            if scope == "all":
                if "/" in clean_target:
                    hits = _match_exact_key(clean_target, has_ext)
                    if hits:
                        return hits, True
                hits = _match_exact_key(f"{ws_name}/{clean_target}", has_ext, ws_filter=ws_name)
                if hits:
                    return hits, False
            else:
                hits = _match_exact_key(clean_target, has_ext)
                if hits:
                    return hits, False

            if "/" not in clean_target:
                bucket = (by_base_lower if has_ext else by_stem_lower).get(clean_target.lower(), [])
                hits = [entry[0] for entry in bucket if _entry_matches_leaf(entry, clean_target, has_ext)]
                if hits:
                    return hits, False
            return [], False

        new_stem_low = new_stem.lower()
        new_stem_has_conflict = False
        if "/" in new_rel_no_ext:
            for entry in by_stem_lower.get(new_stem_low, []):
                if entry[0] != old_norm:
                    new_stem_has_conflict = True
                    break
            if not new_stem_has_conflict:
                root_key_low = f"{new_ws.lower()}/{new_stem_low}" if scope == "all" else new_stem_low
                for entry in by_key_no_ext_lower.get(root_key_low, []):
                    if entry[0] != old_norm:
                        new_stem_has_conflict = True
                        break

        same_workspace = scope != "all" or old_ws == new_ws

        for ws_name, ws_root in scan_workspaces:
            for rel_path, full_file in _iter_markdown_files(ws_root):
                if os.path.islink(full_file):
                    continue
                try:
                    if os.path.getsize(full_file) > MAX_READ_BYTES:
                        continue
                    with open(full_file, "rb") as handle:
                        raw = handle.read()
                    if b"\x00" in raw:
                        continue
                    text = raw.decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    continue

                changed = False
                src_dir = pathlib.PurePosixPath(rel_path).parent.as_posix()

                def _replace_wiki(match):
                    nonlocal changed
                    inner = match.group(1)
                    target_and_heading, *alias_rest = inner.split("|", 1)
                    target_part, *heading_rest = target_and_heading.split("#", 1)
                    raw_target = target_part.strip().replace("\\", "/")
                    if not raw_target:
                        return match.group(0)

                    resolved_keys, via_norm = _resolve_pre_wiki(raw_target, ws_name, src_dir)
                    if resolved_keys != [old_norm]:
                        return match.group(0)

                    clean_target = (
                        _strip_leading_dot_slash(raw_target)
                        if raw_target.startswith("./")
                        else raw_target.lstrip("/")
                    )
                    had_path = "/" in clean_target or raw_target.startswith("./") or raw_target.startswith("../")

                    if same_workspace:
                        if via_norm:
                            replacement_target = new_norm_no_ext
                        elif scope != "all" or ws_name == old_ws:
                            replacement_target = new_rel_no_ext if (had_path or new_stem_has_conflict) else new_stem
                        else:
                            replacement_target = new_norm_no_ext if new_stem_has_conflict else new_stem
                    else:
                        if ws_name == new_ws:
                            replacement_target = (
                                new_rel_no_ext if (had_path or via_norm or new_stem_has_conflict) else new_stem
                            )
                        else:
                            replacement_target = new_norm_no_ext

                    rebuilt = replacement_target
                    if heading_rest:
                        rebuilt += "#" + heading_rest[0]
                    if alias_rest:
                        rebuilt += "|" + alias_rest[0]
                    if rebuilt != inner:
                        changed = True
                    return f"[[{rebuilt}]]"

                def _replace_md_link(match):
                    nonlocal changed
                    prefix, raw_href, suffix = match.group(1), match.group(2), match.group(3)
                    if prefix.startswith("!") or not same_workspace or (scope == "all" and ws_name != old_ws):
                        return match.group(0)
                    href_part, sep_q, query_part = raw_href.partition("?")
                    href_clean, sep_h, hash_part = href_part.partition("#")
                    href_posix = href_clean.strip().replace("\\", "/")
                    if not href_posix or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", href_posix) or href_posix.startswith("/"):
                        return match.group(0)
                    resolved = (
                        posixpath.normpath(posixpath.join(src_dir, href_posix))
                        if src_dir not in ("", ".")
                        else posixpath.normpath(href_posix)
                    )
                    if not _rel_path_matches(resolved, old_rel_case_profile):
                        return match.group(0)
                    new_href = posixpath.relpath(new_rel, src_dir if src_dir not in ("", ".") else ".")
                    if href_posix.startswith("./") and not new_href.startswith((".", "/")):
                        new_href = "./" + new_href
                    rebuilt = new_href + (sep_h + hash_part if sep_h else "") + (sep_q + query_part if sep_q else "")
                    changed = True
                    return f"{prefix}{rebuilt}{suffix}"

                new_text = _rewrite_links_outside_code(text, _replace_wiki, _replace_md_link)
                if changed:
                    _atomic_write_bytes(full_file, new_text.encode("utf-8"), prefix=".mdlink-")
                    updated_files.append(f"{ws_name}/{rel_path}" if scope == "all" else rel_path)

    _INDEX.invalidate()
    return {
        "oldPath": old_norm,
        "newPath": new_norm,
        "updatedFiles": updated_files,
        "updatedCount": len(updated_files),
    }


def save_markdown_asset(
    root_dir: str,
    doc_path: str,
    filename: str,
    data_b64: str,
    scope: str = "project",
) -> dict:
    root_real, doc_real, doc_norm = _resolve_scoped_markdown_path(root_dir, doc_path, scope=scope, must_exist=True)
    doc_ws, _ = _split_scoped_norm(doc_norm, scope)
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError("Parameter 'filename' must be a non-empty string.")
    if not isinstance(data_b64, str) or not data_b64.strip():
        raise ValueError("Parameter 'data' must be base64-encoded image content.")

    base_name = os.path.basename(filename.strip().replace("\\", "/"))
    ext = os.path.splitext(base_name)[1].lower()
    if ext not in ASSET_MIME_TYPES:
        raise ValueError("Unsupported image format.")
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.splitext(base_name)[0]).strip("-") or "image"

    max_b64_chars = ((MAX_UPLOAD_ASSET_BYTES + 2) // 3) * 4 + 4
    if len(data_b64) > max_b64_chars * 2:
        raise ValueError("Image asset size must be between 1 byte and 512 KiB.")
    compact_b64 = "".join(data_b64.split())
    if not compact_b64 or len(compact_b64) > max_b64_chars:
        raise ValueError("Image asset size must be between 1 byte and 512 KiB.")

    try:
        raw = base64.b64decode(compact_b64.encode("ascii"), validate=True)
    except Exception as exc:
        raise ValueError("Invalid base64 image data.") from exc
    if not raw or len(raw) > MAX_UPLOAD_ASSET_BYTES:
        raise ValueError("Image asset size must be between 1 byte and 512 KiB.")

    doc_dir = os.path.dirname(doc_real)
    if not _is_within_root(root_real, os.path.realpath(doc_dir)):
        raise ValueError("Document directory resolves outside the project root.")

    assets_candidate = os.path.join(doc_dir, "assets")
    if os.path.islink(assets_candidate):
        raise ValueError("Assets directory resolves outside the project root.")
    assets_dir = os.path.realpath(assets_candidate)
    if not _is_within_root(root_real, assets_dir):
        raise ValueError("Assets directory resolves outside the project root.")
    if os.path.exists(assets_candidate) and not os.path.isdir(assets_dir):
        raise ValueError("Assets path is not a directory.")
    os.makedirs(assets_dir, exist_ok=True)
    if os.path.islink(assets_candidate) or not _is_within_root(root_real, os.path.realpath(assets_dir)):
        raise ValueError("Assets directory resolves outside the project root.")

    stamp = int(os.stat(doc_real).st_mtime_ns // 1_000_000) % 1_000_000_000
    final_name = f"{stamp}-{safe_stem}{ext}"
    target_real = os.path.join(assets_dir, final_name)
    counter = 1
    while os.path.lexists(target_real):
        final_name = f"{stamp}-{safe_stem}-{counter}{ext}"
        target_real = os.path.join(assets_dir, final_name)
        counter += 1

    _atomic_write_bytes(target_real, raw, prefix=".mdasset-")
    resolved_rel = pathlib.PurePosixPath(*pathlib.Path(os.path.relpath(target_real, root_real)).parts).as_posix()
    if scope == "all" and doc_ws:
        resolved_rel = f"{doc_ws}/{resolved_rel}"
    return {
        "assetHref": f"assets/{final_name}",
        "resolvedPath": resolved_rel,
        "bytes": len(raw),
    }


def save_exported_file(
    root_dir: str,
    rel_path: str,
    content: str,
    scope: str = "project",
) -> dict:
    root_real, target_real, normalized = _resolve_scoped_markdown_path(
        root_dir,
        rel_path,
        scope=scope,
        must_exist=False,
        allowed_exts=EXPORT_EXTENSIONS,
        reject_symlink=True,
    )
    _, local_rel = _split_scoped_norm(normalized, scope)
    local_parts = pathlib.PurePosixPath(local_rel).parts
    if len(local_parts) < 2 or local_parts[0] != "exports":
        raise ValueError("Exported files must be written under the 'exports/' directory.")
    if not isinstance(content, str) or not content:
        raise ValueError("Parameter 'content' must be a non-empty string.")
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_READ_BYTES:
        raise ValueError("Exported file content exceeds maximum size of 512 KiB.")
    if b"\x00" in encoded:
        raise ValueError("Content contains invalid NUL bytes.")

    parent_dir = os.path.dirname(target_real)
    _ensure_safe_parent_dir(root_real, parent_dir, label="Target parent directory")
    _atomic_write_bytes(target_real, encoded, prefix=".mdexport-")
    return {
        "path": normalized,
        "bytes": len(encoded),
        "saved": True,
    }


def replace_in_markdown_files(
    root_dir: str,
    query: str,
    replacement: str,
    paths: list[str] | None = None,
    case_sensitive: bool = False,
    whole_word: bool = False,
    regex: bool = False,
    expected_etags: dict[str, str] | None = None,
    scope: str = "project",
    path_prefix: str = "",
    tags: list[str] | None = None,
) -> dict:
    if not isinstance(query, str) or not query:
        raise ValueError("Parameter 'query' must be a non-empty string.")
    if len(query) > 240:
        raise ValueError("Parameter 'query' is too long (max 240 characters).")
    if not isinstance(replacement, str):
        raise ValueError("Parameter 'replacement' must be a string.")
    if "\x00" in replacement:
        raise ValueError("Parameter 'replacement' contains invalid NUL bytes.")
    if paths is not None and not isinstance(paths, list):
        raise ValueError("Parameter 'paths' must be a list of relative paths.")
    if path_prefix is not None and not isinstance(path_prefix, str):
        raise ValueError("Parameter 'pathPrefix' must be a string.")
    if tags is not None and not isinstance(tags, list):
        raise ValueError("Parameter 'tags' must be a list of tag strings.")
    if expected_etags is not None and not isinstance(expected_etags, dict):
        raise ValueError("Parameter 'expectedEtags' must be an object mapping paths to ETag strings.")

    pattern = compile_search_pattern(query, bool(case_sensitive), bool(whole_word), bool(regex))

    norm_prefix = _strip_leading_dot_slash((path_prefix or "").strip())
    norm_prefix_low = norm_prefix.lower()
    clean_tags = [t for t in (tags or []) if isinstance(t, str) and t.strip()]

    target_paths: list[str] = []
    if paths is not None:
        candidate_paths = [p for p in paths if isinstance(p, str) and p.strip()]
        if not candidate_paths:
            return {"replacedFiles": [], "totalReplacements": 0, "conflicts": []}
        if norm_prefix or clean_tags:
            entries = _refresh_scoped_entries(root_dir, scope=scope)
            allowed_keys = set(filter_entries_by_scope(entries, path_prefix=norm_prefix, tags=clean_tags).keys())
            for rel_path in candidate_paths:
                try:
                    _, _, normalized = _resolve_scoped_markdown_path(root_dir, rel_path, scope=scope, must_exist=True)
                except ValueError:
                    continue
                if norm_prefix_low and not normalized.lower().startswith(norm_prefix_low):
                    continue
                if normalized in allowed_keys:
                    target_paths.append(normalized)
            if not target_paths:
                return {"replacedFiles": [], "totalReplacements": 0, "conflicts": []}
        else:
            target_paths = candidate_paths
    elif norm_prefix or clean_tags:
        entries = _refresh_scoped_entries(root_dir, scope=scope)
        filtered = filter_entries_by_scope(entries, path_prefix=norm_prefix, tags=clean_tags)
        target_paths = sorted(filtered.keys())
        if not target_paths:
            return {"replacedFiles": [], "totalReplacements": 0, "conflicts": []}
    else:
        entries = _refresh_scoped_entries(root_dir, scope=scope)
        target_paths = sorted(entries.keys())

    etags_map = expected_etags if isinstance(expected_etags, dict) else {}
    etags_by_real: dict[str, str] = {}
    for k, v in etags_map.items():
        if not isinstance(k, str) or not isinstance(v, str) or not v:
            continue
        try:
            _, k_real, _ = _resolve_scoped_markdown_path(root_dir, k, scope=scope, must_exist=True)
            etags_by_real[k_real] = v
        except ValueError:
            continue

    replaced_files = []
    conflicts = []
    total_replacements = 0
    seen_real: set[str] = set()

    for rel_path in target_paths:
        try:
            _, target_real, normalized = _resolve_scoped_markdown_path(root_dir, rel_path, scope=scope, must_exist=True)
            if norm_prefix_low and not normalized.lower().startswith(norm_prefix_low):
                continue
            if target_real in seen_real:
                continue
            seen_real.add(target_real)
            with open(target_real, "rb") as handle:
                raw = handle.read(MAX_READ_BYTES + 1)
            if len(raw) > MAX_READ_BYTES or b"\x00" in raw:
                continue
            disk_etag = _compute_etag(raw)
            expected = etags_map.get(normalized) or etags_map.get(rel_path) or etags_by_real.get(target_real)
            if expected and expected != disk_etag:
                conflicts.append({"path": normalized, "diskEtag": disk_etag})
                continue
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError, ValueError):
            continue

        try:
            if regex:
                new_text, count = pattern.subn(replacement, text)
            else:
                new_text, count = pattern.subn(lambda _m: replacement, text)
        except (re.error, IndexError) as exc:
            raise ValueError(f"Invalid replacement pattern: {exc}") from exc

        if count > 0 and new_text != text:
            encoded = new_text.encode("utf-8")
            if len(encoded) > MAX_READ_BYTES or b"\x00" in encoded:
                continue
            _atomic_write_bytes(target_real, encoded, prefix=".mdrepl-")
            replaced_files.append({"path": normalized, "count": count, "etag": _compute_etag(encoded)})
            total_replacements += count

    if replaced_files:
        _INDEX.invalidate()
    return {
        "replacedFiles": replaced_files,
        "totalReplacements": total_replacements,
        "conflicts": conflicts,
    }


def _tool_error(message: str) -> dict:
    return {
        "content": [{"type": "text", "text": message}],
        "isError": True,
    }


def _format_office_text(result: dict) -> str:
    lines = [f"Path: {result.get('path', '')}"]
    if result.get("docType"):
        lines.append(f"Type: {result['docType']}")
    if result.get("format"):
        lines.append(f"Format: {result['format']}")
    if result.get("title"):
        lines.append(f"Title: {result['title']}")
    if result.get("pageCount") is not None:
        lines.append(f"Pages: {result['pageCount']}")
    if result.get("bytes") is not None:
        lines.append(f"Bytes: {result['bytes']}")
    md = str(result.get("markdown") or "").strip()
    if md:
        lines.append("")
        lines.append(md)
    return "\n".join(lines)


def handle_request(message: dict, root_dir: str | None) -> dict | None:
    if not isinstance(message, dict):
        return None
    method = message.get("method")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return _tool_error("Tool arguments must be a JSON object.")
        if not root_dir or not os.path.isdir(root_dir):
            return _tool_error("Project root directory is missing or invalid.")

        try:
            scope = "all" if args.get("scope") == "all" else "project"
            if name == "list_markdown_files":
                result = list_markdown_files(
                    root_dir,
                    scope=scope,
                    include_docs=bool(args.get("includeDocs", False)),
                )
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "read_office_document":
                result = read_office_document(root_dir, args.get("path", ""), scope=scope)
                return {
                    "content": [{"type": "text", "text": _format_office_text(result)}],
                    "structuredContent": result,
                }
            if name == "read_markdown_file":
                result = read_markdown_file(root_dir, args.get("path", ""), scope=scope)
                return {
                    "content": [{"type": "text", "text": result["content"]}],
                    "structuredContent": result,
                }
            if name == "search_markdown_files":
                result = search_markdown_files(
                    root_dir,
                    args.get("query", ""),
                    args.get("limit", 80),
                    tags=args.get("tags"),
                    case_sensitive=bool(args.get("caseSensitive", False)),
                    whole_word=bool(args.get("wholeWord", False)),
                    regex=bool(args.get("regex", False)),
                    path_prefix=args.get("pathPrefix", ""),
                    sort_by=args.get("sortBy", "relevance"),
                    include_context=bool(args.get("includeContext", False)),
                    scope=scope,
                )
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "get_backlinks":
                result = get_backlinks(root_dir, args.get("path", ""), scope=scope)
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "save_markdown_file":
                if "content" not in args:
                    raise ValueError("Parameter 'content' is required.")
                create_only_arg = args.get("createOnly", False)
                if not isinstance(create_only_arg, bool):
                    raise ValueError("Parameter 'createOnly' must be a boolean.")
                result = save_markdown_file(
                    root_dir,
                    args.get("path", ""),
                    args.get("content"),
                    expected_etag=args.get("expectedEtag"),
                    force=bool(args.get("force", False)),
                    create_dirs=bool(args.get("createDirs", False)),
                    scope=scope,
                    create_only=create_only_arg,
                )
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "read_markdown_asset":
                result = read_markdown_asset(
                    root_dir, args.get("docPath", ""), args.get("assetHref", ""), scope=scope
                )
                asset_meta = {k: v for k, v in result.items() if k != "data"}
                return {
                    "content": [{"type": "text", "text": json.dumps(asset_meta, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "list_project_tags":
                result = list_project_tags(root_dir, scope=scope)
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "list_project_tasks":
                result = list_project_tasks(
                    root_dir,
                    status=args.get("status", "all"),
                    path_prefix=args.get("pathPrefix", ""),
                    limit=args.get("limit", 500),
                    scope=scope,
                )
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "toggle_markdown_task":
                if "checked" not in args or not isinstance(args.get("checked"), bool):
                    raise ValueError("Parameter 'checked' is required and must be a boolean.")
                result = toggle_markdown_task(
                    root_dir,
                    args.get("path", ""),
                    args.get("line"),
                    args["checked"],
                    args.get("expectedEtag", ""),
                    scope=scope,
                )
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "inspect_project_links":
                result = inspect_project_links(root_dir, scope=scope)
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "update_markdown_task_meta":
                result = update_markdown_task_meta(
                    root_dir,
                    args.get("path", ""),
                    args.get("line"),
                    args.get("expectedEtag", ""),
                    priority=args.get("priority") if "priority" in args else None,
                    due=args.get("due") if "due" in args else None,
                    assignee=args.get("assignee") if "assignee" in args else None,
                    group=args.get("group") if "group" in args else None,
                    color=args.get("color") if "color" in args else None,
                    status=args.get("status") if "status" in args else None,
                    checked=args.get("checked") if "checked" in args else None,
                    clean_text=args.get("cleanText") if "cleanText" in args else None,
                    scope=scope,
                )
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "get_project_graph":
                result = get_project_graph(root_dir, scope=scope)
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "rename_markdown_file":
                result = rename_markdown_file(
                    root_dir,
                    args.get("oldPath", ""),
                    args.get("newPath", ""),
                    update_links=bool(args.get("updateLinks", True)),
                    scope=scope,
                )
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "save_markdown_asset":
                result = save_markdown_asset(
                    root_dir,
                    args.get("docPath", ""),
                    args.get("filename", ""),
                    args.get("data", ""),
                    scope=scope,
                )
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "save_exported_file":
                result = save_exported_file(
                    root_dir,
                    args.get("path", ""),
                    args.get("content", ""),
                    scope=scope,
                )
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
            if name == "replace_in_markdown_files":
                if "replacement" not in args or not isinstance(args.get("replacement"), str):
                    raise ValueError("Parameter 'replacement' is required and must be a string.")
                result = replace_in_markdown_files(
                    root_dir,
                    args.get("query", ""),
                    args["replacement"],
                    paths=args.get("paths"),
                    case_sensitive=bool(args.get("caseSensitive", False)),
                    whole_word=bool(args.get("wholeWord", False)),
                    regex=bool(args.get("regex", False)),
                    expected_etags=args.get("expectedEtags"),
                    scope=scope,
                    path_prefix=args.get("pathPrefix", ""),
                    tags=args.get("tags"),
                )
                return {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "structuredContent": result,
                }
        except (OSError, ValueError, re.error, IndexError, RuntimeError, zlib.error, KeyError, TypeError, csv.Error, lzma.LZMAError) as exc:
            return _tool_error(str(exc))

        return _tool_error(f"Unknown tool: {name}")

    return None


def _write_json_line(payload: dict) -> None:
    try:
        encoded = json.dumps(payload, ensure_ascii=False)
        # Ensure the serialized text can be encoded as UTF-8 (rejects lone UTF-16 surrogates)
        encoded.encode("utf-8")
    except UnicodeEncodeError:
        encoded = json.dumps(payload, ensure_ascii=True)
    sys.stdout.write(encoded + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or not args[0].strip():
        sys.stderr.write("error: project root directory argument is required\n")
        return 1
    root_dir = os.path.realpath(args[0])
    if not os.path.isdir(root_dir):
        sys.stderr.write(f"error: project root is not a directory: {args[0]}\n")
        return 1

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            _write_json_line({
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "parse error"},
            })
            continue

        if not isinstance(request, dict) or "id" not in request:
            continue

        try:
            result = handle_request(request, root_dir)
        except Exception as exc:
            reply = {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {"code": -32603, "message": f"internal error: {exc}"},
            }
            _write_json_line(reply)
            continue

        reply = {"jsonrpc": "2.0", "id": request["id"]}
        if result is None:
            reply["error"] = {"code": -32601, "message": "method not found"}
        else:
            reply["result"] = result
        _write_json_line(reply)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
