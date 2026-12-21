"""Register an account browser through the local controller that owns this plugin."""
import json
from pathlib import Path
import subprocess
import time

from bundle import ImportFailure
import native
import profiles


def agent(profile, *command, body=None, deadline=None):
    config = profile / "config.json"
    if config.is_symlink() or not config.is_file():
        raise ImportFailure("未找到当前环境的配置。请从本机工作台打开插件。")
    cli, _ = native.binaries()
    args = [str(cli), "agent", *command, "--config", str(config)]
    if body is not None:
        args.extend(["--input", "-"])
    remaining = 10 if deadline is None else deadline - time.monotonic()
    if remaining < 1:
        raise ImportFailure("操作超时，请检查当前网络设置。")
    if command[0] == "call" and body is not None:
        args.extend(["--wait", f"{max(1, int(remaining) - 2)}s"])
    # The page, process arguments and errors never receive node credentials.
    proc = subprocess.run(args, input=json.dumps(body).encode() if body is not None else b"",
                          capture_output=True, timeout=remaining,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    reply = json.loads(proc.stdout)
    if (proc.returncode or reply.get("status") != "completed"
            or Path(reply["config_path"]).resolve() != config.resolve()):
        raise ImportFailure("当前环境未完成操作。请确认已解锁、没有其他任务运行，再检查账号和网络设置。")
    return reply["data"]


def replace_route(profile, node):
    # The page call has a 60s budget. Importing a source and selecting it
    # are separate controller jobs. Neither may be blindly resubmitted.
    deadline = time.monotonic() + 36
    job = agent(profile, "call", "proxy.import", body={
        "name": "导入线路", "content": json.dumps({"proxies": [node]})
    }, deadline=deadline)
    imported = job["proxy_import"]
    if imported["imported"] != 1 or imported["skipped"] or not imported["source_id"]:
        return "unselected"
    status = agent(profile, "call", "proxy.status", deadline=deadline)
    nodes = [n for src in status["sources"] if src["id"] == imported["source_id"] for n in src["nodes"]]
    if len(nodes) != 1 or nodes[0].get("blocked_reason") or nodes[0].get("relay_required"):
        return "unselected"
    node_id = nodes[0]["id"]
    # A network check can fail after the new route has already been saved.
    # Read back the actual selection instead of inferring rollback from exit status.
    try:
        agent(profile, "call", "proxy.select", body={"node_id": node_id}, deadline=deadline)
    except (ImportFailure, subprocess.TimeoutExpired):
        pass
    actual = agent(profile, "call", "proxy.status", deadline=deadline + 4)
    if actual.get("selected") != node_id:
        return "unverified"
    return "selected" if actual.get("network_open") else "pending"


def create(profile, settings, label, network):
    label = profiles.validate_label(label)
    node = settings.get("node")
    if network not in ("keep", "replace"):
        raise ImportFailure("请确认保留当前网络还是使用包内线路。")
    if network == "replace" and not node:
        raise ImportFailure("包内没有可应用的完整线路。请保留当前网络。")

    # This catalog is read only. Use the same locked creation endpoint as
    # the account panel, never write a registry or an existing browser home.
    catalog = profile / "claude-accounts.json"
    roster = profiles.read_json(catalog) if catalog.exists() else {}
    accounts = roster.get("accounts", [])
    if not accounts and roster.get("unbound_browser"):
        raise ImportFailure("当前浏览器尚未绑定账号。请先在账号面板确认归属，或改用独立环境。")
    names = {label.casefold()}
    if settings.get("email"):
        names.add(settings["email"].casefold())
    for account in accounts:
        if any((account.get(key) or "").casefold() in names for key in ("email", "label", "browser_label")):
            raise ImportFailure("当前环境已有同邮箱或同名账号，请在账号面板核对。")
    if network == "replace":
        status = agent(profile, "call", "status")
        if status.get("network_paused") or status.get("account_locked"):
            raise ImportFailure("当前环境已暂停联网或已锁定，未切换线路。请保留当前网络或先恢复环境。")

    response = agent(profile, "request", "POST", "/api/claude-account-browsers", body={"label": label})
    entry = response["body"]
    if response.get("http_status") != 200 or not entry.get("browser_profile") or not entry.get("account_id"):
        raise ImportFailure("未能确认账号浏览器是否已创建，请先检查账号面板。")
    result = {"label": label, "network": "kept"}
    if network == "replace":
        try:
            result["network"] = replace_route(profile, node)
        except (ImportFailure, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
            # Account is committed. Never offer a second create on a failed route.
            result["network"] = "unverified"
    return result
