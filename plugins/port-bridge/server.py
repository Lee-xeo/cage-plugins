"""Page-only MCP server, following the workbench's environment-import plugin."""
import asyncio
import json
import os
from pathlib import Path
import signal
import stat
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from rules import Rules
from forward import BridgeError, TunnelStopError, diagnostic, resolve, probe, start, stop


def tool(name, description, fields):
    return {"name": name, "description": description, "_meta": {"ui": {"visibility": ["app"]}},
            "inputSchema": {"type": "object", "properties": {k: {"type": v} for k, v in fields.items()},
                            "required": list(fields), "additionalProperties": False}}


KEY = {"id": "string"}
FIELDS = dict(KEY, name="string", direction="string", service="integer", access="integer", auto="boolean")
TOOLS = [
    tool("list_rules", "列出本工作台的映射和实时状态。", {}),
    tool("save_rule", "保存一条未启用的映射。", FIELDS),
    tool("check_ports", "预检指定端口的可用性。", FIELDS),
    tool("start_rule", "启用选定映射。", KEY),
    tool("stop_rule", "停止选定映射并记住停用状态。", KEY),
    tool("check_rule", "检查选定映射两端的端口。", KEY),
    tool("delete_rule", "删除已停用的映射。", KEY),
]


class Manager:
    def __init__(self, profile):
        self.profile = profile
        self.rules = Rules(profile)
        self.jobs = {}
        self.pending = {}
        self.errors = {}
        self.checks = {}
        self.limit = asyncio.Semaphore(3)

    def restore(self):
        for key, row in self.rules.items.items():
            if row["enabled"] and row["auto"]:
                self.launch(key)

    def launch(self, key):
        self.errors.pop(key, None)
        self.checks.pop(key, None)
        self.pending[key] = asyncio.create_task(self.open(key))

    async def open(self, key):
        try:
            async with self.limit:
                row = self.rules.items[key]
                target = await resolve(self.profile)
                check = await probe(target, row, False)
                self.checks[key] = check
                if check["access"] != "free":
                    raise BridgeError({"busy": "访问端口已被占用，请换一个端口。",
                                       "denied": "没有绑定此端口的权限，请改用其他端口。"}
                                      .get(check["access"], "无法确认访问端口可用，请检查环境连接。"))
                proc = await start(target, row)
                if not row["enabled"]:
                    try:
                        self.rules.enable(key, True)
                    except OSError:
                        await stop(proc)
                        raise
                self.jobs[key] = proc
                self.checks[key] = {"service": check["service"], "access": "listening"}
        except BridgeError as exc:
            diagnostic("start_rule", exc)
            if isinstance(exc, TunnelStopError):
                self.jobs[key] = exc.proc
            self.errors[key] = str(exc)
        except OSError as exc:
            diagnostic("start_rule", exc)
            self.errors[key] = "无法启动转发或保存状态，请检查本机程序和配置目录权限。"
        finally:
            self.pending.pop(key, None)

    def state(self, key):
        if key in self.pending:
            return "starting"
        if key in self.jobs:
            if self.jobs[key].returncode is None:
                return "running"
            self.jobs.pop(key)
            self.checks.pop(key, None)
            self.errors[key] = "SSH 会话已断开，恢复环境后请重新启用。"
        return "error" if key in self.errors else "stopped"

    def snapshot(self):
        rows = []
        for key, rule in self.rules.items.items():
            rows.append(dict(rule, state=self.state(key), error=self.errors.get(key),
                             check=self.checks.get(key)))
        return {"rules": rows}

    async def call(self, name, args):
        if name == "list_rules":
            return self.snapshot()
        key = args.get("id", "")
        if not isinstance(key, str) or (key and key not in self.rules.items):
            raise ValueError("映射已变化，请刷新。")
        state = self.state(key)
        active = state in ("starting", "running")
        if name in ("save_rule", "delete_rule", "check_ports", "start_rule") and active:
            raise ValueError("请先停用该映射。")
        if name == "save_rule":
            saved = self.rules.save(args)
            self.errors.pop(key, None)
            self.checks.pop(key, None)
            return dict(self.snapshot(), saved=saved["id"])
        if name == "check_ports":
            row = self.rules.draft(args)
            return await probe(await resolve(self.profile), row, False)
        if not key:
            raise ValueError("请选择一条映射。")
        if name == "check_rule":
            if state == "starting":
                raise ValueError("正在启动，请稍后检查。")
            self.checks.pop(key, None)
            row = self.rules.items[key]
            check = await probe(await resolve(self.profile), row, active)
            if self.rules.items.get(key) is not row or state != self.state(key):
                raise ValueError("映射状态已变化，请重新检查。")
            self.checks[key] = check
            return check
        if name == "start_rule":
            self.launch(key)
        elif name in ("stop_rule", "delete_rule"):
            if name == "delete_rule":
                self.rules.delete(key)
            else:
                if key in self.pending:
                    task = self.pending[key]
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    self.pending.pop(key, None)
                    if key in self.errors:
                        raise BridgeError(self.errors[key])
                if key in self.jobs:
                    try:
                        await stop(self.jobs[key])
                    except TunnelStopError as exc:
                        self.errors[key] = str(exc)
                        raise
                    self.jobs.pop(key)
                self.checks.pop(key, None)
                if self.rules.items[key]["enabled"]:
                    try:
                        self.rules.enable(key, False)
                    except OSError as exc:
                        warning = "当前转发已停止，但未能保存停用状态。"
                        if self.rules.items[key]["auto"]:
                            warning += "下次加载仍将自动启动。请检查磁盘和目录权限后再次点停用。"
                        self.errors[key] = warning
                        raise ValueError(warning) from exc
            self.checks.pop(key, None)
            self.errors.pop(key, None)
        else:
            raise ValueError("未知操作。")
        return self.snapshot()

    async def close(self):
        pending = list(self.pending.values())
        for task in pending:
            task.cancel()
        results = await asyncio.gather(*pending, *(stop(p) for p in self.jobs.values()),
                                       return_exceptions=True)
        for error in results:
            if isinstance(error, Exception):
                diagnostic("close", error)
        self.jobs.clear()


