# 小克 · Cage 的 Claude Desktop 挂件

小克会出现在 Cage 默认的 Claude Desktop 窗口左下角。单击她，可查看当前账号的五小时及每周剩余额度和重置时间。装上配套的 Claude Code 会话桥，这个桌面上的会话完成任务时，她会在气泡里标明是哪段对话，并显示本轮用量。

本项目**使用 GPT-6.2 Astra 制作**。市场首发版本为 **0.1.0**，基于本地版本 **0.6.4** 开发。插件标识为 `claude-companion`，运行在 Cage 的 Debian 客体内。

## 安装与使用

1. 在 Cage 侧栏打开「插件」，开启插件功能，再到「插件市场」安装并启用「小克桌面挂件」（Claude Companion）。打开默认的「Claude Desktop」即可看到她。右键隐藏后，到 Cage 左侧「Xiaoke」点「显示挂件」，再切回「Claude Desktop」。
2. 只看账号额度，安装市场挂件即可。要启用本地 Code 会话的完成／失败提醒，在 **Cage 客体内的 Claude Code 交互终端**逐条输入下面两条命令。挂件首次启动会把随包的会话桥准备成本地插件源，安装范围由使用者选择。

   ```text
   /plugin marketplace add ~/.local/share/cage-xiaoke/claude-marketplace
   /plugin install cage-xiaoke-bridge@cage-xiaoke-local
   ```

   从市场仓库源码检视或测试时，也可以在 Cage 中打开仓库根目录，把第一条命令的路径换为 `./plugins/claude-companion/claude-marketplace`。

3. 打开一个新的「本电脑」Code 会话。此桌面上启用了会话桥的 Code 对话会自动报告主回合的完成或失败。提醒优先显示对话名称，名称暂不可用时显示会话短号。输入 `/xiaoke-session` 可检查会话桥。普通 Chat 页同样可查看账号额度。

已安装 0.3.3 或 0.3.4 会话桥的用户，可在客体终端更新至 0.3.5，再打开新的 Code 会话。下面以用户级安装为例；如果当初选择了项目级安装，将最后的 `user` 换为原安装范围。

```sh
claude plugin marketplace update cage-xiaoke-local
claude plugin update cage-xiaoke-bridge@cage-xiaoke-local --scope user
```

| 操作 | 结果 |
| --- | --- |
| 单击角色 | 按下和松开分别响一声小黄鸭，气泡显示五小时、本周可用的读数及重置时间。再次点击气泡可看一句台词。 |
| 双击角色 | 切换星星眼、害羞或圈圈眼，随机显示一句原创台词。49 句普通台词会避开刚刚出现的一句，另有一条 0.5% 概率的彩蛋。 |
| 拖动或右键 | 拖动可移动角色。右键可调整人物与额度环大小、开关声音，或选「累计用量」在同一个气泡里查看 Token 总数和 API 等价估算。 |
| 本地 Code 回复结束 | 气泡分三行显示「对话名称与完成或失败状态」「本轮 Token」「API 等价估算」。缺少哪项读数，该项就显示「未报告」。完成与失败各有对应的表情和提示音。 |

## 运行条件与数据口径

