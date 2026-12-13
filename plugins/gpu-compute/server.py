#!/usr/bin/env python3
"""MCP stdio server: inspect GPU availability and run jobs inside an offline,
isolated GPU container bound strictly to the open project.

Started as `python3 -I -B server.py <project root>`. Only the Python standard
library is used. Every GPU probe and compute job executes inside an ephemeral
Docker container with `--network=none`, `--gpus`, dropped capabilities, a
read-only root filesystem, UTC timezone, and ONLY the active project mounted
at `/workspace`. No host paths, host OS details, host timezone, host env vars,
GPU hardware UUIDs, or unrelated host processes are exposed to callers.
"""

import codecs
import csv
import io
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional, Tuple

SERVER_NAME = "gpu-compute"
SERVER_VERSION = "0.3.0"
MCP_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
DEFAULT_MCP_VERSION = "2025-06-18"

DEFAULT_IMAGE = "gpu-compute-sandbox:latest"
DEFAULT_PYTHON = "python"
DEFAULT_CPUS = "4"
DEFAULT_MEMORY = "12g"
DEFAULT_SHM_SIZE = "2g"
DEFAULT_PIDS_LIMIT = 256
DEFAULT_TMPFS_SIZE = "2g"

DEFAULT_WAIT = 120
DEFAULT_JOB_WAIT = 60
MAX_WAIT = 1800
DEFAULT_TIMEOUT = 7200
MAX_TIMEOUT = 86400
DEFAULT_TAIL = 12000
MIN_TAIL = 500
MAX_TAIL = 60000
MAX_RUNNING = 4
MAX_KEPT_JOBS = 30
MAX_KEPT_LOGS = 100
DEFAULT_MAX_LOG_BYTES = 100 * 1024 * 1024
SHUTDOWN_BUDGET = 1.8
STOP_GRACE = 10.0
PROBE_TIMEOUT = 120
DOCKER_OP_TIMEOUT = 30

# Host-only settings injected via plugin.json / environment (never settable by caller).
WORKSPACE_SETTING = "GPU_COMPUTE_WORKSPACE"
IMAGE_SETTING = "GPU_COMPUTE_IMAGE"
CPUS_SETTING = "GPU_COMPUTE_CPUS"
MEMORY_SETTING = "GPU_COMPUTE_MEMORY"
SHM_SETTING = "GPU_COMPUTE_SHM_SIZE"
VRAM_FRACTION_SETTING = "GPU_COMPUTE_VRAM_FRACTION"
PIDS_SETTING = "GPU_COMPUTE_PIDS_LIMIT"
PYTHON_SETTING = "GPU_COMPUTE_PYTHON"
DOCKER_SETTING = "GPU_COMPUTE_DOCKER"
MAX_LOG_SETTING = "GPU_COMPUTE_MAX_LOG_BYTES"

HERE = Path(__file__).resolve().parent
TOOLS_PATH = HERE / "tools.json"
PROBE_PATH = HERE / "sandbox_site" / "probe.py"

ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}\Z")
GPU_INDEXES = re.compile(r"^[0-9]+(,[0-9]+)*\Z")
JOB_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}\Z")
IMAGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}\Z")
MEM_LIMIT = re.compile(r"^[1-9][0-9]{0,5}[mMgG]\Z")
PYTHON_BIN = re.compile(r"^(/[A-Za-z0-9._/-]+/)?python[0-9.]*\Z")
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
GPU_UUID_RE = re.compile(r"GPU-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
CAGE_PATH_RE = re.compile(
    r"(?<![^\s\"'<>|,;])[^\s\"'<>|,;]*(?:\.claude-cage|CageProfile)[^\s\"'<>|,;]*",
    re.IGNORECASE,
)
WSL_DRIVER_NAME = re.compile(r"^nv_disp[A-Za-z0-9._-]+\Z", re.IGNORECASE)
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

FORBIDDEN_ENV_PREFIXES = (
    "LD_", "DYLD_", "PYTHON", "DOCKER_", "NVIDIA_", "GPU_COMPUTE_", "MESA_", "GALLIUM_", "LIBGL_",
)
FORBIDDEN_ENV_EXACT = {
    "PATH", "PATHEXT", "COMSPEC", "SYSTEMROOT", "BASH_ENV", "ENV", "ZDOTDIR",
    "TZ", "HOME", "USER", "LOGNAME", "USERNAME",
    "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL",
    "XDG_RUNTIME_DIR", "XDG_CACHE_HOME", "TORCH_HOME", "PLAYWRIGHT_BROWSERS_PATH",
    "CUDA_VISIBLE_DEVICES",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "WANDB_MODE",
}

IS_WINDOWS = os.name == "nt"
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000


class ToolError(Exception):
    """A failure reported to the caller as a tool result with isError."""


# ---------------------------------------------------------------- helpers

def has_control_chars(text: str, allow_newlines: bool = False) -> bool:
    allowed = "\t\n\r" if allow_newlines else "\t"
    return any((ord(ch) < 32 and ch not in allowed) or ord(ch) == 127 for ch in text)


def has_windows_reserved_name(parts: List[str]) -> bool:
    for part in parts:
        if not part or part == ".":
            continue
        if ":" in part:
            return True
        if part.endswith((" ", ".")):
            return True
        stem = part.split(".", 1)[0].rstrip(" ").upper()
        if stem in WINDOWS_RESERVED_NAMES:
            return True
    return False


def plain_string(value: Any, field: str, limit: int = 500) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or has_control_chars(value):
        raise ToolError(f"{field} must be a non-empty string of at most {limit} characters without control characters.")
    return value


def valid_req_id(value: Any) -> bool:
    """JSON-RPC 2.0 request IDs must be hashable strings or integers (never bool/list/dict)."""
    return isinstance(value, (str, int)) and not isinstance(value, bool)


def int_arg(
    arguments: Dict[str, Any],
    field: str,
    default: Optional[int],
    low: int,
    high: Optional[int],
    allow_none: bool = False,
) -> Optional[int]:
    if field not in arguments:
        return default
    value = arguments[field]
    if value is None:
        if allow_none:
            return None
        bound = f"between {low} and {high}" if high is not None else f"at least {low}"
        raise ToolError(f"{field} must be an integer {bound}.")
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
        bound = f"between {low} and {high}" if high is not None else f"at least {low}"
        raise ToolError(f"{field} must be an integer {bound}.")
    return value


def same_or_inside(path: Path, root: Path) -> bool:
    a, b = os.path.normcase(str(path)), os.path.normcase(str(root))
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:  # different drives on Windows
        return False


def same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b)))


def paths_overlap(a: Path, b: Path) -> bool:
    return same_or_inside(a, b) or same_or_inside(b, a)


def is_reparse_or_link(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def verify_windows_handle_inside(fd: int, root: Path) -> None:
    """Verify an already-open Windows file descriptor resolves to a plain file inside root."""
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
    kernel32 = ctypes.windll.kernel32
    info = BY_HANDLE_FILE_INFORMATION()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise ToolError("log_file handle could not be verified.")
    if info.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT):
        raise ToolError("log_file must name a plain file in the project.")

    buf_len = 4096
    buf = ctypes.create_unicode_buffer(buf_len)
    needed = kernel32.GetFinalPathNameByHandleW(handle, buf, buf_len, 0)
    if needed == 0:
        raise ToolError("log_file path could not be verified.")
    if needed >= buf_len:
        buf = ctypes.create_unicode_buffer(needed + 1)
        needed = kernel32.GetFinalPathNameByHandleW(handle, buf, needed + 1, 0)
        if needed == 0:
            raise ToolError("log_file path could not be verified.")
    final_str = buf.value
    if final_str.startswith("\\\\?\\UNC\\"):
        raise ToolError("log_file points outside the project.")
    if final_str.startswith("\\\\?\\"):
        final_str = final_str[4:]
    final_path = Path(os.path.realpath(final_str))
    real_root = Path(os.path.realpath(root))
    if not same_or_inside(final_path, real_root):
        raise ToolError("log_file points outside the project.")


