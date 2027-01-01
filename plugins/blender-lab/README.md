# Blender Lab MCP

用于已安装 [Blender Lab 的 MCP 扩展](https://www.blender.org/lab/mcp-server/) 的电脑。使用社区版 `addon.py` 和「Connect to Claude」时，请选市场里的 `blender` 插件。两个插件可以同时安装，各自使用不同的工具名和授权。

## Windows 快速连接

1. 在运行工作台的电脑上安装 Python 3。在 PowerShell 运行 `py -3 --version` 或 `python --version`，确认输出为 Python 3。当前工作台可通过 `python3.exe`、`python.exe` 或 `py -3` 启动。若提示缺少 Python，请检查 PATH，重新打开工作台并重新加载插件。旧版工作台可能要求能直接运行 `python3`，建议更新。macOS 和 Linux 需要 `python3`。
2. 打开 Blender 5.1 或更高版本，在偏好设置中启用 **Blender Lab** 发布的 **MCP** 扩展（对接版本 1.0.3），点击 **Start MCP Server**。确认只有目标实例监听本机端口。默认用 `127.0.0.1:9876`。若社区版已占用它，可把 Blender Lab 扩展和本插件设置里的端口一起改为 `9886`。
3. 在「插件」中安装并启用 `blender-lab`，打开「允许 Claude 使用这台电脑」。保留逐次询问。到 Desktop 的 `computer` 连接器下，先让 Claude 使用 `blender_lab_scene_summary` 读取一个临时场景，核对确认框里的工具与参数后允许一次。

## 工具和授权

- `blender_lab_scene_summary` 不带参数，发送固定的只读脚本，返回场景名、当前帧、对象总数和前 50 个对象的名称与类型。超过 50 个时 `truncated` 为 `true`。
- `blender_lab_execute_python` 把唯一参数 `code` 原样交给当前 Blender 执行。请核对完整代码，导入 `bpy` 并给 `result` 赋一个可转为 JSON 的字典。全部参数的 JSON 最多 4000 个 UTF-8 字节。下例只计算 2 + 3。

```python
import bpy
result = {"sum": 2 + 3}
```

结果以 JSON 文本返回，包含 `result` 和扩展提供的 `stdout`、`stderr`。场景名称、对象信息及脚本输出会随工具结果发回对话，请勿输出秘密。

**「始终允许」覆盖两个工具**，读取场景时记住授权也会放行后续 Python 调用。可在插件详情的「授权与权限」撤销。Windows 确认框中的「允许」只放行本次。代码以你的账户权限运行，能改变场景、读写文件、执行系统命令和联网，对应 `files`、`commands`、`network` 权限。仅运行你理解并信任的代码。

## 连接和停止

一次只处理一个工具调用。忙时新请求会立即报错，不排队，也不会发给 Blender。

插件只在调用时连接 `127.0.0.1` 的指定端口。端口能连接并不能验证对端身份。连接失败请检查服务和端口，响应格式不符请排查误接社区版。请求发出后断连、等待响应超过 15 秒或响应超过 256 KiB 时，代码可能已经执行。插件不会自动重发。请先检查场景和文件，再决定下一步。

停用或卸载插件会移除工具，无法撤销已发送的操作。请在 Blender 中另点 **Stop MCP Server** 关闭监听，避免其他本机程序访问它。

本插件按 MIT 许可独立编写，仅用 Python 标准库。Blender 和扩展由你另行安装，插件不包含或下载它们的代码。
