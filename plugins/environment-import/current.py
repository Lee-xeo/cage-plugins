"""Restore cookies into a new account browser in the current environment."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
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


def restore_cookies(profile, account, cookies, deadline=None):
    if not re.fullmatch("[0-9a-f]{24}", account):
        raise ImportFailure("账号浏览器标识无效，未恢复登录数据。")
    cli, _ = native.binaries()
    program = Path(__file__).with_name("restore.py").read_text(encoding="utf-8")
    proc = subprocess.run(
        [str(cli), "run", "--workdir", "/tmp", "python3", "-I", "-c", program, "--stdin"],
        env=dict(os.environ, CLAUDE_CAGE_CONFIG=str(profile / "config.json")),
        input=json.dumps({"account": account, "cookies": cookies}).encode(),
        capture_output=True, timeout=min(18, max(1, deadline - time.monotonic())) if deadline else 18,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode:
        raise ImportFailure("账号已创建，浏览器登录数据尚未恢复。请重新选择同一环境包重试。")
    result = json.loads(proc.stdout)
    count = result["cookie_count"]
    if type(count) is not int or not 0 <= count <= len(cookies):
        raise ImportFailure("无法确认浏览器登录数据的恢复结果。")
    return count


def save_receipt(path, record):
    with tempfile.TemporaryDirectory(prefix=".receipt-", dir=path.parent) as tmp:
        staged = Path(tmp) / "receipt.json"
        profiles.write_json(staged, record)
        staged.replace(path)


def route_hops(status):
    result = []
    for hop in status.get("route_hops") or []:
        if hop.get("relay"):
            relay = hop["relay"]
            result.append({"relay": {k: relay[k] for k in ("strategy", "source_id", "node_ids") if relay.get(k)}})
        elif hop.get("node_id"):
            result.append({"node_id": hop["node_id"]})
    return result


def relay_hops(route):
    # The last hop is the exit. A single-node local route can itself serve
    # as the relay when an imported exit is added for the first time.
    return route[:-1] if len(route) > 1 else route


def prepare_front(profile, settings):
    status = agent(profile, "call", "proxy.status")
    hops = route_hops(status)
    settings["local_route"] = hops
    if not hops:
        return {"available": False, "label": "请先在网络设置中配置本机前置代理"}
    names = {n["id"]: n["name"] for s in status["sources"] for n in s["nodes"]}
    labels = ["本机中转组" if "relay" in hop else names.get(hop["node_id"], "本机中转节点")
              for hop in relay_hops(hops)]
    return {"available": True, "label": " → ".join(labels)}


def replace_route(profile, node, deadline=None, local_route=None):
    # The page call has a 60s budget. Importing a source and selecting it
    # are separate controller jobs. Neither may be blindly resubmitted.
    deadline = deadline or time.monotonic() + 24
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
    if not local_route or route_hops(status) != local_route:
        return "unselected"
    updated_route = relay_hops(local_route) + [{"node_id": node_id}]
    # A network check can fail after the new route has already been saved.
    # Read back the actual selection instead of inferring rollback from exit status.
    try:
        agent(profile, "call", "proxy.route", body={"hops": updated_route}, deadline=deadline)
    except (ImportFailure, subprocess.TimeoutExpired):
        pass
    actual = agent(profile, "call", "proxy.status", deadline=deadline + 4)
    if actual.get("selected") != node_id:
        return "unverified"
    if route_hops(actual) != updated_route:
        return "unverified"
    return "selected" if actual.get("network_open") else "pending"


def create(profile, settings, label, network):
    label = profiles.validate_label(label)
    node = settings.get("node")
    if network not in ("keep", "replace"):
        raise ImportFailure("请确认保留当前网络还是使用包内线路。")
    if network == "replace" and not node:
        raise ImportFailure("包内没有可应用的完整线路。请保留当前网络。")
    if network == "replace" and settings.get("needs_front") and not settings.get("local_route"):
        raise ImportFailure("请先确认本机前置代理，再使用包内出口。")
    with profiles.file_lock(profile / ".browser-import.lock"):
        return import_locked(profile, settings, label, network)


def import_locked(profile, settings, label, network):
    deadline = time.monotonic() + 50
    cookies = settings.get("cookies", [])
    # Receipts contain identifiers and a digest only. The Cookie values
    # travel over stdin and are never staged on the host for this mode.
    receipts = profile / "browser-imports"
    receipts.mkdir(mode=0o700, exist_ok=True)
    digest = hashlib.sha256(json.dumps({"email": settings.get("email"), "cookies": cookies},
                                     sort_keys=True).encode()).hexdigest()
    receipt = receipts / (digest + ".json")
    record = profiles.read_json(receipt) if receipt.exists() else None

    # This catalog is read only. Use the same locked creation endpoint as
    # the account panel, never write a registry or an existing browser home.
    catalog = profile / "claude-accounts.json"
    roster = profiles.read_json(catalog) if catalog.exists() else {}
    accounts = roster.get("accounts", [])
    existing = next((a for a in accounts if record and a["id"] == record["account"]), None)
    if existing:
        if label != record["label"] or existing.get("browser_instance_id") != record["browser"]:
            raise ImportFailure("该环境包已有导入记录，请使用原账号名称重试或在账号面板核对。")
        if record.get("complete"):
            raise ImportFailure("该环境包已导入，请从当前工作台的「浏览器」打开该账号，无需重复导入。")
    if not accounts and roster.get("unbound_browser"):
        raise ImportFailure("当前浏览器尚未绑定账号。请先在账号面板确认归属，或改用独立环境。")
    names = {label.casefold()}
    if settings.get("email"):
        names.add(settings["email"].casefold())
    for account in accounts if not existing else []:
        if any((account.get(key) or "").casefold() in names for key in ("email", "label", "browser_label")):
            raise ImportFailure("当前环境已有同邮箱或同名账号，请在账号面板核对。")
    status = agent(profile, "call", "status")
    if status.get("account_locked"):
        raise ImportFailure("请先解锁当前环境，再导入账号。")
    if network == "replace" and status.get("network_paused"):
        raise ImportFailure("当前环境已暂停联网，未切换线路。请保留当前网络或先恢复环境。")
    if cookies and not (status.get("ready") and status.get("vm_running")):
        raise ImportFailure("请先启动当前环境，环境就绪后即可原地恢复登录数据。")
    if network == "replace" and settings.get("needs_front"):
        if route_hops(agent(profile, "call", "proxy.status")) != settings["local_route"]:
            raise ImportFailure("当前线路已变化，请返回后重新确认本机前置代理。")
    if not existing:
        response = agent(profile, "request", "POST", "/api/claude-account-browsers", body={"label": label})
        entry = response["body"]
        if response.get("http_status") != 200 or not entry.get("browser_profile") or not entry.get("account_id"):
            raise ImportFailure("未能确认账号浏览器是否已创建，请先检查账号面板。")
        record = {"account": entry["account_id"], "browser": entry["id"], "label": label}
        save_receipt(receipt, record)
    result = {"label": label, "network": "kept", "cookies": "empty", "cookie_count": 0}
    if cookies:
        try:
            result["cookie_count"] = restore_cookies(profile, record["browser"], cookies, deadline)
            result["cookies"] = "restored"
        except (ImportFailure, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
            result["cookies"] = "pending"
            return result
    if network == "replace":
        try:
            result["network"] = replace_route(profile, settings["node"], deadline, settings.get("local_route"))
        except (ImportFailure, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
            # Account is committed. Never offer a second create on a failed route.
            result["network"] = "unverified"
    record.update(complete=True)
    save_receipt(receipt, record)
    return result
