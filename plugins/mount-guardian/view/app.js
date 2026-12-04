(function () {
  "use strict";

  var seq = 0;
  var pending = new Map();
  var locale = "en";
  var visible = true;

  var I18N = {
    en: {
      title: "Mount Guardian",
      allOk: "All healthy",
      degraded: "Mapping offline, mirror in use",
      broken: "Broken folders",
      mapped: "shared", offline: "unshared",
      gitOk: "git ok", gitBad: "git broken",
      mirrorAt: "mirror {t}", noMirror: "no mirror",
      authorized: "authorized", watchOnly: "watch only",
      restored: "restored",
      catalogPrefix: "Workspace catalog: ",
      catalogNA: "Workspace catalog: not configured",
      catalogNAHint: " (add a catalog command in the settings)",
      catalogAt: " · checked {t}",
      refresh: "Refresh", sync: "Sync mirrors", heal: "Restore", release: "Release",
      empty: "No projects found",
      confirmHealTitle: "Restore git metadata",
      confirmHealBody: "For authorized, unshared folders whose git metadata no longer resolves, a copy from the local mirror is placed in the folder. The existing metadata is kept aside, and only folders restored by this tool can be released later. Shared folders are never touched.",
      confirmLabel: "Restore",
      confirmReleaseTitle: "Release restored folders",
      confirmReleaseBody: "Moves the previously restored git metadata aside so the folder is empty again and can be re-shared from the host. The moved copy is kept with a dated name.",
      releaseLabel: "Release",
      checkFailed: "Check failed: ",
      syncDone: "Mirror sync finished: {n}/{m} projects",
      healDone: "Restore finished: {n} folders healed",
      releaseDone: "Release finished: {n} folders",
      notAuthorized: " (not authorized for mirroring)",
      syncFailed: "Sync failed: ",
      healFailed: "Restore failed: "
    },
    zh: {
      title: "Mount Guardian",
      allOk: "全部正常",
      degraded: "映射离线 · 镜像兜底中",
      broken: "存在断链",
      mapped: "共享在线", offline: "共享离线",
      gitOk: "git 正常", gitBad: "git 断链",
      mirrorAt: "镜像 {t}", noMirror: "无镜像",
      authorized: "已授权", watchOnly: "仅看护",
      restored: "已恢复",
      catalogPrefix: "工作区目录：",
      catalogNA: "工作区目录：未配置",
      catalogNAHint: "（在设置里填写目录查询命令）",
      catalogAt: " · 检查于 {t}",
      refresh: "刷新", sync: "同步镜像", heal: "恢复", release: "释放",
      empty: "未发现项目",
      confirmHealTitle: "恢复 git 元数据",
      confirmHealBody: "对已授权、共享离线且 git 断链的项目，从本地镜像放回一份副本。现有元数据会保留在旁边，只有本工具恢复过的项目才能随后释放。共享在线的项目不会被改动。",
      confirmLabel: "恢复",
      confirmReleaseTitle: "释放已恢复的目录",
      confirmReleaseBody: "把之前恢复进去的 git 元数据移到一旁，让目录恢复为空、便于宿主机重新共享。移出的副本会带日期后缀保留。",
      releaseLabel: "释放",
      checkFailed: "检查失败：",
      syncDone: "镜像同步完成：{n}/{m} 个项目",
      healDone: "恢复完成：{n} 个项目",
      releaseDone: "释放完成：{n} 个项目",
      notAuthorized: "（未授权镜像）",
      syncFailed: "同步失败：",
      healFailed: "恢复失败："
    }
  };

  function t(key, vars) {
    var dict = I18N[locale] || I18N.en;
    var s = dict[key] !== undefined ? dict[key] : I18N.en[key];
    if (vars) {
      Object.keys(vars).forEach(function (k) {
        s = s.replace(new RegExp("\\{" + k + "\\}", "g"), String(vars[k]));
      });
    }
    return s;
  }

  function request(method, params) {
    return new Promise(function (resolve, reject) {
      var id = ++seq;
      pending.set(id, { resolve: resolve, reject: reject });
      window.parent.postMessage({ jsonrpc: "2.0", id: id, method: method, params: params || {} }, "*");
    });
  }

  window.addEventListener("message", function (event) {
    if (event.source !== window.parent) return;
    var message = event.data;
    if (!message || typeof message !== "object" || message.jsonrpc !== "2.0") return;
    if (message.method === "ui/themeChanged" && message.params) {
      applyTheme(message.params);
    } else if (message.method === "ui/visibilityChanged" && message.params) {
      visible = !!message.params.visible;
      if (visible) refresh();
    }
    var p = pending.get(message.id);
    if (!p) return;
    pending.delete(message.id);
    if (message.error) p.reject(new Error(message.error.message || "error"));
    else p.resolve(message.result);
  });

  function callTool(name, args) {
    return request("tools/call", { name: name, arguments: args || {} }).then(function (res) {
      if (res && res.isError) throw new Error(res.content && res.content[0] ? res.content[0].text : "tool error");
      var text = res && res.content && res.content[0] ? res.content[0].text : "{}";
      return JSON.parse(text);
    });
  }

  function notify(message, tone) {
    var p = request("ui/notify", { message: String(message).slice(0, 500), tone: tone || "info" });
    p.catch(function () {});
  }

  function applyTheme(theme) {
    if (!theme || !theme.tokens) return;
    var root = document.documentElement;
    Object.keys(theme.tokens).forEach(function (key) {
      root.style.setProperty("--" + key, theme.tokens[key]);
    });
  }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function tag(text, cls) {
    return el("span", "tag " + cls, text);
  }

  function applyI18n() {
    document.title = t("title");
    document.documentElement.lang = locale;
    ["refresh", "sync", "heal", "release"].forEach(function (id) {
      var btn = document.getElementById("btn-" + id);
      if (btn) btn.textContent = t(id);
    });
  }

  function render(status) {
    var dot = document.getElementById("overall-dot");
    var text = document.getElementById("overall-text");
    dot.className = "dot " + status.overall;
    text.textContent = status.overall === "ok" ? t("allOk")
      : status.overall === "degraded" ? t("degraded") : t("broken");

    var list = document.getElementById("projects");
    list.textContent = "";
    if (!status.projects || !status.projects.length) {
      list.appendChild(el("div", "empty", t("empty")));
    }
    (status.projects || []).forEach(function (p) {
      var card = el("div", "card");
      var name = el("div", "name");
      name.appendChild(el("span", "dot " + p.state));
      name.appendChild(el("span", "", p.name));
      card.appendChild(name);
      card.appendChild(el("div", "path", p.path));
      var tags = el("div", "tags");
      tags.appendChild(p.live_mount
        ? tag(t("mapped"), "ok")
        : tag(t("offline"), p.git_ok ? "warn" : "bad"));
      tags.appendChild(p.git_ok ? tag(t("gitOk"), "ok") : tag(t("gitBad"), "bad"));
      tags.appendChild(p.authorized ? tag(t("authorized"), "ok") : tag(t("watchOnly"), ""));
      if (p.restored) tags.appendChild(tag(t("restored"), "warn"));
      if (p.mirror && p.mirror.synced_at) {
        tags.appendChild(tag(t("mirrorAt", { t: p.mirror.synced_at.slice(5, 16) }), ""));
      } else {
        tags.appendChild(tag(t("noMirror"), "warn"));
      }
      card.appendChild(tags);
      list.appendChild(card);
    });

    var cat = document.getElementById("catalog");
    if (status.catalog && status.catalog.configured === false) {
      cat.textContent = t("catalogNA") + t("catalogNAHint");
    } else if (status.catalog && status.catalog.ok) {
      cat.textContent = t("catalogPrefix") + status.catalog.worktrees + " worktrees · " +
        (status.catalog.agents === null ? "?" : status.catalog.agents) + " agents" +
        t("catalogAt", { t: (status.checked_at || "").slice(5, 19) });
    } else if (status.catalog && status.catalog.ok === false) {
      cat.textContent = t("catalogNA");
    } else {
      cat.textContent = t("catalogNA");
    }
  }

  function setBusy(busy) {
    ["btn-refresh", "btn-sync", "btn-heal", "btn-release"].forEach(function (id) {
      document.getElementById(id).disabled = busy;
    });
  }

  function refresh() {
    if (!visible) return;
    setBusy(true);
    callTool("mount_health").then(render).catch(function (e) {
      notify(t("checkFailed") + e.message, "error");
    }).finally(function () { setBusy(false); });
  }

  document.getElementById("btn-refresh").addEventListener("click", refresh);

  document.getElementById("btn-sync").addEventListener("click", function () {
    setBusy(true);
    callTool("mount_mirror_sync").then(function (res) {
      var done = res.results.filter(function (r) { return r.synced; }).length;
      notify(t("syncDone", { n: done, m: res.results.length }));
      refresh();
    }).catch(function (e) {
      notify(t("syncFailed") + e.message, "error");
      setBusy(false);
    });
  });

  document.getElementById("btn-heal").addEventListener("click", function () {
    request("ui/confirm", {
      title: t("confirmHealTitle").slice(0, 200),
      message: t("confirmHealBody").slice(0, 2000),
      confirmLabel: t("confirmLabel").slice(0, 40)
    }).then(function (res) {
      if (!res || res.confirmed !== true) return;
      setBusy(true);
      return callTool("mount_heal").then(function (r) {
        var healed = r.results.filter(function (x) { return x.healed; }).length;
        var blocked = r.results.filter(function (x) {
          return !x.healed && /not authorized|disabled/.test(x.reason || "");
        }).length;
        notify(t("healDone", { n: healed }) + (blocked ? t("notAuthorized") : ""));
        refresh();
      });
    }).catch(function (e) {
      notify(t("healFailed") + e.message, "error");
      setBusy(false);
    });
  });

  document.getElementById("btn-release").addEventListener("click", function () {
    request("ui/confirm", {
      title: t("confirmReleaseTitle").slice(0, 200),
      message: t("confirmReleaseBody").slice(0, 2000),
      confirmLabel: t("releaseLabel").slice(0, 40)
    }).then(function (res) {
      if (!res || res.confirmed !== true) return;
      setBusy(true);
      return callTool("mount_release").then(function (r) {
        var n = r.results.filter(function (x) { return x.released; }).length;
        notify(t("releaseDone", { n: n }));
        refresh();
      });
    }).catch(function (e) {
      notify(t("checkFailed") + e.message, "error");
      setBusy(false);
    });
  });

  request("ui/initialize", { protocolVersion: 1 }).then(function (init) {
    var loc = (init && init.locale) || "en";
    locale = loc.toLowerCase().indexOf("zh") === 0 ? "zh" : "en";
    applyTheme(init && init.theme);
    applyI18n();
    visible = true;
    refresh();
  }).catch(function () {
    locale = "en";
    applyI18n();
    refresh();
  });

  setInterval(function () {
    if (visible && !document.hidden) refresh();
  }, 60000);
})();
