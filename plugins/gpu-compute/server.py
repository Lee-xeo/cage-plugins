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

import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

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
SANDBOX_SITE = HERE / "sandbox_site"

ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
GPU_INDEXES = re.compile(r"^[0-9]+(,[0-9]+)*$")
JOB_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$")
IMAGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}$")
MEM_LIMIT = re.compile(r"^[1-9][0-9]{0,5}[mMgG]$")
PYTHON_BIN = re.compile(r"^(/[A-Za-z0-9._/-]+/)?python[0-9.]*$")
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
GPU_UUID_RE = re.compile(r"\bGPU-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
CAGE_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|/)?[^\s\"'<>|,;]*?(?:\.claude-cage|CageProfile)[^\s\"'<>|,;]*", re.IGNORECASE)
WSL_DRIVER_NAME = re.compile(r"^nv_disp[A-Za-z0-9._-]+$", re.IGNORECASE)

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

def has_control_chars(text: str) -> bool:
    return any((ord(ch) < 32 and ch not in "\t\n\r") or ord(ch) == 127 for ch in text)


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


def run_quick(cmd: List[str], timeout: int = DOCKER_OP_TIMEOUT) -> Dict[str, Any]:
    """Run a short host command without a shell and capture its output."""
    kwargs: Dict[str, Any] = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = CREATE_NO_WINDOW
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, shell=False, **kwargs)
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
    """Build a Docker --mount bind spec safely even when src contains spaces or commas."""
    src_text = str(src)
    if "," in src_text:
        src_spec = f'"{src_text}"'
    else:
        src_spec = src_text
    spec = f"type=bind,src={src_spec},dst={dst}"
    if readonly:
        spec += ",readonly"
    return spec


def parse_config() -> Dict[str, Any]:
    image = os.environ.get(IMAGE_SETTING, "").strip() or DEFAULT_IMAGE
    if not IMAGE_REF.match(image) or ".." in image:
        raise ToolError("Configured GPU_COMPUTE_IMAGE is not a valid container image reference.")

    cpus_raw = os.environ.get(CPUS_SETTING, "").strip() or DEFAULT_CPUS
    try:
        cpus_val = float(cpus_raw)
        if not (0.1 <= cpus_val <= 256.0):
            raise ValueError
        cpus = str(int(cpus_val)) if cpus_val.is_integer() else str(cpus_val)
    except ValueError:
        raise ToolError("Configured GPU_COMPUTE_CPUS must be a number between 0.1 and 256.")

    memory = os.environ.get(MEMORY_SETTING, "").strip() or DEFAULT_MEMORY
    if not MEM_LIMIT.match(memory):
        raise ToolError("Configured GPU_COMPUTE_MEMORY must look like 8g, 12g or 4096m.")

    shm_size = os.environ.get(SHM_SETTING, "").strip() or DEFAULT_SHM_SIZE
    if not MEM_LIMIT.match(shm_size):
        raise ToolError("Configured GPU_COMPUTE_SHM_SIZE must look like 1g, 2g or 512m.")

    pids_raw = os.environ.get(PIDS_SETTING, "").strip() or str(DEFAULT_PIDS_LIMIT)
    try:
        pids_limit = int(pids_raw)
        if not (16 <= pids_limit <= 4096):
            raise ValueError
    except ValueError:
        raise ToolError("Configured GPU_COMPUTE_PIDS_LIMIT must be an integer between 16 and 4096.")

    vram_raw = os.environ.get(VRAM_FRACTION_SETTING, "").strip()
    vram_fraction: Optional[float] = None
    if vram_raw:
        try:
            vram_val = float(vram_raw)
            if not (0.05 <= vram_val <= 1.0):
                raise ValueError
            vram_fraction = round(vram_val, 4)
        except ValueError:
            raise ToolError("Configured GPU_COMPUTE_VRAM_FRACTION must be a number between 0.05 and 1.0.")

    python_bin = os.environ.get(PYTHON_SETTING, "").strip() or DEFAULT_PYTHON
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