- 最低支持 Cage 0.2.4。插件跟随默认 Debian X11 桌面，使用 Python Xlib、Pillow 和 PulseAudio。在 0.2.5 上优先使用新版桌面和账号助手。升级过程中，若新版目录仍指向运行中的旧桌面，挂件会继续跟随该桌面。音效使用 PulseAudio 选定的输出。已在 Windows x64 上的 Cage 0.2.4 和 0.2.5 默认桌面确认挂件可见。[Cage 0.2.5 桌面启动脚本](https://github.com/Lee-xeo/Claude-Cage/blob/v0.2.5/internal/cage/claude-desktop-session.sh) · [升级清理脚本](https://github.com/Lee-xeo/Claude-Cage/blob/v0.2.5/internal/cage/guest-legacy-cleanup.sh)
- 侧栏设置页通过两个仅供插件界面调用的 MCP 工具读取状态、显示或隐藏挂件。设置页跟随工作台的语言和主题，提供简体中文、繁体中文和英文回退。原生角色菜单、气泡和对白使用简体中文。下载插件源码后，可打开其中的 `view/.preview/index.html` 离线体验表情和台词。
- 单击角色通过 Cage 的账号助手刷新当前默认桌面的额度。显示哪些窗口取决于该账号的实际读数。五小时已用 0% 时显示 100%，只有周额度时只画周环。助手可能在部分更新时一并返回旧窗口，小克会核对各窗口的采集时间。无法分辨本次更新了哪项时，等待下一次读数。重置时间由助手提供，过期窗口会自动隐藏。使用缓存时，气泡显示采集时间。五小时与本周额度由使用同一账号的设备和会话共享。
- 部分 Cage 0.2.5 客机把账号助手和它导入的 `client_runtime.py` 放在不同目录。遇到该依赖缺失错误时，小克把这两个由系统管理员拥有的原文件临时放在同一私有目录，再运行 Cage 自己的查询。查询失败时只采用当前账号目录中身份匹配、仍有效的额度缓存。[Cage 账号助手源码](https://github.com/Lee-xeo/Claude-Cage/blob/v0.2.5/internal/cage/claude-account.py)
- Token 合计包含普通输入、输出、缓存写入和缓存读取。「累计用量」从本机仍可恢复的回合记录起算，以后每有新回合就继续累计。明细最多保留 2,000 个主回合，累计值单独保存。金额优先采用会话账本的 API 等价金额差值。缺少差值时，只对已登记单价的型号按标准全球按需 Token 价格估算。区域、加速模式和工具附加费由实际账单确定。[Anthropic API 定价](https://platform.claude.com/docs/en/about-claude/pricing)
- 清单声明环境内插件 `guest` 及三项权限。`files` 用于读写客体内的额度摘要、回合统计、偏好和会话桥安装源。`commands` 用于启动挂件、播放声音和调用 Cage 账号工具。挂件通过 X11 窗口属性定位 Claude 窗口。`network` 对应 Cage 账号工具刷新当前账号额度的请求。[Cage 插件规范](https://github.com/Lee-xeo/Claude-Cage/blob/v0.2.5/docs/plugins.md)

## 来源与许可

**原创代码与对白。** 挂件、会话桥的独立实现及本版原创台词采用 MIT 许可，版权声明为 `Copyright (c) 2026 Cage Xiaoke contributors`。部分台词取材于 Claude 社区笑话、Anthropic 的物理实验和小卖部实验，具体出处见随包说明。[MIT 全文](LICENSE) · [来源说明](NOTICE.txt) · [物理实验](https://www.anthropic.com/research/vibe-physics) · [小卖部实验](https://www.anthropic.com/research/project-vend-1)

**交互与统计参考。** liangcka 的 `xiaoke-quota` 提供了点气泡翻页、普通语录防重与四项 Token 求和的设计参考。原版从本地 Claude Code 日志统计，Cage 版从本机已采集的主回合事件汇总。市场首发收录本项目的原创语录。liangcka 的原项目代码使用 PolyForm Noncommercial 1.0.0，原许可和 Required Notice 随包保留。[上游交互](https://github.com/liangcka/xiaoke-quota/blob/f1a82ff5549eadfe7d97ac1d76492178ed70a63c/app/ClaudeNiang.ps1) · [上游统计](https://github.com/liangcka/xiaoke-quota/blob/f1a82ff5549eadfe7d97ac1d76492178ed70a63c/app/Collector.ps1#L55-L87) · [上游许可副本](third-party/xiaoke-quota-LICENSE.txt)

**角色图片和动画。** 形象参考 ApprenTice（ApprenTice-Von）在 `AI-Fanworks` 中的《Claude-Chibi》，其原作参考为 ZipZipPipe 的《大 AI 与小 AI 们》。本项目参照该形象，用 ImageGen 重绘铜橙发肩胸像，制作六张透明表情图及十二帧眼睑图集。派生美术采用 **CC BY-NC-SA 4.0**，仅限非商业使用。分享时须保留署名、来源、许可及改动说明，发布改编图时须使用同一许可。[形象参考](https://github.com/ApprenTice-Von/AI-Fanworks/blob/cc5ace4aea5130d3d3ddcc1ebe087e3c7175aadc/ApprenTice/AI-Girls-and-Chibis/Claude-Chibi.png) · [画师授权](https://github.com/ApprenTice-Von/AI-Fanworks/blob/cc5ace4aea5130d3d3ddcc1ebe087e3c7175aadc/ApprenTice/AI-Girls-and-Chibis/README.md#授权说明) · [原作](https://www.bilibili.com/video/BV1tE9XBbErS/) · [完整署名](view/art/署名.txt) · [许可全文](https://creativecommons.org/licenses/by-nc-sa/4.0/)

**按压与松开音效。** 两段内置 WAV 直接取自 Slothfully_So 在 Freesound 以 **CC0 1.0** 发布的《Rubber Duck》。我们从作者条目的高品质试听中分别截取 0.299–0.537 秒和 0.574–0.682 秒，保留原速与立体声，调整音量并给两端加短淡变。按下、松开各响一声，短按时两声衔接的手感参考了 InhamiRei 的 Codex-DragonGirl。回复完成和失败各用一段独立合成的提示音。[作者与录音](https://freesound.org/people/Slothfully_So/sounds/685067/) · [Freesound 官方试听](https://cdn.freesound.org/previews/685/685067_14917920-hq.mp3) · [CC0 全文](third-party/CC0-1.0.txt) · [DragonGirl 交互参考](https://github.com/InhamiRei/Codex-DragonGirl/blob/4b8ef067ad72720257ea73736754c34df4dec4ad/src/renderer/audio.js#L179-L218)
