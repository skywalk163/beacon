/* 灯台控制台 · 知识库（C-5）
 * 共脑检索：关键词 → /api/knowledge；展示类别/来源/反馈分；
 * 复核队列条目（status=review/pending）显式标记；私有知识由后端 scope 过滤。
 */
(function () {
  "use strict";

  var REVIEW_STATES = ["review", "pending", "needs_review", "unverified"];

  function el(tag, attrs, text) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      node.setAttribute(key, attrs[key]);
    });
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }

  function isReview(entry) {
    if (entry.needs_review === true) { return true; }
    return REVIEW_STATES.indexOf(String(entry.status || "").toLowerCase()) >= 0;
  }

  function render(target, ctx) {
    var api = (ctx && ctx.api) || window.BeaconConsole.api;
    target.innerHTML = "";
    var header = el("div", { class: "view-header" });
    header.appendChild(el("h2", {}, "知识库 · 共脑检索"));
    header.appendChild(el("span", { "data-field": "knowledge.count" }, "-"));
    target.appendChild(header);

    var form = el("form", { id: "knowledge-search" });
    var input = el("input", {
      type: "search", name: "q", "data-field": "knowledge.query",
      placeholder: "输入关键词，例如：审批 / 夜跑 / 成本"
    });
    var button = el("button", { type: "submit" }, "检索");
    form.appendChild(input);
    form.appendChild(el("span", {}, " "));
    form.appendChild(button);
    target.appendChild(form);

    var message = el("p", { "data-field": "knowledge.message", class: "status-warn" },
      "加载中…");
    target.appendChild(message);
    var list = el("div", { id: "knowledge-list" });
    target.appendChild(list);

    function paint(entries) {
      list.innerHTML = "";
      var count = header.querySelector('[data-field="knowledge.count"]');
      count.textContent = String(entries.length);
      if (!entries.length) {
        list.appendChild(el("p", {}, "没有命中的知识条目"));
        return;
      }
      entries.forEach(function (entry) {
        var card = el("article", {
          class: "dash-card knowledge-item",
          "data-entry-id": entry.id,
          "data-review": isReview(entry) ? "1" : "0"
        });
        var title = el("h3", {}, entry.title || entry.id);
        if (isReview(entry)) {
          title.appendChild(el("span", { class: "status-warn" }, " · 待复核"));
        }
        card.appendChild(title);
        var meta = [
          "类别：" + (entry.category || "-"),
          "来源：" + (entry.source || "-"),
          "置信度：" + (entry.confidence === null || entry.confidence === undefined
            ? "null" : entry.confidence),
          "反馈分：" + (entry.feedback_score === null ||
            entry.feedback_score === undefined ? "null" : entry.feedback_score),
          "可见性：" + (entry.visibility || "-")
        ];
        meta.forEach(function (line) { card.appendChild(el("p", {}, line)); });
        if (entry.content) {
          card.appendChild(el("p", { class: "knowledge-content" }, entry.content));
        }
        list.appendChild(card);
      });
    }

    function load() {
      var query = input.value ? input.value.trim() : "";
      message.textContent = "检索中…";
      message.className = "status-warn";
      var path = "/api/knowledge" + (query
        ? "?q=" + encodeURIComponent(query) : "");
      api(path).then(function (data) {
        paint((data && data.entries) || []);
        message.textContent = "已按租户/项目可见性过滤";
        message.className = "";
      }).catch(function (err) {
        message.textContent = "检索失败：" + err.message;
        message.className = "status-danger";
      });
    }

    form.addEventListener("submit", function (event) {
      event.preventDefault();
      load();
    });
    load();
  }

  window.BeaconViews = window.BeaconViews || {};
  window.BeaconViews.knowledge = { render: render };
})();
