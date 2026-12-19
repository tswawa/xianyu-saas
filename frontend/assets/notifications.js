(() => {
  "use strict";
  const path = "/api/bot/notifications";
  const events = {
    new_order: "新订单", refund: "退款动态", delivery_failure: "发货异常",
    stock_zero: "卡密用完", stock_low: "库存偏低", needs_human: "需要人工接待",
    offline: "店铺离线", auth: "登录异常", ai: "AI 客服异常",
  };
  const names = { qq: "QQ 机器人", wecom: "企业微信" };
  const results = {sent: "已发送", failed: "发送失败", pending: "发送中", cancelled: "已取消", unknown: "结果未知"};
  const failures = {
    auth: "机器人凭据无效，请检查配置", permission: "平台未授权发送，请检查机器人权限",
    target: "接收对象无效，请重新确认 OpenID", rate_limit: "发送次数已达平台限制",
    invalid_response: "未收到有效的发送回执", rejected: "平台未接受这条消息",
  };
  function el(tag, style = "", text = "") {
    const node = document.createElement(tag);
    node.className = style;
    node.textContent = text;
    return node;
  }
  function button(label, action, primary = false) {
    const node = el("button", `button button-compact button-${primary ? 'primary' : 'secondary'}`, label);
    node.type = "button";
    node.onclick = action;
    return node;
  }
  function toggle(parent, label, value) {
    const wrap = el("label", "toggle-field");
    const input = el("input");
    input.type = "checkbox";
    input.checked = !!value;
    wrap.append(input, el("span", "", label));
    parent.append(wrap);
    return input;
  }
  function field(parent, label, type, hint = "") {
    const wrap = el("label", "field-group");
    const input = el(type === "select" ? "select" : "input");
    if (type === "select") {
      input.append(new Option("群聊", "group"), new Option("个人", "user"));
    } else {
      input.type = type;
      input.placeholder = hint;
      input.autocomplete = type === "password" ? "new-password" : "off";
      input.spellcheck = false;
      input.maxLength = 2048;
    }
    wrap.append(el("span", "", label), input);
    parent.append(wrap);
    return input;
  }

  function mount(root, env) {
    const controller = new AbortController();
    const valid = () => !controller.signal.aborted && env.valid();
    const api = (suffix = "", body) => env.api(path + suffix, {
      signal: controller.signal, timeoutMs: 25000,
      ...(body ? {method: "POST", body: JSON.stringify(body)} : {}),
    });
    const panel = el("div", "shop-notifications");
    const form = el("fieldset", "sn-form card-section");
    const history = el("section", "card-section");
    const title = el("div", "section-title");
    const list = el("div", "sn-list");
    const refresh = button("刷新", loadHistory);
    title.append(el("h2", "", "通知记录"), refresh);
    history.append(title, list);
    panel.append(form, history);
    root.replaceChildren(panel);
    let cancelBinding = () => {};
    let dirty = false;
    form.oninput = () => { dirty = true; };

    async function loadHistory() {
      if (!valid()) return;
      refresh.disabled = true;
      try {
        const {items} = await api("/events");
        if (!valid()) return;
        list.replaceChildren();
        if (!items.length) list.append(el("p", "sn-hint", "暂无通知"));
        for (const item of items) {
          const row = el("div", "sn-row sn-record");
          row.append(el("span", "", item.message));
          for (const [key, state] of Object.entries(item.results || {})) {
            if (!Object.hasOwn(names, key)) continue;
            const tone = state === "sent" ? "green" : state === "failed" ? "red" : "muted";
            row.append(el("span", "badge badge-" + tone, `${names[key]} · ${results[state] || '结果未知'}`));
          }
          row.append(el("time", "sn-hint", new Date(item.created_at * 1000).toLocaleString("zh-CN")));
          list.append(row);
        }
      } catch {
        if (valid()) list.textContent = "通知记录读取失败，请刷新重试";
      } finally { if (valid()) refresh.disabled = false; }
    }

    function bindReceiver(parent, inputs) {
      const info = el("div", "sn-pair");
      const note = el("p", "sn-hint");
      const start = button("获取 OpenID", begin);
      info.append(start, note);
      parent.append(info);
      let timer, generation = 0;
      function stop() {
        ++generation;
        window.clearTimeout(timer);
        start.disabled = false;
        note.replaceChildren();
      }
      cancelBinding = stop;
      for (const [key, input] of Object.entries(inputs)) {
        input.addEventListener("input", () => {
          stop();
          if (key !== "openid") inputs.openid.value = "";
        });
      }
      async function begin() {
        const app_id = inputs.app_id.value.trim(), app_secret = inputs.app_secret.value.trim();
        if (!app_id || !app_secret) return env.toast("请先填写 AppID 和 AppSecret", "warning");
        const target_type = inputs.target_type.value;
        stop();
        const request = generation;
        const active = () => valid() && request === generation && parent.isConnected;
        const finish = message => { stop(); note.textContent = message; };
        start.disabled = true;
        try {
          const data = await api("/qq/bind", {app_id, app_secret, target_type});
          if (!active()) return;
          const callback = field(note, "QQ 开放平台事件回调地址", "text");
          callback.readOnly = true;
          callback.value = new URL(data.callback_path, location.origin).href;
          callback.onclick = () => callback.select();
          const where = target_type === "group" ? "在目标群 @机器人" : "私聊机器人";
          note.append(el("span", "", `10 分钟内${where}发送「绑定 ${data.code}」。绑定后请移除临时回调。`));
          async function poll() {
            if (!active()) return;
            try {
              const result = await api("/qq/bind/" + encodeURIComponent(data.binding_id));
              if (!active()) return;
              if (result.status === "ready" && result.openid) {
                inputs.openid.value = result.openid;
                dirty = true;
                finish("已获取，请核对接收对象后保存设置。");
              } else if (result.status !== "pending" || Date.now() >= data.expires_at * 1000) {
                finish("绑定已过期，请重新获取。");
              } else timer = window.setTimeout(poll, 3000);
            } catch { if (active()) finish("绑定查询失败，请重新获取。"); }
          }
          timer = window.setTimeout(poll, 3000);
        } catch { if (active()) finish("暂时无法绑定，请检查机器人配置后重试。"); }
      }
    }

    function channelEditor(parent, key, status, test) {
      const title = names[key];
      const channel = el("section", "sn-channel");
      const row = el("div", "sn-row");
      const enabled = toggle(row, title, status.enabled);
      row.append(el("span", `badge badge-${status.configured ? 'green' : 'muted'}`, status.configured ? "已配置" : "未配置"));
      const editor = el("div", "sn-editor");
      const expand = button(status.configured ? "修改" : "配置", () => show(editor.hidden));
      function show(visible) {
        editor.hidden = !visible;
        expand.setAttribute("aria-expanded", String(visible));
        expand.textContent = visible ? "收起" : status.configured ? "修改" : "配置";
      }
      show(false);
      expand.classList.add("sn-config");
      row.append(expand);
      if (status.enabled && status.configured && test) row.append(button("测试发送", () => test(key)));
      const inputs = {};
      const grid = el("div", "sn-fields");
      editor.append(grid);
      if (key === "qq") {
        inputs.app_id = field(grid, "AppID", "text", "QQ 开放平台机器人 ID");
        inputs.app_secret = field(grid, "AppSecret", "password", "机器人密钥");
        inputs.target_type = field(grid, "接收类型", "select");
        inputs.openid = field(grid, "接收对象 OpenID", "text", "填写群或用户 OpenID");
        const canBind = location.protocol === "https:" && location.hostname !== "localhost" && !location.hostname.startsWith("127.");
        editor.append(el("p", "sn-hint", "需要 QQ 开放平台的主动消息权限。OpenID 由机器人接收的事件提供，不能填写 QQ 号或群号。"));
        if (canBind) bindReceiver(editor, inputs);
      } else {
        inputs.url = field(grid, "群机器人 Webhook 地址", "password", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…");
      }
      const clear = status.configured ? toggle(editor, "删除已保存的配置", false) : null;
      clear?.addEventListener("change", () => {
        if (clear.checked) enabled.checked = false;
        if (key === "qq") cancelBinding();
        for (const input of Object.values(inputs)) input.disabled = clear.checked;
        const pair = editor.querySelector(".sn-pair");
        if (pair) pair.hidden = clear.checked;
      });
      enabled.onchange = () => {
        if (enabled.checked && clear?.checked) clear.click();
        if (enabled.checked && !status.configured) show(true);
      };
      channel.append(row, editor);
      parent.append(channel);
      let changed = false;
      grid.oninput = () => { changed = true; };
      return () => {
        const change = {enabled: enabled.checked};
        if (clear?.checked) return {...change, clear: true};
        if (!changed && !(change.enabled && !status.configured)) return change;
        change.config = {};
        for (const [name, input] of Object.entries(inputs)) {
          const value = input.value.trim();
          if (!value) {
            show(true);
            input.focus();
            throw new Error(`请填写完整的${title}配置`);
          }
          change.config[name] = value;
        }
        return change;
      };
    }

    async function submit(suffix, payload) {
      if (!valid() || form.disabled) return;
      form.disabled = true;
      try {
        const data = await api(suffix, payload);
        if (!valid()) return;
        if (!suffix) {
          render(data);
          env.toast("通知设置已保存", "success");
        } else {
          env.toast(data.ok ? "测试通知已发送" : failures[data.reason] || "发送失败，请核对机器人设置和发送权限", data.ok ? "success" : "error");
        }
        void loadHistory();
      } catch (error) {
        if (valid()) env.toast(error.status ? error.message : "暂时无法连接，请稍后重试", "error");
      } finally { if (valid()) form.disabled = false; }
    }

    function render(data) {
      cancelBinding();
      dirty = false;
      const header = el("div", "section-title");
      header.append(el("h2", "", "店铺提醒"));
      const enabled = toggle(header, "开启本店通知", data.enabled);
      const grid = el("div", "sn-events");
      const checks = {};
      for (const [kind, title] of Object.entries(events)) checks[kind] = toggle(grid, title, data.events[kind]);
      const advanced = el("details", "sn-limits");
      advanced.append(el("summary", "", "库存阈值和提醒间隔"));
      const limits = el("div", "sn-fields");
      const threshold = field(limits, "低库存阈值（份）", "number");
      const cooldown = field(limits, "同类提醒间隔（分钟）", "number");
      for (const [input, value, max] of [[threshold,data.threshold,100000],[cooldown,data.cooldown_minutes,1440]]) {
        Object.assign(input, {value, required: true, min: 1, max});
      }
      advanced.append(limits);
      const channels = el("div", "sn-channels");
      channels.append(el("h2", "", "推送渠道"), el("p", "sn-hint", "只发送事件摘要。未开启推送时，通知仅保存在本店记录中。"));
      const readers = {};
      function test(channel) {
        if (dirty) return env.toast("请先保存当前设置", "warning");
        if (window.confirm(`向已保存的${names[channel]}接收对象发送一条测试通知？`)) {
          submit("/test", {channel, revision: data.revision});
        }
      }
      for (const key of Object.keys(names)) readers[key] = channelEditor(channels, key, data.channels[key], data.enabled && test);
      const actions = el("div", "sn-row sn-actions");
      actions.append(button("保存设置", () => {
        if (!threshold.checkValidity() || !cooldown.checkValidity()) {
          advanced.open = true;
          if (threshold.reportValidity()) cooldown.reportValidity();
          return;
        }
        const payload = {revision:data.revision, enabled:enabled.checked, threshold:threshold.valueAsNumber,
          cooldown_minutes:cooldown.valueAsNumber, events:{}, channels:{}};
        for (const [kind, check] of Object.entries(checks)) payload.events[kind] = check.checked;
        if (payload.enabled && !Object.values(payload.events).some(Boolean)) return env.toast("请选择至少一项提醒", "warning");
        try {
          for (const [key, read] of Object.entries(readers)) payload.channels[key] = read();
        } catch (error) { return env.toast(error.message, "warning"); }
        submit("", payload);
      }, true));
      form.replaceChildren(header, grid, advanced, channels, actions);
    }
    async function load() {
      form.textContent = "正在读取本店设置…";
      try {
        const data = await api();
        if (valid()) render(data);
      } catch { if (valid()) form.replaceChildren(button("读取失败，重新加载", load)); }
    }
    void load();
    void loadHistory();
    return () => {
      controller.abort();
      cancelBinding();
      panel.remove();
    };
  }
  window.ShopNotifications = {mount};
})();
