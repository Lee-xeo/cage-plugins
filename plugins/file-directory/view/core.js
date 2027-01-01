"use strict";
// The parts of the page that need no document: messages to the workbench,
// paths and the selection. scripts/test_file_directory.py runs them in Node.
globalThis.FileDirectoryCore = (() => {
  const COPY_LIMIT = 64 * 1024;   // ui/copy takes at most this many bytes
  const MAX_IN_FLIGHT = 7;        // the workbench refuses a 9th request
  const MAX_READS = 4;            // folder reads among them, so copying is never stuck behind one
  const REPLY_TIMEOUT = 70000;    // the workbench itself gives up on a tool after 60 s

  class RequestError extends Error {
    constructor(code, message) {
      super(message);
      this.code = code;
    }
  }

  // ---------------------------------------------------------------- messages

  // stale: returns true once nobody wants the answer. Such a request is dropped
  // if it is still queued. read: it reads a folder and may take long.
  function createBridge(post, onNotice, timeout = REPLY_TIMEOUT) {
    const waiting = new Map();
    const queue = [];
    let nextId = 1;
    let reads = 0;

    function pump() {
      for (let index = 0; index < queue.length && waiting.size < MAX_IN_FLIGHT;) {
        const item = queue[index];
        if (item.stale && item.stale()) {
          queue.splice(index, 1);
          item.reject(new RequestError("stale", "superseded"));
        } else if (item.read && reads >= MAX_READS) {
          index += 1;
        } else {
          queue.splice(index, 1);
          const id = nextId++;
          item.timer = setTimeout(() => settle(id, null, { code: -32004, message: "no reply" }), timeout);
          waiting.set(id, item);
          if (item.read) reads += 1;
          post({ jsonrpc: "2.0", id, method: item.method, params: item.params });
        }
      }
    }

    function settle(id, result, error) {
      const item = waiting.get(id);
      if (!item) return;
      waiting.delete(id);
      clearTimeout(item.timer);
      if (item.read) reads -= 1;
      if (error) item.reject(new RequestError(error.code, error.message || "request failed"));
      else item.resolve(result);
      pump();
    }

    function request(method, params, options = {}) {
      return new Promise((resolve, reject) => {
        queue.push({ method, params, resolve, reject, stale: options.stale, read: options.read });
        pump();
      });
    }

    async function tool(name, args, options) {
      const result = await request("tools/call", { name, arguments: args }, options);
      if (!result || result.isError || !result.structuredContent) {
        const detail = (result && result.structuredContent) || {};
        const text = ((result && result.content) || []).map(part => part.text || "").join(" ").trim();
        throw new RequestError(detail.error || "failed", detail.message || text || "request failed");
      }
      return result.structuredContent;
    }

    function receive(message) {
      if (!message || message.jsonrpc !== "2.0") return;
      if (message.method) onNotice(message.method, message.params || {});
      else settle(message.id, message.result, message.error);
    }

    return { request, tool, receive };
  }

  // begin() returns a check that turns true when a later begin() replaces it.
  function createLatest() {
    let current = 0;
    return {
      begin() {
        const mine = ++current;
        return () => mine !== current;
      },
    };
  }

  // ---------------------------------------------------------------- paths

  const encoder = new TextEncoder();
  const strict = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  const loose = new TextDecoder("utf-8", { ignoreBOM: true });

  // The server writes a path that is not UTF-8 as "hex:<bytes>".
  function toBytes(path) {
    if (!path.startsWith("hex:")) return encoder.encode(path);
    return Uint8Array.from(path.slice(4).match(/../g) || [], pair => parseInt(pair, 16));
  }

  function fromBytes(bytes) {
    try {
      return strict.decode(bytes);
    } catch {
      return "hex:" + Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
    }
  }

  function placeOf(path) {
    const bytes = toBytes(path);
    const crumbs = [{ name: "/", path: "/" }];
    let start = 1;
    for (let index = 1; index <= bytes.length; index++) {
      if (index < bytes.length && bytes[index] !== 47) continue;
      if (index > start) {
        crumbs.push({ name: loose.decode(bytes.subarray(start, index)), path: fromBytes(bytes.subarray(0, index)) });
      }
      start = index + 1;
    }
    const parent = crumbs.length > 1 ? crumbs[crumbs.length - 2].path : null;
    return { name: crumbs[crumbs.length - 1].name, parent, crumbs };
  }

  // Characters are named by number here. Written out, some of them end a line
  // or reorder the source, and a regular expression holding one does not parse.
  function isControl(code) {
    return code < 0x20 || (code >= 0x7f && code <= 0x9f);
  }

  // Invisible characters and ones that reorder text. The joiners 0x200c and
  // 0x200d are left out: Persian and emoji names need them.
  const UNSEEN = [
    [0x00ad, 0x00ad], [0x061c, 0x061c], [0x200b, 0x200b], [0x200e, 0x200f],
    [0x2028, 0x202e], [0x2060, 0x206f], [0xfeff, 0xfeff],
  ];

  // A name as shown: the characters above become visible, so a name cannot
  // pose as another.
  function visible(name) {
    return Array.from(name, character => {
      const code = character.codePointAt(0);
      if (code < 0x20) return String.fromCodePoint(0x2400 + code);
      if (!isControl(code) && !UNSEEN.some(([first, last]) => code >= first && code <= last)) return character;
      return "⟨U+" + code.toString(16).toUpperCase().padStart(4, "0") + "⟩";
    }).join("");
  }

  function byteLength(text) {
    return encoder.encode(text).length;
  }

  // Quoting never makes a path shorter, so this can be told before asking.
  function tooLong(paths) {
    let size = paths.length - 1;
    for (const path of paths) size += toBytes(path).length;
    return size > COPY_LIMIT;
  }

  // Paths as they are, one per line: {text, control} or {error}.
  function plainPaths(paths) {
    if (paths.some(path => path.startsWith("hex:"))) return { error: "not_text" };
    if (paths.length > 1 && paths.some(path => /[\r\n]/.test(path))) return { error: "line_break" };
    if (tooLong(paths)) return { error: "too_long" };
    const control = paths.some(path => Array.from(path).some(character => isControl(character.codePointAt(0))));
    return { text: paths.join("\n"), control };
  }

  // ---------------------------------------------------------------- selection

  // Selected entries by path. They stay selected on other pages and under other
  // filters of the same folder.
  class Selection {
    constructor() {
      this.clear();
    }

    clear() {
      this.items = new Map();
      this.anchor = null;
    }

    only(entry) {
      this.items = new Map([[entry.path, entry]]);
      this.anchor = entry.path;
    }

    toggle(entry) {
      if (!this.items.delete(entry.path)) this.items.set(entry.path, entry);
      this.anchor = entry.path;
    }

    // From the anchor to entries[index]; the anchor stays for the next range.
    range(entries, index) {
      const from = entries.findIndex(entry => entry.path === this.anchor);
      if (from < 0) return this.only(entries[index]);
      const between = entries.slice(Math.min(from, index), Math.max(from, index) + 1);
      this.items = new Map(between.map(entry => [entry.path, entry]));
      return undefined;
    }

    all(entries) {
      for (const entry of entries) this.items.set(entry.path, entry);
    }

    retain(entries) {
      this.items = new Map(entries.filter(entry => this.items.has(entry.path)).map(entry => [entry.path, entry]));
    }

    has(path) {
      return this.items.has(path);
    }

    get size() {
      return this.items.size;
    }

    get paths() {
      return [...this.items.keys()];
    }
  }

  return { COPY_LIMIT, RequestError, Selection, byteLength, createBridge, createLatest, placeOf, plainPaths, tooLong, visible };
})();
