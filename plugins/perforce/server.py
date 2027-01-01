import io
import ipaddress
import json
import marshal
import ntpath
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field


server = FastMCP("Perforce", log_level="WARNING")
project: Path
ChangeNumber = Annotated[int, Field(gt=0, le=2_147_483_647)]
ResultLimit = Annotated[int, Field(ge=1, le=100)]
MAX_DIFF_CHARS = 48_000
DIFF_SETTINGS = ("P4DIFF", "P4DIFFUNICODE", "DIFF", "SHELL")
DEFAULT_P4PORT = "perforce:1666"
NETWORK_PORT = re.compile(
    r"(?:(?P<protocol>(?:tcp|ssl)(?:4|6|46|64)?):)?"
    r"(?:(?P<host>\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+):)?"
    r"(?P<port>[0-9]{1,5})"
)
HOST_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")


def project_directory(argv: list[str]) -> Path:
    hint = "Perforce requires an existing absolute project directory without links or reparse points."
    if len(argv) != 2 or not argv[1] or argv[1] == "${PROJECT_DIR}":
        raise SystemExit(hint)
    directory = Path(argv[1])
    if not directory.is_absolute() or ".." in directory.parts:
        raise SystemExit(hint)
    try:
        for component in (directory, *directory.parents):
            metadata = component.lstat()
            reparse = getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            if not stat.S_ISDIR(metadata.st_mode) or reparse:
                raise SystemExit(hint)
        return directory.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise SystemExit(hint) from None


def p4_executable() -> Path:
    # An explicit executable path avoids Windows' implicit working-directory search.
    cwd = Path.cwd().resolve()
    restricted = (project, Path(__file__).resolve().parent)
    for entry in os.get_exec_path():
        directory = Path(entry.strip('"'))
        if not directory.is_absolute():
            continue
        try:
            lexical = Path(os.path.abspath(directory))
            directory = directory.resolve(strict=True)
            if directory == cwd or any(
                path.is_relative_to(root) for path in (lexical, directory) for root in restricted
            ):
                continue
            candidate = (directory / "p4.exe").resolve(strict=True)
            if candidate.is_file() and candidate.parent != cwd and not any(
                candidate.is_relative_to(root) for root in restricted
            ):
                return candidate
        except (OSError, RuntimeError, ValueError):
            continue
    raise ToolError("Perforce CLI (p4.exe) was not found in an absolute PATH directory.")


