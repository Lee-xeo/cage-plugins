"""Create a new, unopened local profile. Existing user profiles are never edited."""
import hashlib
import json
import os
import re
import secrets
import shutil
from contextlib import contextmanager
from pathlib import Path

from bundle import ImportFailure
import native
import legacy


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, content):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        native.set_profile_owner(path)
        json.dump(content, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())


@contextmanager
def file_lock(path):
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def reject_conflict(root, record):
    for existing in recent(root, private=True):
        if record.get("device_hash") and existing.get("device_hash") == record["device_hash"]:
            raise ImportFailure("同一设备已有独立环境，请从列表打开。")
        if record.get("email_hash") and existing.get("email_hash") == record["email_hash"]:
            raise ImportFailure("此邮箱已有独立环境，请从「独立环境列表」打开。")
        if record["label"].casefold() == existing["label"].casefold():
            raise ImportFailure("环境名称已使用，请换一个名称。")


def validate_label(label):
    if not isinstance(label, str) or not label.strip() or len(label) > 64 or not label.isprintable():
        raise ImportFailure("请填写 1 到 64 个可见字符作为账号名称。")
    return label.strip()


@contextmanager
def unpublished(root, target):
    # A name is advertised only once import.json has been committed. Allocate
    # the final path upfront because Lima names depend on its socket budget.
    if root.is_symlink():
        raise ImportFailure("导入目录不能是链接。")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    target.mkdir(mode=0o700)
    try:
        native.start(target, initialize=True)
        if not (target / "config.json").is_file():
            raise ImportFailure("应用初始化未生成配置，未创建环境。")
        yield target
    except BaseException:
        def clear_readonly(fn, path, _):
            os.chmod(path, 0o600)
            fn(path)
        if not (target / "import.json").exists():
            shutil.rmtree(target, onerror=clear_readonly)
        raise


def publish(root, profile, record):
    with file_lock(root / ".publish.lock"):
        reject_conflict(root, record)
        pending = profile / ".import-pending"
        write_json(pending, record)
        pending.rename(profile / "import.json")
    return {"id": record["id"], "label": record["label"]}


def restore_disk(root, request):
    identifier = secrets.token_hex(6)
    with unpublished(root, root / identifier) as profile:
        write_json(profile / "workbench.json", {"host_plugins_off": "commands"})
        native.restore(profile, request)
        return publish(root, profile, {"id": identifier, "label": "整盘恢复 " + identifier[:6]})


def create(root, settings, label):
    label = validate_label(label)
    if root.is_symlink():
        raise ImportFailure("导入目录不能是链接。")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    identifier = secrets.token_hex(6)
    target = root / identifier
    record = {"id": identifier, "label": label}
    migration = settings.get("migration")
    if migration:
        record["device_hash"] = hashlib.sha256(migration["hardware"]["uuid"].encode()).hexdigest()
    if settings.get("email"):
        record["email_hash"] = hashlib.sha256(settings["email"].casefold().encode()).hexdigest()
    reject_conflict(root, record)
    # A failed import never publishes a selectable profile. The installed
    # initializer sets private directory permissions, including Windows ACLs.
    with unpublished(root, target) as profile:
        write_json(profile / "workbench.json", {
            "auto_timezone": not settings.get("timezone"), "auto_language": True, "host_plugins_off": "commands"
        })
        w, h = settings["width"], settings["height"]
        guest = {
            "version": 1, "hostname": "desktop-" + secrets.token_hex(3),
            "username": "workspace", "browser_username": "browseruser",
            "display_width": w, "display_height": h,
            "browser_width": min(1280, w), "browser_height": min(800, h),
            "audio_name": "speakers", "audio_description": "Speakers",
            "extension_name": "Browser Workspace", "extension_suffix": secrets.token_hex(8),
            "webgl": "native", "canvas": "native"
        }
        if migration:
            guest.update(settings["display"], hostname=migration["hardware"]["hostname"], migration=migration)
            config = read_json(profile / "config.json")
            if settings["country"]:
                config["exit_policy"] = {"mode": "dynamic", "scope": "country", "country_code": settings["country"]}
            if settings["timezone"]:
                config["timezone"] = settings["timezone"]
            # Only modify the private, unpublished config created just above.
            with (profile / "config.json").open("w", encoding="utf-8") as f:
                json.dump(config, f)
        if migration and settings.get("legacy"):
            legacy.clone(root.parent, profile, settings)
        else:
            write_json(profile / "guest-profile.json", guest)
            if migration:
                native.migration_info(profile, "--check-migration")
        # A draft must not claim a verified email, active plan or authorization.
        if not settings.get("device_only"):
            account = secrets.token_hex(12)
            roster = {"last_number": 1, "accounts": [{
                "number": 1, "id": account, "label": label, "source": "managed",
                "status": "signed_out", "enabled": False, "browser_profile": True,
                "browser_instance_id": account, "desktop_instance_id": account
            }]}
            if settings.get("browser_label"):
                roster["accounts"][0]["browser_label"] = settings["browser_label"]
            if settings.get("desktop_label"):
                roster["desktop_labels"] = {account: settings["desktop_label"]}
            write_json(profile / "claude-accounts.json", roster)
            cookies = settings.get("cookies", [])
            if cookies or settings.get("browser_state") or settings.get("code_auth") or settings.get("desktop_auth"):
                helper = profile / "plugins/browser-restore"
                helper.mkdir(parents=True, mode=0o700)
                write_json(helper / "plugin.json", {
                    "name": "browser-restore", "version": "0.2.1", "kind": "guest",
                    "description": "Restore the imported browser and application authorization data.", "permissions": [],
                    "engines": {"cage": ">=0.2.7"},
                    "contributes": {"mcpServers": [{"id": "restore", "command": ["python3", "-I", "-B", "restore.py"]}]}
                })
                shutil.copyfile(Path(__file__).with_name("restore.py"), helper / "restore.py")
                write_json(helper / "browser-data.json", {"account": account, "cookies": cookies,
                           "browser_state": settings.get("browser_state"),
                           "code_auth": settings.get("code_auth"), "desktop_auth": settings.get("desktop_auth")})
        return publish(root, profile, record)


def entry(root, identifier, private=False):
    if not isinstance(identifier, str) or not re.fullmatch("[0-9a-f]{12}", identifier):
        return None
    path = root / identifier
    if root.is_symlink() or path.is_symlink() or not path.is_dir():
        return None
    for name in ("config.json", "import.json"):
        file = path / name
        if file.is_symlink() or not file.is_file():
            return None
    if (path / "import.json").stat().st_size > 2048:
        return None
    record = read_json(path / "import.json")
    if isinstance(record, dict) and record.get("id") == identifier and isinstance(record.get("label"), str):
        return record if private else {"id": identifier, "label": record["label"]}


def recent(root, private=False):
    result = []
    if root.is_dir() and not root.is_symlink():
        candidates = (path for path in root.iterdir() if not path.name.startswith("."))
        for path in sorted(candidates, key=lambda p: p.lstat().st_mtime, reverse=True):
            try:
                record = entry(root, path.name, private)
                if record:
                    result.append(record)
            except (OSError, ValueError):
                continue
    return result
