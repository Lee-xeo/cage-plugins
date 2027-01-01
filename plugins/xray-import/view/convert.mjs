// Only the selected outbounds are migrated. Never use input strings as UI labels.
const types = new Map([
  ["hysteria", "hysteria2"], ["socks", "socks5"], ["http", "http"], ["trojan", "trojan"],
  ["shadowsocks", "ss"], ["vless", "vless"], ["vmess", "vmess"],
]);
const text = s => typeof s === "string" && s.trim() && !/[\u0000-\u001f\u007f\ud800-\udfff]/u.test(s);
const object = v => v && typeof v === "object" && !Array.isArray(v);
function check(ok, reason = "option") {
  if (!ok) throw new Error(reason);
}
function fields(obj, allowed, reason) {
  check(object(obj) && Object.keys(obj).every(k => allowed.includes(k)), reason);
  return obj;
}
function single(list) {
  check(Array.isArray(list) && list.length === 1 && object(list[0]), "ambiguous");
  return list[0];
}

// JSON.parse keeps the last duplicate, which could erase a pin or change a hop.
// Check decoded key names in the already syntax-checked document.
function parse(raw) {
  const config = JSON.parse(raw);
  const stack = [];
  for (const [token, key] of raw.matchAll(/"(?:[^"\\]|\\.)*"(\s*:)?|[{}]/g)) {
    if (token === "{") stack.push(new Set());
    else if (token === "}") stack.pop();
    else if (key) {
      const name = JSON.parse(token.slice(0, -key.length)).toLowerCase();
      const keys = stack[stack.length - 1];
      check(!keys.has(name), "invalid");
      keys.add(name);
    }
  }
  check(object(config) && Array.isArray(config.outbounds) && config.outbounds.length, "invalid");
  check(config.outbounds.length <= 3000, "size");
  // Global transport defaults or host overrides can change an endpoint.
  fields(config, ["outbounds", "log", "inbounds", "stats", "api", "dns", "routing", "policy",
    "metrics", "observatory", "burstObservatory", "remarks"]);
  if ("dns" in config) check(object(config.dns) && !Object.keys(config.dns).some(k => k.toLowerCase() === "hosts"));
  return config.outbounds;
}

function host(value) {
  if (!text(value) || value.length > 253 || !/^[a-zA-Z0-9.:-]+$/.test(value)) return false;
  if (value.includes(":")) {
    try { return Boolean(new URL("http://[" + value + "]").hostname); }
    catch { return false; }
  }
  return value.replace(/\.$/, "").split(".").every(label => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(label));
}

function endpoint(node, server) {
  const { address, port } = server;
  check(host(address) && Number.isInteger(port) && port >= 1 && port <= 65535, "endpoint");
  node.server = address;
  node.port = port;
}

function tls(node, settings = {}) {
  const options = fields(settings, ["serverName", "allowInsecure", "pinnedPeerCertSha256", "alpn"], "tls");
  check(!("allowInsecure" in options) || options.allowInsecure === false, "tls");
  if ("serverName" in options) {
    check(host(options.serverName) && !/^frommitm$/i.test(options.serverName), "tls");
    node[["vless", "vmess"].includes(node.type) ? "servername" : "sni"] = options.serverName;
  }
  if ("alpn" in options) {
    const { alpn } = options;
    check(node.type !== "http" && Array.isArray(alpn) && alpn.length &&
      alpn.every(v => ["http/1.1", "h2", "h3"].includes(v)), "tls");
    if (node.type === "hysteria2") check(alpn.length === 1 && alpn[0] === "h3", "tls");
    node.alpn = alpn;
  }
  if ("pinnedPeerCertSha256" in options) {
    const pin = options.pinnedPeerCertSha256;
    check(typeof pin === "string" && /^(?:[\da-f]{64}|(?:[\da-f]{2}:){31}[\da-f]{2})$/i.test(pin), "pin");
    // The native importer checks the Hysteria2 alias and writes fingerprint.
    check(node.type === "hysteria2", "tls");
    node.pinSHA256 = pin.replaceAll(":", "").toLowerCase();
  }
  if (["http", "vless", "vmess"].includes(node.type)) node.tls = true;
}

function hysteria(node, settings, stream) {
  fields(settings, ["address", "port", "version"]);
  endpoint(node, settings);
  check(settings.version === 2 && stream.network === "hysteria", "transport");
  const h = fields(stream.hysteriaSettings, ["auth", "version"]);
  check(h.version === 2 && text(h.auth) && h.auth === h.auth.trim(), "auth");
  node.password = h.auth;
  if (!("finalmask" in stream)) return;
  const mask = fields(stream.finalmask, ["udp", "quicParams"], "transport");
  check(!("udp" in mask) || (Array.isArray(mask.udp) && !mask.udp.length), "transport");
  if (!("quicParams" in mask)) return;
  const q = fields(mask.quicParams, ["congestion", "brutalUp", "brutalDown"], "transport");
  check(q.congestion === undefined || q.congestion === "brutal" ||
    (q.congestion === "bbr" && !("brutalUp" in q || "brutalDown" in q)), "transport");
  for (const [key, field] of [["brutalUp", "up"], ["brutalDown", "down"]]) {
    if (!(key in q)) continue;
    const rate = typeof q[key] === "string" && /^([1-9]\d{0,8}) *(k|m|g)bps$/i.exec(q[key]);
    // Xray requires 65,536 bytes per second, with decimal prefixes.
    check(rate && (rate[2].toLowerCase() !== "k" || +rate[1] >= 525), "rate");
    node[field] = rate[1] + " " + rate[2].toUpperCase() + "bps";
  }
}