async def reply_tool(manager, installed, params, answer):
    try:
        if not installed:
            raise ValueError("请在本机工作台安装插件后使用。")
        if not manager:
            raise ValueError("无法读取 port-bridge/rules.json，已保留原件。请修复后重新加载插件。")
        data = await manager.call(params["name"], params["arguments"])
        result = {"structuredContent": data, "content": [{"type": "text", "text": "完成"}]}
    except (ValueError, BridgeError, OSError, KeyError, TypeError, AttributeError) as exc:
        if isinstance(exc, (BridgeError, OSError)) or exc.__cause__:
            diagnostic("page_call", exc)
        message = str(exc) if isinstance(exc, (ValueError, BridgeError)) else "操作失败，请检查参数、配置目录权限和本机环境。"
        result = {"isError": True, "content": [{"type": "text", "text": message}]}
    print(json.dumps(dict(answer, result=result)), flush=True)


def rpc_error(code, message, request_id=None):
    print(json.dumps({"jsonrpc": "2.0", "id": request_id,
                      "error": {"code": code, "message": message}}), flush=True)


async def main():
    # The draft validator performs initialize/tools/list outside the installation.
    installed = HERE.parent.name == "plugins"
    try:
        manager = Manager(HERE.parent.parent) if installed else None
    except (OSError, ValueError, RecursionError) as exc:
        diagnostic("load_rules", exc)
        manager = None
    restored = False
    checks = set()
    loop = asyncio.get_running_loop()
    owner = asyncio.current_task()
    stopping = False
    transport = None

    def shutdown():
        nonlocal stopping
        if not stopping:
            stopping = True
            owner.cancel()

    try:
        if os.name == "posix":
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, shutdown)
            # A blocked executor readline would keep asyncio.run alive after cancellation.
            mode = os.fstat(sys.stdin.fileno()).st_mode
            if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or sys.stdin.isatty():
                reader = asyncio.StreamReader(limit=1024 * 1024)
                transport, _ = await loop.connect_read_pipe(
                    lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
        while True:
            try:
                if transport:
                    # Discard an oversized message through its newline. Never run its tail.
                    oversized = False
                    while True:
                        try:
                            line = await reader.readuntil()
                            break
                        except asyncio.LimitOverrunError as exc:
                            oversized = True
                            await reader.readexactly(exc.consumed)
                        except asyncio.IncompleteReadError as exc:
                            line = exc.partial
                            break
                    if oversized:
                        rpc_error(-32700, "Parse error")
                        continue
                else:
                    line = await asyncio.to_thread(sys.stdin.buffer.readline)
                if not line:
                    break
                msg = json.loads(line)
            except (ValueError, RecursionError):
                rpc_error(-32700, "Parse error")
                continue
            if (not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0"
                    or not isinstance(msg.get("method"), str) or not msg["method"]
                    or ("id" in msg and type(msg["id"]) not in (int, str))):
                rpc_error(-32600, "Invalid request")
                continue
            if "id" not in msg:
                continue
            method, params = msg["method"], msg.get("params", {})
            if (not isinstance(params, dict)
                    or (method == "initialize" and (not isinstance(params.get("protocolVersion"), str)
                                                    or not params["protocolVersion"]))
                    or (method == "tools/call" and (not isinstance(params.get("name"), str)
                                                    or not params["name"]
                                                    or not isinstance(params.get("arguments"), dict)))):
                rpc_error(-32602, "Invalid params", msg["id"])
                continue
            answer = {"jsonrpc": "2.0", "id": msg["id"]}
            if method == "initialize":
                result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                          "serverInfo": {"name": "port-bridge", "version": "0.1.6"}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
                if manager and not restored:
                    restored = True
                    manager.restore()
            elif method == "tools/call":
                # Keep reading stdin during probes so a plugin unload can close
                # even a busy tunnel within the workbench's two-second deadline.
                if params.get("name") in ("check_ports", "check_rule"):
                    task = asyncio.create_task(reply_tool(manager, installed, params, answer))
                    checks.add(task)
                    task.add_done_callback(checks.discard)
                else:
                    await reply_tool(manager, installed, params, answer)
                continue
            else:
                rpc_error(-32601, "Method not found", msg["id"])
                continue
            answer["result"] = result
            print(json.dumps(answer), flush=True)
    except asyncio.CancelledError:
        if not stopping:
            raise
    finally:
        stopping = True
        if transport:
            transport.close()
        outstanding = list(checks)
        for task in outstanding:
            task.cancel()
        if manager:
            await manager.close()
        await asyncio.gather(*outstanding, return_exceptions=True)
        if os.name == "posix":
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(sig)


if __name__ == "__main__":
    asyncio.run(main())
