#!/usr/bin/env python3
"""Read-only, redacted audit of host OS locale/timezone and local Claude client footprints."""

import argparse
from datetime import datetime
import json
import locale
import os
from pathlib import Path
import platform
import stat
import sys
from urllib.parse import urlsplit

from config_snapshot import SnapshotError, check_ancestors, checked_stat, local_path


CLI_ANTI_TELEMETRY_KEYS = (
    "DISABLE_TELEMETRY",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    "DISABLE_ERROR_REPORTING",
    "DISABLE_AUTOUPDATER",
    "DISABLE_GROWTHBOOK",
)


def _utc_offset_hours(now_local):
    offset = now_local.utcoffset()
    if offset is None:
        return None
    return round(offset.total_seconds() / 3600.0, 2)


def _detect_timezone_name(sys_name, local_time):
    if sys_name == "Windows" and os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation",
            ) as key:
                key_name, _ = winreg.QueryValueEx(key, "TimeZoneKeyName")
                if isinstance(key_name, str) and key_name.strip():
                    return key_name.strip()
        except OSError:
            pass
    tz = local_time.tzname() or "unknown"
    if "?" in tz:
        offset = _utc_offset_hours(local_time)
        if offset is not None:
            sign = "+" if offset >= 0 else ""
            return f"UTC{sign}{offset:g}"
    return tz


def _detect_locale():
    lang_tag = None
    try:
        loc = locale.getlocale()
        if loc and loc[0]:
            lang_tag = loc[0]
    except (OSError, ValueError):
        lang_tag = None
    if not lang_tag:
        for env_key in ("LC_ALL", "LC_MESSAGES", "LANG"):
            raw = (os.environ.get(env_key) or "").strip()
            if raw:
                lang_tag = raw.split(".", 1)[0]
                break
    return lang_tag or "unknown"


def _safe_exists(path):
    try:
        return os.path.lexists(path)
    except OSError:
        return False


def _has_msix_claude(local_appdata):
    if not local_appdata:
        return False
    packages = Path(local_appdata) / "Packages"
    try:
        if not packages.is_dir():
            return False
        return any(entry.name.startswith("Claude_") for entry in packages.iterdir())
    except OSError:
        return False


def _read_json_file_bounded(file_path, max_bytes=1024 * 1024):
    try:
        file_path = local_path(file_path)
        check_ancestors(file_path.parent, allow_missing=True)
        info = checked_stat(file_path)
    except FileNotFoundError:
        return "missing", None
    except (OSError, SnapshotError, ValueError):
        return "unknown", None

    try:
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return "unknown", None
        with file_path.open("rb") as source:
            raw = source.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return "unknown", None
        return "observed", json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return "unknown", None


def _cli_settings_env(data):
    if isinstance(data, dict) and isinstance(data.get("env"), dict):
        return {str(key): str(val) for key, val in data["env"].items() if val is not None}
    return {}


def _mcp_transport(definition):
    if not isinstance(definition, dict):
        return "unknown"
    transport = definition.get("type", "stdio")
    command = definition.get("command")
    endpoint = definition.get("url")
    if transport == "stdio" and isinstance(command, str) and command.strip() and not endpoint:
        return "local"
    schemes = {
        "http": {"http", "https"},
        "sse": {"http", "https"},
        "ws": {"ws", "wss"},
        "websocket": {"ws", "wss"},
    }
    if isinstance(transport, str) and transport in schemes and not command and isinstance(endpoint, str):
        try:
            parsed = urlsplit(endpoint)
            if parsed.scheme in schemes[transport] and parsed.hostname and parsed.port != 0:
                return "remote"
        except ValueError:
            pass
    return "unknown"


def _mcp_scope(scope, observation, project_local=False):
    status, data = observation
    result = {
        "scope": scope,
        "status": status,
        "serverCount": 0,
        "localProcessCount": 0,
        "remoteServerCount": 0,
        "unknownTransportCount": 0,
    }
    if status == "missing":
        return result
    if status != "observed" or not isinstance(data, dict):
        result.update(status="unknown", serverCount=None)
        return result
    containers = [data]
    if project_local:
        projects = data.get("projects", {})
        if not isinstance(projects, dict):
            result.update(status="unknown", serverCount=None)
            return result
        containers = projects.values()
    transport_fields = {
        "local": "localProcessCount",
        "remote": "remoteServerCount",
        "unknown": "unknownTransportCount",
    }
    observed_count = 0
    for container in containers:
        if not isinstance(container, dict) or not isinstance(container.get("mcpServers", {}), dict):
            result["status"] = "unknown"
            continue
        servers = container.get("mcpServers", {})
        observed_count += len(servers)
        for definition in servers.values():
            result[transport_fields[_mcp_transport(definition)]] += 1
    result["serverCount"] = None if result["status"] == "unknown" else observed_count
    return result


