#!/usr/bin/env python3
"""MCP stdio server: inspect this computer's GPUs and run GPU jobs in the open project.

Started as `python3 -I -B server.py <project root>`. Only the Python standard
library is used. Jobs run in the background; their output goes to one log file
that tool calls read back.
"""

import json
import os
import platform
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
SERVER_VERSION = "0.1.0"
MCP_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
DEFAULT_MCP_VERSION = "2025-06-18"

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
STOP_GRACE = 10.0
PROBE_TIMEOUT = 90
SMI_TIMEOUT = 15

# Plugin setting: the interpreter used when a call names none.
PYTHON_SETTING = "GPU_COMPUTE_PYTHON"

HERE = Path(__file__).resolve().parent
TOOLS_PATH = HERE / "tools.json"

ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
DEVICES = re.compile(r"^[A-Za-z0-9,:\-]*$")
JOB_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$")
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")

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


def int_arg(arguments: Dict[str, Any], field: str, default: Optional[int], low: int, high: Optional[int]) -> Optional[int]:
    value = arguments.get(field, default)
    if value is None:
        return None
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


def iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))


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


def prune_logs(folder: Path, keep: int = MAX_KEPT_LOGS) -> None:
    try:
        logs = sorted(folder.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    for old in logs[keep:]:
        try:
            old.unlink()
        except OSError:
            pass


def run_quick(cmd: List[str], timeout: int = SMI_TIMEOUT) -> Dict[str, Any]:
    """Run a short inspection command and capture its output."""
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


def find_nvidia_smi() -> Optional[str]:
    found = shutil.which("nvidia-smi")
    if found or not IS_WINDOWS:
        return found
    candidates = [
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def csv_rows(text: str) -> List[List[str]]:
    return [[part.strip() for part in line.split(",")] for line in text.splitlines() if line.strip()]


# ---------------------------------------------------------------- the server

class Job:
    def __init__(self, job_id: str, command: List[str], cwd: Path, log_path: Path, log_shown: str, timeout: int):
        self.id = job_id
        self.command = command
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
        self.proc: Optional[subprocess.Popen] = None
        self.done = threading.Event()


class GpuServer:
    def __init__(self, project: Path, tools: List[Dict[str, Any]], log_dir: Optional[Path] = None):
        self.project = project
        self.tools = tools
        self.log_dir = log_dir or cache_dir()
        self.jobs: Dict[str, Job] = {}
        self.order: List[str] = []
        self.lock = threading.Lock()
        self.closing = threading.Event()

    # -- paths

    def project_path(self, value: Any, field: str) -> Path:
        """A path given relative to the project root that stays inside it."""
        text = plain_string(value, field)
        candidate = Path(text)
        if candidate.is_absolute() or candidate.drive or text.startswith(("/", "\\")):
            raise ToolError(f"{field} must be relative to the project root, for example src or runs/train.log.")
        if ".." in re.split(r"[\\/]", text):
            raise ToolError(f"{field} must not contain '..'.")
        return self.project / candidate

    def checked_inside(self, path: Path, field: str) -> Path:
        real = Path(os.path.realpath(path))
        if not same_or_inside(real, self.project):
            raise ToolError(f"{field} points outside the project.")
        return real

    def log_in_project(self, value: Any) -> Path:
        path = self.project_path(value, "log_file")
        if path.suffix.lower() not in (".log", ".txt"):
            raise ToolError("log_file must end in .log or .txt.")
        existing = path.parent
        while not existing.exists():
            existing = existing.parent
        self.checked_inside(existing, "log_file")
        path.parent.mkdir(parents=True, exist_ok=True)
        target = self.checked_inside(path.parent, "log_file") / path.name
        if target.is_symlink() or target.is_dir():
            raise ToolError("log_file must name a plain file in the project.")
        return target

    def resolve_cwd(self, value: Any) -> Path:
        if value is None or value == "" or value == ".":
            return self.project
        real = self.checked_inside(self.project_path(value, "cwd"), "cwd")
        if not real.is_dir():
            raise ToolError(f"cwd is not a folder in the project: {value}")
        return real

    def resolve_python(self, value: Any) -> Dict[str, str]:
        """The interpreter to use and where the choice came from."""
        source = "argument"
        if value is None or value == "":
            value, source = os.environ.get(PYTHON_SETTING, "").strip(), "setting"
        if not value:
            exe = sys.executable
            if exe and Path(exe).is_file():
                return {"path": exe, "source": "plugin interpreter"}
            for name in ("python3", "python"):
                found = shutil.which(name)
                if found:
                    return {"path": found, "source": "PATH"}
            raise ToolError("No Python interpreter was found. Pass python_path or set one in the plugin settings.")
        text = plain_string(value, "python_path")
        expanded = Path(os.path.expanduser(text))
        if expanded.is_absolute():
            path = expanded
        elif "/" in text or "\\" in text:
            # Keep the path as given: a virtual environment's interpreter is
            # often a link, and following it would leave the environment.
            path = self.project / expanded
            if not same_or_inside(Path(os.path.abspath(path)), self.project):
                raise ToolError("python_path points outside the project; give an absolute path instead.")
        else:
            found = shutil.which(text)
            if not found:
                raise ToolError(f"Python interpreter {text!r} was not found on PATH.")
            return {"path": found, "source": source}
        if not path.is_file():
            raise ToolError(f"Python interpreter not found: {path}")
        return {"path": str(path), "source": source}

    def shown_path(self, path: Path) -> str:
        """Project-relative path for display when the path is in the project."""
        real = Path(os.path.realpath(path))
        if same_or_inside(real, self.project):
            rel = os.path.relpath(real, self.project)
            return "." if rel == "." else Path(rel).as_posix()
        return str(path)

    # -- tools

    def gpu_info(self, arguments: Dict[str, Any], _cancel: threading.Event) -> Dict[str, Any]:
        info: Dict[str, Any] = {
            "os": platform.system(),
            "os_release": platform.release(),
            "arch": platform.machine(),
            "project_root": str(self.project),
        }
        smi = find_nvidia_smi()
        if smi:
            res = run_quick([smi, "--query-gpu=index,name,uuid,driver_version,memory.total,memory.used,memory.free,"
                                  "utilization.gpu,temperature.gpu", "--format=csv,noheader,nounits"])
            if res["code"] == 0:
                keys = ("index", "name", "uuid", "driver_version", "memory_total_mib", "memory_used_mib",
                        "memory_free_mib", "utilization_gpu_pct", "temperature_c")
                info["nvidia"] = [dict(zip(keys, row)) for row in csv_rows(res["out"]) if len(row) >= len(keys)]
            else:
                info["nvidia_error"] = (res["err"] or res["out"]).strip()[:2000]
        rocm = shutil.which("rocm-smi")
        if rocm:
            res = run_quick([rocm, "--showproductname", "--showmeminfo", "vram", "--showuse"])
            info["amd_rocm"] = (res["out"] if res["code"] == 0 else res["err"] or res["out"]).strip()[-4000:]
        if sys.platform == "darwin":
            profiler = shutil.which("system_profiler") or "/usr/sbin/system_profiler"
            res = run_quick([profiler, "SPDisplaysDataType", "-json"], timeout=30)
            if res["code"] == 0:
                try:
                    shown = json.loads(res["out"]).get("SPDisplaysDataType", [])
                    info["apple_gpu"] = [{"model": d.get("sppci_model"), "cores": d.get("sppci_cores"),
                                          "metal": d.get("spdisplays_mtlgpufamilysupport")} for d in shown]
                except (ValueError, AttributeError):
                    info["apple_gpu"] = res["out"][-2000:]
        if not any(key in info for key in ("nvidia", "nvidia_error", "amd_rocm", "apple_gpu")):
            info["gpu_tools"] = "Neither nvidia-smi nor rocm-smi was found on PATH."

        python = self.resolve_python(arguments.get("python_path"))
        probe = (
            "import json, sys\n"
            "res = {'python': sys.executable, 'python_version': sys.version.split()[0]}\n"
            "try:\n"
            "    import torch\n"
            "    res['torch_version'] = torch.__version__\n"
            "    res['cuda_available'] = bool(torch.cuda.is_available())\n"
            "    res['cuda_version'] = getattr(torch.version, 'cuda', None)\n"
            "    res['hip_version'] = getattr(torch.version, 'hip', None)\n"
            "    res['cudnn_version'] = torch.backends.cudnn.version() if res['cuda_available'] else None\n"
            "    n = torch.cuda.device_count() if res['cuda_available'] else 0\n"
            "    res['devices'] = [torch.cuda.get_device_name(i) for i in range(n)]\n"
            "    mps = getattr(torch.backends, 'mps', None)\n"
            "    res['mps_available'] = bool(mps and mps.is_available())\n"
            "except Exception as exc:\n"
            "    res['torch_error'] = type(exc).__name__ + ': ' + str(exc)\n"
            "print(json.dumps(res))\n"
        )
        res = run_quick([python["path"], "-c", probe], timeout=PROBE_TIMEOUT)
        lines = res["out"].strip().splitlines()
        if res["code"] == 0 and lines:
            try:
                info["python"] = json.loads(lines[-1])
            except ValueError:
                info["python"] = {"python": python["path"], "output": res["out"][-2000:]}
        else:
            info["python"] = {"python": python["path"], "error": (res["err"] or res["out"]).strip()[-2000:]}
        info["python"]["chosen_by"] = python["source"]
        return info

    def gpu_processes(self, _arguments: Dict[str, Any], _cancel: threading.Event) -> Dict[str, Any]:
        with self.lock:
            owners = {str(job.proc.pid): job.id for job in self.jobs.values() if job.proc and job.state == "running"}
        smi = find_nvidia_smi()
        if smi:
            res = run_quick([smi, "--query-compute-apps=pid,process_name,gpu_uuid,used_gpu_memory",
                             "--format=csv,noheader,nounits"])
            if res["code"] != 0:
                return {"backend": "nvidia-smi", "error": (res["err"] or res["out"]).strip()[:2000]}
            processes = []
            for row in csv_rows(res["out"]):
                if len(row) >= 4:
                    entry = {"pid": row[0], "process_name": row[1], "gpu_uuid": row[2], "used_memory_mib": row[3]}
                    if row[0] in owners:
                        entry["job_id"] = owners[row[0]]
                    processes.append(entry)
            return {"backend": "nvidia-smi", "processes": processes}
        rocm = shutil.which("rocm-smi")
        if rocm:
            res = run_quick([rocm, "--showpids"])
            return {"backend": "rocm-smi", "output": (res["out"] if res["code"] == 0 else res["err"]).strip()[-4000:],
                    "running_jobs": owners}
        return {"backend": "none", "message": "Neither nvidia-smi nor rocm-smi was found on PATH.",
                "running_jobs": owners}

    def gpu_run(self, arguments: Dict[str, Any], cancel: threading.Event) -> Dict[str, Any]:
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
        cwd = self.resolve_cwd(arguments.get("cwd"))
        timeout = int_arg(arguments, "timeout_seconds", DEFAULT_TIMEOUT, 1, MAX_TIMEOUT)
        wait = int_arg(arguments, "wait_seconds", DEFAULT_WAIT, 0, MAX_WAIT)
        tail = int_arg(arguments, "tail_bytes", DEFAULT_TAIL, MIN_TAIL, MAX_TAIL)

        env = os.environ.copy()
        env.pop(PYTHON_SETTING, None)
        env["PYTHONUNBUFFERED"] = "1"
        env.setdefault("PYTHONIOENCODING", "utf-8")
        devices = arguments.get("cuda_visible_devices")
        if devices is not None:
            if not isinstance(devices, str) or len(devices) > 200 or not DEVICES.match(devices):
                raise ToolError("cuda_visible_devices may contain only GPU indexes or UUIDs separated by commas.")
            env["CUDA_VISIBLE_DEVICES"] = devices
        extra = arguments.get("env") or {}
        if not isinstance(extra, dict) or len(extra) > 32:
            raise ToolError("env must be an object with at most 32 variables.")
        for key, value in extra.items():
            if not ENV_NAME.match(key) or key.upper().startswith(("LD_", "DYLD_")):
                raise ToolError(f"env variable name {key!r} is not allowed.")
            if not isinstance(value, str) or len(value) > 1000 or has_control_chars(value) or "\n" in value:
                raise ToolError(f"env variable {key} must be a single-line string of at most 1000 characters.")
            env[key] = value

        python: Optional[Dict[str, str]] = None
        if runner == "uv":
            uv = shutil.which("uv")
            if not uv:
                raise ToolError("uv was not found on PATH. Install it from https://docs.astral.sh/uv/ or use the python runner.")
            command = [uv] + args
        else:
            python = self.resolve_python(arguments.get("python_path"))
            command = [python["path"]] + (["-m", "pytest"] if runner == "pytest" else []) + args

        with self.lock:
            running = sum(1 for job in self.jobs.values() if job.state == "running")
            if running >= MAX_RUNNING:
                raise ToolError(f"{running} jobs are already running; wait for one or cancel it with gpu_job.")
            job_id = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
            while job_id in self.jobs:
                job_id = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)

        log_value = arguments.get("log_file")
        if log_value:
            log_path = self.log_in_project(log_value)
        else:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            prune_logs(self.log_dir)
            log_path = self.log_dir / f"{job_id}.log"

        job = Job(job_id, command, cwd, log_path, self.shown_path(log_path), timeout)
        popen: Dict[str, Any] = {"cwd": str(cwd), "env": env, "stdin": subprocess.DEVNULL, "shell": False}
        if IS_WINDOWS:
            popen["creationflags"] = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        else:
            popen["start_new_session"] = True
        try:
            with open(log_path, "wb") as log:
                job.proc = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, **popen)
        except OSError as exc:
            raise ToolError(f"Could not start {Path(command[0]).name}: {exc}")
        with self.lock:
            self.jobs[job_id] = job
            self.order.append(job_id)
            self.forget_old_jobs()
        threading.Thread(target=self.watch, args=(job,), name=f"job-{job_id}", daemon=True).start()

        self.wait_for(job, wait, cancel)
        report = self.report(job, None, tail)
        if python:
            report["python"] = python["path"]
        return report

    def gpu_job(self, arguments: Dict[str, Any], cancel: threading.Event) -> Dict[str, Any]:
        job_id = arguments.get("job_id")
        action = arguments.get("action", "status")
        if action not in ("status", "cancel"):
            raise ToolError("action must be status or cancel.")
        wait = int_arg(arguments, "wait_seconds", DEFAULT_JOB_WAIT, 0, MAX_WAIT)
        offset = int_arg(arguments, "log_offset", None, 0, None)
        tail = int_arg(arguments, "tail_bytes", DEFAULT_TAIL, MIN_TAIL, MAX_TAIL)
        if job_id is None or job_id == "":
            if action == "cancel":
                raise ToolError("cancel needs a job_id.")
            with self.lock:
                jobs = [self.jobs[i] for i in reversed(self.order)]
            return {"jobs": [self.summary(job) for job in jobs],
                    "note": "Jobs started since the tool last started; older logs stay in the cache folder."}
        if not isinstance(job_id, str) or not JOB_ID.match(job_id):
            raise ToolError("job_id is not valid; call gpu_job without job_id to list jobs.")
        with self.lock:
            job = self.jobs.get(job_id)
        if job is None:
            raise ToolError(f"No job {job_id}. Jobs end when the tool stops; call gpu_job without job_id to list jobs.")
        if action == "cancel":
            if job.state == "running":
                job.cancel_requested = True
                threading.Thread(target=self.stop, args=(job,), daemon=True).start()
                self.wait_for(job, int(STOP_GRACE) + 5, cancel)
        else:
            self.wait_for(job, wait, cancel)
        return self.report(job, offset, tail)

    # -- jobs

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
            job.timed_out = True
            self.stop(job)
            code = proc.wait()
        job.exit_code = code
        job.ended = time.time()
        job.elapsed = round(time.monotonic() - job.started_mono, 3)
        if job.cancel_requested:
            job.state = "cancelled"
        elif job.timed_out:
            job.state = "timed_out"
        else:
            job.state = "succeeded" if code == 0 else "failed"
        job.done.set()

    def stop(self, job: Job, grace: float = STOP_GRACE) -> None:
        """Stop the job and every process it started."""
        proc = job.proc
        if proc is None:
            return
        if IS_WINDOWS:
            taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
            run_quick([str(taskkill) if taskkill.is_file() else "taskkill", "/PID", str(proc.pid), "/T", "/F"], timeout=30)
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                proc.kill()
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
        # Children such as data loader workers can outlive the main process.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def wait_for(self, job: Job, seconds: int, cancel: threading.Event) -> None:
        deadline = time.monotonic() + seconds
        while not job.done.is_set() and not cancel.is_set() and not self.closing.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            job.done.wait(min(remaining, 0.5))

    def stop_all(self) -> None:
        self.closing.set()
        with self.lock:
            running = [job for job in self.jobs.values() if job.state == "running"]
        threads = []
        for job in running:
            job.cancel_requested = True
            thread = threading.Thread(target=self.stop, args=(job, 1.0), daemon=True)
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join(timeout=5)

    def read_log(self, job: Job, offset: Optional[int], limit: int) -> Dict[str, Any]:
        try:
            size = job.log_path.stat().st_size
        except OSError as exc:
            return {"error": f"The log cannot be read: {exc}"}
        start = max(0, size - limit) if offset is None else min(offset, size)
        try:
            with open(job.log_path, "rb") as fh:
                fh.seek(start)
                data = fh.read(limit)
        except OSError as exc:
            return {"error": f"The log cannot be read: {exc}"}
        if offset is None and start > 0:
            cut = data.find(b"\n")
            if 0 <= cut < 2000:
                data, start = data[cut + 1:], start + cut + 1
        end = start + len(data)
        result: Dict[str, Any] = {"bytes": size, "from": start, "next_offset": end,
                                  "text": clean_log(data.decode("utf-8", errors="replace"))}
        if start > 0:
            result["earlier_bytes"] = start
        if end < size:
            result["later_bytes"] = size - end
        return result

    def summary(self, job: Job) -> Dict[str, Any]:
        elapsed = job.elapsed if job.elapsed is not None else round(time.monotonic() - job.started_mono, 1)
        return {"job_id": job.id, "state": job.state, "exit_code": job.exit_code, "started_at": iso(job.started),
                "elapsed_seconds": elapsed, "cwd": self.shown_path(job.cwd), "command": job.command,
                "log_file": job.log_shown}

    def report(self, job: Job, offset: Optional[int], limit: int) -> Dict[str, Any]:
        result = self.summary(job)
        result["timeout_seconds"] = job.timeout
        if job.ended is not None:
            result["ended_at"] = iso(job.ended)
        result["log"] = self.read_log(job, offset, limit)
        if job.state == "running":
            result["next_step"] = ("Still running. Call gpu_job with this job_id to wait for it and read new output, "
                                   "or with action cancel to stop it.")
        elif job.state == "timed_out":
            result["next_step"] = f"Stopped after the {job.timeout}s limit; raise timeout_seconds to let it run longer."
        return result

    # -- protocol

    def call(self, name: str, arguments: Dict[str, Any], cancel: threading.Event) -> Dict[str, Any]:
        handlers = {"gpu_info": self.gpu_info, "gpu_processes": self.gpu_processes,
                    "gpu_run": self.gpu_run, "gpu_job": self.gpu_job}
        handler = handlers.get(name)
        if handler is None:
            raise KeyError(name)
        try:
            payload = handler(arguments, cancel)
            return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": False}
        except ToolError as exc:
            return {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}
        except Exception as exc:  # report, never crash the server
            return {"content": [{"type": "text", "text": f"Error: {type(exc).__name__}: {exc}"}], "isError": True}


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
        method, req_id = msg.get("method"), msg.get("id")
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            if req_id is not None:
                self.error(req_id, -32602, "params must be an object.")
            return
        if method == "initialize":
            asked = params.get("protocolVersion")
            self.reply(req_id, {
                "protocolVersion": asked if asked in MCP_VERSIONS else DEFAULT_MCP_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            })
        elif method == "ping":
            self.reply(req_id, {})
        elif method == "tools/list":
            self.reply(req_id, {"tools": self.server.tools})
        elif method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments") or {}
            if not isinstance(arguments, dict):
                self.error(req_id, -32602, "Tool arguments must be an object.")
                return
            if name not in {tool["name"] for tool in self.server.tools}:
                self.error(req_id, -32602, f"Unknown tool: {name}")
                return
            cancel = threading.Event()
            with self.pending_lock:
                self.pending[req_id] = cancel
            thread = threading.Thread(target=self.run_call, args=(req_id, name, arguments, cancel), daemon=True)
            self.threads = [t for t in self.threads if t.is_alive()] + [thread]
            thread.start()
        elif method == "notifications/cancelled":
            with self.pending_lock:
                event = self.pending.get(params.get("requestId"))
            if event:
                event.set()
        elif req_id is not None and method is not None:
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
            self.handle(msg)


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

    def shutdown(*_args: Any) -> None:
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
    # The client closed the connection: jobs it can no longer follow are stopped.
    shutdown()


if __name__ == "__main__":
    main()
