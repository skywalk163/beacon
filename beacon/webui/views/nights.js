/* 灯台控制台 · 夜跑记录（C-5）
 * 夜跑产物列表：日期 / 领·完·失败 / verify 门禁 / 影子日志条数；
 * 点击某夜展开「晨报摘要」（停止原因、迭代次数、preflight 结论）。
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

  function show(value) {
    return value === null || value === undefined ? "null" : String(value);
  }

  function gate(value) {
    if (value === true) { return "通过"; }
    if (value === false) { return "未通过"; }
    return "null";
  }

  function render(target, ctx) {
    var api = (ctx && ctx.api) || window.BeaconConsole.api;
    target.innerHTML = "";
    var header = el("div", { class: "view-header" });
    header.appendChild(el("h2", {}, "夜跑记录"));
    header.appendChild(el("span", { "data-field": "nights.count" }, "-"));
    target.appendChild(header);
    var message = el("p", { "data-field": "nights.message", class: "status-warn" },
      "加载中…");
    target.appendChild(message);
    var list = el("div", { id: "nights-list" });
    target.appendChild(list);
    var detail = el("section", {
      id: "night-report", class: "dash-card", hidden: "hidden"
    });
    detail.appendChild(el("h3", {}, "晨报摘要"));
    var detailBody = el("div", { "data-field": "nights.report" }, "-");
    detail.appendChild(detailBody);
    target.appendChild(detail);

    function renderDetail(item) {
      detailBody.innerHTML = "";
      var rows = [
        ["日期", item.date],
        ["目录", item.dir],
        ["领取 / 完成 / 失败",
          show(item.claimed) + " / " + show(item.done) + " / " + show(item.failed)],
        ["迭代次数", show(item.iterations)],
        ["夜跑结果", gate(item.ok)],
        ["verify 门禁", gate(item.verify_ok)],
        ["preflight", gate(item.preflight_ok)],
        ["停止原因", item.stop_reason || "-"],
        ["影子日志条数", show(item.shadow_entries)]
      ];
      var dl = el("dl", {});
      rows.forEach(function (pair) {
        dl.appendChild(el("dt", {}, pair[0]));
        dl.appendChild(el("dd", {}, pair[1]));
      });
      detailBody.appendChild(dl);
      detail.hidden = false;
    }

    function renderRows(items) {
      list.innerHTML = "";
      header.querySelector('[data-field="nights.count"]').textContent =
        String(items.length);
      if (!items.length) {
        list.appendChild(el("p", {}, "暂无夜跑记录"));
        return;
      }
      var table = el("table", { id: "nights-table" });
      var head = el("tr", {});
      ["日期", "领取", "完成", "失败", "verify", "影子日志", "操作"].forEach(
        function (name) { head.appendChild(el("th", {}, name)); });
      var thead = el("thead", {});
      thead.appendChild(head);
      table.appendChild(thead);
      var body = el("tbody", {});
      items.forEach(function (item) {
        var row = el("tr", { "data-night-dir": item.dir });
        row.appendChild(el("td", {}, item.date));
        row.appendChild(el("td", {}, show(item.claimed)));
        row.appendChild(el("td", {}, show(item.done)));
        row.appendChild(el("td", {}, show(item.failed)));
        var verify = el("td", {}, gate(item.verify_ok));
        if (item.verify_ok === true) { verify.className = "status-ok"; }
        if (item.verify_ok === false) { verify.className = "status-danger"; }
        row.appendChild(verify);
        row.appendChild(el("td", {}, show(item.shadow_entries)));
        var ops = el("td", {});
        var button = el("button", {
          "data-action": "view-report", "data-night-dir": item.dir
        }, "查看晨报");
        button.addEventListener("click", function () { renderDetail(item); });
        ops.appendChild(button);
        row.appendChild(ops);
        body.appendChild(row);
      });
      table.appendChild(body);
      list.appendChild(table);
    }

    api("/api/nights").then(function (data) {
      renderRows((data && data.nights) || []);
      message.textContent = "点击「查看晨报」查看当夜门禁与停止原因";
      message.className = "";
    }).catch(function (err) {
      message.textContent = "加载失败：" + err.message;
      message.className = "status-danger";
    });
  }

  window.BeaconViews = window.BeaconViews || {};
  window.BeaconViews.nights = { render: render };
})();
