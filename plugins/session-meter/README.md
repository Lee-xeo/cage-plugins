# Session Meter

显示每个运行中的 Claude Code 会话的模型 × effort、context 占用，以及账号的 5 小时 / 7 天额度消耗。可选地把会话自动压缩的时机提前到 context 窗口的某个百分比。运行在环境内，只用 Python 标准库，不联网。

## 三种形态

| 形态 | 内容 |
| --- | --- |
| 浮窗 | 顶部是 5h / 7d 额度条和重置倒计时；下面每个运行中的会话两行：名称与模型 × effort，context 进度条、已用 / 窗口、百分比。忙碌的会话排在前面。会话名称与工作台侧边栏的标题一致 |
| 终端状态栏 | 每个会话的终端底部一行，例如 `Fable 5.2 × xhigh │ ctx 112k/1M 11% │ 5h 7% ↻2h14m │ 7d 14% ↻5d`。默认不开，在浮窗底部点「启用」 |
| 工具 | `session_usage`，Claude 可以调用，返回上面这些数据；可选参数 `directory` 只看某个目录下的会话 |

另有两个只能由用户在浮窗里点击的工具（`_meta.ui.visibility: ["app"]`，Claude 调用不了）：`status_line_setup` 开关终端状态栏，`auto_compact_setup` 开关自动压缩并设置百分比。

## 数据来源

| 数据 | 来源 |
| --- | --- |
| 模型、effort、context（含窗口大小与百分比）、5h / 7d | Claude Code 交给状态栏脚本的 JSON（[官方文档](https://code.claude.com/docs/en/statusline)）。`collector.py` 每次刷新把其中一小部分存成快照 |
| 运行中的会话、忙碌 / 空闲 | 各账号配置目录下的 `sessions/<pid>.json` |
| 会话名称 | 会话记录的第一条提问（截取 40 个字符），或用户改过的名称，与侧边栏同一规则 |
| 还没有快照的会话 | 读会话记录末尾，取模型、effort 和 token 数；此时没有窗口大小，只显示 token 数 |
| 5h / 7d 的补充读数 | 账号目录下的 `quota.json` |

快照以外的几项读的是 Claude Code 和工作台的内部文件，格式变化后对应的数据会缺失，其余数据不受影响：每个来源单独读取，读不到就跳过。

额度数据只有 claude.ai 订阅账号才有，并且要等会话收到第一次回复之后。

## 会写入什么

所有写入都在环境内，都由用户在浮窗里点击触发；启用状态栏、开启自动压缩之前会弹出确认。改写设置文件之前，先把原文件备份到 `~/.local/state/session-meter/backups/`。

| 操作 | 写入 |
| --- | --- |
| 启用终端状态栏 | 在 `~/.claude/settings.json` 加一项 `statusLine`，指向本插件的 `collector.py`。已经配置了别的状态栏时不覆盖，只提示。停用时只删除自己写的那一项 |
| 开启自动压缩 | 在运行过会话的账号的 `settings.json` 里写 `autoCompactWindow`，以及 `modelSettings.<模型>.autoCompactWindow`。数值是所选百分比乘以该模型的窗口大小。关闭时恢复开启前的值；用户中途用 `/autocompact` 改过的不动 |
| 状态与快照 | `~/.local/state/session-meter/`：每个会话一个快照文件（7 天后清理）、自动压缩的状态、设置文件的备份 |

## 自动压缩

插件不能向会话发送 `/compact`：命令只能从会话自己的终端输入。这里用的是 Claude Code 自带的[自动压缩窗口](https://code.claude.com/docs/en/model-config#set-the-auto-compact-window)，由 Claude Code 在 context 达到该大小时自行压缩。

- 窗口最小 100k token，这是 Claude Code 的下限。对 200k 窗口的模型，低于 50% 的设置会被抬到 100k，浮窗里会注明。
- Claude Code 只在会话启动时读取这个窗口。开启之后新开或重开的会话自动生效；已经在运行的会话要在它的终端里输入一次 `/autocompact <数值>`，或者重开。
- 浮窗会标出哪些会话还没生效（进度条上的橙色刻度），并在「自动压缩」卡片里给出要输入的命令，点一下即可复制。在会话里输入之后，插件会从会话记录里认出来。
- 需要先启用终端状态栏：模型的窗口大小只有状态栏数据里有。

## 使用条件

- 环境内能找到 `python3`。
- 模型的 effort、窗口大小和额度来自状态栏数据，需要较新的 Claude Code；按模型保存自动压缩窗口需要 v2.1.288 或更高。已在 v2.1.332 上验证。

## 撤销

在浮窗里关闭「自动压缩」、停用终端状态栏，然后在插件页卸载，最后删除 `~/.local/state/session-meter/`。
