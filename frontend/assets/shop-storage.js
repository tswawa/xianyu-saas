(() => {
  'use strict';

  const path = '/api/bot/storage';
  const categories = [
    ['database', '数据库'], ['logs', '运行与系统日志'],
    ['archives', '应用归档日志'], ['files', '其他文件'],
  ];

  function format(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KiB`;
    if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MiB`;
    return `${(bytes / 1024 ** 3).toFixed(2)} GiB`;
  }

  function showSize(node, bytes) {
    if (bytes == null) {
      node.textContent = '—';
      return;
    }
    const [value, unit] = format(bytes).split(' ');
    const suffix = document.createElement('small');
    suffix.textContent = unit;
    node.replaceChildren(`${value} `, suffix);
  }

  function mount(root, env) {
    let active = true;
    let preview;
    const valid = () => active && env.valid();
    root.innerHTML = `
      <section class="storage-overview" aria-labelledby="storageTitle">
        <div class="storage-head">
          <h2 id="storageTitle">本店存储空间</h2>
          <button type="button" class="button button-compact button-secondary" data-refresh>
            <svg class="icon" aria-hidden="true"><use href="/xianyu-saas/assets/icons.svg?v=20261225-02#refresh-cw"></use></svg>
            <span>刷新占用</span>
          </button>
          <p data-total aria-live="polite"><span>总占用</span> <strong>—</strong></p>
        </div>
        <div class="storage-composition" hidden>
          占用构成
          <div class="storage-bar" aria-hidden="true">${categories.map(([key]) =>
            `<span data-category="${key}"></span>`).join('')}
          </div>
        </div>
        <dl class="storage-sizes">${categories.map(([key, label]) => `
          <div data-category="${key}">
            <dt>${label}</dt>
            <dd data-size="${key}">—</dd>
          </div>`).join('')}
        </dl>
        <div class="storage-actions">
          <p role="status" aria-live="polite"></p>
          <button type="button" class="button button-secondary button-compact" data-clean hidden disabled>清理归档日志</button>
        </div>
      </section>`;
    const panel = root.firstElementChild;
    const refresh = panel.querySelector('[data-refresh]');
    const clean = panel.querySelector('[data-clean]');
    const status = panel.querySelector('[role="status"]');
    const total = panel.querySelector('[data-total]');
    const composition = panel.querySelector('.storage-composition');

    function renderUsage({ sizes, limited } = {}) {
      const bytes = sizes && categories.reduce((sum, [key]) => sum + sizes[key], 0);
      total.querySelector('span').textContent = limited ? '部分统计' : '总占用';
      showSize(total.querySelector('strong'), bytes);
      // Each segment is a share of the measured bytes. There is no quota or free-space segment.
      composition.hidden = !bytes;
      for (const [key] of categories) {
        showSize(panel.querySelector(`[data-size="${key}"]`), sizes?.[key]);
        composition.querySelector(`[data-category="${key}"]`).style.flexGrow = sizes?.[key] || 0;
      }
    }

    function render(data) {
      renderUsage(data);
      const messages = [];
      if (data.limited) messages.push('只统计了部分文件，暂时不能清理。');
      if (data.protected_count) messages.push(`客服运行中，${data.protected_count} 份归档受保护。`);
      if (!data.limited && data.cleanup_count > 0 && data.revision) {
        preview = data;
        messages.push(`可清理最早的 ${data.cleanup_count} 份归档，共 ${format(data.cleanup_bytes)}。`);
        clean.hidden = clean.disabled = false;
      }
      status.textContent = messages.join(' ');
    }

    async function load(clear = false) {
      if (!valid() || refresh.disabled) return;
      const batch = preview;
      if (clear) {
        if (!batch || !window.confirm(`确认清理本店 ${batch.cleanup_count} 份归档日志（${format(batch.cleanup_bytes)}）？\n清理后无法恢复。当前日志和业务数据都会保留。`)) return;
        if (!valid()) return;
      }
      refresh.disabled = clean.hidden = clean.disabled = true;
      preview = null;
      status.textContent = clear ? '正在清理归档日志…' : '正在统计…';
      try {
        const data = clear
          ? await env.api(`${path}/clean-logs`, { method: 'POST', body: JSON.stringify({ revision: batch.revision }) })
          : await env.api(path, {});
        if (!valid()) return;
        render(data);
        if (clear) env.toast(`已清理 ${batch.cleanup_count} 份归档日志`, 'success');
      } catch (error) {
        if (!valid()) return;
        renderUsage();
        status.textContent = error.message || '暂时查不到本店占用，请刷新后重试。';
      } finally {
        if (valid()) refresh.disabled = false;
      }
    }

    clean.onclick = () => load(true);
    refresh.onclick = () => load();
    load();
    return () => {
      active = false;
      clean.onclick = refresh.onclick = null;
      panel.remove();
    };
  }

  window.ShopStorage = { mount };
})();
