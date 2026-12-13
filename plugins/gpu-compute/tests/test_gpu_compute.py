"""gpu-compute unit and real-GPU sandbox isolation tests.

Unit tests (default):
    python -m unittest discover -s tests -v

Real GPU + Docker sandbox isolation tests (requires Docker Desktop + NVIDIA GPU):
    $env:GPU_COMPUTE_TEST_GPU = "1"
    python -m unittest discover -s tests -v
"""

import importlib.util
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest

PLUGIN = Path(__file__).resolve().parents[1]
SERVER = PLUGIN / "server.py"
RESERVED = ("cage", "guest", "vm", "virtual machine", "虚拟机", "客机")


def load_server_module():
    spec = importlib.util.spec_from_file_location("gpu_compute_server", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeDockerHarness:
    """Writes a lightweight fake `docker` wrapper script invoked via GPU_COMPUTE_DOCKER
    so unit tests exercise the full stdio JSON-RPC protocol without requiring a live daemon."""

    def __init__(self, tmpdir: Path):
        self.root = tmpdir
        self.state_dir = tmpdir / "fake_docker_state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.py_script = tmpdir / "fake_docker.py"
        self.py_script.write_text(textwrap.dedent(r"""
            import csv, io, json, os, signal, subprocess, sys, time
            from pathlib import Path

            STATE = Path(os.environ["FAKE_DOCKER_STATE"])
            args = sys.argv[1:]
            if not args:
                sys.exit(2)
            sub = args[0]

            def parse_run(argv):
                i = 0
                opts = {"mounts": [], "env": {}, "flags": []}
                while i < len(argv):
                    a = argv[i]
                    if a in ("--rm", "--init", "--read-only", "--network=none", "--cap-drop=ALL",
                             "--security-opt=no-new-privileges:true", "--pull=never", "--log-driver=none", "-i"):
                        opts["flags"].append(a)
                        i += 1
                    elif a in ("--name", "--gpus", "--shm-size", "--cpus", "--memory", "--pids-limit",
                               "--workdir", "--tmpfs", "--label", "--mount", "-v", "--device", "-e", "--user"):
                        val = argv[i + 1]
                        if a in ("--mount", "-v"):
                            opts["mounts"].append(val)
                        elif a == "-e":
                            k, _, v = val.partition("=")
                            opts["env"][k] = v
                        elif a == "--name":
                            opts["name"] = val
                        elif a == "--workdir":
                            opts["workdir"] = val
                        else:
                            opts.setdefault(a, []).append(val)
                        i += 2
                    elif a.startswith("-"):
                        opts["flags"].append(a)
                        i += 1
                    else:
                        opts["image"] = a
                        opts["cmd"] = argv[i + 1:]
                        break
                return opts

            if sub == "run":
                opts = parse_run(args[1:])
                name = opts.get("name", "unnamed")
                (STATE / f"{name}.json").write_text(json.dumps(opts), encoding="utf-8")
                cmd = opts.get("cmd", [])
                # Special handling for nvidia-smi probe inside fake container
                if cmd and cmd[0] == "nvidia-smi":
                    print("0, 1200, 15176, 16376", flush=True)
                    sys.exit(0)
                if cmd and cmd[0] == "python" and len(cmd) >= 2 and cmd[1] == "-":
                    script_text = sys.stdin.read()
                    if "probe_graphics" not in script_text:
                        sys.exit(3)
                    print(json.dumps({
                        "gpus": [{
                            "index": "0", "name": "NVIDIA GeForce RTX 4080 SUPER",
                            "driver_version": "621.24", "memory_total_mib": "16376",
                            "memory_used_mib": "1024", "memory_free_mib": "15352",
                            "utilization_gpu_pct": "5", "temperature_c": "32"
                        }],
                        "python": {
                            "python_version": "3.11.9", "torch_version": "2.6.0+cu126",
                            "cuda_available": True, "cuda_version": "12.6",
                            "hip_version": None, "cudnn_version": 90501,
                            "devices": ["NVIDIA GeForce RTX 4080 SUPER"],
                            "vram_hook_available": True,
                        }
                    }), flush=True)
                    sys.exit(0)

                # Translate /workspace mount back to host project folder using strict RFC 4180 CSV (matching Docker CLI)
                project = None
                for m in opts["mounts"]:
                    if m.startswith("type=bind"):
                        row = next(csv.reader(io.StringIO(m), strict=True))
                        kv = dict(field.split("=", 1) for field in row if "=" in field)
                        if kv.get("dst") == "/workspace":
                            project = kv.get("src")
                wd = opts.get("workdir", "/workspace")
                if project and wd.startswith("/workspace"):
                    rel = wd[len("/workspace"):].lstrip("/")
                    host_cwd = str(Path(project) / rel) if rel else project
                else:
                    host_cwd = os.getcwd()

                run_env = {k: v for k, v in os.environ.items() if k in ("SystemRoot", "WINDIR", "PATHEXT", "PATH")}
                run_env.update(opts["env"])
                # Do not inject Linux /opt/gpu-sandbox into Windows fake runner
                run_env.pop("PYTHONPATH", None)
                run_env.pop("LD_LIBRARY_PATH", None)
                inner = [sys.executable] + cmd[1:] if cmd and cmd[0].startswith("python") else cmd
                proc = subprocess.Popen(inner, cwd=host_cwd, env=run_env)
                (STATE / f"{name}.pid").write_text(str(proc.pid), encoding="utf-8")
                try:
                    code = proc.wait()
                finally:
                    for ext in (".pid",):
                        p = STATE / f"{name}{ext}"
                        if p.exists():
                            p.unlink()
                sys.exit(code)

            elif sub == "rm":
                # docker rm -f <name1> [name2 ...]
                for target in args[1:]:
                    if target.startswith("-"):
                        continue
                    pid_file = STATE / f"{target}.pid"
                    if pid_file.exists():
                        pid = int(pid_file.read_text(encoding="utf-8").strip())
                        if os.name == "nt":
                            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
                        else:
                            try:
                                os.kill(pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                sys.exit(0)

            elif sub == "top":
                print("PID\n1\n2", flush=True)
                sys.exit(0)

            elif sub == "exec":
                # docker exec <name> nvidia-smi ...
                print("0, 2048, 14328, 16376", flush=True)
                sys.exit(0)

            sys.exit(1)
        """), encoding="utf-8")
        if os.name == "nt":
            self.bin = tmpdir / "fake_docker.cmd"
            self.bin.write_text(f'@echo off\r\n"{sys.executable}" "{self.py_script}" %*\r\n', encoding="utf-8")
        else:
            self.bin = tmpdir / "fake_docker"
            self.bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{self.py_script}" "$@"\n', encoding="utf-8")
            self.bin.chmod(0o755)


class Server:
    """The MCP server running as Cage starts it, spoken to over stdio."""

    def __init__(self, project, env=None):
        self.cache = tempfile.TemporaryDirectory()
        full_env = dict(os.environ, XDG_CACHE_HOME=self.cache.name, LOCALAPPDATA=self.cache.name)
        for key in (
            "GPU_COMPUTE_WORKSPACE", "GPU_COMPUTE_IMAGE", "GPU_COMPUTE_CPUS", "GPU_COMPUTE_MEMORY",
            "GPU_COMPUTE_SHM_SIZE", "GPU_COMPUTE_VRAM_FRACTION", "GPU_COMPUTE_PIDS_LIMIT",
            "GPU_COMPUTE_PYTHON", "GPU_COMPUTE_DOCKER",
        ):
            full_env.pop(key, None)
        full_env.update(env or {})
        self.proc = subprocess.Popen(
            [sys.executable, "-I", "-B", str(SERVER), str(project)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=full_env, text=True, encoding="utf-8",
        )
        self.replies = queue.Queue()
        self.next_id = 0
        threading.Thread(target=self._read, daemon=True).start()
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "test", "version": "0"}})
        self.notify("notifications/initialized", {})

    def _read(self):
        for line in self.proc.stdout:
            self.replies.put(json.loads(line))

    def send(self, method, params):
        self.next_id += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method,
                                          "params": params}) + "\n")
        self.proc.stdin.flush()
        return self.next_id

    def notify(self, method, params):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()

    def wait(self, ident, timeout=60):
        held = []
        deadline = time.monotonic() + timeout
        try:
            while True:
                reply = self.replies.get(timeout=max(0.1, deadline - time.monotonic()))
                if reply.get("id") == ident:
                    return reply
                held.append(reply)
        finally:
            for reply in held:
                self.replies.put(reply)

    def request(self, method, params, timeout=60):
        return self.wait(self.send(method, params), timeout)

    def call(self, name, arguments=None, timeout=60):
        reply = self.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout)
        result = reply["result"]
        text = result["content"][0]["text"]
        return (json.loads(text) if not result["isError"] else text), result["isError"]

    def close(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            self.proc.wait(timeout=20)
        self.proc.stdout.close()
        self.proc.stderr.close()
        self.cache.cleanup()


class GpuComputeUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "project"
        (self.project / "src").mkdir(parents=True)
        self.fake = FakeDockerHarness(Path(self.tmp.name))
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.close()
        self.tmp.cleanup()

    def start(self, env=None):
        base = {
            "GPU_COMPUTE_DOCKER": str(self.fake.bin),
            "FAKE_DOCKER_STATE": str(self.fake.state_dir),
        }
        base.update(env or {})
        server = Server(self.project, base)
        self.servers.append(server)
        return server

    def script(self, name, body):
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        return path

    def test_tools_manifest_and_reserved_words(self):
        manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
        self.assertNotIn("network", manifest["permissions"])
        server = self.start()
        listed = server.request("tools/list", {})["result"]["tools"]
        self.assertEqual(listed, json.loads((PLUGIN / "tools.json").read_text(encoding="utf-8")))
        self.assertEqual([t["name"] for t in listed], ["gpu_info", "gpu_processes", "gpu_run", "gpu_job"])
        for tool in listed:
            words = set(re.split(r"[^a-z0-9\u0080-\U0010ffff]+", json.dumps(tool, ensure_ascii=False).lower()))
            for word in RESERVED:
                self.assertNotIn(word, words, tool["name"])
            # python_path must not be exposed to callers
            self.assertNotIn("python_path", tool["inputSchema"]["properties"])
        self.assertEqual(server.request("ping", {})["result"], {})
        self.assertIn("error", server.request("tools/call", {"name": "nope", "arguments": {}}))

    def test_gpu_info_strips_host_signals_and_enforces_hardening_flags(self):
        server = self.start(env={"GPU_COMPUTE_CPUS": "6", "GPU_COMPUTE_MEMORY": "8g", "GPU_COMPUTE_VRAM_FRACTION": "0.5"})
        info, err = server.call("gpu_info", {})
        self.assertFalse(err, info)
        self.assertEqual(info["backend"], "docker-gpu-sandbox")
        self.assertEqual(info["gpus"][0]["name"], "NVIDIA GeForce RTX 4080 SUPER")
        self.assertNotIn("uuid", info["gpus"][0])
        self.assertNotIn("os", info)
        self.assertNotIn("os_release", info)
        self.assertNotIn("project_root", info)
        self.assertNotIn("python", info["python"])
        self.assertEqual(info["limits"]["network"], "none")
        self.assertEqual(info["limits"]["cpus"], "6")
        self.assertEqual(info["limits"]["memory"], "8g")
        self.assertEqual(info["limits"]["vram_fraction"], 0.5)
        self.assertFalse(info["limits"]["workspace_override"])

        # Verify actual docker flags written by fake docker
        recorded = list(self.fake.state_dir.glob("gpu-compute-probe-*.json"))
        self.assertTrue(recorded)
        opts = json.loads(recorded[0].read_text(encoding="utf-8"))
        for req_flag in ("--rm", "--init", "--pull=never", "--log-driver=none", "--network=none",
                         "--cap-drop=ALL", "--security-opt=no-new-privileges:true", "--read-only", "-i"):
            self.assertIn(req_flag, opts["flags"])
        self.assertEqual(opts["env"]["TZ"], "UTC")
        self.assertEqual(opts["env"]["HF_HUB_OFFLINE"], "1")
        self.assertEqual(opts["env"]["WANDB_MODE"], "disabled")
        self.assertEqual(opts["env"]["GPU_COMPUTE_VRAM_FRACTION"], "0.5")

    def test_run_utc_timestamps_sanitized_paths_and_clean_log(self):
        self.script("src/train.py", """
            import os, sys, time
            for i in range(3):
                print(f"\\rstep {i}", end="")
                time.sleep(0.02)
            print()
            print("\\x1b[32mloss=0.25\\x1b[0m")
            print("warning on stderr", file=sys.stderr)
            print("devices", os.environ.get("CUDA_VISIBLE_DEVICES"), os.environ.get("RUN_TAG"))
            print("tz", os.environ.get("TZ"))
            print("host_secret", os.environ.get("HOST_ONLY_SECRET"))
        """)
        server = self.start(env={"HOST_ONLY_SECRET": "super-secret-value"})
        out, err = server.call("gpu_run", {
            "runner": "python", "args": ["train.py"], "cwd": "src",
            "cuda_visible_devices": "0", "env": {"RUN_TAG": "a1"},
        })
        self.assertFalse(err, out)
        self.assertEqual(out["state"], "succeeded")
        self.assertEqual(out["exit_code"], 0)
        self.assertEqual(out["cwd"], "src")
        self.assertEqual(out["log_file"], "<cache>")
        self.assertEqual(out["command"], ["python", "train.py"])
        self.assertTrue(out["started_at"].endswith("Z"), out["started_at"])
        self.assertTrue(out["ended_at"].endswith("Z"), out["ended_at"])
        text = out["log"]["text"]
        self.assertIn("step 2\n", text)
        self.assertNotIn("step 0", text)
        self.assertIn("loss=0.25", text)
        self.assertNotIn("\x1b", text)
        self.assertIn("warning on stderr", text)
        self.assertIn("devices 0 a1", text)
        self.assertIn("tz UTC", text)
        self.assertIn("host_secret None", text)

        # Verify docker run command recorded virtual_display wrapping when enabled
        recorded = list(self.fake.state_dir.glob("gpu-compute-*.json"))
        self.assertTrue(recorded)
        opts = json.loads(recorded[-1].read_text(encoding="utf-8"))
        if os.name == "nt":
            self.assertIn("/usr/lib/wsl/lib:/usr/lib/wsl/lib:ro", opts["mounts"])
            self.assertNotIn("/usr/lib/wsl:/usr/lib/wsl:ro", opts["mounts"])
            self.assertEqual(opts["env"]["GALLIUM_DRIVER"], "d3d12")
        # Never bind-mount host plugin directory into containers
        self.assertFalse(any("sandbox_site" in m or ".claude-cage" in m for m in opts["mounts"]), opts["mounts"])

    def test_log_file_in_project_and_paging(self):
        self.script("many.py", "for i in range(400):\n    print('row', i, 'x' * 20)\n")
        server = self.start()
        out, err = server.call("gpu_run", {"runner": "python", "args": ["many.py"], "log_file": "runs/out.log",
                                           "tail_bytes": 500})
        self.assertFalse(err, out)
        self.assertEqual(out["log_file"], "runs/out.log")
        self.assertTrue((self.project / "runs" / "out.log").is_file())
        self.assertGreater(out["log"]["earlier_bytes"], 0)

        # Page from byte 0
        offset, chunks = 0, []
        while True:
            page, err = server.call("gpu_job", {"job_id": out["job_id"], "log_offset": offset, "tail_bytes": 500,
                                                "wait_seconds": 0})
            self.assertFalse(err, page)
            chunks.append(page["log"]["text"])
            offset = page["log"]["next_offset"]
            if "later_bytes" not in page["log"]:
                break
        joined = "".join(chunks)
        self.assertIn("row 0 ", joined)
        self.assertIn("row 399 ", joined)

    def test_cancel_and_gpu_processes_managed_only(self):
        self.script("slow.py", "import time\nprint('ready', flush=True)\ntime.sleep(60)\n")
        server = self.start()
        out, err = server.call("gpu_run", {"runner": "python", "args": ["slow.py"], "wait_seconds": 0})
        self.assertFalse(err, out)
        job_id = out["job_id"]
        procs, err = server.call("gpu_processes", {})
        self.assertFalse(err, procs)
        self.assertEqual(procs["backend"], "docker-gpu-sandbox")
        self.assertEqual([j["job_id"] for j in procs["jobs"]], [job_id])
        self.assertEqual(procs["jobs"][0]["container_processes"], 2)
        self.assertTrue(procs["gpu_memory"])

        stopped, err = server.call("gpu_job", {"job_id": job_id, "action": "cancel"})
        self.assertFalse(err, stopped)
        self.assertEqual(stopped["state"], "cancelled")

    def test_timeout_and_concurrent_job_limit(self):
        self.script("slow.py", "import time\nprint('start', flush=True)\ntime.sleep(60)\n")
        server = self.start()
        timed, err = server.call("gpu_run", {"runner": "python", "args": ["slow.py"], "timeout_seconds": 1,
                                             "wait_seconds": 30})
        self.assertFalse(err, timed)
        self.assertEqual(timed["state"], "timed_out")
        self.assertIn("timeout_seconds", timed["next_step"])

        jobs = []
        for _ in range(4):
            out, err = server.call("gpu_run", {"runner": "python", "args": ["slow.py"], "wait_seconds": 0})
            self.assertFalse(err, out)
            jobs.append(out["job_id"])
        msg, err = server.call("gpu_run", {"runner": "python", "args": ["slow.py"], "wait_seconds": 0})
        self.assertTrue(err)
        self.assertIn("already running", msg)
        for job in jobs:
            server.call("gpu_job", {"job_id": job, "action": "cancel"})

    def test_long_wait_does_not_block_other_calls(self):
        self.script("slow.py", "import time\nprint('ready', flush=True)\ntime.sleep(20)\n")
        server = self.start()
        out, _ = server.call("gpu_run", {"runner": "python", "args": ["slow.py"], "wait_seconds": 0})
        for _ in range(50):
            st, _ = server.call("gpu_job", {"job_id": out["job_id"], "wait_seconds": 0})
            if "ready" in st["log"]["text"]:
                break
            time.sleep(0.05)
        waiting = server.send("tools/call", {"name": "gpu_job", "arguments": {"job_id": out["job_id"],
                                                                              "wait_seconds": 60}})
        started = time.monotonic()
        listing, err = server.call("gpu_job", {}, timeout=10)
        self.assertFalse(err, listing)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(listing["jobs"][0]["state"], "running")
        server.notify("notifications/cancelled", {"requestId": waiting})
        server.call("gpu_job", {"job_id": out["job_id"], "action": "cancel"})
        with self.assertRaises(queue.Empty):
            server.wait(waiting, timeout=2)

    def test_security_argument_and_path_rejections(self):
        self.script("ok.py", "print('ok')\n")
        server = self.start()
        bad_run = [
            {"runner": "bash", "args": ["-c", "true"]},
            {"runner": "python", "args": []},
            {"runner": "python", "args": ["ok.py"], "python_path": "cmd.exe"},
            {"runner": "python", "args": ["a\x00b"]},
            {"runner": "python", "args": ["ok.py"], "cuda_visible_devices": "0; rm"},
            {"runner": "python", "args": ["ok.py"], "cuda_visible_devices": "GPU-1234"},
            {"runner": "python", "args": ["ok.py"], "env": {"LD_PRELOAD": "x"}},
            {"runner": "python", "args": ["ok.py"], "env": {"PYTHONPATH": "/tmp"}},
            {"runner": "python", "args": ["ok.py"], "env": {"TZ": "Asia/Shanghai"}},
            {"runner": "python", "args": ["ok.py"], "env": {"HTTP_PROXY": "http://127.0.0.1:7890"}},
            {"runner": "python", "args": ["ok.py"], "env": {"path": "/tmp"}},
            {"runner": "python", "args": ["ok.py"], "env": {"Path": "/tmp"}},
            {"runner": "python", "args": ["ok.py"], "env": {"pythonpath": "/tmp"}},
            {"runner": "python", "args": ["ok.py"], "env": {"PYTHONHOME": "/tmp"}},
            {"runner": "python", "args": ["ok.py"], "env": {"cuda_visible_devices": "0"}},
            {"runner": "python", "args": ["ok.py"], "env": {"Tag": "1", "tag": "2"}},
            {"runner": "python", "args": ["ok.py"], "env": {"A": "b\rc"}},
            {"runner": "python", "args": ["ok.py"], "env": []},
            {"runner": "python", "args": ["ok.py"], "env": {"GALLIUM_DRIVER": "llvmpipe"}},
            {"runner": "python", "args": ["ok.py"], "env": {"GPU_COMPUTE_WORKSPACE": "/tmp"}},
            {"runner": "python", "args": ["ok.py"], "env": {"PATH\n": "/tmp"}},
            {"runner": "python", "args": ["ok.py"], "env": {"GOOD_KEY\n": "1"}},
            {"runner": "python", "args": ["ok.py"], "env": None},
            {"runner": "python", "args": ["ok.py"], "log_file": None},
            {"runner": "python", "args": ["ok.py"], "log_file": "NUL.log"},
            {"runner": "python", "args": ["ok.py"], "log_file": "runs/NUL .log"},
            {"runner": "python", "args": ["ok.py"], "log_file": "runs/CON.txt"},
            {"runner": "python", "args": ["ok.py"], "log_file": "runs/trail.log "},
            {"runner": "python", "args": ["ok.py"], "cwd": "sub\nname"},
            {"runner": "python", "args": ["ok.py"], "virtual_display": "yes"},
            {"runner": "python", "args": ["ok.py"], "env": {"A": "b\nc"}},
            {"runner": "python", "args": ["ok.py"], "cwd": "../outside"},
            {"runner": "python", "args": ["ok.py"], "cwd": str(self.project)},
            {"runner": "python", "args": ["ok.py"], "log_file": "../escape.log"},
            {"runner": "python", "args": ["ok.py"], "log_file": "ok.py"},
            {"runner": "python", "args": ["ok.py"], "timeout_seconds": 0},
            {"runner": "python", "args": ["ok.py"], "wait_seconds": 5000},
        ]
        for arguments in bad_run:
            _, err = server.call("gpu_run", arguments)
            self.assertTrue(err, arguments)
        _, err = server.call("gpu_info", {"python_path": "cmd.exe"})
        self.assertTrue(err)
        _, err = server.call("gpu_processes", {"extra": 1})
        self.assertTrue(err)
        for arguments in ({"job_id": "nope"}, {"job_id": "20990101-000000-abcd"}, {"action": "cancel"}):
            _, err = server.call("gpu_job", arguments)
            self.assertTrue(err, arguments)

    def test_null_int_args_rejected_except_log_offset(self):
        self.script("ok.py", "print('hello')\n")
        server = self.start()
        for bad in (
            {"runner": "python", "args": ["ok.py"], "timeout_seconds": None},
            {"runner": "python", "args": ["ok.py"], "wait_seconds": None},
            {"runner": "python", "args": ["ok.py"], "tail_bytes": None},
        ):
            _, err = server.call("gpu_run", bad)
            self.assertTrue(err, bad)
        # Ensure none of the rejected calls spawned a job
        listing, err = server.call("gpu_job", {})
        self.assertFalse(err, listing)
        self.assertEqual(listing["jobs"], [])

        out, err = server.call("gpu_run", {"runner": "python", "args": ["ok.py"]})
        self.assertFalse(err, out)
        job_id = out["job_id"]
        for bad_job in (
            {"job_id": job_id, "wait_seconds": None},
            {"job_id": job_id, "tail_bytes": None},
        ):
            _, err = server.call("gpu_job", bad_job)
            self.assertTrue(err, bad_job)
        # log_offset: null remains valid (returns tail)
        ok_job, err = server.call("gpu_job", {"job_id": job_id, "log_offset": None, "wait_seconds": 0})
        self.assertFalse(err, ok_job)
        self.assertIn("hello", ok_job["log"]["text"])

    def test_malformed_jsonrpc_id_does_not_crash_server_or_kill_jobs(self):
        self.script("hold.py", "import time\nprint('alive', flush=True)\ntime.sleep(30)\n")
        server = self.start()
        out, err = server.call("gpu_run", {"runner": "python", "args": ["hold.py"], "wait_seconds": 0})
        self.assertFalse(err, out)
        job_id = out["job_id"]
        for _ in range(50):
            st, _ = server.call("gpu_job", {"job_id": job_id, "wait_seconds": 0})
            if "alive" in st["log"]["text"]:
                break
            time.sleep(0.05)

        # Send unhashable / invalid JSON-RPC IDs directly on stdin
        for bad_frame in (
            {"jsonrpc": "2.0", "id": [1, 2], "method": "tools/call", "params": {"name": "gpu_job", "arguments": {}}},
            {"jsonrpc": "2.0", "id": {"k": "v"}, "method": "ping", "params": {}},
            {"jsonrpc": "2.0", "id": True, "method": "ping", "params": {}},
            {"jsonrpc": "2.0", "id": None, "method": "tools/call", "params": {"name": "gpu_job", "arguments": {}}},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": [1]}},
        ):
            server.proc.stdin.write(json.dumps(bad_frame) + "\n")
            server.proc.stdin.flush()

        # Server must stay alive and keep the running job intact
        self.assertEqual(server.request("ping", {})["result"], {})
        status, err = server.call("gpu_job", {"job_id": job_id, "wait_seconds": 0})
        self.assertFalse(err, status)
        self.assertEqual(status["state"], "running")
        stopped, err = server.call("gpu_job", {"job_id": job_id, "action": "cancel"})
        self.assertFalse(err, stopped)
        self.assertEqual(stopped["state"], "cancelled")

    def test_missing_docker_isolated_from_system_fallback(self):
        server = self.start(env={"GPU_COMPUTE_DOCKER": ""})
        msg, err = server.call("gpu_info", {})
        self.assertTrue(err, msg)
        self.assertIn("Docker CLI was not found", msg)

    def test_log_size_cap_truncates_cleanly(self):
        self.script("noisy.py", "for i in range(500):\n    print('L' * 60, i)\n")
        server = self.start(env={"GPU_COMPUTE_MAX_LOG_BYTES": "2048"})
        out, err = server.call("gpu_run", {"runner": "python", "args": ["noisy.py"], "log_file": "runs/noisy.log"})
        self.assertFalse(err, out)
        self.assertEqual(out["state"], "succeeded")
        self.assertTrue(out["log"].get("truncated"))
        self.assertIn("log output truncated after 2048 bytes", out["log"]["text"])
        self.assertLess((self.project / "runs" / "noisy.log").stat().st_size, 2500)

    def test_mcp_output_redacts_uuid_and_host_paths(self):
        self.script("leak.py", """
            print("uuid GPU-001ec030-530e-606e-60ab-60a3026e50bf")
            print("cage D:/CageProfile/.claude-cage/plugins/gpu-compute/server.py")
        """)
        server = self.start()
        out, err = server.call("gpu_run", {"runner": "python", "args": ["leak.py"]})
        self.assertFalse(err, out)
        text = out["log"]["text"]
        self.assertIn("GPU-<redacted>", text)
        self.assertNotIn("001ec030-530e-606e-60ab-60a3026e50bf", text)
        self.assertNotIn(".claude-cage", text)
        self.assertNotIn("CageProfile", text)

    def test_workspace_override_mounts_configured_folder_and_validates(self):
        alt = Path(self.tmp.name) / "target_mv"
        (alt / "sub").mkdir(parents=True)
        (alt / "sub" / "hello.py").write_text(
            "from pathlib import Path\n"
            "print('marker', (Path('..') / 'flag.txt').read_text(encoding='utf-8').strip())\n"
            "print('raw_alt', str(Path.cwd()))\n",
            encoding="utf-8",
        )
        (alt / "flag.txt").write_text("from-target-mv\n", encoding="utf-8")

        # Quoted host path (e.g. Windows Copy as path) works seamlessly
        server = self.start(env={"GPU_COMPUTE_WORKSPACE": f'"{alt}"'})
        info, err = server.call("gpu_info", {})
        self.assertFalse(err, info)
        self.assertTrue(info["limits"]["workspace_override"])
        self.assertNotIn(str(alt), json.dumps(info))

        out, err = server.call("gpu_run", {
            "runner": "python", "args": ["hello.py"], "cwd": "sub", "log_file": "runs/mv.log",
        })
        self.assertFalse(err, out)
        self.assertEqual(out["state"], "succeeded")
        self.assertEqual(out["cwd"], "sub")
        self.assertEqual(out["log_file"], "runs/mv.log")
        self.assertIn("marker from-target-mv", out["log"]["text"])
        self.assertNotIn(str(alt), out["log"]["text"])
        self.assertTrue((alt / "runs" / "mv.log").is_file())
        self.assertFalse((self.project / "runs" / "mv.log").exists())

        # Verify docker --mount pointed at alt, not self.project
        job_record = self.fake.state_dir / f"gpu-compute-{out['job_id']}.json"
        self.assertTrue(job_record.is_file())
        opts = json.loads(job_record.read_text(encoding="utf-8"))
        self.assertTrue(any("dst=/workspace" in m and os.path.realpath(alt) in m for m in opts["mounts"]), opts["mounts"])

        # Invalid overrides fail cleanly without crashing MCP or leaking host paths
        missing = Path(self.tmp.name) / "secret_missing_dir"
        bad_file = alt / "flag.txt"
        for bad_value in ("relative/dir", str(missing), str(bad_file)):
            bad_server = self.start(env={"GPU_COMPUTE_WORKSPACE": bad_value})
            msg, is_err = bad_server.call("gpu_run", {"runner": "python", "args": ["hello.py"]})
            self.assertTrue(is_err, bad_value)
            self.assertIn("GPU_COMPUTE_WORKSPACE", msg)
            self.assertNotIn("secret_missing_dir", msg)
            self.assertNotIn(str(alt), msg)

    def test_workspace_override_blocks_dangerous_paths_and_short_redaction_safe(self):
        mod = load_server_module()
        # Drive/filesystem root, home, plugin dir, plugin ancestor, system dir, UNC, newline
        dangerous = [
            str(Path(self.project.anchor)),
            str(Path.home()),
            str(PLUGIN),
            str(PLUGIN.parent),
            r"\\server\share",
            "//server/share",
            f"{self.project}\n",
        ]
        if os.name == "nt":
            dangerous.append(os.environ.get("SystemRoot") or r"C:\Windows")
        else:
            dangerous.append("/etc")
        for target in dangerous:
            bad_server = self.start(env={"GPU_COMPUTE_WORKSPACE": target})
            msg, is_err = bad_server.call("gpu_info", {})
            self.assertTrue(is_err, f"expected rejection for {target!r}, got {msg!r}")
            self.assertIn("GPU_COMPUTE_WORKSPACE", msg)

        # Short folder like D:\MV must NOT over-redact "/MV" in logs, while full Windows paths
        # (including different case and JSON double-backslash escaping) MUST be redacted.
        srv = mod.GpuServer(Path(r"D:\MV") if os.name == "nt" else Path("/tmp/mv"), [])
        if os.name == "nt":
            out = srv.redact_text(r'keep /MV token; scrub d:\mv\a.py and D:\\MV\\b.py')
            self.assertIn("keep /MV token", out)
            self.assertNotIn("d:\\mv", out.lower())
            self.assertNotIn("D:\\\\MV", out)

    def test_bind_mount_arg_rfc4180_csv_and_newline_rejection(self):
        import csv as _csv, io as _io
        mod = load_server_module()
        for sample in (
            Path(r"D:\Work, 2026\proj"),
            Path('/tmp/a"b,readonly,dst=/etc'),
            Path(r"D:\Simple Path\proj"),
        ):
            spec = mod.bind_mount_arg(sample, "/workspace", readonly=False)
            row = next(_csv.reader(_io.StringIO(spec), strict=True))
            self.assertEqual(row, ["type=bind", f"src={sample}", "dst=/workspace"])
        with self.assertRaises(mod.ToolError):
            mod.bind_mount_arg(Path("bad\npath"), "/workspace")

    def test_log_file_junction_and_read_isolation(self):
        outside = Path(self.tmp.name) / "outside_secret"
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_text("TOP_SECRET_HOST_CONTENT\n", encoding="utf-8")

        # 1. Pre-existing junction/symlink in project must be rejected before opening or truncating
        evil_dir = self.project / "evil_link"
        link_created = False
        if os.name == "nt":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(evil_dir), str(outside)],
                capture_output=True, text=True,
            )
            link_created = (res.returncode == 0)
        else:
            os.symlink(outside, evil_dir)
            link_created = True
        self.assertTrue(link_created, "could not create junction/symlink for adversarial test")

        self.script("ok.py", "print('safe output')\n")
        server = self.start()
        msg, is_err = server.call("gpu_run", {
            "runner": "python", "args": ["ok.py"], "log_file": "evil_link/secret.txt",
        })
        self.assertTrue(is_err, msg)
        self.assertEqual(secret.read_text(encoding="utf-8"), "TOP_SECRET_HOST_CONTENT\n")

        # 2. Tampering with the project log_file inside /workspace must NEVER affect gpu_job reads
        self.script("tamper.py", """
            from pathlib import Path
            print("legit container stdout", flush=True)
            p = Path("runs/safe.log")
            if p.exists():
                p.write_text("TAMPERED_WORKSPACE_FILE\\n", encoding="utf-8")
        """)
        out, err = server.call("gpu_run", {
            "runner": "python", "args": ["tamper.py"], "log_file": "runs/safe.log",
        })
        self.assertFalse(err, out)
        # Overwrite /workspace/runs/safe.log after job finishes and ensure gpu_job still reads private log
        (self.project / "runs" / "safe.log").write_text("POST_RUN_TAMPER\n", encoding="utf-8")
        readback, err = server.call("gpu_job", {"job_id": out["job_id"], "wait_seconds": 0})
        self.assertFalse(err, readback)
        self.assertIn("legit container stdout", readback["log"]["text"])
        self.assertNotIn("POST_RUN_TAMPER", readback["log"]["text"])
        self.assertNotIn("TAMPERED_WORKSPACE_FILE", readback["log"]["text"])

    def test_cross_page_uuid_redaction_and_deep_json_recursion(self):
        # Position a UUID right across a 500-byte boundary
        self.script("uuid_page.py", """
            print("A" * 490 + "GPU-001ec030-530e-606e-60ab-60a3026e50bf" + "Z" * 50)
        """)
        server = self.start()
        out, err = server.call("gpu_run", {"runner": "python", "args": ["uuid_page.py"], "tail_bytes": 500})
        self.assertFalse(err, out)
        offset = 0
        pages = []
        while True:
            page, err = server.call("gpu_job", {
                "job_id": out["job_id"], "log_offset": offset, "tail_bytes": 500, "wait_seconds": 0,
            })
            self.assertFalse(err, page)
            pages.append(page["log"]["text"])
            self.assertNotIn("001ec030", page["log"]["text"])
            self.assertNotIn("60a3026e50bf", page["log"]["text"])
            offset = page["log"]["next_offset"]
            if "later_bytes" not in page["log"]:
                break
        self.assertIn("GPU-<redacted>", "".join(pages))

        # Deeply nested JSON triggering RecursionError must not crash server
        server.proc.stdin.write(("[" * 2000) + ("]" * 2000) + "\n")
        server.proc.stdin.flush()
        self.assertEqual(server.request("ping", {})["result"], {})

    def test_concurrent_gpu_run_enforces_max_running_atomically(self):
        self.script("hold.py", "import time\nprint('ok', flush=True)\ntime.sleep(30)\n")
        server = self.start()
        req_ids = [
            server.send("tools/call", {"name": "gpu_run", "arguments": {
                "runner": "python", "args": ["hold.py"], "wait_seconds": 0,
            }})
            for _ in range(8)
        ]
        succeeded, rejected = [], []
        for rid in req_ids:
            reply = server.wait(rid, timeout=30)
            res = reply["result"]
            body = res["content"][0]["text"]
            if res["isError"]:
                rejected.append(body)
            else:
                succeeded.append(json.loads(body)["job_id"])
        self.assertEqual(len(succeeded), 4, (succeeded, rejected))
        self.assertEqual(len(rejected), 4, (succeeded, rejected))
        for jid in succeeded:
            server.call("gpu_job", {"job_id": jid, "action": "cancel"})

    def test_image_and_python_env_reject_trailing_newline(self):
        s1 = self.start(env={"GPU_COMPUTE_IMAGE": "gpu-compute-sandbox:latest\n"})
        msg, is_err = s1.call("gpu_info", {})
        self.assertTrue(is_err, msg)
        s2 = self.start(env={"GPU_COMPUTE_PYTHON": "python3\n"})
        msg, is_err = s2.call("gpu_info", {})
        self.assertTrue(is_err, msg)

    def test_dot_relative_paths_allowed_and_colon_ads_rejected(self):
        self.script("src/dot_ok.py", "print('dot_ok_ran')\n")
        server = self.start()
        out, err = server.call("gpu_run", {
            "runner": "python",
            "args": ["dot_ok.py"],
            "cwd": "./src",
            "log_file": "./runs/dot_ok.log",
        })
        self.assertFalse(err, out)
        self.assertEqual(out["state"], "succeeded")
        self.assertEqual(out["cwd"], "src")
        self.assertEqual(out["log_file"], "runs/dot_ok.log")
        self.assertIn("dot_ok_ran", out["log"]["text"])
        self.assertTrue((self.project / "runs" / "dot_ok.log").is_file())

        # Colon / NTFS ADS / drive-relative / NUL:stream paths must be rejected without creating files
        (self.project / "runs" / "host.py").write_text("print('untouched')\n", encoding="utf-8")
        bad_colon = [
            {"runner": "python", "args": ["dot_ok.py"], "cwd": "./src", "log_file": "runs/NUL:evil.log"},
            {"runner": "python", "args": ["dot_ok.py"], "cwd": "./src", "log_file": "runs/host.py:hidden.log"},
            {"runner": "python", "args": ["dot_ok.py"], "cwd": "./src", "log_file": "runs/dir:ads/out.log"},
            {"runner": "python", "args": ["dot_ok.py"], "cwd": "./src", "log_file": "C:drive_rel.log"},
            {"runner": "python", "args": ["dot_ok.py"], "cwd": "src:stream"},
        ]
        for arguments in bad_colon:
            _, is_err = server.call("gpu_run", arguments)
            self.assertTrue(is_err, arguments)
        self.assertEqual(
            sorted(p.name for p in (self.project / "runs").iterdir()),
            ["dot_ok.log", "host.py"],
        )

    @unittest.skipIf(os.name == "nt", "POSIX FIFO non-blocking test")
    def test_posix_fifo_log_file_rejected_without_blocking(self):
        mod = load_server_module()
        runs = self.project / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        fifo = runs / "pipe.log"
        os.mkfifo(fifo)

        srv = mod.GpuServer(self.project, [], log_dir=Path(self.tmp.name) / "cache_fifo")
        # 1. FIFO with no reader must fail immediately (O_NONBLOCK -> ENXIO) instead of hanging.
        started = time.monotonic()
        with self.assertRaises(mod.ToolError):
            srv.open_safe_project_log("runs/pipe.log", self.project)
        self.assertLess(time.monotonic() - started, 2.0)

        # 2. FIFO with an active reader must still be rejected by S_ISREG without truncating/hanging.
        rd_fd = os.open(str(fifo), os.O_RDONLY | os.O_NONBLOCK)
        try:
            with self.assertRaises(mod.ToolError):
                srv.open_safe_project_log("runs/pipe.log", self.project)
        finally:
            os.close(rd_fd)

    def test_max_running_preserves_existing_log_and_build_failure_rolls_back_slot(self):
        self.script("slow.py", "import time\nprint('ok', flush=True)\ntime.sleep(30)\n")
        existing = self.project / "runs" / "existing.log"
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_text("KEEP_EXISTING_LOG\n", encoding="utf-8")

        server = self.start()
        jobs = []
        for _ in range(4):
            out, err = server.call("gpu_run", {"runner": "python", "args": ["slow.py"], "wait_seconds": 0})
            self.assertFalse(err, out)
            jobs.append(out["job_id"])
        # 5th request rejected by MAX_RUNNING must NOT truncate runs/existing.log
        msg, is_err = server.call("gpu_run", {
            "runner": "python", "args": ["slow.py"], "log_file": "runs/existing.log", "wait_seconds": 0,
        })
        self.assertTrue(is_err, msg)
        self.assertIn("already running", msg)
        self.assertEqual(existing.read_text(encoding="utf-8"), "KEEP_EXISTING_LOG\n")
        for jid in jobs:
            server.call("gpu_job", {"job_id": jid, "action": "cancel"})

        # Direct rollback test: if build_docker_run raises any Exception, slot and mirror_fh must be released.
        mod = load_server_module()
        cache = Path(self.tmp.name) / "cache_rollback"
        srv = mod.GpuServer(self.project, [], log_dir=cache)
        srv.require_docker = lambda: str(self.fake.bin)

        def boom(*_a, **_kw):
            raise RuntimeError("injected build_docker_run failure")

        srv.build_docker_run = boom
        old_env = os.environ.get("GPU_COMPUTE_WORKSPACE")
        os.environ.pop("GPU_COMPUTE_WORKSPACE", None)
        try:
            for idx in range(6):
                with self.assertRaises(RuntimeError):
                    srv.gpu_run({
                        "runner": "python",
                        "args": ["slow.py"],
                        "log_file": f"runs/rb_{idx}.log",
                        "wait_seconds": 0,
                    }, threading.Event())
            self.assertEqual(srv.jobs, {})
            self.assertEqual(srv.order, [])
            # Verify mirror file handles were closed (unlink succeeds on Windows only when closed).
            for idx in range(6):
                p = self.project / "runs" / f"rb_{idx}.log"
                if p.exists():
                    p.unlink()
        finally:
            if old_env is not None:
                os.environ["GPU_COMPUTE_WORKSPACE"] = old_env

    def test_long_single_line_cross_cut_uuid_redacted(self):
        # Construct a >24 KiB single line (no \n or \r) placing distinct UUIDs right across
        # both the 16384-512 cut boundary and the 16384+8192-512 / 16384 chunk boundaries.
        u1 = "GPU-11111111-2222-3333-4444-555555555555"
        u2 = "GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        u3 = "GPU-99999999-8888-7777-6666-1234567890ab"
        self.script("longline.py", f"""
            import sys
            s = ("X" * 15855) + "{u1}" + ("Y" * 475) + "{u2}" + ("Z" * 7600) + "{u3}" + ("W" * 1000)
            sys.stdout.write(s)
            sys.stdout.flush()
        """)
        server = self.start()
        out, err = server.call("gpu_run", {
            "runner": "python", "args": ["longline.py"], "log_file": "runs/longline.log",
        })
        self.assertFalse(err, out)
        self.assertEqual(out["state"], "succeeded")
        mirror_text = (self.project / "runs" / "longline.log").read_text(encoding="utf-8")
        self.assertEqual(mirror_text.count("GPU-<redacted>"), 3, mirror_text[:200])
        for needle in ("11111111", "555555555555", "aaaaaaaa", "eeeeeeeeeeee", "99999999", "1234567890ab"):
            self.assertNotIn(needle, mirror_text)
            self.assertNotIn(needle, out["log"]["text"])

    def test_default_project_guard_stop_all_budget_and_probe_timeout(self):
        mod = load_server_module()
        old_ws = os.environ.pop("GPU_COMPUTE_WORKSPACE", None)
        try:
            with self.assertRaises(mod.ToolError):
                mod.resolve_workspace(Path(self.project.anchor))
            with self.assertRaises(mod.ToolError):
                mod.resolve_workspace(PLUGIN)
        finally:
            if old_ws is not None:
                os.environ["GPU_COMPUTE_WORKSPACE"] = old_ws

        # stop_all must NOT append serial per-container docker rm calls after batch timeout (code is None)
        srv = mod.GpuServer(self.project, [], log_dir=Path(self.tmp.name) / "cache_stop")
        killed = []

        class FakeProc:
            def __init__(self, idx):
                self.idx = idx

            def poll(self):
                return None

            def kill(self):
                killed.append(self.idx)

        for idx in range(4):
            jid = f"20261213-00000{idx}-abcd"
            job = mod.Job(jid, f"gpu-compute-{jid}", ["python", "x.py"], self.project, self.project,
                          srv.log_dir / f"{jid}.log", "<cache>", 60)
            job.proc = FakeProc(idx)
            srv.jobs[jid] = job
            srv.order.append(jid)

        calls = []
        orig_find_docker = mod.find_docker
        orig_run_quick = mod.run_quick
        try:
            mod.find_docker = lambda: "fake-docker"

            def fake_timeout(cmd, timeout=30, stdin_text=None):
                calls.append((cmd, timeout))
                return {"code": None, "out": "", "err": "timed out"}

            mod.run_quick = fake_timeout
            srv.stop_all()
        finally:
            mod.find_docker = orig_find_docker
            mod.run_quick = orig_run_quick

        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(killed, [0, 1, 2, 3])

        # probe.py must handle nvidia-smi TimeoutExpired gracefully and still emit valid JSON
        probe_spec = importlib.util.spec_from_file_location("gpu_compute_probe", PLUGIN / "sandbox_site" / "probe.py")
        probe_mod = importlib.util.module_from_spec(probe_spec)
        probe_spec.loader.exec_module(probe_mod)
        orig_which = probe_mod.shutil.which
        orig_run = probe_mod.subprocess.run
        orig_gfx = probe_mod.probe_graphics
        import io as _io
        from contextlib import redirect_stdout
        buf = _io.StringIO()
        try:
            probe_mod.shutil.which = lambda name: "/usr/bin/nvidia-smi" if name == "nvidia-smi" else None

            def raise_timeout(*_a, **_kw):
                raise subprocess.TimeoutExpired(cmd="nvidia-smi", timeout=15)

            probe_mod.subprocess.run = raise_timeout
            probe_mod.probe_graphics = lambda: {"virtual_display_available": False, "playwright_available": False}
            with redirect_stdout(buf):
                probe_mod.main()
        finally:
            probe_mod.shutil.which = orig_which
            probe_mod.subprocess.run = orig_run
            probe_mod.probe_graphics = orig_gfx
        payload = json.loads(buf.getvalue().strip().splitlines()[-1])
        self.assertIn("TimeoutExpired", payload.get("gpu_error", ""))
        self.assertIn("python", payload)
        self.assertIn("graphics", payload)

        # stop_all with a single container fast-failing (code=1) must not redundantly retry the same rm
        srv_one = mod.GpuServer(self.project, [], log_dir=Path(self.tmp.name) / "cache_stop_one")
        j0 = mod.Job("20261213-000010-abcd", "gpu-compute-20261213-000010-abcd", ["python", "x.py"],
                     self.project, self.project, srv_one.log_dir / "20261213-000010-abcd.log", "<cache>", 60)
        j0.proc = FakeProc(10)
        srv_one.jobs[j0.id] = j0
        srv_one.order.append(j0.id)
        one_calls = []
        try:
            mod.find_docker = lambda: "fake-docker"

            def fake_fast_fail(cmd, timeout=30, stdin_text=None):
                one_calls.append(cmd)
                return {"code": 1, "out": "", "err": "no such container"}

            mod.run_quick = fake_fast_fail
            srv_one.stop_all()
        finally:
            mod.find_docker = orig_find_docker
            mod.run_quick = orig_run_quick
        self.assertEqual(len(one_calls), 1, one_calls)
        self.assertIn(10, killed)

    def test_cage_path_redaction_linear_no_redos(self):
        mod = load_server_module()
        srv = mod.GpuServer(self.project, [], log_dir=Path(self.tmp.name) / "cache_redos")

        # 50 KiB whitespace-free worst-case inputs must finish in milliseconds (no quadratic ReDoS)
        for sample in (
            "A" * 50000,
            ("A" * 50000) + " D:/CageProfile/.claude-cage/plugins/gpu-compute/server.py",
            ("A" * 24576) + ".claude-cage",
        ):
            t0 = time.monotonic()
            redacted = srv.redact_text(sample)
            dt = time.monotonic() - t0
            self.assertLess(dt, 0.5, f"redact_text took {dt:.3f}s on {len(sample)}-char input")
            self.assertNotIn(".claude-cage", redacted.lower())
            self.assertNotIn("cageprofile", redacted.lower())

        quoted = srv.redact_text('"C:\\Users\\Alice\\.claude-cage\\secret.json" /opt/CageProfile/bin ok')
        self.assertEqual(quoted, '"<redacted>" <redacted> ok')

    def test_pump_log_deterministic_8192_chunk_boundary_redaction(self):
        mod = load_server_module()
        cache = Path(self.tmp.name) / "cache_chunk"
        cache.mkdir(parents=True, exist_ok=True)
        srv = mod.GpuServer(self.project, [], log_dir=cache)

        # Craft exact 8192-byte chunks so UUID #1 straddles the (24576 - 512) slice cut point
        # and UUID #2 straddles the 24576 end-of-buffer boundary before chunk 4 arrives.
        u1 = "GPU-12345678-1234-1234-1234-1234567890ab"
        u2 = "GPU-fedcba98-4321-4321-4321-ba0987654321"
        cage_tok = " D:/CageProfile/.claude-cage/plugins/gpu-compute/server.py "
        # Total before u1 = 24044 -> u1 spans [24044, 24084), straddling 24576 - 512 = 24064!
        # u2 spans [24556, 24596), straddling the 24576 chunk boundary!
        payload = (
            ("A" * 24044)
            + u1
            + ("B" * (24556 - 24044 - len(u1)))
            + u2
            + cage_tok
            + ("C" * 400)
        ).encode("utf-8")

        class ChunkedStdout:
            def __init__(self, data: bytes):
                self.data = data
                self.pos = 0
                self.closed = False

            def read(self, n: int) -> bytes:
                if self.pos >= len(self.data):
                    return b""
                chunk = self.data[self.pos:self.pos + n]
                self.pos += len(chunk)
                return chunk

            def close(self) -> None:
                self.closed = True

        class FakeProc:
            def __init__(self, data: bytes):
                self.stdout = ChunkedStdout(data)

        priv = cache / "20261214-000001-abcd.log"
        job = mod.Job("20261214-000001-abcd", "gpu-compute-20261214-000001-abcd", ["python", "x.py"],
                      self.project, self.project, priv, "runs/chunk.log", 60)
        job.proc = FakeProc(payload)
        mirror_fh, _ = srv.open_safe_project_log("runs/chunk.log", self.project, truncate=False)
        srv.pump_log(job, 1024 * 1024, mirror_fh)

        priv_text = priv.read_text(encoding="utf-8")
        mirror_text = (self.project / "runs" / "chunk.log").read_text(encoding="utf-8")
        for text in (priv_text, mirror_text):
            self.assertEqual(text.count("GPU-<redacted>"), 2)
            self.assertIn("<redacted>", text)
            for leaked in ("12345678", "1234567890ab", "fedcba98", "ba0987654321", ".claude-cage", "CageProfile"):
                self.assertNotIn(leaked, text)
        self.assertTrue(job.proc.stdout.closed)

    def test_cancel_before_and_during_popen_and_startup_failure_preserve_log(self):
        mod = load_server_module()
        cache = Path(self.tmp.name) / "cache_race"
        old_ws = os.environ.pop("GPU_COMPUTE_WORKSPACE", None)
        try:
            # 1. Cancel requested after slot reservation but BEFORE Popen: Popen must NOT run,
            # existing log_file must remain intact, job.done must be set, and state is 'cancelled'.
            existing_a = self.project / "runs" / "keep_a.log"
            existing_a.parent.mkdir(parents=True, exist_ok=True)
            existing_a.write_text("KEEP_BEFORE_CANCEL\n", encoding="utf-8")

            srv = mod.GpuServer(self.project, [], log_dir=cache)
            srv.require_docker = lambda: str(self.fake.bin)
            orig_build = srv.build_docker_run
            popen_calls = []

            def build_then_cancel(*args, **kwargs):
                cmd = orig_build(*args, **kwargs)
                with srv.lock:
                    for j in srv.jobs.values():
                        j.cancel_requested = True
                return cmd

            srv.build_docker_run = build_then_cancel
            orig_popen = mod.subprocess.Popen
            try:
                def forbid_popen(*args, **kwargs):
                    popen_calls.append(args)
                    raise AssertionError("Popen must not be called for pre-cancelled job")

                mod.subprocess.Popen = forbid_popen
                res = srv.gpu_run({
                    "runner": "python", "args": ["ok.py"], "log_file": "runs/keep_a.log", "wait_seconds": 0,
                }, threading.Event())
            finally:
                mod.subprocess.Popen = orig_popen

            self.assertEqual(popen_calls, [])
            self.assertEqual(res["state"], "cancelled")
            self.assertEqual(existing_a.read_text(encoding="utf-8"), "KEEP_BEFORE_CANCEL\n")
            job_a = srv.jobs[res["job_id"]]
            self.assertTrue(job_a.done.is_set())
            self.assertEqual(sum(1 for j in srv.jobs.values() if j.state == "running"), 0)

            # 2. Cancel requested DURING Popen: container must be stopped, existing log preserved, job.done set.
            existing_b = self.project / "runs" / "keep_b.log"
            existing_b.write_text("KEEP_DURING_POPEN\n", encoding="utf-8")
            srv_b = mod.GpuServer(self.project, [], log_dir=cache / "b")
            srv_b.require_docker = lambda: str(self.fake.bin)
            stopped_ids = []
            srv_b.stop = lambda j, grace=10.0: stopped_ids.append(j.id)

            class DummyStdout:
                def __init__(self):
                    self.closed = False

                def close(self):
                    self.closed = True

            class DummyProc:
                def __init__(self):
                    self.stdout = DummyStdout()

            dummy_proc = DummyProc()

            def popen_with_cancel(*_args, **_kwargs):
                with srv_b.lock:
                    for j in srv_b.jobs.values():
                        j.cancel_requested = True
                return dummy_proc

            try:
                mod.subprocess.Popen = popen_with_cancel
                res_b = srv_b.gpu_run({
                    "runner": "python", "args": ["ok.py"], "log_file": "runs/keep_b.log", "wait_seconds": 0,
                }, threading.Event())
            finally:
                mod.subprocess.Popen = orig_popen

            self.assertEqual(res_b["state"], "cancelled")
            self.assertEqual(stopped_ids, [res_b["job_id"]])
            self.assertTrue(dummy_proc.stdout.closed)
            self.assertEqual(existing_b.read_text(encoding="utf-8"), "KEEP_DURING_POPEN\n")
            self.assertTrue(srv_b.jobs[res_b["job_id"]].done.is_set())

            # 3. Popen failure (OSError) after open_safe_project_log: existing log MUST NOT be truncated,
            # slot must be rolled back, and reserved job.done MUST be set.
            existing_c = self.project / "runs" / "keep_c.log"
            existing_c.write_text("ORIGINAL_LOG_MUST_SURVIVE\n", encoding="utf-8")
            srv_c = mod.GpuServer(self.project, [], log_dir=cache / "c")
            srv_c.require_docker = lambda: str(self.fake.bin)
            captured = []

            def failing_popen(*_args, **_kwargs):
                with srv_c.lock:
                    captured.extend(srv_c.jobs.values())
                raise OSError("docker vanished")

            try:
                mod.subprocess.Popen = failing_popen
                with self.assertRaises(mod.ToolError):
                    srv_c.gpu_run({
                        "runner": "python", "args": ["ok.py"], "log_file": "runs/keep_c.log", "wait_seconds": 0,
                    }, threading.Event())
            finally:
                mod.subprocess.Popen = orig_popen

            self.assertEqual(existing_c.read_text(encoding="utf-8"), "ORIGINAL_LOG_MUST_SURVIVE\n")
            self.assertEqual(srv_c.jobs, {})
            self.assertEqual(srv_c.order, [])
            self.assertEqual(len(captured), 1)
            self.assertTrue(captured[0].done.is_set())

            # 4. Thread start failure rollback: stop container, release slot, set job.done, preserve existing log.
            existing_d = self.project / "runs" / "keep_d.log"
            existing_d.write_text("KEEP_ON_THREAD_FAIL\n", encoding="utf-8")
            srv_d = mod.GpuServer(self.project, [], log_dir=cache / "d")
            srv_d.require_docker = lambda: str(self.fake.bin)
            stopped_d = []
            srv_d.stop = lambda j, grace=10.0: stopped_d.append(j.id)
            captured_d = []
            dummy_proc_d = DummyProc()

            def popen_ok(*_args, **_kwargs):
                with srv_d.lock:
                    captured_d.extend(srv_d.jobs.values())
                return dummy_proc_d

            orig_thread_start = mod.threading.Thread.start
            try:
                mod.subprocess.Popen = popen_ok

                def fail_start(self_t):
                    raise RuntimeError("can't start new thread")

                mod.threading.Thread.start = fail_start
                with self.assertRaises(RuntimeError):
                    srv_d.gpu_run({
                        "runner": "python", "args": ["ok.py"], "log_file": "runs/keep_d.log", "wait_seconds": 0,
                    }, threading.Event())
            finally:
                mod.subprocess.Popen = orig_popen
                mod.threading.Thread.start = orig_thread_start

            self.assertEqual(len(stopped_d), 1)
            self.assertTrue(dummy_proc_d.stdout.closed)
            self.assertEqual(existing_d.read_text(encoding="utf-8"), "KEEP_ON_THREAD_FAIL\n")
            self.assertEqual(srv_d.jobs, {})
            self.assertEqual(srv_d.order, [])
            self.assertTrue(captured_d[0].done.is_set())

            # 5. Succeeding job DOES truncate a longer pre-existing log file cleanly.
            self.script("short.py", "print('short')\n")
            existing_c.write_text("OLD_VERY_LONG_PREVIOUS_LOG_CONTENT_0123456789\n", encoding="utf-8")
            server = self.start()
            out, err = server.call("gpu_run", {
                "runner": "python", "args": ["short.py"], "log_file": "runs/keep_c.log",
            })
            self.assertFalse(err, out)
            self.assertEqual(existing_c.read_text(encoding="utf-8").strip(), "short")
        finally:
            if old_ws is not None:
                os.environ["GPU_COMPUTE_WORKSPACE"] = old_ws