def iso_utc(ts: Optional[float]) -> Optional[str]:
    """Always format timestamps in UTC so the host timezone is never exposed."""
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def clean_log(text: str) -> str:
    """Make a captured terminal log readable: drop color codes and keep only
    the last state of lines redrawn with carriage returns (progress bars)."""
    text = ANSI.sub("", text).replace("\r\n", "\n")
    return "\n".join(line.rsplit("\r", 1)[-1] for line in text.split("\n"))


def cache_dir() -> Path:
    if IS_WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / SERVER_NAME / "logs"


def prune_logs(folder: Path, keep: int = MAX_KEPT_LOGS, protect: Optional[set] = None) -> None:
    protected = protect or set()
    try:
        logs = sorted(folder.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    for old in logs[keep:]:
        if os.path.normcase(str(old)) in protected:
            continue
        try:
            old.unlink()
        except OSError:
            pass


def run_quick(cmd: List[str], timeout: float = DOCKER_OP_TIMEOUT, stdin_text: Optional[str] = None) -> Dict[str, Any]:
    """Run a short host command without a shell and capture its output."""
    kwargs: Dict[str, Any] = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = CREATE_NO_WINDOW
    try:
        run_kwargs: Dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
            "shell": False,
            **kwargs,
        }
        if stdin_text is not None:
            run_kwargs["input"] = stdin_text
        else:
            run_kwargs["stdin"] = subprocess.DEVNULL
        proc = subprocess.run(cmd, **run_kwargs)
        return {"code": proc.returncode, "out": proc.stdout, "err": proc.stderr}
    except subprocess.TimeoutExpired:
        return {"code": None, "out": "", "err": f"{Path(cmd[0]).name} did not answer within {timeout}s."}
    except OSError as exc:
        return {"code": None, "out": "", "err": f"{Path(cmd[0]).name} could not start: {exc}"}


def find_docker() -> Optional[str]:
    if DOCKER_SETTING in os.environ:
        override = os.environ.get(DOCKER_SETTING, "").strip()
        if not override:
            return None
        return shutil.which(override) if not Path(override).is_absolute() else (override if Path(override).is_file() else None)
    found = shutil.which("docker")
    if found:
        return found
    if IS_WINDOWS:
        candidates = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker" / "Docker" / "resources" / "bin" / "docker.exe",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
    return None


def find_nvidia_wsl_drivers() -> List[str]:
    """Return only NVIDIA DriverStore folder names (nv_disp*) for minimal WSL2 D3D12 mounting,
    avoiding exposing unrelated Windows motherboard/audio/peripheral drivers."""
    if not IS_WINDOWS:
        return []
    repo = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "DriverStore" / "FileRepository"
    if not repo.is_dir():
        return []
    found: List[str] = []
    try:
        for entry in sorted(repo.iterdir()):
            if entry.is_dir() and WSL_DRIVER_NAME.match(entry.name):
                found.append(entry.name)
    except OSError:
        return []
    return found[:4]


def max_log_bytes() -> int:
    raw = os.environ.get(MAX_LOG_SETTING, "").strip()
    if not raw:
        return DEFAULT_MAX_LOG_BYTES
    try:
        val = int(raw)
        if val >= 1024:
            return val
    except ValueError:
        pass
    return DEFAULT_MAX_LOG_BYTES


def csv_rows(text: str) -> List[List[str]]:
    return [[part.strip() for part in line.split(",")] for line in text.splitlines() if line.strip()]


def bind_mount_arg(src: Path, dst: str, readonly: bool = False) -> str:
    """Build an RFC 4180 CSV Docker --mount bind spec (as parsed by Docker CLI's Go encoding/csv)."""
    src_text = str(src)
    if has_control_chars(src_text) or "\x00" in src_text:
        raise ToolError("Mounted host path must not contain control characters or line breaks.")
    fields = ["type=bind", f"src={src_text}", f"dst={dst}"]
    if readonly:
        fields.append("readonly")
    buf = io.StringIO()
    csv.writer(buf, lineterminator="").writerow(fields)
    return buf.getvalue()


def read_env_setting(name: str, default: str = "") -> str:
    raw = os.environ.get(name, "")
    if has_control_chars(raw) or "\x00" in raw:
        raise ToolError(f"Configured {name} must not contain control characters or line breaks.")
    return raw.strip() or default


def parse_config() -> Dict[str, Any]:
    image = read_env_setting(IMAGE_SETTING, DEFAULT_IMAGE)
    if not IMAGE_REF.match(image) or ".." in image:
        raise ToolError("Configured GPU_COMPUTE_IMAGE is not a valid container image reference.")

    cpus_raw = read_env_setting(CPUS_SETTING, DEFAULT_CPUS)
    try:
        cpus_val = float(cpus_raw)
        if not (0.1 <= cpus_val <= 256.0):
            raise ValueError
        cpus = str(int(cpus_val)) if cpus_val.is_integer() else str(cpus_val)
    except ValueError:
        raise ToolError("Configured GPU_COMPUTE_CPUS must be a number between 0.1 and 256.")

    memory = read_env_setting(MEMORY_SETTING, DEFAULT_MEMORY)
    if not MEM_LIMIT.match(memory):
        raise ToolError("Configured GPU_COMPUTE_MEMORY must look like 8g, 12g or 4096m.")

    shm_size = read_env_setting(SHM_SETTING, DEFAULT_SHM_SIZE)
    if not MEM_LIMIT.match(shm_size):
        raise ToolError("Configured GPU_COMPUTE_SHM_SIZE must look like 1g, 2g or 512m.")

    pids_raw = read_env_setting(PIDS_SETTING, str(DEFAULT_PIDS_LIMIT))
    try:
        pids_limit = int(pids_raw)
        if not (16 <= pids_limit <= 4096):
            raise ValueError
    except ValueError:
        raise ToolError("Configured GPU_COMPUTE_PIDS_LIMIT must be an integer between 16 and 4096.")

    vram_raw = read_env_setting(VRAM_FRACTION_SETTING, "")
    vram_fraction: Optional[float] = None
    if vram_raw:
        try:
            vram_val = float(vram_raw)
            if not (0.05 <= vram_val <= 1.0):
                raise ValueError
            vram_fraction = round(vram_val, 4)
        except ValueError:
            raise ToolError("Configured GPU_COMPUTE_VRAM_FRACTION must be a number between 0.05 and 1.0.")

    python_bin = read_env_setting(PYTHON_SETTING, DEFAULT_PYTHON)
    if not PYTHON_BIN.match(python_bin) or ".." in python_bin:
        raise ToolError("Configured GPU_COMPUTE_PYTHON must name a container Python binary such as python or python3.")

    return {
        "image": image,
        "cpus": cpus,
        "memory": memory,
        "shm_size": shm_size,
        "pids_limit": pids_limit,
        "vram_fraction": vram_fraction,
        "python": python_bin,
    }


def is_dangerous_workspace(real: Path, log_dir: Optional[Path] = None) -> bool:
    """Reject root directories, UNC paths, home/system folders, and anything overlapping plugin/cache/cage state."""
    if str(real).startswith(("\\\\", "//")):
        return True
    if real == real.parent:
        return True
    if any(part.lower() == ".claude-cage" for part in real.parts):
        return True
    try:
        if (real / ".claude-cage").exists():
            return True
    except OSError:
        pass

    protected_overlap: List[Path] = [Path(os.path.realpath(HERE))]
    try:
        protected_overlap.append(Path(os.path.realpath(log_dir or cache_dir())))
    except OSError:
        pass
    try:
        home = Path(os.path.realpath(Path.home()))
        if same_path(real, home):
            return True
        protected_overlap.append(home / ".claude-cage")
    except OSError:
        pass

    for protected in protected_overlap:
        if paths_overlap(real, protected):
            return True

    if IS_WINDOWS:
        win_trees = [
            os.environ.get("SystemRoot") or r"C:\Windows",
            os.environ.get("ProgramFiles") or r"C:\Program Files",
            os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)",
            os.environ.get("ProgramData") or r"C:\ProgramData",
        ]
        for raw_dir in win_trees:
            if raw_dir:
                try:
                    sys_path = Path(os.path.realpath(raw_dir))
                    if same_or_inside(real, sys_path):
                        return True
                except OSError:
                    pass
        for env_key in ("APPDATA", "LOCALAPPDATA"):
            val = os.environ.get(env_key)
            if val:
                try:
                    if same_path(real, Path(os.path.realpath(val))):
                        return True
                except OSError:
                    pass
    else:
        posix_trees = ("/etc", "/proc", "/sys", "/dev", "/boot", "/root", "/bin", "/sbin",
                       "/lib", "/lib64", "/usr", "/run", "/System", "/Library",
                       "/var/lib", "/var/log", "/var/run", "/var/spool", "/var/cache")
        for raw_dir in posix_trees:
            sys_path = Path(raw_dir)
            if same_or_inside(real, sys_path):
                return True
        posix_exact = ("/var", "/opt", "/home", "/Users")
        for raw_dir in posix_exact:
            if same_path(real, Path(raw_dir)):
                return True
    return False


