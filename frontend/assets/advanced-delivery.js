(() => {
  "use strict";
  const endpoint = "/api/bot/advanced-delivery";
  const modes = { all: "整件商品", sku_id: "按 SKU ID", sku_name: "按规格全名" };
  const kinds = { template: "已有模板", image: "图片", api: "API 返回文字" };
  const labels = { redeem: "卡密", material: "文字", pan: "网盘" };
  const element = (tag, text = "", style = "") => {
    const node = document.createElement(tag);
    node.className = style;
    node.textContent = text;
    return node;
  };
  function button(text, action, style = "secondary") {
    const node = element("button", text, `button button-compact button-${style}`);
    node.type = "button";
    node.onclick = action;
    return node;
  }
  function select(label, options, value) {
    const control = element("select");
    control.setAttribute("aria-label", label);
    for (const [key, name, disabled] of options) {
      const option = new Option(name, key);
      option.disabled = !!disabled;
      control.add(option);
    }
    control.value = value;
    return control;
  }
  function field(label, control) {
    const node = element("label", "", "ad-field");
    node.append(element("span", label), control);
    return node;
  }
  function checkbox(label, checked = false) {
    const node = element("label", "", "ad-check");
    const input = element("input");
    input.type = "checkbox";
    input.checked = checked;
    node.append(input, element("span", label));
    return node;
  }

  function mount(root, env, selectedItemId = "") {
    const panel = element("section", "", "advanced-delivery");
    root.replaceChildren(panel);
    let active = true, busy = false, generation = 0, data, products, current = String(selectedItemId);
    const valid = () => active && env.valid();
    const status = id => data.profiles[id] ? (data.profiles[id].enabled ? modes[data.profiles[id].match] : "已暂停")
      : id in data.bindings ? "原模板" : "未配置";
    const title = p => `${p.title || p.name || "商品"} · ${p.id}（${status(p.id)}）`;

    async function load() {
      const token = ++generation;
      panel.replaceChildren(element("p", "正在读取发货规则…"));
      try {
        const result = await env.api(endpoint);
        if (!valid() || token !== generation) return;
        data = result;
        if (!env.products().length) await env.refresh();
        if (!valid() || token !== generation) return;
        products = env.products().filter(p => /^\d{1,64}$/.test(String(p.id)));
        if (!products.length) {
          panel.replaceChildren(element("p", "同步店铺商品后可配置按规格发货。"), button("刷新", load));
          return;
        }
        if (selectedItemId && (!products.some(p => String(p.id) === current) || !data.profiles[current])) {
          panel.replaceChildren(element("p", "该商品已不再使用独立发货规则。"));
          return;
        }
        if (!products.some(p => String(p.id) === current)) current = String(products[0].id);
        render();
      } catch (err) {
        if (valid() && token === generation) panel.replaceChildren(element("p", err.message || "读取失败"), button("重试", load));
      }
    }

    async function save(change) {
      if (!valid() || busy) return;
      busy = true;
      panel.inert = true;
      try {
        const body = JSON.stringify({ revision: data.revision, item_id: current, ...change });
        const result = await env.api(endpoint, { method: "PUT", body });
        if (!valid()) return;
        env.toast(change.targets ? `已复制到 ${result.count} 个商品` : "发货配置已保存", "success");
        try { await env.refresh(); } catch { /* Reload our own account-scoped state below. */ }
        if (valid() && selectedItemId && !change.targets) return env.close();
        if (valid()) await load();
      } catch (err) {
        if (valid()) env.toast(err.message || "保存失败，请刷新后重试", "error");
      } finally {
        busy = false;
        panel.inert = false;
      }
    }

    function render() {
      const token = ++generation;
      const saved = data.profiles[current];
      const source = select("发货商品", products.map(p => [String(p.id), title(p)]), current);
      const head = element("div", "", "ad-line");
      head.append(element("h3", selectedItemId ? products.find(p => String(p.id) === current)?.title || current : "发货规则"), button("刷新配置", load));
      const mode = select("匹配方式", Object.entries(modes), saved?.match || "all");
      const enabled = checkbox("启用自动发货", saved?.enabled ?? true);
      const selectors = element("div", "", "ad-selectors");
      if (!selectedItemId) selectors.append(field("发货商品", source));
      selectors.append(field("匹配方式", mode), enabled);
      const rules = element("div", "", "ad-rules");
      const hint = element("p");
      const list = element("datalist");
      list.id = "advanced-sku-" + token;
      let hints = [], dirty = false;
      const templates = [["", "选择已有模板"], ...data.templates.map(t => [t.id,
        `${labels[t.delivery]} · ${t.name}${t.enabled ? "" : "（停用）"}`, !t.enabled])];
      const original = data.bindings[current];
      const initial = saved?.rules || [{ sku: "", delivery: "template", template_id: original || "" }];
      const rows = [];
      const add = button("添加规格", () => { dirty = true; addRule(); });
      const controls = element("div", "", "ad-line ad-actions");
      controls.append(add, button("保存发货配置", () => {
        const entries = rows.map(read => read());
        if (entries.some(entry => (mode.value !== "all" && !entry.sku) || (entry.delivery === "template" && !entry.template_id))) {
          env.toast("请补全规格和模板", "error");
          return;
        }
        save({ profile: { enabled: enabled.firstChild.checked, match: mode.value, rules: entries } });
      }, "primary"));
      if (saved) controls.append(button("恢复原配置", () => {
        if (window.confirm("删除本商品的高级配置？原有模板绑定将重新生效。")) save({ profile: null });
      }));

      function addRule(rule = { sku: "", delivery: "template" }) {
        const row = element("div", "", "ad-rule");
        const sku = element("input");
        sku.setAttribute("list", list.id);
        sku.placeholder = mode.value === "sku_id" ? "选择或填写 SKU ID" : "选择或填写规格全名";
        sku.setAttribute("aria-label", sku.placeholder);
        sku.maxLength = 160;
        sku.value = rule.sku;
        if (mode.value !== "all") row.append(field(mode.value === "sku_id" ? "SKU ID" : "规格全名", sku));
        const kind = select("交付方式", Object.entries(kinds), rule.delivery);
        const choice = select("发货模板", templates, rule.template_id || "");
        if (rule.template_id && !choice.value) choice.add(new Option("模板失效，请重新选择", "", true, true));
        const url = element("input");
        url.type = "url";
        url.autocomplete = "off";
        url.maxLength = 2048;
        url.setAttribute("aria-label", "公网 HTTPS 地址");
        const destination = field("发货模板", choice);
        function update() {
          url.placeholder = saved && kind.value === rule.delivery ? "已保存地址，留空沿用" : "https://…";
          destination.firstChild.textContent = { template: "发货模板", image: "图片地址", api: "API 地址" }[kind.value];
          destination.lastChild.replaceWith(kind.value === "template" ? choice : url);
        }
        kind.onchange = () => { url.value = ""; update(); };
        update();
        row.append(field("交付方式", kind), destination);
        const read = () => {
          const entry = { sku: sku.value.trim(), delivery: kind.value };
          if (kind.value === "template") entry.template_id = choice.value;
          else if (url.value.trim()) entry.url = url.value.trim();
          return entry;
        };
        rows.push(read);
        if (mode.value !== "all") row.append(button("移除", () => {
          dirty = true;
          rows.splice(rows.indexOf(read), 1);
          row.remove();
          add.disabled = false;
          if (!rows.length) addRule();
        }));
        rules.append(row);
        add.disabled = rows.length >= 100;
      }
      function renderHints() {
        hint.hidden = mode.value === "all";
        hint.textContent = "仅精确匹配订单规格，缺失或未匹配转人工。" + (hints.length ? "候选来自已有商品资料，请核对。" : "暂无候选，可手动填写。优先使用 SKU ID。");
        list.replaceChildren(...hints.filter(h => h[mode.value]).map(h => new Option(h.sku_name || h.sku_id, h[mode.value])));
      }
      function resetRows() {
        rules.replaceChildren();
        rows.length = 0;
        add.hidden = mode.value === "all";
        if (mode.value === (saved?.match || "all")) initial.forEach(addRule);
        else addRule();
        renderHints();
      }
      source.onchange = () => {
        if (dirty && !window.confirm("切换商品会放弃未保存的更改，继续吗？")) { source.value = current; return; }
        current = source.value;
        render();
      };
      mode.onchange = resetRows;
      for (const group of [rules, selectors]) group.oninput = () => { dirty = true; };
      resetRows();
      const guide = element("details");
      guide.append(element("summary", "图片和 API 接入要求"),
        element("p", "仅支持公网 HTTPS 直连，不跟随跳转。图片限 4 MiB 以内的 PNG 或 JPEG，上传后发送一张图片。除卡密外，仅自动处理单件订单。"),
        element("p", 'API 通过 POST 发送 JSON，包含 order_key、item_id、sku_id、sku_name、quantity。请按 Idempotency-Key 去重，10 秒内返回 200 和 UTF-8 纯文本或 {"text":"发货内容"}，上限 16 KiB、4096 字。'));
      panel.replaceChildren(head, selectors, hint, list, rules,
        element("p", "保存后优先使用此规则。暂停会停止本商品的自动发货，恢复原配置后沿用原模板。"), controls, guide);
      if (products.length > 1 && (saved || original)) panel.append(copyPanel(() => dirty));
      env.api(`${endpoint}/skus/${current}`).then(result => {
        if (!valid() || token !== generation) return;
        hints = result.skus || [];
        renderHints();
      }).catch(() => {});
    }

    function copyPanel(isDirty) {
      const box = element("details", "", "ad-copy");
      const targets = element("div", "", "ad-targets");
      const selected = new Set();
      const overwrite = checkbox("允许覆盖目标已有配置");
      const copy = button("复制到所选商品", () => {
        if (isDirty()) return env.toast("请先保存当前商品的更改", "error");
        if (!window.confirm(`确认将已保存的配置复制到 ${selected.size} 个商品？`)) return;
        save({ targets: [...selected], overwrite: overwrite.firstChild.checked });
      });
      copy.disabled = true;
      for (const product of products) {
        const id = String(product.id);
        if (id === current) continue;
        const label = checkbox(product.title || product.name || "商品");
        const name = label.lastChild;
        name.className = "ad-name";
        name.title = name.textContent;
        label.append(element("span", `ID ${id} · ${status(id)}`, "ad-meta"));
        label.onchange = () => {
          if (label.firstChild.checked) selected.add(id);
          else selected.delete(id);
          copy.disabled = !selected.size || selected.size > 100;
          copy.textContent = `复制到 ${selected.size} 个商品`;
        };
        targets.append(label);
      }
      const actions = element("div", "", "ad-line ad-copy-actions");
      actions.append(overwrite, copy);
      box.append(element("summary", "批量复制发货配置"),
        element("p", "最多选择 100 件商品。复制后共用模板、库存和已保存的地址。请确认规格一致，SKU ID 不会自动转换。"), targets, actions);
      return box;
    }

    load();
    return () => { active = false; panel.remove(); };
  }
  window.AdvancedDelivery = { mount };
})();