function tcp(node, settings, secure) {
  const uuid = node.type === "vless" || node.type === "vmess";
  const group = uuid ? "vnext" : "servers";
  const legacy = group in settings;
  const server = legacy ? single(fields(settings, [group])[group]) : settings;
  const base = ["address", "port"];
  endpoint(node, server);
  if (node.type === "ss" || node.type === "trojan") {
    fields(server, [...base, "password", "ota", ...(node.type === "ss" ? ["method"] : [])]);
    check(server.ota === undefined || server.ota === false);
    check(text(server.password), "auth");
    node.password = server.password;
    if (node.type === "ss") {
      check(["aes-128-gcm", "aes-256-gcm", "chacha20-poly1305", "chacha20-ietf-poly1305"].includes(server.method));
      node.cipher = server.method === "chacha20-poly1305" ? "chacha20-ietf-poly1305" : server.method;
    }
    return;
  }
  if (legacy) fields(server, [...base, "users"]);
  if (!uuid && legacy && !("users" in server)) return;
  const user = legacy ? single(server.users) : server;
  const common = legacy ? [] : base;
  if (!uuid) {
    fields(user, [...common, "user", "pass"]);
    if (!legacy && !("user" in user || "pass" in user)) return;
    check(text(user.user) && text(user.pass), "auth");
    if (node.type === "socks5") {
      check([user.user, user.pass].every(s => new TextEncoder().encode(s).length <= 255), "auth");
    } else check(!user.user.includes(":"), "auth");
    node.username = user.user;
    node.password = user.pass;
    return;
  }
  check(text(user.id) && /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(user.id), "auth");
  node.uuid = user.id;
  if (node.type === "vless") {
    fields(user, [...common, "id", "encryption", "flow"]);
    check(user.encryption === "none");
    check(user.flow === undefined || user.flow === "" || (secure && user.flow === "xtls-rprx-vision"));
    if (user.flow) node.flow = user.flow;
  } else {
    fields(user, [...common, "id", "alterId", "security"]);
    check(user.alterId === undefined || user.alterId === 0);
    check(user.security === undefined || ["auto", "aes-128-gcm", "chacha20-poly1305"].includes(user.security));
    node.alterId = 0;
    node.cipher = user.security || "auto";
  }
}

function outbound(item, index, tags) {
  const type = types.get(item?.protocol);
  if (["freedom", "blackhole", "dns", "loopback"].includes(item?.protocol)) return { reason: "direct" };
  if (!type) return { reason: "protocol" };
  try {
    fields(item, ["protocol", "tag", "settings", "streamSettings", "proxySettings", "mux"]);
    const { settings, streamSettings: stream = {} } = item;
    check(object(settings));
    if ("tag" in item) check(text(item.tag) && tags.get(item.tag) === index, "ambiguous");
    if ("mux" in item) check(fields(item.mux, ["enabled"]).enabled === false);
    const node = { name: "Xray #" + (index + 1), type };
    const hy = type === "hysteria2";
    fields(stream, ["network", "security", "tlsSettings", "sockopt",
      ...(hy ? ["hysteriaSettings", "finalmask"] : [])], "transport");
    let via;
    if ("proxySettings" in item || "sockopt" in stream) {
      // A QUIC dial through another outbound would need UDP forwarding.
      check(!hy && !("proxySettings" in item && "sockopt" in stream), "chain");
      let tag;
      if ("proxySettings" in item) {
        const proxy = fields(item.proxySettings, ["tag", "transportLayer"], "chain");
        check(proxy.transportLayer === undefined || typeof proxy.transportLayer === "boolean", "chain");
        tag = proxy.tag;
      } else tag = fields(stream.sockopt, ["dialerProxy"], "chain").dialerProxy;
      via = tags.get(tag);
      check(text(tag) && via !== undefined, "missing");
      check(via >= 0, "ambiguous");
      node["dialer-proxy"] = "Xray #" + (via + 1);
    }
    const secure = stream.security === "tls";
    if (secure) {
      check(type !== "socks5" && type !== "ss", "tls");
      tls(node, stream.tlsSettings);
    } else check(!hy && type !== "trojan" && !("tlsSettings" in stream) &&
      (stream.security === undefined || stream.security === "none"), "tls");
    if (hy) hysteria(node, settings, stream);
    else {
      check(stream.network === undefined || ["tcp", "raw"].includes(stream.network), "transport");
      tcp(node, settings, secure);
    }
    return { node, via };
  } catch (error) {
    return { reason: error.message };
  }
}

export function convert(raw) {
  const items = parse(raw);
  const tags = new Map();
  items.forEach((item, index) => {
    if (text(item?.tag)) tags.set(item.tag, tags.has(item.tag) ? -1 : index);
  });
  const entries = items.map((item, i) => outbound(item, i, tags));
  // Resolve forward references and reject the entire dependent path on a cycle
  // or skipped hop. An iterative walk also handles a 3000-node input.
  for (const start of entries) {
    const path = new Set();
    let next = start;
    while (next && !next.reason && !next.valid && !path.has(next)) {
      path.add(next);
      next = entries[next.via];
    }
    let cycle = false;
    for (const entry of path) {
      if (next === entry) cycle = true;
      if (next && !next.valid) entry.reason = cycle ? "cycle" : "chain";
      else entry.valid = true;
    }
  }
  const proxies = entries.filter(e => e.valid).map(e => e.node);
  check(new TextEncoder().encode(JSON.stringify(proxies)).length <= 900 * 1024, "size");
  const rows = entries.map(({ reason, via, node }, i) => ({
    protocol: types.get(items[i]?.protocol) || (reason === "direct" ? items[i].protocol : ""),
    reason, via, pinned: Boolean(node?.pinSHA256), up: node?.up, down: node?.down,
  }));
  return { proxies, rows };
}
