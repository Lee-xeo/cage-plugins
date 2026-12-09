# Computer Use for Windows

Computer Use reads and operates Windows applications through UI Automation. It can capture a covered window, work with numbered controls and send input to one application while another stays in front. The first request for each application asks for a physical mouse click. While tools are active, named cursors and a banner identify the work. Press Esc to stop it.

## 运行环境

在已登录用户的 Windows 桌面会话中运行。市场包名为 `computer-use`，x64 和 arm64 包含同一套源码。入口使用系统自带的 Windows PowerShell 5.1 和 .NET Framework。首次启动通过 Add-Type 编译随包的 C# 5 源码，将程序集缓存到 `%LOCALAPPDATA%\Computer Use\cache\`。源码、入口、CLR 或架构变化时重新生成缓存。运行时依赖均随 Windows 提供。

宿主通过 `plugin.json` 的 `contributes.mcpServers` 启动 stdio 服务。也可以在插件目录中启动它并连接 MCP 客户端。

```powershell
powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\server.ps1
```

## 窗口和工具

| 工具 | Windows 行为 |
| --- | --- |
| `list_apps`、`open_app` | 按 exe 名、开始菜单名称或 AUMID 查找应用。列表支持按 PID 查询，`installed` 包含开始菜单和 AppsFolder。默认请求后台打开。仅在用户明确要求时使用 `open_app.foreground`。可向选定应用传入 HTTP 或 HTTPS 地址，由该应用处理。 |
| `app_state` | 读取指定窗口的 UI Automation 树。首次读取、窗口尺寸改变或完整列表重建时默认附 JPEG，差异读取默认省略图片。用 `screenshot` 显式指定是否附图。用 `window` 或 `window_title` 选窗口，`query` 可搜索屏外项，`inside` 可限制子树。 |
| `app_click`、`app_action` | 点击元素或截图坐标。优先使用 Invoke、Toggle、SelectionItem 或 ExpandCollapse。`app_action` 可先列出可用动作，再按返回的名称执行。 |
| `app_set_value`、`app_select_text` | 设置文本、勾选、选择、范围值及提供程序支持的窗口属性。可选中特定文本的第几次出现，或把插入点放在文本前后。 |
| `app_type`、`app_key` | 向指定字段或目标应用的键盘焦点输入文字，发送快捷键、重复按键或长按。支持的 Windows 编辑器直接在当前选区或插入点写入，未能确定位置时追加到文本末尾。快捷键示例包括 `Ctrl+A`、`Shift+Tab` 和 `F6`。`mod` 表示 Ctrl。 |
| `app_drag`、`app_scroll` | 支持以元素或截图坐标作为拖动端点，滚动可使用小数页数。后台拖动将消息发给起点所在的子窗口。 |
| `app_menu` | 列出菜单，沿标题路径读取子菜单或执行命令。旧式 WinForms MenuStrip 可直接读取关闭状态的条目。动态生成的菜单有时需要用户先将应用置于前台。 |
| `app_paste`、`read_clipboard`、`write_clipboard` | 粘贴纯文本、Markdown 或 HTML。独立读写工具使用 Windows 的 CF_UNICODETEXT。 |
| `app_batch` | 顺序运行最多 20 步，支持 0–10 秒的 `wait`。遇到错误就停止，返回已执行的步骤及最后一张图片。子步骤可继承批次的光标名。 |

控件编号与窗口绑定。刷新后，同一 UIA 运行时标识保留原编号。控件被重建、窗口关闭或应用重启后应重新读取。截图按 28×28 像素格计算预算，最长边和总格数各限 1568。按返回图片计算坐标。读过同一应用的多个窗口时，坐标操作要带那张图的 `snapshot`。窗口尺寸改变后，应使用新图和编号。

动作后的首次读取会探测窗口消息队列并报告等待时间。应用无响应时，约 15 秒内返回超时错误。此应用的窗口编号和快照会失效，待应用恢复后可以重新读取。

## 后台输入和前台

读取使用托管 UI Automation 的缓存请求，写入优先使用关闭自动聚焦的原生 UIA 接口。后台常规控件也可接收定向窗口消息。经典编辑框可直接设置选区，按钮和菜单可调用自己的辅助功能操作。普通后台输入不会移动系统鼠标。

