# Cellmate（狱友）

一个运行在环境内（`kind: "guest"`）的轻量 CLI 模型协作 MCP 插件，让 Claude Code / Claude Desktop 可以按需委派问题或工作区任务给外部或本地大模型，支持多厂商协议、可自选模型与推理强度。

> **开发初衷与适用场景**：
> - 最初用于消耗 GPT Pro 订阅每月赠送的 OpenAI API Key 额度；
> - 现为纯标准配置的多模型调度器：支持 **OpenAI（Responses / Chat Completions）、Anthropic、Google Gemini、DeepSeek、OpenRouter、本地 Ollama / vLLM / LM Studio 或任意兼容网关**；
> - 默认采用极简提示词的 [`@mariozechner/pi-coding-agent@0.73.1`](https://github.com/badlogic/pi-mono)（MIT）作为底层 CLI 后端，显著降低每轮系统提示词与缓存开销；也可针对 `anthropic-messages` 协议切换 `claude` CLI 后端。

## 暴露的 MCP 工具

| 工具 | 用途 |
| --- | --- |
| `cellmate_ask` | 委派问题或工作区任务给 CLI 后端（默认 `backend: "pi"`、默认只读工具 `read,grep,find,ls`，可显式传 `""` 禁用工具或按白名单开启 `bash,edit,write`）。同步等待 `wait_sec`（默认 `45s`，上限 `50s`），超时自动转入后台并返回 `job_id`。 |
| `cellmate_status` | 按 `job_id` 长轮询后台任务进度直到完成，或省略 `job_id` 列出活跃与近期任务。 |
| `cellmate_cancel` | 终止运行中的后台任务及其整个进程组。 |
| `cellmate_health` | 检查当前配置模式、脱敏后的端点地址、CLI 运行时可用性（本地 `pi`、`npx`、`claude`）、连通状态与活跃任务数。 |
| `cellmate_models` | 只读查询当前上游 `/models` 与自定义模型列表，支持可选 `query` 子串过滤。 |

## 插件设置说明

在插件设置页填写以下参数即可开箱即用，无需修改系统服务或安装 `root` 配置：

- **API Protocol** (`CELLMATE_PROTOCOL`)：`auto` / `openai-responses` / `openai-completions` / `anthropic-messages` / `google-generative-ai`
- **API Base URL** (`CELLMATE_BASE_URL`)：如 `https://api.openai.com/v1`、`https://api.deepseek.com/v1`、`https://openrouter.ai/api/v1`、`http://127.0.0.1:11434/v1`（不允许内嵌 `user:pass@`、`;params`、查询参数 `?key=` 或 `#fragment`）
- **API Key / Token** (`CELLMATE_API_KEY`)：加密保存的密钥；本地无鉴权服务（如 Ollama）可留空
- **Default Model** (`CELLMATE_DEFAULT_MODEL`)：默认留空；可填写默认模型 ID（如 `gpt-5.4`、`deepseek-reasoner`、`gemini-2.5-pro`），或在每次调用 `cellmate_ask` 时显式传入 `model`
- **Default Thinking Effort** (`CELLMATE_DEFAULT_EFFORT`)：`off` / `minimal` / `low` / `medium` / `high` / `xhigh`（默认 `medium`）
- **Default CLI Backend** (`CELLMATE_CLI_BACKEND`)：`pi`（默认，极简提示词、跨厂商通吃）或 `claude`（仅限 `anthropic-messages` 协议）
- **Custom Model IDs** (`CELLMATE_CUSTOM_MODELS`)：可选，逗号分隔的模型 ID，用于未开放 `/models` 接口的上游

> 若你想自建独立 `systemd` 隔离网关（如将 API Key 隔离在专用系统账户下），请参考完整源码仓库：[zsjs110110-cpu/claude-cage-cellmate](https://github.com/zsjs110110-cpu/claude-cage-cellmate)，然后将本地网关 URL 与调用令牌填入上方设置即可。

## 权限、安全边界与数据流向

- **运行位置与权限**：`kind: "guest"`，声明权限 `["files", "commands", "network"]`（默认只读工具 `read,grep,find,ls`；仅在显式请求时按严格白名单启用 `bash` / `edit` / `write`，且拒绝非白名单工具、`null` 与 `bypassPermissions`）。
- **最小化环境与密钥隔离**：
  - 子进程仅继承基础 OS 环境变量，绝不透传 `CELLMATE_API_KEY` 或无关厂商密钥。`pi` 与 `claude` 后端均使用独立 `0700` 临时配置目录（`PI_CODING_AGENT_DIR` / `CLAUDE_CONFIG_DIR` + `XDG_CONFIG_HOME`），`claude` 额外传递 `--setting-sources ""` 并拒绝在未填写 API Key 时访问非 loopback 端点（loopback 无鉴权代理则注入占位 Key `cellmate-no-auth`），防止读取宿主凭证或误扣主账号额度。
  - 显式指定 `CELLMATE_PI_BIN` / `CELLMATE_CLAUDE_BIN` 但文件不存在或不可执行时直接报错，不再静默回退 `PATH` / `npx`。
  - 权限模式白名单为 `manual` / `acceptEdits` / `dontAsk` / `plan`（已核对 Cage 环境内 `claude 2.1.330` 支持 `--permission-mode manual` 与 `--setting-sources ""`）。
  - 请求 `/models` 时禁止跨源重定向转发鉴权头，并限制响应体不超过 2 MiB。
  - 日志写入本进程独占创建的 `0700` 临时目录（单文件 `O_CREAT|O_EXCL|O_NOFOLLOW`、`0600` 权限、上限 512 KiB），并在作业淘汰或服务退出时自动清理；对日志、输出摘要、报错信息与回显 URL 统一做密钥脱敏。
  - 服务退出或收到 `SIGTERM`/`SIGINT` 及 `notifications/cancelled` 时统一终止关联进程组并清理临时目录。
- **运行时依赖与遥测**：
  - `server.py` 仅使用 Python 3 标准库，零第三方 Python 依赖。
  - 优先调用 `PATH` 中可用的 `pi`（或显式 `CELLMATE_PI_BIN`）；缺失时通过精确锁死版本回退至 `npx --yes --package @mariozechner/pi-coding-agent@0.73.1 -- pi`，并强制设置 `PI_TELEMETRY=0` 与 `PI_OFFLINE=1` 关闭遥测与启动联网检查。
- **数据流向**：仅在调用工具时与用户配置的 `API Base URL` 通信；若首次运行缺少 `pi`，由 `npx` 从 npm 官方源获取锁死版本 `@mariozechner/pi-coding-agent@0.73.1`。

## 离线测试

包内附带 `tests/test_cellmate.py`，覆盖保留词与 15 语言完整性、密钥隔离/脱敏/跨源重定向拦截、工具白名单与参数边界、JSON-RPC 异常兜底与通知语义、进程组退出清理以及 Mock E2E 测试：

```bash
python3 -m unittest discover -s tests -v
```
