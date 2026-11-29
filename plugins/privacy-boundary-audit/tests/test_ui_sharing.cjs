"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const viewDir = path.join(__dirname, "..", "view");
const html = fs.readFileSync(path.join(viewDir, "index.html"), "utf8");
const appSource = fs.readFileSync(path.join(viewDir, "app.js"), "utf8");

function createElement(tagName, elements) {
  let textValue = "";
  const classes = new Set();
  const element = {
    tagName,
    id: "",
    dataset: {},
    attributes: {},
    children: [],
    hidden: false,
    disabled: false,
    checked: false,
    listeners: new Map(),
    classList: {
      add(name) { classes.add(name); },
      remove(name) { classes.delete(name); },
      toggle(name, force) {
        const active = force === undefined ? !classes.has(name) : force;
        if (active) classes.add(name);
        else classes.delete(name);
        return active;
      },
      contains(name) { return classes.has(name); },
    },
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    addEventListener(name, listener) {
      const listeners = this.listeners.get(name) || [];
      listeners.push(listener);
      this.listeners.set(name, listeners);
    },
    async dispatch(name) {
      for (const listener of this.listeners.get(name) || []) await listener({ target: this });
    },
  };
  Object.defineProperty(element, "textContent", {
    get() { return textValue + this.children.map((child) => child.textContent).join(""); },
    set(value) {
      textValue = String(value);
      this.children = [];
    },
  });
  Object.defineProperty(element, "className", {
    get() { return [...classes].join(" "); },
    set(value) {
      classes.clear();
      for (const name of String(value).split(/\s+/)) if (name) classes.add(name);
    },
  });
  elements.push(element);
  return element;
}

const privateTokens = [
  "Fixture/PrivateZone",
  "private-locale",
  "private-platform",
  "private-detail",
  "private-title",
  "private-footprint",
  "synthetic-time-marker",
  "884455",
];

function boundaryFixture() {
  return {
    platform: "private-platform",
    hostEnvironment: {
      timezoneName: "Fixture/PrivateZone",
      utcOffsetHours: 17,
      detectedLocale: "private-locale",
    },
    localClientFootprints: { marker: "private-footprint" },
    localMcpBridges: { claudeCliMcpServerCount: 884455 },
    boundaryNotes: ["private-detail"],
  };
}

function fullFixture() {
  return {
    generatedAtUtc: "synthetic-time-marker",
    platform: "private-platform",
    summary: {
      counts: { pass: 884455, gap: 0, unknown: 0 },
      checks: [
        {
          id: "network_collector",
          title: "private-title",
          detail: "private-detail Fixture/PrivateZone private-locale",
          status: "pass",
          evidenceTier: "observed_local",
        },
        {
          id: "local_mcp_host_bridges",
          title: "private-title",
          detail: "private-detail private-footprint 884455",
          status: "gap",
          evidenceTier: "static_config",
        },
      ],
    },
    clientBoundary: { status: "collected", data: boundaryFixture() },
  };
}

async function mount({ saved = null, locale = "en-US", report = fullFixture() } = {}) {
  const elements = [];
  for (const match of html.matchAll(/<([a-z][a-z0-9-]*)\b([^>]*)>/gi)) {
    const element = createElement(match[1], elements);
    for (const attribute of match[2].matchAll(/([\w-]+)="([^"]*)"/g)) {
      const [, name, value] = attribute;
      if (name === "id") element.id = value;
      else if (name === "class") element.className = value;
      else if (name.startsWith("data-")) element.dataset[name.slice(5)] = value;
    }
  }
  const getElementById = (id) => elements.find((element) => element.id === id) || null;
  const rootStyle = new Map();
  const document = {
    getElementById,
    createElement: (tagName) => createElement(tagName, elements),
    querySelectorAll: (selector) => elements.filter((element) => element.classList.contains(selector.slice(1))),
    documentElement: {
      dataset: {},
      style: {
        setProperty(name, value) { rootStyle.set(name, value); },
        removeProperty(name) { rootStyle.delete(name); },
      },
    },
    body: createElement("body", elements),
  };
  const requests = [];
  const handlers = [];
  const parent = {
    postMessage(message) {
      requests.push(structuredClone(message));
      let result = {};
      let error = null;
      if (message.method === "ui/initialize") {
        result = { state: saved, locale, theme: { scheme: "dark", tokens: { "text-primary": "#123456" } } };
      } else if (message.method === "tools/call") {
        result = {
          structuredContent: message.params.name === "privacy_boundary_report"
            ? structuredClone(report)
            : message.params.name === "privacy_client_boundary"
              ? boundaryFixture()
              : { stages: [], redaction: { publicSafe: [], keepPrivate: [] } },
        };
      } else if (message.method === "ui/copy" && (
        typeof message.params.text !== "string" || message.params.text.length > 65536
      )) {
        error = { code: -32602, message: "text up to 64 KiB is expected" };
      }
      queueMicrotask(() => {
        const reply = error
          ? { jsonrpc: "2.0", id: message.id, error }
          : { jsonrpc: "2.0", id: message.id, result };
        for (const handler of handlers) handler({ source: parent, data: reply });
      });
    },
  };
  const window = {
    parent,
    addEventListener(name, handler) { if (name === "message") handlers.push(handler); },
  };
  new Function("window", "document", appSource)(window, document);
  const flush = async () => { for (let turn = 0; turn < 12; turn++) await Promise.resolve(); };
  await flush();
  return {
    document,
    requests,
    rootStyle,
    async click(id) {
      const element = getElementById(id);
      assert.ok(element, `missing element ${id}`);
      await element.dispatch("click");
      await flush();
    },
    async change(id, checked) {
      const element = getElementById(id);
      assert.ok(element, `missing element ${id}`);
      element.checked = checked;
      await element.dispatch("change");
      await flush();
    },
    clipboard() {
      return requests.filter((item) => item.method === "ui/copy").at(-1)?.params.text;
    },
  };
}

