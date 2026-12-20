/* 灯台控制台 · 单页路由与视图懒加载（C-3）
 * - hash 导航：#overview/#goals/#approvals/#dispatch/#cards/#knowledge/#nights/#compliance
 * - 视图按需动态加载 /static/views/<view>.js；模块注册到 window.BeaconViews
 * - 统一 fetch 封装：同源 session Cookie + JSON
 * - 无外部依赖 / 构建链，可离线运行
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

  function setActiveNav(view) {
    var nav = document.getElementById("console-nav");
    if (!nav) { return; }
    Array.prototype.forEach.call(nav.querySelectorAll("a[data-view]"), function (a) {
      var active = a.getAttribute("data-view") === view;
      a.classList.toggle("active", active);
      if (active) { a.setAttribute("aria-current", "page"); }
      else { a.removeAttribute("aria-current"); }
    });
  }

  function renderPlaceholder(view, target) {
    target.innerHTML = "";
    var section = el("section", { id: "view-" + view, "data-view": view });
    section.appendChild(el("h2", {}, LABELS[view] || view));
    section.appendChild(el("p", { "data-placeholder": "1" },
      "视图模块加载中：views/" + view + ".js"));
    target.appendChild(section);
  }

  function loadView(view) {
    return import("/static/views/" + view + ".js").then(function () {
      var registry = window.BeaconViews || {};
      return registry[view] || null;
    }).catch(function () {
      return null;
    });
  }

  function loadIdentity() {
    return api("/api/identity").then(function (data) {
      var view = (data && data.identity) || {};
      Array.prototype.forEach.call(
        document.querySelectorAll("[data-identity]"), function (node) {
          var key = node.getAttribute("data-identity");
          var value = view[key];
          node.textContent = (value === undefined || value === null || value === "")
            ? "-" : String(value);
        });
    }).catch(function () { /* 未登录时由服务端 302 处理 */ });
  }

  function route() {
    var view = currentView();
    var root = document.getElementById("view-root");
    var slot = document.getElementById("view-slot");
    if (!root || !slot) { return; }
    root.setAttribute("data-current-view", view);
    var staticSection = document.getElementById("view-" + view);

    Array.prototype.forEach.call(root.querySelectorAll("section[data-view]"),
      function (section) {
        section.hidden = section !== staticSection;
      });
    if (staticSection) {
      slot.hidden = true;
    } else {
      slot.hidden = false;
      slot.innerHTML = "";
    }

    loadView(view).then(function (mod) {
      var target = staticSection || slot;
      if (mod && typeof mod.render === "function") {
        try {
          mod.render(target, { api: api, view: view, root: root, slot: slot });
        } catch (err) {
          if (!staticSection) {
            renderPlaceholder(view, slot);
            slot.appendChild(el("p", { class: "status-danger" },
              "视图渲染失败：" + err.message));
          }
        }
      } else if (!staticSection) {
        renderPlaceholder(view, slot);
      }
      setActiveNav(view);
    });
  }

  window.addEventListener("hashchange", route);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      loadIdentity();
      route();
    });
  } else {
    loadIdentity();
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