def resolve_workspace(default_project: Path, log_dir: Optional[Path] = None) -> Path:
    """Resolve optional host-configured GPU_COMPUTE_WORKSPACE override, or fall back to default_project."""
    raw = os.environ.get(WORKSPACE_SETTING, "")
    if len(raw) > 1000 or has_control_chars(raw) or "\x00" in raw:
        raise ToolError("Configured GPU_COMPUTE_WORKSPACE is not a valid folder path.")
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1].strip()
    if not raw:
        real_default = Path(os.path.realpath(default_project))
        if is_dangerous_workspace(real_default, log_dir=log_dir):
            raise ToolError(
                "Active project folder points to a restricted root, system, home, or plugin folder. "
                "Open a specific project subfolder or configure GPU_COMPUTE_WORKSPACE instead."
            )
        return real_default
    if raw.startswith(("\\\\", "//")):
        raise ToolError("Configured GPU_COMPUTE_WORKSPACE must be a local folder path, not a network or device path.")
    expanded = os.path.expanduser(raw)
    if expanded.startswith(("\\\\", "//")):
        raise ToolError("Configured GPU_COMPUTE_WORKSPACE must be a local folder path, not a network or device path.")
    candidate = Path(expanded)
    if not candidate.is_absolute() or candidate.drive.startswith("\\\\"):
        raise ToolError(
            "Configured GPU_COMPUTE_WORKSPACE must be an absolute local folder path "
            "(or leave empty to use the active project)."
        )
    try:
        real = Path(os.path.realpath(candidate))
        if not real.is_dir():
            raise OSError("not a folder")
    except OSError:
        raise ToolError(
            "Configured GPU_COMPUTE_WORKSPACE does not point to an existing folder. "
            "Update the Workspace directory setting or leave it empty."
        )
    if is_dangerous_workspace(real, log_dir=log_dir):
        raise ToolError(
            "Configured GPU_COMPUTE_WORKSPACE points to a restricted root, system, home, or plugin folder. "
            "Choose a specific project subfolder instead."
        )
    return real


# ---------------------------------------------------------------- the server

class Job:
    def __init__(self, job_id: str, container_name: str, display_command: List[str], project: Path, cwd: Path,
                 log_path: Path, log_shown: str, timeout: int):
        self.id = job_id
        self.container_name = container_name
        self.display_command = display_command
        self.project = project
        self.cwd = cwd
        self.log_path = log_path
        self.log_shown = log_shown
        self.timeout = timeout
        self.started = time.time()
        self.started_mono = time.monotonic()
        self.ended: Optional[float] = None
        self.elapsed: Optional[float] = None
        self.exit_code: Optional[int] = None
        self.state = "running"
        self.cancel_requested = False
        self.timed_out = False
        self.log_truncated = False
        self.proc: Optional[subprocess.Popen] = None
        self.log_thread: Optional[threading.Thread] = None
        self.done = threading.Event()


