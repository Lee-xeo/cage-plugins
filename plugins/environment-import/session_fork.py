"""Opt-in foreground CLI for one local, already shared macOS project."""
from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import uuid

HERE = Path(__file__).resolve().parent
PROFILE = HERE.parent.parent
sys.path.insert(0, str(HERE))
from bundle import ImportFailure
import current
import native
from session_history import (CHANGED, FORMAT, HistoryError, configuration, operation,
                             project_history, require, signature, valid_id)


def installation(cli):
    stat = cli.stat()
    return f"{stat.st_dev}-{stat.st_ino}-{HERE.stat().st_ino}"


def choose(label, choices):
    require(choices, f"没有可选的{label}。")
    print(label)
    for number, text in enumerate(choices.values(), 1):
        require(text.isprintable(), CHANGED)
        print(f"  {number}. {text}")
    answer = input("输入序号，回车取消 > ").strip()
    if not answer:
        raise EOFError
    require(answer.isdecimal() and 1 <= int(answer) <= len(choices), "序号无效。")
    return list(choices)[int(answer) - 1]


def state(cli, importing):
    status = current.run_agent(PROFILE, ["call", "status"], cli=cli)
    require(status.get("local_vm_storage") and status.get("ready") and status.get("vm_running")
            and not status.get("account_locked"), "请启动并解锁本机完整版 Cage。")
    result = current.run_agent(PROFILE, ["request", "GET", "/api/host-tools"], cli=cli)
    tools = result["body"]
    require(result["http_status"] == 200 and Path(tools["directory"]).resolve() == HERE.parent and
            any(item["name"] == "environment-import" and item["enabled"] and item["loaded"]
                for item in tools["plugins"]), "请从已启用的容器迁移插件重新复制命令。")
    owners = {folder: group["workspace"] for group in status["project_groups"] for folder in group["folders"]}
    folders = {}
    for path in status["projects"]:
        folder = Path(path)
        if (folder.is_absolute() and folder.is_dir() and folder.resolve() == folder
                and Path("/run/client-projects") not in [folder, *folder.parents]
                and Path(status["environment_directory"]) not in [folder, *folder.parents]):
            folders[path] = owners.get(path, path)
    cards = current.portable_accounts(PROFILE, code=True)
    ready = {key: item for key, item in cards.items()
             if item["_code"] and item["_status"] == "ready" and item["email"].strip()}
    # A login change can leave several cards pointing to the same default history.
    # The target runner verifies its current login. Old transcripts have no such proof.
    slots = Counter(card["_code"] for card in (ready if importing else cards).values())
    accounts = {key: item for key, item in ready.items() if slots[item["_code"]] == 1}
    return folders, accounts


