# Unity Editor

用 Claude 查看或修改本机 Unity 项目的场景、资源和脚本。插件通过标准输入输出（stdio）启动 [CoplayDev/unity-mcp 10.4.0](https://github.com/CoplayDev/unity-mcp/releases/tag/v10.4.0) 的 Python 服务，由它连接本机编辑器。仅适配这个版本的 MCP for Unity，不能填入其他服务的 HTTP 地址。

## 在 Windows 上连接

1. 准备 Unity 2021.3 LTS 至 6.x、[Git](https://git-scm.com/install/windows) 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。缺少 Git 或 uv 时，在 PowerShell 中运行对应的安装命令。

   ```powershell
   winget install --id Git.Git -e --source winget
   winget install --id astral-sh.uv -e
   ```

2. 重新打开 PowerShell，确认 `git --version` 和 `uv --version` 可用。先运行下面一行准备 Python 3.12 和依赖，输出应为 `10.4.0`。这样可避免首次下载超过插件加载的 20 秒时限。

   ```powershell
   uv run --no-project --python 3.12 --no-build --exclude-newer 2026-12-28T00:00:00Z --with mcpforunityserver==10.4.0 python -I -X utf8 -c "from importlib.metadata import version; print(version('mcpforunityserver'))"
   ```

3. 刚安装 Git 或 uv 时，先退出并重新打开 Unity Hub、编辑器和 Cage 以刷新 PATH。在目标项目的 [Unity Package Manager](https://docs.unity3d.com/6000.0/Documentation/Manual/upm-ui-giturl.html) 点 **+ → Install package from git URL**（旧版为 **Add package from git URL**），粘贴下方地址并安装。确认 **MCP for Unity** 显示 **10.4.0**。

   ```text
   https://github.com/CoplayDev/unity-mcp.git?path=/MCPForUnity#v10.4.0
   ```

4. 打开 **Window → MCP for Unity → Toggle MCP Window**，在 **Connect → Server** 将 **Transport** 设为 **Stdio**，点 **Start Session**。按钮变成 **End Session** 后保持项目打开。无需启动 HTTP 服务或配置其他客户端。
5. 在 Cage 的「插件 → 插件市场」安装并启用 **Unity Editor**，打开「插件设置 → 允许 Claude 使用这台电脑」。建议在 Unity Editor 插件详情的「授权与权限」中选择「每次询问」。「始终允许」会授权该插件的所有工具。如果手动安装，将整个 `unity-editor` 目录放到配置目录的 `plugins` 下，再点「重新加载插件」。Windows 默认路径应为 `%USERPROFILE%\.claude-cage\plugins\unity-editor\plugin.json`。

macOS 和 Linux 也使用本机 Git、uv 和同一套插件。准备好这两个命令后从第 2 步开始。

## 验证与排错

只打开一个项目时，让 Claude 执行「只调用 `manage_scene`，参数为 `{"action":"get_active"}`，告诉我当前场景的名称和路径」。核对确认框中的插件名 `unity-editor`、工具名和参数。

- 在 Cage 确认框中点「允许一次」或「拒绝」。
- 如果出现 Windows 系统确认框，选「是」仅允许本次，选「否」拒绝。

拒绝后不会向编辑器发送这次场景请求。允许后，确认 `success` 为 `true`，并核对 `data.name` 和 `data.path` 是否与当前场景一致。

- **同时打开多个项目**时，先在目标项目查看 **Unity Socket Port**，让 Claude 调用 `set_active_instance`，例如 `{"instance":"6401"}`，用实际端口替换示例。确认 `success` 为 `true` 且返回的项目名正确后再读场景。选错端口时，服务可能仍指向上一个项目。选择失败或项目名不符时，请暂停读写，重新选择并核对。切换 Cage 的工作目录不会切换 Unity 项目，重新加载插件后请重新选择。
- **能看到工具，但出现 `No Unity Editor instances found` 或 `success: false`** 时，先核对版本、Stdio 会话和目标项目。等待 Unity 编译完成，在插件页点「重新加载插件」。编辑器未开也可能列出工具。修改 Unity 的 **Tools** 开关后也要重新加载。
- **找不到 uv 或加载超时**时，先在同一系统账户下完成第 2 步，再重启 Cage 并重新加载。
- **停止使用**时，在插件页停用插件，再在 Unity 中点 **End Session**。从插件页卸载会撤销该插件的授权，保留项目、Unity 包和 uv 缓存。如不再使用编辑器端的包，可在 Package Manager 移除 **MCP for Unity**。

## 权限与数据

- `commands`、`files` 和 `screen` 用于运行编辑器命令、读写文件及截取视图。`execute_code` 可用当前系统账户的权限运行任意 C# 代码。项目也能提供自定义工具。只在可信项目中使用，核对每次请求，尤其是批量调用。返回的项目内容和截图会交给 Claude。
- `network` 用于下载依赖和连接本机。uv 按 `2026-12-28T00:00:00Z` 截止时间从 PyPI 获取 `mcpforunityserver==10.4.0` 及其预编译依赖，缺少 Python 3.12 时可从 GitHub 下载。编辑器包从 GitHub 安装，也会独立检查更新。服务通过 `127.0.0.1` 发现并连接编辑器，启动时可查询工具开关。这个连接无需账号或密钥。
- 查询文档可访问 `docs.unity3d.com`，管理包会访问相应的包源。选用资源生成或导入工具时，编辑器可能把提示词或素材发送到所选服务（如 fal、Meshy、Tripo、Rodin、OpenRouter 或 Sketchfab），可能产生费用。执行的代码也可自行联网。
- 使用 `blender_bridge` 时，Unity 可连接已配置的 BlenderMCP 插件（默认 `127.0.0.1:9876`），在 Blender 中执行 Python 或导入模型。检查更新会从配置的 Git 远端拉取信息，同步插件会备份并替换 Blender 的 `addon.py`。
- [server.py](server.py) 在导入上游前关闭 Python 服务的使用统计和 FastMCP 更新检查。上游仍会在本机保存随机标识和轮转日志，Windows 下分别位于 `%APPDATA%\UnityMCP` 与 `%LOCALAPPDATA%\UnityMCP\Logs`。如需同时关闭编辑器端的使用统计，请在启动 Unity Hub 和编辑器前为它们设置环境变量 `UNITY_MCP_DISABLE_TELEMETRY=true`。

上游版权归 CoplayDev，采用 [MIT 许可](LICENSE)。
