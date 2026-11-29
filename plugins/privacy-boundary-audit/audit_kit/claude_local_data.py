"""Strictly read-only metadata inventory of selected local Claude Code work files."""

from dataclasses import dataclass
import os
from pathlib import Path
import stat
import sys
from typing import Optional

from config_snapshot import (
    SnapshotError,
    check_ancestors,
    checked_stat,
    local_path,
    paths_overlap,
    recorded_path,
    storage_problem,
)


SESSION_NAMES = frozenset({"projects", "history.jsonl"})
CONFIG_NAMES = {
    "projects": "sessions_and_project_data",
    "history.jsonl": "history",
    "CLAUDE.md": "instructions",
    "CLAUDE.local.md": "instructions",
    "skills": "skills",
    "hooks": "hooks",
    "commands": "commands",
    "agents": "agents",
    "agent-memory": "memory",
    "rules": "rules",
    "settings.json": "settings",
    "settings.local.json": "settings",
    ".mcp.json": "mcp",
}
PROJECT_NAMES = {
    "CLAUDE.md": "instructions",
    "CLAUDE.local.md": "instructions",
    ".mcp.json": "mcp",
}
DEDICATED_NAMES = {
    ".claude.json", ".claude.json.backup", ".credentials.json", "credentials.json",
    "oauth_tokens.json", ".git", "keyring", "keychains",
    ".npmrc", ".netrc", ".pypirc", "id_rsa", "id_ed25519", "id_ecdsa",
    "secrets.json", "token.json", "auth.json",
}
SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx")


@dataclass(frozen=True)
class WorkFile:
    source: Path
    relative: Path
    category: str
    identity: tuple
    posix_mode: Optional[int]


def _configured_env_dir():
    value = os.environ.get("CLAUDE_CONFIG_DIR")
    return value if value and value.strip() else None


def selected_config(value=None):
    return local_path(value or _configured_env_dir() or Path.home() / ".claude")


def selected_config_path(value=None):
    return recorded_path(value or _configured_env_dir() or Path.home() / ".claude")


def identity_of(info):
    return (stat.S_IFMT(info.st_mode), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def is_sensitive_name(name):
    folded = name.casefold()
    return (
        folded in DEDICATED_NAMES
        or folded == ".env"
        or folded.startswith(".env.")
        or folded.endswith(SENSITIVE_SUFFIXES)
    )


def scan_work(config, project=None, *, include_sessions=True):
    files = []
    directories = []
    skipped = {
        "unsafe_or_unavailable": 0,
        "unsafe_or_unavailable_by_area": {},
        "excluded_secret_entries": 0,
    }
    roots = {"user_config_present": False, "project_selected": project is not None}
    config_names = (
        CONFIG_NAMES
        if include_sessions
        else {name: category for name, category in CONFIG_NAMES.items() if name not in SESSION_NAMES}
    )

    def note_unavailable(area):
        skipped["unsafe_or_unavailable"] += 1
        areas = skipped["unsafe_or_unavailable_by_area"]
        areas[area] = areas.get(area, 0) + 1

    def visit(source, relative, category, area):
        if is_sensitive_name(source.name):
            skipped["excluded_secret_entries"] += 1
            return
        try:
            info = checked_stat(source)
            if stat.S_ISDIR(info.st_mode):
                directories.append(relative)
                for entry in sorted(source.iterdir(), key=lambda item: item.name):
                    visit(entry, relative / entry.name, category, area)
            elif stat.S_ISREG(info.st_mode):
                mode = (info.st_mode & 0o755) if os.name == "posix" else None
                files.append(WorkFile(source, relative, category, identity_of(info), mode))
            else:
                note_unavailable(area)
        except (OSError, SnapshotError, RecursionError):
            note_unavailable(area)

    def selected_names(directory, prefix, names):
        area = prefix.as_posix()
        case_insensitive = os.name == "nt" or sys.platform == "darwin"
        if case_insensitive:
            names = {name.casefold(): category for name, category in names.items()}
        try:
            check_ancestors(directory)
            for entry in sorted(directory.iterdir(), key=lambda item: item.name.casefold()):
                if is_sensitive_name(entry.name):
                    skipped["excluded_secret_entries"] += 1
                    continue
                match_name = entry.name.casefold() if case_insensitive else entry.name
                if match_name in names:
                    visit(entry, prefix / entry.name, names[match_name], f"{area}/{entry.name}")
            return True
        except FileNotFoundError:
            return False
        except (OSError, SnapshotError):
            note_unavailable(area)
            return False

    roots["user_config_present"] = selected_names(config, Path("user-config"), config_names)
    if project is not None:
        active_project_config = project / ".claude"
        if paths_overlap(config, project) or paths_overlap(config, active_project_config):
            raise SnapshotError("Select non-overlapping user and project scopes.")
        roots["project_present"] = selected_names(project, Path("project"), PROJECT_NAMES)
        roots["project_config_present"] = selected_names(
            active_project_config, Path("project") / ".claude", config_names,
        )
    return files, directories, skipped, roots


def audit(config, project=None, *, include_sessions=True):
    config = recorded_path(config)
    project = recorded_path(project) if project is not None else None
    non_local_storage = storage_problem(config) is not None or (
        project is not None and storage_problem(project) is not None
    )
    files, directories, skipped, roots = scan_work(config, project, include_sessions=include_sessions)
    categories = {}
    for entry in files:
        count = categories.setdefault(entry.category, {"files": 0, "bytes": 0})
        count["files"] += 1
        count["bytes"] += entry.identity[3]
    return {
        **roots,
        **skipped,
        **({"network_or_synced_storage": True} if non_local_storage else {}),
        **({} if include_sessions else {"sessions_excluded": True}),
        "files": len(files),
        "directories": len(directories),
        "bytes": sum(entry.identity[3] for entry in files),
        "categories": categories,
        "mixed_account_state_backed_up": False,
        "contents_read": False,
    }


def audit_default(config_dir=None, project_dir=None, *, include_sessions=True):
    config = selected_config_path(config_dir)
    project = recorded_path(project_dir) if project_dir is not None else None
    return audit(config, project, include_sessions=include_sessions)
