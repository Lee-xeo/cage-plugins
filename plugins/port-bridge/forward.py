"""Host-side OpenSSH operations for the current local workbench."""
import asyncio
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys

IP = "127.0.0.1"
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class BridgeError(Exception):
    pass


class TunnelStopError(BridgeError):
    def __init__(self, proc):
        super().__init__("无法确认转发进程已退出，请检查端口状态并再次停用。")
        self.proc = proc


def diagnostic(operation, error):
    # Never log command lines, raw exceptions, remote output or rule contents.
    error = error.__cause__ or error
    fields = {"operation": operation, "type": type(error).__name__}
    for name in ("errno", "winerror", "returncode"):
        value = getattr(error, name, None)
        if type(value) is int:
            fields[name] = value
    print(json.dumps(fields), file=sys.stderr, flush=True)


def binaries():
    if sys.platform == "win32":
        import winreg
        key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\ClaudeCage"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as record:
                location = winreg.QueryValueEx(record, "InstallLocation")[0]
                if not isinstance(location, str) or not location.strip() or "\x00" in location:
                    raise BridgeError("本机安装记录无效，请检查 Windows 完整版的安装位置。")
                root = Path(location)
        except OSError as exc:
            raise BridgeError("未找到本机安装记录。请检查 Windows 完整版的安装位置。") from exc
        cli = root / "resources/cage.exe"
        ssh = cli.parent / "runtime/openssh/ssh.exe"
        if not ssh.is_file():
            ssh = Path(os.environ.get("SystemRoot", "")) / "System32/OpenSSH/ssh.exe"
    elif sys.platform == "darwin":
        cli, ssh = Path("/Applications/Cage.app/Contents/Resources/cage"), Path("/usr/bin/ssh")
    else:
        cli, ssh = Path("/usr/bin/claude-cage"), Path("/usr/bin/ssh")
    if not cli.is_absolute() or not cli.is_file() or (cli.resolve().parent / "client-only").exists():
        raise BridgeError("未找到本机完整版命令行程序，请检查安装位置。")
    if not ssh.is_absolute() or not ssh.is_file():
        raise BridgeError("找不到本机 OpenSSH 客户端。")
    return cli, ssh


@dataclass(frozen=True)
class Target:
    ssh: Path
    config: Path
    host: str

    def command(self, forwarding):
        options = ("BatchMode=yes", "IdentitiesOnly=yes", "PermitLocalCommand=no",
                   "PasswordAuthentication=no", "KbdInteractiveAuthentication=no",
                   "ProxyCommand=none", "ProxyJump=none", "ConnectTimeout=6",
                   "ServerAliveInterval=15", "ServerAliveCountMax=3", "ForwardAgent=no",
                   "IdentityAgent=none", "ForwardX11=no", "ControlPath=none", "GatewayPorts=no",
                   "ExitOnForwardFailure=yes", "ClearAllForwardings=" + ("no" if forwarding else "yes"))
        return [str(self.ssh), "-T", "-e", "none", "-F", str(self.config),
                *["-o" + option for option in options]]


async def kill_and_wait(proc):
    # TerminateProcess may report access denied when Windows has already begun exiting.
    failure = None
    if proc.returncode is None:
        try:
            proc.kill()
        except OSError as exc:
            failure = exc
    try:
        await asyncio.wait_for(proc.wait(), 0.6)
    except asyncio.TimeoutError as exc:
        raise BridgeError("无法确认子进程已退出，请检查本机进程及端口状态。") from (failure or exc)


async def check_output(command, *, data=None, env=None):
    # A cancelled page check must not leave a CLI or SSH child behind.
    proc = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.DEVNULL if data is None else asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env, creationflags=HIDDEN)
    try:
        output, _ = await asyncio.wait_for(proc.communicate(data), 10)
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, command)
        return output.decode()
    finally:
        if proc.returncode is None:
            await kill_and_wait(proc)


async def resolve(profile):
    config = profile / "config.json"
    try:
        directory = json.loads((profile / "environment.json").read_text(encoding="utf-8"))["directory"]
        if not isinstance(directory, str) or not Path(directory).is_absolute() or not config.is_file():
            raise ValueError()
    except (OSError, TypeError, KeyError, ValueError) as exc:
        raise BridgeError("当前工作台尚未就绪，请启动本机环境后重试。") from exc
    cli, ssh = binaries()
    try:
        output = await check_output([str(cli), "info", directory],
                                    env=dict(os.environ, CLAUDE_CAGE_CONFIG=str(config)))
        info = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    except (OSError, ValueError, asyncio.TimeoutError, subprocess.SubprocessError) as exc:
        raise BridgeError("无法读取本机环境信息，请检查工作台和命令行程序。") from exc
    if info.get("vm_running") != "1":
        raise BridgeError("本机环境未运行。请启动后重试。")
    name, alias = info.get("vm_name", ""), info.get("ssh_host", "")
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name) or alias != "lima-" + name:
        raise BridgeError("无法确认本机环境标识。")
    expected = profile / "state" / "lima" / name / "ssh.config"
    actual = Path(info.get("ssh_config", ""))
    if not actual.is_absolute() or not actual.is_file() or not expected.is_file() or not actual.samefile(expected):
        raise BridgeError("SSH 配置与当前工作台不一致，已停止连接。")
    return Target(ssh, expected, alias)


