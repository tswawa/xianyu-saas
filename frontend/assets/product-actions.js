(() => {
  "use strict";
  const path = "/api/bot/products/actions";
  const labels = { price: "改价", down: "下架", up: "上架" };
  const outcomes = { verified: "已核验在售", submitted: "平台已受理", rejected: "平台未受理", unknown: "提交结果未知" };
  const checks = { pending: "待同步核对", matched: "核对结果与目标一致", different: "最新同步与目标不一致", unavailable: "最新同步无法核对" };
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const icon = name => `<svg class="icon" aria-hidden="true"><use href="/xianyu-saas/assets/icons.svg?v=20261224-04#${name}"></use></svg>`;

  function changeText(change) {
    const unit = change.action === "price" ? "¥" : "";
    return `${labels[change.action]} · ${unit}${change.before_value} → ${unit}${change.target}`;
  }

  function mount(root, env) {
    const panel = document.createElement("section");
    panel.className = "pa-panel";
    panel.innerHTML = `
      <fieldset>
        <div class="panel-toolbar product-toolbar">
          <div class="product-toolbar-left">
            <div class="product-view-switch" role="group" aria-label="商品展示视图">
              <button class="button button-compact" type="button" data-mode="cards" title="卡片视图">${icon("layout-grid")}<span>卡片</span></button>
              <button class="button button-compact" type="button" data-mode="list" title="列表视图">${icon("list")}<span>列表</span></button>
            </div>
            <label class="product-search-label">
              <span class="sr-only">搜索商品名称或ID</span>
              <input class="product-search-input" type="search" placeholder="搜索商品名称或ID..." autocomplete="off">
            </label>
            <div class="product-view-switch" role="group" aria-label="商品状态">
              <button class="button button-compact" type="button" data-status="在售">在售</button>
              <button class="button button-compact" type="button" data-status="已下架">已下架</button>
            </div>
          </div>
          <div class="product-toolbar-right">
            <button class="button button-secondary button-compact" type="button" data-offline hidden>获取下架商品</button>
            <button class="button button-secondary button-compact" type="button" data-refresh>${icon("refresh-cw")}<span>刷新</span></button>
          </div>
        </div>
        <p class="pa-note" role="status">正在读取已同步的商品…</p>
        <section class="card-section product-list-card" hidden>
          <div class="product-card-grid is-list-view"></div>
        </section>
        <div class="product-pagination" aria-label="商品分页导航" hidden>
          <div class="product-pagination-left">
            <label class="product-page-size-label">每页显示
              <select class="product-page-size-select" aria-label="每页显示条数">
                <option value="12">12 条</option><option value="24">24 条</option>
              </select>
            </label>
          </div>
          <div class="product-pagination-right">
            <button class="button button-secondary button-compact" type="button" data-prev>上一页</button>
            <span class="product-page-label"></span>
            <button class="button button-secondary button-compact" type="button" data-next>下一页</button>
          </div>
        </div>
      </fieldset>
      <details hidden><summary>最近操作</summary><ol></ol></details>
      <dialog class="dialog" aria-labelledby="paDialogTitle">
        <form>
          <div class="dialog-head"><h2 id="paDialogTitle"></h2></div>
          <div class="pa-body" data-editor>
            <strong></strong>
            <p class="dialog-subtitle"></p>
            <label class="field-group"><span>新价格（元）</span>
              <input data-price inputmode="decimal" maxlength="11" autocomplete="off" placeholder="最多两位小数">
            </label>
            <p class="form-message" role="alert" hidden></p>
          </div>
          <div class="pa-body" data-review hidden>
            <strong></strong><p class="pa-change"></p><p class="dialog-subtitle"></p>
          </div>
          <div class="dialog-actions">
            <button class="button button-secondary" type="button" data-cancel>取消</button>
            <button class="button button-primary" type="submit" data-preview>预览变更</button>
            <button class="button button-primary" type="button" data-confirm hidden></button>
          </div>
        </form>
      </dialog>`;
    root.replaceChildren(panel);
    const find = selector => panel.querySelector(selector);
    const fields = find("fieldset");
    const grid = find(".product-card-grid");
    const search = find(".product-search-input");
    const pager = find(".product-pagination");
    const size = find(".product-page-size-select");
    const note = find("[role=status]");
    const offline = find("[data-offline]");
    const dialog = find("dialog");
    const price = find("[data-price]");
    const priceError = find("[role=alert]");
    const cancel = find("[data-cancel]");
    const submit = find("[data-confirm]");
    const controller = new AbortController();
    const { signal } = controller;
    const valid = () => !signal.aborted && panel.parentNode === root && env.valid();
    const blocked = new Set();
    let data, editing, preview;
    let operationGeneration = 0;
    let mode = "list", status = "在售", page = 1, offlinePage = 1;
    let thumbnails = new Map();

    function actionsFor(item) {
      if (!item || item.needs_sync || !["在售", "已下架"].includes(item.status)) return [];
      return ["price", item.status === "在售" ? "down" : "up"].filter(key =>
        ["web", "check"].includes(item.actions?.[key]) && !blocked.has(`${item.item_id}:${key}`));
    }

    function productHtml(item) {
      const product = thumbnails.get(item.item_id);
      const name = item.title || "未命名商品";
      const title = esc(name);
      const id = esc(item.item_id);
      const thumb = (product && env.productThumb?.(product)) ||
        `<span class="product-thumb"><span class="product-monogram" aria-hidden="true">${esc(Array.from(name.trim())[0] || "商")}</span></span>`;
      const amount = item.price ? `¥${esc(item.price)}` : "价格待核实";
      const badge = `<span class="badge ${item.status === "在售" ? "badge-green" : "badge-muted"}">${item.status}</span>`;
      const buttons = actionsFor(item).map(key =>
        `<button class="button button-secondary button-compact${key === "down" ? " button-danger-soft" : ""}" type="button" data-action="${key}">${labels[key]}</button>`).join("");
      const desc = `<small class="product-desc" title="ID ${id}">ID ${id}</small>`;
      if (mode === "cards") {
        return `<div class="product-card" data-product-id="${id}">
          <div class="product-card-cover">${thumb}</div>
          <div class="product-card-body">
            <strong class="product-card-title" title="${title}">${title}</strong>${desc}
            <div class="product-card-meta"><span class="product-card-price">${amount}</span>${badge}</div>
            <div class="product-card-actions">${buttons}</div>
          </div>
        </div>`;
      }
      return `<div class="product-row" data-product-id="${id}">
        <div class="product-cell product-cell-main">${thumb}<div><strong class="product-title" title="${title}">${title}</strong>${desc}</div></div>
        <span class="product-price">${amount}</span>${badge}
        <div class="product-actions">${buttons}</div>
      </div>`;
    }

    function render(preferredIds) {
      if (!data) return;
      for (const button of panel.querySelectorAll(".product-view-switch button")) {
        const active = button.dataset.mode === mode || button.dataset.status === status;
        button.classList.toggle("is-active", active);
        button.setAttribute("aria-pressed", String(active));
      }
      const query = search.value.trim().toLowerCase();
      const items = data.products.filter(item => item.status === status && actionsFor(item).length &&
        (!query || item.item_id.includes(query) || item.title.toLowerCase().includes(query)));
      const limit = Number(size.value);
      const pages = Math.max(1, Math.ceil(items.length / limit));
      if (preferredIds) {
        const index = items.findIndex(item => preferredIds.includes(item.item_id));
        if (index >= 0) page = Math.floor(index / limit) + 1;
      }
      page = Math.max(1, Math.min(page, pages));
      find("[data-prev]").disabled = page === 1;
      find("[data-next]").disabled = page === pages;
      find(".product-page-label").textContent = `第 ${page} / ${pages} 页`;
      grid.parentElement.hidden = pager.hidden = false;
      grid.classList.toggle("is-list-view", mode === "list");
      const empty = query ? "没有找到符合筛选条件的商品" : status === "已下架" ? "暂无可操作的下架商品"
        : data.products.some(item => item.needs_sync) ? "已有提交记录，请同步商品核对结果。" : "暂无可操作的在售商品，请同步商品后刷新。";
      grid.innerHTML = items.slice((page - 1) * limit, page * limit).map(productHtml).join("") ||
        `<div class="table-cell-empty product-grid-empty">${empty}</div>`;
    }

    function history(rows) {
      const list = find("ol");
      list.replaceChildren();
      for (const row of rows) {
        if (!Object.hasOwn(outcomes, row.state)) continue;
        const entry = document.createElement("li");
        const stamp = new Date(row.confirmed_at * 1000).toLocaleString("zh-CN", { hour12: false });
        entry.textContent = `${stamp}　商品 ${row.item_id}　${changeText(row)}　${outcomes[row.state]} · ${checks[row.check]}`;
        list.append(entry);
      }
      find("details").hidden = !list.childElementCount;
    }

    async function load({ refresh = false, offShelf, background = false } = {}) {
      // Never replace the action revision underneath an editor or a preview.
      const generation = operationGeneration;
      const busy = () => fields.disabled || dialog.open || document.hidden || generation !== operationGeneration;
      if (background && busy()) return false;
      const result = await env.api(path, { signal, timeoutMs: background ? 10000 : 0 });
      if (!valid() || (background && busy())) return false;
      if (refresh || data?.revision !== result.revision) blocked.clear();
      if (data?.revision !== result.revision) offlinePage = 1;
      else if (offShelf) offlinePage = offShelf.more ? offlinePage + 1 : 1;
      if (offShelf) {
        status = "已下架";
        search.value = "";
      } else if (!data && !result.products.some(item => item.status === "在售" && actionsFor(item).length) &&
                 result.products.some(item => item.status === "已下架" && actionsFor(item).length)) {
        status = "已下架";
      }
      data = result;
      thumbnails = new Map((env.products() || []).map(product => [String(product.id), product]));
      offline.hidden = !data.can_load_offline;
      offline.textContent = offlinePage > 1 ? "加载更多下架商品" : "获取下架商品";
      note.textContent = data.products.some(item => actionsFor(item).some(key => item.actions[key] === "check"))
        ? "预览时核实商品状态和权限" : "";
      render(offShelf?.item_ids);
      history(data.records);
    }

    function post(endpoint, body) {
      return env.api(path + endpoint, { method: "POST", body: JSON.stringify(body), signal });
    }

    function closeDialog() {
      editing = preview = null;
      dialog.close();
    }

    function showDialog(title, review) {
      find(".dialog-head h2").textContent = title;
      find("[data-editor]").hidden = find("[data-preview]").hidden = review;
      find("[data-review]").hidden = submit.hidden = !review;
      if (!dialog.open) dialog.showModal();
    }

    function editPrice(item) {
      editing = item;
      price.value = "";
      priceError.hidden = true;
      find("[data-editor] strong").textContent = `${item.title}（${item.item_id}）`;
      find("[data-editor] p").textContent = `${data.shop} · 当前价格 ¥${item.price}`;
      showDialog("商品改价", false);
      price.focus();
    }

    async function showPreview({ item_id, action, price: target }) {
      const item = data.products.find(product => product.item_id === item_id);
      if (preview || !actionsFor(item).includes(action)) return;
      const body = { revision: data.revision, item_id, action };
      if (action === "price") body.price = target;
      const { preview: result } = await post("/preview", body);
      if (!valid()) return;
      if (result?.item_id !== item_id || result.action !== action || !actionsFor(item).includes(action)) {
        throw new Error("商品或可用操作已变化，请刷新后重新预览");
      }
      if (result.mode !== "web" || !/^[a-f0-9]{32}$/.test(result.preview_token)) {
        return unavailable(body);
      }
      if (action === "price" ? Number(result.target) !== Number(target) : result.target !== (action === "down" ? "已下架" : "在售")) {
        throw new Error("目标值已变化，请刷新后重新预览");
      }
      preview = result;
      find("[data-review] strong").textContent = `${preview.shop} · ${preview.title}（${preview.item_id}）`;
      const detail = preview.relist;
      const summary = [changeText(preview)];
      if (detail) {
        const range = detail.price_min === detail.price_max ? `¥${detail.price_min}` : `¥${detail.price_min} – ¥${detail.price_max}`;
        summary.push(range, detail.sku_count ? `${detail.sku_count} 个规格` : "单规格", `${detail.image_count} 张图片`);
      }
      if (Number.isInteger(result.quantity)) summary.push(`保持库存 ${result.quantity} 件`);
      find(".pa-change").textContent = summary.join(" · ");
      find("[data-review] .dialog-subtitle").textContent = detail ? "将按原资料重新上架同一商品，资料变化后需重新预览。" : "请核对店铺、商品和目标值，确认后提交。";
      submit.textContent = `确认提交${labels[action]}`;
      showDialog(`${labels[action]}预览`, true);
    }

    async function confirm(change) {
      if (!dialog.open || !change || change !== preview) return;
      preview = null;
      const { record } = await post("/confirm", { preview_token: change.preview_token, confirmed: true });
      if (!valid()) return;
      closeDialog();
      const message = {
        verified: "已重新上架，平台已核验在售。请同步商品更新列表。",
        submitted: "平台已受理，请同步商品核对结果。",
        rejected: "平台未受理，请同步商品核对状态。",
        unknown: "提交结果未知，请同步商品核对，勿重复提交。",
      }[record.state] || "请刷新操作记录，勿重复提交。";
      env.toast(message, ["submitted", "verified"].includes(record.state) ? "success" : "warning");
      await load();
      if (valid()) {
        find("details").open = true;
        note.textContent = message;
      }
    }

    function unavailable(change, message) {
      closeDialog();
      blocked.add(`${change.item_id}:${change.action}`);
      render();
      note.textContent = message || "当前商品暂不支持此操作";
    }

    function setBusy(busy) {
      fields.disabled = busy;
      for (const control of dialog.querySelectorAll("button, input")) control.disabled = busy;
      if (busy) panel.setAttribute("aria-busy", "true");
      else panel.removeAttribute("aria-busy");
    }

    async function run(task, change) {
      if (!valid() || fields.disabled) return;
      operationGeneration++;
      setBusy(true);
      try {
        await task(change);
      } catch (error) {
        if (!valid()) return;
        if (change && error.detail?.code === "action_unavailable") {
          return unavailable(change, error.detail.message);
        }
        const uncertain = task === confirm && ![400, 403, 404, 409, 422].includes(error.status);
        closeDialog();
        if (uncertain) {
          data = null;
          grid.replaceChildren();
          grid.parentElement.hidden = pager.hidden = offline.hidden = true;
        }
        note.textContent = uncertain ? "请刷新操作记录并同步商品，勿重复提交。"
          : error.detail?.message || error.message || "暂时无法读取商品操作，请稍后刷新。";
        env.toast(note.textContent, "warning");
      } finally {
        if (valid()) {
          setBusy(false);
          if (dialog.open && preview) cancel.focus();
        }
      }
    }

    for (const button of panel.querySelectorAll("[data-mode]")) {
      button.onclick = () => { mode = button.dataset.mode; render(); };
    }
    for (const button of panel.querySelectorAll("[data-status]")) {
      button.onclick = () => { status = button.dataset.status; page = 1; render(); };
    }
    search.oninput = size.onchange = () => { page = 1; render(); };
    find("[data-prev]").onclick = () => { page--; render(); };
    find("[data-next]").onclick = () => { page++; render(); };
    grid.onclick = event => {
      const button = event.target.closest("[data-action]");
      if (!button || !valid() || fields.disabled || dialog.open) return;
      const id = button.closest("[data-product-id]").dataset.productId;
      const item = data.products.find(product => product.item_id === id);
      const action = button.dataset.action;
      if (!actionsFor(item).includes(action)) return;
      if (action === "price") editPrice(item);
      else void run(showPreview, { item_id: id, action });
    };
    find("form").onsubmit = event => {
      event.preventDefault();
      if (!dialog.open || !editing || preview || fields.disabled || !valid()) return;
      const value = price.value.trim();
      if (!/^(?:0|[1-9][0-9]{0,7})(?:\.[0-9]{1,2})?$/.test(value) || Number(value) <= 0) {
        priceError.textContent = "请输入正数价格，最多两位小数";
        priceError.hidden = false;
        env.toast(priceError.textContent, "warning");
        price.focus();
        return;
      }
      priceError.hidden = true;
      void run(showPreview, { item_id: editing.item_id, action: "price", price: value });
    };
    dialog.oncancel = event => {
      event.preventDefault();
      if (!fields.disabled) closeDialog();
    };
    cancel.onclick = closeDialog;
    submit.onclick = () => run(confirm, preview);
    offline.onclick = () => run(async () => {
      const result = await post("/off-shelf", { revision: data.revision, page: offlinePage });
      if (!valid()) return;
      await load({ offShelf: result });
      if (valid()) env.toast(result.item_ids.length ? `已读取 ${result.item_ids.length} 件下架商品` : "本页未取得下架商品");
    });
    find("[data-refresh]").onclick = () => run(async () => {
      await env.refresh();
      if (valid()) await load({ refresh: true });
    });
    env.onCatalogChange?.(() => load({ background: true }));
    void run(load);
    return () => {
      controller.abort();
      closeDialog();
      panel.remove();
    };
  }

  window.ProductActions = { mount };
})();
