// With Playwright and its Chromium/WebKit browsers installed, run from the
// repository root: node scripts/test_terminal_files_view.cjs [extracted plugin directory]
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium, webkit } = require("playwright");

const view = path.resolve(process.argv[2] || "plugins/terminal-files", "view");
const home = "/home/demo";
const file = name => ({ name, kind: "file", stamp: name });

async function test(browser) {
  const page = await browser.newPage();
  const errors = [], writes = [];
  page.on("pageerror", error => errors.push(error.message));
  const special = "line\nfeed\r\n\\n.txt";
  let items = [file("a.txt"), { name: "sub", kind: "folder", stamp: "child" },
    { name: "mount", kind: "folder" }, file("line\nfeed.txt"), file(special)];
  let listing = "initial";
  await page.route("https://files.test/**", route =>
    route.fulfill({ path: path.join(view, path.basename(route.request().url())) }));
  await page.exposeFunction("answer", ({ method, params }) => {
    if (method === "ui/initialize") return { theme: { scheme: "light", tokens: {} }, locale: "en" };
    if (method !== "tools/call") return {};
    if (params.name !== "list_folder") {
      writes.push(params);
      return { structuredContent: { name: "done" } };
    }
    const { offset } = params.arguments;
    return { structuredContent: { home, path: home, shares: [], writable: true, canRename: true,
      stamp: "parent", listing, total: items.length, items: items.slice(offset, offset + 120) } };
  });
  await page.setContent('<script>onmessage = async ({ source, data }) => {' +
    'source.postMessage({ jsonrpc: "2.0", id: data.id, result: await answer(data) }, "*")' +
    '}</script><iframe width="900" height="600" src="https://files.test/index.html"></iframe>');
  const frame = page.frameLocator("iframe");
  const row = i => frame.locator("#entry-" + i + " .name");
  const ready = () => frame.locator('#viewport[aria-busy="false"]').waitFor();
  const paste = frame.getByRole("menuitem", { name: /Paste/ });
  const rightClick = i => row(i).click({ button: "right" });
  await row(0).click();
  await page.keyboard.press("Control+c");
  for (const trigger of [() => paste.click(), () => page.keyboard.press("Meta+v"),
    () => page.keyboard.press("Control+v"), () => frame.locator("#menu :focus").dispatchEvent("paste")]) {
    await rightClick(1);
    await trigger();
    await ready();
    assert.deepEqual(writes.splice(0), [{ name: "copy_entry", arguments: {
      path: home + "/a.txt", stamp: "a.txt", directory: home + "/sub", directoryStamp: "child",
    } }]);
  }
  // The first keydown closes the menu. A held V must not paste again in its parent.
  await rightClick(1);
  await page.keyboard.down("Control");
  await page.keyboard.down("v");
  await ready();
  await page.keyboard.down("v");
  await page.keyboard.up("v");
  await page.keyboard.up("Control");
  await ready();
  assert.deepEqual(writes.splice(0).map(w => w.arguments.directoryStamp), ["child"]);

  await rightClick(2);
  assert.ok(await paste.isDisabled());
  await page.keyboard.press("Control+v");
  await frame.locator("#menu :focus").dispatchEvent("paste");
  await page.keyboard.press("Escape");
  await page.keyboard.press("Control+v");
  await ready();
  assert.equal(writes.length, 1);
  assert.equal(writes.pop().arguments.directoryStamp, "parent");

  for (const i of [3, 4]) {
    await row(i).click();
    await page.keyboard.press("F2");
    await page.keyboard.press("Enter");
    await ready();
    assert.deepEqual(writes, []);
  }
  await page.keyboard.press("F2");
  const editor = frame.locator(".editor input");
  await editor.fill(await editor.inputValue() + ".old");
  await page.keyboard.press("Enter");
  await ready();
  assert.equal(writes.pop().arguments.name, special + ".old");

  items = Array.from({ length: 121 }, (_, i) => file(String(i + 1).padStart(3, "0")));
  await frame.locator("#refresh").click();
  await ready();
  await row(0).click();
  await page.keyboard.press("Control+a");
  items.unshift(file("000"));
  listing = "changed";
  await frame.locator("#more").click();
  await ready();
  assert.equal(await frame.locator('[aria-selected="true"]').count(), 0);
  await frame.locator("#more").click();
  await ready();
  assert.deepEqual(await frame.locator("#rows bdi").allTextContents(), items.map(i => i.name));
  assert.deepEqual(errors, []);
}

(async () => {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch();
    try {
      await test(browser);
      console.log(engine.name(), browser.version(), "passed");
    } finally {
      await browser.close();
    }
  }
})();
