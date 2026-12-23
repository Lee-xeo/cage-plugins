"""Cage 0.2.8 can start an existing disk without its original template.

Only clone the local installation's stopped base into an unpublished profile.
Never edit an existing instance or use a VM launch file supplied by a package.
"""
import json
from pathlib import Path
import re
import shutil
import subprocess

from bundle import ImportFailure, HARDWARE_KEYS
import native


def hardware(text):
    found = list(re.finditer(r"(?m)^guestIdentity:\s*\n(?:  [a-zA-Z]+: [^\n]+\n?)+", text))
    if len(found) != 1:
        raise ImportFailure("基础系统设备格式不受支持。")
    fields = dict(re.findall(r'(?m)^  ([a-zA-Z]+): ["\']?([a-zA-Z0-9:-]+)["\']?$', found[0][0]))
    if not set(HARDWARE_KEYS[:4]) <= fields.keys() or fields.keys() - set(HARDWARE_KEYS):
        raise ImportFailure("无法核对基础系统设备信息。")
    return found[0], fields


def render(text, device):
    match, _ = hardware(text)
    mid = device["machineId"]
    h = device["hardware"]
    if not re.fullmatch("[0-9a-f]{32}", mid) or mid == "0"*32 or not re.fullmatch(
            r"[A-Za-z](?:[A-Za-z0-9-]{0,13}[A-Za-z0-9])?", h["hostname"]):
        raise ImportFailure("系统标识或主机名无效。")
    if not re.fullmatch(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", h["uuid"]):
        raise ImportFailure("设备 UUID 无效。")
    if h["macAddress"] == h["gatewayMacAddress"] or not all(
            re.fullmatch(r"[0-9a-f][26ae](?::[0-9a-f]{2}){5}", h[k]) for k in ("macAddress","gatewayMacAddress")):
        raise ImportFailure("网卡地址无效。")
    if any(not re.fullmatch("[A-Z0-9]{8,24}", h[k]) for k in HARDWARE_KEYS[4:] if k in h):
        raise ImportFailure("硬件序列号无效。")
    block = "guestIdentity:\n" + "".join(f"  {k}: {json.dumps(h[k])}\n" for k in HARDWARE_KEYS if k in h)
    text = text[:match.start()] + block + text[match.end():]
    # The systemd ID can differ from the firmware UUID. Provision only once,
    # so a future device reset can freely change the ID.
    if len(re.findall(r"(?m)^provision:\n", text)) != 1:
        raise ImportFailure("当前基础系统缺少标准初始化配置。")
    return re.sub(r"(?m)^provision:\n", f"""provision:
- mode: system
  script: |
    #!/bin/sh
    set -eu
    stamp=/var/lib/machine-id-imported
    test ! -e "$stamp" || exit 0
    echo {mid} > /etc/machine-id
    if [ -f /var/lib/dbus/machine-id ] && [ ! /var/lib/dbus/machine-id -ef /etc/machine-id ]; then
        cp /etc/machine-id /var/lib/dbus/machine-id
    fi
    touch "$stamp"
""", text)


def info(profile, directory):
    cli, _ = native.binaries()
    proc = subprocess.run([str(cli), "info", str(directory)], env=native.environment(profile),
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    fields = dict(line.split("=", 1) for line in proc.stdout.decode().splitlines() if "=" in line)
    if proc.returncode or not re.fullmatch(r"[A-Za-z0-9_-]+-[a-f0-9]{8}", fields.get("vm_name","")):
        raise ImportFailure("无法确认独立容器的磁盘位置。")
    return fields


def copy_base_file(path, destination):
    if path.name != "disk":
        shutil.copyfile(path, destination)
        return
    # Reading the base as bytes also works across the C: / D: boundary.
    # Avoid inflating the sparse raw disk to its full logical capacity.
    zero = bytes(1024 * 1024)
    with path.open("rb") as src, destination.open("xb") as dst:
        while block := src.read(len(zero)):
            if block == zero:
                dst.seek(len(block), 1)
            else:
                dst.write(block)
        dst.truncate()


def clone(source, profile, settings):
    base = source / "state/lima/base"
    if not (base / "disk").is_file() or (base / "disk").stat().st_size == 0 or not (source / "state/.agent-vm-base-version").is_file():
        raise ImportFailure("Cage 0.2.8 需要先在当前环境完成基础系统安装，或使用支持硬件迁移的新版。")
    # Ask the installed CLI for the name with the published profile's
    # socket budget. The identity directory remains fixed after publication.
    home = Path.home() / ".claude-cage"
    downloads = Path(str(home) + "-downloads") / profile.relative_to(home) if profile.is_relative_to(home) else Path(str(profile) + "-downloads")
    downloads.mkdir(mode=0o700, parents=True)
    try:
        prepare(source, profile, settings, base, downloads.resolve())
    except BaseException:
        try:
            downloads.rmdir()
        except OSError:
            pass
        raise


def prepare(source, profile, settings, base, downloads):
    from profiles import file_lock, read_json, write_json
    write_json(profile / "environment.json", {"directory": str(downloads)})
    name = info(profile, downloads)["vm_name"]
    dest = profile / "state/lima" / name
    dest.mkdir(mode=0o700, parents=True)
    with file_lock(source / "state/locks/base"):
        if base.is_symlink() or any(base.glob("*.pid")) or (base / "disk").is_symlink():
            raise ImportFailure("基础系统正在使用或磁盘格式不受支持。")
        text = render((base / "lima.yaml").read_text(encoding="utf-8"), settings["migration"])
        guest = read_json(source / "guest-profile.json")
        guest.pop("migration", None)
        guest.update(settings["display"], hostname=settings["migration"]["hardware"]["hostname"],
                     display_width=settings["width"], display_height=settings["height"])
        if guest.get("webgl") == "disabled":
            guest.pop("graphics_backend", None)
        write_json(profile / "guest-profile.json", guest)
        for file in ("disk", "basedisk", "lima-version", "vz-efi", "kernel", "initrd", "kernel.cmdline"):
            path = base / file
            if path.exists():
                if not path.is_file() or path.is_symlink():
                    raise ImportFailure("基础系统文件不是普通文件。")
                copy_base_file(path, dest / file)
        (dest / "lima.yaml").write_text(text, encoding="utf-8")
    check = info(profile, downloads)
    if check.get("vm_exists") != "1" or check.get("vm_running") != "0" or check["vm_name"] != name:
        raise ImportFailure("应用未能识别新磁盘，请检查本机基础系统。")


def snapshot(profile):
    from profiles import read_json
    guest = read_json(profile / "guest-profile.json")
    config = read_json(profile / "config.json")
    candidates = [d for d in (profile / "state/lima").iterdir()
                  if re.fullmatch(r"[A-Za-z0-9_-]+-[a-f0-9]{8}", d.name) and "-scratch-" not in d.name
                  and (d / "ha.pid").is_file() and not d.is_symlink()]
    if len(candidates) != 1:
        raise ImportFailure("请启动本机容器后再读取设备。")
    _, fields = hardware((candidates[0] / "lima.yaml").read_text(encoding="utf-8"))
    cli, _ = native.binaries()
    result = subprocess.run([str(cli), "run", "--workdir", "/tmp", "cat", "/etc/hostname", "/etc/machine-id"],
                            env=native.environment(profile), capture_output=True, timeout=15, stdin=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    lines = result.stdout.decode().splitlines()
    if result.returncode or len(lines) != 2 or lines[0] != guest["hostname"] or fields["hostname"] != lines[0] or not re.fullmatch("[a-f0-9]{32}", lines[1]):
        raise ImportFailure("未能核对当前设备，请确认环境已经启动。")
    return dict(migration=dict(hardware=fields, machineId=lines[1]),
                width=guest["display_width"], height=guest["display_height"],
                browserWidth=guest["browser_width"], browserHeight=guest["browser_height"],
                webgl=guest["webgl"], canvas=guest["canvas"], timezone=config["timezone"],
                country=(config.get("exit_policy") or {}).get("country_code", ""))
