"""Read one closed CLI transcript. Also sent as a fixed program to the local environment."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


class HistoryError(Exception):
    pass


FORMAT = "无法完整恢复这份记录。仅支持未压缩的单条主线、文字和已完成的文字工具结果。"
BUSY = "源端仍有会话、后台任务或待处理的消息。请先让任务结束并退出源端 Claude Code。"
CHANGED = "项目、账号目录或会话已变化，请重新选择。"
# Snapshots can contain copies of tool requests and authorization decisions.
METADATA = {"api-request", "api-request-blob", "api-request-route", "api-request-shape",
            "atis-latch", "cost-state", "last-prompt", "mode", "permission-mode", "tools-used", "file-history-snapshot",
            "custom-title", "agent-name", "agent-color", "tag", "ai-title"}
# Interactive Claude Code also records tool catalogs and session settings on the parent chain.
ENVIRONMENT_ATTACHMENTS = {"environment", "model", "session_context", "date", "prompt_snapshot",
                           "deferred_tools_delta", "agent_listing_delta", "skill_listing", "auto_mode",
                           "remote_session_change"}


def require(condition, message=FORMAT):
    if not condition:
        raise HistoryError(message)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value)


def text_block(block):
    require(block.get("type") == "text" and isinstance(block.get("text"), str))
    return {"type": "text", "text": block["text"]}


def message_for(role, message, pending, seen):
    require(message.get("role") == role)
    content = message["content"]
    require(content and isinstance(content, (str, list)))
    clean = {k: message[k] for k in ("id", "type", "role", "model", "stop_reason") if k in message}
    require(all(x is None or isinstance(x, str) for x in clean.values()))
    if isinstance(content, str):
        require(not pending, BUSY)
        return dict(clean, content=content)
    blocks = []
    for block in content:
        kind = block["type"]
        if kind == "tool_use" and role == "assistant":
            key = block["id"]
            require(isinstance(key, str) and key and key not in seen and isinstance(block["name"], str)
                    and block["name"] and isinstance(block["input"], dict))
            pending.add(key)
            seen.add(key)
            blocks.append(dict(type=kind, id=key, name=block["name"], input=block["input"]))
        elif kind == "tool_result" and role == "user":
            key, result = block["tool_use_id"], block["content"]
            require(key in pending and isinstance(result, (str, list)))
            pending.remove(key)
            if isinstance(result, list):
                result = [text_block(part) for part in result]
            item = dict(type=kind, tool_use_id=key, content=result)
            if "is_error" in block:
                require(isinstance(block["is_error"], bool))
                item["is_error"] = block["is_error"]
            blocks.append(item)
        else:
            require(not pending or role == "assistant", BUSY)
            blocks.append(text_block(block))
    return dict(clean, content=blocks)


def project_history(raw, session_id, project, excluded=(), *, verify_prefix=None):
    """Keep a continuous conversation, reconnecting parents across omitted metadata."""
    require(valid_id(session_id) and raw.endswith(b"\n"))
    root = Path(project)
    excluded = {Path(path) for path in excluded}
    links, previous, rows = {None: None}, None, []
    pending, seen, queued = set(), set(), 0
    for line in raw.splitlines():
        row = json.loads(line)
        if row.get("isSidechain") is True:
            continue
        kind = row["type"]
        require(row.get("sessionId", session_id) == session_id, CHANGED)
        if "cwd" in row:
            cwd = Path(row["cwd"])
            require(cwd.is_absolute() and ".." not in cwd.parts, CHANGED)
            cwd = cwd.resolve()
            require((cwd == root or root in cwd.parents) and not excluded.intersection([cwd, *cwd.parents]),
                    "会话中有目录不属于所选共享项目。")
        if kind in METADATA:
            continue
        if kind == "queue-operation":
            op = row["operation"]
            require(op in ("enqueue", "dequeue") and (op == "enqueue" or queued), BUSY)
            queued += 1 if op == "enqueue" else -1
            continue
        require(kind in ("user", "assistant", "attachment", "system"))
        key, parent = row["uuid"], row["parentUuid"]
        require(valid_id(key) and key not in links and parent in links and links[parent] == previous)
        require(row.get("sessionId") and "cwd" in row, CHANGED)
        if kind in ("attachment", "system"):
            if kind == "attachment":
                require(row["attachment"]["type"] in ENVIRONMENT_ATTACHMENTS)
            else:
                require(row.get("subtype") in ("turn_duration", "stop_hook_summary"))
            links[key] = previous
            continue
        require(rows or kind == "user")
        require(not any(row.get(flag) for flag in ("isMeta", "isCompactSummary", "isApiErrorMessage", "logicalParentUuid")))
        require(isinstance(row["timestamp"], str) and row["timestamp"])
        msg = message_for(kind, row["message"], pending, seen)
        rows.append(dict(type=kind, uuid=key, parentUuid=previous, message=msg, sessionId=session_id,
                         timestamp=row["timestamp"], cwd=row["cwd"]))
        links[key] = previous = key
        # The user can continue with new tools. Only verify the restored prefix.
        if len(rows) == verify_prefix:
            break
    require(rows and not pending and not queued and rows[-1]["type"] == "assistant"
            and rows[-1]["message"].get("stop_reason") in ("end_turn", "stop_sequence"), BUSY)
    return b"".join(json.dumps(row, ensure_ascii=False).encode() + b"\n" for row in rows)


def data_root():
    root = Path.home() / ".local/share/workbench"
    old = root.with_name("cage")
    return old if not os.path.lexists(root) and old.is_dir() else root


def configuration(slot):
    if not slot:
        path = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    elif slot == "default":
        path = Path.home() / ".claude"
    else:
        require(re.fullmatch("[0-9a-f]{24}", slot), CHANGED)
        path = data_root() / "claude-accounts" / slot / "config"
    require(path.is_absolute() and path.is_dir() and (not slot or path.resolve() == path),
            "无法定位独立配置目录，请先在两端分别设置 Claude Code。")
    return path.resolve()


def check_idle(config, sid, slot):
    proc = subprocess.run(["claude", "agents", "--json"], env=dict(os.environ, CLAUDE_CONFIG_DIR=str(config)),
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
    require(not proc.returncode and json.loads(proc.stdout) == [], BUSY)
    if slot:
        for path in (data_root() / "cli-channels").glob("*/state.json"):
            state = json.loads(path.read_bytes())
            if state.get("cli_id") == sid and Path(state["config"]).resolve() == config:
                require(not any(state.get(k) for k in ("busy", "approvals", "pending_send", "sent",
                                                       "account_switch", "resume_task", "paused")), BUSY)
                if not state.get("closed") and state.get("pid"):
                    try:
                        os.kill(state["pid"], 0)
                    except ProcessLookupError:
                        continue
                    raise HistoryError(BUSY)


def files(config, sid):
    require(valid_id(sid))
    return list((config / "projects").glob("*/" + sid + ".jsonl"))


def read(config, sid):
    paths = files(config, sid)
    require(len(paths) == 1, "该账号中找不到唯一的原生会话，请核对项目和会话 ID。")
    path = paths[0]
    require(path.is_file() and path.resolve() == path, CHANGED)
    with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW)) as stream:
        before = os.fstat(stream.fileno())
        require(before.st_size <= 64 << 20, "会话超过 64 MiB，无法安全分叉。")
        raw = stream.read(before.st_size)
        after = path.stat()
        require(os.path.samestat(before, after) and before.st_mtime_ns == after.st_mtime_ns
                and len(raw) == before.st_size == after.st_size, CHANGED)
    return raw, [str(path), before.st_dev, before.st_ino, hashlib.sha256(raw).hexdigest()]


def snapshot(config, slot, sid, project, excluded, expected=None):
    check_idle(config, sid, slot)
    raw, stamp = read(config, sid)
    require(expected is None or expected == stamp, CHANGED)
    data = project_history(raw, sid, project, excluded)
    check_idle(config, sid, slot)
    return {"stamp": stamp, "count": data.count(b"\n"), **({"data": data.decode()} if expected is not None else {})}


@contextmanager
def private_copy(data, project):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory).resolve() / "history.jsonl"
        require(Path(project) not in path.parents, "临时目录在共享项目中，请选择私有临时目录。")
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(data)
        yield str(path)


def signature(data):
    turns = [(r["uuid"], r["message"]) for r in map(json.loads, data.splitlines())]
    return hashlib.sha256(json.dumps(turns, sort_keys=True).encode()).hexdigest()


@contextmanager
def operation(action, slot, sid, project, excluded, **args):
    if slot:
        require(Path.cwd() == Path(project), CHANGED)
    config = configuration(slot)
    if action == "source":
        yield snapshot(config, slot, sid, project, excluded, args.get("expected"))
    elif action == "original":
        yield {"stamp": read(config, sid)[1]}
    else:
        info = config.stat()
        identity = [str(config), info.st_dev, info.st_ino]
        if action != "target":
            require(identity == args["identity"], CHANGED)
        if action == "verify":
            try:
                raw, _ = read(config, sid)
                history = project_history(raw, sid, project, excluded, verify_prefix=args["count"])
            except (HistoryError, KeyError, ValueError):
                raise HistoryError("未确认目标已保存副本。请检查新会话 ID，必要时从原会话重新分叉。")
            yield {"signature": signature(history)}
            return
        require(not files(config, sid), "目标会话 ID 已被占用，请重新分叉。")
        if action == "target":
            yield {"identity": identity}
        elif action == "stage":
            with private_copy(args["data"].encode(), project) as path:
                yield {"path": path}
        else:
            raise HistoryError(FORMAT)


if __name__ == "__main__":
    try:
        request = json.loads(sys.stdin.buffer.readline())
        with operation(**request) as response:
            print(json.dumps(response), flush=True)
            # Closing the pipe releases the private copy, even if the terminal exits.
            if request["action"] == "stage":
                sys.stdin.buffer.read(1)
    except HistoryError as error:
        print(json.dumps({"error": str(error)}))
    except Exception:
        print(json.dumps({"error": FORMAT}))
