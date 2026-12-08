# Unreal Editor MCP

在 Windows 上连接 Unreal Editor，使用编辑器提供的工具查看或编辑项目资产。需要 Unreal Engine 5.8 或更高版本，以及 `PATH` 上的 Python 3.10 或更高版本。插件只用 Python 标准库，启动时无需下载依赖。

## 启用编辑器服务

1. 在 Unreal Editor 的 **Edit → Plugins** 中启用 **Model Context Protocol** 和 **All Toolsets**。按编辑器提示重启。
2. 在 **Edit → Editor Preferences** 搜索 **Model Context Protocol**，在 **Server** 下设置端口，并按需开启 **Auto Start Server**。也可以在 Unreal 控制台运行 `ModelContextProtocol.StartServer`。使用自定义端口时可以运行 `ModelContextProtocol.StartServer 8001`。服务路径保留默认的 `/mcp`。
3. 插件默认连接 `127.0.0.1:8000`。如果编辑器换了地址或端口，在插件详情的设置里修改。地址支持 `127.0.0.1`、`localhost`（使用 IPv4 回环）和 `[::1]`。端口范围为 1 至 65535。

插件可以在编辑器关闭时加载。调用时才连接编辑器，所以上线或重启编辑器后可以直接重试工具。

## 工具

默认启用 **Tool Search** 时，用 `unreal_list_toolsets` 和 `unreal_describe_toolset` 发现工具，再用 `unreal_call_tool` 执行。关闭 Tool Search 时，用 `unreal_list_tools` 查看工具及参数，再将工具名传给 `unreal_call_tool`。编辑器提供的提示词可以通过 `unreal_list_prompts` 和 `unreal_get_prompt` 获取。

插件注册固定的 `unreal_` 工具。编辑器动态提供的工具和提示词只作为查询结果返回。工具调用使用 Unreal Editor 的普通 JSON 响应。

## 权限和数据流向

- `network` 用于直连回环端点。连接忽略系统代理环境，也不会跟随 HTTP 重定向。发送请求前核对 Windows TCP 连接对端由 Unreal Editor 进程持有，再校验 MCP 握手。UE 5.8 可能返回空的 `serverInfo` 名称和版本，此时仍须通过进程检查。
- `files` 与 `commands` 对应编辑器的资产读写、编辑器操作和执行工具等能力。具体工具取决于打开的项目和编辑器配置。
- `screen` 对应编辑器的视口和窗口捕获。工具参数通过 stdio 和回环 HTTP 发给编辑器，结果沿原路返回调用端。

对插件选择「始终允许」会跳过后续调用的逐次审批。通过 `unreal_call_tool` 可执行编辑器提供的读写、命令执行及截图操作。使用「单次允许」可以在执行前核对具体工具名和参数。从旧版手动升级后，可在插件详情的「授权与权限」中检查已有授权。