async def local_check(port, connect):
    try:
        with socket.socket() as sock:
            if connect:
                # A Windows connection refusal can take two seconds. Keep it cancellable on unload.
                sock.setblocking(False)
                await asyncio.wait_for(asyncio.get_running_loop().sock_connect(sock, (IP, port)),
                                       3 if sys.platform == "win32" else 1.5)
                return "reachable"
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((IP, port))
            sock.listen(1)
            return "free"
    except (asyncio.TimeoutError, socket.timeout):
        return "timeout"
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            return "denied"
        if exc.errno == errno.EADDRINUSE:
            return "busy"
        return "closed" if connect else "unavailable"


# Standard input contains only this fixed test. No user-entered shell commands.
CHECK = b"""
import socket, sys, errno
port = int(sys.argv[1])
connect = sys.argv[2] == '1'
with socket.socket() as s:
    s.settimeout(1.5)
    try:
        if connect:
            s.connect(('127.0.0.1',port))
            print('reachable')
        else:
            s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            s.bind(('127.0.0.1',port))
            s.listen(1)
            print('free')
    except socket.timeout:
        print('timeout')
    except PermissionError:
        print('denied')
    except OSError as e:
        print('busy' if e.errno == errno.EADDRINUSE else 'closed' if connect else 'unavailable')
"""


async def remote_check(target, port, connect):
    command = [*target.command(False), target.host, "--", "/usr/bin/python3", "-I", "-", str(port), str(int(connect))]
    try:
        state = (await check_output(command, data=CHECK)).strip()
    except (OSError, ValueError, asyncio.TimeoutError, subprocess.SubprocessError) as exc:
        diagnostic("check_port", exc)
        return "unknown"
    if state in {"reachable", "free", "busy", "denied", "closed", "timeout", "unavailable"}:
        return state
    return "unknown"


async def probe(target, rule, running):
    local, remote = ("service", "access") if rule["direction"] == "to_env" else ("access", "service")
    a, b = await asyncio.gather(
        local_check(rule[local], running or local == "service"),
        remote_check(target, rule[remote], running or remote == "service"))
    return {local: a, remote: b}


async def stop(proc):
    if proc.returncode is not None:
        return
    try:
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), 0.6)
    except asyncio.TimeoutError:
        pass
    except OSError as exc:
        diagnostic("close_stdin", exc)
    finally:
        if proc.returncode is None:
            try:
                await kill_and_wait(proc)
            except BridgeError as exc:
                raise TunnelStopError(proc) from exc


async def drain(stream):
    try:
        while await stream.read(65536):
            pass
    except OSError as exc:
        diagnostic("ssh_stdout", exc)


async def start(target, rule):
    flag = "-R" if rule["direction"] == "to_env" else "-L"
    mapping = f"{IP}:{rule['access']}:{IP}:{rule['service']}"
    # The session starts only after SSH confirms the listener. EOF ends the
    # remote command even if the workbench abruptly closes this plugin.
    session = "printf 'port-ready\\n'; exec cat >/dev/null"
    if flag == "-R":
        # A customized SSH daemon can override the requested bind address.
        port = int(rule["access"])
        session = (f"""bound=$(/usr/bin/ss -H -ltn 'sport = :{port}' | /usr/bin/awk '{{print $4}}'); """
                   f"""[ "$bound" = '127.0.0.1:{port}' ] || {{ echo invalid-bind; exit 1; }}; """ + session)
    command = [*target.command(True), flag, mapping, target.host, "--", session]
    # ClearAllForwardings=yes would also discard the requested -L/-R. Check the
    # effective options, including inherited forwards, before opening the session.
    try:
        effective = await check_output([command[0], "-G", *command[1:]])
    except (OSError, ValueError, asyncio.TimeoutError, subprocess.SubprocessError) as exc:
        raise BridgeError("无法核对 SSH 转发配置，请检查 OpenSSH 和工作台。") from exc
    forwards = [line.split() for line in effective.splitlines()
                if line.startswith(("localforward ", "remoteforward ", "dynamicforward "))]
    kind = "remoteforward" if flag == "-R" else "localforward"
    expected = [kind, f"{IP}:{rule['access']}", f"{IP}:{rule['service']}"]
    if ("gatewayports no" not in effective.splitlines() or len(forwards) != 1
            or [part.replace("[127.0.0.1]", IP) for part in forwards[0]] != expected):
        raise BridgeError("SSH 配置含额外转发或监听地址不符，已停止映射。")
    proc = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL, creationflags=HIDDEN)
    try:
        try:
            ready = (await asyncio.wait_for(proc.stdout.readline(), 10)).rstrip(b"\r\n")
        finally:
            proc.drain_task = asyncio.create_task(drain(proc.stdout))
        if ready == b"invalid-bind":
            raise BridgeError("无法确认仅监听环境内的 127.0.0.1，已停止映射。请检查 SSH 监听策略。")
        if ready != b"port-ready":
            raise BridgeError("未能建立映射，请检查访问端口占用和 SSH 转发权限。")
        return proc
    except BaseException as exc:
        await stop(proc)
        if isinstance(exc, ValueError):
            raise BridgeError("SSH 启动响应无效，请检查工作台。") from exc
        if isinstance(exc, asyncio.TimeoutError):
            raise BridgeError("连接环境超时，请检查工作台。") from exc
        raise
