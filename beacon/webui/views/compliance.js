/* 灯台控制台 · 合规与成本（C-5）
 * 六维合规视图：数据边界 / 权限矩阵 / 成本 / 审批链 / 告警 / 熔断；
 * 成本水位条按账本 tokens 与预算告警阈值计算；缺测一律显示 null，不当 0。
 */
(function () {
  "use strict";

  var DIMENSIONS = [
    ["data_residency", "数据边界"],
    ["permission_matrix", "权限矩阵"],
    ["cost", "成本"],
    ["approval_chain", "审批链"],
    ["alerts", "告警"],
    ["circuit_breaker", "熔断"]
  ];

  function el(tag, attrs, text) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      node.setAttribute(key, attrs[key]);
    });
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }

  function show(value) {
    if (value === null || value === undefined) { return "null"; }
    if (typeof value === "boolean") { return value ? "是" : "否"; }
    if (typeof value === "object") { return JSON.stringify(value); }
    return String(value);
  }

  function pick(obj, path) {
    var cur = obj;
    var parts = path.split(".");
    for (var i = 0; i < parts.length; i += 1) {
      if (cur === null || cur === undefined) { return undefined; }
      cur = cur[parts[i]];
    }
    return cur;
  }

  function costRows(cost) {
    var shadow = cost.shadow_log || {};
    var ledger = cost.ledger || {};
    var budget = cost.budget_config || {};
    return [
      ["影子日志条数", shadow.entries],
      ["影子 tokens", shadow.tokens_total],
      ["超限次数", shadow.over_limit_count],
      ["账本 tokens", ledger.tokens_total],
      ["预算强制", budget.enforce],
      ["告警阈值", budget.alert_threshold]
    ];
  }

  function dimensionRows(name, data) {
    if (name === "data_residency") {
      return [["可用", data.available], ["配置有效", data.valid],
              ["版本", data.version], ["白名单数量", data.whitelist_count]];
    }
    if (name === "permission_matrix") {
      var roles = data.matrix ? Object.keys(data.matrix) : null;
      return [["可用", data.available], ["配置有效", data.valid],
              ["角色数", roles ? roles.length : null]];
    }
    if (name === "cost") {
      return costRows(data);
    }
    if (name === "approval_chain") {
      return [["可用", data.available], ["链有效", data.ok],
              ["记录数", data.count], ["本租户记录", data.scoped_count],
              ["断点", data.broken_at]];
    }
    if (name === "alerts") {
      return [["可用", data.available], ["条数", data.count],
              ["最新时间", data.latest_ts], ["分级", data.by_level]];
    }
    return [["可用", data.available], ["熔断打开", data.open],
            ["自动模式", data.auto_mode],
            ["连续失败", data.consecutive_failures],
            ["累计失败", data.failures_total]];
  }

  function renderWatermark(card, cost) {
    var ledger = cost.ledger || {};
    var budget = cost.budget_config || {};
    var tokens = ledger.tokens_total;
    var threshold = budget.alert_threshold;
    var wrap = el("div", { class: "watermark", "data-field": "compliance.watermark" });
    if (typeof tokens !== "number" || typeof threshold !== "number" ||
        threshold <= 0) {
      wrap.appendChild(el("span", { class: "watermark-null" }, "水位：null"));
      card.appendChild(wrap);
      return;
    }
    var pct = Math.max(0, Math.min(100, (tokens / threshold) * 100));
    var bar = el("div", { class: "watermark-bar" });
    var fill = el("span", { class: "watermark-fill" });
    fill.style.width = pct.toFixed(1) + "%";
    if (pct >= 100) { fill.classList.add("status-danger"); }
    else if (pct >= 80) { fill.classList.add("status-warn"); }
    else { fill.classList.add("status-ok"); }
    bar.appendChild(fill);
    wrap.appendChild(bar);
    wrap.appendChild(el("span", { class: "watermark-text" },
      tokens + " / " + threshold + "（" + pct.toFixed(1) + "%）"));
    card.appendChild(wrap);
  }

  function render(target, ctx) {
    var api = (ctx && ctx.api) || window.BeaconConsole.api;
    target.innerHTML = "";
    var header = el("div", { class: "view-header" });
    header.appendChild(el("h2", {}, "合规与成本"));
    header.appendChild(el("span", { "data-field": "compliance.generated_at" }, "-"));
    target.appendChild(header);
    var message = el("p", {
      "data-field": "compliance.message", class: "status-warn"
    }, "加载中…");
    target.appendChild(message);
    var grid = el("div", { class: "dashboard-grid", id: "compliance-grid" });
    target.appendChild(grid);

    api("/api/compliance").then(function (payload) {
      var snapshot = (payload && payload.compliance) || {};
      var dims = snapshot.dimensions || {};
      header.querySelector('[data-field="compliance.generated_at"]')
        .textContent = show(snapshot.generated_at);
      grid.innerHTML = "";
      DIMENSIONS.forEach(function (pair) {
        var name = pair[0];
        var title = pair[1];
        var data = dims[name] || {};
        var card = el("article", {
          class: "dash-card", "data-dim": name
        });
        card.appendChild(el("h3", {}, title));
        var dl = el("dl", {});
        dimensionRows(name, data).forEach(function (row) {
          dl.appendChild(el("dt", {}, row[0]));
          dl.appendChild(el("dd", {
            "data-field": "compliance." + name + "." + row[0]
          }, show(row[1])));
        });
        card.appendChild(dl);
        if (name === "cost") { renderWatermark(card, data); }
        grid.appendChild(card);
      });
      message.textContent = "六维合规快照；null 表示该项缺测";
      message.className = "";
    }).catch(function (err) {
      message.textContent = "加载失败：" + err.message;
      message.className = "status-danger";
    });
  }

  window.BeaconViews = window.BeaconViews || {};
  window.BeaconViews.compliance = { render: render };
})();
