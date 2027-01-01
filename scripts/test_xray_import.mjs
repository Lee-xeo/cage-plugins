// node --test scripts/test_xray_import.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { convert } from "../plugins/xray-import/view/convert.mjs";
import { messages } from "../plugins/xray-import/view/messages.mjs";

const convertAll = (...outbounds) => convert(JSON.stringify({outbounds}));
const address = "proxy.example.test", port = 443;
const id = "00000000-1111-4222-8333-444444444444";
const pin = "AF".repeat(32);
const hy = {
  tag: "private-tag", protocol: "hysteria", settings: {address, port, version: 2},
  streamSettings: {
    network: "hysteria", security: "tls",
    tlsSettings: {serverName: "tls.example.test", pinnedPeerCertSha256: pin},
    hysteriaSettings: {version: 2, auth: "mock-password"},
    finalmask: {udp: [], quicParams: {congestion: "brutal", brutalUp: "100mbps", brutalDown: "200 mbps"}},
  },
};
const socks = (tag, via) => ({tag, protocol: "socks", settings: {address, port},
  ...(via && {proxySettings: {tag: via}})});

test("original Hysteria2 shape uses native pin verification without echoing private data", () => {
  const {proxies, rows} = convertAll(hy);
  assert.deepEqual(proxies, [{name: "Xray #1", type: "hysteria2", server: address, port,
    sni: "tls.example.test", pinSHA256: pin.toLowerCase(), password: "mock-password",
    up: "100 Mbps", down: "200 Mbps"}]);
  assert.equal(rows[0].pinned, true);
  assert.doesNotMatch(JSON.stringify(rows), /private|mock|example|AFAF|afaf/);
  const copy = structuredClone(hy);
  copy.streamSettings.tlsSettings.pinnedPeerCertSha256 = pin.match(/../g).join(":");
  assert.deepEqual(convertAll(copy).proxies, proxies);
  copy.streamSettings.finalmask.quicParams.brutalUp = "525 kbps";
  assert.equal(convertAll(copy).proxies[0].up, "525 Kbps");
});

test("unsupported options, credentials, pins and speeds never degrade to a weaker node", () => {
  for (const change of [
    (s, n) => n.settings.version = 1, (s, n) => n.settings.port = 65536,
    (s, n) => n.settings.port = "443", (s, n) => n.settings.password = "private",
    (s, n) => n.mux = {enabled: true}, (s, n) => n.proxySettings = {tag: "other"},
    (s, n) => n.sendThrough = "192.0.2.7",
    s => s.security = "none", s => s.network = "tcp", s => s.hysteriaSettings.auth = "",
    s => s.hysteriaSettings.version = "2", s => s.hysteriaSettings.unknown = "private",
    s => s.finalmask.udp.push({type: "unknown"}), s => s.finalmask.quicParams.congestion = "force-brutal",
    s => s.finalmask.quicParams.brutalUp = "524 Kbps",
    s => s.finalmask.quicParams.brutalUp = "100", s => s.finalmask.quicParams.udpHop = {},
    s => s.tlsSettings.serverName = "FromMitM", s => s.tlsSettings.alpn = ["fromMitM"],
    s => s.tlsSettings.allowInsecure = true, s => s.tlsSettings.verifyPeerCertByName = "private",
    s => s.tlsSettings.certificates = [], s => s.tlsSettings.fingerprint = "chrome",
    ...["", "a".repeat(63), "g".repeat(64), [pin], pin + "," + pin, null, true]
      .map(bad => s => s.tlsSettings.pinnedPeerCertSha256 = bad),
  ]) {
    const copy = structuredClone(hy);
    change(copy.streamSettings, copy);
    const {proxies, rows} = convertAll(copy, socks("other"), socks("child", copy.tag));
    assert.deepEqual(proxies.map(p => p.name), ["Xray #2"], String(change));
    assert.ok(rows[0].reason && rows[2].reason);
    assert.doesNotMatch(JSON.stringify(rows), /private|mock|example/);
  }
});

