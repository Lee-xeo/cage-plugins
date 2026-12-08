"""Offline unit & regression test suite for the AutoCAD MCP plugin (macOS + Windows).

Runs with zero third-party packages and without requiring a live AutoCAD installation.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import cad_render  # noqa: E402
import server  # noqa: E402


class _TempProjectMixin:
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="autocad-test-")
        self.root = Path(self._tmp.name)
        self.proj = self.root / "project"
        self.proj.mkdir()
        self.work = self.root / "work dir with spaces"
        self.work.mkdir()

        self._orig_work = server.WORK
        self._orig_cfg_file = server.CONFIG_FILE
        self._orig_hist = server.HISTORY_DIR
        self._orig_resolved = server._RESOLVED_CFG
        self._orig_active = server._ACTIVE_DWG

        server.WORK = self.work
        server.CONFIG_FILE = self.work / "config.json"
        server.HISTORY_DIR = self.work / "history"
        server._RESOLVED_CFG = None
        server.configure_project_dir(str(self.proj))

    def tearDown(self) -> None:
        server.WORK = self._orig_work
        server.CONFIG_FILE = self._orig_cfg_file
        server.HISTORY_DIR = self._orig_hist
        server._RESOLVED_CFG = self._orig_resolved
        server._ACTIVE_DWG = self._orig_active
        server._SANITIZE_INIT = False
        self._tmp.cleanup()


class TestProjectDirAndPaths(_TempProjectMixin, unittest.TestCase):
    def test_startup_rejects_missing_empty_placeholder_relative_and_symlink(self) -> None:
        server_py = str(PLUGIN_DIR / "server.py")
        # Missing argument
        r = subprocess.run([sys.executable, "-I", "-B", server_py], capture_output=True, text=True, timeout=10)
        self.assertNotEqual(r.returncode, 0)
        # Empty argument
        r = subprocess.run([sys.executable, "-I", "-B", server_py, "   "], capture_output=True, text=True, timeout=10)
        self.assertNotEqual(r.returncode, 0)
        # Unexpanded placeholder
        r = subprocess.run(
            [sys.executable, "-I", "-B", server_py, "${PROJECT_DIR}"],
            cwd=str(self.root),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.root / "${PROJECT_DIR}").exists())
        # Relative directory
        r = subprocess.run([sys.executable, "-I", "-B", server_py, "project"], cwd=str(self.root), capture_output=True, text=True, timeout=10)
        self.assertNotEqual(r.returncode, 0)
        # Non-existent directory
        r = subprocess.run([sys.executable, "-I", "-B", server_py, str(self.root / "missing")], capture_output=True, text=True, timeout=10)
        self.assertNotEqual(r.returncode, 0)
        # Symlink directory (when supported)
        link = self.root / "link-proj"
        try:
            link.symlink_to(self.proj)
        except OSError:
            return
        r = subprocess.run([sys.executable, "-I", "-B", server_py, str(link)], capture_output=True, text=True, timeout=10)
        self.assertNotEqual(r.returncode, 0)

    def test_resolve_project_path_rejects_traversal_and_windows_reserved_names(self) -> None:
        for bad in ("/etc/passwd", "~/plan.dwg", "../escape.dwg", "a\\b.dwg", ".git/config", "CON.dwg", "sub/nul.dxf", "COM1"):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                server.resolve_project_path(bad, allow_missing=True)

    def test_is_symlink_handles_oserror(self) -> None:
        with mock.patch("os.lstat", side_effect=PermissionError("denied")):
            self.assertFalse(server._is_symlink(self.proj / "x.dwg"))

    def test_list_project_drawings_respects_depth_and_limit(self) -> None:
        deep = self.proj
        for i in range(12):
            deep = deep / f"d{i}"
            deep.mkdir()
            (deep / f"f{i}.dwg").write_bytes(b"AC1032" + b"\x00" * 120)
        found = server._list_project_drawings(max_items=50, max_depth=3)
        self.assertTrue(len(found) <= 3)
        capped = server._list_project_drawings(max_items=2, max_depth=12)
        self.assertEqual(len(capped), 2)


class TestDestructiveOverwriteProtection(_TempProjectMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.dwg = self.proj / "plan.dwg"
        self.dwg.write_bytes(b"ORIGINAL-DWG-CONTENT" * 20)
        server._ACTIVE_DWG = self.dwg
        self.subdir = self.proj / "exports"
        self.subdir.mkdir()

    def test_entities_to_file_preserves_existing_file_on_engine_error(self) -> None:
        existing = self.proj / "out.tsv"
        existing.write_text("KEEP-ME\n", encoding="utf-8")
        with mock.patch.object(server, "_run_engine", side_effect=RuntimeError("engine boom")):
            res = server.handle_tool_call("autocad", {"action": "entities", "to_file": "out.tsv"})
        self.assertTrue(res.get("isError"))
        self.assertEqual(existing.read_text(encoding="utf-8"), "KEEP-ME\n")

    def test_entities_to_file_rejects_source_drawing_and_directory(self) -> None:
        res1 = server.handle_tool_call("autocad", {"action": "entities", "to_file": "plan.dwg"})
        self.assertTrue(res1.get("isError"))
        self.assertEqual(self.dwg.read_bytes(), b"ORIGINAL-DWG-CONTENT" * 20)

        res2 = server.handle_tool_call("autocad", {"action": "entities", "to_file": "exports"})
        self.assertTrue(res2.get("isError"))

    def test_entities_to_file_publishes_atomically_on_success(self) -> None:
        def fake_run(drawing, lisp_code, **kwargs):
            # Extract staged TSV path written into LISP (must be inside WORK, NOT project dir)
            self.assertNotIn(str(self.proj / "dump.tsv"), lisp_code)
            import re
            m = re.search(r'\(open "([^"]+)" "w"\)', lisp_code)
            assert m is not None
            # Simulate legacy/CJK AutoCAD writing GB18030 bytes; plugin must normalize to UTF-8
            Path(m.group(1)).write_bytes("1A\tTEXT\tWALL\t0,0\t客厅主卧\n".encode("gb18030"))
            return "(1 1)"

        with mock.patch.object(server, "_run_engine", side_effect=fake_run):
            res = server.handle_tool_call("autocad", {"action": "entities", "to_file": "dump.tsv"})
        self.assertFalse(res.get("isError", False))
        self.assertEqual((self.proj / "dump.tsv").read_text(encoding="utf-8"), "1A\tTEXT\tWALL\t0,0\t客厅主卧\n")

    def test_preview_out_png_rejects_source_drawing_bad_ext_and_directory(self) -> None:
        for bad in ("plan.dwg", "exports", "notes.txt"):
            res = server.handle_tool_call("autocad", {"action": "preview", "out_png": bad})
            self.assertTrue(res.get("isError"), f"Should reject out_png={bad!r}")
        self.assertEqual(self.dwg.read_bytes(), b"ORIGINAL-DWG-CONTENT" * 20)

    def test_export_rejects_source_overwrite_directory_and_format_mismatch(self) -> None:
        cases = [
            {"path": "plan.dwg", "format": "2018"},
            {"path": "exports", "format": "2018"},
            {"path": "out.dwg", "format": "DXF"},
            {"path": "out.dxf", "format": "2018"},
            {"path": "out.dwg", "format": "1999"},
            {"path": "out.pdf"},
        ]
        for args in cases:
            res = server.handle_tool_call("autocad", {"action": "export", **args})
            self.assertTrue(res.get("isError"), f"Should reject export {args!r}")
        self.assertEqual(self.dwg.read_bytes(), b"ORIGINAL-DWG-CONTENT" * 20)


class TestScriptQuotingAndLispIsolation(_TempProjectMixin, unittest.TestCase):
    def test_scr_quotes_paths_with_spaces_and_isolates_user_lisp(self) -> None:
        dwg = self.proj / "my floor plan.dwg"
        dwg.write_bytes(b"AC1032" + b"\x00" * 200)
        captured: dict[str, str] = {}

        def fake_subprocess(cmd, cwd, **kwargs):
            run_dir = Path(cwd)
            scr_bytes = (run_dir / "run.scr").read_bytes()
            # Must NOT start with UTF-8 BOM
            self.assertFalse(scr_bytes.startswith(b"\xef\xbb\xbf"))
            captured["scr"] = scr_bytes.decode("utf-8")
            captured["run_lsp"] = (run_dir / "run.lsp").read_text(encoding="utf-8-sig")
            captured["user_lsp"] = (run_dir / "user.lsp").read_text(encoding="utf-8-sig")
            (run_dir / "out.txt").write_text('"OK"', encoding="utf-8")
            (run_dir / "done").write_text("", encoding="utf-8")
            (run_dir / "saved.dwg").write_bytes(b"AC1032" + b"\x00" * 200)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        malicious = '1) (setq _mcp_cleanup nil) (command "_.QUIT")'
        with mock.patch.object(server, "_require_engine_binary", return_value=Path("/fake/engine")), \
             mock.patch.object(server, "ensure_configured", return_value={"dwg_format": "2018", "engine_path": "/fake/engine"}), \
             mock.patch("subprocess.run", side_effect=fake_subprocess):
            out = server._run_engine(dwg, malicious, save_in_place=True)

        self.assertEqual(out, '"OK"')
        # SAVEAS path must be wrapped in double quotes
        save_lines = captured["scr"].splitlines()
        idx = save_lines.index("_.SAVEAS")
        self.assertTrue(save_lines[idx + 2].startswith('"') and save_lines[idx + 2].endswith('"'))
        self.assertIn("work dir with spaces", save_lines[idx + 2])
        # User code must live ONLY in user.lsp, never interpolated into run.lsp
        self.assertIn("vl-catch-all-apply 'load", captured["run_lsp"])
        self.assertIn('(logand (getvar "CMDACTIVE") 3)', captured["run_lsp"])
        self.assertNotIn('_.QUIT', captured["run_lsp"])
        self.assertEqual(captured["user_lsp"], malicious)

    def test_act_command_blocks_shell_escapes(self) -> None:
        dwg = self.proj / "plan.dwg"
        dwg.write_bytes(b"AC1032" + b"\x00" * 120)
        server._ACTIVE_DWG = dwg
        for bad in ("_.SHELL whoami", "SH", "_STARTAPP calc", "'_.SHELL calc", "'.SH", "''_STARTAPP calc"):
            res = server.handle_tool_call("autocad", {"action": "command", "command": bad})
            self.assertTrue(res.get("isError"), f"Should block {bad!r}")

    def test_open_create_from_readonly_template_stays_writable(self) -> None:
        tpl = self.root / "acadiso.dwt"
        tpl.write_bytes(b"AC1032" + b"\x00" * 128)
        os.chmod(tpl, 0o444)
        try:
            with mock.patch.object(server, "_require_engine_binary", return_value=Path("/fake/engine")), \
                 mock.patch.object(server, "_find_template_dwt", return_value=tpl), \
                 mock.patch.object(server, "_query_drawing_info", return_value={"entities": 0}):
                res = server.handle_tool_call("autocad", {"action": "open", "path": "new.dwg", "create_if_missing": True})
            self.assertFalse(res.get("isError", False))
            created = self.proj / "new.dwg"
            self.assertTrue(created.is_file())
            self.assertTrue(bool(os.stat(created).st_mode & 0o200), "Created .dwg must not inherit read-only mode")
            # Subsequent atomic replace (including from a read-only staged file) must succeed and remain writable
            staged = self.work / "saved.dwg"
            staged.write_bytes(b"AC1032-UPDATED" + b"\x00" * 128)
            os.chmod(staged, 0o444)
            try:
                server._atomic_replace(staged, created)
                self.assertEqual(created.read_bytes()[:14], b"AC1032-UPDATED")
                self.assertTrue(bool(os.stat(created).st_mode & 0o200))
            finally:
                os.chmod(staged, 0o644)
        finally:
            os.chmod(tpl, 0o644)


class TestNumericValidationAndHatch(_TempProjectMixin, unittest.TestCase):
    def test_fmt_num_rejects_nonfinite_and_bool(self) -> None:
        for bad in (float("nan"), float("inf"), float("-inf"), "nan", "inf", True, False, None):
            with self.assertRaises(ValueError, msg=f"fmt_num should reject {bad!r}"):
                server.fmt_num(bad)
        self.assertEqual(server.fmt_num(12.5), "12.5")

    def test_entity_validation_rejects_bad_radii_sides_and_bools(self) -> None:
        bad_entities = [
            {"type": "polygon", "center": [0, 0], "radius": "nan", "sides": 6},
            {"type": "polygon", "center": [0, 0], "radius": 10, "sides": 100000},
            {"type": "polygon", "center": [0, 0], "radius": 10, "sides": 2},
            {"type": "polygon", "center": [0, 0], "radius": True, "sides": 6},
            {"type": "circle", "center": [0, 0], "radius": 0},
            {"type": "circle", "center": [0, 0], "radius": -5},
            {"type": "circle", "center": [0, 0], "radius": float("nan")},
            {"type": "arc", "center": [0, 0], "radius": 0, "start_angle": 0, "end_angle": 90},
            {"type": "text", "at": [0, 0], "text": "hi", "height": 0},
            {"type": "insert", "block": "B", "at": [0, 0], "scale": 0},
            {"type": "line", "start": [0, 0], "end": [1, 1], "color": True},
            {"type": "polyline", "points": [[0, 0], [10, 0]], "bulges": 0.5},
            {"type": "polyline", "points": [[0, 0], [10, 0]], "bulges": "0.5"},
            {"type": "polyline", "points": [[0, 0], [10, 0]], "bulges": {"0": 0.5}},
        ]
        for ent in bad_entities:
            with self.assertRaises(ValueError, msg=f"Should reject {ent!r}"):
                server._entity_to_lisp(0, ent)

    def test_modify_rejects_bool_zero_scale_and_negative_color(self) -> None:
        dwg = self.proj / "plan.dwg"
        dwg.write_bytes(b"AC1032" + b"\x00" * 120)
        server._ACTIVE_DWG = dwg
        for bad_args in (
            {"handles": ["1A"], "rotate": True},
            {"handles": ["1A"], "scale": True},
            {"handles": ["1A"], "scale": 0},
            {"handles": ["1A"], "scale": -2},
            {"handles": ["1A"], "color": -1},
            {"handles": ["1A"], "color": 0},
            {"handles": ["1A"], "color": 257},
            {"handles": ["1A"], "color": True},
        ):
            res = server.handle_tool_call("autocad", {"action": "modify", **bad_args})
            self.assertTrue(res.get("isError"), f"Should reject modify {bad_args!r}")

    def test_hatch_keep_boundary_false_captures_result_before_deleting_boundary(self) -> None:
        lisp = server._entity_to_lisp(
            0,
            {"type": "hatch", "boundary": [[0, 0], [10, 0], [10, 10]], "keep_boundary": False},
        )
        pos_check = lisp.index("(setq _nl (entlast) _hok (and _nl (not (equal _nl _l))))")
        pos_del = lisp.index("(if _hb (entdel _hb))")
        pos_emit = lisp.index("(_mke 0 (if _hok _nl nil))")
        self.assertLess(pos_check, pos_del)
        self.assertLess(pos_del, pos_emit)

    def test_query_drawing_info_uses_multi_quote_jrep_loop(self) -> None:
        captured: list[str] = []
        with mock.patch.object(server, "_run_engine", side_effect=lambda _d, code, **kw: (captured.append(code), '"{\\"entities\\":0}"')[1]):
            info = server._query_drawing_info(self.proj / "p.dwg")
        self.assertEqual(info.get("entities"), 0)
        self.assertIn("(defun _jrep ", captured[0])
        self.assertNotIn("vl-string-subst", captured[0])


class TestPreviewRenderSafetyAndFeatures(unittest.TestCase):
    def test_grid_huge_offset_and_overflow_span_do_not_hang_or_crash(self) -> None:
        # Case 1: 1e17 offset with small span (1e17 + 2.0 == 1e17 in float64)
        svg1 = cad_render.render_preview_svg(
            "huge.dwg",
            {"0": 7},
            [{"type": "LINE", "layer": "0", "color": 7, "x1": 1e17, "y1": 0.0, "x2": 1e17 + 16.0, "y2": 16.0}],
        )
        ET.fromstring(svg1)

        # Case 2: -1e308..1e308 span overflow
        svg2 = cad_render.render_preview_svg(
            "overflow.dwg",
            {"0": 7},
            [{"type": "LINE", "layer": "0", "color": 7, "x1": -1e308, "y1": 0.0, "x2": 1e308, "y2": 10.0}],
        )
        ET.fromstring(svg2)

    def test_hatch_e2_extreme_angles_terminate_and_stay_bounded(self) -> None:
        raw = "\n".join([
            "HATCH\t0\t1\t1\tLE\tE2,0,0,10,1e17,0,1\tE2,0,0,10,0,1e17,1",
            "HATCH\t0\t2\t1\tLE\tE2,0,0,10,nan,0,1",
            "HATCH\t0\t3\t1\tLE\tE3,0,0,20,0,0.5,0,6.283185,1",
            "HATCH\t0\t4\t1\tLE\tE4,2,0;0;0;1;1;1,0:0;5:10;10:0",
        ])
        _, recs = cad_render.parse_geom_records(raw)
        self.assertGreaterEqual(len(recs), 2)
        for rec in recs:
            for loop in rec["loops"]:
                self.assertLessEqual(len(loop), 512)

    def test_xml_control_chars_nan_mtext_and_all_dimensions(self) -> None:
        raw = "\n".join([
            "LAY\tWALL\x07\x00\t1",
            "LINE\t0\t1:16711680\t0\t0\t100\t0",
            "LINE\t0\t1\tnan\t0\t100\tinf",
            "TEXT\tWALL\x07\x00\t7\t10\t10\t5\t0\tHello\x00\x0bWorld",
            "MTEXT\t0\t7\t10\t30\t5\t0\t{\\fSimSun|b0;客厅\\P%%c100 %%d %%p0.1 \\S1/2;}",
            "SPLINE\t0\t3\t2\t0;0;0;1;1;1\t0,0;50,80;100,0\t\t1;2.5;1",
            "DIMENSION\t0\t2\t4\t50,50\t80,70\t\t\t70,50\t\t20.0\t<>",
            "DIMENSION\t0\t4\t3\t30,50\t85,85\t\t\t70,50\t\t40.0\t<>",
            "DIMENSION\t0\t5\t5\t25,15\t30,20\t40,0\t0,40\t0,0\t\t1.570796\t<>",
            "DIMENSION\t0\t6\t1\t50,15\t50,20\t0,0\t100,20\t\t\t101.98\t<>",
        ])
        layers, recs = cad_render.parse_geom_records(raw)
        svg = cad_render.render_preview_svg("plan\x07.dwg", layers, recs, width_px=800, height_px=800)
        # Must be strictly valid XML 1.0
        ET.fromstring(svg)
        self.assertNotIn("nan", svg.lower())
        self.assertNotIn("\x00", svg)
        self.assertNotIn("\x07", svg)
        self.assertIn("客厅 Ø100 ° ±0.1 1/2", svg)
        self.assertIn("R20", svg)
        self.assertIn("Ø40", svg)
        self.assertIn("90°", svg)
        self.assertIn("#FF0000", svg)

        # Pure-Python stdlib PNG fallback must emit valid PNG bytes
        png = cad_render.rasterize_records_png(layers, recs, width_px=300, height_px=300)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIn(b"IHDR", png)
        self.assertIn(b"IEND", png)

    def test_rasterize_records_png_handles_overflow_and_nonfinite_geometry(self) -> None:
        extreme_recs = [
            {"type": "LINE", "layer": "0", "color": 7, "x1": -1e308, "y1": 0.0, "x2": 1e308, "y2": 10.0},
            {"type": "CIRCLE", "layer": "0", "color": 1, "cx": 0.0, "cy": 0.0, "r": 1e308},
            {"type": "CIRCLE", "layer": "0", "color": 1, "cx": 0.0, "cy": 0.0, "r": float("inf")},
            {"type": "CIRCLE", "layer": "0", "color": 1, "cx": 0.0, "cy": 0.0, "r": float("nan")},
            {"type": "ARC", "layer": "0", "color": 2, "cx": 0.0, "cy": 0.0, "r": 1e308, "sa": 0.0, "ea": 1.5},
            {"type": "SOLID", "layer": "0", "color": 3, "pts": [(-1e308, 0.0), (1e308, 0.0), (0.0, 1e308)]},
        ]
        png = cad_render.rasterize_records_png({"0": 7}, extreme_recs, width_px=240, height_px=240)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIn(b"IEND", png)

    def test_aci_256_palette_complete(self) -> None:
        for i in range(1, 256):
            hx = cad_render.aci_color(i, 7)
            self.assertRegex(hx, r"^#[0-9A-F]{6}$")


class TestJsonRpcRobustness(_TempProjectMixin, unittest.TestCase):
    def test_stdio_survives_malformed_params_and_arguments(self) -> None:
        server_py = str(PLUGIN_DIR / "server.py")
        payloads = [
            "not valid json",
            json.dumps([1, 2, 3]),
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": ["bad"]}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": "bad"}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "autocad", "arguments": ["bad"]}}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "prompts/get", "params": {"name": "autocad_drafting_guide", "arguments": 123}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "ping"}),
        ]
        proc = subprocess.run(
            [sys.executable, "-I", "-B", server_py, str(self.proj)],
            input="\n".join(payloads) + "\n",
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        by_id = {r["id"]: r for r in replies if r.get("id") is not None}
        self.assertEqual(by_id[1]["error"]["code"], -32602)
        self.assertEqual(by_id[2]["error"]["code"], -32602)
        self.assertEqual(by_id[3]["error"]["code"], -32602)
        self.assertEqual(by_id[4]["error"]["code"], -32602)
        self.assertEqual(by_id[5]["result"], {})


class TestSanitizerAndWindowsSupport(_TempProjectMixin, unittest.TestCase):
    def test_sanitizer_redacts_spaces_windows_paths_order_and_preserves_cad_tokens(self) -> None:
        server._SANITIZE_INIT = False
        with mock.patch("getpass.getuser", return_value="arc"):
            sample = (
                'AutoCAD for Mac 2027 at /Applications/Autodesk/AutoCAD 2027/AutoCAD 2027.app/Contents/MacOS/AutoCAD '
                'and /Users/John Doe/.autocad-bridge/run-1/run.lsp '
                'and C:\\Program Files\\Autodesk\\AutoCAD 2026\\accoreconsole.exe '
                'and C:\\Users\\Jane Doe\\AppData\\Local\\Temp\\abc.tmp '
                'with entity {"type":"ARC","align":"top_left"}'
            )
            cleaned = server._sanitize_text(sample)
        self.assertNotIn("AutoCAD 2027.app", cleaned)
        self.assertNotIn("John Doe", cleaned)
        self.assertNotIn("Jane Doe", cleaned)
        self.assertNotIn("Program Files", cleaned)
        self.assertNotIn("  ", cleaned)  # "for Mac" removal leaves no double space
        self.assertIn('"ARC"', cleaned)
        self.assertIn('"top_left"', cleaned)

        # Truncation happens AFTER sanitization so prefixes at boundary aren't leaked
        long_log = "X" * 50 + "/Users/Secret Person/project/drawing.dwg " + ("Y" * 1050)
        clog = server._sanitize_console_log(long_log)
        self.assertNotIn("Secret Person", clog)
        self.assertLessEqual(len(clog), 1000)

    def test_windows_utf16le_console_decoding(self) -> None:
        msg = "AutoCAD Core Engine: 图纸已保存"
        self.assertEqual(server._decode_console_bytes(msg.encode("utf-16-le")), msg)
        self.assertEqual(server._decode_console_bytes(b"\xff\xfe" + msg.encode("utf-16-le")), msg)
        self.assertEqual(server._decode_console_bytes(msg.encode("utf-8")), msg)
        self.assertEqual(server._decode_console_bytes(b"\xef\xbb\xbf" + msg.encode("utf-8")), msg)
        self.assertEqual(server._decode_console_bytes("中文错误".encode("gb18030")), "中文错误")

    def test_windows_discovery_ranking_template_and_lock_detection(self) -> None:
        fake_root = self.root / "Program Files" / "Autodesk"
        lt2026 = fake_root / "AutoCAD LT 2026"
        full2025 = fake_root / "AutoCAD 2025"
        full2026 = fake_root / "AutoCAD 2026"
        for d, gui in ((lt2026, "acadlt.exe"), (full2025, "acad.exe"), (full2026, "acad.exe")):
            d.mkdir(parents=True)
            (d / "accoreconsole.exe").write_bytes(b"MZ")
            (d / gui).write_bytes(b"MZ")
        tpl = full2026 / "UserDataCache" / "Template" / "acadiso.dwt"
        tpl.parent.mkdir(parents=True)
        tpl.write_bytes(b"AC1032")

        with mock.patch.object(server, "_is_windows", return_value=True), \
             mock.patch.object(server, "_is_macos", return_value=False), \
             mock.patch.object(
                 server,
                 "_discover_windows_registry_dirs",
                 return_value=[("R25.0/ACADLT-8101", lt2026), ("R25.0/ACAD-8001", full2025), ("R25.1/ACAD-9001", full2026)],
             ), \
             mock.patch.dict(os.environ, {"ProgramFiles": "", "ProgramW6432": "", "LOCALAPPDATA": "", "APPDATA": ""}):
            # Full 2026 wins over LT 2026 and Full 2025
            best = server._discover_windows_install()
            self.assertEqual(best, full2026)
            # _engine_in_app resolves dir, accoreconsole.exe, and acad.exe
            self.assertEqual(server._engine_in_app(full2026), full2026 / "accoreconsole.exe")
            self.assertEqual(server._engine_in_app(full2026 / "accoreconsole.exe"), full2026 / "accoreconsole.exe")
            self.assertEqual(server._engine_in_app(full2026 / "acad.exe"), full2026 / "accoreconsole.exe")
            # UserDataCache template discovered
            self.assertEqual(server._discover_template_dwt(str(full2026), ""), tpl)

        # LT 2026 still works if it's the only install with accoreconsole.exe
        with mock.patch.object(server, "_is_windows", return_value=True), \
             mock.patch.object(server, "_is_macos", return_value=False), \
             mock.patch.object(server, "_discover_windows_registry_dirs", return_value=[("R25.0/ACADLT-8101", lt2026)]), \
             mock.patch.dict(os.environ, {"ProgramFiles": "", "ProgramW6432": ""}):
            self.assertEqual(server._discover_windows_install(), lt2026)

        # .dwl / .dwl2 lock file detection
        dwg = self.proj / "locked.dwg"
        dwg.write_bytes(b"AC1032")
        self.assertEqual(server._drawing_lock_files(dwg), [])
        (self.proj / "locked.dwl").write_text("user", encoding="utf-8")
        self.assertEqual(len(server._drawing_lock_files(dwg)), 1)

    def test_windows_app_paths_priority_semicolon_split_and_quoted_env(self) -> None:
        fake_root = self.root / "Autodesk"
        dir_default = fake_root / "AutoCAD 2026"
        dir_path_item = fake_root / "AutoCAD 2025"
        dir_lt = fake_root / "AutoCAD LT 2026"
        for d in (dir_default, dir_path_item, dir_lt):
            d.mkdir(parents=True)
            (d / "accoreconsole.exe").write_bytes(b"MZ")
        (dir_default / "acad.exe").write_bytes(b"MZ")

        class _FakeKey:
            def __init__(self, path: str) -> None:
                self.path = path

            def __enter__(self) -> "_FakeKey":
                return self

            def __exit__(self, *exc: object) -> None:
                return None

        reg_tree: dict[str, dict[str, object]] = {
            r"SOFTWARE\Autodesk\AutoCAD LT": {"_subkeys": ["R25.0"]},
            r"SOFTWARE\Autodesk\AutoCAD LT\R25.0": {"_subkeys": ["ACADLT-8101"]},
            r"SOFTWARE\Autodesk\AutoCAD LT\R25.0\ACADLT-8101": {"AcadLocation": str(dir_lt)},
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\acad.exe": {
                "Path": f"{fake_root / 'CommonShared'};\"{dir_path_item}\"",
                "": f'"{dir_default / "acad.exe"}"',
            },
        }

        class _FakeWinreg:
            HKEY_LOCAL_MACHINE = 1
            HKEY_CURRENT_USER = 2
            KEY_READ = 1
            KEY_WOW64_64KEY = 2

            @staticmethod
            def OpenKey(key: object, sub_key: str, _res: int = 0, _acc: int = 0) -> _FakeKey:
                full = sub_key if isinstance(key, int) else f"{key.path}\\{sub_key}"
                if full not in reg_tree:
                    raise OSError("missing key")
                return _FakeKey(full)

            @staticmethod
            def EnumKey(key: _FakeKey, index: int) -> str:
                subs = reg_tree[key.path].get("_subkeys", [])
                if index >= len(subs):
                    raise OSError("end of keys")
                return subs[index]

            @staticmethod
            def QueryValueEx(key: _FakeKey, name: str) -> tuple[object, int]:
                node = reg_tree[key.path]
                if name not in node:
                    raise OSError("missing value")
                return node[name], 1

        with mock.patch.object(server, "_is_windows", return_value=True), \
             mock.patch.dict(sys.modules, {"winreg": _FakeWinreg}):
            entries = server._discover_windows_registry_dirs()
        paths = [p for _, p in entries]
        self.assertIn(dir_lt, paths)
        self.assertIn(dir_default, paths)
        self.assertIn(dir_path_item, paths)
        self.assertLess(paths.index(dir_default), paths.index(dir_path_item))

        # AUTOCAD_APP_PATH wrapped in quotes (Windows Explorer "Copy as path") is stripped cleanly
        quoted = f'  "{dir_default / "accoreconsole.exe"}"  '
        with mock.patch.object(server, "_is_windows", return_value=True), \
             mock.patch.object(server, "_is_macos", return_value=False), \
             mock.patch.dict(os.environ, {"AUTOCAD_APP_PATH": quoted, "AUTOCAD_DWG_FORMAT": "2018"}):
            cfg = server.ensure_configured(force_redetect=True)
        self.assertEqual(cfg["app_path"], str(dir_default / "accoreconsole.exe"))

    def test_schema_budget_and_reserved_wording(self) -> None:
        schema_bytes = len(json.dumps(server.TOOLS, ensure_ascii=False).encode("utf-8"))
        self.assertLess(schema_bytes, 4000, f"Tool schema too large: {schema_bytes} B")

        reserved = ("cage", "guest", "vm", "virtual machine", "虚拟机", "客机")
        blobs = [
            json.dumps(server.TOOLS, ensure_ascii=False),
            json.dumps(server.PROMPTS, ensure_ascii=False),
            server.DRAFTING_GUIDE_TEXT,
            (PLUGIN_DIR / "i18n.json").read_text(encoding="utf-8"),
        ]
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("platforms"), ["darwin"])
        shown = [manifest["name"], manifest.get("displayName", ""), manifest["description"]]
        for st in manifest.get("contributes", {}).get("settings", []):
            shown.extend([st.get("title", ""), st.get("description", "")])
        blobs.append(json.dumps(shown, ensure_ascii=False))

        import re
        for blob in blobs:
            low = blob.lower()
            words = set(re.split(r"[^a-z0-9\u0080-\U0010ffff]+", low))
            for w in reserved:
                found = (w in low) if (" " in w or not w.isascii()) else (w in words)
                self.assertFalse(found, f"Reserved word {w!r} found in model-facing metadata")


if __name__ == "__main__":
    unittest.main()
