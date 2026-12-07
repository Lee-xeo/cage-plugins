# Menu Bar Status

**English** — Adds an icon to the macOS menu bar. Clicking it opens a panel with each Claude account's five-hour and seven-day quota (percentage used, time until reset, plan, sign-in state) and the open sessions in three groups: needs you (Claude has stopped for an answer or an approval, with the reason), working, and idle. An orange dot appears on the icon while a session needs you. The session list and each state group fold when their heading is clicked, and stay that way. Clicking a session brings the main window forward. The panel follows the system language, Chinese or English. macOS 13 or later, Apple silicon and Intel. Python standard library for the tools, plus a small Swift menu bar app whose source is included.

**中文**：在 macOS 顶部菜单栏加一个图标。点开是一个面板，显示每个 Claude 账号的 5 小时和 7 天额度（已用百分比、距重置时间、套餐、登录状态），以及打开的会话，按状态分为三组：需要你操作（Claude 停下来等你回答或批准，并注明原因）、运行中、空闲。有会话在等你操作时，图标右上角出现橙点。整个会话列表和每个状态分组都可以点标题折叠，折叠状态会记住。点击会话会把主窗口带到前台。面板语言跟随系统，中文或英文。需要 macOS 13 或更高版本，支持 Apple 芯片和 Intel。

## 工具

| 工具 | 作用 |
| --- | --- |
| `show_menu_bar_icon` | 在菜单栏显示图标。已经在显示时不做任何事 |
| `hide_menu_bar_icon` | 退出菜单栏应用，图标随之消失 |
| `menu_bar_icon_status` | 报告图标当前是否在菜单栏 |

三个工具都没有参数。

## 权限与数据流向

- **`commands`**：工具用系统自带的 `open`、`pgrep`、`pkill`、`codesign` 启动、查找和退出菜单栏应用（查找和退出只针对当前用户自己的进程）。菜单栏应用自己会运行本机的 `cage agent` 命令读取数据，并用 `cage run` 在环境里执行一条只读的 `sh` 命令（见下）。
- **`files`**：显示图标时，把 `app/CageBar.app` 复制到 `~/Library/Application Support/CageBar/`，再打开那一份，并在旁边写一个 `installed.json` 记录这份副本对应的构建。插件更新后再次调用显示工具，会先退出旧版、换上新版再打开。菜单栏应用还会读取本机会话记录 `~/.claude-cage/mobile-cli-sessions/<会话编号>.json` 里的 `cli_id` 一个字段（见下）。除此之外不读写其他文件。
- **不联网**。工具和菜单栏应用都不发起网络请求，也不读取任何凭据。

菜单栏应用通过 `cage agent` 这个本机 JSON 接口取数：

| 用途 | 命令 | 频率 |
| --- | --- | --- |
| 会话列表 | `agent request GET /api/cli/sessions` | 每 5 秒 |
| 环境是否已运行并就绪 | `agent call status` | 有运行中的会话时每 5 秒 |
| 账号与额度 | `agent call claude-accounts.get` | 每分钟，以及打开面板时 |
| 请求重新读取额度 | `agent call claude-accounts.change`，`action` 为 `usage_panel` | 见下 |

额度读数不会自己更新，只有账号面板打开时才会重新读取一次。菜单栏应用发送的是同一个请求，它不消耗模型消息。触发时机：读数超过 10 分钟时在后台触发；打开面板且读数超过 2 分钟时触发；点击刷新按钮时一定触发。

### 会话状态

`agent` 接口不提供终端会话的忙闲状态，所以状态来自另外两处，都是只读：

- **Claude Code 的状态文件**。Claude Code 为每个打开的会话维护一个小文件，记录它是 `busy`、`idle` 还是 `waiting`（以及在等什么）。菜单栏应用用 `cage run --workdir /tmp sh -c '…'` 在环境里把这些文件连同对应进程的 `/proc/<进程号>/stat` 一起打印出来。查找位置和主程序自己的 `agent_activity.py` 一致：默认账号的 `~/.claude/sessions/`，以及数据目录（新环境是 `~/.local/share/workbench`，旧环境是 `~/.local/share/cage`）下各账号的 `claude-accounts/*/config/sessions/`。只读取以进程号命名、不超过 64 KiB 的普通文件，跳过链接。
- **本机会话记录**。主程序的会话编号和 Claude Code 的不同，对应关系在 `~/.claude-cage/mobile-cli-sessions/<会话编号>.json` 的 `cli_id` 字段里，菜单栏应用只读取这一个字段。

一个状态文件只有在仍然属于写它的那个进程时才算数，判断规则同样照搬主程序：进程不是僵尸或已停止状态，进程号和启动时间都与文件里记录的一致（防止进程号被别的程序复用），并且是交互式或后台会话。对应不上时，会话归入「状态未知」，不会猜。

**不会启动已停止的环境。** `cage run` 会把停着的环境拉起来，所以菜单栏应用只在「有运行中的会话」并且 `agent call status` 报告环境已运行且就绪时才执行它；重新读取额度的请求也遵守同一条件。环境停着时，会话显示为「状态未知」，额度显示上次的读数。

## 菜单栏应用

`app/CageBar.app` 是通用二进制（arm64 + x86_64），临时签名，未公证。源码在 `src/`，只依赖系统框架（SwiftUI、AppKit、ServiceManagement），没有第三方代码。重新构建：

```sh
cd src
UNIVERSAL=1 ./scripts/build-app.sh   # 产物在 src/dist/CageBar.app，复制到 ../app/
```

只装 Xcode Command Line Tools 即可构建。

## 测试

```sh
python3 -m unittest discover -s plugins/menu-bar-status/tests   # server.py：JSON-RPC 边界、安装与升级、报错不含路径
plugins/menu-bar-status/src/scripts/check.sh                    # 状态文件的取舍规则（需要 macOS 和 Swift）
```

第一组不启动任何进程，也不依赖 macOS，可以在任何系统上运行。

## 已知限制

- 会话状态依赖 Claude Code 状态文件的格式和本机会话记录里的 `cli_id` 字段，两者都没有公开文档，版本升级后可能需要跟着调整。
- 工具返回给模型的报错只有概括性的文字，不含本机路径；具体原因写在插件的 stderr 日志里。
- “是否信任此文件夹”这类启动时的确认不会被记为等待状态。
- 点击会话只能把主窗口带到前台，不能直接跳到那个会话。
- 已登出的账号无法重新读取额度，面板会注明读数来自多久以前。
- 卸载插件不会删除 `~/Library/Application Support/CageBar/` 里的那份应用，需要先用 `hide_menu_bar_icon` 退出，再手动删除该文件夹。
- 只在 macOS 26（Apple 芯片）上实测过；Intel 版本已构建但未在 Intel 机器上运行过。

## 许可

MIT，与本仓库一致。
