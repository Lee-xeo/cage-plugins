"""System dialogs keep the file path and password off the tool transport."""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from bundle import ImportFailure, read_package, unpack


def windows_dialog(secret):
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
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return [str(exe), "-NoProfile", "-NonInteractive", "-STA", "-Command", script]


def dialog(secret, deadline):
    if sys.platform == "darwin":
        script = ('text returned of (display dialog "输入环境包密码" default answer "" '
                  'with hidden answer buttons {"取消", "确定"} default button "确定" cancel button "取消")'
                  if secret else 'POSIX path of (choose file with prompt "选择 .cagepkg 环境包")')
        cmd = ["/usr/bin/osascript", "-e", "activate", "-e", script]
    elif sys.platform == "win32":
        cmd = windows_dialog(secret)
    elif shutil.which("zenity"):
        cmd = ["zenity"] + (["--password", "--title=输入环境包密码"] if secret else
                            ["--file-selection", "--title=选择环境包", "--file-filter=*.cagepkg"])
    elif shutil.which("kdialog"):
        cmd = ["kdialog"] + (["--password", "输入环境包密码"] if secret else
                             ["--getopenfilename", str(Path.home()), "*.cagepkg"])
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


def select():
    deadline = time.monotonic() + 45
    filename = dialog(False, deadline)
    if not filename:
        return None
    data = read_package(Path(filename))
    password = dialog(True, deadline)
    return None if password is None else unpack(data, password)


def binaries():
    if sys.platform == "darwin":
        for apps in (Path.home() / "Applications", Path("/Applications")):
            root = apps / "Cage.app/Contents"
            if (root / "Resources/cage").is_file():
                return root / "Resources/cage", root / "MacOS/Cage"
    elif sys.platform == "win32":
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Uninstall\ClaudeCage") as key:
            folder = Path(winreg.QueryValueEx(key, "InstallLocation")[0])
        return folder / "resources/cage.exe", folder / "Cage.exe"
    else:
        return Path("/usr/lib/claude-cage/cage"), Path("/usr/bin/cage-desktop")
    raise ImportFailure("请先将完整版应用安装到应用程序目录。")


def start(profile, initialize=False):
    cli, desktop = binaries()
    if not cli.is_file() or not desktop.is_file() or (cli.parent / "client-only").exists():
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