需要系统级输入时，请用户先把目标窗口放到前台，再使用工具的 `foreground` 参数。服务检查实际前台 HWND。鼠标输入还会检查坐标处的窗口，动作结束后尽可能将指针还原。应用自行抢占前台时，服务会检查前台事件和最近输入，尝试恢复用户原来的窗口。Windows 有时会拒绝恢复。

## 授权、可见提示和停止

- 首次访问应用会显示可执行文件路径或 AUMID。用户可选「不允许」「允许 1 小时」或「始终允许」。鼠标必须在同一选择上实际按下并松开。投递给窗口的消息、注入点击、键盘回车及超时均无法授予访问权。
- 临时允许随服务退出而失效。永久允许和拒绝写入 `%APPDATA%\Computer Use\app-grants.json`，分别位于 `always` 和 `never`。从相应数组移除应用标识后，下次访问会重新询问。
- `policy.json` 的名单支持 exe、AUMID 和结尾的星号。密码管理器会被拦截，终端和代码编辑器仅允许查看、普通左键及滚动。注册表、组策略和部分设置页面只读。宿主及其子进程、系统登录和安全确认窗口、插件自己的授权窗始终受保护。
- 为独立任务指定最多 24 个字符的 `cursor` 名称，默认名称为 Claude。橙色光标停在被操作窗口上方，随窗口移动并受其他窗口遮挡。顶部横幅显示当前操作。两者都不会接管键盘或鼠标，空闲约 4 秒后淡出。提示与授权窗跟随系统语言和所在显示器的缩放，Windows 在支持时将这些窗口从屏幕捕获中排除。
- 横幅活动期间按 Esc 会收起光标、释放本次正在按住的键和按钮，并取消排队的操作。Esc 仍会传给用户所在的应用。接下来的 90 秒只允许查询 `list_apps`。已经由应用处理的动作无法撤销。

## 剪贴板和兼容性

格式化粘贴同时提供 Unicode 文本和 CF_HTML。Markdown 支持标题、段落、列表、引用、代码、链接、粗体及斜体。HTML 仅保留支持的排版标签和安全的网页链接，接收应用自行选择格式。前台的 Chromium、WPF 等自绘编辑器可通过 Ctrl+V 接收内容，经典编辑框可直接接收 WM_PASTE。服务先保存可复制的剪贴板格式，用事务标记和系统序列号识别粘贴期间的新复制。只有剪贴板仍属于本次操作时才恢复原内容。剪贴板被占用时会短暂重试，若仍无法打开且 Windows 提供了占用者，会在错误里给出进程名和 PID。遇到无法安全保存的句柄或持续占用时，可写文本字段会尝试纯文本，并在结果中说明。

- 后台 PostMessage 对 Chrome、Electron、WPF、UWP 和游戏的自绘控件未必有效。快捷键接收方也可能依赖真实键盘状态。先检查 `app_state` 的实际变化，需要时请用户手动置前再操作。
- 普通权限进程受 UIPI 和桌面隔离限制。提权应用、UAC 安全桌面和不同登录会话的窗口可能无法读取或操作。服务按当前用户权限运行。
- PrintWindow 的内容由应用提供。一般被遮挡的普通窗口仍能截图，最小化或隐藏窗口通常只能读取可用的控件树，受保护内容和部分 GPU 表面可能返回黑图。
- x64 已在 Windows 11 的普通桌面会话实测。arm64 使用相同源码并校验包内容，原生硬件运行情况尚待验证。

## 从源码回归

在开发仓库根目录的普通交互式 Windows PowerShell 中运行下列命令。测试创建临时编辑器、授权目录和窗口，必要时新开记事本。浏览器测试使用独立配置和本地 HTML。M4 会在自建前台编辑器中发送 Esc，并实际等待 90 秒。

```powershell
.\tests\desktop.ps1 -Phase M5 -Plugin .\targets\win32-x64\computer-use
.\tests\desktop.ps1 -Phase ActiveClipboard
.\tests\desktop.ps1 -Phase BrowserRich
.\scripts\check-wording.ps1
```

从 Windows OpenSSH 的非交互窗口站运行 `tests\clipboard-isolated.ps1` 可验证 CF_HTML 字节偏移、剪贴板恢复和中途复制。它使用普通令牌，要求测试窗口站的剪贴板起初为空。完整的逐阶段实测和待验项见开发仓库的 `PROGRESS.md`。
