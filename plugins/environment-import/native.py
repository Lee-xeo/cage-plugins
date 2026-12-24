"""System dialogs keep the file path and password off the tool transport."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from bundle import ImportFailure, read_package, unpack, pack, export_payload


def set_profile_owner(path):
    # Elevated Windows processes can create files owned by Administrators.
    # Match the workbench's per-user owner without changing the inherited ACL.
    if os.name != "nt":
        return
    import ctypes
    if not ctypes.windll.shell32.IsUserAnAdmin():
        return
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    token_user = 1
    process_token = ctypes.c_void_p(-4)  # GetCurrentProcessToken()
    user = ctypes.create_string_buffer(128)  # TOKEN_USER and a maximum-size SID
    size = ctypes.c_ulong()
    if not security.GetTokenInformation(process_token, token_user, user, len(user), ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    sid = ctypes.c_void_p.from_buffer(user)
    file_object, owner_info = 1, 1
    error = security.SetNamedSecurityInfoW(str(path), file_object, owner_info, sid, None, None, None)
    if error:
        raise ctypes.WinError(error)


def windows_dialog(secret, save, suffix, prompt):
    script = """
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Windows.Forms
""" + ("""
$form = New-Object Windows.Forms.Form
$form.Text = 'Environment package password'
$form.ClientSize = New-Object Drawing.Size(350,85)
$form.StartPosition = 'CenterScreen'
$form.TopMost = $true
$form.FormBorderStyle = 'FixedDialog'
$box = New-Object Windows.Forms.TextBox
$box.SetBounds(12,12,324,26)
$box.UseSystemPasswordChar = $true
$ok = New-Object Windows.Forms.Button
$ok.Text = 'OK'
$ok.SetBounds(260,45,76,28)
$ok.DialogResult = 'OK'
$form.AcceptButton = $ok
$form.Controls.AddRange(@($box,$ok))
if ($form.ShowDialog() -ne 'OK') { exit 1 }
[Console]::WriteLine($box.Text)
""" if secret else """
$pick = New-Object Windows.Forms.OpenFileDialog
$pick.Filter = 'Environment package (*.cagepkg)|*.cagepkg'
if ($pick.ShowDialog() -ne 'OK') { exit 1 }
[Console]::WriteLine($pick.FileName)
""")
    script = script.replace(".cagepkg", suffix)
    if save:
        script = script.replace("OpenFileDialog", "SaveFileDialog")
    if secret:
        script = script.replace("Environment package password", prompt)
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return [str(exe), "-NoProfile", "-NonInteractive", "-STA", "-Command", script]


def dialog(secret, deadline, *, save=False, suffix=".cagepkg", prompt="输入环境包密码"):
    suggestion = "backup" + suffix
    if sys.platform == "darwin":
        script = ('text returned of (display dialog "{prompt}" default answer "" '
                  'with hidden answer buttons {"取消", "确定"} default button "确定" cancel button "取消")'
                  if secret else 'POSIX path of (choose file with prompt "选择 .cagepkg 环境包")')
        if save:
            script = 'POSIX path of (choose file name with prompt "保存到新文件" default name "' + suggestion + '")'
        elif not secret:
            script = script.replace(".cagepkg", suffix)
        elif secret:
            script = script.replace("{prompt}", prompt)
        cmd = ["/usr/bin/osascript", "-e", "activate", "-e", script]
    elif sys.platform == "win32":
        cmd = windows_dialog(secret, save, suffix, prompt)
    elif shutil.which("zenity"):
        cmd = ["zenity"] + (["--password", "--title=" + prompt] if secret else
                            ["--file-selection", "--save", "--filename=" + suggestion] if save else
                            ["--file-selection", "--title=选择环境包", "--file-filter=*" + suffix])
    elif shutil.which("kdialog"):
        cmd = ["kdialog"] + (["--password", prompt] if secret else
                             ["--getsavefilename", str(Path.home() / suggestion), "*" + suffix] if save else
                             ["--getopenfilename", str(Path.home()), "*" + suffix])
    else:
        raise ImportFailure("请安装 zenity 或 kdialog 后再导入。")
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            timeout=max(0.1, deadline-time.monotonic()))
    if result.returncode:
        if b"(-128)" in result.stderr or (sys.platform != "darwin" and result.returncode == 1 and not result.stderr):
            return None
        raise ImportFailure("无法打开系统对话框，请检查桌面权限。")
    return result.stdout.decode("utf-8").rstrip("\r\n")


def select(*, for_export=False, deadline=None):
    deadline = deadline or time.monotonic() + 45
    filename = dialog(False, deadline)
    if not filename:
        return None
    data = read_package(Path(filename))
    password = dialog(True, deadline)
    return None if password is None else unpack(data, password, for_export=for_export)


# Only the migration service needs this path. Do not pass it to dialogs
# or to programs started by the service.
_EXECUTABLE = os.environ.pop("WORKBENCH_EXECUTABLE", "")


def binaries():
    cli = Path(_EXECUTABLE)
    if not cli.is_absolute() or not cli.is_file() or (cli.parent / "client-only").exists():
        raise ImportFailure("无法定位启动插件的 Cage，请使用支持容器迁移的完整版重新打开插件。")
    if sys.platform == "darwin":
        desktop = cli.parent.parent / "MacOS/Cage"
    elif sys.platform == "win32":
        desktop = cli.parent.parent / "Cage.exe"
    else:
        desktop = cli.parent / "cage-desktop"
    return cli, desktop


def start(profile, initialize=False):
    cli, desktop = binaries()
    if not desktop.is_file():
        raise ImportFailure("找不到完整版应用，请检查安装位置。")
    opts = dict(env=dict(os.environ, CLAUDE_CAGE_CONFIG=str(profile / "config.json")),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if initialize:
        subprocess.run([str(cli), "init"], check=True, timeout=12,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **opts)
    else:
        if sys.platform == "win32":
            opts["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            opts["start_new_session"] = True
        subprocess.Popen([str(desktop)], **opts)


def environment(profile):
    config = profile / "config.json"
    if not config.is_file() or config.is_symlink():
        raise ImportFailure("未找到当前环境的配置。")
    return dict(os.environ, CLAUDE_CAGE_CONFIG=str(config))


def migration_info(profile, flag):
    cli, _ = binaries()
    result = subprocess.run([str(cli), "info", flag], env=environment(profile), stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        data = json.loads(result.stdout)
        if not result.returncode and isinstance(data, dict) and data.get("migration"):
            return data
    except ValueError:
        pass
    if flag == "--check-migration":
        raise ImportFailure("设备配置无效或当前应用不支持硬件迁移。请检查包内标识、时区及应用版本。")
    raise ImportFailure("无法读取当前设备，请先启动本机环境并确认已安装支持容器迁移的版本。")


def snapshot(profile):
    if capabilities(profile).get("legacy"):
        import legacy
        return legacy.snapshot(profile)
    return migration_info(profile, "--migration")


def save_new(target, raw):
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        staged = Path(folder) / "package"
        with os.fdopen(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.link(staged, target)


def export(profile, source, account=None, capture=None):
    if source not in ("device", "original", "combined", "disk", "local", "local_device"):
        raise ImportFailure("请选择导出内容。")
    deadline = time.monotonic() + 50
    disk = source == "disk"
    original = None
    if source in ("original", "combined"):
        original = select(for_export=True, deadline=deadline)
        if not original:
            return None
    if source in ("local", "local_device"):
        if not account:
            raise ImportFailure("请先选择本机账号。")
        payload = export_payload(snapshot(profile)) if source == "local_device" else {"bundleVersion": 1}
        payload.update(deviceOnly=False, cage={k: v for k, v in account.items() if not k.startswith('_')})
    elif source == "original":
        payload = dict(original["account"], bundleVersion=1)
    elif not disk:
        payload = export_payload(snapshot(profile), original)
    suffix = ".tar.gz.age" if disk else ".cagepkg"
    filename = dialog(False, deadline, save=True, suffix=suffix)
    if not filename:
        return None
    target = Path(filename if filename.endswith(suffix) else filename + suffix)
    if not target.is_absolute() or target.exists() or target.is_symlink():
        raise ImportFailure("请选择新的文件名，已有文件不会被覆盖。")
    password = dialog(True, deadline, prompt="设置备份密码（至少 10 个字符）")
    if password is None:
        return None
    if len(password) < 10:
        raise ImportFailure("导出密码至少需要 10 个字符。")
    repeated = dialog(True, deadline, prompt="再次输入备份密码")
    if repeated is None:
        return None
    if repeated != password:
        raise ImportFailure("两次输入的密码不一致，未导出。")
    if not disk:
        if capture:
            payload.update(capture())
        raw = pack(payload, password)
        unpack(raw, password)
        save_new(target, raw)
        return True
    cli, _ = binaries()
    process = subprocess.Popen([str(cli), "info", "--backup-disk"], env=environment(profile),
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    with process.stdin:
        process.stdin.write(json.dumps({"path": str(target), "password": password}).encode())
    return process


def capabilities(profile):
    cli, _ = binaries()
    proc = subprocess.run([str(cli), "info", "--migration-capabilities"], env=environment(profile),
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if not proc.returncode:
        result = json.loads(proc.stdout)
        if result.get("migration") == 1:
            return result
    version = subprocess.run([str(cli), "version"], stdin=subprocess.DEVNULL, capture_output=True,
                             timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return {"legacy": not version.returncode and version.stdout.strip() == b"0.2.8"}


def select_restore():
    deadline = time.monotonic() + 50
    filename = dialog(False, deadline, suffix=".tar.gz.age")
    if not filename:
        return
    path = Path(filename)
    if not path.is_absolute() or not filename.endswith(".tar.gz.age") or not path.is_file():
        raise ImportFailure("请选择本机完整的 .tar.gz.age 备份。")
    password = dialog(True, deadline, prompt="输入整盘备份密码")
    if password:
        return {"path": filename, "password": password}


def restore(profile, request):
    cli, _ = binaries()
    result = subprocess.run([str(cli), "info", "--restore-disk"], input=json.dumps(request).encode(),
                            env=environment(profile), capture_output=True,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        for reason in ("备份的处理器架构或虚拟化驱动与本机不匹配", "磁盘备份无效、已损坏或密码错误"):
            if reason.encode() in result.stderr:
                raise ImportFailure(reason)
        raise ImportFailure("恢复失败，请检查磁盘空间和备份文件，已有容器未变更。")
    if json.loads(result.stdout).get("restored") is not True:
        raise ImportFailure("无法确认虚拟磁盘是否恢复成功。")