class GpuServer:
    def __init__(self, project: Path, tools: List[Dict[str, Any]], log_dir: Optional[Path] = None):
        self.default_project = Path(os.path.realpath(project))
        self.log_dir = log_dir or cache_dir()
        try:
            self.project = resolve_workspace(self.default_project, log_dir=self.log_dir)
        except ToolError:
            self.project = self.default_project
        self.tools = tools
        self.server_nonce = secrets.token_hex(4)
        self.jobs: Dict[str, Job] = {}
        self.order: List[str] = []
        self.lock = threading.Lock()
        self.closing = threading.Event()

    def active_project(self) -> Path:
        project = resolve_workspace(self.default_project, log_dir=self.log_dir)
        self.project = project
        return project

    # -- sanitization & paths

    def redact_text(self, text: str) -> str:
        """Scrub host paths, username, .claude-cage paths, and physical GPU UUIDs
        before returning logs or diagnostics across the MCP boundary."""
        out = GPU_UUID_RE.sub("GPU-<redacted>", text)
        lowered = out.lower()
        if ".claude-cage" in lowered or "cageprofile" in lowered:
            out = CAGE_PATH_RE.sub("<redacted>", out)
        replacements = [
            (str(self.project), "/workspace"),
            (str(self.log_dir), "<cache>"),
            (str(HERE), "<plugin>"),
        ]
        if self.default_project != self.project:
            replacements.insert(1, (str(self.default_project), "/workspace"))
        try:
            home = str(Path.home())
            if home:
                replacements.append((home, "<home>"))
        except Exception:
            pass
        for raw, mask in replacements:
            if not raw:
                continue
            posix = raw.replace("\\", "/")
            variants = {raw, posix}
            if "\\" in raw:
                variants.add(raw.replace("\\", "\\\\"))
            # Also match 9p mountinfo drive-stripped, octal-space, and JSON-escaped forms (/Users/Foo\040Bar/...)
            # Never strip into "/" or a short single-segment path like "/MV" which would corrupt ordinary log text.
            if len(posix) >= 3 and posix[1:3] == ":/":
                no_drive = posix[2:]
                segments = [seg for seg in no_drive.split("/") if seg]
                if len(segments) >= 2 and len(no_drive) >= 8:
                    variants.add(no_drive)
                    variants.add(no_drive.replace(" ", r"\040"))
                    variants.add(no_drive.replace(" ", r"\\040"))
            variants.add(posix.replace(" ", r"\040"))
            variants.add(posix.replace(" ", r"\\040"))
            for variant in sorted(variants, key=len, reverse=True):
                if not variant or variant in ("/", "\\"):
                    continue
                if IS_WINDOWS:
                    out = re.sub(re.escape(variant), lambda _m, m=mask: m, out, flags=re.IGNORECASE)
                else:
                    out = out.replace(variant, mask)
        user_tokens = set()
        for candidate in (os.environ.get("USERNAME"), os.environ.get("USER")):
            if candidate and len(candidate) >= 3:
                user_tokens.add(candidate)
        try:
            home_name = Path.home().name
            if home_name and len(home_name) >= 3:
                user_tokens.add(home_name)
        except Exception:
            pass
        expanded_tokens = set()
        for tok in user_tokens:
            expanded_tokens.add(tok)
            if " " in tok:
                expanded_tokens.add(tok.replace(" ", r"\040"))
                expanded_tokens.add(tok.replace(" ", r"\\040"))
        for uvar in sorted(expanded_tokens, key=len, reverse=True):
            out = re.sub(re.escape(uvar), "<user>", out, flags=re.IGNORECASE)
        return out

    def sanitize_error(self, text: str) -> str:
        """Strip host absolute paths and sensitive signals from any host-side diagnostic."""
        return self.redact_text(text).strip()

    def project_path(self, value: Any, field: str, project: Optional[Path] = None) -> Path:
        """A path given relative to the project root that stays inside it."""
        root = project or self.project
        text = plain_string(value, field)
        candidate = Path(text)
        if candidate.is_absolute() or candidate.drive or text.startswith(("/", "\\")):
            raise ToolError(f"{field} must be relative to the project root, for example src or runs/train.log.")
        parts = [p for p in re.split(r"[\\/]", text) if p]
        if ".." in parts:
            raise ToolError(f"{field} must not contain '..'.")
        if has_windows_reserved_name(parts):
            raise ToolError(f"{field} uses a reserved device name, colon, or trailing dot/space.")
        return root / candidate

    def checked_inside(self, path: Path, field: str, project: Optional[Path] = None) -> Path:
        root = project or self.project
        real = Path(os.path.realpath(path))
        if not same_or_inside(real, root):
            raise ToolError(f"{field} points outside the project.")
        return real

    def open_safe_project_log(self, value: Any, project: Path, truncate: bool = False) -> Tuple[BinaryIO, str]:
        """Validate log_file and open a single write-only handle inside project without following
        symlinks or Windows reparse points/junctions. Never reopened by path or read back by host.
        By default does not truncate on open so callers can defer truncation until the job launches."""
        path = self.project_path(value, "log_file", project)
        if path.suffix.lower() not in (".log", ".txt"):
            raise ToolError("log_file must end in .log or .txt.")
        rel_parts = [p for p in Path(plain_string(value, "log_file")).parts if p not in ("", ".")]
        if not rel_parts:
            raise ToolError("log_file must name a plain file in the project.")
        shown = Path(*rel_parts).as_posix()

        if not IS_WINDOWS:
            import fcntl
            o_nofollow = getattr(os, "O_NOFOLLOW", 0)
            o_directory = getattr(os, "O_DIRECTORY", 0)
            o_nonblock = getattr(os, "O_NONBLOCK", 0)
            try:
                dir_fd = os.open(str(project), os.O_RDONLY | o_directory)
            except OSError:
                raise ToolError("log_file parent must be a real folder inside the project.")
            try:
                for seg in rel_parts[:-1]:
                    try:
                        os.mkdir(seg, 0o755, dir_fd=dir_fd)
                    except FileExistsError:
                        pass
                    except OSError:
                        raise ToolError("log_file parent folder could not be created.")
                    try:
                        next_fd = os.open(seg, os.O_RDONLY | o_directory | o_nofollow, dir_fd=dir_fd)
                    except OSError:
                        raise ToolError("log_file parent must be a real folder inside the project.")
                    os.close(dir_fd)
                    dir_fd = next_fd
                flags = os.O_WRONLY | os.O_CREAT | o_nofollow | o_nonblock
                try:
                    fd = os.open(rel_parts[-1], flags, 0o600, dir_fd=dir_fd)
                except OSError:
                    raise ToolError("log_file must name a plain file in the project.")
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise ToolError("log_file must name a plain file in the project.")
                    if truncate:
                        os.ftruncate(fd, 0)
                    if o_nonblock:
                        cur_flags = fcntl.fcntl(fd, fcntl.F_GETFL)
                        fcntl.fcntl(fd, fcntl.F_SETFL, cur_flags & ~o_nonblock)
                except ToolError:
                    os.close(fd)
                    raise
                except OSError:
                    os.close(fd)
                    raise ToolError("log_file must name a plain file in the project.")
                return os.fdopen(fd, "wb"), shown
            finally:
                os.close(dir_fd)

        # Windows: walk each segment checking reparse points/junctions, open WITHOUT O_TRUNC,
        # and verify the OS handle's final kernel path is strictly inside project before returning.
        cur = project
        for seg in rel_parts[:-1]:
            cur = cur / seg
            try:
                st = os.lstat(cur)
                if is_reparse_or_link(st) or not stat.S_ISDIR(st.st_mode):
                    raise ToolError("log_file parent must be a real folder inside the project.")
            except FileNotFoundError:
                try:
                    os.mkdir(cur)
                except OSError:
                    raise ToolError("log_file parent folder could not be created.")
                st = os.lstat(cur)
                if is_reparse_or_link(st) or not stat.S_ISDIR(st.st_mode):
                    raise ToolError("log_file parent must be a real folder inside the project.")
        target = cur / rel_parts[-1]
        try:
            st = os.lstat(target)
            if is_reparse_or_link(st) or not stat.S_ISREG(st.st_mode):
                raise ToolError("log_file must name a plain file in the project.")
        except FileNotFoundError:
            pass
        try:
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0))
        except OSError:
            raise ToolError("log_file could not be opened safely in the project.")
        try:
            verify_windows_handle_inside(fd, project)
            if truncate:
                os.ftruncate(fd, 0)
        except Exception:
            os.close(fd)
            raise
        return os.fdopen(fd, "wb"), shown

    def resolve_cwd(self, value: Any, project: Optional[Path] = None) -> Path:
        root = project or self.project
        if value is None or value == "" or value == ".":
            return root
        real = self.checked_inside(self.project_path(value, "cwd", root), "cwd", root)
        if not real.is_dir():
            raise ToolError(f"cwd is not a folder in the project: {value}")
        return real

    def shown_path(self, path: Path, project: Optional[Path] = None) -> str:
        """Project-relative path for display; never expose host paths outside the project."""
        root = project or self.project
        real = Path(os.path.realpath(path))
        if same_or_inside(real, root):
            rel = os.path.relpath(real, root)
            return "." if rel == "." else Path(rel).as_posix()
        return "<cache>"

    def container_workdir(self, cwd: Path, project: Optional[Path] = None) -> str:
        rel = self.shown_path(cwd, project)
        return "/workspace" if rel == "." else f"/workspace/{rel}"

    def require_docker(self) -> str:
        docker = find_docker()
        if not docker:
            raise ToolError("Docker CLI was not found. Start Docker Desktop with GPU support before calling this tool.")
        return docker

    def build_docker_run(
        self,
        docker: str,
        config: Dict[str, Any],
        container_name: str,
        job_id: Optional[str],
        workdir: str,
        mount_project: bool,
        devices: Optional[str],
        extra_env: Dict[str, str],
        inner_command: List[str],
        project: Optional[Path] = None,
        interactive: bool = False,
    ) -> List[str]:
        """Construct a hardened offline GPU container invocation."""
        cmd: List[str] = [
            docker, "run", "--rm", "--init", "--pull=never", "--log-driver=none",
            "--name", container_name,
            "--label", "gpu-compute.managed=1",
            "--label", f"gpu-compute.server={self.server_nonce}",
        ]
        if interactive:
            cmd.append("-i")
        if job_id:
            cmd += ["--label", f"gpu-compute.job={job_id}"]

        # Hard isolation: zero network, dropped capabilities, no privilege escalation, read-only rootfs.
        cmd += [
            "--network=none",
            "--gpus", "all",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--read-only",
            "--tmpfs", f"/tmp:rw,nosuid,nodev,size={DEFAULT_TMPFS_SIZE}",
            "--tmpfs", "/run:rw,nosuid,nodev,size=64m",
            "--shm-size", config["shm_size"],
            "--cpus", config["cpus"],
            "--memory", config["memory"],
            "--pids-limit", str(config["pids_limit"]),
        ]
        if not IS_WINDOWS and hasattr(os, "getuid") and hasattr(os, "getgid"):
            cmd += ["--user", f"{os.getuid()}:{os.getgid()}"]

        if mount_project:
            cmd += ["--mount", bind_mount_arg(project or self.project, "/workspace", readonly=False)]
        if IS_WINDOWS and os.environ.get("GPU_COMPUTE_D3D12", "1") != "0":
            # Minimal read-only mount: only WSL2 GPU runtime libs + NVIDIA driver directory
            # (never the full Windows DriverStore) plus /dev/dri for Mesa D3D12 acceleration.
            cmd += ["-v", "/usr/lib/wsl/lib:/usr/lib/wsl/lib:ro", "--device", "/dev/dri"]
            for drv in find_nvidia_wsl_drivers():
                cmd += ["-v", f"/usr/lib/wsl/drivers/{drv}:/usr/lib/wsl/drivers/{drv}:ro"]

        cmd += ["--workdir", workdir]

        # Clean, deterministic container environment (zero host env inherited; forced UTC & offline flags).
        container_env: Dict[str, str] = {
            "TZ": "UTC",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "HOME": "/tmp/home",
            "TMPDIR": "/tmp",
            "XDG_RUNTIME_DIR": "/tmp/runtime",
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONPATH": "/opt/gpu-sandbox",
            "TORCH_HOME": "/tmp/torch",
            "XDG_CACHE_HOME": "/tmp/cache",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "WANDB_MODE": "disabled",
            "NVIDIA_DRIVER_CAPABILITIES": "all",
        }
        if IS_WINDOWS and os.environ.get("GPU_COMPUTE_D3D12", "1") != "0":
            container_env["LD_LIBRARY_PATH"] = "/usr/lib/wsl/lib"
            container_env["GALLIUM_DRIVER"] = "d3d12"
            container_env["MESA_D3D12_DEFAULT_ADAPTER_NAME"] = "NVIDIA"
            container_env["LIBGL_ALWAYS_SOFTWARE"] = "0"
        if config["vram_fraction"] is not None:
            container_env["GPU_COMPUTE_VRAM_FRACTION"] = str(config["vram_fraction"])
        if devices is not None:
            container_env["CUDA_VISIBLE_DEVICES"] = devices
        container_env.update(extra_env)

        for key, value in container_env.items():
            cmd += ["-e", f"{key}={value}"]

        cmd.append(config["image"])
        cmd += inner_command
        return cmd

    def remove_container(self, container_name: str, timeout: int = DOCKER_OP_TIMEOUT) -> None:
        docker = find_docker()
        if not docker:
            return
        run_quick([docker, "rm", "-f", container_name], timeout=timeout)

    # -- tools

    def gpu_info(self, arguments: Dict[str, Any], _cancel: threading.Event) -> Dict[str, Any]:
        if arguments:
            unknown = sorted(set(arguments.keys()))
            raise ToolError(f"gpu_info does not accept arguments: {', '.join(unknown)}.")
        docker = self.require_docker()
        config = parse_config()
        project = self.active_project()

        # Run GPU metrics and PyTorch/OpenGL probe INSIDE an isolated, network-disabled container
        # by streaming the read-only probe script via stdin (works with both the bundled Dockerfile
        # image and official PyTorch images, without bind-mounting host plugin files).
        try:
            probe_script = PROBE_PATH.read_text(encoding="utf-8")
        except OSError as exc:
            raise ToolError(f"GPU probe script is missing: {self.sanitize_error(str(exc))}")

        probe_name = f"gpu-compute-probe-{self.server_nonce}-{secrets.token_hex(3)}"
        cmd = self.build_docker_run(
            docker=docker,
            config=config,
            container_name=probe_name,
            job_id=None,
            workdir="/tmp",
            mount_project=False,
            devices=None,
            extra_env={},
            inner_command=[config["python"], "-"],
            interactive=True,
        )
        res = run_quick(cmd, timeout=PROBE_TIMEOUT, stdin_text=probe_script)
        if res["code"] != 0:
            self.remove_container(probe_name, timeout=10)
            raw_err = (res["err"] or res["out"])[-1500:]
            detail = self.sanitize_error(raw_err)
            if "unable to find image" in raw_err.lower() or "no such image" in raw_err.lower():
                raise ToolError(
                    f"Configured container image '{config['image']}' is not present locally "
                    f"(--pull=never is enforced for offline isolation). Build or load it locally first. Detail: {detail}"
                )
            raise ToolError(f"GPU container probe failed: {detail}")
        lines = res["out"].strip().splitlines()
        if not lines:
            raise ToolError("GPU container probe returned no output.")
        try:
            payload = json.loads(lines[-1])
        except ValueError:
            raise ToolError(f"GPU container probe returned unreadable output: {self.sanitize_error(res['out'][-500:])}")

        py_info = dict(payload.get("python", {})) if isinstance(payload.get("python"), dict) else {}
        if isinstance(py_info.get("torch_error"), str):
            py_info["torch_error"] = self.redact_text(py_info["torch_error"])
        gfx_info = dict(payload["graphics"]) if isinstance(payload.get("graphics"), dict) else None
        if gfx_info is not None and isinstance(gfx_info.get("gl_error"), str):
            gfx_info["gl_error"] = self.redact_text(gfx_info["gl_error"])
        gpu_error = self.redact_text(payload["gpu_error"]) if isinstance(payload.get("gpu_error"), str) else None

        return {
            "backend": "docker-gpu-sandbox",
            "gpus": payload.get("gpus", []),
            **({"gpu_error": gpu_error} if gpu_error is not None else {}),
            "python": py_info,
            **({"graphics": gfx_info} if gfx_info is not None else {}),
            "limits": {
                "network": "none",
                "cpus": config["cpus"],
                "memory": config["memory"],
                "shm_size": config["shm_size"],
                "pids_limit": config["pids_limit"],
                "vram_fraction": config["vram_fraction"],
                "workspace_override": not same_path(project, self.default_project),
            },
        }

    def query_gpu_memory_totals(self, docker: str, config: Dict[str, Any], running_jobs: List[Job]) -> List[Dict[str, str]]:
        """Query aggregate numeric GPU memory usage without exposing any host processes or UUIDs."""
        smi_cmd = [
            "nvidia-smi",
            "--query-gpu=index,memory.used,memory.free,memory.total",
            "--format=csv,noheader,nounits",
        ]
        res: Optional[Dict[str, Any]] = None
        if running_jobs:
            res = run_quick([docker, "exec", running_jobs[0].container_name] + smi_cmd, timeout=15)
        if res is None or res["code"] != 0:
            probe_name = f"gpu-compute-mem-{self.server_nonce}-{secrets.token_hex(3)}"
            cmd = self.build_docker_run(
                docker=docker,
                config=config,
                container_name=probe_name,
                job_id=None,
                workdir="/tmp",
                mount_project=False,
                devices=None,
                extra_env={},
                inner_command=smi_cmd,
            )
            res = run_quick(cmd, timeout=30)
            if res["code"] != 0:
                self.remove_container(probe_name, timeout=10)
                return []
        keys = ("index", "memory_used_mib", "memory_free_mib", "memory_total_mib")
        return [dict(zip(keys, row)) for row in csv_rows(res["out"]) if len(row) >= len(keys)]

    def count_container_processes(self, docker: str, container_name: str) -> Optional[int]:
        res = run_quick([docker, "top", container_name, "-o", "pid"], timeout=10)
        if res["code"] != 0:
            return None
        lines = [line.strip() for line in res["out"].splitlines() if line.strip()]
        return max(0, len(lines) - 1)  # exclude header row

    def gpu_processes(self, arguments: Dict[str, Any], _cancel: threading.Event) -> Dict[str, Any]:
        """List ONLY managed gpu-compute jobs and aggregate numeric VRAM totals.
        Never exposes unrelated host processes, host PIDs, host paths, or GPU UUIDs."""
        if arguments:
            unknown = sorted(set(arguments.keys()))
            raise ToolError(f"gpu_processes does not accept arguments: {', '.join(unknown)}.")
        docker = self.require_docker()
        config = parse_config()

        with self.lock:
            running_jobs = [self.jobs[i] for i in reversed(self.order) if self.jobs[i].state == "running"]

        active: List[Dict[str, Any]] = []
        for job in running_jobs:
            with self.lock:
                state = job.state
            entry: Dict[str, Any] = {
                "job_id": job.id,
                "state": state,
                "elapsed_seconds": round(time.monotonic() - job.started_mono, 1),
                "cwd": self.shown_path(job.cwd, job.project),
                "command": job.display_command,
            }
            count = self.count_container_processes(docker, job.container_name)
            if count is not None:
                entry["container_processes"] = count
            active.append(entry)

        return {
            "backend": "docker-gpu-sandbox",
            "jobs": active,
            "gpu_memory": self.query_gpu_memory_totals(docker, config, running_jobs),
        }

    def gpu_run(self, arguments: Dict[str, Any], cancel: threading.Event) -> Dict[str, Any]:
        allowed_fields = {
            "runner", "args", "cwd", "cuda_visible_devices", "env",
            "log_file", "timeout_seconds", "wait_seconds", "tail_bytes",
            "virtual_display",
        }
        unknown = sorted(set(arguments.keys()) - allowed_fields)
        if unknown:
            raise ToolError(f"Unsupported arguments for gpu_run: {', '.join(unknown)}.")

        runner = arguments.get("runner")
        if runner not in ("python", "pytest", "uv"):
            raise ToolError("runner must be python, pytest or uv.")
        args = arguments.get("args")
        if not isinstance(args, list) or len(args) > 64 or not all(isinstance(a, str) for a in args):
            raise ToolError("args must be a list of at most 64 strings.")
        if any(has_control_chars(a, allow_newlines=True) or "\x00" in a or len(a) > 1000 for a in args):
            raise ToolError("args must not contain control characters or items over 1000 characters.")
        if runner in ("python", "uv") and not args:
            raise ToolError(f"args must name what {runner} should run, for example [\"train.py\"].")

        project = self.active_project()
        cwd = self.resolve_cwd(arguments.get("cwd"), project)
        timeout = int_arg(arguments, "timeout_seconds", DEFAULT_TIMEOUT, 1, MAX_TIMEOUT)
        wait = int_arg(arguments, "wait_seconds", DEFAULT_WAIT, 0, MAX_WAIT)
        tail = int_arg(arguments, "tail_bytes", DEFAULT_TAIL, MIN_TAIL, MAX_TAIL)

        devices = arguments.get("cuda_visible_devices")
        if devices is not None:
            if not isinstance(devices, str) or len(devices) > 64 or not GPU_INDEXES.match(devices):
                raise ToolError("cuda_visible_devices must be comma-separated GPU indexes such as '0' or '0,1'.")

        if "env" not in arguments:
            extra_raw: Any = {}
        else:
            extra_raw = arguments["env"]
        if not isinstance(extra_raw, dict) or len(extra_raw) > 32:
            raise ToolError("env must be an object with at most 32 variables.")
        extra_env: Dict[str, str] = {}
        seen_upper = set()
        for key, value in extra_raw.items():
            upper = key.upper() if isinstance(key, str) else ""
            if (not isinstance(key, str) or "\n" in key or "\r" in key or not ENV_NAME.match(key)
                    or upper in FORBIDDEN_ENV_EXACT
                    or upper.startswith(FORBIDDEN_ENV_PREFIXES)):
                raise ToolError(f"env variable name {key!r} is not allowed.")
            if upper in seen_upper:
                raise ToolError(f"env variable name {key!r} conflicts case-insensitively with another variable.")
            if not isinstance(value, str) or len(value) > 1000 or has_control_chars(value):
                raise ToolError(f"env variable {key} must be a single-line string of at most 1000 characters.")
            seen_upper.add(upper)
            extra_env[key] = value

        virtual_display = arguments.get("virtual_display", False)
        if not isinstance(virtual_display, bool):
            raise ToolError("virtual_display must be a boolean.")

        docker = self.require_docker()
        config = parse_config()

        if runner == "python":
            inner_command = [config["python"]] + args
            display_command = ["python"] + args
        elif runner == "pytest":
            inner_command = [config["python"], "-m", "pytest"] + args
            display_command = ["python", "-m", "pytest"] + args
        else:
            inner_command = ["uv", "--offline"] + args
            display_command = ["uv", "--offline"] + args

        if virtual_display:
            inner_command = [
                "xvfb-run", "-a", "-s", "-screen 0 1280x720x24 +extension GLX +render -noreset", "--",
            ] + inner_command
            display_command = ["xvfb-run"] + display_command

        has_log_file = "log_file" in arguments
        if has_log_file:
            if arguments["log_file"] is None:
                raise ToolError("log_file must be a project-relative .log or .txt path.")
            # Validate syntax/extension before reserving a slot without touching disk yet.
            log_candidate = self.project_path(arguments["log_file"], "log_file", project)
            if log_candidate.suffix.lower() not in (".log", ".txt"):
                raise ToolError("log_file must end in .log or .txt.")

        with self.lock:
            if self.closing.is_set():
                raise ToolError("The server is shutting down.")
            running = sum(1 for j in self.jobs.values() if j.state == "running")
            if running >= MAX_RUNNING:
                raise ToolError(f"{running} jobs are already running; wait for one or cancel it with gpu_job.")
            job_id = time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(2)
            while job_id in self.jobs:
                job_id = time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(2)
            active_logs = {os.path.normcase(str(j.log_path)) for j in self.jobs.values() if j.state == "running"}
            private_log_path = self.log_dir / f"{job_id}.log"
            active_logs.add(os.path.normcase(str(private_log_path)))
            container_name = f"gpu-compute-{job_id}"
            job = Job(job_id, container_name, display_command, project, cwd, private_log_path, "<cache>", timeout)
            # Reserve the job slot atomically before opening logs or Popen so MAX_RUNNING and stop_all() cannot race.
            self.jobs[job_id] = job
            self.order.append(job_id)

        mirror_fh: Optional[BinaryIO] = None
        private_log_created = False

        def finish_cancelled_before_start() -> Dict[str, Any]:
            nonlocal mirror_fh
            if mirror_fh is not None:
                try:
                    mirror_fh.close()
                except OSError:
                    pass
                mirror_fh = None
            try:
                self.log_dir.mkdir(parents=True, exist_ok=True)
                if not private_log_path.exists():
                    with open(private_log_path, "wb"):
                        pass
            except OSError:
                pass
            ended = time.time()
            elapsed = round(time.monotonic() - job.started_mono, 3)
            with self.lock:
                job.state = "cancelled"
                job.ended = ended
                job.elapsed = elapsed
                self.forget_old_jobs()
            job.done.set()
            return self.report(job, None, tail)

        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            prune_logs(self.log_dir, protect=active_logs)

            docker_cmd = self.build_docker_run(
                docker=docker,
                config=config,
                container_name=container_name,
                job_id=job_id,
                workdir=self.container_workdir(cwd, project),
                mount_project=True,
                devices=devices,
                extra_env=extra_env,
                inner_command=inner_command,
                project=project,
            )

            with self.lock:
                shutting_down = self.closing.is_set()
                cancelled = job.cancel_requested
            if shutting_down:
                raise ToolError("The server is shutting down.")
            if cancelled:
                return finish_cancelled_before_start()

            if has_log_file:
                mirror_fh, log_shown = self.open_safe_project_log(arguments["log_file"], project, truncate=False)
                with self.lock:
                    job.log_shown = log_shown

            popen: Dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE,
                                     "stderr": subprocess.STDOUT, "bufsize": 0, "shell": False}
            if IS_WINDOWS:
                popen["creationflags"] = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
            else:
                popen["start_new_session"] = True
            with self.lock:
                shutting_down = self.closing.is_set()
                cancelled = job.cancel_requested
            if shutting_down:
                raise ToolError("The server is shutting down.")
            if cancelled:
                return finish_cancelled_before_start()
            try:
                # Touch the private authoritative log file before starting the container so immediate reads succeed.
                with open(private_log_path, "wb"):
                    pass
                private_log_created = True
                proc = subprocess.Popen(docker_cmd, **popen)
            except OSError as exc:
                raise ToolError(f"Could not start container runtime: {self.sanitize_error(str(exc))}")
        except Exception:
            if mirror_fh is not None:
                try:
                    mirror_fh.close()
                except OSError:
                    pass
            if private_log_created:
                try:
                    private_log_path.unlink(missing_ok=True)
                except OSError:
                    pass
            with self.lock:
                job.state = "cancelled" if (job.cancel_requested or self.closing.is_set()) else "failed"
                self.jobs.pop(job_id, None)
                if job_id in self.order:
                    self.order.remove(job_id)
            job.done.set()
            raise

        with self.lock:
            job.proc = proc
            self.forget_old_jobs()
            shutting_down = self.closing.is_set()
            cancelled = job.cancel_requested
        if shutting_down or cancelled:
            if mirror_fh is not None:
                try:
                    mirror_fh.close()
                except OSError:
                    pass
            self.stop(job)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            ended = time.time()
            elapsed = round(time.monotonic() - job.started_mono, 3)
            with self.lock:
                job.state = "cancelled"
                job.ended = ended
                job.elapsed = elapsed
            job.done.set()
            if shutting_down:
                raise ToolError("The server is shutting down.")
            return self.report(job, None, tail)

        log_thread_started = False
        try:
            job.log_thread = threading.Thread(
                target=self.pump_log, args=(job, max_log_bytes(), mirror_fh), name=f"log-{job_id}", daemon=True,
            )
            watch_thread = threading.Thread(target=self.watch, args=(job,), name=f"job-{job_id}", daemon=True)
            job.log_thread.start()
            log_thread_started = True
            watch_thread.start()
        except Exception:
            if not log_thread_started and mirror_fh is not None:
                try:
                    mirror_fh.close()
                except OSError:
                    pass
            self.stop(job)
            if log_thread_started and job.log_thread is not None:
                job.log_thread.join(timeout=2.0)
            elif proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            with self.lock:
                job.state = "failed"
                self.jobs.pop(job_id, None)
                if job_id in self.order:
                    self.order.remove(job_id)
            job.done.set()
            raise

        self.wait_for(job, wait, cancel)
        return self.report(job, None, tail)

    def gpu_job(self, arguments: Dict[str, Any], cancel: threading.Event) -> Dict[str, Any]:
        allowed_fields = {"job_id", "action", "wait_seconds", "log_offset", "tail_bytes"}
        unknown = sorted(set(arguments.keys()) - allowed_fields)
        if unknown:
            raise ToolError(f"Unsupported arguments for gpu_job: {', '.join(unknown)}.")

        job_id = arguments.get("job_id")
        action = arguments.get("action", "status")
        if action not in ("status", "cancel"):
            raise ToolError("action must be status or cancel.")
        wait = int_arg(arguments, "wait_seconds", DEFAULT_JOB_WAIT, 0, MAX_WAIT)
        offset = int_arg(arguments, "log_offset", None, 0, None, allow_none=True)
        tail = int_arg(arguments, "tail_bytes", DEFAULT_TAIL, MIN_TAIL, MAX_TAIL)
        if job_id is None or job_id == "":
            if action == "cancel":
                raise ToolError("cancel needs a job_id.")
            with self.lock:
                jobs = [self.jobs[i] for i in reversed(self.order)]
            return {"jobs": [self.summary(job) for job in jobs],
                    "note": "Jobs started since this tool started."}
        if not isinstance(job_id, str) or not JOB_ID.match(job_id):
            raise ToolError("job_id is not valid; call gpu_job without job_id to list jobs.")
        with self.lock:
            job = self.jobs.get(job_id)
        if job is None:
            raise ToolError(f"No job {job_id}. Jobs end when the tool stops; call gpu_job without job_id to list jobs.")
        if action == "cancel":
            should_stop = False
            with self.lock:
                if job.state == "running":
                    job.cancel_requested = True
                    should_stop = True
            if should_stop:
                threading.Thread(target=self.stop, args=(job,), daemon=True).start()
                self.wait_for(job, int(STOP_GRACE) + 10, cancel)
        else:
            self.wait_for(job, wait, cancel)
        return self.report(job, offset, tail)

    # -- jobs

    def pump_log(self, job: Job, limit: int, mirror_fh: Optional[BinaryIO] = None) -> None:
        """Stream container output through redaction to the private log file (and optional
        pre-opened project mirror handle) up to `limit` bytes, then drain remaining bytes
        without blocking the child process."""
        proc = job.proc
        if proc is None or proc.stdout is None:
            if mirror_fh is not None:
                try:
                    mirror_fh.close()
                except OSError:
                    pass
            return
        written = 0
        truncated = False
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        buf = ""

        def emit_text(fh: BinaryIO, text: str, already_redacted: bool = False) -> None:
            nonlocal written, truncated, mirror_fh
            if not text or truncated:
                return
            redacted = text if already_redacted else self.redact_text(text)
            data = redacted.encode("utf-8", errors="replace")
            remaining = limit - written
            if remaining > 0:
                to_write = data[:remaining]
                fh.write(to_write)
                if mirror_fh is not None:
                    try:
                        mirror_fh.write(to_write)
                    except OSError:
                        try:
                            mirror_fh.close()
                        except OSError:
                            pass
                        mirror_fh = None
                written += len(to_write)
                if len(to_write) < len(data):
                    marker = f"\n[gpu-compute] log output truncated after {limit} bytes\n".encode("utf-8")
                    fh.write(marker)
                    if mirror_fh is not None:
                        try:
                            mirror_fh.write(marker)
                        except OSError:
                            pass
                    truncated = True
                    with self.lock:
                        job.log_truncated = True
                fh.flush()
                if mirror_fh is not None:
                    try:
                        mirror_fh.flush()
                    except OSError:
                        pass
            else:
                marker = f"\n[gpu-compute] log output truncated after {limit} bytes\n".encode("utf-8")
                fh.write(marker)
                fh.flush()
                if mirror_fh is not None:
                    try:
                        mirror_fh.write(marker)
                        mirror_fh.flush()
                    except OSError:
                        pass
                truncated = True
                with self.lock:
                    job.log_truncated = True

        try:
            with open(job.log_path, "wb") as fh:
                if mirror_fh is not None:
                    try:
                        mirror_fh.seek(0)
                        os.ftruncate(mirror_fh.fileno(), 0)
                    except OSError:
                        try:
                            mirror_fh.close()
                        except OSError:
                            pass
                        mirror_fh = None
                while True:
                    chunk = proc.stdout.read(8192)
                    if not chunk:
                        break
                    if truncated:
                        continue
                    buf += decoder.decode(chunk, final=False)
                    cut = max(buf.rfind("\n"), buf.rfind("\r"))
                    if cut >= 0:
                        emit_text(fh, buf[:cut + 1])
                        buf = buf[cut + 1:]
                    elif len(buf) > 16384:
                        # Redact the full buffer before slicing so long single-line tokens (UUID/path)
                        # straddling the -512 cut point are replaced intact instead of split.
                        buf = self.redact_text(buf)
                        if len(buf) > 512:
                            emit_text(fh, buf[:-512], already_redacted=True)
                            buf = buf[-512:]
                if not truncated:
                    buf += decoder.decode(b"", final=True)
                    if buf:
                        emit_text(fh, buf)
        except OSError:
            pass
        finally:
            if mirror_fh is not None:
                try:
                    mirror_fh.close()
                except OSError:
                    pass
            try:
                proc.stdout.close()
            except OSError:
                pass

    def forget_old_jobs(self) -> None:
        """Keep the last jobs; called with the lock held."""
        while len(self.order) > MAX_KEPT_JOBS:
            for index, old in enumerate(self.order):
                if self.jobs[old].state != "running":
                    del self.jobs[old]
                    del self.order[index]
                    break
            else:
                return

    def watch(self, job: Job) -> None:
        proc = job.proc
        assert proc is not None
        try:
            code = proc.wait(timeout=job.timeout)
        except subprocess.TimeoutExpired:
            with self.lock:
                job.timed_out = True
            self.stop(job)
            code = proc.wait()
        if job.log_thread is not None:
            job.log_thread.join(timeout=5.0)
        ended = time.time()
        elapsed = round(time.monotonic() - job.started_mono, 3)
        with self.lock:
            job.exit_code = code
            job.ended = ended
            job.elapsed = elapsed
            if job.cancel_requested:
                job.state = "cancelled"
            elif job.timed_out:
                job.state = "timed_out"
            else:
                job.state = "succeeded" if code == 0 else "failed"
        job.done.set()

    def stop(self, job: Job, grace: float = STOP_GRACE) -> None:
        """Destroy the job container and all processes inside its PID namespace."""
        self.remove_container(job.container_name, timeout=DOCKER_OP_TIMEOUT)
        proc = job.proc
        if proc is None:
            return
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            if IS_WINDOWS:
                taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
                run_quick([str(taskkill) if taskkill.is_file() else "taskkill", "/PID", str(proc.pid), "/T", "/F"], timeout=15)
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def wait_for(self, job: Job, seconds: int, cancel: threading.Event) -> None:
        deadline = time.monotonic() + seconds
        while not job.done.is_set() and not cancel.is_set() and not self.closing.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            job.done.wait(min(remaining, 0.5))

    def stop_all(self) -> None:
        """Clean up all running containers within a tight ~2s shutdown budget."""
        deadline = time.monotonic() + SHUTDOWN_BUDGET
        self.closing.set()
        with self.lock:
            running = [job for job in self.jobs.values() if job.state == "running"]
            for job in running:
                job.cancel_requested = True
        if not running:
            return
        docker = find_docker()
        if docker:
            # Remove every running container in one batched call to fit inside the ~2s stop budget.
            names = [job.container_name for job in running]
            remaining = deadline - time.monotonic()
            if remaining > 0.05:
                res = run_quick([docker, "rm", "-f"] + names, timeout=remaining)
                # Fall back to per-container rm only if batch failed quickly with budget remaining;
                # never stack extra waits after a timeout (res["code"] is None).
                if res["code"] is not None and res["code"] != 0 and len(names) > 1:
                    for name in names:
                        rem = deadline - time.monotonic()
                        if rem <= 0.05:
                            break
                        run_quick([docker, "rm", "-f", name], timeout=min(0.5, rem))
        for job in running:
            proc = job.proc
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass

    def read_log(self, job: Job, offset: Optional[int], limit: int) -> Dict[str, Any]:
        try:
            size = job.log_path.stat().st_size
        except OSError as exc:
            return {"error": f"The log cannot be read: {self.sanitize_error(str(exc))}"}
        start = max(0, size - limit) if offset is None else min(offset, size)
        try:
            with open(job.log_path, "rb") as fh:
                fh.seek(start)
                data = fh.read(limit)
        except OSError as exc:
            return {"error": f"The log cannot be read: {self.sanitize_error(str(exc))}"}
        if offset is None and start > 0:
            cut = data.find(b"\n")
            if 0 <= cut < 2000:
                data, start = data[cut + 1:], start + cut + 1
        end = start + len(data)
        result: Dict[str, Any] = {
            "bytes": size,
            "from": start,
            "next_offset": end,
            "text": self.redact_text(clean_log(data.decode("utf-8", errors="replace"))),
        }
        if start > 0:
            result["earlier_bytes"] = start
        if end < size:
            result["later_bytes"] = size - end
        return result

    def summary(self, job: Job) -> Dict[str, Any]:
        with self.lock:
            state = job.state
            exit_code = job.exit_code
            elapsed = job.elapsed if job.elapsed is not None else round(time.monotonic() - job.started_mono, 1)
            log_shown = job.log_shown
        return {
            "job_id": job.id,
            "state": state,
            "exit_code": exit_code,
            "started_at": iso_utc(job.started),
            "elapsed_seconds": elapsed,
            "cwd": self.shown_path(job.cwd, job.project),
            "command": job.display_command,
            "log_file": log_shown,
        }

    def report(self, job: Job, offset: Optional[int], limit: int) -> Dict[str, Any]:
        with self.lock:
            state = job.state
            ended = job.ended
            truncated = job.log_truncated
        result = self.summary(job)
        result["timeout_seconds"] = job.timeout
        if ended is not None:
            result["ended_at"] = iso_utc(ended)
        log = self.read_log(job, offset, limit)
        if truncated:
            log["truncated"] = True
        result["log"] = log
        if state == "running":
            result["next_step"] = ("Still running. Call gpu_job with this job_id to wait for it and read new output, "
                                   "or with action cancel to stop it.")
        elif state == "timed_out":
            result["next_step"] = f"Stopped after the {job.timeout}s limit; raise timeout_seconds to let it run longer."
        return result

    # -- protocol

    def call(self, name: str, arguments: Dict[str, Any], cancel: threading.Event) -> Dict[str, Any]:
        handlers = {
            "gpu_info": self.gpu_info,
            "gpu_processes": self.gpu_processes,
            "gpu_run": self.gpu_run,
            "gpu_job": self.gpu_job,
        }
        handler = handlers.get(name)
        if handler is None:
            raise KeyError(name)
        try:
            payload = handler(arguments, cancel)
            return {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                "isError": False,
            }
        except ToolError as exc:
            return {"content": [{"type": "text", "text": f"Error: {self.sanitize_error(str(exc))}"}], "isError": True}
        except Exception as exc:  # report, never crash the server
            return {"content": [{"type": "text", "text": f"Error: {type(exc).__name__}: {self.sanitize_error(str(exc))}"}], "isError": True}