function assertNoPrivateValues(value) {
  const serialized = typeof value === "string" ? value : JSON.stringify(value);
  for (const token of privateTokens) assert.ok(!serialized.includes(token), `unexpected private value: ${token}`);
}

function assertNoModelMessages(requests) {
  const allowed = new Set(["ui/initialize", "tools/call", "ui/setState", "ui/copy", "ui/notify"]);
  assert.ok(requests.every((request) => allowed.has(request.method)));
}

test("default manual summary contains only fixed labels, statuses, and evidence tiers", async () => {
  const page = await mount();
  await page.click("btn-full-audit");
  assert.equal(page.requests.filter((item) => item.method === "ui/copy").length, 0);
  await page.click("btn-copy-summary");
  assertNoPrivateValues(page.clipboard());
  assert.match(page.clipboard(), /PASS.*Observed Local/);
  assert.match(page.clipboard(), /Network and system observations/);
  assertNoModelMessages(page.requests);
});

test("users select the check statuses shared and preview the exact copied summary", async () => {
  const page = await mount();
  await page.click("btn-full-audit");
  await page.change("share-local_mcp_host_bridges", false);
  await page.click("btn-copy-summary");
  assert.doesNotMatch(page.clipboard(), /MCP/);
  assert.equal(page.clipboard(), page.document.getElementById("share-preview").textContent);
  assertNoPrivateValues(page.clipboard());
});

test("unknown check identifiers and arbitrary status or tier values cannot enter the minimal summary", async () => {
  const report = fullFixture();
  report.summary.checks.push({
    id: "private-footprint",
    title: "private-title",
    detail: "private-detail",
    status: "private-locale",
    evidenceTier: "Fixture/PrivateZone",
  });
  report.summary.checks[0].status = "private-locale";
  report.summary.checks[0].evidenceTier = "Fixture/PrivateZone";
  const page = await mount({ report });
  await page.click("btn-full-audit");
  await page.click("btn-copy-summary");
  assertNoPrivateValues(page.clipboard());
  assert.match(page.clipboard(), /UNKNOWN/);
});

test("malformed check rows cannot make copied content differ from the visible preview", async () => {
  const report = fullFixture();
  report.summary.checks.unshift(null, 7, "malformed", []);
  const page = await mount({ report });
  await page.click("btn-full-audit");
  assert.equal(page.document.getElementById("status-banner").textContent, "");
  await page.change("share-local_mcp_host_bridges", false);
  await page.click("btn-copy-summary");
  assert.equal(page.clipboard(), page.document.getElementById("share-preview").textContent);
  assert.match(page.clipboard(), /PASS/);
  assert.doesNotMatch(page.clipboard(), /malformed|MCP/);
});

