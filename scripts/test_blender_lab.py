"""Test the stdio server against one temporary loopback port. Never run received code."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import unittest


PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "blender-lab"
SCENE = "blender_lab_scene_summary"
PYTHON = "blender_lab_execute_python"
SOURCE = "import bpy\nresult = {'名称': '立方体', 'sum': 2 + 3}\n"


def message(method, **params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def call(name, **args):
    return message("tools/call", name=name, arguments=args)


class BlenderLabTest(unittest.TestCase):
    @contextmanager
    def session(self, listen=True):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            port = server.getsockname()[1]
            self.assertNotEqual(port, 9876)
            if listen:
                server.listen()
                server.settimeout(3)
            env = {**os.environ, "BLENDER_LAB_PORT": str(port)}
            with subprocess.Popen([sys.executable, "-I", "-S", "server.py"], cwd=PLUGIN, env=env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    yield server, proc
                finally:
                    if proc.poll() is None:
                        proc.kill()
            self.assertEqual(proc.returncode, 0)
            if listen:
                self.assertFalse(select.select([server], [], [], 0)[0], "unexpected connection or retry")

    def exchange(self, requests, response=None, listen=True):
        # A ping can overtake a pending tools/call. Correlate replies by ID.
        with self.session(listen) as (server, proc):
            ids = []
            for index, request in enumerate(requests):
                if "id" in request:
                    request = dict(request, id=index)
                    ids.append(index)
                proc.stdin.write(json.dumps(request, ensure_ascii=False).encode() + b"\n")
            proc.stdin.flush()
            sent = None
            if response is not None:
                conn, _ = server.accept()
                with conn:
                    sent = self.read_frame(conn)
                    for part in response:
                        conn.sendall(part)
            out, err = proc.communicate(timeout=4)
            self.assertFalse(err)
        replies = [json.loads(line) for line in out.splitlines()]
        self.assertCountEqual([r["id"] for r in replies], ids)
        by_id = {r["id"]: r["result"] for r in replies}
        return sent, [by_id[i] for i in ids]

    def read_frame(self, conn):
        conn.settimeout(3)
        frame = bytearray()
        while b"\0" not in frame:
            chunk = conn.recv(4096)
            self.assertTrue(chunk)
            frame.extend(chunk)
        return json.loads(frame[:-1].decode("utf-8"))

    def test_cancelled_overlap_is_never_dispatched(self):
        with ThreadPoolExecutor(1) as reader, self.session() as (server, proc):
            def send(request):
                proc.stdin.write(json.dumps(request).encode() + b"\n")
                proc.stdin.flush()

            def receive(request_id):
                line = reader.submit(proc.stdout.readline).result(timeout=3)
                reply = json.loads(line)
                self.assertEqual(reply["id"], request_id)
                return reply["result"]

            send(call(SCENE))
            first, _ = server.accept()
            with first:
                self.read_frame(first)
                send(dict(call(PYTHON, code=SOURCE), id=2))
                send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}})
                send(dict(message("ping"), id=3))
                busy = receive(2)
                self.assertTrue(busy["isError"])
                self.assertIn("not sent", busy["content"][0]["text"])
                self.assertEqual(receive(3), {})
                first.sendall(b'{"status":"ok","result":{"objects":[]}}\0')
            self.assertFalse(receive(1).get("isError"))
            self.assertFalse(select.select([server], [], [], 0)[0])
            send(dict(call(PYTHON, code=SOURCE), id=4))
            second, _ = server.accept()
            with second:
                self.assertEqual(self.read_frame(second)["code"], SOURCE)
                second.sendall(b'{"status":"ok","result":{"sum":5}}\0')
            self.assertEqual(json.loads(receive(4)["content"][0]["text"])["result"]["sum"], 5)
            self.assertEqual(proc.communicate(timeout=3), (b"", b""))

    def test_discovery_notifications_and_invalid_calls_do_not_connect(self):
        notification = call(PYTHON, code=SOURCE)
        del notification["id"]
        _, replies = self.exchange([
            message("initialize", protocolVersion="2025-06-18"), message("tools/list"),
            notification, message("ping"),
        ])
        self.assertEqual(replies[0]["capabilities"], {"tools": {}})
        self.assertEqual({tool["name"] for tool in replies[1]["tools"]}, {SCENE, PYTHON})
        self.assertEqual(replies[2], {})
        for invalid in [
            call("unknown"), call(SCENE, code=SOURCE), call(PYTHON, code=SOURCE, port=1234),
            call(PYTHON, code=" "), call(PYTHON, code=7), call(PYTHON, code="字" * 1400),
        ]:
            with self.subTest(name=invalid["params"]["name"]):
                _, replies = self.exchange([invalid])
                self.assertTrue(replies[0]["isError"])

    def test_scene(self):
        summary = {"scene": "场景", "frame": 1, "object_count": 0, "objects": [], "truncated": False}
        payload = json.dumps({"status": "ok", "result": summary}, ensure_ascii=False).encode()
        sent, replies = self.exchange([call(SCENE)], [payload[:2], payload[2:], b"\0"])
        self.assertEqual(sent["type"], "execute")
        self.assertTrue(sent["strict_json"])
        self.assertIn("bpy.context.scene", sent["code"])
        self.assertEqual(json.loads(replies[0]["content"][0]["text"]), {"result": summary})

    def test_exact_source_and_output(self):
        output = {"result": {"名称": "立方体", "sum": 5}, "stdout": "你好\n", "stderr": "note\n"}
        payload = json.dumps({"status": "ok", **output}, ensure_ascii=False).encode()
        sent, replies = self.exchange([call(PYTHON, code=SOURCE)], [payload + b"\0"])
        self.assertEqual(sent, {"type": "execute", "code": SOURCE, "strict_json": True})
        self.assertEqual(json.loads(replies[0]["content"][0]["text"]), output)

    def test_offline(self):
        _, replies = self.exchange([call(SCENE)], listen=False)
        self.assertTrue(replies[0]["isError"])
        self.assertIn("Cannot connect", replies[0]["content"][0]["text"])

    def test_extension_error(self):
        _, replies = self.exchange([call(PYTHON, code=SOURCE)], [b'{"status":"error","message":"problem"}\0'])
        self.assertTrue(replies[0]["isError"])
        self.assertIn("problem", replies[0]["content"][0]["text"])

    def test_lost_or_wrong_reply_keeps_session_and_never_resends(self):
        for label, frame in [
            ("disconnect", b""), ("community", b'{"status":"success","result":{}}'),
            ("no delimiter", b'{"status":"ok","result":{}}'), ("bad encoding", b"\xff\0"),
            ("bad result", b'{"status":"ok","result":[]}\0'), ("oversize", b"x" * 262145),
        ]:
            with self.subTest(label=label):
                _, replies = self.exchange([call(PYTHON, code=SOURCE), message("ping")], [frame])
                self.assertTrue(replies[0]["isError"])
                self.assertIn("outcome unknown", replies[0]["content"][0]["text"])
                self.assertEqual(replies[1], {})


if __name__ == "__main__":
    unittest.main()
