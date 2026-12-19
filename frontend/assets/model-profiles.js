(() => {
  "use strict";

  const path = "/api/settings/ai/model-profiles";
  const providers = {
    openai_chat_completions: "OpenAI / 兼容接口",
    openai_responses: "OpenAI Responses",
    anthropic_messages: "Anthropic Claude",
    google_gemini: "Google Gemini",
    ollama_chat: "Ollama",
  };
  const number = value => Number.isSafeInteger(value) ? value.toLocaleString("zh-CN") : "—";
  const modelLabel = item => `${item.model} · ${providers[item.provider] || item.provider}`;

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text != null) element.textContent = text;
    return element;
  }

  function button(label, onClick, style = "secondary") {
    const element = node("button", `button button-compact button-${style}`, label);
    element.type = "button";
    element.addEventListener("click", onClick);
    return element;
  }

  function usagePanel(usage) {
    const panel = node("section", "mp-usage");
    const title = node("div", "mp-row");
    title.append(node("h3", "", "Token 用量"), node("span", "badge badge-muted", "本人全部店铺 · 累计"));
    const stats = node("div", "mp-stats");
    for (const [label, value] of [["总计", usage.total_tokens], ["输入", usage.input_tokens], ["输出", usage.output_tokens]]) {
      const item = node("div");
      item.append(node("small", "", label), node("strong", "", number(value)));
      stats.append(item);
    }
    panel.append(title, stats);
    if (usage.models.length) {
      const box = node("div", "mp-table");
      const table = node("table");
      const head = table.createTHead().insertRow();
      for (const label of ["模型 / 接口", "已上报 / 响应", "输入", "输出", "总计"]) head.append(node("th", "", label));
      const body = table.createTBody();
      for (const item of usage.models) {
        const row = body.insertRow();
        const name = row.insertCell();
        name.append(node("strong", "", item.model), node("small", "", providers[item.provider] || item.provider));
        row.insertCell().textContent = `${number(item.reported)} / ${number(item.responses)}`;
        for (const key of ["input_tokens", "output_tokens", "total_tokens"]) row.insertCell().textContent = number(item[key]);
      }
      box.append(table);
      panel.append(box, node("p", "", `共 ${number(usage.responses)} 次响应，其中备用模型 ${number(usage.fallback_responses)} 次。`));
    } else {
      panel.append(node("p", "", "暂无生成记录。使用智能客服或智能运维后，可在这里查看用量。"));
    }
    panel.append(node("p", "", "按接口和模型汇总服务商返回的用量，含重试，不含连接测试。缺失项显示为 —，不参与累计。部分模型的总计还包含思考用量。"));
    return panel;
  }

  function mount(root, env) {
    const panel = node("section", "model-profiles");
    const head = node("div", "mp-row");
    const status = node("p", "mp-status");
    status.setAttribute("role", "status");
    const controls = node("fieldset", "mp-controls");
    controls.setAttribute("aria-label", "模型方案设置");
    const refresh = button("刷新方案与用量", () => load());
    head.append(node("h3", "", "模型方案"), refresh);
    panel.append(head, status, controls);
    root.replaceChildren(panel);
    let disposed = false;
    let busy = false;
    const valid = () => !disposed && panel.parentNode === root && env.valid();

    function setBusy(value, text = "") {
      busy = controls.disabled = refresh.disabled = value;
      panel.setAttribute("aria-busy", String(value));
      status.textContent = text;
    }

    async function load() {
      if (!valid() || busy) return;
      setBusy(true, "正在读取模型方案…");
      try {
        const data = await env.api(path, {});
        if (!valid()) return;
        render(data);
        setBusy(false);
      } catch {
        if (!valid()) return;
        controls.replaceChildren();
        setBusy(false, "暂时无法读取模型方案，请刷新重试。");
      }
    }

    async function save(data, action, fields, message) {
      if (!valid() || busy) return;
      const [method, suffix] = {
        backup: ["POST", ""], primary: ["PUT", "/primary"], secondary: ["PUT", "/secondary"], delete: ["DELETE", ""],
      }[action];
      setBusy(true, "正在保存…");
      let updateConnection = false;
      try {
        await env.api(path + suffix, { method, body: JSON.stringify({
          expected_revision: data.revision, expected_version: data.version, confirm: true, ...fields,
        }) });
        if (!valid()) return;
        env.toast(message, "success");
        updateConnection = action === "primary";
      } catch (error) {
        if (!valid()) return;
        const stale = error.code === "revision_conflict" || error.code === "profile_not_found";
        env.toast(stale ? "连接或方案已变更，请核对最新设置后重试" : (error.message || "方案保存失败"), "error");
        if (!stale) {
          setBusy(false);
          return;
        }
        updateConnection = true;
      }
      if (updateConnection && valid()) {
        try {
          await env.refresh();
        } catch {
          if (valid()) env.toast("请刷新页面，核对上方统一连接", "warning");
        }
      }
      if (!valid()) return;
      setBusy(false);
      await load();
    }

    function render(data) {
      controls.replaceChildren();
      const active = data.profiles.find(p => p.id === data.primary_id);
      const secondary = data.profiles.find(p => p.id === data.secondary_id);
      const summary = node("div", "mp-summary");
      const main = node("div");
      main.append(node("small", "", "当前主模型"), node("strong", "", data.verified ? (active?.name || data.model) : "尚未保存统一连接"));
      if (data.verified) main.append(node("small", "", modelLabel(data)));
      const backup = node("div");
      backup.append(node("small", "", "自动备用"), node("strong", "", secondary?.name || "未启用"));
      if (secondary) backup.append(node("small", "", modelLabel(secondary)));
      summary.append(main, backup);
      controls.append(summary, node("p", "", "客服回复、预览和资料整理遇到超时、限流或服务暂时不可用时，才会将同一份内容发给备用模型一次。连接测试和智能运维工具不会切换。"));
      if (!data.verified) {
        controls.append(node("p", "mp-tip", "请先在上方测试并保存统一连接，或从下方的备份中选择主模型。"));
      } else if (!active) {
        const form = node("form", "mp-backup");
        const label = node("label", "field-group");
        const input = node("input");
        input.maxLength = 48;
        input.required = true;
        input.placeholder = "例如，日常客服";
        input.autocomplete = "off";
        label.append(node("span", "", "方案名称"), input);
        const submit = node("button", "button button-primary", "备份当前连接");
        submit.type = "submit";
        form.append(label, submit);
        form.addEventListener("submit", event => {
          event.preventDefault();
          const name = input.value.trim();
          if (!name) return input.focus();
          save(data, "backup", { name }, "当前连接已加密备份");
        });
        controls.append(form);
      }
      controls.append(node("p", "", "添加新模型前，请先备份当前连接，再到上方测试并保存新连接。更换主模型或重新保存统一连接后，需重新指定备用模型。删除统一密钥后，加密备份仍会保留，可在下方单独删除。"));
      for (const profile of data.profiles) {
        const row = node("article", "mp-row mp-profile");
        const isMain = profile.id === data.primary_id;
        const isSecondary = profile.id === data.secondary_id;
        const identity = node("div", "mp-identity");
        const name = node("div", "mp-actions");
        name.append(node("strong", "", profile.name));
        if (isMain || isSecondary) name.append(node("span", `badge badge-${isMain ? "green" : "amber"}`, isMain ? "主模型" : "备用"));
        identity.append(name, node("small", "", modelLabel(profile)));
        const actions = node("div", "mp-actions");
        const selection = { profile_id: profile.id };
        if (!isMain) {
          actions.append(button("设为主模型", () => {
            if (window.confirm(`将「${profile.name}」设为本人所有店铺的统一连接？当前连接会被替换，自动备用将关闭。`)) {
              save(data, "primary", selection, "主模型已切换");
            }
          }));
          if (data.verified) actions.append(button(isSecondary ? "关闭备用" : "设为备用", () => {
            if (isSecondary || window.confirm(`启用「${profile.name}」后，所有店铺在主模型临时故障时，会将相同的对话或商品资料发送给该服务商。确认启用？`)) {
              save(data, "secondary", { profile_id: isSecondary ? null : profile.id }, isSecondary ? "自动备用已关闭" : "备用模型已启用");
            }
          }));
        }
        actions.append(button("删除备份", () => {
          if (window.confirm(`删除「${profile.name}」的加密备份？${isSecondary ? "自动备用将关闭。" : "当前统一连接保持不变。"}`)) {
            save(data, "delete", selection, "备份已删除");
          }
        }, "danger"));
        row.append(identity, actions);
        controls.append(row);
      }
      controls.append(usagePanel(data.usage));
    }

    load();
    return () => {
      disposed = true;
      panel.remove();
    };
  }

  window.ModelProfiles = { mount };
})();