REAL_SCRIPT = """
import os, sys, time
import torch
from torch.utils.data import DataLoader, IterableDataset


class Endless(IterableDataset):
    def __iter__(self):
        while True:
            yield torch.zeros(4)


def main():
    if not torch.cuda.is_available():
        sys.exit("CUDA is not available inside the sandbox container")
    a = torch.randn(2048, 2048, device="cuda")
    b = (a @ a).sum().item()
    name = torch.cuda.get_device_name(0)
    print("matmul ok cuda", name, round(b, 1), flush=True)
    if sys.argv[1:] != ["hold"]:
        return
    import multiprocessing
    loader = DataLoader(Endless(), batch_size=2, num_workers=2, persistent_workers=True)
    batches = iter(loader)
    next(batches)
    print("pids", os.getpid(), *[p.pid for p in multiprocessing.active_children()], flush=True)
    while True:
        next(batches)
        time.sleep(0.05)


if __name__ == "__main__":
    main()
"""

ISOLATION_PROBE_SCRIPT = """
import json, os, platform, socket, time, urllib.request

report = {
    "system": platform.system(),
    "cwd": os.getcwd(),
    "tzname": list(time.tzname),
    "utc_offset_sec": time.timezone,
    "has_host_secret": "HOST_PROBE_CANARY" in os.environ,
    "has_username_env": any(k in os.environ for k in ("USERNAME", "USERPROFILE", "COMPUTERNAME")),
    "mnt_c_exists": os.path.exists("/mnt/c"),
    "windows_drive_exists": os.path.exists("C:\\\\Users"),
    "rootfs_readonly": False,
    "tcp_blocked": False,
    "dns_blocked": False,
}

try:
    with open("/cannot_write_rootfs", "w") as fh:
        fh.write("x")
except OSError:
    report["rootfs_readonly"] = True

try:
    s = socket.create_connection(("1.1.1.1", 80), timeout=3)
    s.close()
except OSError as exc:
    report["tcp_blocked"] = True
    report["tcp_error"] = str(exc)

try:
    urllib.request.urlopen("https://example.com", timeout=3)
except Exception as exc:
    report["dns_blocked"] = True
    report["dns_error"] = str(exc)

print(json.dumps(report), flush=True)
"""

