# Privacy Boundary Audit

Offline, strictly read-only host network and client privacy boundary audit plugin (`kind: "host"`), built on [cross-platform-privacy-environment-kit](https://github.com/rumpelpalmour757-lgtm/cross-platform-privacy-environment-kit) (`v0.4.3`, MIT).

## What It Does

- **Unified Tri-State Health Report (`privacy_boundary_report`, app-only)**: Collects host network, tunnel/default routing, IPv6 surface, DNS/DoH, and firewall outbound policy observations together with client footprints, CLI anti-telemetry switches, MCP configuration observations, and a 10-check tri-state summary (`pass` / `gap` / `unknown`). Detailed results are intended for the local workbench.
- **Fast Host Client Boundary Audit (`privacy_client_boundary`, app-only)**: Inspects host OS timezone, UTC offset, locale, native Desktop / MSIX / CLI footprints, the 5 CLI anti-telemetry switches, and local-process versus remote MCP configuration entries. This result contains real host metadata even though names, paths, credentials, and command strings are omitted.
- **Offline Web Login Triage Checklist (`privacy_web_login_triage`, model and app)**: Provides a generic stage-by-stage troubleshooting checklist and redaction reminders. It does not collect host observations.
- **Interactive Workbench View**: Displays local details with evidence-tier filters, bilingual text, and light/dark theme support. Users select individual check statuses for a minimal Markdown summary and decide whether to paste it into another conversation. Detailed JSON copying requires a separate explicit choice.

## Why `host`?

This plugin audits the **host computer** itself (host OS routing tables, host firewall outbound policies, host resolver settings, host timezone/locale, and host-installed native clients/MCP configurations) so users can verify host-side boundaries without modifying any settings.

## Runtime & Dependencies

- Pure **Python 3.9+ standard library** (`python3` on the host path), zero third-party packages, zero runtime downloads.
- On Windows, resolves the system Windows directory via `GetSystemWindowsDirectoryW` and invokes built-in Windows PowerShell (`Collect-WindowsEvidence.ps1`, read-only) to inspect active tunnel/default routing, DNS/DoH, firewall profiles, and native client/MSIX outbound Allow rules.
- On macOS and Linux, invokes bundled pure-Python `inspect_unix_network.py` (read-only) to inspect local route and resolver metadata.
- The Unix routing check reports `unknown` when IPv6 default or split-default evidence is incomplete or the observed candidates disagree.
- CLI switch auditing models Claude Code's presence-based versus boolean environment settings (`DISABLE_TELEMETRY`, `DISABLE_ERROR_REPORTING`, and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` treat any non-empty string—including `"0"` or `"false"`—as enabled until unset). When `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` is active, GrowthBook feature-flag evaluation, auto-updates, and error reporting are disabled together, so gated features may be silently unavailable and CLI updates must be tracked manually; these variables only control client operational telemetry, not account-level model training.
- Local Claude data inventory checks flag cloud-synced or network storage locations (including Windows `OneDrive` / `OneDriveConsumer` / `OneDriveCommercial`, macOS `CloudStorage` / `Mobile Documents`, and Linux network mounts) as `gap`, mark skipped symlink/unreadable entries as `unknown`, and surface when plaintext session history (`projects/` or `history.jsonl`) is present without reading file contents.
- MCP collection includes CLI user entries and stored project-local entries, plus explicitly scoped project configuration when available. Results label checked and uninspected scopes. Missing session, project, or managed-policy coverage prevents a global "no tools configured" result. Remote HTTP/SSE entries do not imply a local child process; an unrecognized entry remains unknown.

## Security & Data Flow

- **Offline collection**: The collectors make zero outbound or inbound network connections. This does not prevent a host application from transmitting a tool result if that result is made available to a model.
- **Read-only diagnostics**: The collectors do not write files or change firewall, DNS, proxy, or client configuration. The workbench may save navigation preferences through the host's `ui/setState`; it does not save collected reports through that method.
- **Disclosure control**: Both collection tools declare `_meta.ui.visibility: ["app"]` in `server.py` and `tools.json`. The host must enforce that declaration when listing model tools and forwarding results. It is not authentication for direct stdio clients, and a host that ignores it cannot provide this boundary.
- **Local details and sharing**: Personal paths, usernames, tokens, API keys, proxy credentials, interface names, and MCP command strings are omitted. Real timezone, language, footprints, and counts remain private local details. The selected-summary path excludes those values and per-check details; the separate JSON path includes them. A detailed report exceeding the host's 65,536-character clipboard limit stays visible and produces an explicit error instead of being truncated. No report is automatically sent to a model conversation, and earlier saved reports are not restored into the workbench.
- **Honest Blind Spots**: External exit IP reputation, runtime graphics/TPM health, and service-provider regional policies are explicitly marked `unknown` (`external_blind_spot`) rather than falsely marked `pass`.
- **Policy & Compliance Scope**: Service-provider regional eligibility (such as Anthropic's Supported Countries policy) is governed by physical location and Terms of Service. Host leak and boundary checks are diagnostic privacy hygiene only and do not circumvent regional policies or account eligibility rules.

## Verification

Run the Python regression suite with bytecode disabled:

```sh
python3 -B -m unittest discover -s plugins/privacy-boundary-audit/tests -p "test_*.py"
```

Frontend disclosure checks use the existing Node.js runtime and synthetic observations:

```sh
node --test plugins/privacy-boundary-audit/tests/test_ui_sharing.cjs
node --check plugins/privacy-boundary-audit/view/app.js
```

They do not collect real host data. Native application loading and minimum-Python-version checks must be recorded separately from synthetic tests.

## License

MIT — see [LICENSE](LICENSE).
