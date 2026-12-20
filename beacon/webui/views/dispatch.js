/* 灯台控制台 · 派活中心（C-4）
 * 左侧已批准草稿、右侧 agent 匹配预览；每条有「发布到 hive」按钮。
 * 发布前弹出 dry-run 预览（发给谁/哪个仓/什么 verify），
 * 确认后 POST /api/dispatch/publish {draft_id, agent}；预览本身不写 hive。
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

  function render(target, ctx) {
    var api = (ctx && ctx.api) || window.BeaconConsole.api;
    target.innerHTML = "";
    var header = el("div", { class: "view-header" });
    header.appendChild(el("h2", {}, "派活中心"));
    header.appendChild(el("span", { "data-field": "dispatch.count" }, "-"));
    target.appendChild(header);
    var message = el("p", {
      "data-field": "publish.message", class: "status-warn"
    }, "加载中…");
    target.appendChild(message);
    var layout = el("div", { class: "dispatch-layout" });
    var left = el("section", { id: "dispatch-drafts", class: "dash-card" });
    left.appendChild(el("h3", {}, "已批准草稿"));
    var draftList = el("div", {});
    left.appendChild(draftList);
    var right = el("section", { id: "dispatch-preview", class: "dash-card" });
    right.appendChild(el("h3", {}, "Agent 匹配预览"));
    var preview = el("div", { "data-field": "dispatch.preview" }, "-");
    right.appendChild(preview);
    layout.appendChild(left);
    layout.appendChild(right);
    target.appendChild(layout);

    function setMessage(text, cls) {
      message.textContent = text;
      message.className = cls || "";
    }

    function showPreview(draft) {
      preview.innerHTML = "";
      if (!draft) {
        preview.textContent = "-";
        return;
      }
      var rows = [
        ["草稿", draft.id],
        ["标题", draft.title],
        ["目标 agent", draft.agent || "（公共池）"],
        ["仓库", draft.repo || "-"],
        ["verify", draft.verify || "-"],
        ["路径", (draft.paths || []).join(", ") || "-"]
      ];
      var dl = el("dl", {});
      rows.forEach(function (pair) {
        dl.appendChild(el("dt", {}, pair[0]));
        dl.appendChild(el("dd", {}, pair[1]));
      });
      preview.appendChild(dl);
      preview.setAttribute("data-agent", draft.agent || "");
    }

    function publish(draft) {
      if (!draft.agent) {
        setMessage("该草稿没有匹配到 agent，无法发布（需先绑定身份）", "status-danger");
        return;
      }
      var plan = "将发布到 hive：\n草稿：" + draft.id + "\nagent：" +
        draft.agent + "\n仓库：" + (draft.repo || "-") +
        "\nverify：" + (draft.verify || "-");
      if (!window.confirm(plan)) { return; }
      setMessage("发布中：" + draft.id + " → " + draft.agent, "status-warn");
      api("/api/dispatch/publish", {
        method: "POST",
        body: { draft_id: draft.id, agent: draft.agent }
      }).then(function (data) {
        setMessage("已发布，卡片 " + (data.card_id || "-"), "status-ok");
        var idNode = target.querySelector('[data-field="publish.card_id"]');
        if (idNode) { idNode.textContent = String(data.card_id || "-"); }
      }).catch(function (err) {
        setMessage("发布失败：" + err.message, "status-danger");
      });
    }

    function renderDrafts(data) {
      var drafts = (data && data.drafts) || [];
      header.querySelector('[data-field="dispatch.count"]').textContent =
        String(drafts.length);
      draftList.innerHTML = "";
      if (!drafts.length) {
        draftList.appendChild(el("p", {}, "暂无已批准草稿"));
        return;
      }
      drafts.forEach(function (draft) {
        var card = el("div", { class: "draft-item", "data-draft-id": draft.id });
        card.appendChild(el("strong", {}, draft.id + " · " + draft.title));
        card.appendChild(el("p", {}, "agent：" + (draft.agent || "（公共池）") +
          " · 仓库：" + (draft.repo || "-")));
        var publishButton = el("button", {
          "data-action": "publish", "data-draft-id": draft.id
        }, "发布到 hive");
        publishButton.addEventListener("click", function () { publish(draft); });
        var previewButton = el("button", {
          "data-action": "preview", "data-draft-id": draft.id
        }, "预览");
        previewButton.addEventListener("click", function () { showPreview(draft); });
        card.appendChild(previewButton);
        card.appendChild(el("span", {}, " "));
        card.appendChild(publishButton);
        draftList.appendChild(card);
      });
      showPreview(drafts[0]);
    }

    function load() {
      setMessage("正在加载派活预览（dry-run，不写 hive）…", "status-warn");
      api("/api/dispatch/preview").then(function (data) {
        renderDrafts(data);
        setMessage("dry-run 预览已加载；点击发布后才会写 hive", "");
      }).catch(function (err) {
        setMessage("加载失败：" + err.message, "status-danger");
      });
    }

    target.appendChild(el("p", { "data-field": "publish.card_id", class: "status-ok" }, "-"));
    load();
  }

  window.BeaconViews = window.BeaconViews || {};
  window.BeaconViews.dispatch = { render: render };
})();
