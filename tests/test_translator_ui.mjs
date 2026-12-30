// 用内置 Node 测试工具加载实际浮窗函数，模拟宿主存储与异步回复。
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { test } from "node:test";
import assert from "node:assert/strict";

const code = readFileSync(new URL("../plugins/live-translator/view/app.js", import.meta.url), "utf8");
function panel() {
  const nodes = new Map();
  function field(id) {
    if (!nodes.has(id)) nodes.set(id, {
      id, value: "", hidden: false, dataset: {}, addEventListener() {}, focus() {},
      replaceChildren() {}, querySelectorAll: () => [], classList: { toggle() {}, add() {}, remove() {} },
    });
    return nodes.get(id);
  }
  function makeNode(tag = "div") {
    return {
      tagName: tag.toUpperCase(),
      className: "",
      textContent: "",
      children: [],
      dataset: {},
      classList: { toggle() {}, add() {}, remove() {} },
      setAttribute() {},
      addEventListener() {},
      appendChild(child) { this.children.push(child); return child; },
    };
  }
  const sandbox = {
    document: {
      getElementById: field,
      querySelectorAll: () => [],
      createElement: makeNode,
      createTextNode: text => ({ nodeType: 3, textContent: String(text) }),
    },
    window: { addEventListener() {} }, Option: class {}, setTimeout, clearTimeout,
  };
  runInNewContext(code.slice(0, code.lastIndexOf("setupResizeHandle();")) + '\n' + [
    'serviceInfo = {native:"local",providers:{},presets:[]};',
    'globalThis.ui = {runServiceAction, restoreService, closeSettings, appendMessageBody,',
    'mock(fn) { rpcRequest = fn; },',
    'save(value) { savedService = value; return persistUiState(true); },',
    'position(id) { pageAnchor = id; },',
    'renderTo(fn) { render = fn; }};',
  ].join("\n"), sandbox);
  return { field, makeNode, ...sandbox.ui };
}

test("发现和刷新只更新候选，不覆盖自定义服务或别名", async () => {
  for (const action of ["models", "discover"]) {
    const ui = panel();
    ui.field("endpoint").value = "http://localhost:8123/v1";
    ui.field("model").value = "manual-alias";
    ui.mock(async (_, { arguments: args }) => ({ content: [{ text: JSON.stringify(
      args.action === "result" ? { models: ["first"], services: [
        { name: "Ollama", base: "http://127.0.0.1:11434/v1", models: ["first"] },
      ] } : { ticket: "1" }) }] }));
    await ui.runServiceAction(action);
    assert.equal(ui.field("model").value, "manual-alias");
    assert.equal(ui.field("endpoint").value, "http://localhost:8123/v1");
    assert.match(ui.field("status").textContent, /发现|可选模型/);
  }
});

test("宿主拒绝或静默丢弃保存时浮窗能检测到", async () => {
  const ui = panel();
  const value = { native: "local", engine: "anthropic" };
  ui.mock(async () => { throw Error("write failed"); });
  assert.equal(await ui.save(value), false);
  ui.mock(async () => ({ state: {} }));
  assert.equal(await ui.save(value), false);
  ui.mock(async () => ({ state: { service: value } }));
  assert.equal(await ui.save(value), true);
});

test("重新连接先恢复选择，再确认新实例", async () => {
  const ui = panel();
  const requests = [];
  ui.mock(async (_, params) => {
    requests.push(params.arguments);
    return { content: [{ text: JSON.stringify({ instance: "new", native: "local" }) }] };
  });
  await ui.restoreService({ native: "local", engine: "anthropic" });
  assert.deepEqual(requests.map(x => x.action), ["info", "apply", "ready"]);
  assert.equal(requests[1].engine, "anthropic");
  assert.equal(requests.at(-1).instance, "new");
});

test("应用服务携带历史锚点，保存失败明确告知仅本次生效", async () => {
  const ui = panel();
  ui.position("old");
  ui.field("endpoint").value = "http://localhost:1234/v1";
  ui.field("model").value = "model";
  let applied;
  ui.renderTo(() => {});
  ui.mock(async (name, params) => {
    if (name === "ui/setState") throw Error("failed");
    applied = params.arguments;
    return { content: [{ text: "{}" }] };
  });
  await ui.runServiceAction("apply");
  assert.equal(applied.anchor, "old");
  assert.match(ui.field("status").textContent, /本次/);
  assert.equal(ui.field("settings").hidden, false);
});

test("长消息中途报错时保留已译出的部分译文，不再整条隐藏", () => {
  const ui = panel();
  const box = ui.makeNode("div");
  ui.appendMessageBody(box, {
    status: "error",
    translation: "第一段已经翻译好了。",
    source: "First paragraph.\n\nSecond paragraph.",
    error: "本地模型响应超时",
  });
  const classes = box.children.map(c => c.className);
  assert.deepEqual(classes, ["md", "err-note", "source-box"]);
  assert.equal(box.children[1].textContent, "部分翻译失败：本地模型响应超时");

  const emptyBox = ui.makeNode("div");
  ui.appendMessageBody(emptyBox, {
    status: "error",
    translation: "",
    source: "Only source.",
    error: "连接失败",
  });
  assert.deepEqual(emptyBox.children.map(c => c.className), ["err-note", "source-box"]);
  assert.equal(emptyBox.children[0].textContent, "翻译失败：连接失败");
});

test("只手填模型别名、地址留空时，发现本地服务后仍使用别名", async () => {
  const ui = panel();
  ui.field("endpoint").value = "";
  ui.field("model").value = "custom-alias";
  ui.field("model").oninput();
  ui.mock(async (_, { arguments: args }) => ({ content: [{ text: JSON.stringify(
    args.action === "result" ? { services: [
      { name: "Ollama", base: "http://127.0.0.1:11434/v1", models: ["first"] },
    ] } : { ticket: "1" }) }] }));
  await ui.runServiceAction("discover");
  assert.equal(ui.field("model").value, "custom-alias");
  assert.equal(ui.field("endpoint").value, "http://127.0.0.1:11434/v1");
});
