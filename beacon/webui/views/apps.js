/* 灯台控制台 · 我的应用（V13 A-6 · T-1175）
 * 三块：我的应用（列表 + 创建表单 + 发布模板）/ 模板市场标签页 / 自然语言造应用
 * 数据全部来自 /api/apps、/api/apps/templates、/api/apps/intent、
 * /api/apps/<id>/publish；无外部依赖 / 构建链，错误提示全中文。
 */
(function () {
  "use strict";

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

  function fmt(value) {
    if (value === undefined || value === null || value === "") { return "-"; }
    if (typeof value === "object") { return JSON.stringify(value); }
    return String(value);
  }

  function errMessage(err) {
    var data = (err && err.data) || {};
    return data.message || data.reason || (err && err.message) || "请求失败";
  }

  function render(target, ctx) {
    var api = (ctx && ctx.api) ||
      (window.BeaconConsole && window.BeaconConsole.api);
    target.innerHTML = "";
    target.appendChild(el("h2", {}, "我的应用"));

    var message = el("p", { class: "apps-message", "data-field": "apps.message" }, "");
    function say(text, danger) {
      message.textContent = text;
      message.className = danger ? "apps-message status-danger" : "apps-message";
    }

    var tabs = el("div", { class: "apps-tabs", role: "tablist" });
    var panels = {};
    var tabDefs = [
      ["apps", "我的应用"],
      ["market", "模板市场"],
      ["intent", "自然语言造应用"]
    ];
    var tabButtons = {};
    function showTab(name) {
      tabDefs.forEach(function (def) {
        var active = def[0] === name;
        tabButtons[def[0]].classList.toggle("active", active);
        tabButtons[def[0]].setAttribute("aria-selected", active ? "true" : "false");
        panels[def[0]].hidden = !active;
      });
    }
    tabDefs.forEach(function (def) {
      var btn = el("button", { type: "button", "data-tab": def[0], role: "tab" }, def[1]);
      btn.addEventListener("click", function () { showTab(def[0]); });
      tabButtons[def[0]] = btn;
      tabs.appendChild(btn);
    });
    target.appendChild(tabs);
    target.appendChild(message);

    tabDefs.forEach(function (def) {
      var panel = el("section", { "data-panel": def[0], class: "apps-panel" });
      panels[def[0]] = panel;
      target.appendChild(panel);
    });

    // -- 我的应用：创建表单 + 列表 --------------------------------------
    var appsPanel = panels.apps;
    var createForm = el("form", { class: "apps-create-form", "data-form": "create-app" });
    var nameInput = el("input", { type: "text", name: "name", placeholder: "应用名称，例如：财务对账应用" });
    var templateSelect = el("select", { name: "template_ref" });
    var createButton = el("button", { type: "submit" }, "创建应用");
    createForm.appendChild(el("label", {}, "应用名称"));
    createForm.appendChild(nameInput);
    createForm.appendChild(el("label", {}, "选择模板"));
    createForm.appendChild(templateSelect);
    createForm.appendChild(createButton);
    appsPanel.appendChild(createForm);

    var appsList = el("div", { class: "apps-list", "data-list": "apps" });
    appsPanel.appendChild(el("h3", {}, "我的应用列表"));
    appsPanel.appendChild(appsList);

    var templatesCache = [];

    function loadTemplates() {
      return api("/api/apps/templates").then(function (data) {
        templatesCache = (data && data.templates) || [];
        templateSelect.innerHTML = "";
        if (!templatesCache.length) {
          templateSelect.appendChild(el("option", { value: "" }, "暂无可用模板"));
          return data;
        }
        templatesCache.forEach(function (tpl) {
          var option = el("option", { value: tpl.id },
            tpl.title + "（风险 " + fmt(tpl.risk_level) + "）");
          templateSelect.appendChild(option);
        });
        return data;
      });
    }

    function renderApps(items) {
      appsList.innerHTML = "";
      if (!items || !items.length) {
        appsList.appendChild(el("p", { "data-empty": "apps" }, "还没有应用，先在上方创建一个吧"));
        return;
      }
      items.forEach(function (app) {
        var card = el("article", { class: "app-card", "data-app-id": app.id });
        card.appendChild(el("h4", {}, fmt(app.name) + "（" + fmt(app.id) + "）"));
        var dl = el("dl");
        [
          ["状态", app.status === "archived" ? "已归档" : "启用中"],
          ["模板", app.template_ref],
          ["风险等级", app.risk_level],
          ["权限", app.permissions],
          ["预算默认值", app.budget_defaults],
          ["工作流", app.workflow_ref],
          ["组织/团队", fmt(app.org) + " / " + fmt(app.team)]
        ].forEach(function (pair) {
          dl.appendChild(el("dt", {}, pair[0]));
          dl.appendChild(el("dd", {}, fmt(pair[1])));
        });
        card.appendChild(dl);
        var publishBtn = el("button", { type: "button", "data-action": "publish" }, "发布为模板");
        publishBtn.addEventListener("click", function () {
          publishBtn.disabled = true;
          api("/api/apps/" + encodeURIComponent(app.id) + "/publish", {
            method: "POST", body: {}
          }).then(function (data) {
            say("已发布模板：" + ((data.template && data.template.id) || ""), false);
            loadApps();
            loadMarket();
          }).catch(function (err) {
            say("发布失败：" + errMessage(err), true);
          }).then(function () { publishBtn.disabled = false; });
        });
        card.appendChild(publishBtn);
        appsList.appendChild(card);
      });
    }

    function loadApps() {
      return api("/api/apps").then(function (data) {
        renderApps((data && data.apps) || []);
        return data;
      }).catch(function (err) {
        say("加载应用列表失败：" + errMessage(err), true);
      });
    }

    createForm.addEventListener("submit", function (event) {
      event.preventDefault();
      var name = String(nameInput.value || "").trim();
      var templateRef = String(templateSelect.value || "").trim();
      if (!name) { say("请填写应用名称", true); return; }
      if (!templateRef) { say("请选择应用模板", true); return; }
      createButton.disabled = true;
      api("/api/apps", {
        method: "POST", body: { name: name, template_ref: templateRef }
      }).then(function (data) {
        var created = (data && data.app) || {};
        say("创建成功：" + fmt(created.name) + "（" + fmt(created.id) + "）", false);
        nameInput.value = "";
        loadApps();
      }).catch(function (err) {
        say("创建失败：" + errMessage(err), true);
      }).then(function () { createButton.disabled = false; });
    });

    // -- 模板市场 --------------------------------------------------------
    var marketPanel = panels.market;
    var builtinList = el("div", { class: "templates-builtin", "data-list": "builtin-templates" });
    var marketList = el("div", { class: "templates-market", "data-list": "market-templates" });
    var refreshMarket = el("button", { type: "button", "data-action": "refresh-market" }, "刷新模板市场");
    marketPanel.appendChild(el("h3", {}, "内置模板"));
    marketPanel.appendChild(builtinList);
    marketPanel.appendChild(el("h3", {}, "已发布模板"));
    marketPanel.appendChild(marketList);
    marketPanel.appendChild(refreshMarket);
    refreshMarket.addEventListener("click", function () { loadMarket(); });

    function renderMarket(data) {
      var builtin = (data && data.templates) || [];
      var market = (data && data.market) || [];
      builtinList.innerHTML = "";
      builtin.forEach(function (tpl) {
        var row = el("article", { class: "template-card", "data-template-id": tpl.id });
        row.appendChild(el("h4", {}, fmt(tpl.title)));
        row.appendChild(el("p", {}, "风险：" + fmt(tpl.risk_level)
          + " · 预算：" + fmt(tpl.budget_defaults)
          + " · 工作流：" + fmt(tpl.workflow_ref)));
        builtinList.appendChild(row);
      });
      marketList.innerHTML = "";
      if (!market.length) {
        marketList.appendChild(el("p", { "data-empty": "market" }, "当前组织还没有已发布模板"));
        return;
      }
      market.forEach(function (tpl) {
        var row = el("article", { class: "template-card", "data-market-id": tpl.id });
        row.appendChild(el("h4", {}, fmt(tpl.title) + "（" + fmt(tpl.id) + "）"));
        row.appendChild(el("p", {}, "状态：" + fmt(tpl.status)
          + " · 风险：" + fmt(tpl.risk_level)
          + " · 发布人：" + fmt(tpl.publisher)
          + " · 订阅：" + fmt(tpl.subscribe_count)));
        marketList.appendChild(row);
      });
    }

    function loadMarket() {
      return api("/api/apps/templates").then(function (data) {
        renderMarket(data);
        return data;
      }).catch(function (err) {
        say("加载模板市场失败：" + errMessage(err), true);
      });
    }

    // -- 自然语言造应用 --------------------------------------------------
    var intentPanel = panels.intent;
    var intentForm = el("form", { class: "apps-intent-form", "data-form": "intent" });
    var intentInput = el("textarea", { name: "text", rows: "3",
      placeholder: "用大白话描述，例如：建个财务对账应用 / 帮我每天巡检三个仓的 CI" });
    var intentButton = el("button", { type: "submit" }, "解析意图");
    intentForm.appendChild(intentInput);
    intentForm.appendChild(intentButton);
    intentPanel.appendChild(intentForm);
    var intentResult = el("div", { class: "intent-result", "data-field": "intent.result" });
    intentPanel.appendChild(intentResult);

    function renderIntent(data) {
      intentResult.innerHTML = "";
      var parsed = (data && data.intent) || {};
      var dl = el("dl");
      [
        ["来源", parsed.source === "llm" ? "大模型（llm）" : "规则兜底（rule）"],
        ["类型", parsed.kind],
        ["标题", parsed.title],
        ["优先级", parsed.priority],
        ["推荐模板", parsed.suggested_template || "-"]
      ].forEach(function (pair) {
        dl.appendChild(el("dt", {}, pair[0]));
        dl.appendChild(el("dd", {}, fmt(pair[1])));
      });
      intentResult.appendChild(dl);
      if (data.app_draft) {
        var useBtn = el("button", { type: "button", "data-action": "use-draft" },
          "用此草稿创建应用");
        useBtn.addEventListener("click", function () {
          nameInput.value = data.app_draft.name || "";
          templateSelect.value = data.app_draft.template_ref || "";
          showTab("apps");
          say("已填入草稿，确认后点击「创建应用」", false);
        });
        intentResult.appendChild(useBtn);
      } else if (data.goal_draft) {
        intentResult.appendChild(el("p", {},
          "已生成目标草稿：" + fmt(data.goal_draft.title)
          + " · 优先级 " + fmt(data.goal_draft.priority)));
      }
    }

    intentForm.addEventListener("submit", function (event) {
      event.preventDefault();
      var text = String(intentInput.value || "").trim();
      if (!text) { say("请输入你的需求描述", true); return; }
      intentButton.disabled = true;
      api("/api/apps/intent", { method: "POST", body: { text: text } })
        .then(function (data) {
          renderIntent(data);
          say("意图解析完成", false);
        }).catch(function (err) {
          say("意图解析失败：" + errMessage(err), true);
        }).then(function () { intentButton.disabled = false; });
    });

    showTab("apps");
    loadTemplates().then(loadApps).then(loadMarket);
  }

  window.BeaconViews = window.BeaconViews || {};
  window.BeaconViews.apps = { render: render };
})();