(() => {
  "use strict";

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function button(text, primary = false) {
    const node = element("button", "button button-compact " + (primary ? "button-primary" : "button-secondary"), text);
    node.type = "button";
    return node;
  }

  // Callers own the map for one account context. Never cache notes across shops.
  async function loadMap(env, conversations) {
    const ids = [...new Set(conversations.map(row => String(row.chat_id || "")).filter(Boolean))];
    const result = new Map();
    for (let i = 0; i < ids.length; i += 200) {
      if (!env.valid()) return new Map();
      const data = await env.api("/api/bot/buyer-notes/map", {
        method: "POST", body: JSON.stringify({ chat_ids: ids.slice(i, i + 200) }),
      });
      if (!env.valid()) return new Map();
      for (const [key, value] of Object.entries(data.notes)) result.set(key, value);
    }
    return result;
  }

  function matches(map, conversation, query) {
    const note = map?.get(String(conversation.chat_id));
    return Boolean(note && [note.note, ...note.tags].join(" ").toLowerCase().includes(query.trim().toLowerCase()));
  }

  function mount(root, env, conversation) {
    const chatId = String(conversation?.chat_id || "");
    root.replaceChildren();
    if (!chatId || !env.valid()) return () => {};
    const path = "/api/bot/conversations/" + encodeURIComponent(chatId);
    const controller = new AbortController();
    const bar = element("div", "buyer-notes");
    const edit = button("读取备注…");
    edit.classList.add("buyer-notes-summary");
    const faq = button("整理知识");
    faq.hidden = typeof env.draftKnowledge !== "function";
    faq.disabled = true;
    bar.append(edit, faq);
    root.append(bar);
    let active = null;
    let note = null;
    const valid = () => !controller.signal.aborted && bar.parentNode === root && env.valid();

    function showNote(data) {
      note = data;
      const label = element("span", "", "备注");
      const tags = element("span", "buyer-notes-tags");
      for (const tag of note.tags) tags.append(element("span", "badge badge-amber", tag));
      const summary = element("span", "buyer-notes-text", note.note);
      edit.replaceChildren(label, tags, summary);
      edit.title = [note.note, ...note.tags].filter(Boolean).join(" · ") || "添加买家备注和标签";
      edit.disabled = false;
      const currentItem = String(conversation.item_id || note.item_id || "");
      faq.disabled = !currentItem || note.item_id !== currentItem;
      faq.title = faq.disabled ? "请先确认会话关联的商品" : "选择聊天记录，整理到商品知识库";
    }

    async function load() {
      if (!valid()) return;
      edit.disabled = true;
      try {
        const data = await env.api(path + "/buyer-note", { signal: controller.signal });
        if (valid()) showNote(data);
      } catch (error) {
        if (!valid()) return;
        note = null;
        edit.textContent = "备注读取失败，点击重试";
        edit.title = error.message || "暂时无法读取买家备注";
        edit.disabled = false;
      }
    }

    function openDialog(title, hint, action) {
      const dialog = element("dialog", "buyer-notes-dialog");
      dialog.setAttribute("aria-label", title);
      const form = element("form", "buyer-notes-form");
      const body = element("div", "buyer-notes-body");
      const status = element("div", "buyer-notes-status");
      status.setAttribute("role", "status");
      const footer = element("div", "buyer-notes-footer");
      const cancel = button("取消");
      const submit = button(action, true);
      submit.type = "submit";
      footer.append(cancel, submit);
      form.append(element("h3", "", title), element("p", "", hint), body, status, footer);
      dialog.append(form);
      bar.append(dialog);
      active = dialog;
      const request = new AbortController();
      const live = () => valid() && active === dialog && dialog.open;
      cancel.onclick = () => dialog.close();
      dialog.addEventListener("close", () => {
        request.abort();
        if (active === dialog) active = null;
        dialog.remove();
      }, { once: true });
      return { dialog, form, body, status, submit, live, signal: request.signal };
    }

    edit.onclick = () => {
      if (!valid() || active) return;
      if (!note) return void load();
      const { dialog, form, body, status, submit, live, signal } = openDialog(
        "买家备注与标签", "仅本店可见，同一买家的会话共用。备注和标签不会发送给买家或 AI。", "保存备注",
      );
      const memo = element("textarea");
      memo.rows = 4;
      memo.maxLength = 1000;
      memo.value = note.note;
      const tags = element("input");
      tags.autocomplete = "off";
      tags.placeholder = "例如：老客户，待跟进";
      tags.value = note.tags.join("，");
      const memoLabel = element("label", "", "备注（最多 1000 字）");
      memoLabel.append(memo);
      const tagsLabel = element("label", "", "标签（逗号分隔，最多 10 个，每个 20 字）");
      tagsLabel.append(tags);
      body.append(memoLabel, tagsLabel);
      form.onsubmit = async event => {
        event.preventDefault();
        if (!live() || submit.disabled) return;
        const values = tags.value.split(/[,，、]/).map(tag => tag.trim()).filter(Boolean);
        if (values.length > 10 || values.some(tag => [...tag].length > 20)) {
          status.textContent = "最多添加 10 个标签，每个不超过 20 字";
          return;
        }
        status.textContent = "正在保存…";
        submit.disabled = tags.disabled = memo.disabled = true;
        try {
          const data = await env.api(path + "/buyer-note", {
            method: "PUT", signal,
            body: JSON.stringify({ note: memo.value.trim(), tags: values, expected_revision: note.revision }),
          });
          if (!live()) return;
          showNote(data);
          dialog.close();
          env.toast("买家备注已保存", "success");
        } catch (error) {
          if (!live()) return;
          status.textContent = error.message || "备注保存失败";
          tags.disabled = memo.disabled = false;
          if (error.status === 409) {
            dialog.addEventListener("close", load, { once: true });
          } else {
            submit.disabled = false;
          }
        }
      };
      dialog.showModal();
    };

    faq.onclick = async () => {
      if (!valid() || active || faq.disabled) return;
      const itemId = note.item_id;
      const { dialog, form, body, status, submit, live, signal } = openDialog(
        "整理知识", "勾选你介绍商品的聊天记录，让 AI 帮你整理要点。你确认保存后，AI 就能记住这些要点，用来回答买家的问题。", "生成草稿",
      );
      submit.disabled = true;
      status.textContent = "正在筛选最近的消息…";
      const list = element("div", "buyer-notes-messages");
      body.append(list);
      dialog.showModal();
      try {
        const data = await env.api(path + "/faq-messages", { signal });
        if (!live()) return;
        if (data.item_id !== itemId) throw new Error("会话商品已变化，请刷新后再试");
        const choices = [];
        for (const row of data.messages) {
          const label = element("label");
          const input = element("input");
          input.type = "checkbox";
          input.value = String(row.id);
          choices.push(input);
          label.append(input, element("span", "", row.role === "user" ? "买家" : "卖家"), element("span", "", row.content));
          list.append(label);
        }
        const checked = () => choices.filter(input => input.checked).map(input => Number(input.value));
        const refresh = () => {
          const count = checked().length;
          status.textContent = !choices.length ? "当前商品没有可用的文字消息"
            : count ? `已选 ${count} 条，最多 40 条` : "最多选 40 条，别勾选含有个人信息的消息。";
          submit.disabled = !count || count > 40;
        };
        refresh();
        list.scrollTop = list.scrollHeight;
        list.onchange = refresh;
        form.onsubmit = async event => {
          event.preventDefault();
          if (!live() || submit.disabled) return;
          submit.disabled = true;
          for (const input of choices) input.disabled = true;
          status.textContent = "AI 正在整理…";
          try {
            const result = await env.api(path + "/faq-draft", {
              method: "POST", signal, timeoutMs: 90000,
              body: JSON.stringify({ item_id: itemId, message_ids: checked() }),
            });
            if (!live()) return;
            if (result.item_id !== itemId || result.saved !== false || !result.content?.trim()) {
              throw new Error("未获取当前商品的有效草稿");
            }
            dialog.close();
            await env.draftKnowledge(itemId, result.content);
          } catch (error) {
            if (!valid()) return;
            if (!dialog.open) {
              if (!signal.aborted || error.name !== "AbortError") env.toast(error.message || "无法打开商品知识编辑器", "error");
              return;
            }
            if (!live()) return;
            for (const input of choices) input.disabled = false;
            submit.disabled = false;
            status.textContent = error.message || "整理失败，请重试";
          }
        };
      } catch (error) {
        if (live()) status.textContent = error.message || "无法读取聊天记录";
      }
    };

    void load();
    return () => {
      controller.abort();
      if (active?.open) active.close();
      bar.remove();
    };
  }

  window.BuyerNotes = { mount, loadMap, matches };
})();
