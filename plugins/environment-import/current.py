"""Restore browser and client login data into the selected environment."""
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


class AgentFailure(ImportFailure):
    def __init__(self, message, code, proc, http=None):
        super().__init__(message)
        self.code, self.returncode, self.http = code, proc.returncode, http


def agent(profile, *command, body=None, deadline=None, allow_pending=False):
    operation = command[1] if command[0] == "call" else command[0]
    try:
        return run_agent(profile, command, body, deadline, allow_pending)
    except Exception as exc:
        exc.operation = operation
        raise


def run_agent(profile, command, body=None, deadline=None, allow_pending=False, *, cli=None):
    config = profile / "config.json"
    if config.is_symlink() or not config.is_file():
        raise ImportFailure("未找到当前环境的配置。请从本机工作台打开插件。")
    if cli is None:
        cli, _ = native.binaries()
    args = [str(cli), "agent", *command, "--config", str(config)]
    if body is not None:
        args.extend(["--input", "-"])
    remaining = 10 if deadline is None else deadline - time.monotonic()
    if remaining < 1:
        raise ImportFailure("操作超时，请检查当前网络设置。")
    if command[0] == "call" and body is not None or command[0] == 'job' and deadline is not None:
        args.extend(["--wait", f"{max(1, int(remaining) - 2)}s"])
    # Never pass node credentials in arguments or forward raw CLI output.
    proc = subprocess.run(args, input=json.dumps(body).encode() if body is not None else b"",
                          capture_output=True, timeout=remaining,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        reply = json.loads(proc.stdout)
    except ValueError as exc:
        exc.returncode = proc.returncode
        raise
    accepted = ("completed", "accepted") if allow_pending else ("completed",)
    if proc.returncode or reply.get("status") not in accepted:
        error = reply.get("error") or {}
        code = error.get("code")
        if code not in ("account_locked", "account_missing", "service_busy", "state_conflict",
                        "authentication_failed", "unsupported_operation", "request_rejected",
                        "user_action_required", "invalid_input", "job_failed", "operation_failed",
                        "job_canceled", "outcome_unknown", "wait_timeout", "job_not_found",
                        "service_unavailable", "unknown_operation", "network_check_failed", "controller_mismatch"):
            code = "cli_failed"
        message = {
            "controller_mismatch": "当前程序与运行中的工作台不匹配，请从同一份 Cage 重新打开插件。",
            "account_locked": "请先解锁本机工作台。",
            "account_missing": "请先完成本机工作台的账号设置。",
            "service_busy": "工作台正在处理其他任务，请稍后再试。",
            "unsupported_operation": "当前工作台不支持此操作，请检查应用版本。",
            "wait_timeout": "工作台任务仍可能在执行，重试前请核对已保存的线路。",
            "outcome_unknown": "工作台连接中断，请先核对上次操作的结果。"
        }.get(code, "工作台未完成操作，请检查工作台任务和网络状态。")
        raise AgentFailure(message, code, proc, error.get("http_status"))
    reported = Path(reply["config_path"])
    if reported != config and not reported.samefile(config):
        raise AgentFailure("工作台返回了其他配置目录，已停止导入。", "wrong_profile", proc)
    return reply["data"]


def guest_login_data(profile, payload, timeout=30):
    cli, _ = native.binaries()
    # Quoting the full helper for SSH can exceed the Windows command line
    # limit. Only the fixed-size prefix from the installed plugin is code.
    # The rest of stdin stays JSON, including any package-supplied strings.
    program = Path(__file__).with_name("restore.py").read_bytes()
    loader = f"import sys; exec(compile(sys.stdin.buffer.read({len(program)}), 'restore.py', 'exec'))"
    proc = subprocess.run(
        [str(cli), "run", "--workdir", "/tmp", "python3", "-I", "-c", loader, "--stdin"],
        env=native.environment(profile), input=program + json.dumps(payload).encode(), capture_output=True,
        timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode:
        raise ImportFailure("未能完整读取或恢复登录数据。请检查账号浏览器和 Desktop，原有数据已保留。")
    return json.loads(proc.stdout)


def restore_data(profile, account, cookies, deadline=None, code_auth=None, desktop_auth=None, code_account=None, browser_state=None):
    if not re.fullmatch("[0-9a-f]{24}", account):
        raise ImportFailure("账号浏览器标识无效，未恢复登录数据。")
    payload = {"account": account, "cookies": cookies}
    if browser_state:
        payload['browser_state'] = browser_state
    if code_auth:
        payload.update(code_auth=code_auth, code_account=code_account or account)
    if desktop_auth:
        payload["desktop_auth"] = desktop_auth
    result = guest_login_data(profile, payload, min(30, max(1, deadline - time.monotonic())) if deadline else 30)
    count = result["cookie_count"]
    if type(count) is not int or not 0 <= count <= len(cookies):
        raise ImportFailure("无法确认浏览器登录数据的恢复结果。")
    for kind in ("code", "desktop"):
        if result.get(kind) not in ("missing", "restored", "queued", "failed"):
            raise ImportFailure("无法确认客户端授权的恢复结果。")
    return result


def save_receipt(path, record):
    with tempfile.TemporaryDirectory(prefix=".receipt-", dir=path.parent) as tmp:
        staged = Path(tmp) / "receipt.json"
        profiles.write_json(staged, record)
        staged.replace(path)


def prepare_network(profile, settings):
    # Import the exit once per preview. Route editing, relay selection and
    # connectivity checks use the workbench's existing network interface.
    if settings.get("network_prepared") and not settings.get("local_network"):
        return {"exit_node_id": settings.get("network_node", "")}
    settings.pop("local_network", None)
    settings.pop("network_prepared", None)
    node = settings.get("node")
    if not node:
        settings["network_prepared"] = True
        return {"exit_node_id": ""}
    deadline = time.monotonic() + 30
    if not settings.get("network_source"):
        job = agent(profile, "call", "proxy.import", body={
            "name": "导入线路", "content": json.dumps({"proxies": [node]})
        }, deadline=deadline)
        imported = job["proxy_import"]
        if imported["imported"] != 1 or imported["skipped"] or not imported["source_id"]:
            raise ImportFailure("包内出口未能导入，请检查网络设置。")
        # Keep the successful mutation even if the status query fails.
        settings["network_source"] = imported["source_id"]
    status = agent(profile, "call", "proxy.status", deadline=deadline)
    nodes = [n for src in status["sources"] if src["id"] == settings["network_source"] for n in src["nodes"]]
    if len(nodes) != 1 or nodes[0].get("blocked_reason") or nodes[0].get("relay_required"):
        raise ImportFailure("包内出口不可用，请检查网络设置。")
    settings.update(network_prepared=True, network_node=nodes[0]["id"])
    return {"exit_node_id": nodes[0]["id"]}


def imported_exit(settings, status=None):
    # The package's proxy endpoint and the public IP seen by the workbench can
    # differ. Never forward the node object: it may contain credentials.
    node = settings["node"]
    result = {"name": node["name"], "address": f"{node['server']}:{node['port']}"}
    if status and status.get("network_open") and not status.get("network_error"):
        ip = (status.get("safety") or {}).get("exit_ip") or (status.get("location") or {}).get("ip")
        if ip:
            result["ip"] = ip
    return result


def create(profile, settings, label):
    label = profiles.validate_label(label)
    if not settings.get("network_prepared"):
        raise ImportFailure("请先配置网络，通过联网检查后再导入账号数据。")
    with profiles.file_lock(profile / ".browser-import.lock"):
        return import_locked(profile, settings, label)


def import_locked(profile, settings, label):
    deadline = time.monotonic() + 50
    cookies = settings.get("cookies", [])
    # Receipts contain identifiers and a digest only. The Cookie values
    # travel over stdin and are never staged on the host for this mode.
    receipts = profile / "browser-imports"
    receipts.mkdir(mode=0o700, exist_ok=True)
    wanted_auth = {kind: hashlib.sha256(json.dumps(settings[kind + "_auth"], sort_keys=True).encode()).hexdigest()
                   for kind in ("code", "desktop") if settings.get(kind + "_auth")}
    identity = {"email": settings.get("email"), "cookies": cookies}
    if settings.get('browser_state'):
        identity['browser_state'] = settings['browser_state']
    elif not identity["email"] and not cookies:
        if wanted_auth:
            identity["authorizations"] = wanted_auth
        else:
            identity["label"] = settings.get("label")
    digest = hashlib.sha256(json.dumps(identity,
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
        if record.get("complete") and all(record.get("authorizations", {}).get(k) == v for k, v in wanted_auth.items()):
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
    if status.get("network_paused"):
        raise ImportFailure("当前环境已暂停联网，请先恢复网络，再导入账号数据。")
    if (cookies or wanted_auth or settings.get('browser_state')) and not (status.get("ready") and status.get("vm_running")):
        raise ImportFailure("请先启动当前环境，环境就绪后即可原地恢复登录数据。")
    network = agent(profile, "call", "proxy.status")
    if not network.get("network_open") or (settings.get("network_node") and network.get("selected") != settings["network_node"]):
        raise ImportFailure("网络尚未就绪，请先配置网络并通过联网检查，再导入账号数据。")
    if not existing:
        response = agent(profile, "request", "POST", "/api/claude-account-browsers", body={"label": label})
        entry = response["body"]
        if response.get("http_status") != 200 or not entry.get("browser_profile") or not entry.get("account_id"):
            raise ImportFailure("未能确认账号浏览器是否已创建，请先检查账号面板。")
        record = {"account": entry["account_id"], "browser": entry["id"], "label": label}
        save_receipt(receipt, record)
    if not record.get("complete"):
        for field in ("browser_label", "desktop_label"):
            if settings.get(field):
                response = agent(profile, "request", "POST", "/api/desktop-instances/" + record["browser"] + "/metadata",
                                 body={"label": settings[field], "browser": field == "browser_label"})
                if response.get("http_status") != 200:
                    raise ImportFailure("账号已保留，名称尚未恢复，请用同一包重试。")
    prior_browser = bool(record.get("browser_restored") or record.get("complete"))
    result = {"label": label, "network": "selected" if settings.get("network_node") else "kept",
              "cookies": "kept" if prior_browser else "empty", "cookie_count": 0,
              "code": "pending" if settings.get("code_auth") else settings.get("code_auth_status", "missing"),
              "desktop": "pending" if settings.get("desktop_auth") else settings.get("desktop_auth_status", "missing")}
    if settings.get("network_node"):
        result["imported_exit"] = imported_exit(settings, status)
    if cookies or wanted_auth or settings.get('browser_state'):
        try:
            restored = restore_data(profile, record["browser"], [] if prior_browser else cookies, deadline,
                                    code_auth=settings.get("code_auth"), desktop_auth=settings.get("desktop_auth"),
                                    code_account=(existing or {}).get("profile_id") or record["account"],
                                    **({'browser_state': settings['browser_state']} if not prior_browser and settings.get('browser_state') else {}))
            result["cookie_count"] = restored["cookie_count"]
            for kind in ("code", "desktop"):
                if settings.get(kind + "_auth"):
                    result[kind] = restored[kind]
            if (cookies or settings.get('browser_state')) and not prior_browser:
                record["browser_restored"] = True
                result["cookies"] = "kept" if restored.get("browser_kept") else "restored"
                result['browser_state'] = bool(settings.get('browser_state'))
        except (ImportFailure, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
            result["cookies"] = "pending"
            return result
    imported_auth = record.setdefault("authorizations", {})
    for kind, digest in wanted_auth.items():
        # A queued Desktop import can still fail on first launch. Keep it
        # retryable until that application's own receipt confirms completion.
        if result[kind] == "restored":
            imported_auth[kind] = digest
    record.update(complete="failed" not in (result["code"], result["desktop"]))
    save_receipt(receipt, record)
    if result["code"] == "restored":
        try:
            # Reuse the account panel's official CLI probe, including drafts
            # that were already checked before their credentials arrived.
            agent(profile, "request", "POST", "/api/claude-accounts",
                  body={"action": "refresh", "id": record["account"]}, deadline=deadline)
        except (ImportFailure, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
            # Local restoration and upstream authorization validity are separate.
            pass
    return result

def empty_environment(profile):
    path = profile / "claude-accounts.json"
    try:
        if path.is_symlink():
            return False
        roster = profiles.read_json(path) if path.exists() else {"accounts": []}
        return roster.get("accounts") == [] and not any(roster.get(k) for k in
            ("unbound_browser", "pending_login", "pending_desktop"))
    except (OSError, ValueError, AttributeError):
        return False


def migrate(profile, settings):
    if not settings.get("migration") or not empty_environment(profile):
        raise ImportFailure("仅没有账号和待确认登录的本机环境可以覆盖设备。")
    if not settings.get("network_prepared"):
        raise ImportFailure("请先配置并确认网络。")
    network = agent(profile, "call", "proxy.status")
    if not network.get("network_open") or (settings.get("network_node") and network.get("selected") != settings["network_node"]):
        raise ImportFailure("请先通过联网检查。")
    body = {k: settings[k] for k in ("migration", "width", "height", "display")}
    reply = agent(profile, "request", "POST", "/api/environment/device-reset/import",
                  body=body, allow_pending=True)
    job = reply["body"]
    if reply["http_status"] != 200 or job.get("kind") != "device-migration" or not job.get("id"):
        raise ImportFailure("无法确认迁移任务，请在工作台检查设备。")
    settings["device_job"] = job["id"]
    return {"running": True}


def migration_status(profile, settings):
    identifier = settings.get("device_job")
    if not identifier:
        raise ImportFailure("请先确认迁移设备。")
    job = agent(profile, "job", identifier, allow_pending=True)
    if job.get("id") != identifier or job.get("error") or job.get("canceled"):
        raise ImportFailure("未确认设备迁移完成，请检查工作台任务并使用同一环境包重试。")
    if job.get("running") is False:
        settings["device_ready"] = True
    result = {"running": not settings.get("device_ready")}
    if not result["running"] and settings["device_only"] and settings.get("network_node"):
        result["imported_exit"] = imported_exit(settings)
    return result


def portable_accounts(profile, *, code=False):
    """Read the current account panel, never the original import or routes."""
    path = profile / "claude-accounts.json"
    if not path.exists():
        return {}
    if path.is_symlink() or not path.is_file():
        raise ImportFailure("账号列表路径无效。")
    records = {}
    roster = profiles.read_json(path)
    for item in roster["accounts"]:
        identifier = item["id"]
        if not re.fullmatch("[0-9a-f]{24}", identifier) or identifier in records:
            raise ImportFailure("当前账号列表无效。")
        label = item.get("label") or item.get("browser_label") or item.get("email") or item.get("name")
        if not label:
            continue
        records[identifier] = dict(engineType="claude", displayName=profiles.validate_label(label),
                                   email=item.get("email", ""), plan=item.get("plan", ""),
                                   organization=item.get("organization", ""), browserLabel=item.get("browser_label", ""),
                                   desktopLabel=roster.get("desktop_labels", {}).get(item.get("desktop_instance_id"), ""),
                                   _browser=item.get('browser_instance_id', ''), _desktop=item.get('desktop_instance_id', ''),
                                   _code='' if item.get('code_unlinked') else ('default' if item.get('source') == 'default' else item.get('profile_id') or identifier))
        if code:
            records[identifier]["_status"] = item.get("status")
    return records


def export_account(profile, identifier, account):
    status = agent(profile, 'call', 'status')
    if status.get('account_locked') or not status.get('ready') or not status.get('vm_running'):
        raise ImportFailure('请先启动并解锁当前环境，再导出登录态。')
    if portable_accounts(profile).get(identifier) != account:
        raise ImportFailure('账号信息已变化，请重新选择。')
    reply = agent(profile, 'request', 'GET', '/api/desktop-instances')
    if reply.get('http_status') != 200:
        raise ImportFailure('无法确认账号窗口状态，未导出。')
    running = {i['id']: i for i in reply['body']['instances']}
    ids = list(dict.fromkeys(i for i in (account['_browser'], account['_desktop']) if i))
    request = dict(browser=account['_browser'], desktop=account['_desktop'], code=account['_code'])
    keyrings = guest_login_data(profile, dict(request, operation='inventory'))['keyrings']
    secrets, started, stopped = {}, [], []
    def action(instance, verb):
        endpoint = '/api/claude-desktop/' + verb if instance == 'default' else '/api/desktop-instances/' + instance + '/' + verb
        result = agent(profile, 'request', 'POST', endpoint,
                       body={}, deadline=time.monotonic() + 15, allow_pending=True)
        if result.get('http_status') != 200:
            raise ImportFailure('账号窗口未完成操作，未导出登录态。')
        job = result.get('body', {})
        if job.get('running'):
            job = agent(profile, 'job', job['id'], deadline=time.monotonic() + 240, allow_pending=True)
        if job.get('running') or job.get('error') or job.get('canceled'):
            raise ImportFailure('账号窗口任务未完成，未导出登录态。')
    try:
        for instance in ids:
            if instance != 'default' and not re.fullmatch('[0-9a-f]{24}', instance):
                raise ImportFailure('账号窗口标识无效。')
            if instance not in keyrings:
                continue
            if not running.get(instance, {}).get('running'):
                started.append(instance)
                action(instance, 'browser' if instance == account['_browser'] else 'start')
            secrets[instance] = guest_login_data(profile, {'operation': 'secrets', 'account': instance})['secrets']
        for instance in ids:
            if not running.get(instance, {}).get('running') and instance not in started:
                continue
            stopped.append(instance)
            action(instance, 'stop')
        data = guest_login_data(profile, dict(request, operation='snapshot'))
        if data.get('browserState'):
            data['browserState']['secrets'] = secrets.get(account['_browser'], [])
        if account['_desktop']:
            data['portableDesktopState'] = {'safeStorageSecrets': secrets.get(account['_desktop'], [])}
        if portable_accounts(profile).get(identifier) != account or agent(profile, 'call', 'status').get('account_locked'):
            raise ImportFailure('账号信息或解锁状态已变化，未导出。')
        return dict(data, cage={k: v for k, v in account.items() if not k.startswith('_')})
    finally:
        failed = False
        for instance in started:
            if instance not in stopped:
                try:
                    action(instance, 'stop')
                except (ImportFailure, OSError, subprocess.SubprocessError):
                    failed = True
        for instance in stopped:
            if running.get(instance, {}).get('running'):
                try:
                    action(instance, 'browser' if running[instance].get('browser_only') else 'start')
                except (ImportFailure, OSError, subprocess.SubprocessError):
                    failed = True
        if failed:
            raise ImportFailure('部分账号窗口未能恢复，未完成导出。请从账号面板重新打开，已有登录数据已保留。')
