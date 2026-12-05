"""gpu-compute regressions. Run with: python3 -m unittest discover -s tests -v

The tests need no GPU: jobs are ordinary Python programs, and on macOS and
Linux a stand-in nvidia-smi checks how its output is read.
"""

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


def alive(pid):
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie has exited; only its parent has not collected it yet.
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


class Server:
    """The server running as Cage starts it, spoken to over stdio."""

    def __init__(self, project, env=None):
        self.cache = tempfile.TemporaryDirectory()
        full_env = dict(os.environ, XDG_CACHE_HOME=self.cache.name, LOCALAPPDATA=self.cache.name)
        full_env.pop("GPU_COMPUTE_PYTHON", None)
        full_env.update(env or {})
        self.proc = subprocess.Popen([sys.executable, "-I", "-B", str(SERVER), str(project)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     env=full_env, text=True, encoding="utf-8")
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
            self.proc.wait(timeout=15)
        self.proc.stdout.close()
        self.proc.stderr.close()
        self.cache.cleanup()


class GpuComputeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "project"
        (self.project / "src").mkdir(parents=True)
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.close()
        self.tmp.cleanup()

    def start(self, env=None):
        server = Server(self.project, env)
        self.servers.append(server)
        return server

    def script(self, name, body):
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        return path

    # ------------------------------------------------------------ listing

    def test_tools_match_tools_json_and_avoid_reserved_words(self):
        server = self.start()
        listed = server.request("tools/list", {})["result"]["tools"]
        self.assertEqual(listed, json.loads((PLUGIN / "tools.json").read_text(encoding="utf-8")))
        self.assertEqual([t["name"] for t in listed], ["gpu_info", "gpu_processes", "gpu_run", "gpu_job"])
        for tool in listed:
            words = set(re.split(r"[^a-z0-9\u0080-\U0010ffff]+", json.dumps(tool, ensure_ascii=False).lower()))
            for word in RESERVED:
                self.assertNotIn(word, words, tool["name"])
        self.assertEqual(server.request("ping", {})["result"], {})
        self.assertIn("error", server.request("tools/call", {"name": "nope", "arguments": {}}))

    # ------------------------------------------------------------ runs

    def test_run_finishes_within_wait_and_returns_clean_log(self):
        self.script("src/train.py", """
            import os, sys, time
            for i in range(3):
                print(f"\\rstep {i}", end="")
                time.sleep(0.05)
            print()
            print("\\x1b[32mloss=0.25\\x1b[0m")
            print("warning on stderr", file=sys.stderr)
            print("cwd", os.path.basename(os.getcwd()))
            print("devices", os.environ.get("CUDA_VISIBLE_DEVICES"), os.environ.get("RUN_TAG"))
            print("unbuffered", os.environ.get("PYTHONUNBUFFERED"))
        """)
        server = self.start()
        out, err = server.call("gpu_run", {"runner": "python", "args": ["train.py"], "cwd": "src",
                                           "cuda_visible_devices": "0,1", "env": {"RUN_TAG": "a1"}})
        self.assertFalse(err, out)
        self.assertEqual(out["state"], "succeeded")
        self.assertEqual(out["exit_code"], 0)
        self.assertEqual(out["cwd"], "src")
        text = out["log"]["text"]
        self.assertIn("step 2\n", text)
        self.assertNotIn("step 0", text)
        self.assertIn("loss=0.25", text)
        self.assertNotIn("\x1b", text)
        self.assertIn("warning on stderr", text)
        self.assertIn("cwd src", text)
        self.assertIn("devices 0,1 a1", text)
        self.assertIn("unbuffered 1", text)

    def test_failure_reports_exit_code(self):
        self.script("bad.py", "raise SystemExit('boom')\n")
        server = self.start()
        out, _ = server.call("gpu_run", {"runner": "python", "args": ["bad.py"]})
        self.assertEqual(out["state"], "failed")
        self.assertEqual(out["exit_code"], 1)
        self.assertIn("boom", out["log"]["text"])

    def test_pytest_runner_uses_module(self):
        self.script("tests_here/test_x.py", "def test_ok():\n    assert 1 + 1 == 2\n")
        server = self.start()
        out, _ = server.call("gpu_run", {"runner": "pytest", "args": ["tests_here", "-q"]})
        self.assertEqual(out["command"][1:3], ["-m", "pytest"])
        if "No module named pytest" in out["log"]["text"]:
            self.skipTest("pytest is not installed")
        self.assertEqual(out["state"], "succeeded", out["log"]["text"])
        self.assertIn("1 passed", out["log"]["text"])

    def test_background_job_can_be_followed_and_paged(self):
        self.script("long.py", """
            import time
            for i in range(30):
                print("line", i, "x" * 40)
                time.sleep(0.05)
        """)
        server = self.start()
        out, _ = server.call("gpu_run", {"runner": "python", "args": ["long.py"], "wait_seconds": 0})
        self.assertEqual(out["state"], "running")
        self.assertIn("gpu_job", out["next_step"])
        job = out["job_id"]
        done, _ = server.call("gpu_job", {"job_id": job, "wait_seconds": 30})
        self.assertEqual(done["state"], "succeeded")
        # Read the whole log page by page from the start.
        offset, pages = 0, []
        while True:
            page, _ = server.call("gpu_job", {"job_id": job, "log_offset": offset, "tail_bytes": 500,
                                              "wait_seconds": 0})
            pages.append(page["log"]["text"])
            offset = page["log"]["next_offset"]
            if "later_bytes" not in page["log"]:
                break
        joined = "".join(pages)
        self.assertEqual(joined.count("\nline ") + joined.startswith("line "), 30)
        listing, _ = server.call("gpu_job", {})
        self.assertEqual(listing["jobs"][0]["job_id"], job)

    def test_tail_skips_partial_first_line(self):
        self.script("many.py", "for i in range(2000):\n    print('row', i)\n")
        server = self.start()
        out, _ = server.call("gpu_run", {"runner": "python", "args": ["many.py"], "tail_bytes": 500})
        text = out["log"]["text"]
        self.assertTrue(text.startswith("row "), text[:40])
        self.assertTrue(text.rstrip().endswith("row 1999"))
        self.assertGreater(out["log"]["earlier_bytes"], 0)

    def test_cancel_stops_the_job_and_its_children(self):
        self.script("spawn.py", """
            import subprocess, sys, time
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
            print("child", child.pid, flush=True)
            time.sleep(120)
        """)
        server = self.start()
        out, _ = server.call("gpu_run", {"runner": "python", "args": ["spawn.py"], "wait_seconds": 0})
        job = out["job_id"]
        child = None
        for _ in range(50):
            status, _ = server.call("gpu_job", {"job_id": job, "wait_seconds": 0})
            found = re.search(r"child (\d+)", status["log"]["text"])
            if found:
                child = int(found.group(1))
                break
            time.sleep(0.1)
        self.assertIsNotNone(child, "the job did not start its child")
        stopped, _ = server.call("gpu_job", {"job_id": job, "action": "cancel"})
        self.assertEqual(stopped["state"], "cancelled")
        for _ in range(50):
            if not alive(child):
                break
            time.sleep(0.1)
        self.assertFalse(alive(child), "the child process outlived the cancelled job")

    def test_timeout_stops_the_job(self):
        self.script("slow.py", "import time\nprint('start', flush=True)\ntime.sleep(60)\n")
        server = self.start()
        out, _ = server.call("gpu_run", {"runner": "python", "args": ["slow.py"], "timeout_seconds": 1,
                                         "wait_seconds": 30})
        self.assertEqual(out["state"], "timed_out")
        self.assertIn("timeout_seconds", out["next_step"])

    def test_long_wait_does_not_block_other_calls(self):
        self.script("slow.py", "import time\ntime.sleep(20)\n")
        server = self.start()
        out, _ = server.call("gpu_run", {"runner": "python", "args": ["slow.py"], "wait_seconds": 0})
        waiting = server.send("tools/call", {"name": "gpu_job", "arguments": {"job_id": out["job_id"],
                                                                             "wait_seconds": 60}})
        started = time.monotonic()
        listing, _ = server.call("gpu_job", {}, timeout=10)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(listing["jobs"][0]["state"], "running")
        # A cancelled request stops waiting and gets no answer.
        server.notify("notifications/cancelled", {"requestId": waiting})
        server.call("gpu_job", {"job_id": out["job_id"], "action": "cancel"})
        with self.assertRaises(queue.Empty):
            server.wait(waiting, timeout=2)

    def test_closing_the_connection_stops_running_jobs(self):
        self.script("slow.py", "import os, time\nprint(os.getpid(), flush=True)\ntime.sleep(120)\n")
        server = self.start()
        out, _ = server.call("gpu_run", {"runner": "python", "args": ["slow.py"], "wait_seconds": 0})
        pid = None
        for _ in range(50):
            status, _ = server.call("gpu_job", {"job_id": out["job_id"], "wait_seconds": 0})
            if status["log"]["text"].strip():
                pid = int(status["log"]["text"].split()[0])
                break
            time.sleep(0.1)
        self.assertIsNotNone(pid)
        server.proc.stdin.close()
        server.proc.wait(timeout=10)
        for _ in range(50):
            if not alive(pid):
                break
            time.sleep(0.1)
        self.assertFalse(alive(pid), "the job outlived the server")

    def test_concurrent_job_limit(self):
        self.script("slow.py", "import time\ntime.sleep(30)\n")
        server = self.start()
        jobs = []
        for _ in range(4):
            out, err = server.call("gpu_run", {"runner": "python", "args": ["slow.py"], "wait_seconds": 0})
            self.assertFalse(err, out)
            jobs.append(out["job_id"])
        text, err = server.call("gpu_run", {"runner": "python", "args": ["slow.py"], "wait_seconds": 0})
        self.assertTrue(err)
        self.assertIn("already running", text)
        for job in jobs:
            server.call("gpu_job", {"job_id": job, "action": "cancel"})

    # ------------------------------------------------------------ paths

    def test_paths_stay_inside_the_project(self):
        self.script("ok.py", "print('ok')\n")
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        os.symlink(outside, self.project / "escape", target_is_directory=True) if hasattr(os, "symlink") else None
        server = self.start()
        cases = [
            {"cwd": "../outside"},
            {"cwd": str(outside)},
            {"cwd": "missing"},
            {"log_file": "../x.log"},
            {"log_file": "ok.py"},
            {"log_file": "runs/../../x.log"},
        ]
        if (self.project / "escape").is_symlink():
            cases += [{"cwd": "escape"}, {"log_file": "escape/x.log"}]
        for extra in cases:
            text, err = server.call("gpu_run", dict({"runner": "python", "args": ["ok.py"]}, **extra))
            self.assertTrue(err, extra)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual((self.project / "ok.py").read_text(), "print('ok')\n")

    def test_log_file_in_project(self):
        self.script("ok.py", "print('hello log')\n")
        server = self.start()
        out, err = server.call("gpu_run", {"runner": "python", "args": ["ok.py"], "log_file": "runs/a/run.log"})
        self.assertFalse(err, out)
        self.assertEqual(out["log_file"], "runs/a/run.log")
        self.assertIn("hello log", (self.project / "runs" / "a" / "run.log").read_text())

    def test_argument_checks(self):
        server = self.start()
        bad = [
            {"runner": "bash", "args": ["-c", "true"]},
            {"runner": "python", "args": []},
            {"runner": "python", "args": ["a\x00b"]},
            {"runner": "python", "args": ["x.py"], "cuda_visible_devices": "0; rm"},
            {"runner": "python", "args": ["x.py"], "env": {"LD_PRELOAD": "x"}},
            {"runner": "python", "args": ["x.py"], "env": {"A": "b\nc"}},
            {"runner": "python", "args": ["x.py"], "timeout_seconds": 0},
            {"runner": "python", "args": ["x.py"], "wait_seconds": 5000},
            {"runner": "python", "args": ["x.py"], "python_path": "../python"},
            {"runner": "python", "args": ["x.py"], "python_path": "no-such-python-here"},
        ]
        for arguments in bad:
            _, err = server.call("gpu_run", arguments)
            self.assertTrue(err, arguments)
        for arguments in ({"job_id": "nope"}, {"job_id": "20990101-000000-abcd"}, {"action": "cancel"}):
            _, err = server.call("gpu_job", arguments)
            self.assertTrue(err, arguments)

    def test_python_setting_and_project_relative_interpreter(self):
        self.script("which.py", "import sys\nprint(sys.executable)\n")
        venv_bin = self.project / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        if os.name == "nt":
            self.skipTest("the stand-in interpreter is a POSIX link")
        os.symlink(sys.executable, venv_bin / "python")
        server = self.start(env={"GPU_COMPUTE_PYTHON": ".venv/bin/python"})
        out, err = server.call("gpu_run", {"runner": "python", "args": ["which.py"]})
        self.assertFalse(err, out)
        self.assertEqual(out["python"], str(self.project / ".venv" / "bin" / "python"))
        out, _ = server.call("gpu_run", {"runner": "python", "args": ["which.py"], "python_path": sys.executable})
        self.assertEqual(out["python"], sys.executable)

    # ------------------------------------------------------------ inspection

    @unittest.skipIf(os.name == "nt", "the stand-in nvidia-smi is a shell script")
    def test_gpu_info_and_processes_read_nvidia_smi(self):
        fake = Path(self.tmp.name) / "bin"
        fake.mkdir()
        smi = fake / "nvidia-smi"
        smi.write_text(textwrap.dedent("""\
            #!/bin/sh
            case "$1" in
              --query-gpu=*) echo "0, NVIDIA GeForce RTX 4090, GPU-abc, 560.35, 24564, 1024, 23540, 7, 41" ;;
              --query-compute-apps=*) echo "4242, python, GPU-abc, 900" ;;
            esac
        """))
        smi.chmod(0o755)
        server = self.start(env={"PATH": f"{fake}{os.pathsep}{os.environ.get('PATH', '')}"})
        info, err = server.call("gpu_info", {})
        self.assertFalse(err, info)
        self.assertEqual(info["nvidia"][0]["name"], "NVIDIA GeForce RTX 4090")
        self.assertEqual(info["nvidia"][0]["memory_free_mib"], "23540")
        self.assertEqual(info["python"]["python"], sys.executable)
        self.assertIn("torch_version" if "torch_error" not in info["python"] else "torch_error", info["python"])
        procs, _ = server.call("gpu_processes", {})
        self.assertEqual(procs["processes"][0]["pid"], "4242")

    def test_gpu_info_without_gpu_tools(self):
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        server = self.start(env={"PATH": str(empty)})
        info, err = server.call("gpu_info", {})
        self.assertFalse(err, info)
        if sys.platform != "darwin":
            self.assertIn("gpu_tools", info)
        procs, _ = server.call("gpu_processes", {})
        self.assertEqual(procs["backend"], "none")


if __name__ == "__main__":
    unittest.main()