test("missing check arrays produce no unpreviewed check statuses", async () => {
  for (const summary of [{}, { checks: null }, { checks: "malformed" }]) {
    const report = fullFixture();
    report.summary = summary;
    const page = await mount({ report });
    await page.click("btn-full-audit");
    await page.click("btn-copy-summary");
    assert.equal(page.clipboard(), page.document.getElementById("share-preview").textContent);
    assert.doesNotMatch(page.clipboard(), /\[(?:PASS|GAP|UNKNOWN)/);
  }
});

test("full and quick collection persist UI preferences without report data", async () => {
  const page = await mount();
  await page.click("btn-full-audit");
  await page.click("filter-gap");
  await page.click("btn-quick-audit");
  await page.click("tab-json");
  const states = page.requests.filter((item) => item.method === "ui/setState");
  assert.ok(states.length > 0);
  for (const request of states) {
    assertNoPrivateValues(request.params);
    assert.deepEqual(Object.keys(request.params.state).sort(), ["activeFilter", "activeTab", "viewStateVersion"]);
  }
  assertNoModelMessages(page.requests);
});

test("legacy saved full reports are discarded and replaced with safe UI preferences", async () => {
  const page = await mount({
    saved: {
      auditResultsVersion: 1,
      activeTab: "json",
      activeFilter: "all",
      fullReport: fullFixture(),
      boundaryData: boundaryFixture(),
      lastTimestamp: "synthetic-time-marker",
    },
  });
  assert.equal(page.document.getElementById("json-output").textContent, "{}");
  await page.click("tab-checks");
  const states = page.requests.filter((item) => item.method === "ui/setState");
  assert.ok(states.length > 0);
  states.forEach((request) => assertNoPrivateValues(request.params));
  assert.equal(page.document.documentElement.dataset.scheme, "dark");
  assert.equal(page.document.documentElement.lang, "en");
  assert.equal(page.rootStyle.get("--text-primary"), "#123456");
});

test("quick-only summaries omit host observations", async () => {
  const page = await mount();
  await page.click("btn-quick-audit");
  await page.click("btn-copy-summary");
  assertNoPrivateValues(page.clipboard());
});

test("local MCP details distinguish process, remote and unknown configuration with limited coverage", async () => {
  const report = fullFixture();
  report.clientBoundary.data.localMcpBridges = {
    claudeCliMcpServerCount: 7,
    claudeCliMcpLocalProcessCount: 2,
    claudeCliMcpRemoteServerCount: 4,
    claudeCliMcpUnknownTransportCount: 1,
    coverageStatus: "partial",
  };
  const page = await mount({ report });
  await page.click("btn-full-audit");
  const values = page.document.getElementById("kv-mcp-env").textContent;
  assert.match(values, /CLI MCP Servers · Observed local process entries2/);
  assert.match(values, /CLI MCP Servers · Observed remote transport entries4/);
  assert.match(values, /CLI MCP Servers · Unknown transport entries1/);
  assert.match(values, /Partial coverage/);
  assert.match(values, /not approval or execution/);
  await page.click("btn-copy-summary");
  assert.doesNotMatch(page.clipboard(), /process entries|ServerCount|coverageStatus/);
});

test("detailed JSON copy is explicit, private-labeled, and complete within the host limit", async () => {
  const report = fullFixture();
  report.extra = "private-detail".repeat(3000);
  const page = await mount({ report });
  await page.click("btn-full-audit");
  assert.equal(page.requests.filter((item) => item.method === "ui/copy").length, 0);
  assert.match(page.document.getElementById("btn-copy-json").textContent, /private/i);
  await page.click("btn-copy-json");
  assert.deepEqual(JSON.parse(page.clipboard()), report);
  assertNoModelMessages(page.requests);
});

test("oversized private JSON stays visible and reports the host limit without copying or truncating", async () => {
  const report = fullFixture();
  report.extra = "private-detail".repeat(6000);
  const page = await mount({ report });
  await page.click("btn-full-audit");
  await page.click("btn-copy-json");
  assert.equal(page.requests.filter((item) => item.method === "ui/copy").length, 0);
  assert.match(page.document.getElementById("status-banner").textContent, /64 KiB/);
  assert.deepEqual(JSON.parse(page.document.getElementById("json-output").textContent), report);
  assert.equal(page.requests.filter((item) => item.method === "ui/notify").length, 0);
});

test("sharing and host compatibility explanations are bilingual", async () => {
  for (const locale of ["zh-CN", "en-US"]) {
    const page = await mount({ locale });
    const warning = page.document.getElementById("visibility-note");
    assert.ok(warning);
    assert.match(warning.textContent, locale === "zh-CN" ? /宿主.*认证/ : /host.*authentication/i);
    assert.match(page.document.getElementById("share-lead").textContent, locale === "zh-CN" ? /手动/ : /manually/i);
  }
});
