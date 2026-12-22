"""App-only MCP server. Only the native picker selects a package."""
import json
from pathlib import Path
import secrets
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from bundle import ImportFailure
import native
import profiles
import current


def tool(name, description, *keys):
    return {"name": name, "description": description, "_meta": {"ui": {"visibility": ["app"]}},
            "inputSchema": {"type": "object", "properties": {k: {"type": "string"} for k in keys},
                            "required": list(keys), "additionalProperties": False}}


TOOLS = [
    tool("preview_package", "选择本地环境包，在系统对话框输入密码并预览可导入的设置。"),
    tool("cancel_preview", "清除上一次预览的环境数据。"),
    tool("prepare_network", "准备包内出口，先在工作台配置中转并检查网络。", "preview"),
    tool("import_here", "网络就绪后，恢复包内浏览器登录态及 Claude Code、Desktop 授权。", "preview", "label"),
    tool("create_profile", "为已预览的设置创建独立本地环境配置。", "preview", "label"),
    tool("list_profiles", "列出此插件导入的环境。"),
    tool("open_profile", "在独立应用窗口中打开已导入的环境。", "id"),
]


class Importer:
    def __init__(self, root):
        self.root = root
        self.preview = None

    def call(self, name, args):
        if name == "preview_package":
            self.preview = None
            settings = native.select()
            if not settings:
                return {"cancelled": True}
            token = secrets.token_hex(12)
            self.preview = token, settings
            fields = ("label", "email", "plan", "width", "height", "session_count", "expired_count",
                      "duplicate_count", "web_session", "desktop_session", "code_present", "line", "needs_front",
                      "code_auth_status", "desktop_auth_status")
            return dict({k: settings[k] for k in fields}, preview=token,
                        can_replace=bool(settings["node"]), cookie_count=len(settings["cookies"]),
                        code_auth_present=bool(settings.get("code_auth")), desktop_auth_present=bool(settings.get("desktop_auth")))
        if name == "cancel_preview":
            self.preview = None
            return {"cancelled": True}
        if name == "prepare_network":
            if not self.preview or args.get("preview") != self.preview[0]:
                raise ImportFailure("预览已失效，请重新选择环境包。")
            return current.prepare_network(self.root.parent, self.preview[1])
        if name in ("create_profile", "import_here"):
            if not self.preview or args.get("preview") != self.preview[0]:
                raise ImportFailure("预览已失效，请重新选择环境包。")
            if name == "import_here":
                record = current.create(self.root.parent, self.preview[1], args.get("label"))
            else:
                record = profiles.create(self.root, self.preview[1], args.get("label"))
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
                    "serverInfo": {"name": "environment-import", "version": "0.6.1"}}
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
        except subprocess.TimeoutExpired:
            message = "操作超时，请重新选择环境包。"
        except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError, AttributeError):
            message = "无法完成操作，请检查文件、应用安装位置和本机目录权限。"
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
