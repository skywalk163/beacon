/* 灯台控制台 · 极简单页路由（C-1 骨架）
 * - hash 导航：#overview/#goals/#approvals/#dispatch/#cards/#knowledge/#nights/#compliance
 * - 统一 fetch 封装：同源 Cookie（session），JSON 优先
 * - 不依赖外部库 / 构建链
 */
(function () {
  "use strict";

  var VIEWS = [
    "overview", "goals", "approvals", "dispatch",
    "cards", "knowledge", "nights", "compliance"
  ];
  var LABELS = {
    overview: "总览驾驶舱",
    goals: "目标队列",
    approvals: "草稿审批",
    dispatch: "派活中心",
    cards: "任务看板",
    knowledge: "知识库",
    nights: "夜跑记录",
    compliance: "合规与成本"
  };

  function currentView() {
    var raw = String(window.location.hash || "").replace(/^#\/?/, "").trim();
    return VIEWS.indexOf(raw) >= 0 ? raw : "overview";
  }

  function api(path, options) {
    var opts = options || {};
    var init = {
      method: opts.method || "GET",
      headers: Object.assign({ "Accept": "application/json" }, opts.headers || {}),
      credentials: "same-origin"
    };
    if (opts.body !== undefined && opts.body !== null) {
      if (typeof opts.body === "string") {
        init.body = opts.body;
      } else {
        init.headers["Content-Type"] = "application/json";
        init.body = JSON.stringify(opts.body);
      }
    }
    return fetch(path, init).then(function (resp) {
      var ctype = resp.headers.get("Content-Type") || "";
      var parsed = ctype.indexOf("application/json") >= 0
        ? resp.json()
        : resp.text();
      return parsed.then(function (data) {
        if (!resp.ok) {
          var message = data && data.reason ? data.reason : resp.status;
          var err = new Error("HTTP " + resp.status + ": " + message);
          err.status = resp.status;
          err.data = data;
          throw err;
        }
        return data;
      });
    });
  }

  function el(tag, attrs, text) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      node.setAttribute(key, attrs[key]);
    });
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function renderPlaceholder(view) {
    var root = document.getElementById("view-root");
    if (!root) { return; }
    root.innerHTML = "";
    root.setAttribute("data-current-view", view);
    var section = el("section", { id: "view-" + view, "data-view": view });
    section.appendChild(el("h2", {}, LABELS[view] || view));
    section.appendChild(el("p", { "data-placeholder": "1" },
      "视图模块加载中：views/" + view + ".js"));
    root.appendChild(section);
    var nav = document.getElementById("console-nav");
    if (nav) {
      Array.prototype.forEach.call(nav.querySelectorAll("a[data-view]"), function (a) {
        var active = a.getAttribute("data-view") === view;
        a.classList.toggle("active", active);
        if (active) { a.setAttribute("aria-current", "page"); }
        else { a.removeAttribute("aria-current"); }
      });
    }
  }

  function route() {
    renderPlaceholder(currentView());
  }

  window.addEventListener("hashchange", route);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", route);
  } else {
    route();
  }

  window.BeaconConsole = {
    VIEWS: VIEWS,
    LABELS: LABELS,
    currentView: currentView,
    api: api,
    route: route
  };
})();
