"""App-only MCP server. Only the native picker selects a package."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from bundle import ImportFailure, authorizations, preview_sessions
import native
import profiles
import current


def tool(name, description, *keys):
    return {"name": name, "description": description, "_meta": {"ui": {"visibility": ["app"]}},
            "inputSchema": {"type": "object", "properties": {k: {"type": "string"} for k in keys},
                            "required": list(keys), "additionalProperties": False}}


TOOLS = [
    tool("export_choices", "读取当前容器的可导出账号和支持的备份类型。"),
    tool("export_current", "选择一个本机账号，可附带设备配置。", "source", "selection"),
    tool("export_status", "查看账号登录数据的导出进度。"),
    tool("restore_disk", "从本机选择加密磁盘备份，恢复为独立容器。"),
    tool("profile_status", "检查独立容器的创建或恢复进度。"),
    tool("export_package", "使用本机系统窗口加密导出轻量包或备份已停止环境的磁盘。", "source"),
    tool("backup_status", "查看本机磁盘备份进度。"),
    tool("migrate_device", "在无账号的本机环境应用设备信息并重启。", "preview"),
    tool("migration_status", "确认本机设备迁移及重启结果。", "preview"),
    tool("preview_package", "选择本地环境包，在系统对话框输入密码并预览可导入的设置。"),
    tool("cancel_preview", "清除上一次预览的环境数据。"),
    tool("use_local_network", "跳过包内出口，使用本机线路并检查网络。", "preview"),
    tool("prepare_network", "准备包内出口，先在工作台配置中转并检查网络。", "preview"),
    tool("import_here", "网络就绪后，恢复包内浏览器登录态及 Claude Code、Desktop 授权。", "preview", "label"),
    tool("create_profile", "为已预览的设置创建独立本地环境配置。", "preview", "label"),
    tool("list_profiles", "列出此插件导入的环境。"),
    tool("open_profile", "在独立应用窗口中打开已导入的环境。", "id"),
]

# This terminal flow targets local Mac shares with identical paths on both sides.
if sys.platform == "darwin":
    TOOLS.append(tool("session_fork_command", "生成在 Mac 终端中分叉一份 Claude Code 会话的命令。"))


VERSION = json.loads((HERE / "plugin.json").read_bytes())["version"]


def diagnostic(profile, name, exc):
    # Use a closed set of fields. Exceptions, paths, command arguments, API
    # messages and stdout/stderr may contain passwords or account data.
    tool_name = next((t["name"] for t in TOOLS if t["name"] == name), "unknown")
    fields = {"operation": getattr(exc, "operation", tool_name), "type": type(exc).__name__}
    frame = exc.__traceback__
    while frame:
        code = frame.tb_frame.f_code
        path = Path(code.co_filename)
        if path.parent == HERE:
            fields["location"] = f"{path.name}:{frame.tb_lineno}"
        frame = frame.tb_next
    for key in ("winerror", "errno", "returncode", "http"):
        value = getattr(exc, key, None)
        if type(value) is int:
            fields[key] = value
    if isinstance(exc, current.AgentFailure):
        fields["code"] = exc.code
    if isinstance(exc, KeyError) and exc.args and exc.args[0] in (
            "proxy_import", "source_id", "skipped", "imported", "sources", "nodes", "id", "config_path", "data"):
        fields["missing"] = exc.args[0]
    record = dict(fields, tool=tool_name, version=VERSION, platform=sys.platform,
                  python=sys.version.split()[0], timestamp=int(time.time()))
    detail = " · ".join(f"{key}={value}" for key, value in fields.items())
    try:
        current.save_receipt(profile / "environment-import-error.json", record)
    except OSError:
        pass  # The inline diagnostic remains available on read-only profiles.
    return detail


def capture_account(profile, identifier, account, summary):
    data = current.export_account(profile, identifier, account)
    auth, _ = authorizations(data)
    if any(auth[k + '_auth_status'] == 'unsupported' for k in ('code', 'desktop')):
        raise ImportFailure('本机客户端授权未能完整读取，未导出。请检查账号后重试。')
    summary.update(browser=bool(data.get('browserState', {}).get('files')),
                   code=bool(auth['code_auth']), desktop=bool(auth['desktop_auth']))
    if not any(summary.values()):
        raise ImportFailure('本机账号没有可导出的登录数据，请先完成登录。')
    return data


class Importer:
    def __init__(self, root):
        self.root = root
        self.backup = None
        self.preview = None
        self.pending = None
        self.export_job = None
        self.selections = {}
        self.pool = ThreadPoolExecutor(max_workers=1)

    def capabilities(self):
        return native.capabilities(self.root.parent)

    def call(self, name, args):
        if name == "session_fork_command" and sys.platform == "darwin":
            import shlex
            from session_fork import installation
            cli, _ = native.binaries()
            command = [sys.executable, "-I", "-B", str(HERE / "session_fork.py"), str(cli), installation(cli)]
            if not all(part.isprintable() for part in command):
                raise ImportFailure("无法生成单行命令，请检查安装路径。")
            return {"command": shlex.join(command)}
        if name == 'export_status':
            if not self.export_job:
                raise ImportFailure('未找到账号导出任务，请核对保存文件。')
            if not self.export_job.done():
                return {'running': True}
            task, self.export_job = self.export_job, None
            return dict(task.result(), running=False)
        if name == "profile_status":
            if not self.pending:
                raise ImportFailure("请从独立环境列表核对恢复结果。")
            if not self.pending.done():
                return {"running": True}
            task, self.pending = self.pending, None
            return {"running": False, "profile": task.result()}
        if name == "export_choices":
            if (self.root.parent / "claude-accounts.json").exists() and current.agent(self.root.parent, "call", "status").get("account_locked"):
                raise ImportFailure("请先解锁当前环境。")
            self.selections = {secrets.token_hex(12): (identifier, account)
                               for identifier, account in current.portable_accounts(self.root.parent).items()}
            return {"accounts": [{"selection": token, "label": account["displayName"], "email": account["email"]}
                                 for token, (_, account) in self.selections.items()], **self.capabilities()}
        if name == "export_current":
            if self.export_job:
                raise ImportFailure('账号导出任务尚未结束，请先查看导出结果。')
            if args["source"] not in ("local", "local_device") or args["selection"] not in self.selections:
                raise ImportFailure("请重新选择本机账号。")
            identifier, account = self.selections[args["selection"]]
            if current.agent(self.root.parent, "call", "status").get("account_locked") or current.portable_accounts(self.root.parent).get(identifier) != account:
                raise ImportFailure("账号信息已变化，请解锁后重新选择。")
            summary = {}
            def capture():
                return capture_account(self.root.parent, identifier, account, summary)
            def save():
                return {"cancelled": not native.export(self.root.parent, args["source"], account, capture=capture),
                        "included": summary}
            self.export_job = self.pool.submit(save)
            return {'running': True}
        if name in ("restore_disk", "create_profile") and self.pending:
            if not self.pending.done():
                raise ImportFailure("容器任务仍在运行，请稍后从独立环境列表查看。")
            task, self.pending = self.pending, None
            task.result()
        if name == "restore_disk":
            if not self.capabilities().get("restore"):
                raise ImportFailure("整盘恢复需要支持恢复的新版 Cage。")
            request = native.select_restore()
            if not request:
                return {"cancelled": True}
            self.pending = self.pool.submit(profiles.restore_disk, self.root, request)
            return {"running": True}
        if name == "export_package":
            if self.backup is not None and self.backup.poll() is None:
                raise ImportFailure("磁盘备份仍在进行中。")
            result = native.export(self.root.parent, args["source"])
            if result is None:
                return {"cancelled": True}
            if result is True:
                return {"running": False}
            self.backup = result
            return {"running": True}
        if name == "backup_status":
            if not self.backup:
                raise ImportFailure("未找到备份任务，请核对保存位置。")
            if self.backup.poll() is None:
                return {"running": True}
            proc, self.backup = self.backup, None
            with proc.stdout:
                if proc.returncode or json.loads(proc.stdout.read()).get("backed_up") is not True:
                    raise ImportFailure("备份未完成，请确认环境已停止、应用支持磁盘备份且目标磁盘空间充足。")
            return {"running": False}
        if name == "preview_package":
            self.preview = None
            settings = native.select()
            if not settings:
                return {"cancelled": True}
            if settings.get('browser_state') and current.agent(self.root.parent, 'call', 'status').get('portable_browser_state') != 1:
                raise ImportFailure('当前 Cage 尚不支持完整浏览器登录态恢复，请先更新 Cage 再导入。')
            caps = self.capabilities() if settings["migration"] else {}
            settings["legacy"] = bool(caps.get("legacy"))
            token = secrets.token_hex(12)
            self.preview = token, settings
            fields = ("label", "email", "plan", "organization", "width", "height", "session_count", "expired_count",
                      "duplicate_count", "desktop_session", "code_present", "line", "needs_front",
                      "code_auth_status", "desktop_auth_status", "country", "timezone", "device_only")
            return dict({k: settings[k] for k in fields}, preview=token, **preview_sessions(settings),
                        browser_state_present=bool(settings.get('browser_state')),
                        has_device=bool(settings["migration"]),
                        legacy=settings["legacy"], can_overwrite=bool(caps.get("migration")) and current.empty_environment(self.root.parent),
                        can_replace=bool(settings["node"]), cookie_count=len(settings["cookies"]),
                        code_auth_present=bool(settings.get("code_auth")), desktop_auth_present=bool(settings.get("desktop_auth")))
        if name == "cancel_preview":
            self.preview = None
            return {"cancelled": True}
        if name in ("migrate_device", "migration_status", "prepare_network", "use_local_network", "import_here", "create_profile"):
            if not self.preview or args.get("preview") != self.preview[0]:
                raise ImportFailure("预览已失效，请重新选择环境包。")
            settings = self.preview[1]
            if name == "create_profile":
                if settings["legacy"]:
                    self.pending = self.pool.submit(profiles.create, self.root, settings, args.get("label"))
                    self.preview = None
                    return {"running": True}
                record = profiles.create(self.root, settings, args.get("label"))
                self.preview = None
                return record
            if name == "migrate_device":
                if settings["legacy"]:
                    raise ImportFailure("当前版本仅支持新建独立容器。")
                return current.migrate(self.root.parent, settings)
            if name == "migration_status":
                status = current.migration_status(self.root.parent, settings)
                if settings["device_only"] and not status["running"]:
                    self.preview = None
                return status
            if settings["device_only"] and (name == "import_here" or not current.empty_environment(self.root.parent)):
                raise ImportFailure("此包仅含设备，请新建独立容器或选择空环境。")
            if name == "import_here" and settings.get("device_job") and not settings.get("device_ready"):
                raise ImportFailure("请先完成设备迁移。")
            if name == "use_local_network":
                settings.update(local_network=True, network_prepared=True, network_node="")
                return {"exit_node_id": ""}
            if name == "prepare_network":
                return current.prepare_network(self.root.parent, settings)
            record = current.create(self.root.parent, settings, args.get("label"))
            self.preview = None
            return record
        if name == "list_profiles":
            return {"profiles": profiles.recent(self.root)}
        if name == "open_profile":
            record = profiles.entry(self.root, args.get("id"))
            if not record:
                raise ImportFailure("未找到导入的环境，请检查存储目录。")
            native.start(self.root / record["id"])
            return {"started": True}
        raise ImportFailure("未知操作。")

    def respond(self, method, params):
        if method == "initialize":
            return {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                    "serverInfo": {"name": "environment-import", "version": VERSION}}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method != "tools/call":
            return None
        try:
            data = self.call(params.get("name"), params.get("arguments", {}))
            return {"structuredContent": data, "content": [{"type": "text", "text": "完成"}]}
        except ImportFailure as e:
            message = str(e)
            if isinstance(e, current.AgentFailure):
                message += " " + diagnostic(self.root.parent, params.get("name"), e)
        except Exception as e:
            if isinstance(e, subprocess.TimeoutExpired):
                message = "操作超时，请检查工作台任务状态。"
            elif params.get("name") == "prepare_network":
                message = "包内线路准备失败。可取消勾选「使用包内出口」并检查本机线路。"
            else:
                message = "操作未完成。"
            message += " " + diagnostic(self.root.parent, params.get("name"), e)
        return {"isError": True, "content": [{"type": "text", "text": message}]}


def main():
    if HERE.parent.name != "plugins":
        raise SystemExit("请将插件安装到 plugins 目录。")
    importer = Importer(HERE.parent.parent / "imports")
    for line in sys.stdin.buffer:
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict) or "id" not in msg:
                continue
            result = importer.respond(msg["method"], msg.get("params", {}))
            reply = {"jsonrpc": "2.0", "id": msg["id"]}
            if result is None:
                reply["error"] = {"code": -32601, "message": "Method not found"}
            else:
                reply["result"] = result
            print(json.dumps(reply), flush=True)
        except (ValueError, KeyError, TypeError):
            continue


if __name__ == "__main__":
    main()