class Connection:
    """JSON-RPC over stdio. Tool calls run on their own threads so a long wait
    does not hold up other requests."""

    def __init__(self, server: GpuServer, out=None):
        self.server = server
        self.out = out or sys.stdout
        self.write_lock = threading.Lock()
        self.pending: Dict[Any, threading.Event] = {}
        self.pending_lock = threading.Lock()
        self.threads: List[threading.Thread] = []

    def send(self, message: Dict[str, Any]) -> None:
        with self.write_lock:
            self.out.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.out.flush()

    def reply(self, req_id: Any, result: Any) -> None:
        self.send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def error(self, req_id: Any, code: int, message: str) -> None:
        self.send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    def handle(self, msg: Any) -> None:
        if not isinstance(msg, dict):
            self.error(None, -32600, "Invalid request.")
            return
        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        if has_id and req_id is not None and not valid_req_id(req_id):
            self.error(None, -32600, "Invalid request: id must be a string, integer, or null.")
            return
        raw_params = msg.get("params")
        params = {} if raw_params is None else raw_params
        if not isinstance(params, dict):
            if req_id is not None:
                self.error(req_id, -32602, "params must be an object.")
            return
        if method == "initialize":
            if not valid_req_id(req_id):
                return
            asked = params.get("protocolVersion")
            self.reply(req_id, {
                "protocolVersion": asked if asked in MCP_VERSIONS else DEFAULT_MCP_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            })
        elif method == "ping":
            if valid_req_id(req_id):
                self.reply(req_id, {})
        elif method == "tools/list":
            if valid_req_id(req_id):
                self.reply(req_id, {"tools": self.server.tools})
        elif method == "tools/call":
            if not valid_req_id(req_id):
                self.error(None, -32600, "Invalid request: tools/call requires a string or integer id.")
                return
            name = params.get("name")
            raw_args = params.get("arguments")
            arguments = {} if raw_args is None else raw_args
            if not isinstance(arguments, dict):
                self.error(req_id, -32602, "Tool arguments must be an object.")
                return
            if not isinstance(name, str) or name not in {tool["name"] for tool in self.server.tools}:
                self.error(req_id, -32602, f"Unknown tool: {name}")
                return
            cancel = threading.Event()
            with self.pending_lock:
                self.pending[req_id] = cancel
            thread = threading.Thread(target=self.run_call, args=(req_id, name, arguments, cancel), daemon=True)
            self.threads = [t for t in self.threads if t.is_alive()] + [thread]
            thread.start()
        elif method == "notifications/cancelled":
            target_id = params.get("requestId")
            if not valid_req_id(target_id):
                return
            with self.pending_lock:
                event = self.pending.get(target_id)
            if event:
                event.set()
        elif valid_req_id(req_id) and method is not None:
            self.error(req_id, -32601, f"Method not found: {method}")

    def run_call(self, req_id: Any, name: str, arguments: Dict[str, Any], cancel: threading.Event) -> None:
        try:
            result = self.server.call(name, arguments, cancel)
        finally:
            with self.pending_lock:
                self.pending.pop(req_id, None)
        if not cancel.is_set():
            self.reply(req_id, result)

    def serve(self, stdin) -> None:
        while True:
            try:
                raw = stdin.readline()
            except UnicodeDecodeError as exc:
                self.error(None, -32700, f"Decode error: {exc}")
                continue
            except OSError:
                break
            if raw == "":
                break
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except (ValueError, RecursionError) as exc:
                self.error(None, -32700, f"Parse error: {exc}")
                continue
            try:
                self.handle(msg)
            except Exception as exc:
                # Never let a malformed JSON-RPC frame crash the loop and kill running jobs.
                self.error(None, -32603, f"Internal error: {type(exc).__name__}")


def load_tools() -> List[Dict[str, Any]]:
    with TOOLS_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def main() -> None:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: server.py <project folder>\n")
        sys.exit(2)
    try:
        project = Path(os.path.realpath(sys.argv[1]))
        if not project.is_dir():
            raise OSError("not a folder")
    except OSError as exc:
        sys.stderr.write(f"The project folder cannot be used: {sys.argv[1]} ({exc})\n")
        sys.exit(2)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    server = GpuServer(project, load_tools())
    connection = Connection(server)

    shutdown_started = threading.Event()

    def shutdown() -> None:
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        server.stop_all()
        try:
            sys.stdout.flush()
        except OSError:
            pass
        os._exit(0)

    def handle_signal(*_args: Any) -> None:
        # Avoid acquiring locks inside a POSIX signal handler; interrupt main loop so finally runs shutdown().
        server.closing.set()
        raise SystemExit(0)

    if not IS_WINDOWS:
        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGHUP, handle_signal)
    try:
        connection.serve(sys.stdin)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        # The client closed the connection or signaled exit: remove containers it can no longer follow.
        shutdown()


if __name__ == "__main__":
    main()