test("legacy and flat TCP settings keep credentials, TLS names and ciphers", () => {
  const credentials = {user: "mock-user", pass: "mock-pass"};
  const tls = {security: "tls", tlsSettings: {serverName: "tls.example.test"}};
  const {proxies} = convertAll(
    {protocol: "socks", settings: {servers: [{address, port, users: [credentials]}]}},
    {protocol: "http", settings: {address, port, ...credentials}, streamSettings: tls},
    {protocol: "shadowsocks", settings: {servers: [{address, port, method: "aes-256-gcm", password: "mock-ss"}]}},
    {protocol: "trojan", settings: {address, port, password: "mock-trojan"}, streamSettings: tls},
    {protocol: "vless", settings: {vnext: [{address, port, users: [{id, encryption: "none"}]}]}, streamSettings: tls},
    {protocol: "vmess", settings: {address, port, id, security: "aes-128-gcm", alterId: 0}},
  );
  assert.deepEqual(proxies.map(({name, server, port, ...other}) => other), [
    {type: "socks5", username: credentials.user, password: credentials.pass},
    {type: "http", username: credentials.user, password: credentials.pass, tls: true, sni: "tls.example.test"},
    {type: "ss", password: "mock-ss", cipher: "aes-256-gcm"},
    {type: "trojan", password: "mock-trojan", sni: "tls.example.test"},
    {type: "vless", uuid: id, tls: true, servername: "tls.example.test"},
    {type: "vmess", uuid: id, alterId: 0, cipher: "aes-128-gcm"},
  ]);
  const no = convertAll(
    {protocol: "vless", settings: {address, port, id, encryption: "other"}},
    {protocol: "vmess", settings: {address, port, id, alterId: 2}},
    {protocol: "trojan", settings: {address, port, password: "mock"}},
    {protocol: "shadowsocks", settings: {address, port, method: "none", password: "mock"}},
    {protocol: "socks", settings: {servers: [{address, port, users: [credentials, credentials]}]}},
    {protocol: "http", settings: {address, port, user: credentials.user}},
    {protocol: "http", settings: {address, port, ...credentials, users: [credentials]}},
    {protocol: "http", settings: {address, port}, streamSettings: {security: "reality"}},
  );
  assert.deepEqual(no.proxies, []);
  assert.ok(no.rows.every(row => row.reason));
});

test("multi-hop order, forward references and broken dependencies", () => {
  const {proxies, rows} = convertAll(
    socks("exit", "via"), {protocol: "freedom", tag: "direct"},
    {...socks("via"), streamSettings: {sockopt: {dialerProxy: "first"}}}, socks("first"),
    socks("lost", "absent"), socks("child", "lost"), socks("bad", "direct"),
    socks("a", "b"), socks("b", "a"), socks("self", "self"), socks("duplicate"), socks("duplicate"),
    socks("ambiguous", "duplicate"), {protocol: "blackhole"}, {protocol: "dns"},
    {...socks("both", "via"), streamSettings: {sockopt: {dialerProxy: "first"}}},
  );
  assert.deepEqual(proxies.map(p => [p.name, p["dialer-proxy"]]),
    [["Xray #1", "Xray #3"], ["Xray #3", "Xray #4"], ["Xray #4", undefined]]);
  assert.deepEqual(rows.slice(0, 4).map(r => r.via), [2, undefined, 3, undefined]);
  assert.deepEqual(rows.slice(4).map(r => r.reason),
    ["missing", "chain", "chain", "cycle", "cycle", "cycle", "ambiguous", "ambiguous", "ambiguous",
      "direct", "direct", "chain"]);
  const chain = Array.from({length: 3000}, (_, i) => socks(String(i), i < 2999 ? String(i + 1) : undefined));
  assert.equal(convertAll(...chain).proxies.length, 3000);
  assert.throws(() => convertAll(...chain, hy), /size/);
});

test("invalid JSON, repeated keys and ambiguous global defaults fail closed", () => {
  for (const input of ["{", "null", "[]", '{"outbounds":[]}', '{"proxies":[{}]}',
    '{"outbounds":[{}],"out\\u0062ounds":[{}]}', '{"outbounds":[{"tag":"first","TAG":"second"}]}',
    JSON.stringify({unknown: true, outbounds: [hy]}), JSON.stringify({transport: {}, outbounds: [hy]}), JSON.stringify({dns: {hosts: {a: "b"}}, outbounds: [hy]})]) {
    assert.throws(() => convert(input));
  }
  const {proxies} = convertAll({protocol: "http", settings: {address, port, user: "u", pass: '{"a":{},"a":"\\""}'}});
  assert.equal(proxies[0].password, '{"a":{},"a":"\\""}');
  assert.throws(() => convertAll({protocol: "http", settings: {address, port, user: "u", pass: "测".repeat(310000)}}), /size/);
});

test("every market locale has the complete page and confirmation within host limits", () => {
  const catalog = JSON.parse(readFileSync(new URL("../plugins/xray-import/i18n.json", import.meta.url)));
  for (const lang of [...Object.keys(catalog), "en"]) {
    const t = messages[lang];
    assert.deepEqual(Object.keys(t).sort(), Object.keys(messages.en).sort());
    assert.ok(Object.values(t).every(v => v.trim()) && t.confirm.includes("SSH"));
    assert.ok(t.confirm.length <= 2000 && t.apply.length <= 40);
  }
});
