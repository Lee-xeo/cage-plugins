"""Private, one-shot desktop transfer. No package or key goes through a page tool."""
import json
from pathlib import Path
import secrets
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from bundle import ImportFailure, pack, unpack
import current
from server import capture_account


def prepare(profile, selection):
    identifier = selection["id"]
    account = current.portable_accounts(profile).get(identifier)
    if not account or account["email"] != selection["email"]:
        raise ImportFailure("本机账号已变化，请重新选择。")
    summary = {}
    payload = capture_account(profile, identifier, account, summary)
    summary["label"] = account["displayName"]
    payload.update(bundleVersion=1, deviceOnly=False)
    password = secrets.token_urlsafe(32)
    raw = pack(payload, password)
    unpack(raw, password)
    return {"summary": summary, "transfer": {"package": raw.decode(), "password": password}}


def receive(profile, transfer):
    settings = unpack(transfer["package"], transfer["password"])
    if settings["node"] or settings["migration"] or settings["device_only"] or not any(
            settings.get(k) for k in ("browser_state", "cookies", "code_auth", "desktop_auth")):
        raise ImportFailure("SSH 导入只接受本机账号数据。")
    if settings.get("browser_state") and current.agent(profile, "call", "status").get("portable_browser_state") != 1:
        raise ImportFailure("请先更新远端 Cage，再导入浏览器数据。")
    # The desktop confirmed this host's own network. create checks it again
    # under the import lock, before creating an account.
    settings.update(local_network=True, network_prepared=True, network_node="")
    return current.create(profile, settings, settings["label"])


if __name__ == "__main__":
    try:
        operation = {"prepare": prepare, "receive": receive}[sys.argv[1]]
        result = operation(HERE.parent.parent, json.load(sys.stdin.buffer))
    except ImportFailure as exc:
        result = {"error": str(exc)}
    except Exception:
        result = {"error": "迁移未完成，请检查两端的容器状态和插件版本。"}
    print(json.dumps(result))
