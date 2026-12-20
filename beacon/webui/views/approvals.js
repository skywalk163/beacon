/* 灯台控制台 · 草稿审批（C-4）
 * 展示待审草稿（标题/风险/路径/verify），通过或驳回；高风险二次确认。
 * 所有写操作走 /api/approvals/<id>/approve|reject（后端权限 + 哈希链）。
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

  function riskClass(risk) {
    var low = String(risk || "").toLowerCase();
    if (low === "high" || low === "critical") { return "status-danger"; }
    if (low === "medium") { return "status-warn"; }
    return "";
  }

  function render(target, ctx) {
    var api = (ctx && ctx.api) || window.BeaconConsole.api;
    target.innerHTML = "";
    var header = el("div", { class: "view-header" });
    header.appendChild(el("h2", {}, "草稿审批"));
    header.appendChild(el("span", { "data-field": "approvals.count" }, "-"));
    target.appendChild(header);
    var list = el("div", { id: "approvals-list" });
    target.appendChild(list);
    var message = el("p", { "data-field": "approvals.message", class: "status-warn" }, "加载中…");
    target.appendChild(message);

    function setMessage(text, cls) {
      message.textContent = text;
      message.className = cls || "";
    }

    function review(draft, action) {
      var label = action === "approve" ? "通过" : "驳回";
      if (String(draft.risk).toLowerCase() === "high") {
        if (!window.confirm("高风险草稿 " + draft.id + "，确认" + label + "？")) {
          return;
        }
      }
      setMessage(label + "中：" + draft.id, "status-warn");
      api("/api/approvals/" + encodeURIComponent(draft.id) + "/" + action, {
        method: "POST",
        body: {}
      }).then(function () {
        setMessage("已" + label + "：" + draft.id, "status-ok");
        load();
      }).catch(function (err) {
        setMessage(label + "失败：" + err.message, "status-danger");
      });
    }

    function renderRows(data) {
      var items = (data && data.approvals) || [];
      var count = header.querySelector('[data-field="approvals.count"]');
      count.textContent = String(items.length);
      list.innerHTML = "";
      if (!items.length) {
        list.appendChild(el("p", {}, "暂无待审草稿"));
        return;
      }
      var table = el("table", { id: "approvals-table" });
      var head = el("tr", {});
      ["ID", "标题", "风险", "路径", "verify", "操作"].forEach(function (name) {
        head.appendChild(el("th", {}, name));
      });
      table.appendChild(el("thead", {}, "")).appendChild(head);
      var body = el("tbody", {});
      items.forEach(function (draft) {
        var row = el("tr", { "data-draft-id": draft.id });
        row.appendChild(el("td", {}, draft.id));
        row.appendChild(el("td", {}, draft.title));
        var risk = el("td", {}, draft.risk || "-");
        if (riskClass(draft.risk)) { risk.className = riskClass(draft.risk); }
        row.appendChild(risk);
        row.appendChild(el("td", {}, (draft.paths || []).join(", ")));
        row.appendChild(el("td", {}, draft.verify || "-"));
        var ops = el("td", {});
        var approve = el("button", {
          "data-action": "approve", "data-draft-id": draft.id
        }, "通过");
        var reject = el("button", {
          "data-action": "reject", "data-draft-id": draft.id
        }, "驳回");
        approve.addEventListener("click", function () { review(draft, "approve"); });
        reject.addEventListener("click", function () { review(draft, "reject"); });
        ops.appendChild(approve);
        ops.appendChild(el("span", {}, " "));
        ops.appendChild(reject);
        row.appendChild(ops);
        body.appendChild(row);
      });
      table.appendChild(body);
      list.appendChild(table);
    }

    function load() {
      api("/api/approvals").then(function (data) {
        renderRows(data);
        setMessage("", "");
      }).catch(function (err) {
        setMessage("加载失败：" + err.message, "status-danger");
      });
    }

    load();
  }

  window.BeaconViews = window.BeaconViews || {};
  window.BeaconViews.approvals = { render: render };
})();
