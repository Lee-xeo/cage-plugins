# Xcode for Mac · 宿主机 Xcode 接入

Build, test and inspect the selected Xcode project from a Mac. The six MCP tools use MobileBuildMCP for builds and simulators by default. Apple’s Xcode MCP handles tasks that need the running IDE, such as reading the project navigator or rendering a SwiftUI preview.

## Set up on the Mac

1. Install Xcode and select it as the active developer directory. Install the simulator runtime for the devices you want to test. Install Node.js with npm. The locked runtime supports Node 20.x from 20.19, 22.x from 22.12, or 23 and later. Node 20.20.2 and Xcode 27.2 were used for verification.
2. Install the plugin from the market. From the plugin directory shown under **Information → Location**, run the setup command below. For the default installation, the full command is

   ```sh
   node "$HOME/.claude-cage/plugins/xcode-tools/setup.cjs"
   ```

   Setup installs the versions and integrity hashes in `runtime/package-lock.json`. It uses npm with lifecycle scripts disabled. The runtime and per-project state live in `~/.local/share/cage-xcode-tools/` (or under an absolute `XDG_DATA_HOME`). Setup can reuse the standalone 0.1.2 runtime with the same lock. Reload plugins after setup.
3. Select a project folder containing your `.xcodeproj` or `.xcworkspace`. For the Apple backend, enable external-agent access in Xcode, open the same project and approve access when prompted. [Apple’s setup instructions](https://developer.apple.com/documentation/xcode/giving-external-agents-access-to-xcode)

## Tools

| Tool | What it does |
| --- | --- |
| `xcode_list` | Lists the default backend’s operations. Pass a name to get its input schema. |
| `xcode_call` | Runs an operation using that schema. Omit `backend` for MobileBuildMCP, or pass `"apple"` for Xcode. |
| `xcode_mobile_list`, `xcode_mobile_call` | Inspect or call MobileBuildMCP explicitly. |
| `xcode_ide_list`, `xcode_ide_call` | Inspect or call Apple’s Xcode MCP explicitly. |

For example, ask “Build this project and run its unit tests on an iOS simulator.” A typical sequence is `list_sims`, `build_sim`, then `test_sim`. Use a path relative to the selected project folder and supply the scheme and simulator destination.

## Permissions and data flow

The adapter talks to both MCP servers over local stdio. MobileBuildMCP starts on the first build or simulator tool request. The Apple backend starts `xcrun mcpbridge` on its first request. Each returns results through the calling MCP client. Tool output can include source text, logs, test results, screenshots and device information, depending on what was requested.

| Permission | Use |
| --- | --- |
| `files` | Read or modify project files through Xcode and read or write build products, logs and test reports. |
| `commands` | Start MobileBuildMCP, Xcode’s MCP bridge and the build or test operations they provide. Builds can execute the selected project’s scripts. |
| `screen`, `input` | Capture simulator or device UI and send input through supported Xcode interaction tools when requested. |
| `network` | Setup downloads pinned packages from `registry.npmjs.org`. Xcode may fetch dependencies from the selected project’s configured package sources or contact Apple services for documentation and signing. |

The adapter sets `MOBILEBUILDMCP_SENTRY_DISABLED=true` when it starts MobileBuildMCP. MobileBuildMCP writes its per-project logs and result bundles under `~/Library/Developer/MobileBuildMCP/`.

## Upstream

- MobileBuildMCP 2.7.1, MIT. See the included `LICENSE`. [MobileBuildMCP source](https://github.com/getsentry/MobileBuildMCP)
- Model Context Protocol TypeScript SDK 1.32.2, MIT. See `LICENSE-MCP-SDK`. [SDK source](https://github.com/modelcontextprotocol/typescript-sdk)
- Apple supplies `mcpbridge` with compatible versions of Xcode. The plugin uses the installed copy. [Xcode documentation](https://developer.apple.com/documentation/xcode/giving-external-agents-access-to-xcode)
