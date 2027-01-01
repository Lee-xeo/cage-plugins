"""Per-workbench port mappings. Never persist credentials or live process state."""
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid

MAX_RULES = 256
MAX_BYTES = 1024 * 1024


def validate(row):
    fields = {"id", "name", "direction", "service", "access", "auto", "enabled"}
    if not isinstance(row, dict) or set(row) != fields:
        raise ValueError("映射字段不完整，请核对规则。")
    if not isinstance(row["id"], str) or not re.fullmatch("[0-9a-f]{32}", row["id"]):
        raise ValueError("映射编号无效。")
    name = row["name"]
    if not isinstance(name, str) or not name.strip() or len(name) > 64 or not name.isprintable():
        raise ValueError("名称需要 1 至 64 个可显示字符。")
    if row["direction"] not in ("to_env", "to_host"):
        raise ValueError("请选择映射方向。")
    for key in ("service", "access"):
        if type(row[key]) is not int or not 1 <= row[key] <= 65535:
            raise ValueError("端口必须是 1 至 65535 的整数。")
    if type(row["auto"]) is not bool or type(row["enabled"]) is not bool:
        raise ValueError("启动选项无效。")
    return dict(row, name=name.strip())


class Rules:
    def __init__(self, profile):
        self.path = Path(profile) / "port-bridge" / "rules.json"
        self.items = {}
        self.check_path()
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(MAX_BYTES + 1)
        except FileNotFoundError:
            return
        if len(raw) > MAX_BYTES:
            raise ValueError("映射配置不能超过 1 MiB。")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("rules"), list):
            raise ValueError("配置格式或版本无效。")
        if len(data["rules"]) > MAX_RULES:
            raise ValueError(f"最多支持 {MAX_RULES} 条映射。")
        for item in data["rules"]:
            rule = validate(item)
            if rule["id"] in self.items:
                raise ValueError("存在重复的映射编号。")
            self.check_ports(rule)
            self.items[rule["id"]] = rule

    def check_path(self):
        for path in (self.path.parent, self.path):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise PermissionError("映射配置目录和文件不能使用链接或重解析点。")
            if path == self.path and not stat.S_ISREG(info.st_mode):
                raise PermissionError("映射配置必须是普通文件。")

    def check_ports(self, rule):
        for other in self.items.values():
            if rule["id"] == other["id"]:
                continue
            if rule["direction"] == other["direction"]:
                if rule["access"] == other["access"]:
                    raise ValueError("此访问端口已分配给「" + other["name"] + "」。")
            elif rule["access"] == other["service"] or other["access"] == rule["service"]:
                raise ValueError("与「" + other["name"] + "」的端口重叠，不能串联转发。")

    def draft(self, values):
        if not isinstance(values, dict) or "enabled" in values:
            raise ValueError("映射参数无效。")
        key = values.get("id", "")
        if key != "" and (not isinstance(key, str) or key not in self.items):
            raise ValueError("找不到此映射，请刷新。")
        if not key and len(self.items) >= MAX_RULES:
            raise ValueError(f"最多支持 {MAX_RULES} 条映射。")
        rule = validate(dict(values, id=key or uuid.uuid4().hex, enabled=False))
        self.check_ports(rule)
        return rule

    def save(self, values):
        return self.update(self.draft(values))

    def enable(self, key, enabled):
        return self.update(dict(self.items[key], enabled=enabled))

    def update(self, rule):
        items = self.items.copy()
        items[rule["id"]] = rule
        self.write(items)
        return rule

    def delete(self, key):
        items = self.items.copy()
        del items[key]
        self.write(items)

    def write(self, items):
        self.check_path()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = {"version": 1, "rules": list(items.values())}
        fd, pending = tempfile.mkstemp(dir=self.path.parent, prefix=".pending-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(pending, self.path)
            self.items = items
        finally:
            Path(pending).unlink(missing_ok=True)