def p4_process(
    *args: str, port: str = DEFAULT_P4PORT, data: bytes = b"", timeout: int = 35
) -> subprocess.CompletedProcess:
    executable = p4_executable()
    env = os.environ.copy()
    env.pop("DIFF", None)
    env.pop("SHELL", None)
    try:
        return subprocess.run(
            [str(executable), "--aliases=off", "-L", "en", "-d", str(project), "-p", port, *args],
            cwd=project,
            env=env,
            input=data,
            capture_output=True,
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as error:
        raise ToolError("Perforce timed out. Check the result before retrying.") from error
    except OSError as error:
        raise ToolError("Could not start p4. Check the project directory and Perforce CLI.") from error


def network_port() -> str:
    # This is a local query. The CLI override does not change what "set" reports.
    setting = p4_process("set", "-q", "P4PORT", timeout=5)
    lines = setting.stdout.splitlines()
    if setting.returncode or setting.stderr or len(lines) > 1:
        raise ToolError("Could not verify the Perforce server address.")
    if not lines:
        return DEFAULT_P4PORT
    name, separator, value = lines[0].partition(b"=")
    if name.upper() != b"P4PORT" or not separator:
        raise ToolError("Could not verify the Perforce server address.")
    address = value.decode("ascii", errors="replace")
    match = NETWORK_PORT.fullmatch(address) if len(address) <= 265 else None
    invalid = "P4PORT must select a TCP or SSL Perforce server with a numeric port."
    if match is None or not 1 <= int(match["port"]) <= 65535:
        raise ToolError(invalid)
    host = match["host"]
    if host and host.startswith("["):
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            raise ToolError(invalid) from None
    elif host and (
        (host.lower() in ("rsh", "jsh") and not match["protocol"])
        or not all(HOST_LABEL.fullmatch(label) for label in host.removesuffix(".").split("."))
    ):
        raise ToolError(invalid)
    return address if match["protocol"] else "tcp:" + address


def run_p4(*args: str, port: str, client: str | None = None, form: dict[str, str] | None = None) -> list[dict]:
    # JSON is output-only. The CLI's marshalled mode can receive a form on stdin.
    flags = ["-G"] if form is not None else ["-Mj", "-ztag"]
    if client:
        flags.extend(("-c", client))
    data = b""
    if form is not None:
        data = marshal.dumps({key.encode(): value.encode() for key, value in form.items()}, 0)
    result = p4_process(*flags, *args, port=port, data=data)
    try:
        if form is None:
            rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        else:
            stream = io.BytesIO(result.stdout)
            rows = []
            while stream.tell() < len(result.stdout):
                record = marshal.load(stream, allow_code=False)
                if not isinstance(record, dict):
                    raise ValueError("Expected a Perforce record")
                rows.append({
                    key.decode("utf-8", errors="replace"): (
                        value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
                    )
                    for key, value in record.items()
                })
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("Expected Perforce records")
        errors = [str(row.get("data") or "") for row in rows if (row.get("severity") or 0) >= 3]
    except (UnicodeDecodeError, ValueError, EOFError, TypeError) as error:
        raise ToolError(f"p4 {args[0]} returned an unexpected response.") from error
    if result.returncode or errors:
        if any("not logged in" in message.lower() or "password" in message.lower() for message in errors):
            raise ToolError("Perforce login is required. Run p4 login in your own terminal.")
        if args[0] == "where":
            raise ToolError("The selected path is not mapped in the active Perforce client.")
        raise ToolError(f"p4 {args[0]} failed. Check local Perforce login, workspace mapping, and permissions.")
    return rows


def file_spec(path: Path) -> str:
    path_text = str(path)
    if "..." in path_text or any(ord(char) < 32 for char in path_text):
        raise ToolError("The path contains characters that cannot be used in a Perforce filespec.")
    # Pass literal local filenames through Perforce's filespec parser.
    for literal, escaped in (("%", "%25"), ("@", "%40"), ("#", "%23"), ("*", "%2A")):
        path_text = path_text.replace(literal, escaped)
    return path_text


def has_project_mapping(mappings: list[dict]) -> bool:
    # A later exclusion cancels an earlier mapping it fully covers. An excluded
    # child does not cancel the rest of a mapped directory, and a later add-back
    # can map part of an otherwise excluded directory.
    exclusions = set()
    excluded_subtrees = []
    for row in reversed(mappings):
        path = row.get("path")
        if not isinstance(path, str) or not path:
            continue
        path = ntpath.normcase(ntpath.normpath(path))
        if "unmap" in row:
            exclusions.add(path)
            if path.endswith("\\..."):
                excluded_subtrees.append(path[:-3])
        elif path not in exclusions and not any(path.startswith(prefix) for prefix in excluded_subtrees):
            return True
    return False


def workspace() -> tuple[str, str, str, str]:
    if not project.is_dir():
        raise ToolError("Open a local directory mapped to a Perforce workspace.")
    port = network_port()
    info = next((row for row in run_p4("info", port=port) if row.get("clientName")), {})
    client, root, user = (info.get(key, "") for key in ("clientName", "clientRoot", "userName"))
    if not client or client == "*unknown*" or not root or not user:
        raise ToolError("The local Perforce configuration does not select a valid workspace.")
    try:
        client_root = Path(root)
        if not client_root.is_absolute():
            raise ValueError
        client_root = client_root.resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        raise ToolError("Perforce returned an invalid workspace directory.") from None
    if not project.is_relative_to(client_root):
        raise ToolError("Open a directory inside the Perforce workspace selected by the local configuration.")
    scope = file_spec(project).rstrip("\\/") + os.sep + "..."
    mappings = run_p4("where", scope, port=port, client=client)
    if not has_project_mapping(mappings):
        raise ToolError("The open project directory has no files mapped by the active Perforce client.")
    return client, user, scope, port


def local_file(path: str, client: str, port: str, needs_file: bool = True) -> str:
    relative = Path(path)
    if (
        not relative.parts or relative.anchor or ".." in relative.parts
        or any(char in path for char in ':*?"<>|')
        or any(ord(char) < 32 for char in path)
    ):
        raise ToolError("Use a file path relative to the open project directory.")
    try:
        absolute = (project / relative).resolve()
    except (OSError, RuntimeError) as error:
        raise ToolError("Could not resolve the file path.") from error
    if absolute == project or not absolute.is_relative_to(project):
        raise ToolError("The file must be inside the open project directory.")
    if absolute.is_dir() or (needs_file and not absolute.is_file()):
        raise ToolError("Specify an existing local file." if needs_file else "Specify a file, not a directory.")
    spec = file_spec(absolute)
    mappings = run_p4("where", spec, port=port, client=client)
    if not mappings or not mappings[-1].get("path") or "unmap" in mappings[-1]:
        raise ToolError("The file is not mapped in the active Perforce client.")
    return spec


def require_pending(change: int, client: str, user: str, port: str) -> None:
    rows = run_p4("change", "-o", str(change), port=port, client=client)
    form = next((row for row in rows if row.get("Change")), {})
    if (form.get("Status"), form.get("Client"), form.get("User")) != ("pending", client, user):
        raise ToolError("Select a pending changelist owned by the current Perforce user and client.")


def opened_record(spec: str, client: str, port: str) -> dict:
    rows = run_p4("opened", "-m", "1", spec, port=port, client=client)
    return next((row for row in rows if row.get("depotFile") and row.get("action")), {})


@server.tool()
def p4_opened(change: ChangeNumber | None = None, limit: ResultLimit = 50) -> dict:
    """List files opened for change under the current project directory."""
    client, user, scope, port = workspace()
    args = ["opened", "-m", str(limit)]
    if change is not None:
        require_pending(change, client, user, port)
        args.extend(("-c", str(change)))
    rows = run_p4(*args, scope, port=port, client=client)
    files = [
        {key: row[key] for key in ("depotFile", "action", "change", "type") if key in row}
        for row in rows
        if "depotFile" in row and "action" in row
    ]
    return {"files": files, "limit": limit}


@server.tool()
def p4_pending_changes(limit: ResultLimit = 25) -> dict:
    """List pending changelists owned by the active Perforce user and client."""
    client, user, _, port = workspace()
    rows = run_p4("changes", "-s", "pending", "-c", client, "-u", user, "-m", str(limit), port=port, client=client)
    changes = [
        {key: row[key] for key in ("change", "desc", "time") if key in row}
        for row in rows
        if "change" in row
    ]
    return {"changes": changes, "limit": limit}


def require_builtin_diff() -> None:
    setting = p4_process("set", "-q", *DIFF_SETTINGS, timeout=5)
    if setting.returncode or setting.stderr:
        raise ToolError("Could not verify the Perforce built-in diff settings.")
    for line in setting.stdout.splitlines():
        name, separator, value = line.partition(b"=")
        key = name.decode("ascii", errors="replace").upper()
        if not separator or key not in DIFF_SETTINGS:
            raise ToolError("Could not verify the Perforce built-in diff settings.")
        # Windows can select an external diff when a fallback variable is present.
        if value or key in ("DIFF", "SHELL"):
            raise ToolError(f"{key} selects an external diff program. Remove that setting to use the built-in diff.")


@server.tool()
def p4_diff(path: Annotated[str, Field(description="File path relative to the open project directory.")]) -> dict:
    """Compare one local file with its last synced Perforce revision."""
    client, _, _, port = workspace()
    spec = local_file(path, client, port)
    require_builtin_diff()
    rows = run_p4("diff", "-f", "-du", spec, port=port, client=client)
    parts = []
    warned = False
    for row in rows:
        code, data, depot_file = row.get("code"), row.get("data"), row.get("depotFile")
        if (row.get("severity") or 0) > 0 or "level" in row:
            warned = True
        elif isinstance(data, str) and (code == "text" or row.keys() == {"data"}):
            # Some versions emit a text record as a bare "data" field in -Mj.
            parts.append(data.rstrip("\r\n"))
        elif code in (None, "stat") and isinstance(depot_file, str) and depot_file.startswith("//"):
            parts.append(f"==== {depot_file} ====")
        else:
            warned = True
    diff = "\n".join(parts)
    result = {"diff": diff[:MAX_DIFF_CHARS], "truncated": len(diff) > MAX_DIFF_CHARS}
    if warned:
        result["warning"] = "Perforce reported a diff warning. Check that the file has a synced revision."
    return result


@server.tool()
def p4_edit(
    path: Annotated[str, Field(description="File path relative to the open project directory.")],
    change: ChangeNumber | None = None,
) -> dict:
    """Open one existing file for edit in a pending changelist."""
    client, user, _, port = workspace()
    spec = local_file(path, client, port)
    args = ["edit"]
    if change is not None:
        require_pending(change, client, user, port)
        args.extend(("-c", str(change)))
    run_p4(*args, spec, port=port, client=client)
    record = opened_record(spec, client, port)
    if record.get("action") != "edit":
        raise ToolError("Perforce did not confirm the file was opened for edit. Inspect the opened files.")
    opened_change = record.get("change")
    if not isinstance(opened_change, str) or not opened_change:
        raise ToolError("Perforce did not confirm the changelist. Inspect the opened files before retrying.")
    if change is not None and opened_change != str(change):
        raise ToolError("The file is opened in a different changelist. Use p4_move_to_change to move it explicitly.")
    return {"path": path, "change": opened_change, "opened": True}


@server.tool()
def p4_create_change(description: Annotated[str, Field(min_length=1, max_length=1000)]) -> dict:
    """Create an empty pending changelist for the current Perforce workspace."""
    client, user, _, port = workspace()
    text = description.strip()
    if not text or any(ord(char) < 32 and char not in "\t\n\r" for char in text):
        raise ToolError("Provide a nonempty changelist description using plain text.")
    form = {
        "Change": "new",
        "Client": client,
        "User": user,
        "Description": text,
        "Files": "",
    }
    rows = run_p4("change", "-i", port=port, client=client, form=form)
    for row in rows:
        match = re.search(r"\bChange (\d+) created\b", row.get("data") or "")
        if match:
            return {"change": int(match.group(1))}
    raise ToolError("Perforce did not return the new changelist number. List pending changelists before retrying.")


@server.tool()
def p4_move_to_change(
    path: Annotated[str, Field(description="Opened file path relative to the open project directory.")],
    change: ChangeNumber,
) -> dict:
    """Move one opened file to a pending changelist in the current workspace."""
    client, user, _, port = workspace()
    spec = local_file(path, client, port, needs_file=False)
    require_pending(change, client, user, port)
    run_p4("reopen", "-c", str(change), spec, port=port, client=client)
    if opened_record(spec, client, port).get("change") != str(change):
        raise ToolError("Perforce did not confirm the move. Inspect the opened files.")
    return {"path": path, "change": change, "moved": True}


if __name__ == "__main__":
    project = project_directory(sys.argv)
    server.run(transport="stdio")