@contextmanager
def in_environment(cli, request):
    # Only this installed, fixed-length program is code. History travels on stdin.
    program = (HERE / "session_history.py").read_bytes()
    loader = f"import sys; exec(compile(sys.stdin.buffer.read({len(program)}), 'session_history.py', 'exec'))"
    args = [cli, "run", "--here", "python3", "-I", "-B", "-c", loader]
    with subprocess.Popen(args, cwd=request["project"], env=native.environment(PROFILE),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            process.stdin.write(program + json.dumps(request).encode() + b"\n")
            process.stdin.flush()
            require(select.select([process.stdout], [], [], 60)[0], "本机环境未响应。")
            line = process.stdout.readline()
            require(line, "无法连接所选共享项目，请检查环境状态。")
            result = json.loads(line)
            if "error" in result:
                raise HistoryError(result["error"] if result["error"].isprintable() else FORMAT)
            yield result
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                raise
        require(not process.returncode, "本机环境连接中断，请检查目标会话。")


def main(cage_path, token):
    require(sys.platform == "darwin" and sys.stdin.isatty() and sys.stdout.isatty(), "请在 Mac 终端中运行。")
    # PATH may point at the npm launcher instead of the workbench executable.
    claude_path = shutil.which("claude")
    require(claude_path, "请先安装原生 claude 命令。")
    cli, claude = Path(cage_path), Path(claude_path).absolute()
    require(cli.is_absolute() and installation(cli) == token and not cli.samefile(claude),
            "终端命令与当前安装不匹配，请检查后重新复制。")
    importing = choose("分叉方向", {True: "Mac → Cage", False: "Cage → Mac"})
    folders, accounts = state(cli, importing)
    project = choose("共享项目文件夹", {p: p for p in folders})
    directory = Path(project).stat()
    excluded = sorted(path for path, owner in folders.items() if owner != folders[project] and Path(project) in Path(path).parents)
    require(accounts, "请检查 Claude Code 登录状态。多个账号共用的历史目录无法确认会话归属。")
    labels = {key: f"{item['displayName']} · {item['email']} · {key}" for key, item in accounts.items()}
    key = choose("Cage 目标账号" if importing else "Cage 源账号", labels)
    account = accounts[key]
    sid = input("源 Claude Code 会话 ID（请先退出源会话）> ").strip().lower()
    require(valid_id(sid), "请使用原生会话 UUID。")
    new = str(uuid.uuid4())
    require(new != sid, CHANGED)

    def recheck():
        require(installation(cli) == token, CHANGED)
        latest, cards = state(cli, importing)
        require(latest == folders and cards.get(key) == account
                and os.path.samestat(directory, Path(project).stat()), CHANGED)

    def run(guest, action, session, **kwargs):
        request = dict(action=action, slot=account["_code"] if guest else "", sid=session,
                       project=project, excluded=excluded, **kwargs)
        return in_environment(cli, request) if guest else operation(**request)

    recheck()
    with run(importing, "target", new) as target, run(not importing, "source", sid) as source:
        mac = f"Mac · {configuration('')}"
        cage = f"Cage · {labels[key]}"
        require(mac.isprintable(), CHANGED)
        print(f"\n{mac if importing else cage} → {cage if importing else mac}")
        print(f"项目  {project}\n源会话  {sid}（{source['count']} 条）\n新会话  {new}")
        print("对话、工具输入和结果可能含敏感文本，确认后将跨环境复制。")
        print("目标使用自己的配置和授权，附件、回退点和任务不会迁移。")
        if input("输入 yes 分叉并打开，其他输入取消 > ").strip() != "yes":
            raise EOFError
    recheck()
    with run(not importing, "source", sid, expected=source["stamp"]) as confirmed:
        data = project_history(confirmed["data"].encode(), sid, project, excluded)
    with run(importing, "stage", new, data=data.decode(), identity=target["identity"]) as staged:
        recheck()
        command = [cli, "account", "run", key, "--"] if importing else [claude]
        command.extend(["--resume", staged["path"], "--fork-session", "--session-id", new])
        print("请在目标会话中继续对话。若直接退出，Claude Code 可能不会保存副本。", flush=True)
        result = subprocess.run(command, cwd=project, env=native.environment(PROFILE) if importing else None)
    require(not result.returncode, "目标命令未正常结束，请用新会话 ID 检查保存情况。")
    with run(not importing, "original", sid) as original:
        require(original["stamp"] == source["stamp"], "源会话已变化，请分别检查两份记录。")
    with run(importing, "verify", new, count=source["count"], identity=target["identity"]) as saved:
        require(saved["signature"] == signature(data), "未确认副本保留了全部对话，请检查新会话。")
    print(f"已核对新会话 {new}，源记录未变。")


if __name__ == "__main__":
    try:
        main(sys.argv[1], sys.argv[2])
    except (KeyboardInterrupt, EOFError):
        sys.exit("已取消。")
    except (HistoryError, ImportFailure) as exc:
        sys.exit(str(exc))
    except (OSError, subprocess.SubprocessError):
        sys.exit("未完成，请检查项目、终端命令及本机环境。")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        sys.exit(FORMAT)
