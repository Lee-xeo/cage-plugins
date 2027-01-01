# DBX

从侧边栏打开 [DBX](https://github.com/t8y2/dbx)，在独立窗口中浏览表、编写 SQL 和查看结果。首次打开时选择「下载并安装」。应用启动后通过「新建连接」添加数据库，也可以打开本地 SQLite 文件。

## 安装与更新

需要支持桌面应用的 Cage 0.2.1 或更高版本。解析脚本只使用环境自带的 Python 3 标准库。安装或更新时，脚本从 `github.com/t8y2/dbx` 的最新稳定发行页读取当前处理器（amd64 或 arm64）对应的 Debian 包及其 SHA-256。找不到匹配的包或唯一的校验值时，安装停止。

Cage 通过 GitHub 及其发行文件下载域名 `release-assets.githubusercontent.com` 下载并校验安装包，通过 Debian 软件源安装 GTK、WebKitGTK 等依赖。使用插件页的更新功能获取新版。插件不包含 DBX 二进制文件。

## 数据与权限

应用使用当前环境用户的默认 DBX 配置及 Linux 密钥环。连接、查询历史等数据保存在环境里。打开文件、导入或导出时，DBX 可以访问用户选择的本地文件和已共享的项目文件。

DBX 会连接用户指定的数据库，执行 SQL 时使用该连接的权限。应用检查更新时可能访问 `dl.dbxio.com` 和 GitHub。下载数据库驱动或使用 AI 服务时，还会访问相应的软件源或配置的服务商。插件本身不启动 MCP 服务，也不向助手提供数据库访问权限。

在 DBX 内[安装扩展](https://github.com/t8y2/dbx/blob/v0.6.85/apps/desktop/src/components/plugins/PluginContributionsPanel.vue#L1186-L1204)时，应用会向 `dbxio.com/api/plugins/install` 发送扩展标识和版本。通过 [DBX 扩展市场安装或更新](https://github.com/t8y2/dbx/blob/v0.6.85/apps/desktop/src/components/plugins/PluginContributionsPanel.vue#L737-L745)时还会发送操作类型和随机生成的安装标识。核对 v0.6.85 的[上报实现](https://github.com/t8y2/dbx/blob/v0.6.85/apps/desktop/src/lib/plugins/pluginMarketplace.ts#L396-L433)和调用点后，未发现可关闭这些请求的启动参数、环境变量或配置项。需要避免此类请求时，请勿在 DBX 内安装或更新扩展。

## 上游

[t8y2/dbx](https://github.com/t8y2/dbx) 使用 Apache-2.0 许可。已核对的发行版为 [v0.6.85](https://github.com/t8y2/dbx/releases/tag/v0.6.85)。上游许可和声明见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。
