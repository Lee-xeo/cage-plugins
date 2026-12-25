(() => {
  "use strict";

  const waiting = new Map();
  let nextId = 1;

  function rpc(method, params) {
    return new Promise((resolve, reject) => {
      const id = nextId++;
      waiting.set(id, { resolve, reject });
      window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
    });
  }

  window.addEventListener("message", (event) => {
    const message = event.data;
    if (event.source !== window.parent || !message || message.jsonrpc !== "2.0") return;
    if (message.method === "ui/themeChanged") {
      applyTheme(message.params);
      return;
    }
    if (message.method === "ui/visibilityChanged") {
      return;
    }
    const pending = waiting.get(message.id);
    if (!pending) return;
    waiting.delete(message.id);
    if (message.error) {
      pending.reject(new Error(message.error.message || "Request failed"));
    } else {
      pending.resolve(message.result);
    }
  });

  const COPY = {
    zh: {
      title: "隐私边界体检",
      scopePill: "离线 · 只读 · 含环境信息",
      subtitle: "核查宿主机路由、防火墙、DNS、本地客户端痕迹与 MCP 桥接边界",
      btnFull: "运行完整体检",
      btnQuick: "快速边界检查",
      btnCopy: "复制所选最小摘要",
      runningFull: "正在运行本机只读体检（路由 / 防火墙 / DNS / 客户端边界）…",
      runningQuick: "正在运行快速边界检查…",
      kpiPass: "已通过 (pass)",
      kpiPassSub: "本机观测或配置满足预期",
      kpiGap: "存在缺口 (gap)",
      kpiGapSub: "建议优先核对或补齐",
      kpiUnknown: "未知盲区 (unknown)",
      kpiUnknownSub: "离线工具无法证实，不等于通过",
      kpiHost: "宿主机语境",
      kpiHostPending: "待体检",
      kpiHostSub: "点击上方按钮运行只读检查",
      calloutTitle: "证据边界提醒：",
      calloutBody: "本面板完全离线且只读，不会修改系统配置或发送任何网络请求。外部出口 IP 信誉、运行态图形/TPM 健康度及平台地区政策固定标为 unknown，切勿将其视为已通过。",
      tabChecks: "十项三态体检",
      tabBoundary: "客户端与 MCP 边界",
      tabTriage: "网页登录分步排查",
      tabJson: "详细私有 JSON",
      filterAll: "全部",
      filterGap: "存在缺口",
      filterUnknown: "未知盲区",
      filterPass: "已通过",
      filterObserved: "本机观测",
      filterStatic: "静态配置",
      filterExternal: "外部盲区",
      emptyTitle: "尚未运行本机只读体检",
      emptyDesc: "点击“运行完整体检”一次采集宿主机路由、防火墙、DNS 与本地客户端边界；或点击“快速边界检查”在 1 秒内仅核查本机时区、客户端痕迹与 MCP 数量。",
      boundaryEmptyTitle: "暂无客户端边界数据",
      boundaryEmptyDesc: "运行“完整体检”或“快速边界检查”后，这里将展示宿主机时区/语言、本地客户端痕迹、5 项 CLI 防后台外联开关与本地 MCP 桥接统计。",
      secHostEnv: "宿主机环境与客户端痕迹",
      secCliSwitches: "CLI 5 项防后台外联开关",
      secMcpBridges: "本地 MCP 桥接与环境变量标记",
      secBoundaryNotes: "脱敏边界提醒",
      triageTitle: "网页登录卡在哪一步？",
      triageLead: "先记录首次出现提示的时间（含时区）、使用的客户端和提示原文；时间不详时明确记为“未知”。",
      btnCopyTriage: "复制排查模板",
      shareTitle: "手动分享最小摘要",
      shareLead: "勾选需要分享的检查项，预览后手动复制。摘要仅包含固定检查名称、状态和证据层级，不含原始详情、时区、语言、数量、客户端痕迹或时间戳。",
      shareSelection: "选择要分享的检查项",
      shareEmpty: "运行完整体检后可选择检查项。快速检查的环境详情不会进入摘要。",
      shareQuick: "快速边界检查已在本页取得结果；环境详情已从此摘要省略。运行完整体检后可选择检查状态。",
      shareNone: "未选择检查项。",
      shareNote: "unknown 表示证据不足，不等于通过。摘要仍可能透露所选检查的状态，请审阅后分享。",
      unknownTier: "证据层级未知",
      visibilityNote: "详细工具的 app-only 可见性依赖宿主应用执行元数据约束，不是服务器认证；直接 MCP 客户端仍可调用。页面不会自动发送模型消息，宿主应用的工具传输与日志策略仍由宿主控制。",
      jsonTitle: "详细私有观测数据",
      jsonLead: "此视图仍含时区、语言、客户端痕迹和数量等环境信息。复制会将完整报告写入剪贴板；请审阅后仅向预期接收方分享。",
      btnCopyJson: "复制详细私有 JSON",
      copiedSummary: "已复制所选最小摘要",
      copiedJson: "已复制详细私有 JSON，请审阅后分享",
      jsonTooLarge: "完整 JSON 超过宿主剪贴板 64 KiB 字符上限，未复制或截断。完整内容仍显示在 JSON 视图中；可审阅并选择所需内容，或使用最小摘要。",
      copiedTriage: "已复制网页登录分步记录模板",
      btnLoadTriage: "同步核查清单",
      syncedTriage: "已从后端同步排查清单",
      jsonPrivateNote: "报告只保留在本页当前会话中，不通过页面状态保存；旧版保存的报告不再恢复。重新打开页面后请重新采集。",
      footMeta: "Privacy Boundary Audit v0.1.2 · MIT · 100% 离线只读",
      notCollected: "尚未采集",
      lastCollected: (ts) => `最近采集：${ts}`,
      noMatches: "当前筛选条件下没有匹配项。",
      quickOnlyNotice: "当前展示为“快速边界检查”结果；如需十项网络/防火墙/DNS 三态摘要，请点击“运行完整体检”。",
      statusLabels: { pass: "已通过", gap: "存在缺口", unknown: "未知盲区" },
      tierLabels: {
        observed_local: "本机观测",
        static_config: "静态配置",
        external_blind_spot: "外部盲区",
      },
      checkLabels: {
        network_collector: "本机网络与系统观测采集",
        routing_and_ipv6_surface: "默认路由与 IPv6 暴露面",
        system_dns_observations: "系统 DNS 与加密传输观测",
        firewall_and_fail_closed: "防火墙默认出站与断线兜底",
        host_client_boundary: "宿主机原生客户端边界",
        cli_anti_telemetry_switches: "CLI 防后台外联开关",
        local_mcp_host_bridges: "本地 MCP 与宿主机桥接工具",
        claude_local_data_audit: "本地 Claude 数据脱敏盘点",
        exit_ip_reputation: "出口 IP 历史信誉与代理库标记",
        runtime_environment_and_policy_boundaries: "运行态图形 / TPM 健康度与平台合规边界",
      },
      yes: "已检测到 / 已启用",
      no: "未检测到 / 未启用",
      enabled: "已开启",
      disabled: "未开启",
      publicSafeTitle: "公开反馈可保留",
      keepPrivateTitle: "切勿公开（仅留本地或官方支持）",
      kv: {
        platform: "操作系统",
        timezone: "宿主机时区",
        locale: "宿主机语言",
        cliDir: "CLI 配置目录",
        cliState: "CLI 状态文件",
        desktopData: "桌面端数据目录",
        desktopMsix: "Windows MSIX 包",
        desktopMcp: "桌面端 MCP 数量",
        cliMcp: "CLI MCP 数量",
        localProcesses: "已观测本地进程配置",
        remoteServers: "已观测远程传输配置",
        unknownTransports: "传输方式未知",
        mcpCoverage: "MCP 检查范围",
        mcpCoverageNote: "有限范围；数量是配置条目，不证明批准或运行。未检查范围可能另有配置，详见详细私有 JSON。",
        baseUrl: "ANTHROPIC_BASE_URL",
        configDir: "CLAUDE_CONFIG_DIR",
        proxyEnv: "HTTP(S)/ALL_PROXY",
      },
    },
    en: {
      title: "Privacy Boundary Audit",
      scopePill: "Offline · Read-Only · Environment Data",
      subtitle: "Audit host routes, firewall defaults, DNS, local client footprints, and local MCP bridge counts",
      btnFull: "Run Full Audit",
      btnQuick: "Quick Boundary Check",
      btnCopy: "Copy Selected Minimal Summary",
      runningFull: "Running offline read-only host audit (routes / firewall / DNS / client boundary)…",
      runningQuick: "Running fast host boundary check…",
      kpiPass: "Passed (pass)",
      kpiPassSub: "Observed local checks met expectations",
      kpiGap: "Gaps (gap)",
      kpiGapSub: "Review or tighten recommended",
      kpiUnknown: "Unknown (unknown)",
      kpiUnknownSub: "Unverifiable offline — not a pass",
      kpiHost: "Host Context",
      kpiHostPending: "Not scanned",
      kpiHostSub: "Run an offline read-only audit above",
      calloutTitle: "Evidence Boundary Notice: ",
      calloutBody: "This panel runs 100% offline and read-only. External exit IP reputation, runtime graphics/TPM health, and provider regional policies are always marked unknown and must never be read as pass.",
      tabChecks: "10 Tri-State Checks",
      tabBoundary: "Client & MCP Boundary",
      tabTriage: "Web Login Triage",
      tabJson: "Detailed Private JSON",
      filterAll: "All",
      filterGap: "Gaps",
      filterUnknown: "Unknown",
      filterPass: "Passed",
      filterObserved: "Observed Local",
      filterStatic: "Static Config",
      filterExternal: "External Blind Spot",
      emptyTitle: "No local audit run yet",
      emptyDesc: "Click 'Run Full Audit' to inspect host routes, firewall, DNS, and client boundaries, or 'Quick Boundary Check' for a sub-second check of timezone, footprints, CLI flags, and MCP counts.",
      boundaryEmptyTitle: "No client boundary data yet",
      boundaryEmptyDesc: "Run either audit action above to inspect host timezone/locale, native client footprints, the 5 CLI anti-telemetry switches, and local MCP bridge counts.",
      secHostEnv: "Host Context & Client Footprints",
      secCliSwitches: "5 CLI Anti-Telemetry Switches",
      secMcpBridges: "Local MCP Bridges & Env Flags",
      secBoundaryNotes: "Redacted Boundary Notes",
      triageTitle: "Where did web login stall?",
      triageLead: "Record first-seen timestamp (with timezone), client used, and exact message text first. Write 'unknown' if timing is uncertain.",
      btnCopyTriage: "Copy Triage Template",
      shareTitle: "Manually Share a Minimal Summary",
      shareLead: "Select checks, review the preview, then manually copy. The summary includes only fixed check labels, statuses, and evidence tiers. Raw details, timezone, locale, counts, client footprints, and timestamps are omitted.",
      shareSelection: "Select checks to share",
      shareEmpty: "Run the full audit to select checks. Quick-check environment details are excluded from the summary.",
      shareQuick: "A quick boundary result is available on this page; environment details are omitted from this summary. Run the full audit to select check statuses.",
      shareNone: "No checks selected.",
      shareNote: "unknown means insufficient evidence, not pass. The summary still reveals selected check statuses; review before sharing.",
      unknownTier: "Unknown evidence tier",
      visibilityNote: "The host must honor app-only visibility metadata for detailed tools. This is not server authentication; direct MCP clients can still call them. This page never sends model messages automatically; tool transport and logging remain controlled by the host.",
      jsonTitle: "Detailed Private Observation JSON",
      jsonLead: "This view still contains environment information such as timezone, locale, client footprints, and counts. Copying places the complete report on the clipboard; review it and share only with intended recipients.",
      btnCopyJson: "Copy Detailed Private JSON",
      copiedSummary: "Selected minimal summary copied",
      copiedJson: "Detailed private JSON copied; review before sharing",
      jsonTooLarge: "The complete JSON exceeds the host clipboard limit of 64 KiB characters. Nothing was copied or truncated. The full report remains visible in the JSON view; review and select the needed content or use the minimal summary.",
      copiedTriage: "Web login triage template copied",
      btnLoadTriage: "Sync Checklist",
      syncedTriage: "Synced triage checklist from server",
      jsonPrivateNote: "Reports remain in this page session and are not saved in page state. Reports saved by older versions are no longer restored. Run collection again after reopening.",
      footMeta: "Privacy Boundary Audit v0.1.2 · MIT · 100% Offline Read-Only",
      notCollected: "Not collected yet",
      lastCollected: (ts) => `Last collected: ${ts}`,
      noMatches: "No checks match the current filter.",
      quickOnlyNotice: "Showing fast boundary audit only. Click 'Run Full Audit' to evaluate all 10 network, firewall, DNS, and boundary checks.",
      statusLabels: { pass: "Pass", gap: "Gap", unknown: "Unknown" },
      tierLabels: {
        observed_local: "Observed Local",
        static_config: "Static Config",
        external_blind_spot: "External Blind Spot",
      },
      checkLabels: {
        network_collector: "Network and system observations",
        routing_and_ipv6_surface: "Default routes and IPv6 surface",
        system_dns_observations: "System DNS and encrypted transport observations",
        firewall_and_fail_closed: "Firewall outbound defaults and disconnect fallback",
        host_client_boundary: "Native host client boundary",
        cli_anti_telemetry_switches: "CLI background-traffic switches",
        local_mcp_host_bridges: "Local MCP and host bridge tools",
        claude_local_data_audit: "Local Claude data inventory",
        exit_ip_reputation: "Exit IP reputation and proxy classification",
        runtime_environment_and_policy_boundaries: "Runtime graphics, TPM, and provider policy boundaries",
      },
      yes: "Present / Set",
      no: "Absent / Unset",
      enabled: "Enabled",
      disabled: "Not set",
      publicSafeTitle: "Safe for public reports",
      keepPrivateTitle: "Keep private (device or official support only)",
      kv: {
        platform: "Host OS",
        timezone: "Host Timezone",
        locale: "Host Locale",
        cliDir: "CLI Config Dir",
        cliState: "CLI State File",
        desktopData: "Desktop Data Dir",
        desktopMsix: "Windows MSIX Package",
        desktopMcp: "Desktop MCP Servers",
        cliMcp: "CLI MCP Servers",
        localProcesses: "Observed local process entries",
        remoteServers: "Observed remote transport entries",
        unknownTransports: "Unknown transport entries",
        mcpCoverage: "MCP Inspection Coverage",
        mcpCoverageNote: "Partial coverage; counts describe configuration entries, not approval or execution. Uninspected scopes may contain more entries; see Detailed Private JSON.",
        baseUrl: "ANTHROPIC_BASE_URL",
        configDir: "CLAUDE_CONFIG_DIR",
        proxyEnv: "HTTP(S)/ALL_PROXY",
      },
    },
  };

  const DEFAULT_TRIAGE = {
    stages: [
      {
        id: "widget_load",
        titleZh: "验证框空白或加载失败",
        titleEn: "Challenge widget blank or failed to load",
        observeZh: [
          "记录浏览器版本、首次出现时间（含时区）以及页面实际显示的错误码。",
          "对照示例：Turnstile 错误码 200500 表示验证框未能加载，可排查该页对 challenges.cloudflare.com 的组件请求是否被拦截或超时。",
        ],
        observe: [
          "Record browser version, first-seen timestamp with timezone, and exact page error code.",
          "Reference example: Turnstile 200500 indicates widget iframe load failure; inspect whether requests to challenges.cloudflare.com were blocked.",
        ],
      },
      {
        id: "challenge_loop",
        titleZh: "手动完成后反复回到验证框",
        titleEn: "Returns to challenge repeatedly after manual completion",
        observeZh: [
          "保持同一网络出口与同一页面，分别在普通浏览器和隔离浏览器中各手动测试一次，分别记录时间、结果、错误码与 Ray ID。",
          "若现象仅在单一配置中复现，优先排查扩展、脚本加载、缓存和连接稳定性；无痕窗口可用于排查扩展或缓存干扰。",
        ],
        observe: [
          "Test once manually in a standard browser and once in the isolated browser over the same egress; record timestamps, outcomes, error codes, and Ray IDs.",
          "If it reproduces only in one profile, check extensions, script blockers, cache, and connection stability.",
        ],
      },
      {
        id: "post_challenge",
        titleZh: "验证通过后返回站点才出现限制提示",
        titleEn: "Site notice appears only after challenge succeeds",
        observeZh: [
          "单独记录站点提示或邮件原文以及首次可见时间（含时区），与人机验证日志分开归档。",
          "明确区分“要求补充验证”“提示地区不可用”与“收到停用邮件”；同时留存最近一次已知正常使用时间。",
        ],
        observe: [
          "Record exact site notice or email text and first-seen timestamp separately from challenge logs.",
          "Distinguish extra verification prompts, unsupported-region notices, and suspension emails.",
        ],
      },
    ],
    redaction: {
      publicSafeZh: ["客户端版本号与操作系统平台", "脱敏后的提示原文与相对时间差", "不关联账号标识的页面错误码"],
      publicSafe: ["Client versions and OS platform", "Redacted notices and relative timestamps", "Error codes without account identifiers"],
      keepPrivateZh: ["完整 Ray ID（仅提供给对应站点官方支持）", "登录链接、验证码、会话 Cookie 与账号邮箱", "代理订阅链接、节点凭据及本机用户名/路径"],
      keepPrivate: ["Full Ray IDs (site support only)", "Sign-in links, verification codes, cookies, and account emails", "Proxy subscriptions, node credentials, and local paths"],
    },
  };

  let lang = "zh";
  let copy = COPY.zh;
  let activeTab = "checks";
  let activeFilter = "all";
  let fullReport = null;
  let boundaryData = null;
  let triageData = DEFAULT_TRIAGE;
  let triageLoadedFromServer = false;
  let lastTimestamp = "";
  let busy = false;
  const VIEW_STATE_VERSION = 2;
  const COPY_LIMIT = 65536;
  const TAB_NAMES = ["checks", "boundary", "triage", "json"];
  const FILTER_NAMES = ["all", "gap", "unknown", "pass", "observed_local", "static_config", "external_blind_spot"];
  const SHARE_CHECK_IDS = new Set(Object.keys(COPY.zh.checkLabels));
  const SHARE_TIERS = new Set(Object.keys(COPY.zh.tierLabels));
  const selectedCheckIds = new Set(SHARE_CHECK_IDS);
  const appliedTokenKeys = new Set();

  const byId = (id) => document.getElementById(id);

  function formatUtcOffset(hours) {
    if (typeof hours !== "number" || !Number.isFinite(hours)) return "UTC";
    return `UTC${hours >= 0 ? "+" : ""}${hours}`;
  }

  function applyTheme(theme) {
    const rootStyle = document.documentElement.style;
    for (const prop of appliedTokenKeys) {
      rootStyle.removeProperty(prop);
    }
    appliedTokenKeys.clear();
    const scheme = theme && theme.scheme === "dark" ? "dark" : "light";
    document.documentElement.dataset.scheme = scheme;
    const tokens = theme && theme.tokens && typeof theme.tokens === "object" ? theme.tokens : null;
    if (!tokens) return;
    for (const [key, value] of Object.entries(tokens)) {
      if (typeof value === "string" && value.trim()) {
        const prop = `--${key}`;
        rootStyle.setProperty(prop, value.trim());
        appliedTokenKeys.add(prop);
      }
    }
  }

  function applyLocale(locale) {
    const raw = String(locale || "zh-CN").toLowerCase();
    lang = raw.startsWith("zh") ? "zh" : "en";
    copy = COPY[lang];
    document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
    byId("ui-title").textContent = copy.title;
    byId("ui-scope-pill").textContent = copy.scopePill;
    byId("ui-subtitle").textContent = copy.subtitle;
    byId("btn-full-audit").textContent = copy.btnFull;
    byId("btn-quick-audit").textContent = copy.btnQuick;
    byId("btn-copy-summary").textContent = copy.btnCopy;
    byId("kpi-pass-label").textContent = copy.kpiPass;
    byId("kpi-pass-sub").textContent = copy.kpiPassSub;
    byId("kpi-gap-label").textContent = copy.kpiGap;
    byId("kpi-gap-sub").textContent = copy.kpiGapSub;
    byId("kpi-unknown-label").textContent = copy.kpiUnknown;
    byId("kpi-unknown-sub").textContent = copy.kpiUnknownSub;
    byId("kpi-host-label").textContent = copy.kpiHost;
    byId("callout-title").textContent = copy.calloutTitle;
    byId("callout-body").textContent = copy.calloutBody;
    byId("tab-checks").textContent = copy.tabChecks;
    byId("tab-boundary").textContent = copy.tabBoundary;
    byId("tab-triage").textContent = copy.tabTriage;
    byId("tab-json").textContent = copy.tabJson;
    byId("filter-all").textContent = copy.filterAll;
    byId("filter-gap").textContent = copy.filterGap;
    byId("filter-unknown").textContent = copy.filterUnknown;
    byId("filter-pass").textContent = copy.filterPass;
    byId("filter-observed").textContent = copy.filterObserved;
    byId("filter-static").textContent = copy.filterStatic;
    byId("filter-external").textContent = copy.filterExternal;
    byId("empty-title").textContent = copy.emptyTitle;
    byId("empty-desc").textContent = copy.emptyDesc;
    byId("boundary-empty-title").textContent = copy.boundaryEmptyTitle;
    byId("boundary-empty-desc").textContent = copy.boundaryEmptyDesc;
    byId("sec-host-env").textContent = copy.secHostEnv;
    byId("sec-cli-switches").textContent = copy.secCliSwitches;
    byId("sec-mcp-bridges").textContent = copy.secMcpBridges;
    byId("sec-boundary-notes").textContent = copy.secBoundaryNotes;
    byId("triage-title").textContent = copy.triageTitle;
    byId("triage-lead").textContent = copy.triageLead;
    byId("btn-load-triage").textContent = copy.btnLoadTriage;
    byId("btn-copy-triage").textContent = copy.btnCopyTriage;
    byId("share-title").textContent = copy.shareTitle;
    byId("share-lead").textContent = copy.shareLead;
    byId("share-selection-label").textContent = copy.shareSelection;
    byId("visibility-note").textContent = copy.visibilityNote;
    byId("json-title").textContent = copy.jsonTitle;
    byId("json-lead").textContent = copy.jsonLead;
    byId("btn-copy-json").textContent = copy.btnCopyJson;
    byId("foot-meta").textContent = copy.footMeta;
  }

  function showBanner(text, kind = "info") {
    const banner = byId("status-banner");
    if (!text) {
      banner.hidden = true;
      banner.textContent = "";
      return;
    }
    banner.hidden = false;
    banner.className = `banner banner-${kind}`;
    banner.textContent = text;
  }

  function setBusy(state, message) {
    busy = state;
    byId("btn-full-audit").disabled = state;
    byId("btn-quick-audit").disabled = state;
    if (state) {
      showBanner(message, "info");
    }
  }

  function parseToolPayload(result) {
    if (!result || typeof result !== "object") {
      throw new Error("Empty tool response");
    }
    if (result.isError) {
      const msg = (result.content && result.content[0] && result.content[0].text) || "Tool call failed";
      throw new Error(msg);
    }
    if (result.structuredContent && typeof result.structuredContent === "object") {
      return result.structuredContent;
    }
    const text = result.content && result.content[0] && result.content[0].text;
    if (typeof text === "string" && text.trim()) {
      return JSON.parse(text);
    }
    throw new Error("Missing JSON content in tool response");
  }

  function persistState() {
    rpc("ui/setState", {
      state: { viewStateVersion: VIEW_STATE_VERSION, activeTab, activeFilter },
    }).catch(() => {});
  }

  function renderKpis() {
    const summary = fullReport && fullReport.summary;
    const counts = summary && summary.counts;
    byId("kpi-pass").textContent = counts ? String(counts.pass ?? 0) : "—";
    byId("kpi-gap").textContent = counts ? String(counts.gap ?? 0) : "—";
    byId("kpi-unknown").textContent = counts ? String(counts.unknown ?? 0) : "—";

    const host = boundaryData && boundaryData.hostEnvironment;
    if (host) {
      const offset = typeof host.utcOffsetHours === "number" ? formatUtcOffset(host.utcOffsetHours) : "";
      byId("kpi-host").textContent = `${boundaryData.platform || ""} · ${host.timezoneName || "unknown"}`;
      byId("kpi-host-sub").textContent = `${offset} · ${host.detectedLocale || "unknown"}`;
    } else {
      byId("kpi-host").textContent = copy.kpiHostPending;
      byId("kpi-host-sub").textContent = copy.kpiHostSub;
    }

    byId("btn-copy-json").disabled = !(fullReport || boundaryData);
    byId("foot-timestamp").textContent = lastTimestamp ? copy.lastCollected(lastTimestamp) : copy.notCollected;
  }

  function reportChecks() {
    const checks = fullReport && fullReport.summary && Array.isArray(fullReport.summary.checks)
      ? fullReport.summary.checks
      : [];
    return checks.filter((item) => item && typeof item === "object" && !Array.isArray(item));
  }

  function renderChecks() {
    const checks = reportChecks();
    const listEl = byId("checks-list");
    const emptyEl = byId("checks-empty");

    if (!checks.length) {
      listEl.hidden = true;
      emptyEl.hidden = false;
      byId("empty-desc").textContent = boundaryData ? copy.quickOnlyNotice : copy.emptyDesc;
      return;
    }

    emptyEl.hidden = true;
    listEl.hidden = false;
    listEl.textContent = "";

    const filtered = checks.filter((item) => {
      if (activeFilter === "all") return true;
      if (activeFilter === "pass" || activeFilter === "gap" || activeFilter === "unknown") {
        return item.status === activeFilter;
      }
      return item.evidenceTier === activeFilter;
    });

    if (!filtered.length) {
      const note = document.createElement("p");
      note.className = "muted";
      note.textContent = copy.noMatches;
      listEl.appendChild(note);
      return;
    }

    for (const item of filtered) {
      const row = document.createElement("article");
      row.className = `check-row status-${item.status || "unknown"}`;

      const head = document.createElement("div");
      head.className = "check-head";

      const title = document.createElement("span");
      title.className = "check-title";
      title.textContent = (lang === "zh" && copy.checkLabels[item.id]) || item.title || item.id;

      const badges = document.createElement("div");
      badges.className = "check-badges";

      const statusBadge = document.createElement("span");
      statusBadge.className = `badge badge-${item.status || "unknown"}`;
      statusBadge.textContent = copy.statusLabels[item.status] || item.status || "unknown";

      const tierBadge = document.createElement("span");
      tierBadge.className = "badge badge-neutral";
      tierBadge.textContent = copy.tierLabels[item.evidenceTier] || item.evidenceTier || "";

      badges.appendChild(statusBadge);
      if (tierBadge.textContent) badges.appendChild(tierBadge);
      head.appendChild(title);
      head.appendChild(badges);

      const detail = document.createElement("p");
      detail.className = "check-detail";
      detail.textContent = item.detail || "";

      row.appendChild(head);
      row.appendChild(detail);
      listEl.appendChild(row);
    }
  }

  function addKv(dl, key, value) {
    const dt = document.createElement("dt");
    dt.textContent = key;
    const dd = document.createElement("dd");
    dd.textContent = value;
    dl.appendChild(dt);
    dl.appendChild(dd);
  }

  function renderBoundary() {
    const emptyEl = byId("boundary-empty");
    const contentEl = byId("boundary-content");
    if (!boundaryData) {
      emptyEl.hidden = false;
      contentEl.hidden = true;
      return;
    }
    emptyEl.hidden = true;
    contentEl.hidden = false;

    const host = boundaryData.hostEnvironment || {};
    const footprints = boundaryData.localClientFootprints || {};
    const flags = boundaryData.cliAntiTelemetryFlags || {};
    const mcp = boundaryData.localMcpBridges || {};
    const envFlags = boundaryData.environmentVariableFlags || {};

    const kvHost = byId("kv-host-env");
    kvHost.textContent = "";
    const offset = typeof host.utcOffsetHours === "number"
      ? ` (UTC${host.utcOffsetHours >= 0 ? "+" : ""}${host.utcOffsetHours})`
      : "";
    addKv(kvHost, copy.kv.platform, boundaryData.platform || "unknown");
    addKv(kvHost, copy.kv.timezone, `${host.timezoneName || "unknown"}${offset}`);
    addKv(kvHost, copy.kv.locale, host.detectedLocale || "unknown");
    addKv(kvHost, copy.kv.cliDir, footprints.claudeCliConfigDirPresent ? copy.yes : copy.no);
    addKv(kvHost, copy.kv.cliState, footprints.claudeCliStateFilePresent ? copy.yes : copy.no);
    addKv(kvHost, copy.kv.desktopData, footprints.claudeDesktopDataPresent ? copy.yes : copy.no);
    addKv(kvHost, copy.kv.desktopMsix, footprints.claudeDesktopMsixPresent ? copy.yes : copy.no);

    const swList = byId("cli-switch-list");
    swList.textContent = "";
    const switchKeys = [
      "DISABLE_TELEMETRY",
      "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
      "DISABLE_ERROR_REPORTING",
      "DISABLE_AUTOUPDATER",
      "DISABLE_GROWTHBOOK",
    ];
    for (const key of switchKeys) {
      const rawState = flags[`${key}_enabled`];
      const enabled = rawState === true;
      const undetermined = rawState === null;
      const row = document.createElement("div");
      row.className = "switch-row";
      const keyEl = document.createElement("span");
      keyEl.className = "switch-key";
      keyEl.textContent = key;
      const badge = document.createElement("span");
      badge.className = `badge ${enabled ? "badge-pass" : "badge-unknown"}`;
      badge.textContent = enabled ? copy.enabled : (undetermined ? copy.statusLabels.unknown : copy.disabled);
      row.appendChild(keyEl);
      row.appendChild(badge);
      swList.appendChild(row);
    }

    const kvMcp = byId("kv-mcp-env");
    kvMcp.textContent = "";
    addKv(kvMcp, copy.kv.desktopMcp, String(mcp.claudeDesktopMcpServerCount ?? copy.statusLabels.unknown));
    addKv(kvMcp, copy.kv.cliMcp, String(mcp.claudeCliMcpServerCount ?? copy.statusLabels.unknown));
    for (const [prefix, label] of [
      ["claudeDesktopMcp", copy.kv.desktopMcp],
      ["claudeCliMcp", copy.kv.cliMcp],
    ]) {
      addKv(kvMcp, `${label} · ${copy.kv.localProcesses}`, String(mcp[`${prefix}LocalProcessCount`] ?? copy.statusLabels.unknown));
      addKv(kvMcp, `${label} · ${copy.kv.remoteServers}`, String(mcp[`${prefix}RemoteServerCount`] ?? copy.statusLabels.unknown));
      addKv(kvMcp, `${label} · ${copy.kv.unknownTransports}`, String(mcp[`${prefix}UnknownTransportCount`] ?? copy.statusLabels.unknown));
    }
    addKv(kvMcp, copy.kv.mcpCoverage, copy.kv.mcpCoverageNote);
    addKv(kvMcp, copy.kv.baseUrl, envFlags.ANTHROPIC_BASE_URL_set ? copy.yes : copy.no);
    addKv(kvMcp, copy.kv.configDir, envFlags.CLAUDE_CONFIG_DIR_set ? copy.yes : copy.no);
    const anyProxy = Boolean(envFlags.HTTP_PROXY_set || envFlags.HTTPS_PROXY_set || envFlags.ALL_PROXY_set);
    addKv(kvMcp, copy.kv.proxyEnv, anyProxy ? copy.yes : copy.no);

    const notesEl = byId("boundary-notes");
    notesEl.textContent = "";
    const notes = Array.isArray(boundaryData.boundaryNotes) ? boundaryData.boundaryNotes : [];
    for (const note of notes) {
      const item = document.createElement("li");
      item.textContent = note;
      notesEl.appendChild(item);
    }
  }

  function renderTriage() {
    const stagesEl = byId("triage-stages");
    stagesEl.textContent = "";
    const stages = (triageData && triageData.stages) || DEFAULT_TRIAGE.stages;
    for (const stage of stages) {
      const details = document.createElement("details");
      details.className = "triage-step";
      details.open = true;
      const summary = document.createElement("summary");
      summary.textContent = lang === "zh" ? (stage.titleZh || stage.titleEn) : (stage.titleEn || stage.titleZh);
      const list = document.createElement("ul");
      const items = lang === "zh" ? (stage.observeZh || stage.observe || []) : (stage.observe || stage.observeZh || []);
      for (const line of items) {
        const li = document.createElement("li");
        li.textContent = line;
        list.appendChild(li);
      }
      details.appendChild(summary);
      details.appendChild(list);
      stagesEl.appendChild(details);
    }

    const redEl = byId("triage-redaction");
    redEl.textContent = "";
    const red = (triageData && triageData.redaction) || DEFAULT_TRIAGE.redaction;
    const boxes = [
      {
        title: copy.publicSafeTitle,
        items: lang === "zh" ? (red.publicSafeZh || red.publicSafe || []) : (red.publicSafe || red.publicSafeZh || []),
      },
      {
        title: copy.keepPrivateTitle,
        items: lang === "zh" ? (red.keepPrivateZh || red.keepPrivate || []) : (red.keepPrivate || red.keepPrivateZh || []),
      },
    ];
    for (const box of boxes) {
      const div = document.createElement("div");
      div.className = "redaction-box";
      const heading = document.createElement("h4");
      heading.textContent = box.title;
      const list = document.createElement("ul");
      for (const item of box.items) {
        const li = document.createElement("li");
        li.textContent = item;
        list.appendChild(li);
      }
      div.appendChild(heading);
      div.appendChild(list);
      redEl.appendChild(div);
    }
  }

  function renderJson() {
    const noteEl = byId("json-compact-note");
    noteEl.hidden = false;
    noteEl.textContent = copy.jsonPrivateNote;
    const payload = fullReport || boundaryData || {};
    byId("json-output").textContent = JSON.stringify(payload, null, 2);
  }

  function sharingChecks() {
    const seen = new Set();
    return reportChecks().filter((item) => {
      if (!SHARE_CHECK_IDS.has(item.id) || seen.has(item.id)) return false;
      seen.add(item.id);
      return true;
    }).map((item) => ({
      id: item.id,
      status: ["pass", "gap", "unknown"].includes(item.status) ? item.status : "unknown",
      evidenceTier: SHARE_TIERS.has(item.evidenceTier) ? item.evidenceTier : null,
    }));
  }

  function renderSharePreview() {
    byId("share-preview").textContent = buildMarkdownSummary();
    byId("btn-copy-summary").disabled = !(fullReport || boundaryData);
  }

  function renderSharing() {
    const options = byId("share-options");
    options.textContent = "";
    const checks = sharingChecks();
    if (!checks.length) {
      const note = document.createElement("p");
      note.className = "muted";
      note.textContent = copy.shareEmpty;
      options.appendChild(note);
    }
    for (const item of checks) {
      const label = document.createElement("label");
      label.className = "switch-row";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.id = `share-${item.id}`;
      checkbox.checked = selectedCheckIds.has(item.id);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) selectedCheckIds.add(item.id);
        else selectedCheckIds.delete(item.id);
        renderSharePreview();
      });
      const caption = document.createElement("span");
      caption.textContent = copy.checkLabels[item.id];
      label.appendChild(checkbox);
      label.appendChild(caption);
      options.appendChild(label);
    }
    renderSharePreview();
  }

  function renderAll() {
    byId("btn-copy-summary").disabled = true;
    renderKpis();
    renderChecks();
    renderBoundary();
    renderTriage();
    renderJson();
    renderSharing();
  }

  function syncTabUI(tabName) {
    activeTab = tabName;
    for (const btn of document.querySelectorAll(".tab")) {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    }
    for (const panel of document.querySelectorAll(".panel")) {
      panel.hidden = panel.id !== `panel-${tabName}`;
    }
  }

  function switchTab(tabName) {
    syncTabUI(tabName);
    if (tabName === "triage" && !triageLoadedFromServer) {
      loadTriageFromServer(false);
    }
    persistState();
  }

  function syncFilterUI(filterName) {
    activeFilter = filterName;
    for (const chip of document.querySelectorAll(".chip")) {
      chip.classList.toggle("is-active", chip.dataset.filter === filterName);
    }
    renderChecks();
  }

  function setFilter(filterName) {
    syncFilterUI(filterName);
    persistState();
  }

  function buildMarkdownSummary() {
    const lines = [`# ${copy.title} — ${copy.shareTitle}`, ""];
    const checks = sharingChecks().filter((item) => selectedCheckIds.has(item.id));
    if (checks.length) {
      for (const item of checks) {
        const tier = copy.tierLabels[item.evidenceTier] || copy.unknownTier;
        lines.push(`- [${item.status.toUpperCase()} | ${tier}] ${copy.checkLabels[item.id]}`);
      }
    } else if (boundaryData) {
      lines.push(fullReport ? copy.shareNone : copy.shareQuick);
    } else {
      lines.push(copy.shareNone);
    }
    lines.push("");
    lines.push(`> ${copy.shareNote}`);
    return lines.join("\n");
  }

  function buildTriageTemplate() {
    return [
      "# Web Login Failure Triage Record (Redacted)",
      "- First-seen time (with timezone, or 'unknown'): ",
      "- Client & version: ",
      "- Last-known normal usage time: ",
      "- Stage (widget_load / challenge_loop / post_challenge): ",
      "- Exact error code / redacted notice text: ",
      "- Same-egress comparison in another supported browser: ",
      "- Notes (keep full Ray ID, sign-in links, cookies, and emails private): ",
    ].join("\n");
  }

  async function runFullAudit() {
    if (busy) return;
    setBusy(true, copy.runningFull);
    try {
      const res = await rpc("tools/call", { name: "privacy_boundary_report", arguments: {} });
      const data = parseToolPayload(res);
      fullReport = data;
      if (data.clientBoundary && data.clientBoundary.status === "collected" && data.clientBoundary.data) {
        boundaryData = data.clientBoundary.data;
      }
      lastTimestamp = data.generatedAtUtc || new Date().toISOString();
      showBanner("");
      renderAll();
      persistState();
    } catch (err) {
      showBanner(String(err.message || err), "error");
    } finally {
      setBusy(false, "");
    }
  }

  async function runQuickAudit() {
    if (busy) return;
    setBusy(true, copy.runningQuick);
    try {
      const res = await rpc("tools/call", { name: "privacy_client_boundary", arguments: {} });
      const data = parseToolPayload(res);
      boundaryData = data;
      lastTimestamp = new Date().toISOString();
      showBanner("");
      if (!fullReport) syncTabUI("boundary");
      renderAll();
      persistState();
    } catch (err) {
      showBanner(String(err.message || err), "error");
    } finally {
      setBusy(false, "");
    }
  }

  async function loadTriageFromServer(notifyUser) {
    try {
      const res = await rpc("tools/call", { name: "privacy_web_login_triage", arguments: { stage: "all" } });
      const data = parseToolPayload(res);
      if (data && Array.isArray(data.stages)) {
        triageData = data;
        triageLoadedFromServer = true;
        renderTriage();
        if (notifyUser) {
          await rpc("ui/notify", { message: copy.syncedTriage, tone: "info" });
        }
      }
    } catch (err) {
      if (notifyUser) {
        showBanner(String(err.message || err), "error");
      }
    }
  }

  function buildClipboardJsonText() {
    const payload = fullReport || boundaryData || {};
    const pretty = JSON.stringify(payload, null, 2);
    if (pretty.length <= 60000) {
      return pretty;
    }
    const minified = JSON.stringify(payload);
    if (minified.length > COPY_LIMIT) {
      showBanner(copy.jsonTooLarge, "error");
      return null;
    }
    return minified;
  }

  async function copyText(text, successMsg) {
    try {
      await rpc("ui/copy", { text });
      await rpc("ui/notify", { message: successMsg, tone: "info" });
    } catch (err) {
      showBanner(String(err.message || err), "error");
    }
  }

  byId("btn-full-audit").addEventListener("click", runFullAudit);
  byId("btn-quick-audit").addEventListener("click", runQuickAudit);
  byId("btn-copy-summary").addEventListener("click", () => copyText(byId("share-preview").textContent, copy.copiedSummary));
  byId("btn-copy-json").addEventListener("click", () => {
    const text = buildClipboardJsonText();
    if (text !== null) return copyText(text, copy.copiedJson);
  });
  byId("btn-load-triage").addEventListener("click", () => loadTriageFromServer(true));
  byId("btn-copy-triage").addEventListener("click", () => copyText(buildTriageTemplate(), copy.copiedTriage));

  for (const btn of document.querySelectorAll(".tab")) {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  }
  for (const chip of document.querySelectorAll(".chip")) {
    chip.addEventListener("click", () => setFilter(chip.dataset.filter));
  }

  async function bootstrap() {
    try {
      const init = await rpc("ui/initialize", { protocolVersion: 1 });
      if (init && init.theme) applyTheme(init.theme);
      if (init && init.locale) applyLocale(init.locale);
      const saved = init && init.state && typeof init.state === "object" ? init.state : null;
      if (saved) {
        if (FILTER_NAMES.includes(saved.activeFilter)) activeFilter = saved.activeFilter;
        if (TAB_NAMES.includes(saved.activeTab)) activeTab = saved.activeTab;
        persistState();
      }
      syncTabUI(activeTab);
      syncFilterUI(activeFilter);
      renderAll();
      loadTriageFromServer(false);
    } catch (err) {
      applyLocale("zh-CN");
      syncTabUI(activeTab);
      syncFilterUI(activeFilter);
      renderAll();
      showBanner(String(err.message || err), "error");
    } finally {
      document.body.classList.remove("booting");
    }
  }

  bootstrap();
})();
