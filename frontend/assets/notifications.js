(() => {
  "use strict";
  const path = "/api/bot/notifications";
  const events = {
    buyer_message: "买家新消息",
    new_order: "新订单", order_paid: "买家付款", delivery_success: "自动发货成功",
    refund: "退款动态", delivery_failure: "发货异常",
    stock_zero: "卡密用完", stock_low: "库存偏低", needs_human: "需要人工接待",
    offline: "店铺离线", auth: "登录异常", ai: "AI 客服异常",
  };
  const names = { qq: "QQ 机器人", wecom: "企业微信", smtp: "邮件通知" };
  const smtpHosts = {
    "qq.com": "smtp.qq.com", "163.com": "smtp.163.com",
    "126.com": "smtp.126.com", "gmail.com": "smtp.gmail.com",
  };
  const results = {sent: "已发送", failed: "发送失败", pending: "发送中", cancelled: "已取消", unknown: "结果未知"};
  const failures = {
    auth: "机器人凭据无效，请检查配置", permission: "平台未授权发送，请检查机器人权限",
    target: "接收对象无效，请重新确认 OpenID", rate_limit: "发送次数已达平台限制",
    invalid_response: "未收到有效的发送回执", rejected: "平台未接受这条消息",
    unavailable: "发送服务暂时不可用，请稍后重试", cancelled: "设置已变更或服务暂停，发送已取消",
    smtp_auth: "邮箱认证失败，请检查发送邮箱、授权码及 SMTP 服务是否开启",
    smtp_target: "SMTP 服务器地址不可用，请检查公网域名和 DNS 解析",
    smtp_tls: "加密连接失败，请检查 SMTP 服务器、端口及证书",
    smtp_unavailable: "无法连接邮件服务，请检查服务器和端口，稍后重试",
    smtp_rejected: "邮件服务拒绝了邮件，请核对收件邮箱和发送限制",
    smtp_partial: "邮件服务仅接受了部分收件地址，请核对收件邮箱",
    smtp_unknown: "邮件发送结果未知，请先检查收件箱，避免重复发送",
  };
  function failureText(reason) {
    return typeof reason === "string" && Object.hasOwn(failures, reason) ? failures[reason] : "";
  }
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
    if (type !== "select") {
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

  function validDomain(value) {
    return value.length <= 253 && /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/i.test(value);
  }
  function validMailbox(value) {
    const [local, domain, extra] = value.split("@");
    return value.length <= 254 && local.length <= 64 && !!domain && extra === undefined && validDomain(domain)
      && /^[a-z0-9_+%-]+(?:\.[a-z0-9_+%-]+)*$/i.test(local);
  }
  function smtpFields(editor, grid, inputs) {
    inputs.sender = field(grid, "发送邮箱", "email", "同时用作 SMTP 登录账号");
    inputs.password = field(grid, "授权码 / 应用密码", "password", "请先在邮箱中开启 SMTP 服务");
    inputs.recipients = field(grid, "收件邮箱", "text", "1～5 个，用逗号分隔");
    inputs.recipients.inputMode = "email";
    const server = el("details", "sn-server");
    const summary = el("summary", "", "自定义 SMTP 服务器和端口");
    const fields = el("div", "sn-fields");
    inputs.host = field(fields, "SMTP 服务器", "text", "公网域名，如 smtp.example.com");
    inputs.port = field(fields, "端口", "select");
    inputs.port.append(new Option("465 · TLS", "465"), new Option("587 · STARTTLS", "587"));
    server.append(summary, fields);
    editor.append(server);

    // Never carry a custom server over to an account at another provider.
    let domain = "";
    inputs.sender.oninput = () => {
      const next = inputs.sender.value.split("@")[1]?.toLowerCase() || "";
      if (next === domain) return;
      domain = next;
      const host = Object.hasOwn(smtpHosts, domain) ? smtpHosts[domain] : "";
      inputs.host.value = host;
      inputs.port.value = "465";
      server.open = !host && validDomain(domain);
      summary.textContent = host ? `自动匹配 ${host} · 465 TLS（可修改）` : "自定义 SMTP 服务器和端口";
    };
    fields.oninput = () => { summary.textContent = "自定义 SMTP 服务器和端口"; };
  }
  function smtpConfig(inputs, invalid) {
    const sender = inputs.sender.value.trim();
    // Google displays app passwords in four groups; those spaces are separators.
    const rawPassword = inputs.password.value;
    const password = inputs.host.value.trim().toLowerCase() === 'smtp.gmail.com'
      && /^[a-z]{4}( [a-z]{4}){3}$/i.test(rawPassword) ? rawPassword.replaceAll(' ', '') : rawPassword;
    const addresses = inputs.recipients.value.split(/[,，、;；\s]+/).filter(Boolean);
    const host = inputs.host.value.trim().toLowerCase();
    const port = inputs.port.value;
    if (!validMailbox(sender)) return invalid(inputs.sender, "请填写有效的发送邮箱");
    if (!/\S/.test(password)) return invalid(inputs.password, "请填写邮箱授权码或应用密码");
    if (!/^[ -~]{1,2048}$/.test(password)) return invalid(inputs.password, "授权码包含无效字符，请检查后重新输入");
    if (!addresses.length || addresses.length > 5 || !addresses.every(validMailbox)) {
      return invalid(inputs.recipients, "请填写 1～5 个有效的收件邮箱，用逗号分隔");
    }
    if (new Set(addresses.map(address => address.toLowerCase())).size !== addresses.length) {
      return invalid(inputs.recipients, "收件邮箱不能重复");
    }
    if (!validDomain(host) || /\.(?:localhost|local|localdomain|internal|intranet|lan|home|corp|private|arpa|onion|test|invalid|example|alt)$/.test(host)) {
      return invalid(inputs.host, "请填写 SMTP 服务器的公网域名，不含协议或端口");
    }
    if (!["465", "587"].includes(port)) return invalid(inputs.port, "请选择 465 TLS 或 587 STARTTLS 端口");
    return {sender, password, recipients: addresses.join(","), host, port};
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
            const code = item.reasons?.[key];
            const reason = failureText(code);
            const uncertain = code === "smtp_unknown" || code === "smtp_partial";
            const tone = uncertain ? "amber" : state === "sent" ? "green" : state === "failed" ? "red" : "muted";
            const result = key === "smtp" && state === "sent" ? "邮件服务已接受"
              : Object.hasOwn(results, state) ? results[state] : results.unknown;
            const receipt = uncertain ? reason : reason ? `${result}：${reason}` : result;
            row.append(el("span", "badge badge-" + tone, `${names[key]} · ${receipt}`));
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
      enabled.dataset.channel = key;
      row.append(el("span", `badge badge-${status.configured ? 'green' : 'muted'}`, status.configured ? "已配置" : "未配置"));
      const editor = el("div", "sn-editor");
      const expand = button(status.configured ? "修改" : "配置", () => show(editor.hidden));
      function show(visible) {
        editor.hidden = !visible;
        expand.setAttribute("aria-expanded", String(visible));
        expand.textContent = visible ? "收起" : status.configured ? "修改" : "配置";
      }
      show(false);
      const controls = el("div", "sn-controls");
      controls.append(expand);
      if (status.enabled && status.configured && test) controls.append(button("测试发送", () => test(key)));
      row.append(controls);
      const inputs = {};
      const grid = el("div", "sn-fields");
      editor.append(grid);
      if (key === "qq") {
        inputs.app_id = field(grid, "AppID", "text", "QQ 开放平台机器人 ID");
        inputs.app_secret = field(grid, "AppSecret", "password", "机器人密钥");
        inputs.target_type = field(grid, "接收类型", "select");
        inputs.target_type.append(new Option("群聊", "group"), new Option("个人", "user"));
        inputs.openid = field(grid, "接收对象 OpenID", "text", "填写群或用户 OpenID");
        const canBind = location.protocol === "https:" && location.hostname !== "localhost" && !location.hostname.startsWith("127.");
        editor.append(el("p", "sn-hint", "需要 QQ 开放平台的主动消息权限。OpenID 由机器人接收的事件提供，不能填写 QQ 号或群号。"));
        if (canBind) bindReceiver(editor, inputs);
      } else if (key === "smtp") {
        smtpFields(editor, grid, inputs);
      } else {
        inputs.url = field(grid, "群机器人 Webhook 地址", "password", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…");
      }
      if (status.configured) editor.append(el("p", "sn-hint", "已保存的凭据不回显。如需更换，请重新填写完整配置。"));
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
      editor.oninput = event => { if (event.target !== clear) changed = true; };
      function invalid(input, message) {
        show(true);
        const details = input.closest("details");
        if (details) details.open = true;
        input.focus();
        env.toast(message, "warning");
        return null;
      }
      return () => {
        const change = {enabled: enabled.checked};
        if (clear?.checked) return {...change, clear: true};
        if (!changed && !(change.enabled && !status.configured)) return change;
        if (key === "smtp") {
          const config = smtpConfig(inputs, invalid);
          return config && {...change, config};
        }
        change.config = {};
        for (const [name, input] of Object.entries(inputs)) {
          const value = input.value.trim();
          if (!value) return invalid(input, `请填写完整的${title}配置`);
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
          const sent = payload.channel === "smtp" ? "邮件服务已接受测试邮件，不代表已送达，请检查收件箱或垃圾邮件" : "测试通知已发送";
          env.toast(data.ok ? sent : failureText(data.reason) || "发送失败，请核对渠道设置和发送权限", data.ok ? "success" : "error");
        }
        void loadHistory();
      } catch (error) {
        // An HTTP error can include submitted credentials; never display its raw text.
        if (!valid()) return;
        const messages = {
          400: "请核对通知设置、渠道参数和凭据", 403: "无权操作本店通知", 404: "店铺不存在或已停用",
          409: "通知设置已更新，请重新加载后再试", 429: "测试过于频繁，请在 30 秒后重试",
        };
        env.toast(messages[error?.status] || "通知服务暂时不可用，请稍后重试", "error");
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
      // Older servers reject unknown event names, channels and top-level settings.
      const smtp = data.channels.smtp;
      for (const [kind, title] of Object.entries(events)) {
        if (kind === "buyer_message" && !Object.hasOwn(data.events, kind)) continue;
        if (!smtp && (kind === "order_paid" || kind === "delivery_success") && !Object.hasOwn(data.events, kind)) continue;
        checks[kind] = toggle(grid, title, data.events[kind]);
      }
      const priority = el("p", "sn-hint", (checks.buyer_message ? "买家新消息、" : "") + "新订单、买家付款和自动发货成功经核实后优先通知，不受同类提醒间隔限制。");
      if (checks.buyer_message) priority.append(el("span", "", " 默认只提醒消息条数，不发送聊天正文。"));
      priority.hidden = !checks.order_paid || !checks.delivery_success;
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
      channels.append(el("h2", "", "推送渠道"), el("p", "sn-hint", "默认只发送事件摘要。未开启推送时，通知仅保存在本店记录中。"));
      const readers = {};
      function test(channel) {
        if (!valid()) return;
        if (dirty) return env.toast("请先保存当前设置", "warning");
        const prompt = channel === "smtp" ? "向本店已保存的所有收件邮箱发送一封测试邮件？成功仅代表邮件服务已接受，不保证送达。"
          : `向本店已保存的${names[channel]}接收对象发送一条测试通知？`;
        if (window.confirm(prompt)) {
          submit("/test", {channel, revision: data.revision});
        }
      }
      for (const key of Object.keys(names)) {
        if (data.channels[key]) readers[key] = channelEditor(channels, key, data.channels[key], data.enabled && test);
      }
      let mailDetails, buyerDetails;
      if (smtp && checks.buyer_message && Object.hasOwn(data, 'mail_buyer_details')) {
        const details = el('div', 'sn-mail-details');
        buyerDetails = toggle(details, '邮件显示买家 ID 和消息内容', data.mail_buyer_details === true);
        const hint = el('p', 'sn-hint');
        details.append(hint);
        channels.append(details);
        const smtpEnabled = channels.querySelector('input[data-channel="smtp"]');
        const syncDetails = () => {
          const available = checks.buyer_message.checked && smtpEnabled.checked;
          buyerDetails.disabled = !available;
          hint.textContent = available
            ? '本店所有收件邮箱都能看到新消息的买家 ID 和文字。每封最多 10 条，每条最多 500 字，图片等只显示类型。'
            : '请先勾选「买家新消息」和「邮件通知」。';
        };
        checks.buyer_message.addEventListener('change', syncDetails);
        channels.addEventListener('change', syncDetails);
        syncDetails();
      }
      if (smtp) {
        const details = el("div", "sn-mail-details");
        mailDetails = toggle(details, "邮件包含订单详情", data.mail_details === true);
        details.append(el("p", "sn-hint", "开启后，付款、发货等邮件会包含可用的店铺名、商品名、金额、方式和时间，不含卡密或买家隐私。"));
        channels.append(details);
      }
      const actions = el("div", "sn-row sn-actions");
      actions.append(button("保存设置", () => {
        if (!valid()) return;
        if (!threshold.checkValidity() || !cooldown.checkValidity()) {
          advanced.open = true;
          if (threshold.reportValidity()) cooldown.reportValidity();
          return;
        }
        const payload = {revision:data.revision, enabled:enabled.checked, threshold:threshold.valueAsNumber,
          cooldown_minutes:cooldown.valueAsNumber, events:{}, channels:{}};
        for (const [kind, check] of Object.entries(checks)) payload.events[kind] = check.checked;
        if (payload.enabled && !Object.values(payload.events).some(Boolean)) return env.toast("请选择至少一项提醒", "warning");
        if (mailDetails) payload.mail_details = mailDetails.checked;
        const removing = [];
        for (const [key, read] of Object.entries(readers)) {
          const channel = read();
          if (!channel) return;
          if (channel.clear) removing.push(names[key]);
          payload.channels[key] = channel;
        }
        if (buyerDetails) {
          payload.mail_buyer_details = buyerDetails.checked && payload.events.buyer_message && payload.channels.smtp.enabled;
        }
        const newRecipients = payload.channels.smtp?.config;
        const sharing = [];
        if (payload.mail_buyer_details && (!data.mail_buyer_details || newRecipients)) sharing.push('买家 ID 和消息内容');
        if (payload.mail_details && newRecipients) sharing.push('店铺和订单详情');
        if (sharing.length && !window.confirm(`确认将${sharing.join('、')}发送到本店全部收件邮箱？请确保收件人有权查看。`)) return;
        if (removing.length && !window.confirm(`确认删除本店的${removing.join("、")}配置？删除后无法恢复，重新启用需再次填写凭据。`)) return;
        submit("", payload);
      }, true));
      form.replaceChildren(header, grid, priority, advanced, channels, actions);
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
