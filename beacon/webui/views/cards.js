/* 灯台控制台 · 任务看板（C-4）
 * 卡片状态表（ready/running/done/failed），失败/超时高亮；数据来自 /api/cards。
 */
(function () {
  "use strict";

  function el(tag, attrs, text) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      node.setAttribute(key, attrs[key]);
    });
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }

  var STATE_CLASS = {
    failed: "status-danger",
    timeout: "status-danger",
    running: "status-warn",
    claimed: "status-warn",
    done: "status-ok",
    closed: "status-ok"
  };

  function stateClass(state) {
    return STATE_CLASS[String(state || "").toLowerCase()] || "";
  }

  function render(target, ctx) {
    var api = (ctx && ctx.api) || window.BeaconConsole.api;
    target.innerHTML = "";
    var header = el("div", { class: "view-header" });
    header.appendChild(el("h2", {}, "任务看板"));
    header.appendChild(el("span", { "data-field": "cards.total" }, "-"));
    target.appendChild(header);
    var summary = el("p", { "data-field": "cards.summary", class: "status-warn" },
      "加载中…");
    target.appendChild(summary);
    var board = el("div", { id: "cards-board" });
    target.appendChild(board);

    function renderRows(data) {
      var cards = (data && data.cards) || [];
      var counts = (data && data.counts) || {};
      header.querySelector('[data-field="cards.total"]').textContent =
        String(counts.total === null || counts.total === undefined
          ? "-" : counts.total);
      var byState = counts.by_state || {};
      var parts = Object.keys(byState).sort().map(function (state) {
        return state + "=" + byState[state];
      });
      summary.textContent = "状态分布：" + (parts.join(" · ") || "-");
      summary.className = "";
      board.innerHTML = "";
      if (!cards.length) {
        board.appendChild(el("p", {}, "暂无卡片"));
        return;
      }
      var table = el("table", { id: "cards-table" });
      var head = el("tr", {});
      ["卡片", "标题", "状态", "owner"].forEach(function (name) {
        head.appendChild(el("th", {}, name));
      });
      var thead = el("thead", {});
      thead.appendChild(head);
      table.appendChild(thead);
      var body = el("tbody", {});
      cards.forEach(function (card) {
        var row = el("tr", {
          "data-card-id": card.id,
          "data-card-state": card.state
        });
        if (stateClass(card.state)) { row.classList.add(stateClass(card.state)); }
        row.appendChild(el("td", {}, card.id));
        row.appendChild(el("td", {}, card.title || "-"));
        var state = el("td", {}, card.state || "-");
        if (stateClass(card.state)) { state.classList.add(stateClass(card.state)); }
        row.appendChild(state);
        row.appendChild(el("td", {}, card.owner || "-"));
        body.appendChild(row);
      });
      table.appendChild(body);
      board.appendChild(table);
    }

    api("/api/cards").then(function (data) {
      renderRows(data);
    }).catch(function (err) {
      summary.textContent = "加载失败：" + err.message;
      summary.className = "status-danger";
    });
  }

  window.BeaconViews = window.BeaconViews || {};
  window.BeaconViews.cards = { render: render };
})();