def resolve_workspace(default_project: Path) -> Path:
    """Resolve optional host-configured GPU_COMPUTE_WORKSPACE override, or fall back to default_project."""
    raw = os.environ.get(WORKSPACE_SETTING, "").strip()
    if not raw:
        return default_project
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1].strip()
    if not raw:
        return default_project
    if len(raw) > 1000 or has_control_chars(raw) or "\x00" in raw:
        raise ToolError("Configured GPU_COMPUTE_WORKSPACE is not a valid folder path.")
    candidate = Path(os.path.expanduser(raw))
    if not candidate.is_absolute():
        raise ToolError(
            "Configured GPU_COMPUTE_WORKSPACE must be an absolute folder path "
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
        self.default_project = project
        try:
            self.project = resolve_workspace(project)
        except ToolError:
            self.project = project
        self.tools = tools
        self.log_dir = log_dir or cache_dir()
        self.server_nonce = secrets.token_hex(4)
        self.jobs: Dict[str, Job] = {}
        self.order: List[str] = []
        self.lock = threading.Lock()
        self.closing = threading.Event()

    def active_project(self) -> Path:
        project = resolve_workspace(self.default_project)
        self.project = project
        return project

    # -- sanitization & paths

    def redact_text(self, text: str) -> str:
        """Scrub host paths, username, .claude-cage paths, and physical GPU UUIDs
        before returning logs or diagnostics across the MCP boundary."""
        out = GPU_UUID_RE.sub("GPU-<redacted>", text)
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
            # Also match 9p mountinfo drive-stripped, octal-space, and JSON-escaped forms (/Users/Foo\040Bar/...)
            if len(posix) >= 3 and posix[1:3] == ":/":
                no_drive = posix[2:]
                variants.add(no_drive)
                variants.add(no_drive.replace(" ", r"\040"))
                variants.add(no_drive.replace(" ", r"\\040"))
            variants.add(posix.replace(" ", r"\040"))
            variants.add(posix.replace(" ", r"\\040"))
            for variant in sorted(variants, key=len, reverse=True):
                if variant:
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
        if ".." in re.split(r"[\\/]", text):
            raise ToolError(f"{field} must not contain '..'.")
        return root / candidate

    def checked_inside(self, path: Path, field: str, project: Optional[Path] = None) -> Path:
        root = project or self.project
        real = Path(os.path.realpath(path))
        if not same_or_inside(real, root):
            raise ToolError(f"{field} points outside the project.")
        return real

    def log_in_project(self, value: Any, project: Optional[Path] = None) -> Path:
        root = project or self.project
        path = self.project_path(value, "log_file", root)
        if path.suffix.lower() not in (".log", ".txt"):
            raise ToolError("log_file must end in .log or .txt.")
        existing = path.parent
        while not existing.exists():
            existing = existing.parent
        self.checked_inside(existing, "log_file", root)
        path.parent.mkdir(parents=True, exist_ok=True)
        target = self.checked_inside(path.parent, "log_file", root) / path.name
        if target.is_symlink() or target.is_dir():
            raise ToolError("log_file must name a plain file in the project.")
        return target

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
    ) -> List[str]:
        """Construct a hardened offline GPU container invocation."""
        cmd: List[str] = [
            docker, "run", "--rm", "--init",
            "--name", container_name,
            "--label", "gpu-compute.managed=1",
            "--label", f"gpu-compute.server={self.server_nonce}",
        ]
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

        # Run both GPU metrics and PyTorch CUDA probe INSIDE an isolated, network-disabled container
        # using the read-only mounted helper /opt/gpu-sandbox/probe.py.
        # Notice: no GPU hardware UUID, no host OS/release, no host project path, no host Python path.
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
            inner_command=[config["python"], "/opt/gpu-sandbox/probe.py"],
        )
        res = run_quick(cmd, timeout=PROBE_TIMEOUT)
        if res["code"] != 0:
            self.remove_container(probe_name, timeout=10)
            detail = self.sanitize_error((res["err"] or res["out"])[-1500:])
            raise ToolError(f"GPU container probe failed: {detail}")
        lines = res["out"].strip().splitlines()
        if not lines:
            raise ToolError("GPU container probe returned no output.")
        try:
            payload = json.loads(lines[-1])
        except ValueError:
            raise ToolError(f"GPU container probe returned unreadable output: {self.sanitize_error(res['out'][-500:])}")

        return {
            "backend": "docker-gpu-sandbox",
            "gpus": payload.get("gpus", []),
            **({"gpu_error": payload["gpu_error"]} if "gpu_error" in payload else {}),
            "python": payload.get("python", {}),
            **({"graphics": payload["graphics"]} if "graphics" in payload else {}),
            "limits": {
                "network": "none",
                "cpus": config["cpus"],
                "memory": config["memory"],
                "shm_size": config["shm_size"],
                "pids_limit": config["pids_limit"],
                "vram_fraction": config["vram_fraction"],
                "workspace_override": project != self.default_project,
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
        if any(has_control_chars(a) or "\x00" in a or len(a) > 1000 for a in args):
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

        extra_raw = arguments.get("env")
        if extra_raw is None:
            extra_raw = {}
        if not isinstance(extra_raw, dict) or len(extra_raw) > 32:
            raise ToolError("env must be an object with at most 32 variables.")
        extra_env: Dict[str, str] = {}
        seen_upper = set()
        for key, value in extra_raw.items():
            upper = key.upper() if isinstance(key, str) else ""
            if (not isinstance(key, str) or not ENV_NAME.match(key)
                    or upper in FORBIDDEN_ENV_EXACT
                    or upper.startswith(FORBIDDEN_ENV_PREFIXES)):
                raise ToolError(f"env variable name {key!r} is not allowed.")
            if upper in seen_upper:
                raise ToolError(f"env variable name {key!r} conflicts case-insensitively with another variable.")
            if not isinstance(value, str) or len(value) > 1000 or has_control_chars(value) or "\n" in value or "\r" in value:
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

        with self.lock:
            running = sum(1 for job in self.jobs.values() if job.state == "running")
            if running >= MAX_RUNNING:
                raise ToolError(f"{running} jobs are already running; wait for one or cancel it with gpu_job.")
            job_id = time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(2)
            while job_id in self.jobs:
                job_id = time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(2)

        log_value = arguments.get("log_file")
        if log_value:
            log_path = self.log_in_project(log_value, project)
        else:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with self.lock:
                active_logs = {os.path.normcase(str(j.log_path)) for j in self.jobs.values() if j.state == "running"}
            prune_logs(self.log_dir, protect=active_logs)
            log_path = self.log_dir / f"{job_id}.log"

        container_name = f"gpu-compute-{job_id}"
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

        job = Job(job_id, container_name, display_command, project, cwd, log_path, self.shown_path(log_path, project), timeout)
        popen: Dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE,
                                 "stderr": subprocess.STDOUT, "bufsize": 0, "shell": False}
        if IS_WINDOWS:
            popen["creationflags"] = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        else:
            popen["start_new_session"] = True
        try:
            # Touch the log file before starting the container so immediate reads succeed.
            with open(log_path, "wb"):
                pass
            job.proc = subprocess.Popen(docker_cmd, **popen)
        except OSError as exc:
            raise ToolError(f"Could not start container runtime: {self.sanitize_error(str(exc))}")

        job.log_thread = threading.Thread(
            target=self.pump_log, args=(job, max_log_bytes()), name=f"log-{job_id}", daemon=True,
        )
        job.log_thread.start()

        with self.lock:
            self.jobs[job_id] = job
            self.order.append(job_id)
            self.forget_old_jobs()
        threading.Thread(target=self.watch, args=(job,), name=f"job-{job_id}", daemon=True).start()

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

    def pump_log(self, job: Job, limit: int) -> None:
        """Stream container output to disk up to `limit` bytes, then drain remaining bytes
        without blocking the child process."""
        proc = job.proc
        if proc is None or proc.stdout is None:
            return
        written = 0
        truncated = False
        try:
            with open(job.log_path, "wb") as fh:
                while True:
                    chunk = proc.stdout.read(8192)
                    if not chunk:
                        break
                    if not truncated:
                        remaining = limit - written
                        if remaining > 0:
                            to_write = chunk[:remaining]
                            fh.write(to_write)
                            written += len(to_write)
                            if len(to_write) < len(chunk):
                                fh.write(f"\n[gpu-compute] log output truncated after {limit} bytes\n".encode("utf-8"))
                                truncated = True
                                with self.lock:
                                    job.log_truncated = True
                            fh.flush()
                        else:
                            fh.write(f"\n[gpu-compute] log output truncated after {limit} bytes\n".encode("utf-8"))
                            fh.flush()
                            truncated = True
                            with self.lock:
                                job.log_truncated = True
        except OSError:
            pass
        finally:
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
        self.closing.set()
        with self.lock:
            running = [job for job in self.jobs.values() if job.state == "running"]
            for job in running:
                job.cancel_requested = True
        if not running:
            return
        docker = find_docker()
        if docker:
            # Remove every running container in one batched call to fit inside Cage's ~2s stop budget.
            names = [job.container_name for job in running]
            run_quick([docker, "rm", "-f"] + names, timeout=max(1, int(SHUTDOWN_BUDGET)))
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
        return {
            "job_id": job.id,
            "state": state,
            "exit_code": exit_code,
            "started_at": iso_utc(job.started),
            "elapsed_seconds": elapsed,
            "cwd": self.shown_path(job.cwd, job.project),
            "command": job.display_command,
            "log_file": job.log_shown,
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
        for raw in stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError as exc:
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
        sys.stdin.reconfigure(encoding="utf-8")
    server = GpuServer(project, load_tools())
    connection = Connection(server)

    shutdown_started = threading.Event()

    def shutdown(*_args: Any) -> None:
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        server.stop_all()
        sys.stdout.flush()
        os._exit(0)

    if not IS_WINDOWS:
        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGHUP, shutdown)
    try:
        connection.serve(sys.stdin)
    except KeyboardInterrupt:
        pass
    # The client closed the connection: containers it can no longer follow are removed.
    shutdown()


if __name__ == "__main__":
    main()