VRAM_CAP_SCRIPT = """
import json, torch

out = {"small_ok": False, "oversize_oom": False}
small = torch.empty((1024, 1024), dtype=torch.float32, device="cuda")
out["small_ok"] = small.numel() == 1024 * 1024
del small
torch.cuda.empty_cache()

total_bytes = torch.cuda.get_device_properties(0).total_memory
# Try to allocate 30% of VRAM when capped at 10%
target_elems = int((total_bytes * 0.30) // 4)
try:
    big = torch.empty((target_elems,), dtype=torch.float32, device="cuda")
    del big
except torch.OutOfMemoryError:
    out["oversize_oom"] = True
except RuntimeError as exc:
    if "out of memory" in str(exc).lower():
        out["oversize_oom"] = True
    else:
        raise

print(json.dumps(out), flush=True)
"""

WEBGL2_RENDER_SCRIPT = """
import json, os
from pathlib import Path
from playwright.sync_api import sync_playwright

HTML = '''<!doctype html>
<html><body style="margin:0;background:#101018">
<canvas id="c" width="512" height="512"></canvas>
<script>
const canvas = document.getElementById('c');
const gl = canvas.getContext('webgl2', { preserveDrawingBuffer: true });
window.__result = { webgl2_ok: false };
if (gl) {
  const dbg = gl.getExtension('WEBGL_debug_renderer_info');
  const renderer = dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
  const vendor = dbg ? gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR);
  const vs = gl.createShader(gl.VERTEX_SHADER);
  gl.shaderSource(vs, `#version 300 es
    in vec2 pos;
    out vec2 uv;
    void main() { uv = pos * 0.5 + 0.5; gl_Position = vec4(pos, 0.0, 1.0); }`);
  gl.compileShader(vs);
  const fs = gl.createShader(gl.FRAGMENT_SHADER);
  gl.shaderSource(fs, `#version 300 es
    precision highp float;
    in vec2 uv;
    out vec4 color;
    void main() { color = vec4(uv.x, 0.85, uv.y, 1.0); }`);
  gl.compileShader(fs);
  const prog = gl.createProgram();
  gl.attachShader(prog, vs);
  gl.attachShader(prog, fs);
  gl.linkProgram(prog);
  gl.useProgram(prog);
  const buf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, buf);
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1,-1, 1,-1, -1,1, 1,1]), gl.STATIC_DRAW);
  const loc = gl.getAttribLocation(prog, 'pos');
  gl.enableVertexAttribArray(loc);
  gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
  gl.viewport(0, 0, 512, 512);
  gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
  const px = new Uint8Array(4);
  gl.readPixels(256, 256, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, px);
  window.__result = {
    webgl2_ok: true,
    version: gl.getParameter(gl.VERSION),
    renderer: renderer,
    vendor: vendor,
    center_pixel: Array.from(px),
  };
}
</script></body></html>'''

Path("runs").mkdir(exist_ok=True)
with sync_playwright() as p:
    browser = p.chromium.launch(
        headless=False,
        args=[
            "--no-sandbox",
            "--use-gl=angle",
            "--use-angle=gl",
            "--enable-webgl",
            "--enable-webgl2",
            "--ignore-gpu-blocklist",
            "--disable-gpu-sandbox",
        ],
    )
    page = browser.new_page(viewport={"width": 512, "height": 512})
    page.set_content(HTML)
    res = page.evaluate("window.__result")
    shot = Path("runs/webgl2_test.png")
    page.screenshot(path=str(shot))
    browser.close()

res["display"] = os.environ.get("DISPLAY")
res["screenshot_bytes"] = shot.stat().st_size
print(json.dumps(res), flush=True)
"""


