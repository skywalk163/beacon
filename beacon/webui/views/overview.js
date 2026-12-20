/* 灯台控制台 · 总览驾驶舱（C-3）
 * 五个区块：夜跑状态 / 卡片统计 / 成本水位 / 合规状态 / 影子期进度
 * 数据全部来自 /api/overview，并用 /api/stream(SSE) 实时刷新；无硬编码假数据。
 */
(function () {
  "use strict";

  function pick(obj, path) {
    var cur = obj;
    var parts = path.split(".");
    for (var i = 0; i < parts.length; i += 1) {
      if (cur === null || cur === undefined) { return undefined; }
      cur = cur[parts[i]];
    }
    return cur;
  }

  function buildBindings(data) {
    var overview = data || {};
    var dims = pick(overview, "compliance.dimensions") || {};
    var cost = dims.cost || {};
    var shadow = cost.shadow_log || {};
    var ledger = cost.ledger || {};
    var approval = dims.approval_chain || {};
    var circuit = overview.circuit || {};
    var night = overview.night || {};
    var progress = overview.progress || {};
    var cards = overview.cards || {};
    var byState = cards.by_state || {};
    return {
      "night.phase": night.phase,
      "night.ok": night.ok,
      "night.claimed": progress.claimed,
      "night.done": progress.done,
      "night.failed": progress.failed,
      "cards.total": cards.total,
      "cards.running": byState.running,
      "cards.done": byState.done,
      "cards.failed": byState.failed,
      "cost.tokens_total": ledger.tokens_total,
      "cost.shadow_entries": shadow.entries,
      "cost.over_limit": shadow.over_limit_count,
      "compliance.approval_ok": approval.ok,
      "compliance.circuit_open": circuit.open,
      "shadow.auto_mode": circuit.auto_mode,
      "shadow.phase": night.phase,
      "shadow.entries": shadow.entries
    };
  }

  function format(value) {
    if (value === undefined) { return "-"; }
    if (value === null) { return "null"; }
    if (typeof value === "boolean") { return value ? "是" : "否"; }
    if (typeof value === "object") { return JSON.stringify(value); }
    return String(value);
  }

  function bind(root, bindings) {
    Object.keys(bindings).forEach(function (name) {
      var value = bindings[name];
      Array.prototype.forEach.call(
        root.querySelectorAll('[data-field="' + name + '"]'), function (node) {
          node.textContent = format(value);
          node.setAttribute("data-value-type",
            value === null ? "null" : (value === undefined ? "missing" : typeof value));
          if (value === true) { node.classList.add("status-ok"); }
          if (value === false) { node.classList.remove("status-ok"); }
        });
    });
  }

  function setStreamStatus(root, text, cls) {
    Array.prototype.forEach.call(
      root.querySelectorAll('[data-field="stream.status"]'), function (node) {
        node.textContent = text;
        node.classList.remove("status-ok", "status-warn", "status-danger");
        if (cls) { node.classList.add(cls); }
      });
  }

  function startStream(root, state) {
    if (typeof window.EventSource === "undefined") {
      setStreamStatus(root, "SSE 不可用（浏览器不支持）", "status-warn");
      return null;
    }
    var source = new window.EventSource("/api/stream");
    source.onmessage = function (event) {
      var frame;
      try {
        frame = JSON.parse(event.data);
      } catch (err) {
        return;
      }
      if (!frame || !frame.summary) { return; }
      var merged = Object.assign({}, state.overview || {}, frame.summary);
      state.overview = merged;
      bind(root, buildBindings(merged));
      setStreamStatus(root, "SSE 实时更新", "status-ok");
    };
    source.onerror = function () {
      setStreamStatus(root, "SSE 断开，正在重连…", "status-warn");
    };
    return source;
  }

  function render(target, ctx) {
    var api = (ctx && ctx.api) || (window.BeaconConsole && window.BeaconConsole.api);
    var root = target.querySelector("#view-overview") || target;
    if (!api) { return; }
    var state = { overview: null };
    setStreamStatus(root, "正在加载驾驶舱…", "status-warn");
    api("/api/overview").then(function (data) {
      state.overview = (data && data.overview) || {};
      bind(root, buildBindings(state.overview));
      setStreamStatus(root, "快照已加载，等待 SSE…", "status-warn");
      if (!state.stream) { state.stream = startStream(root, state); }
    }).catch(function (err) {
      setStreamStatus(root, "驾驶舱加载失败：" + err.message, "status-danger");
    });
  }

  window.BeaconViews = window.BeaconViews || {};
  window.BeaconViews.overview = {
    render: render,
    buildBindings: buildBindings
  };
})();
