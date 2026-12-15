# Magpie Desktop

在 Cage 侧栏打开 Magpie 原生 Linux 桌面版，在应用里管理服务商、账号和模型。支持 Cage 0.2.7 及以上，支持 Linux amd64 和 arm64。

如果已安装此前的 Magpie 网关插件，先将它更新到 `0.1.1`，打开它的 Magpie 页面点击「卸载」。确认页面显示「Magpie 命令行版已卸载」后，在 Cage 插件页移除旧插件。账号和配置保留供桌面版使用。

将 `magpie-desktop` 目录放到 Cage 配置目录下的 `plugins/`，在插件页点击「重新加载」。打开侧栏中的「Magpie Desktop」，点击「下载并安装」。

插件通过 Cage 的 `desktopApps` 安装器读取 GitHub Release 的 `release-assets.json`，下载最新版本的 `tar.gz` 并验证 SHA-256。归档包含未经修改的 Magpie 官方 Linux 桌面可执行文件、许可证和第三方声明。软件包由社区重新封装。

上游发布新版本后，[magpie-cage-desktop](https://github.com/1093244813/magpie-cage-desktop) 的定时工作流会自动校验官方文件、打包两个架构并发布 Release；插件本身不需要跟着改版本。

## 数据与网络

- 下载域名：`github.com`（GitHub Release，会重定向到 `release-assets.githubusercontent.com`）。
- 下载官方 Linux 桌面可执行文件；SHA-256 来自该 Release 的 `release-assets.json`，由 Cage 的桌面应用安装器校验。
- Magpie 只监听 `127.0.0.1` 的 `3425`（网关）和 `3430`（管理页）。
- 插件不修改 Claude Code 的配置；需要在环境里的终端自行设置 `ANTHROPIC_BASE_URL`。
- Magpie 会读取环境里已有的 Claude Code / Codex 登录作为可用账号，这与直接在环境里运行 Magpie 相同。

## 上游

- 项目：https://github.com/yetone/magpie
- 版本：跟随 GitHub 最新 Release（打包时 `0.1.6513`）
- 许可证：MIT（见 `LICENSE`）