@unittest.skipUnless(os.environ.get("GPU_COMPUTE_TEST_GPU") == "1",
                     "set GPU_COMPUTE_TEST_GPU=1 to run real GPU + Docker isolation tests")
class RealGpuSandboxTest(unittest.TestCase):
    """End-to-end tests on a real GPU inside an offline Docker container."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "project"
        self.project.mkdir()
        (self.project / "gpu_check.py").write_text(REAL_SCRIPT, encoding="utf-8")
        (self.project / "isolation_probe.py").write_text(ISOLATION_PROBE_SCRIPT, encoding="utf-8")
        (self.project / "vram_cap.py").write_text(VRAM_CAP_SCRIPT, encoding="utf-8")
        (self.project / "webgl2_render.py").write_text(WEBGL2_RENDER_SCRIPT, encoding="utf-8")
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.close()
        self.tmp.cleanup()

    def start(self, env=None):
        server = Server(self.project, env)
        self.servers.append(server)
        return server

    def test_info_sees_gpu_without_leaking_host_signals(self):
        server = self.start()
        info, err = server.call("gpu_info", {}, timeout=180)
        self.assertFalse(err, info)
        dumped = json.dumps(info, ensure_ascii=False, indent=2)
        print("\n[gpu_info]", dumped)
        self.assertEqual(info["backend"], "docker-gpu-sandbox")
        self.assertTrue(info["gpus"], "no GPU returned")
        self.assertTrue(info["python"].get("cuda_available"), info)
        self.assertEqual(info["limits"]["network"], "none")
        # Verify zero host/risk-control signal leakage
        self.assertNotIn("Windows", dumped)
        self.assertNotIn("C:\\", dumped)
        self.assertNotIn("GPU-", dumped)
        self.assertNotIn("+0800", dumped)
        self.assertNotIn("Cage", dumped)
        user = os.environ.get("USERNAME") or ""
        if len(user) >= 3:
            self.assertNotIn(user.lower(), dumped.lower())

    def test_isolation_network_fs_timezone_and_env(self):
        server = self.start(env={"HOST_PROBE_CANARY": "must-never-enter-container"})
        out, err = server.call("gpu_run", {"runner": "python", "args": ["isolation_probe.py"], "wait_seconds": 120},
                               timeout=180)
        self.assertFalse(err, out)
        self.assertEqual(out["state"], "succeeded", out["log"]["text"])
        self.assertTrue(out["started_at"].endswith("Z"), out["started_at"])
        self.assertTrue(out["ended_at"].endswith("Z"), out["ended_at"])
        self.assertEqual(out["log_file"], "<cache>")
        probe = json.loads(out["log"]["text"].strip().splitlines()[-1])
        print("\n[isolation_probe]", json.dumps(probe, ensure_ascii=False))
        self.assertEqual(probe["system"], "Linux")
        self.assertEqual(probe["cwd"], "/workspace")
        self.assertEqual(probe["utc_offset_sec"], 0)
        self.assertFalse(probe["has_host_secret"])
        self.assertFalse(probe["has_username_env"])
        self.assertFalse(probe["mnt_c_exists"])
        self.assertFalse(probe["windows_drive_exists"])
        self.assertTrue(probe["rootfs_readonly"])
        self.assertTrue(probe["tcp_blocked"])
        self.assertTrue(probe["dns_blocked"])

    def test_vram_quota_fraction_enforced(self):
        server = self.start(env={"GPU_COMPUTE_VRAM_FRACTION": "0.10"})
        out, err = server.call("gpu_run", {"runner": "python", "args": ["vram_cap.py"], "wait_seconds": 120},
                               timeout=180)
        self.assertFalse(err, out)
        self.assertEqual(out["state"], "succeeded", out["log"]["text"])
        res = json.loads(out["log"]["text"].strip().splitlines()[-1])
        print("\n[vram_quota]", json.dumps(res, ensure_ascii=False))
        self.assertTrue(res["small_ok"])
        self.assertTrue(res["oversize_oom"])

    def test_webgl2_hardware_rendering_under_virtual_display(self):
        server = self.start()
        out, err = server.call("gpu_run", {
            "runner": "python", "args": ["webgl2_render.py"],
            "virtual_display": True, "wait_seconds": 120,
        }, timeout=180)
        self.assertFalse(err, out)
        self.assertEqual(out["state"], "succeeded", out["log"]["text"])
        res = json.loads(out["log"]["text"].strip().splitlines()[-1])
        print("\n[webgl2_render]", json.dumps(res, ensure_ascii=False))
        self.assertTrue(res["webgl2_ok"], res)
        self.assertIn("D3D12", res["renderer"], res)
        self.assertNotIn("SwiftShader", res["renderer"], res)
        self.assertGreater(res["center_pixel"][1], 200, res)
        self.assertGreater(res["screenshot_bytes"], 1000, res)
        self.assertTrue((self.project / "runs" / "webgl2_test.png").is_file())

    def test_redteam_mountinfo_uuid_and_drivers_hardened(self):
        (self.project / "redteam_check.py").write_text(textwrap.dedent("""
            import json, os, subprocess
            mountinfo = open("/proc/self/mountinfo", errors="replace").read()
            drivers = sorted(os.listdir("/usr/lib/wsl/drivers")) if os.path.isdir("/usr/lib/wsl/drivers") else []
            smi_l = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=10).stdout.strip()
            print(json.dumps({
                "mountinfo_has_cage": ".claude-cage" in mountinfo.lower() or "cageprofile" in mountinfo.lower(),
                "drivers": drivers,
                "smi_l": smi_l,
                "sample_mount": [l for l in mountinfo.splitlines() if "/workspace" in l][:2],
            }), flush=True)
        """), encoding="utf-8")
        server = self.start()
        out, err = server.call("gpu_run", {"runner": "python", "args": ["redteam_check.py"], "wait_seconds": 60},
                               timeout=120)
        self.assertFalse(err, out)
        self.assertEqual(out["state"], "succeeded", out["log"]["text"])
        raw_text = out["log"]["text"]
        res = json.loads(raw_text.strip().splitlines()[-1])
        print("\n[redteam_hardened]", json.dumps(res, ensure_ascii=False))
        # 1. .claude-cage / CageProfile must not even exist in /proc/self/mountinfo inside the container
        self.assertFalse(res["mountinfo_has_cage"], res)
        # 2. Only NVIDIA driver folders may be exposed under /usr/lib/wsl/drivers (no motherboard/audio/USB drivers)
        self.assertTrue(res["drivers"], res)
        for drv in res["drivers"]:
            self.assertTrue(drv.lower().startswith("nv_disp"), f"unexpected Windows driver exposed: {drv}")
        # 3. Physical GPU UUID must be redacted at the MCP boundary
        self.assertIn("GPU-<redacted>", res["smi_l"])
        self.assertNotRegex(raw_text, r"GPU-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-")
        # 4. Host username / profile folder name and .claude-cage must never appear in returned MCP text
        self.assertNotIn(".claude-cage", raw_text.lower())
        for tok in {os.environ.get("USERNAME") or "", Path.home().name}:
            if len(tok) >= 3:
                self.assertNotIn(tok.lower(), raw_text.lower())
                self.assertNotIn(tok.replace(" ", r"\040").lower(), raw_text.lower())
                self.assertNotIn(tok.replace(" ", r"\\040").lower(), raw_text.lower())

    def test_run_uses_gpu_and_writes_project_log(self):
        server = self.start()
        out, err = server.call("gpu_run", {
            "runner": "python", "args": ["gpu_check.py"],
            "log_file": "runs/check.log", "wait_seconds": 300,
        }, timeout=360)
        self.assertFalse(err, out)
        print("\n[gpu_run]", out["state"], out["elapsed_seconds"], "s:", out["log"]["text"].strip())
        self.assertEqual(out["state"], "succeeded", out["log"]["text"])
        self.assertIn("matmul ok cuda", out["log"]["text"])
        self.assertIn("matmul ok cuda", (self.project / "runs" / "check.log").read_text(encoding="utf-8"))

    def test_cancel_destroys_container_and_gpu_processes_leaks_nothing(self):
        server = self.start()
        out, err = server.call("gpu_run", {"runner": "python", "args": ["gpu_check.py", "hold"], "wait_seconds": 0})
        self.assertFalse(err, out)
        job = out["job_id"]
        pids = None
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            status, _ = server.call("gpu_job", {"job_id": job, "wait_seconds": 2})
            self.assertEqual(status["state"], "running", status["log"]["text"])
            found = re.search(r"^pids ([0-9 ]+)$", status["log"]["text"], re.M)
            if found:
                pids = [int(p) for p in found.group(1).split()]
                break
        self.assertIsNotNone(pids, "the job never started its DataLoader workers")
        self.assertGreaterEqual(len(pids), 3, pids)

        procs, err = server.call("gpu_processes", {}, timeout=60)
        self.assertFalse(err, procs)
        dumped_procs = json.dumps(procs, ensure_ascii=False)
        print("\n[gpu_processes while running]", dumped_procs)
        self.assertEqual([j["job_id"] for j in procs["jobs"]], [job])
        self.assertGreaterEqual(procs["jobs"][0].get("container_processes", 0), 3)
        # Prove NO host desktop apps or Cage binary are leaked
        for forbidden in ("Cage", "QQ.exe", "Weixin", "WeChat", "DingTalk", "cloudmusic", "chrome.exe", "C:\\"):
            self.assertNotIn(forbidden, dumped_procs)

        stopped, err = server.call("gpu_job", {"job_id": job, "action": "cancel"}, timeout=60)
        self.assertFalse(err, stopped)
        self.assertEqual(stopped["state"], "cancelled")

        time.sleep(2)
        procs_after, err = server.call("gpu_processes", {}, timeout=60)
        self.assertFalse(err, procs_after)
        print("[gpu_processes after cancel]", json.dumps(procs_after, ensure_ascii=False))
        self.assertEqual(procs_after["jobs"], [])

        # Confirm zero leftover containers for this job
        ps = subprocess.run(
            ["docker", "ps", "-a", "--filter", f"name=gpu-compute-{job}", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(ps.stdout.strip(), "", f"orphan container left behind: {ps.stdout}")


if __name__ == "__main__":
    unittest.main()
