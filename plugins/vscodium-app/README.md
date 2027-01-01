# VSCodium

从侧栏打开 [VSCodium](https://github.com/VSCodium/vscodium)，浏览和编辑环境里的项目文件。VSCodium 是 VS Code 的社区构建版，许可证为 MIT，原文见 [LICENSE](LICENSE)。

再次打开时会恢复上次的文件夹。其他程序修改了已打开的文件，而编辑器里没有未保存的改动时，内容会自动刷新。

## 首次使用：设置「打开文件夹」

系统文件窗口默认用来选择本机文件。要在「打开文件夹」中浏览环境里的目录，请先开启编辑器自带的选择框：

1. 按 `Ctrl + ,` 打开设置，或点击左下角齿轮，选择 Settings。
2. 在顶部搜索框输入 `simple dialog`。
3. 勾选 **Files › Simple Dialog: Enable**。

设置会自动保存，只需开启一次。之后点击 File → Open Folder，就能逐层选择环境里的文件夹，也可以直接输入路径。打开文件和另存为也会使用这个选择框。

也可以按 `Ctrl + Shift + P`，运行 `Open User Settings (JSON)`，加入以下设置：

```json
{
  "files.simpleDialog.enable": true
}
```

## 安装与更新

`resolve.py` 从 `github.com` 读取最新稳定版本和官方发布的 SHA-256，支持 amd64 和 arm64。安装包由 GitHub 跳转到 `release-assets.githubusercontent.com` 下载，校验通过后安装。系统依赖来自 Debian 软件源。

VSCodium 自带的更新检查已关闭，请使用「更新应用」获取新版本。

## 数据与联网

- 设置保存在 `~/.config/VSCodium`，扩展保存在 `~/.vscode-oss`。卸载应用不会删除它们。
- 扩展商店使用 [Open VSX](https://open-vsx.org)，浏览和安装扩展时会访问该站点。部分微软扩展不在其中。
- 登录凭据保存在应用独立的系统密钥环里。
- 插件不包含 MCP 服务，也不收集数据。扩展的联网行为由各扩展决定。