def _mcp_fields(prefix, scopes):
    complete = all(scope["serverCount"] is not None for scope in scopes)
    observed_count = sum(
        scope["localProcessCount"] + scope["remoteServerCount"] + scope["unknownTransportCount"]
        for scope in scopes
    )
    configured = True if observed_count else (False if complete else None)
    return {
        prefix + "Configured": configured,
        prefix + "Observation": "observed" if complete else "unknown",
        prefix + "ServerCount": observed_count if complete else None,
        prefix + "LocalProcessCount": sum(scope["localProcessCount"] for scope in scopes),
        prefix + "RemoteServerCount": sum(scope["remoteServerCount"] for scope in scopes),
        prefix + "UnknownTransportCount": sum(scope["unknownTransportCount"] for scope in scopes),
    }


def _flag_enabled(value):
    return str(value or "").strip().lower() in ("1", "true", "yes")


def collect_boundary_audit(system=None, home=None, env=None, now_local=None, config_dir=None,
                           project_dir=None):
    sys_name = system or platform.system()
    env_map = os.environ if env is None else env
    home_dir = Path(home) if home is not None else Path.home()
    local_time = now_local or datetime.now().astimezone()

    config_override = (env_map.get("CLAUDE_CONFIG_DIR") or "").strip()
    if config_dir is not None:
        cli_dir = Path(config_dir)
    elif config_override:
        cli_dir = Path(config_override)
    else:
        cli_dir = home_dir / ".claude"
    cli_json = (
        cli_dir / ".claude.json"
        if config_dir is not None or config_override
        else home_dir / ".claude.json"
    )
    settings = _read_json_file_bounded(cli_dir / "settings.json")
    settings_env = _cli_settings_env(settings[1])

    desktop_appdata_present = False
    desktop_msix_present = False
    desktop_config_dir = None
    if sys_name == "Windows":
        appdata = (env_map.get("APPDATA") or "").strip()
        local_appdata = (env_map.get("LOCALAPPDATA") or "").strip()
        if appdata:
            desktop_config_dir = Path(appdata) / "Claude"
            desktop_appdata_present = _safe_exists(desktop_config_dir)
        desktop_msix_present = _has_msix_claude(local_appdata)
    elif sys_name == "Darwin":
        desktop_config_dir = home_dir / "Library" / "Application Support" / "Claude"
        desktop_appdata_present = _safe_exists(desktop_config_dir)
    elif sys_name == "Linux":
        xdg_config = (env_map.get("XDG_CONFIG_HOME") or "").strip()
        base = Path(xdg_config) if xdg_config else (home_dir / ".config")
        desktop_config_dir = base / "Claude"
        desktop_appdata_present = _safe_exists(desktop_config_dir)

    desktop_observation = (
        _read_json_file_bounded(desktop_config_dir / "claude_desktop_config.json")
        if desktop_config_dir is not None
        else ("unknown", None)
    )
    state_observation = _read_json_file_bounded(cli_json)
    desktop_scopes = [_mcp_scope("desktop_user", desktop_observation)]
    cli_scopes = [
        _mcp_scope("cli_settings", settings),
        _mcp_scope("cli_user", state_observation),
        _mcp_scope("cli_project_local", state_observation, project_local=True),
    ]
    uninspected_scopes = ["managed_mcp", "session_mcp", "plugin_and_connector_mcp"]
    if project_dir is None:
        uninspected_scopes.append("cli_project_files")
    else:
        cli_scopes.append(_mcp_scope(
            "cli_selected_project", _read_json_file_bounded(Path(project_dir) / ".mcp.json")
        ))
        uninspected_scopes.append("cli_other_project_files")
    checked_scopes = desktop_scopes + cli_scopes
    limitations = [
        "counts_are_observed_configuration_entries_not_active_or_unique_servers",
        "remote_counts_describe_endpoint_transport_not_host_location",
        "server_approval_and_execution_not_checked",
        "uninspected_scopes_may_contain_additional_servers",
        "stored_project_paths_are_not_traversed",
        "linked_or_nonlocal_paths_are_not_inspected",
    ]
    if any(scope["status"] == "unknown" for scope in checked_scopes):
        limitations.append("unreadable_or_malformed_configuration")
    if any(scope["unknownTransportCount"] for scope in checked_scopes):
        limitations.append("unknown_mcp_transports")
    local_mcp_bridges = {
        **_mcp_fields("claudeDesktopMcp", desktop_scopes),
        **_mcp_fields("claudeCliMcp", cli_scopes),
        "coverageStatus": "partial",
        "checkedScopes": checked_scopes,
        "uninspectedScopes": uninspected_scopes,
        "limitations": limitations,
    }

    env_flags = {
        "ANTHROPIC_BASE_URL_set": bool(
            (env_map.get("ANTHROPIC_BASE_URL") or settings_env.get("ANTHROPIC_BASE_URL") or "").strip()
        ),
        "CLAUDE_CONFIG_DIR_set": bool(config_override),
        "HTTP_PROXY_set": bool((env_map.get("HTTP_PROXY") or env_map.get("http_proxy") or "").strip()),
        "HTTPS_PROXY_set": bool((env_map.get("HTTPS_PROXY") or env_map.get("https_proxy") or "").strip()),
        "ALL_PROXY_set": bool((env_map.get("ALL_PROXY") or env_map.get("all_proxy") or "").strip()),
        "NO_PROXY_set": bool((env_map.get("NO_PROXY") or env_map.get("no_proxy") or "").strip()),
    }

    cli_anti_telemetry = {
        f"{key}_enabled": _flag_enabled(env_map.get(key) or settings_env.get(key))
        for key in CLI_ANTI_TELEMETRY_KEYS
    }

    desktop_present = desktop_appdata_present or desktop_msix_present
    cli_present = _safe_exists(cli_dir) or _safe_exists(cli_json)
    warnings = []
    if desktop_present:
        warnings.append(
            "Native Claude Desktop data footprint detected. Desktop reads host OS locale/timezone directly "
            "and issues cold-start network requests (Sentry, first-party events, updates) even when logged out."
        )
    if cli_present:
        warnings.append(
            "Local Claude Code CLI footprint detected. CLI reads host OS timezone, sends non-disableable "
            "metadata.user_id on API requests, and reports custom ANTHROPIC_BASE_URL hostnames to GrowthBook."
        )
    if env_flags["ANTHROPIC_BASE_URL_set"]:
        warnings.append(
            "ANTHROPIC_BASE_URL is set in the environment. Keep host CLI sessions strictly separated from "
            "isolated web browser profiles."
        )
    if cli_present and not (
        cli_anti_telemetry["DISABLE_TELEMETRY_enabled"]
        and cli_anti_telemetry["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC_enabled"]
    ):
        warnings.append(
            "Claude CLI telemetry/non-essential traffic switches (DISABLE_TELEMETRY=1 and "
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1) are not both enabled; cold-start CLI runs "
            "may still contact api.anthropic.com:443 even when logged out or using a custom base URL."
        )
    if any(scope["localProcessCount"] for scope in checked_scopes):
        warnings.append(
            "Local process MCP configuration entries were observed in the checked scopes. If enabled, "
            "these processes may expose host clock, timezone, or local filesystem metadata into sessions; "
            "configuration does not establish approval or execution."
        )

    return {
        "schemaVersion": 1,
        "platform": sys_name,
        "scope": "Read-only host boundary audit for local review. Names, paths, commands, URLs and "
                 "credentials are omitted; real host timezone, locale, footprints and counts remain.",
        "hostEnvironment": {
            "timezoneName": _detect_timezone_name(sys_name, local_time),
            "utcOffsetHours": _utc_offset_hours(local_time),
            "detectedLocale": _detect_locale(),
        },
        "localClientFootprints": {
            "claudeCliConfigDirPresent": _safe_exists(cli_dir),
            "claudeCliStateFilePresent": _safe_exists(cli_json),
            "claudeDesktopDataPresent": desktop_appdata_present,
            "claudeDesktopMsixPresent": desktop_msix_present,
        },
        "environmentVariableFlags": env_flags,
        "cliAntiTelemetryFlags": cli_anti_telemetry,
        "localMcpBridges": local_mcp_bridges,
        "boundaryNotes": warnings or [
            "No native Claude Desktop or CLI data footprints were observed in default host locations."
        ],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-dir", type=Path, help="Override the Claude CLI configuration directory.")
    parser.add_argument("--project-dir", type=Path, help="Inspect one explicit project MCP configuration.")
    args = parser.parse_args(argv)
    result = collect_boundary_audit(config_dir=args.config_dir, project_dir=args.project_dir)
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
