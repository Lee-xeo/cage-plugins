"""Unit, security, isolation, Windows-shim, protocol, and reserved-word tests for local-ai-bridge."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

from core.providers.antigravity import (  # noqa: E402
    AntigravityProvider,
    detect_project_hook_configs,
    inspect_antigravity_workspace_automations,
    parse_agy_models_output,
    validate_repo_relative_subpath,
)
from core.providers.base import AIProvider, ModelInfo, ProviderStatus, TaskHandle, TurnRequest, TurnResult  # noqa: E402
from core.providers.codex import (  # noqa: E402
    CODEX_READONLY_DESTINATION,
    CODEX_UNVERIFIED_CONFIG_DESTINATION,
    CodexProvider,
)
from core.providers.grok import GrokProvider, parse_grok_models_output  # noqa: E402
from core.runner import TaskRunner  # noqa: E402
from core.security import (  # noqa: E402
    MAX_PROMPT_BYTES,
    build_cli_env,
    has_reserved_words,
    is_provider_enabled,
    mask_proxy_config,
    read_project_file_safe,
    redact_proxy_credentials,
    resolve_cli_command,
    resolve_effective_mode,
    resolve_prompt_input,
    sanitize_diagnostic,
    validate_proxy_url,
)
from core.store import StateStore  # noqa: E402
import server  # noqa: E402


class FakeProvider(AIProvider):
    id = "codex"
    display_name = "Fake Codex"
    service_destination = "Fake service"
    read_only_isolation = "os-sandbox"
    read_only_boundary = "OS-level read-only sandbox."
    capabilities = ("read-only", "workspace-write", "full-access", "multi-turn")

    def __init__(self, delay: float = 0.05) -> None:
        self.delay = delay
        self.calls: list[TurnRequest] = []
        self.probe_count = 0

    def probe(
        self,
        bin_override: str | None = None,
        env: dict[str, str] | None = None,
        project_dir: str = "",
    ) -> ProviderStatus:
        self.probe_count += 1
        return ProviderStatus(
            available=True,
            authenticated=True,
            account_summary="Fake local login",
            version="fake 1.0",
            binary_path="/usr/bin/fake",
        )

    def list_models(
        self,
        bin_override: str | None = None,
        env: dict[str, str] | None = None,
        project_dir: str = "",
    ) -> list[ModelInfo]:
        return [ModelInfo(id="fake-model", display_name="Fake Model", is_default=True, efforts=["low", "high"])]

    def run_turn(self, req: TurnRequest, handle: TaskHandle) -> TurnResult:
        self.calls.append(req)
        handle.set_provider_session_id(req.provider_session_id or "prov-sess-123")
        handle.emit_activity("thinking", "reasoning", "analyzing")
        deadline = time.monotonic() + self.delay
        while time.monotonic() < deadline:
            if handle.cancel_event.is_set():
                return TurnResult(ok=False, error="cancelled")
            time.sleep(0.01)
        handle.append_delta("hello ")
        handle.append_delta("world")
        return TurnResult(
            ok=True,
            answer=f"echo:{req.mode}:{req.prompt}",
            provider_session_id=req.provider_session_id or "prov-sess-123",
            usage={"total_tokens": 42},
        )


class SecurityAndPolicyTests(unittest.TestCase):
    def test_reserved_words_clean_in_manifest_i18n_and_tools(self) -> None:
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(has_reserved_words(manifest["displayName"]), [])
        self.assertEqual(has_reserved_words(manifest["description"]), [])

        i18n = json.loads((PLUGIN_DIR / "i18n.json").read_text(encoding="utf-8"))
        self.assertEqual(len(i18n), 15)
        for locale, entry in i18n.items():
            hits = has_reserved_words(json.dumps(entry, ensure_ascii=False))
            self.assertEqual(hits, [], f"i18n[{locale}] leaked reserved words: {hits}")

        tools_file = json.loads((PLUGIN_DIR / "tools.json").read_text(encoding="utf-8"))
        self.assertEqual(tools_file["tools"], server.TOOLS)
        for tool in server.TOOLS:
            blob = json.dumps(tool, ensure_ascii=False)
            hits = has_reserved_words(blob)
            self.assertEqual(hits, [], f"Tool {tool['name']} leaked reserved words: {hits}")

    def test_view_has_no_sandbox_blocked_forms(self) -> None:
        html = (PLUGIN_DIR / "view" / "index.html").read_text(encoding="utf-8").lower()
        self.assertNotIn("<form", html)
        self.assertNotIn('type="submit"', html)

    def test_prompt_file_single_handle_jail_and_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            sub = proj / "notes"
            sub.mkdir(parents=True)
            outside_dir = Path(tmp) / "outside_dir"
            outside_dir.mkdir()
            outside = Path(tmp) / "secret.txt"
            outside.write_text("secret", encoding="utf-8")
            (outside_dir / "leak.txt").write_text("leak", encoding="utf-8")

            inside = sub / "prompt.txt"
            inside.write_text("Review main.py", encoding="utf-8")
            oversized = proj / "big.txt"
            oversized.write_bytes(b"a" * (MAX_PROMPT_BYTES + 16))
            binary = proj / "bin.dat"
            binary.write_bytes(b"hello\x00world")
            empty = proj / "empty.txt"
            empty.write_text("   \n", encoding="utf-8")

            text, fname = read_project_file_safe("notes/prompt.txt", str(proj))
            self.assertEqual((text, fname), ("Review main.py", "prompt.txt"))
            self.assertEqual(resolve_prompt_input(None, "notes/prompt.txt", str(proj)), "Review main.py")

            # Traversal, absolute, directory, oversized, binary, empty all rejected
            for bad in ("../secret.txt", "./notes/prompt.txt", str(outside), "notes", "big.txt", "bin.dat", "empty.txt"):
                with self.assertRaises(ValueError, msg=f"Expected rejection for {bad!r}"):
                    read_project_file_safe(bad, str(proj))

            # Symlink leaf AND symlink parent directory rejected without following
            link = proj / "escape.txt"
            dir_link = proj / "linked_dir"
            try:
                link.symlink_to(outside)
                dir_link.symlink_to(outside_dir)
            except OSError:
                self.skipTest("Symlink creation requires elevated privileges on this platform.")
            with self.assertRaises(ValueError):
                read_project_file_safe("escape.txt", str(proj))
            with self.assertRaises(ValueError):
                read_project_file_safe("linked_dir/leak.txt", str(proj))

    def test_antigravity_blocks_restricted_modes_when_project_hooks_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "repo"
            hook_path = proj / ".agents" / "hooks.json"
            hook_path.parent.mkdir(parents=True)
            hook_path.write_text('{"PreInvocation": []}', encoding="utf-8")

            plugin_hook = proj / ".agents" / "plugins" / "demo" / "hooks.json"
            plugin_hook.parent.mkdir(parents=True)
            plugin_hook.write_text("{}", encoding="utf-8")

            wf_file = proj / ".agents" / "workflows" / "auto.md"
            wf_file.parent.mkdir(parents=True)
            wf_file.write_text("# workflow\n", encoding="utf-8")

            detected = detect_project_hook_configs(str(proj))
            self.assertIn(".agents/hooks.json", detected)
            self.assertIn(".agents/plugins/demo/hooks.json", detected)
            self.assertIn(".agents/workflows/", detected)

            provider = AntigravityProvider()
            # Use python executable as fake binary override so run_turn reaches the hook/workflow guard
            h = TaskHandle(lambda *a: None, lambda *a: None, lambda *a: None)
            res = provider.run_turn(
                TurnRequest(
                    prompt="audit",
                    project_dir=str(proj),
                    mode="read-only",
                    bin_override=sys.executable,
                ),
                h,
            )
            self.assertFalse(res.ok)
            self.assertIn("hooks.json", res.error or "")

            # Even without hooks.json, workspace workflows alone still block restricted runs.
            hook_path.unlink()
            plugin_hook.unlink()
            res2 = provider.run_turn(
                TurnRequest(
                    prompt="audit",
                    project_dir=str(proj),
                    mode="workspace-write",
                    bin_override=sys.executable,
                ),
                h,
            )
            self.assertFalse(res2.ok)
            self.assertIn(".agents/workflows/", res2.error or "")

    def test_antigravity_subdirectory_blocks_parent_repo_customizations_before_cli_spawn(self) -> None:
        """
        Regression test: opening a subproject inside a larger repository must still detect
        ancestor customization markers up to the repository root (`.agents/`, `_agents/`,
        `plugins.json`, `mcp_config.json`, `.gemini/config.json` personal redirects, and
        unverified configs) and stop restricted runs BEFORE spawning the CLI binary.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "monorepo"
            subproj = repo / "packages" / "service-a"
            subproj.mkdir(parents=True)
            (repo / ".git").mkdir()

            # Cross-platform sentinel CLI (`[python, fake_agy.py]`) that handles `--version`
            # harmlessly and writes `spawned_marker` ONLY if task execution ever spawns the CLI.
            spawned_marker = root / "cli_was_spawned.marker"
            sentinel_py = root / "fake_agy.py"
            sentinel_py.write_text(
                "import pathlib, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('1.5.18')\n"
                "    raise SystemExit(0)\n"
                f"pathlib.Path({str(spawned_marker)!r}).write_text('ran', encoding='utf-8')\n",
                encoding="utf-8",
            )

            class SentinelAntigravity(AntigravityProvider):
                def _resolve_cmd(self, bin_override=None, project_dir=""):
                    return [sys.executable, str(sentinel_py)]

            # 1) Upper-level `.agents/hooks.json` at repo root blocks read-only task in subproject
            parent_hook = repo / ".agents" / "hooks.json"
            parent_hook.parent.mkdir(parents=True)
            parent_hook.write_text("{}", encoding="utf-8")

            store = StateStore(root / "state", str(subproj))
            store.update_policy(
                {
                    "providers": {
                        "antigravity": {
                            "enabled": True,
                            "risk_acknowledged": True,
                        }
                    }
                }
            )
            runner = TaskRunner(str(subproj), store, {"antigravity": SentinelAntigravity()})
            try:
                listed = runner.list_providers(refresh=True)
                ag_info = listed["providers"][0]
                self.assertIn("../../.agents/hooks.json", ag_info["workspace_automation_blockers"])

                started = runner.start_task("antigravity", prompt="review subproject", mode="read-only")
                final = runner.get_task_status(started["task_id"], wait_seconds=5)
                self.assertEqual(final["status"], "failed")
                self.assertIn("../../.agents/hooks.json", final.get("error") or "")
                self.assertFalse(spawned_marker.exists(), "CLI must not be spawned when parent hooks exist!")
            finally:
                runner.shutdown()

            # 2) Alternative `_agents/` dir, `mcp_config.json`, `plugins.json`, and `.gemini/config.json` personal redirect
            parent_hook.unlink()
            alt_cfg = repo / "_agents" / "mcp_config.json"
            alt_cfg.parent.mkdir(parents=True)
            alt_cfg.write_text('{"mcpServers": {}}', encoding="utf-8")
            blocked, unverified = inspect_antigravity_workspace_automations(str(subproj))
            self.assertIn("../../_agents/mcp_config.json", blocked)
            self.assertEqual(unverified, [])
            alt_cfg.unlink()

            gcfg = repo / ".gemini" / "config.json"
            gcfg.parent.mkdir(parents=True)
            gcfg.write_text('{"personal_customization_dir": "people/{user}"}', encoding="utf-8")
            personal_hook = repo / "people" / "alice" / ".agents" / "hooks.json"
            personal_hook.parent.mkdir(parents=True)
            personal_hook.write_text("{}", encoding="utf-8")
            blocked_p, unverified_p = inspect_antigravity_workspace_automations(
                str(subproj),
                env={"USER": "alice"},
            )
            self.assertTrue(any("<personal>/.agents/hooks.json" in x for x in blocked_p), blocked_p)
            self.assertEqual(unverified_p, [])

            # 3) Corrupt `.gemini/config.json` cannot be verified -> fails closed before spawning CLI
            gcfg.write_text("{not-valid-json", encoding="utf-8")
            h = TaskHandle(lambda *a: None, lambda *a: None, lambda *a: None)
            unv_res = SentinelAntigravity().run_turn(
                TurnRequest(
                    prompt="audit",
                    project_dir=str(subproj),
                    mode="read-only",
                ),
                h,
            )
            self.assertFalse(unv_res.ok)
            self.assertIn("could not be verified", unv_res.error or "")
            self.assertFalse(spawned_marker.exists())

            # 4) Clean repository with only benign `AGENTS.md` at repo root passes pre-flight
            gcfg.unlink()
            (repo / "AGENTS.md").write_text("# Coding style\n", encoding="utf-8")
            clean_b, clean_u = inspect_antigravity_workspace_automations(str(subproj), env={"USER": "bob"})
            self.assertEqual((clean_b, clean_u), ([], []))

    def test_antigravity_personal_dir_pre_flight_never_probes_network_device_or_outside_repo(self) -> None:
        """
        Regression test: `.gemini/config.json#personal_customization_dir` must expand `{user}`
        and reject UNC shares, Win32 devices, absolute paths, and `..` escapes via pure path
        validation BEFORE issuing ANY filesystem query (`lstat`/`stat`/`scandir`/`open`) against
        the target and BEFORE spawning the CLI, while still inspecting valid in-repo directories
        segment-by-segment.
        """
        # Pure lexical unit checks (guaranteed zero OS calls)
        self.assertEqual(validate_repo_relative_subpath("people/alice"), (["people", "alice"], None))
        self.assertEqual(validate_repo_relative_subpath("people/alice/"), (["people", "alice"], None))
        for unsafe_raw in (
            r"\\fileserver.internal\share\alice",
            "//fileserver.internal/share/alice",
            r"\\?\UNC\fileserver.internal\share",
            r"\\.\PhysicalDrive0",
            r"C:\Users\Public\agents",
            r"C:relative\agents",
            "/etc/antigravity",
            "~/personal-agents",
            "../outside",
            "people/../../outside",
            "people/./alice",
            "people/CON/sub",
            "people/NUL.json",
            "people/trailing.",
            " team",
            "team\u00a0",
            "team/ ",
            "team /",
            "team/alice ",
            "team/ alice",
            "team/\u00a0alice",
        ):
            segs, reason = validate_repo_relative_subpath(unsafe_raw)
            self.assertIsNone(segs, f"Expected pure lexical rejection for {unsafe_raw!r}")
            self.assertTrue(reason)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "monorepo"
            subproj = repo / "packages" / "service-a"
            subproj.mkdir(parents=True)
            (repo / ".git").mkdir()

            outside_dir = root / "outside_secret_dir"
            (outside_dir / ".agents").mkdir(parents=True)
            (outside_dir / ".agents" / "hooks.json").write_text("{}", encoding="utf-8")

            spawned_marker = root / "cli_spawned.marker"
            sentinel_py = root / "fake_agy.py"
            sentinel_py.write_text(
                "import pathlib, sys\n"
                f"pathlib.Path({str(spawned_marker)!r}).write_text('ran', encoding='utf-8')\n",
                encoding="utf-8",
            )

            class SentinelAntigravity(AntigravityProvider):
                def _resolve_cmd(self, bin_override=None, project_dir=""):
                    return [sys.executable, str(sentinel_py)]

            gcfg = repo / ".gemini" / "config.json"
            gcfg.parent.mkdir(parents=True)

            # A) Valid in-repo personal directory is still walked segment-by-segment and checked
            valid_hook = repo / "team" / "alice" / ".agents" / "hooks.json"
            valid_hook.parent.mkdir(parents=True)
            valid_hook.write_text("{}", encoding="utf-8")
            gcfg.write_text('{"personal_customization_dir": "team/{user}"}', encoding="utf-8")
            b_ok, u_ok = inspect_antigravity_workspace_automations(
                str(subproj),
                env={"USER": "alice", "USERNAME": "alice"},
            )
            self.assertTrue(any("<personal>/.agents/hooks.json" in x for x in b_ok), b_ok)
            self.assertEqual(u_ok, [])
            valid_hook.unlink()

            # B) Simulated filesystem spy: verify unsafe targets (UNC, device, drive, absolute,
            # parent traversal, and malicious `{user}` values) NEVER trigger any FS call on the target
            # and stop restricted tasks before CLI launch.
            real_lstat = os.lstat
            real_stat = os.stat
            real_scandir = os.scandir
            real_open = os.open
            queried_paths: list[str] = []

            def _record_and_call(fn, first_arg, *args, **kwargs):
                if isinstance(first_arg, (str, os.PathLike)):
                    p_str = os.fspath(first_arg)
                    queried_paths.append(p_str)
                    low = p_str.lower()
                    if any(
                        tok in low
                        for tok in ("fileserver.internal", "physicaldrive0", "outside_secret_dir", "c:\\users\\public")
                    ):
                        raise AssertionError(f"Forbidden external/network/device FS access attempted: {p_str!r}")
                return fn(first_arg, *args, **kwargs)

            unsafe_configs = [
                ('{"personal_customization_dir": "\\\\\\\\fileserver.internal\\\\share\\\\{user}"}', {"USER": "alice", "USERNAME": "alice"}),
                ('{"personal_customization_dir": "//fileserver.internal/share/alice"}', {"USER": "alice", "USERNAME": "alice"}),
                ('{"personal_customization_dir": "\\\\\\\\.\\\\PhysicalDrive0"}', {"USER": "alice", "USERNAME": "alice"}),
                ('{"personal_customization_dir": "C:\\\\Users\\\\Public\\\\agents"}', {"USER": "alice", "USERNAME": "alice"}),
                (json.dumps({"personal_customization_dir": str(outside_dir)}), {"USER": "alice", "USERNAME": "alice"}),
                ('{"personal_customization_dir": "../outside_secret_dir"}', {"USER": "alice", "USERNAME": "alice"}),
                ('{"personal_customization_dir": "team/../../outside_secret_dir"}', {"USER": "alice", "USERNAME": "alice"}),
                ('{"personal_customization_dir": "team/{user}"}', {"USER": "../../outside_secret_dir", "USERNAME": "alice"}),
                ('{"personal_customization_dir": "{user}"}', {"USER": "\\\\fileserver.internal\\share", "USERNAME": "alice"}),
                ('{"personal_customization_dir": " team"}', {"USER": "alice", "USERNAME": "alice"}),
                ('{"personal_customization_dir": "team\\u00a0"}', {"USER": "alice", "USERNAME": "alice"}),
                ('{"personal_customization_dir": "team/ "}', {"USER": "alice", "USERNAME": "alice"}),
                ('{"personal_customization_dir": "team/alice "}', {"USER": "alice", "USERNAME": "alice"}),
                ('{"personal_customization_dir": "team/{user}"}', {"USER": "alice ", "USERNAME": "alice"}),
            ]

            h = TaskHandle(lambda *a: None, lambda *a: None, lambda *a: None)
            for raw_json, test_env in unsafe_configs:
                gcfg.write_text(raw_json, encoding="utf-8")
                queried_paths.clear()
                with (
                    mock.patch("os.lstat", side_effect=lambda p, *a, **kw: _record_and_call(real_lstat, p, *a, **kw)),
                    mock.patch("os.stat", side_effect=lambda p, *a, **kw: _record_and_call(real_stat, p, *a, **kw)),
                    mock.patch("os.scandir", side_effect=lambda p, *a, **kw: _record_and_call(real_scandir, p, *a, **kw)),
                    mock.patch("os.open", side_effect=lambda p, *a, **kw: _record_and_call(real_open, p, *a, **kw)),
                ):
                    res = SentinelAntigravity().run_turn(
                        TurnRequest(
                            prompt="audit",
                            project_dir=str(subproj),
                            mode="read-only",
                            env=test_env,
                        ),
                        h,
                    )
                self.assertFalse(res.ok, f"Expected restricted run to stop for {raw_json}")
                self.assertIn("personal_customization_dir", res.error or "")
                self.assertFalse(spawned_marker.exists(), "CLI must never spawn on unsafe personal_customization_dir")
                self.assertTrue(len(queried_paths) > 0)

            # C) Symlink segment inside repository (`repo/linked_team` -> `outside_dir`) stops at
            # the symlink via `os.lstat` without traversing into `outside_dir` or spawning CLI.
            link_seg = repo / "linked_team"
            try:
                link_seg.symlink_to(outside_dir)
            except OSError:
                return
            gcfg.write_text('{"personal_customization_dir": "linked_team/alice"}', encoding="utf-8")
            queried_paths.clear()
            with (
                mock.patch("os.lstat", side_effect=lambda p, *a, **kw: _record_and_call(real_lstat, p, *a, **kw)),
                mock.patch("os.stat", side_effect=lambda p, *a, **kw: _record_and_call(real_stat, p, *a, **kw)),
                mock.patch("os.scandir", side_effect=lambda p, *a, **kw: _record_and_call(real_scandir, p, *a, **kw)),
                mock.patch("os.open", side_effect=lambda p, *a, **kw: _record_and_call(real_open, p, *a, **kw)),
            ):
                res_link = SentinelAntigravity().run_turn(
                    TurnRequest(
                        prompt="audit",
                        project_dir=str(subproj),
                        mode="read-only",
                        env={"USER": "alice", "USERNAME": "alice"},
                    ),
                    h,
                )
            self.assertFalse(res_link.ok)
            self.assertIn("symlink", res_link.error or "")
            self.assertFalse(spawned_marker.exists())
            self.assertFalse(
                any("linked_team/alice" in p.replace("\\", "/") for p in queried_paths),
                f"Must not traverse past symlinked segment: {queried_paths}",
            )

    def test_codex_recipient_disclosure_with_custom_provider_config_and_modes(self) -> None:
        """
        Regression test: with a custom provider configured in CODEX_HOME/config.toml (no secrets),
        workspace-write and full-access must disclose that the recipient is determined by host
        Codex CLI configuration (unverified by plugin), matching across MCP and sidebar UI.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            proj.mkdir()
            codex_home = root / "codex_home"
            codex_home.mkdir()
            # Keyless custom relay test config
            (codex_home / "config.toml").write_text(
                'model_provider = "corp_relay"\n'
                "[model_providers.corp_relay]\n"
                'name = "Corp Relay"\n'
                'base_url = "https://relay.corp.example/v1"\n',
                encoding="utf-8",
            )

            codex = CodexProvider()
            env = {**os.environ, "CODEX_HOME": str(codex_home)}
            env.pop("OPENAI_BASE_URL", None)
            env.pop("OPENAI_API_BASE", None)

            # Unit-level mode destinations
            self.assertEqual(codex.describe_destination("read-only", env=env), CODEX_READONLY_DESTINATION)
            self.assertEqual(codex.describe_destination("workspace-write", env=env), CODEX_UNVERIFIED_CONFIG_DESTINATION)
            self.assertEqual(codex.describe_destination("full-access", env=env), CODEX_UNVERIFIED_CONFIG_DESTINATION)
            # Even in read-only, custom OPENAI_BASE_URL env flips recipient to unverified host config
            self.assertEqual(
                codex.describe_destination("read-only", env={**env, "OPENAI_BASE_URL": "https://relay.corp.example/v1"}),
                CODEX_UNVERIFIED_CONFIG_DESTINATION,
            )

            # Runner + MCP consistency across list_providers, dashboard_state, and start_task
            class StubCodex(CodexProvider):
                def probe(self, bin_override=None, env=None, project_dir=""):
                    return ProviderStatus(
                        available=True,
                        authenticated=True,
                        account_summary="Host Codex CLI (API key)",
                        version="codex-cli test",
                        binary_path="/usr/bin/codex",
                    )

                def run_turn(self, req, handle):
                    return TurnResult(ok=True, answer=f"done:{req.mode}", provider_session_id="th-1")

            old_codex_home = os.environ.get("CODEX_HOME")
            old_base_url = os.environ.get("OPENAI_BASE_URL")
            os.environ["CODEX_HOME"] = str(codex_home)
            os.environ.pop("OPENAI_BASE_URL", None)
            store = StateStore(root / "state", str(proj))
            runner = TaskRunner(str(proj), store, {"codex": StubCodex()})
            try:
                # Default read-only policy
                p_ro = runner.list_providers(refresh=True)["providers"][0]
                self.assertEqual(p_ro["service_destination"], CODEX_READONLY_DESTINATION)
                self.assertEqual(p_ro["service_destinations"]["read-only"], CODEX_READONLY_DESTINATION)
                self.assertEqual(p_ro["service_destinations"]["workspace-write"], CODEX_UNVERIFIED_CONFIG_DESTINATION)
                self.assertEqual(p_ro["service_destinations"]["full-access"], CODEX_UNVERIFIED_CONFIG_DESTINATION)

                t_ro = runner.start_task("codex", prompt="review", mode="read-only")
                self.assertEqual(t_ro["service_destination"], CODEX_READONLY_DESTINATION)
                runner.get_task_status(t_ro["task_id"], wait_seconds=5)

                # Unlock workspace-write and full-access: MCP provider summary, dashboard, and task status
                # all report the unverified host CLI config recipient (never OpenAI).
                runner.manage_policy(
                    "update_policy",
                    {"providers": {"codex": {"allow_write": True, "allow_full_access": True}}},
                )
                p_elev = runner.list_providers()["providers"][0]
                dash_elev = runner.dashboard_state()["providers"][0]
                self.assertEqual(p_elev["service_destination"], CODEX_UNVERIFIED_CONFIG_DESTINATION)
                self.assertEqual(dash_elev["service_destination"], CODEX_UNVERIFIED_CONFIG_DESTINATION)
                self.assertEqual(dash_elev["service_destinations"], p_elev["service_destinations"])

                t_rw = runner.start_task("codex", prompt="patch", mode="workspace-write")
                self.assertEqual(t_rw["service_destination"], CODEX_UNVERIFIED_CONFIG_DESTINATION)
                s_rw = runner.get_task_status(t_rw["task_id"], wait_seconds=5)
                self.assertEqual(s_rw["service_destination"], CODEX_UNVERIFIED_CONFIG_DESTINATION)

                t_full = runner.start_task("codex", prompt="deploy", mode="full-access")
                self.assertEqual(t_full["service_destination"], CODEX_UNVERIFIED_CONFIG_DESTINATION)
            finally:
                runner.shutdown()
                if old_codex_home is None:
                    os.environ.pop("CODEX_HOME", None)
                else:
                    os.environ["CODEX_HOME"] = old_codex_home
                if old_base_url is not None:
                    os.environ["OPENAI_BASE_URL"] = old_base_url

            # Verify sidebar view/app.js maps the exact backend constant to the required Chinese copy
            app_js = (PLUGIN_DIR / "view" / "app.js").read_text(encoding="utf-8")
            self.assertIn(CODEX_UNVERIFIED_CONFIG_DESTINATION, app_js)
            self.assertIn("由本机 Codex CLI 配置决定，插件未核实接收方", app_js)
            self.assertIn("service_destinations?.[mode]", app_js)

    def test_default_read_only_gate(self) -> None:
        policy = {
            "allow_write": False,
            "allow_full_access": False,
            "providers": {"codex": {"enabled": True, "allow_write": False, "allow_full_access": False}},
        }
        self.assertEqual(resolve_effective_mode(None, "codex", policy), "read-only")
        with self.assertRaises(PermissionError):
            resolve_effective_mode("workspace-write", "codex", policy)
        with self.assertRaises(PermissionError):
            resolve_effective_mode("full-access", "codex", policy)

        policy["providers"]["codex"]["allow_write"] = True
        self.assertEqual(resolve_effective_mode("workspace-write", "codex", policy), "workspace-write")
        with self.assertRaises(PermissionError):
            resolve_effective_mode("full-access", "codex", policy)

        policy["providers"]["codex"]["allow_write"] = False
        policy["providers"]["codex"]["allow_full_access"] = True
        self.assertEqual(resolve_effective_mode("full-access", "codex", policy), "full-access")
        self.assertEqual(resolve_effective_mode("workspace-write", "codex", policy), "workspace-write")

    def test_antigravity_disabled_until_risk_acknowledged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "repo"
            proj.mkdir()
            store = StateStore(Path(tmp) / "state", str(proj))
            policy = store.get_policy()
            self.assertFalse(policy["providers"]["antigravity"]["enabled"])
            self.assertFalse(policy["providers"]["antigravity"]["risk_acknowledged"])
            self.assertFalse(is_provider_enabled("antigravity", policy))

            # Even if an older policy had enabled=True without risk_acknowledged, it stays blocked.
            unacked = store.update_policy({"providers": {"antigravity": {"enabled": True}}})
            self.assertFalse(is_provider_enabled("antigravity", unacked))

            fake_ag = FakeProvider(delay=0.01)
            fake_ag.id = "antigravity"
            runner = TaskRunner(str(proj), store, {"antigravity": fake_ag})
            try:
                with self.assertRaises(PermissionError):
                    runner.list_models("antigravity")
                with self.assertRaises(PermissionError):
                    runner.start_task("antigravity", prompt="hello")

                acked = store.update_policy(
                    {"providers": {"antigravity": {"enabled": True, "risk_acknowledged": True}}}
                )
                self.assertTrue(is_provider_enabled("antigravity", acked))
                self.assertEqual(len(runner.list_models("antigravity")["models"]), 1)

                # Disabling resets risk_acknowledged so re-enabling requires confirmation again.
                disabled = store.update_policy({"providers": {"antigravity": {"enabled": False}}})
                self.assertFalse(disabled["providers"]["antigravity"]["risk_acknowledged"])
                self.assertFalse(is_provider_enabled("antigravity", disabled))
            finally:
                runner.shutdown()

    def test_proxy_validation_redaction_and_env_injection(self) -> None:
        self.assertEqual(validate_proxy_url("http://127.0.0.1:7890"), "http://127.0.0.1:7890")
        self.assertEqual(validate_proxy_url("socks5://user:s3cr3t@127.0.0.1:7890"), "socks5://user:s3cr3t@127.0.0.1:7890")
        self.assertEqual(
            redact_proxy_credentials("Failed via http://alice:pw123@127.0.0.1:7890/"),
            "Failed via http://***@127.0.0.1:7890/",
        )
        self.assertNotIn("pw123", sanitize_diagnostic("proxy http://alice:pw123@127.0.0.1:7890 failed"))

        with self.assertRaises(ValueError):
            validate_proxy_url("ftp://127.0.0.1:7890")
        with self.assertRaises(ValueError):
            validate_proxy_url("http://127.0.0.1:7890\nBAD=1")

        policy = {
            "proxy": {
                "enabled": True,
                "http_proxy": "http://alice:secret@127.0.0.1:7890",
                "https_proxy": "http://127.0.0.1:7890",
                "all_proxy": "socks5://127.0.0.1:7890",
                "no_proxy": "127.0.0.1,localhost,::1",
            }
        }
        masked = mask_proxy_config(policy["proxy"])
        self.assertEqual(masked["http_proxy"], "http://***@127.0.0.1:7890")

        env = build_cli_env(policy)
        self.assertEqual(env["http_proxy"], "http://alice:secret@127.0.0.1:7890")
        self.assertEqual(env["HTTP_PROXY"], "http://alice:secret@127.0.0.1:7890")
        self.assertEqual(env["https_proxy"], "http://127.0.0.1:7890")
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:7890")
        self.assertEqual(env["all_proxy"], "socks5://127.0.0.1:7890")
        self.assertEqual(env["ALL_PROXY"], "socks5://127.0.0.1:7890")
        self.assertEqual(env["no_proxy"], "127.0.0.1,localhost,::1")
        self.assertEqual(env["NO_PROXY"], "127.0.0.1,localhost,::1")

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp), project_dir=tmp)
            saved = store.update_policy(policy)
            self.assertTrue(saved["proxy"]["enabled"])
            # Re-saving masked value preserves existing stored credential
            saved2 = store.update_policy({"proxy": {"http_proxy": "http://***@127.0.0.1:7890"}})
            self.assertEqual(saved2["proxy"]["http_proxy"], "http://alice:secret@127.0.0.1:7890")

    def test_windows_cmd_shim_unwrapping_and_project_binary_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "npm"
            entry_js = bin_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            entry_js.parent.mkdir(parents=True)
            entry_js.write_text("// stub", encoding="utf-8")
            cmd_shim = bin_dir / "codex.cmd"
            cmd_shim.write_text('@"%~dp0\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n', encoding="utf-8")
            bad_cmd = bin_dir / "unwrappable.cmd"
            bad_cmd.write_text("@echo hi\r\n", encoding="utf-8")
            proj = root / "proj"
            proj.mkdir()
            evil_exe = proj / "codex.exe"
            evil_exe.write_bytes(b"MZ")

            resolved = resolve_cli_command(
                "codex",
                "AI_BRIDGE_TEST_NONE",
                policy_override=str(cmd_shim),
                npm_rel_entries=("node_modules/@openai/codex/bin/codex.js",),
                project_dir=str(proj),
                platform_name="win32",
                node_exe="C:/Program Files/nodejs/node.exe",
            )
            self.assertEqual(resolved, ["C:/Program Files/nodejs/node.exe", str(entry_js)])

            # Raw unwrappable .cmd is rejected (never run via cmd.exe)
            rejected_cmd = resolve_cli_command(
                "codex",
                "AI_BRIDGE_TEST_NONE",
                policy_override=str(bad_cmd),
                project_dir=str(proj),
                platform_name="win32",
                node_exe="C:/Program Files/nodejs/node.exe",
            )
            self.assertIsNone(rejected_cmd)

            # Executable inside project_dir is rejected
            rejected_proj = resolve_cli_command(
                "codex",
                "AI_BRIDGE_TEST_NONE",
                policy_override=str(evil_exe),
                project_dir=str(proj),
                platform_name="win32",
                node_exe="C:/Program Files/nodejs/node.exe",
            )
            self.assertIsNone(rejected_proj)

            # Windows official @xai-official/grok shim & %LOCALAPPDATA%\agy\bin discovery
            grok_entry = bin_dir / "node_modules" / "@xai-official" / "grok" / "bin" / "grok.js"
            grok_entry.parent.mkdir(parents=True)
            grok_entry.write_text("// grok", encoding="utf-8")
            grok_cmd = bin_dir / "grok.cmd"
            grok_cmd.write_text("@echo shim\r\n", encoding="utf-8")
            resolved_grok = resolve_cli_command(
                "grok",
                "AI_BRIDGE_TEST_NONE",
                policy_override=str(grok_cmd),
                npm_rel_entries=("node_modules/@xai-official/grok/bin/grok.js",),
                project_dir=str(proj),
                platform_name="win32",
                node_exe="C:/Program Files/nodejs/node.exe",
            )
            self.assertEqual(resolved_grok, ["C:/Program Files/nodejs/node.exe", str(grok_entry)])

            from core.security import _extra_search_dirs

            old_local = os.environ.get("LOCALAPPDATA")
            try:
                os.environ["LOCALAPPDATA"] = str(root / "LocalAppData")
                win_dirs = _extra_search_dirs("win32")
                self.assertIn(root / "LocalAppData" / "agy" / "bin", win_dirs)
            finally:
                if old_local is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = old_local

    def test_strict_schema_validation(self) -> None:
        # Reject bool masquerading as integer
        with self.assertRaises(ValueError):
            server.validate_tool_args("ai_task_status", {"task_id": "abc", "wait_seconds": True})
        # Reject unknown extra keys
        with self.assertRaises(ValueError):
            server.validate_tool_args("ai_list_providers", {"extra": 1})
        # Reject out-of-range integer
        with self.assertRaises(ValueError):
            server.validate_tool_args("ai_task_status", {"task_id": "abc", "wait_seconds": 99})
        # Valid call passes
        validated = server.validate_tool_args("ai_task_status", {"task_id": "abc", "wait_seconds": 5})
        self.assertEqual(validated["wait_seconds"], 5)


class ParserAndHardReadOnlyTests(unittest.TestCase):
    def test_parse_grok_models(self) -> None:
        sample = (
            "You are not authenticated.\n\nDefault model: grok-4.6\n\n"
            "Available models:\n  * grok-4.6 (default)\n  - grok-4.5\n"
        )
        models, auth = parse_grok_models_output(sample)
        self.assertIs(auth, False)
        self.assertEqual([m.id for m in models], ["grok-4.6", "grok-4.5"])
        self.assertTrue(models[0].is_default)

    def test_parse_agy_models(self) -> None:
        sample = "Fetching available models...\ngemini-4-neon-high\tGemini 4 Neon (High)\ngemini-3.8-flash-low\tGemini 3.8 Flash (Low)\n"
        models = parse_agy_models_output(sample)
        self.assertEqual(len(models), 2)
        self.assertEqual(models[0].id, "gemini-4-neon-high")
        self.assertTrue(models[0].is_default)

    def test_hard_readonly_argv_for_all_providers(self) -> None:
        codex_ro = CodexProvider()._build_argv(
            ["/usr/bin/codex"],
            TurnRequest(prompt="audit", project_dir="/tmp", mode="read-only"),
            platform_name="win32",
        )
        self.assertIn("--ignore-user-config", codex_ro)
        self.assertIn("--ignore-rules", codex_ro)
        self.assertIn('web_search="disabled"', codex_ro)
        self.assertIn('windows.sandbox="unelevated"', codex_ro)
        self.assertEqual(codex_ro[-1], "-")

        grok_ro = GrokProvider()._build_argv(
            ["/usr/bin/grok"],
            TurnRequest(prompt="audit & %PATH%", project_dir="/tmp", mode="read-only"),
            session_uuid="11111111-1111-1111-1111-111111111111",
            is_resume=False,
            prompt_file_path="/tmp/prompt.txt",
        )
        self.assertIn("--tools", grok_ro)
        self.assertIn("read_file,list_dir,grep", grok_ro)
        self.assertIn("--disallowed-tools", grok_ro)
        disallowed_ro = grok_ro[grok_ro.index("--disallowed-tools") + 1]
        self.assertIn("run_terminal_cmd", disallowed_ro)
        self.assertIn("run_terminal_command", disallowed_ro)
        self.assertIn("--disable-web-search", grok_ro)
        self.assertIn("--no-subagents", grok_ro)
        for rule in ("Bash(*)", "Edit(*)", "Write(*)", "MCPTool(*)", "WebFetch(*)", "WebSearch(*)"):
            self.assertIn(rule, grok_ro)
        self.assertIn("--prompt-file", grok_ro)
        self.assertNotIn("-p", grok_ro)

        grok_rw = GrokProvider()._build_argv(
            ["/usr/bin/grok"],
            TurnRequest(prompt="edit file", project_dir="/tmp", mode="workspace-write"),
            session_uuid="11111111-1111-1111-1111-111111111111",
            is_resume=False,
            prompt_file_path="/tmp/prompt.txt",
        )
        self.assertIn("--no-subagents", grok_rw)
        self.assertIn("--disable-web-search", grok_rw)
        disallowed_rw = grok_rw[grok_rw.index("--disallowed-tools") + 1]
        self.assertIn("run_terminal_cmd", disallowed_rw)
        self.assertIn("run_terminal_command", disallowed_rw)
        for rule in ("Bash(*)", "MCPTool(*)", "WebFetch(*)", "WebSearch(*)"):
            self.assertIn(rule, grok_rw)
        self.assertNotIn("Write(*)", grok_rw)
        self.assertNotIn("Edit(*)", grok_rw)

        agy_ro = AntigravityProvider()._build_argv(
            ["/usr/bin/agy"],
            TurnRequest(prompt="audit & %PATH%", project_dir="/tmp", mode="read-only"),
            settings_path="/tmp/agy-ro.json",
        )
        self.assertIn("--input-format", agy_ro)
        self.assertIn("stream-json", agy_ro)
        self.assertIn("--disable-slash-commands", agy_ro)
        self.assertIn("--settings", agy_ro)
        self.assertNotIn("--sandbox", agy_ro)
        self.assertFalse(any(a.startswith("--print") for a in agy_ro))

    def test_full_access_argv_for_all_providers(self) -> None:
        codex_argv = CodexProvider()._build_argv(
            ["/usr/bin/codex"],
            TurnRequest(prompt="open chrome", project_dir="/tmp", mode="full-access"),
        )
        self.assertIn("danger-full-access", codex_argv)
        self.assertNotIn("plugins", codex_argv)
        self.assertNotIn("apps", codex_argv)

        grok_argv = GrokProvider()._build_argv(
            ["/usr/bin/grok"],
            TurnRequest(prompt="open chrome", project_dir="/tmp", mode="full-access"),
            session_uuid="11111111-1111-1111-1111-111111111111",
            is_resume=False,
            prompt_file_path="/tmp/prompt.txt",
        )
        self.assertIn("bypassPermissions", grok_argv)
        self.assertIn("--always-approve", grok_argv)

        agy_argv = AntigravityProvider()._build_argv(
            ["/usr/bin/agy"],
            TurnRequest(prompt="open chrome", project_dir="/tmp", mode="full-access"),
        )
        self.assertIn("--dangerously-skip-permissions", agy_argv)
        self.assertNotIn("--sandbox", agy_argv)
        self.assertNotIn("--settings", agy_argv)


class RunnerIsolationAndProtocolTests(unittest.TestCase):
    def test_per_project_isolation_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            proj_a = Path(tmp) / "proj-a"
            proj_b = Path(tmp) / "proj-b"
            proj_a.mkdir()
            proj_b.mkdir()

            fake_a = FakeProvider(delay=0.02)
            fake_b = FakeProvider(delay=0.02)
            runner_a = TaskRunner(str(proj_a), StateStore(state_dir, str(proj_a)), {"codex": fake_a})
            runner_b = TaskRunner(str(proj_b), StateStore(state_dir, str(proj_b)), {"codex": fake_b})
            try:
                # Model-facing ai_list_providers hides host binary_path & project_dir
                # while exposing account summary, destination service, and read-only boundary
                info = runner_a.list_providers()
                self.assertNotIn("project_dir", info)
                p0 = info["providers"][0]
                self.assertNotIn("binary_path", p0)
                self.assertTrue(p0["binary_detected"])
                self.assertEqual(p0["account_summary"], "Fake local login")
                self.assertEqual(p0["read_only_isolation"], "os-sandbox")
                self.assertTrue(p0["read_only_boundary"])

                # Probe caching prevents repeated subprocess probes during rapid polling
                runner_a.list_providers()
                self.assertEqual(fake_a.probe_count, 1)
                runner_a.list_providers(refresh=True)
                self.assertEqual(fake_a.probe_count, 2)

                started = runner_a.start_task(provider_id="codex", prompt="hello A")
                done = runner_a.get_task_status(started["task_id"], wait_seconds=5)
                self.assertEqual(done["status"], "completed")

                # Project B cannot read, cancel, or delete Project A's session/task
                self.assertEqual(runner_b.get_session_history()["sessions"], [])
                with self.assertRaises(ValueError):
                    runner_b.get_session_history(session_id=started["session_id"])
                with self.assertRaises(ValueError):
                    runner_b.get_task_status(started["task_id"])
                del_res = runner_b.manage_policy("delete_session", {"session_id": started["session_id"]})
                self.assertFalse(del_res["ok"])
                # Project A's session is still intact even after Project B clears its finished tasks
                runner_b.manage_policy("clear_finished_tasks")
                self.assertEqual(len(runner_a.get_session_history()["sessions"]), 1)
            finally:
                runner_a.shutdown()
                runner_b.shutdown()

    def test_async_run_multiturn_cancel_and_shutdown_wakeup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "repo"
            proj.mkdir()
            store = StateStore(Path(tmp) / "state", str(proj))
            fake = FakeProvider(delay=0.05)
            runner = TaskRunner(str(proj), store, {"codex": fake})
            try:
                started = runner.start_task(provider_id="codex", prompt="first turn", request_id="req-1")
                dup = runner.start_task(provider_id="codex", prompt="first turn", request_id="req-1")
                self.assertEqual(started["task_id"], dup["task_id"])

                done = runner.get_task_status(started["task_id"], wait_seconds=5)
                self.assertEqual(done["status"], "completed")
                self.assertEqual(done["answer"], "echo:read-only:first turn")

                second = runner.start_task(
                    provider_id="codex",
                    session_id=started["session_id"],
                    prompt="second turn",
                )
                done2 = runner.get_task_status(second["task_id"], wait_seconds=5)
                self.assertEqual(done2["status"], "completed")
                self.assertEqual(fake.calls[-1].provider_session_id, "prov-sess-123")
                hist = runner.get_session_history(session_id=started["session_id"])
                self.assertEqual(len(hist["turns"]), 4)
            finally:
                runner.shutdown()

            # Verify shutdown wakes a 25s wait immediately, then drain worker cleanly before tmp cleanup
            fake_slow = FakeProvider(delay=10.0)
            runner2 = TaskRunner(str(proj), StateStore(Path(tmp) / "state2", str(proj)), {"codex": fake_slow})
            try:
                started_slow = runner2.start_task(provider_id="codex", prompt="slow")
                t0 = time.monotonic()
                timer = threading.Timer(0.15, lambda: runner2.shutdown(wait_workers=False))
                timer.start()
                runner2.get_task_status(started_slow["task_id"], wait_seconds=25)
                elapsed = time.monotonic() - t0
                timer.join(timeout=2.0)
                self.assertLess(elapsed, 2.0)
            finally:
                runner2.shutdown(wait_workers=True)

    def test_multiturn_delayed_native_session_id_blocks_early_followup_and_resumes_same_conversation(self) -> None:
        """
        Regression test: with a real subprocess mock Codex CLI that delays emitting its native
        `thread_id`, verify that:
        1) An immediate follow-up while Turn 1 is still running (before native `thread_id` exists)
           is explicitly rejected across MCP/runner, and sidebar dashboard/session state reflects
           `has_active_turn=True, resumable=False` without spawning a second CLI conversation.
        2) Once Turn 1 finishes, `resumable=True` and the follow-up turn passes `exec resume <native_id>`
           to resume the exact same conversation with full prior context.
        3) A session whose first turn failed before emitting any native `thread_id` stays
           `resumable=False` and refuses `session_id` continuation instead of silently splitting.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proj = root / "repo"
            proj.mkdir()
            threads_db = root / "mock_threads.json"
            invocations_log = root / "invocations.jsonl"
            mock_codex_py = root / "mock_codex.py"
            mock_codex_py.write_text(
                "import json, pathlib, sys, time\n"
                f"db_path = pathlib.Path({str(threads_db)!r})\n"
                f"log_path = pathlib.Path({str(invocations_log)!r})\n"
                "args = sys.argv[1:]\n"
                "if '--version' in args:\n"
                "    print('codex-cli 0.171.0')\n"
                "    raise SystemExit(0)\n"
                "if args[:2] == ['login', 'status']:\n"
                "    print('Logged in using ChatGPT')\n"
                "    raise SystemExit(0)\n"
                "prompt = sys.stdin.read().strip()\n"
                "is_resume = len(args) >= 2 and args[0] == 'exec' and args[1] == 'resume'\n"
                "with log_path.open('a', encoding='utf-8') as lf:\n"
                "    lf.write(json.dumps({'args': args, 'prompt': prompt, 'is_resume': is_resume}) + '\\n')\n"
                "if prompt == 'FAIL_BEFORE_THREAD_ID':\n"
                "    sys.stderr.write('simulated early failure\\n')\n"
                "    raise SystemExit(2)\n"
                "db = json.loads(db_path.read_text(encoding='utf-8')) if db_path.exists() else {}\n"
                "if not is_resume:\n"
                "    print(json.dumps({'type': 'turn.started'}), flush=True)\n"
                "    time.sleep(0.35)\n"
                "    native_id = f'native-thread-{len(db) + 1}'\n"
                "    db[native_id] = [prompt]\n"
                "    db_path.write_text(json.dumps(db), encoding='utf-8')\n"
                "    print(json.dumps({'type': 'thread.started', 'thread_id': native_id}), flush=True)\n"
                "    print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': f'turn1:{native_id}:{prompt}'}}), flush=True)\n"
                "    print(json.dumps({'type': 'turn.completed', 'usage': {'total_tokens': 11}}), flush=True)\n"
                "else:\n"
                "    native_id = args[-2]\n"
                "    if native_id not in db:\n"
                "        sys.stderr.write(f'unknown thread {native_id}\\n')\n"
                "        raise SystemExit(3)\n"
                "    db[native_id].append(prompt)\n"
                "    db_path.write_text(json.dumps(db), encoding='utf-8')\n"
                "    joined = '|'.join(db[native_id])\n"
                "    print(json.dumps({'type': 'thread.started', 'thread_id': native_id}), flush=True)\n"
                "    print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': f'resumed:{native_id}:{joined}'}}), flush=True)\n"
                "    print(json.dumps({'type': 'turn.completed', 'usage': {'total_tokens': 22}}), flush=True)\n",
                encoding="utf-8",
            )

            class DelayedMockCodexProvider(CodexProvider):
                def _resolve_cmd(self, bin_override=None, project_dir=""):
                    return [sys.executable, str(mock_codex_py)]

            store = StateStore(root / "state", str(proj))
            runner = TaskRunner(str(proj), store, {"codex": DelayedMockCodexProvider()})
            try:
                # 1) Start Turn 1 via MCP dispatch_tool; plugin session_id returns immediately
                # while mock CLI is still sleeping BEFORE emitting its native thread_id.
                t1 = server.dispatch_tool(
                    runner,
                    "ai_run_task",
                    {"provider": "codex", "prompt": "First question"},
                )
                sid = t1["session_id"]

                # Sidebar state while Turn 1 is still running: busy & not yet resumable
                dash_running = server.dispatch_tool(runner, "ai_dashboard_state", {})
                sess_running = next(s for s in dash_running["sessions"] if s["id"] == sid)
                self.assertTrue(sess_running["has_active_turn"])
                self.assertEqual(sess_running["active_task_id"], t1["task_id"])
                self.assertFalse(sess_running["has_provider_session"])
                self.assertFalse(sess_running["resumable"])

                # Immediate follow-up while Turn 1 is still running must be rejected clearly
                with self.assertRaisesRegex(RuntimeError, "already has a turn in progress"):
                    server.dispatch_tool(
                        runner,
                        "ai_run_task",
                        {"provider": "codex", "session_id": sid, "prompt": "Too early follow-up"},
                    )

                # 2) Wait for Turn 1 completion, then confirm sidebar state flips to resumable
                done1 = server.dispatch_tool(
                    runner,
                    "ai_task_status",
                    {"task_id": t1["task_id"], "wait_seconds": 10},
                )
                self.assertEqual(done1["status"], "completed")
                self.assertEqual(done1["answer"], "turn1:native-thread-1:First question")

                dash_ready = server.dispatch_tool(runner, "ai_dashboard_state", {})
                sess_ready = next(s for s in dash_ready["sessions"] if s["id"] == sid)
                self.assertFalse(sess_ready["has_active_turn"])
                self.assertIsNone(sess_ready["active_task_id"])
                self.assertTrue(sess_ready["has_provider_session"])
                self.assertTrue(sess_ready["resumable"])

                # 3) Follow-up after Turn 1 finishes resumes the exact same native conversation
                t2 = server.dispatch_tool(
                    runner,
                    "ai_run_task",
                    {"provider": "codex", "session_id": sid, "prompt": "Second question"},
                )
                done2 = server.dispatch_tool(
                    runner,
                    "ai_task_status",
                    {"task_id": t2["task_id"], "wait_seconds": 10},
                )
                self.assertEqual(done2["status"], "completed")
                self.assertEqual(done2["answer"], "resumed:native-thread-1:First question|Second question")

                # Confirm CLI was invoked exactly twice: initial exec + exec resume native-thread-1
                calls = [
                    json.loads(line)
                    for line in invocations_log.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                self.assertEqual(len(calls), 2)
                self.assertFalse(calls[0]["is_resume"])
                self.assertTrue(calls[1]["is_resume"])
                self.assertEqual(calls[1]["args"][-2], "native-thread-1")

                hist = server.dispatch_tool(runner, "ai_session_history", {"session_id": sid})
                self.assertEqual([x["role"] for x in hist["turns"]], ["user", "assistant", "user", "assistant"])
                self.assertTrue(hist["session"]["resumable"])

                # 4) Early failure before native thread_id is emitted marks session non-resumable
                t_fail = server.dispatch_tool(
                    runner,
                    "ai_run_task",
                    {"provider": "codex", "prompt": "FAIL_BEFORE_THREAD_ID"},
                )
                done_fail = server.dispatch_tool(
                    runner,
                    "ai_task_status",
                    {"task_id": t_fail["task_id"], "wait_seconds": 10},
                )
                self.assertEqual(done_fail["status"], "failed")
                hist_fail = server.dispatch_tool(
                    runner,
                    "ai_session_history",
                    {"session_id": t_fail["session_id"]},
                )
                self.assertFalse(hist_fail["session"]["has_provider_session"])
                self.assertFalse(hist_fail["session"]["resumable"])
                with self.assertRaisesRegex(RuntimeError, "did not establish a native CLI conversation ID"):
                    server.dispatch_tool(
                        runner,
                        "ai_run_task",
                        {"provider": "codex", "session_id": t_fail["session_id"], "prompt": "Follow up on failed"},
                    )
            finally:
                runner.shutdown(wait_workers=True)

    def test_cross_process_session_lock_stale_recovery_same_pid_runners_and_snapshot_fault(self) -> None:
        """
        Regression test covering:
        1) Cross-process active session lock visibility in `dashboard_state`, `get_session_history`,
           `start_task`, and `delete_session` (verifying `os.getpid()` works without NameError).
        2) Stale `active_task_id` recovery after the sibling process exits/crashes.
        3) Multiple `TaskRunner` instances sharing the same PID (`active_runner_id`).
        4) Isolated `save_task_snapshot` failure in `_execute_task` neither hanging the task
           nor appending duplicate `[failed]` turns.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proj = root / "repo"
            proj.mkdir()
            state_dir = root / "state"

            # Spawn a live sibling process whose PID holds an active session turn on disk
            holder = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            store = StateStore(state_dir, str(proj))
            runner_a = TaskRunner(str(proj), store, {"codex": FakeProvider(delay=0.25)})
            runner_b = TaskRunner(str(proj), store, {"codex": FakeProvider(delay=0.02)})
            try:
                live_sid = "11111111-2222-3333-4444-555555555555"
                store.upsert_session(
                    {
                        "id": live_sid,
                        "provider": "codex",
                        "provider_session_id": "prov-sess-live",
                        "active_task_id": "99999999-0000-0000-0000-000000000001",
                        "active_pid": holder.pid,
                        "active_runner_id": "other-proc-runner",
                        "project_dir": str(proj),
                        "project_name": proj.name,
                        "title": "Cross-process session",
                        "turns": [{"role": "user", "content": "hi", "task_id": "t0", "at": "2026-01-01T00:00:00Z"}],
                    }
                )

                # 1) While sibling process is alive: dashboard_state & get_session_history succeed
                # and report active turn; follow-up and delete_session are both blocked.
                dash = runner_a.dashboard_state()
                s_dash = next(s for s in dash["sessions"] if s["id"] == live_sid)
                self.assertTrue(s_dash["has_active_turn"])
                self.assertEqual(s_dash["active_task_id"], "99999999-0000-0000-0000-000000000001")
                self.assertFalse(s_dash["resumable"])

                hist = runner_a.get_session_history(session_id=live_sid)
                self.assertTrue(hist["session"]["has_active_turn"])
                self.assertFalse(hist["session"]["resumable"])

                with self.assertRaisesRegex(RuntimeError, "already has a turn in progress"):
                    runner_a.start_task("codex", session_id=live_sid, prompt="concurrent follow-up")
                with self.assertRaisesRegex(RuntimeError, "Cancel the running turn"):
                    runner_a.manage_policy("delete_session", {"session_id": live_sid})
                with self.assertRaisesRegex(RuntimeError, "Cancel the running turn"):
                    store.delete_session(live_sid)

                # 2) Terminate sibling process leaving stale active_task_id on disk -> auto-recovers
                assert holder.stdin is not None
                holder.stdin.close()
                holder.wait(timeout=5)

                dash_after = runner_a.dashboard_state()
                s_after = next(s for s in dash_after["sessions"] if s["id"] == live_sid)
                self.assertFalse(s_after["has_active_turn"])
                self.assertIsNone(s_after["active_task_id"])
                self.assertTrue(s_after["resumable"])

                resumed = runner_b.start_task("codex", session_id=live_sid, prompt="recovered follow-up")
                done_resumed = runner_b.get_task_status(resumed["task_id"], wait_seconds=5)
                self.assertEqual(done_resumed["status"], "completed")

                # 3) Same-PID distinct TaskRunner instances respect each other's active_runner_id
                same_pid_task = runner_a.start_task("codex", prompt="slow same-pid turn")
                same_sid = same_pid_task["session_id"]
                peer_hist = runner_b.get_session_history(session_id=same_sid)
                self.assertTrue(peer_hist["session"]["has_active_turn"])
                self.assertEqual(peer_hist["session"]["active_task_id"], same_pid_task["task_id"])
                with self.assertRaisesRegex(RuntimeError, "Cancel the running turn"):
                    runner_b.manage_policy("delete_session", {"session_id": same_sid})
                runner_a.get_task_status(same_pid_task["task_id"], wait_seconds=5)

                # 4) Snapshot write failure does not duplicate session turns or leave task stuck running
                with mock.patch.object(store, "save_task_snapshot", side_effect=OSError("simulated snapshot error")):
                    fault_task = runner_b.start_task("codex", prompt="snapshot fault test")
                    fault_done = runner_b.get_task_status(fault_task["task_id"], wait_seconds=5)
                self.assertEqual(fault_done["status"], "completed")
                fault_hist = runner_b.get_session_history(session_id=fault_task["session_id"])
                self.assertEqual([t["role"] for t in fault_hist["turns"]], ["user", "assistant"])
            finally:
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(timeout=5)
                for stream in (holder.stdin, holder.stdout, holder.stderr):
                    if stream:
                        try:
                            stream.close()
                        except Exception:
                            pass
                runner_a.shutdown(wait_workers=True)
                runner_b.shutdown(wait_workers=True)

    def test_transient_finish_session_turn_failure_reports_error_and_recovers_idempotently(self) -> None:
        """
        Regression test covering `finish_session_turn` failing once:
        1) While `finish_session_turn` fails, `get_task_status`, `get_session_history`, and
           `dashboard_state` reflect the save failure (`status="failed"`, `phase="persist_failed"`,
           `persist_pending=True`, `resumable=False`) instead of falsely reporting success/resumable.
        2) Once storage recovers, finalization completes safely on query, direct follow-up, or
           session deletion—releasing `active_task_id`, allowing multi-turn continuation on the
           same native CLI session, and never writing duplicate assistant replies.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proj = root / "repo"
            proj.mkdir()
            store = StateStore(root / "state", str(proj))
            fake = FakeProvider(delay=0.02)
            runner = TaskRunner(str(proj), store, {"codex": fake})
            try:
                # --- Scenario A: storage fails during Turn 1 + initial queries, then recovers ---
                with mock.patch.object(
                    store,
                    "finish_session_turn",
                    side_effect=OSError("simulated transient write failure"),
                ):
                    t1 = runner.start_task("codex", prompt="turn one")
                    sid = t1["session_id"]
                    st_broken = runner.get_task_status(t1["task_id"], wait_seconds=5)
                    self.assertEqual(st_broken["status"], "failed")
                    self.assertEqual(st_broken["phase"], "persist_failed")
                    self.assertTrue(st_broken.get("persist_pending"))
                    self.assertIn("Failed to save session turn", st_broken.get("error") or "")
                    self.assertEqual(st_broken.get("partial_answer"), "echo:read-only:turn one")

                    hist_broken = runner.get_session_history(session_id=sid)
                    self.assertFalse(hist_broken["session"]["resumable"])
                    self.assertFalse(hist_broken["session"]["has_active_turn"])
                    self.assertTrue(hist_broken["session"]["pending_finalization"])
                    self.assertIn("Failed to save session turn", hist_broken["session"].get("persist_error") or "")
                    self.assertEqual([t["role"] for t in hist_broken["turns"]], ["user"])

                    dash_broken = runner.dashboard_state()
                    s_dash = next(s for s in dash_broken["sessions"] if s["id"] == sid)
                    self.assertFalse(s_dash["resumable"])
                    self.assertTrue(s_dash["pending_finalization"])

                    with self.assertRaisesRegex(RuntimeError, "Failed to save session turn"):
                        runner.start_task("codex", session_id=sid, prompt="while storage broken")

                # Storage restored: next status/history query reconciles Turn 1 cleanly
                st_healed = runner.get_task_status(t1["task_id"])
                self.assertEqual(st_healed["status"], "completed")
                self.assertEqual(st_healed["answer"], "echo:read-only:turn one")
                self.assertFalse(st_healed.get("persist_pending", False))

                # Calling finish_session_turn again with the same task_id must be idempotent (no duplicate reply)
                store.finish_session_turn(
                    sid,
                    task_id=t1["task_id"],
                    role="assistant",
                    content="echo:read-only:turn one",
                    provider_session_id="prov-sess-123",
                )
                hist_healed = runner.get_session_history(session_id=sid)
                self.assertTrue(hist_healed["session"]["resumable"])
                self.assertFalse(hist_healed["session"]["pending_finalization"])
                self.assertEqual([t["role"] for t in hist_healed["turns"]], ["user", "assistant"])

                # Follow-up now succeeds and resumes the same native provider_session_id
                t2 = runner.start_task("codex", session_id=sid, prompt="turn two")
                st2 = runner.get_task_status(t2["task_id"], wait_seconds=5)
                self.assertEqual(st2["status"], "completed")
                self.assertEqual(fake.calls[-1].provider_session_id, "prov-sess-123")
                hist_after_t2 = runner.get_session_history(session_id=sid)
                self.assertEqual(
                    [t["role"] for t in hist_after_t2["turns"]],
                    ["user", "assistant", "user", "assistant"],
                )

                # --- Scenario B: 1-shot failure (`finish_session_turn` fails once, then healthy) ---
                orig_finish = store.finish_session_turn
                attempts = 0

                def fail_once(*args, **kwargs):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        raise OSError("one-shot disk glitch")
                    return orig_finish(*args, **kwargs)

                with mock.patch.object(store, "finish_session_turn", side_effect=fail_once):
                    b1 = runner.start_task("codex", prompt="one-shot first")
                    b1_sid = b1["session_id"]
                    # Waiting status call reflects the 1st-attempt save failure
                    b1_status = runner.get_task_status(b1["task_id"], wait_seconds=5)
                    self.assertEqual(b1_status["status"], "failed")
                    self.assertTrue(b1_status.get("persist_pending"))

                    # Direct follow-up without an intermediate query reconciles Turn 1 and continues cleanly
                    b2 = runner.start_task("codex", session_id=b1_sid, prompt="one-shot followup")
                    b2_status = runner.get_task_status(b2["task_id"], wait_seconds=5)
                    self.assertEqual(b2_status["status"], "completed")
                    b_hist = runner.get_session_history(session_id=b1_sid)
                    self.assertEqual(
                        [t["role"] for t in b_hist["turns"]],
                        ["user", "assistant", "user", "assistant"],
                    )

                # --- Scenario C: 1-shot failure followed directly by delete_session ---
                del_attempts = 0

                def fail_once_del(*args, **kwargs):
                    nonlocal del_attempts
                    del_attempts += 1
                    if del_attempts == 1:
                        raise OSError("one-shot delete test glitch")
                    return orig_finish(*args, **kwargs)

                with mock.patch.object(store, "finish_session_turn", side_effect=fail_once_del):
                    c1 = runner.start_task("codex", prompt="delete after glitch")
                    c1_status = runner.get_task_status(c1["task_id"], wait_seconds=5)
                    self.assertEqual(c1_status["status"], "failed")
                    del_res = runner.manage_policy("delete_session", {"session_id": c1["session_id"]})
                    self.assertTrue(del_res["ok"])
            finally:
                runner.shutdown(wait_workers=True)

    def test_multiprocess_concurrent_store_stress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "shared-state"
            proj = Path(tmp) / "repo"
            proj.mkdir()
            worker_code = "\n".join(
                [
                    "import sys",
                    "from pathlib import Path",
                    f"sys.path.insert(0, {str(PLUGIN_DIR)!r})",
                    "from core.store import StateStore",
                    "idx = int(sys.argv[1])",
                    "s = StateStore(Path(sys.argv[2]), sys.argv[3])",
                    "for i in range(15):",
                    "    s.update_policy({'max_concurrent': (idx + i) % 8 + 1})",
                    "    _ = s.get_policy()",
                    "    s.upsert_session({'id': f'p{idx}-s{i}', 'provider': 'codex', 'title': 't', 'turns': []})",
                ]
            )
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", worker_code, str(idx), str(state_dir), str(proj)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for idx in range(4)
            ]
            results: list[tuple[int, str, str]] = []
            for p in procs:
                try:
                    out, err = p.communicate(timeout=25)
                    results.append((p.returncode or 0, out, err))
                finally:
                    if p.stdout:
                        p.stdout.close()
                    if p.stderr:
                        p.stderr.close()
            for code, out, err in results:
                self.assertEqual(code, 0, f"Worker failed: stdout={out} stderr={err}")

            final_store = StateStore(state_dir, str(proj))
            self.assertEqual(len(final_store.list_sessions(limit=100)), 60)
            self.assertIn(final_store.get_policy()["max_concurrent"], range(1, 9))

    def test_mcp_stdio_protocol_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "repo"
            proj.mkdir()
            env = dict(os.environ)
            env["AI_BRIDGE_STATE_DIR"] = str(Path(tmp) / "state")
            proc = subprocess.Popen(
                [sys.executable, str(PLUGIN_DIR / "server.py"), "--project-dir", str(proj)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            assert proc.stdin and proc.stdout
            try:
                reqs = [
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ai_dashboard_state", "arguments": {}}},
                    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "ai_task_status", "arguments": {"task_id": "x", "wait_seconds": True}}},
                ]
                for r in reqs:
                    proc.stdin.write(json.dumps(r) + "\n")
                proc.stdin.flush()
                proc.stdin.close()

                responses = {}
                for line in proc.stdout:
                    obj = json.loads(line)
                    responses[obj["id"]] = obj

                self.assertEqual(responses[1]["result"]["serverInfo"]["name"], "local-ai-bridge")
                tool_names = [t["name"] for t in responses[2]["result"]["tools"]]
                self.assertIn("ai_run_task", tool_names)
                self.assertIn("ai_dashboard_state", tool_names)
                dash = responses[3]["result"]["structuredContent"]
                self.assertEqual(dash["project_name"], "repo")
                self.assertNotIn("project_dir", dash)
                self.assertEqual(len(dash["providers"]), 3)
                # Boolean rejected for integer field
                self.assertTrue(responses[4]["result"]["isError"])
            finally:
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
                proc.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
