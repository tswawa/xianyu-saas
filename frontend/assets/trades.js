/* Seller-side transaction snapshots. All requests are scoped to the view's shop. */
(() => {
  'use strict';
  const labels = {
    orders: '平台订单', ratings: '评价管理', refunds: '退款管理',
    all: '全部', unknown: '未核实', awaiting_payment: '待付款', awaiting_shipment: '待发货',
    shipped: '已发货', completed: '交易成功', closed: '交易关闭',
    rated: '卖家已评', eligible: '待我评价', ineligible: '暂不可评', none: '无售后',
    active: '退款中', refunded: '已退款', withdrawn: '已撤销',
    never: '未同步', ok: '已同步', queued: '等待同步', partial: '同步中', stale: '需更新',
    unavailable: '读取失败', unsupported: '暂不支持', forbidden: '无权限',
    confirmed: '评价已确认', pending: '排队中', skipped: '资格已变，请核对', rejected: '提交未通过',
    positive: '好评', neutral: '中评', negative: '差评',
  };
  const filters = {
    orders: ['all','awaiting_payment','awaiting_shipment','shipped','completed','closed','unknown'],
    ratings: ['all','eligible','rated','ineligible','unknown'],
    refunds: ['all','active','refunded','withdrawn'],
  };
  const escape = (value) => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const text = value => escape(labels[value] || '未核实');
  const date = stamp => stamp ? new Date(stamp * 1000).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai',hour12:false}) : '—';
  const currency = value => value == null ? '—' : '¥' + escape(value);
  const badge = code => {
    const tone = ['completed','rated','confirmed','ok','none'].includes(code) ? 'green' :
      ['active','eligible','awaiting_shipment','pending','partial','queued','stale'].includes(code) ? 'amber' :
      ['unavailable','rejected','skipped','forbidden'].includes(code) ? 'red' : 'muted';
    return `<span class="badge badge-${tone}">${text(code)}</span>`;
  };
  const button = (key, label, primary = false) => `<button type="button" data-trade="${key}" class="button button-compact button-${primary ? 'primary' : 'secondary'}">${label}</button>`;
  const pending = source => source?.requested > 0 || ['partial','queued'].includes(source?.status);
  const levels = ['positive','neutral','negative'];
  const options = (keys, value) => keys.map(k => `<option value="${k}"${k === value ? ' selected' : ''}>${text(k)}</option>`).join('');
  const field = (label, body) => `<label class="field-group"><span>${label}</span>${body}</label>`;
  const status = (value, fallback = '—') => value == null ? fallback : escape(value);
  const csvField = value => {
    let s = String(value ?? '');
    if (/^\s*[=+@-]|^[\t\r\n]/.test(s)) s = "'" + s;
    return '"' + s.replace(/"/g, '""') + '"';
  };

  function mount(root, env, initial) {
    let closed = false, reader, timer, fastPolls = 0, updatingSync = false;
    let page = 1, filter = 'all', total = 0, items = [], prefs = {}, templates = [], dialog;
    const view = initial || 'orders';
    const current = () => !closed && env.valid();
    const find = selector => root.querySelector(selector);
    const base = '/api/bot/trades';
    root.innerHTML = `<section class="card-section orders-workbench trade-board">
      <form class="orders-toolbar trade-form">
        <label class="orders-toolbar-item orders-search-item">
          <span class="orders-field-label">关键词</span>
          <input class="orders-input" name="q" type="search" aria-label="订单关键词" placeholder="订单号、商品 ID 或标题" maxlength="128" autocomplete="off">
        </label>
        <div class="orders-toolbar-item orders-date-range">
          <span class="orders-field-label">下单日期</span>
          <div class="orders-date-inputs">
            <input class="orders-input orders-date-input" name="start" type="date" aria-label="下单开始日期">
            <span class="orders-date-separator" aria-hidden="true">至</span>
            <input class="orders-input orders-date-input" name="end" type="date" aria-label="下单结束日期">
          </div>
        </div>
        <div class="orders-toolbar-actions">
          <button class="button button-primary" type="submit">查询</button>
          <button class="button button-secondary" type="button" data-trade="reset">重置</button>
        </div>
      </form>
      <div class="trade-sync-bar orders-total">
        <div class="trade-interval">
          <label class="trade-auto orders-field-label">
            <span class="toggle"><input type="checkbox" role="switch" name="auto_sync" data-trade="auto-sync" disabled><span class="toggle-visual"></span></span>
            自动同步
          </label>
          <span>店铺运行时每 15 分钟</span>
        </div>
        <span data-source role="status"></span>
        <div class="trade-actions">
          ${view === 'ratings' ? `<span class="trade-rating-setting">${button('settings','自动评价')}<span data-rating-state></span></span>` : ''}
          ${button('sync','同步平台')}${button('export','导出 CSV')}
        </div>
      </div>
      <div class="orders-status-tabs">
        <div class="trade-filters" role="tablist" aria-label="${text(view)}状态">
          ${filters[view].map(k => `<button type="button" class="orders-status-tab" role="tab" data-filter="${k}"><span class="orders-status-label">${text(k)}</span></button>`).join('')}
        </div>
      </div>
      <div class="orders-message" role="status" hidden></div>
      <div data-body><div class="orders-table-status orders-total">正在读取…</div></div>
      <footer class="orders-pagination" hidden>
        <span class="orders-total" data-count></span>
        <div class="orders-page-controls">${button('prev','上一页')}<span class="orders-page-current"></span>${button('next','下一页')}</div>
      </footer>
      <dialog class="dialog trade-dialog"></dialog></section>`;
    dialog = find('dialog');
    const form = find('.trade-form');
    const settings = find('[data-trade="settings"]');
    const autoSync = find('[data-trade="auto-sync"]');
    const sync = find('[data-trade="sync"]');
    const csv = find('[data-trade="export"]');
    const footer = find('.orders-pagination');
    if (settings) settings.disabled = true;
    sync.disabled = csv.hidden = true;
    const msg = (value = '', error = false) => {
      const el = find('.orders-message');
      el.textContent = value;
      el.hidden = !value;
      el.classList.toggle('is-error', error);
    };
    let search = new URLSearchParams();
    const params = (n, size = 20) => new URLSearchParams([...search, ['view',view],['state',filter],['page',n],['size',size]]);
    const canRate = r => r.seller_rating === 'eligible' && r.state === 'completed' && r.refund === 'none'
      && r.buyer_id && r.item_id && (!r.task_status || (['skipped','rejected'].includes(r.task_status)
      && r.task_updated_at < Math.min(r.orders_at, r.ratings_at)));
    function renderRows(emptyText) {
      const table = find('[data-body]');
      if (!items.length) {
        table.innerHTML = '<div class="empty-panel orders-empty-panel"><p></p></div>';
        table.querySelector('p').textContent = emptyText;
        return;
      }
      table.innerHTML = `<div class="orders-table-wrapper"><table class="orders-table trade-table"><caption class="orders-caption">${text(view)}</caption>
        <thead><tr><th>商品与订单号</th><th>金额 / 数量</th><th>交易状态</th><th>评价</th><th>售后</th><th class="col-time">下单时间</th><th>操作</th></tr></thead><tbody>` +
        items.map((r,i) => `<tr class="order-table-row"><td class="col-product"><div class="orders-product-info"><span class="orders-product-title">${escape(r.title || r.item_id || '商品名称未取得')}</span><span class="orders-id-sub">${escape(r.order_id)}</span></div></td>
        <td>${currency(r.amount)}<small>${status(r.quantity)} 件</small></td><td>${badge(r.state)}<small>${r.delivery?.platform_shipped_at ? '已标记发货' : r.delivery?.delivered_at ? '已发送 · 标记未确认' : ''}</small></td>
        <td>${badge(r.seller_rating)}<small>${r.task_status ? text(r.task_status) : r.buyer_rated == null ? '' : r.buyer_rated ? '买家已评' : '买家未评'}</small></td>
        <td>${badge(r.refund)}<small>${r.refund_amount == null ? '' : currency(r.refund_amount)}</small></td><td class="col-time">${date(r.created_at)}</td>
        <td><div class="orders-table-actions">${button('detail-'+i, '详情')}${canRate(r) ? button('rate-'+i,'评价',true) : ''}</div></td></tr>`).join('') + '</tbody></table></div>';
    }
    function stopPolling() {
      clearTimeout(timer);
      reader?.abort();
    }
    function poll(delay) {
      timer = setTimeout(() => load(true), delay);
    }
    async function load(background = false) {
      if (!current() || dialog.open || updatingSync) return;
      stopPolling();
      const controller = reader = new AbortController();
      root.querySelectorAll('[data-filter]').forEach(el => {
        const active = el.dataset.filter === filter;
        el.classList.toggle('is-active', active);
        el.setAttribute('aria-selected', String(active));
      });
      try {
        const result = await env.api(base + '?' + params(page), {timeoutMs:12000, signal:controller.signal});
        if (!current() || controller.signal.aborted) return;
        prefs = result.settings;
        templates = result.templates || [];
        items = result.items;
        total = result.total;
        const source = result.sources[view] || {};
        const waiting = pending(source);
        const info = {unsupported:'当前版本无法读取该平台数据。',forbidden:'当前账号无此项权限。',unavailable:'平台读取失败，保留上次成功记录。',stale:'上次读取已超过 30 分钟，请同步后再操作。'};
        const notice = info[source.status] || (!result.running ? '店铺未运行，启动后可同步订单。' : '');
        const progress = source.status === 'partial' ? `同步中 · 已读取 ${source.seen}${source.total ? ' / ' + source.total : ''} 条` : waiting ? '等待同步' : '';
        const filtered = filter !== 'all' || search.get('q') || search.has('start') || search.has('end');
        const empty = filtered ? '未找到符合条件的记录' : source.last_success ? '暂无记录' : '暂无已同步记录';
        msg(items.length ? notice : '');
        autoSync.checked = prefs.auto_sync;
        autoSync.disabled = false;
        if (settings) {
          settings.disabled = false;
          const state = find('[data-rating-state]');
          state.className = 'badge badge-' + (prefs.mode === 'off' ? 'muted' : 'green');
          state.textContent = prefs.mode === 'off' ? '未启用' : '已启用';
        }
        sync.disabled = !result.running || waiting;
        csv.hidden = !total;
        footer.hidden = !total && page === 1;
        find('[data-count]').textContent = `共 ${total} 条记录`;
        find('[data-source]').textContent = [source.last_success ? `上次同步 ${date(source.last_success)}` : '尚未同步', progress].filter(Boolean).join(' · ');
        find('.orders-page-controls').hidden = total <= 20 && page === 1;
        find('[data-trade="prev"]').disabled = page <= 1;
        find('[data-trade="next"]').disabled = page * 20 >= total;
        find('.orders-page-current').textContent = `${page} / ${Math.max(1,Math.ceil(total / 20))}`;
        renderRows(notice || empty);
        const active = result.running && (waiting || items.some(r => r.task_status === 'pending' && r.due_at <= Date.now()/1000));
        fastPolls = active ? fastPolls + 1 : 0;
        // Poll local snapshots only. Slow down during long queues and between periodic runs.
        if (active || prefs.auto_sync) poll(active && fastPolls <= 45 ? 4000 : 30000);
      } catch (e) {
        if (!current() || controller.signal.aborted) return;
        msg(e.message || '读取失败，请稍后重试', true);
        if (background && (!e.status || e.status === 408 || e.status >= 500)) {
          poll(30000);
          return;
        }
        if (settings) settings.disabled = true;
        autoSync.disabled = sync.disabled = csv.hidden = footer.hidden = true;
        find('[data-body]').replaceChildren();
      }
    }
    async function updateSync(automatic) {
      if (!current() || updatingSync) return;
      if (automatic && prefs.mode !== 'off') {
        autoSync.checked = prefs.auto_sync;
        env.toast('请先在评价管理中关闭自动评价，再更改自动同步', 'error');
        return;
      }
      stopPolling();
      updatingSync = autoSync.disabled = sync.disabled = true;
      if (settings) settings.disabled = true;
      try {
        if (automatic) {
          const body = {auto_sync:autoSync.checked, revision:prefs.revision};
          const saved = await env.api(base+'/auto-sync', {method:'PUT',body:JSON.stringify(body)});
          if (!current()) return;
          prefs = saved;
          env.toast(saved.auto_sync ? '已开启自动同步' : '已关闭自动同步');
        } else {
          const data = await env.api(base+'/sync', {method:'POST'});
          if (current()) env.toast(pending(data.sources[view]) ? '已排队，后台将分批同步' : '请稍后再试，当前处于同步冷却期');
        }
      } catch (e) {
        if (current()) env.toast(e.message, 'error');
      } finally {
        updatingSync = false;
        if (current()) {
          autoSync.checked = prefs.auto_sync;
          load();
        }
      }
    }
    autoSync.onchange = () => updateSync(true);
    dialog.onclose = () => load();
    function open(title, body, action) {
      stopPolling();
      dialog.setAttribute('aria-label', title);
      dialog.innerHTML = `<form>
        <div class="dialog-head"><h2>${title}</h2><button type="button" class="icon-button" data-trade="close" aria-label="关闭">×</button></div>
        <div class="stack-form trade-fields">${body}</div>
        ${action ? `<div class="dialog-actions"><button class="button button-primary" type="submit">${action}</button></div>` : ''}
      </form>`;
      dialog.showModal();
      if (dialog.querySelector('[data-templates]')) installTemplates();
    }
    function installTemplates() {
      const form = dialog.querySelector('form');
      const fields = form.elements;
      const menu = form.querySelector('[data-templates]');
      const remove = form.querySelector('[data-remove]');
      const add = form.querySelector('[data-add]');
      let choices = templates;
      function draw() {
        menu.replaceChildren(new Option('选用已存模板', ''), ...choices.map(t => new Option(t.name, t.name)));
        remove.disabled = true;
      }
      menu.onchange = () => {
        const choice = choices.find(t => t.name === menu.value);
        remove.disabled = !choice;
        if (!choice) return;
        fields.level.value = choice.level;
        fields.text.value = choice.text;
        fields.anonymous.checked = choice.anonymous;
      };
      async function change(deleting) {
        const name = deleting ? menu.value : window.prompt('给当前评价内容起个模板名（最多 40 字）')?.trim();
        if (!name || (deleting && !window.confirm(`删除「${name}」？已生效的自动评价设置保持不变。`))) return;
        add.disabled = remove.disabled = true;
        try {
          const result = deleting
            ? await env.api(base+'/templates?name='+encodeURIComponent(name), {method:'DELETE'})
            : await env.api(base+'/templates', {method:'POST',body:JSON.stringify({name,level:fields.level.value,text:fields.text.value,anonymous:fields.anonymous.checked})});
          if (!current()) return;
          templates = choices = result.templates;
          draw();
          env.toast(deleting ? '模板已删除' : '已保存为本店评价模板');
        } catch (error) { if (current()) env.toast(error.message,'error'); }
        finally { add.disabled = false; remove.disabled = !menu.value; }
      }
      add.onclick = () => change(false);
      remove.onclick = () => change(true);
      draw();
    }
    function ratingFields(config) {
      return `<div class="trade-templates">
          <select data-templates aria-label="评价模板"></select>
          <button type="button" class="button button-secondary button-compact" data-add>存为模板</button>
          <button type="button" class="button button-secondary button-compact" data-remove>删除模板</button>
        </div>
        <div class="trade-field-row">
          ${field('评价等级', `<select name="level">${options(levels,config.level)}</select>`)}
          <label class="toggle-field"><input type="checkbox" name="anonymous" ${config.anonymous?'checked':''}>匿名评价</label>
        </div>
        ${field('评价内容（最多 200 字）', `<textarea name="text" rows="4" maxlength="200" placeholder="请根据真实交易体验填写" required>${escape(config.text)}</textarea>`)}`;
    }
    function showSettings() {
      const choices = [['off','关闭'],['completed','交易成功后'],['buyer_first','买家评价后']];
      open('自动评价',`<div class="trade-field-row">
          ${field('触发条件',`<select name="mode">${choices.map(([v,title])=>`<option value="${v}" ${prefs.mode===v?'selected':''}>${title}</option>`).join('')}</select>`)}
          ${field('成交后等待（分钟）',`<input type="number" name="delay" required min="0" max="10080" value="${Number(prefs.delay ?? 30)}">`)}
        </div>
        <p class="field-hint">自动评价需要开启自动同步（店铺运行时每 15 分钟）。${prefs.auto_sync ? '当前已开启自动同步。' : '启用自动评价时将请你确认同时开启自动同步。'}</p>
        ${ratingFields(prefs)}
        <p class="field-hint">仅处理开启后成交、可评价且无售后冲突的订单。关闭后取消排队中的自动评价。</p>`, '保存设置');
      const {revision, auto_sync} = prefs;
      const form = dialog.querySelector('form');
      const f = form.elements;
      const updateRequired = () => {
        f.text.required = f.mode.value !== 'off';
      };
      f.mode.onchange = updateRequired;
      updateRequired();
      form.onsubmit = event => {
        event.preventDefault();
        const enabled = f.mode.value !== 'off';
        const link = auto_sync ? '' : '本店将同时开启自动同步（店铺运行时每 15 分钟）。';
        if (enabled && !window.confirm(link + '确认按当前设置向闲鱼发布真实评价？仅处理启用后成交且符合条件的订单。')) return;
        save('/settings','PUT',{revision,mode:f.mode.value,auto_sync:auto_sync || enabled,delay:Number(f.delay.value),
          text:f.text.value,level:f.level.value,anonymous:f.anonymous.checked});
      };
    }
    async function save(path,method,body) {
      const submit = dialog.querySelector('[type=submit]');
      submit.disabled = true;
      try {
        await env.api(base+path,{method,body:JSON.stringify(body)});
        if (!current() || !dialog.contains(submit)) return;
        dialog.close(); env.toast(path === '/settings' ? '设置已保存' : '已提交本店评价任务，等待核验');
      } catch(e) { if (current()) env.toast(e.message,'error'); }
      finally { submit.disabled = false; }
    }
    function showDetail(r) {
      const data = [['订单号',r.order_id],['商品 ID',r.item_id],['商品名称',r.title],['交易状态',labels[r.state]],
        ['下单',date(r.created_at)],['发送资料',date(r.delivery?.delivered_at)],['标记发货',date(r.delivery?.platform_shipped_at)],
        ['成交',date(r.completed_at)],['评价资格',labels[r.seller_rating]],['评价任务',labels[r.task_status]],
        ['买家评价',r.buyer_rated == null ? '未取得' : r.buyer_rated ? '已评' : '未评'],['售后',labels[r.refund]],
        ['退款金额',r.refund_amount],['最近同步',date(r.observed_at)]];
      open('交易详情',`<dl>${data.map(([k,v])=>`<dt>${k}</dt><dd>${status(v)}</dd>`).join('')}</dl>`);
    }
    function showRating(r) {
      open('评价买家',`<p>${escape(r.title)} · ${escape(r.order_id)}</p>${ratingFields(prefs)}
       <label class="toggle-field"><input type="checkbox" required>已核对订单及评价内容，同意提交本条真实评价</label>`, '提交评价');
      dialog.querySelector('form').onsubmit = event => {
        event.preventDefault();
        const f = event.target.elements;
        save('/rating','POST',{order_id:r.order_id,observed_at:r.observed_at,confirmed:true,level:f.level.value,text:f.text.value,anonymous:f.anonymous.checked});
      };
    }
    async function download() {
      const rows = [['订单号','商品 ID','商品','金额','数量','交易状态','评价','售后','下单时间','成交时间']];
      const url = params(1,100);
      const count = Math.ceil(total/100);
      const seen = new Set();
      for(let i=1;i<=count;i++) {
        url.set('page',String(i));
        const batch = await env.api(base+'?'+url);
        if(!current()) return;
        for(const r of batch.items) {
          if (seen.has(r.order_id)) continue;
          seen.add(r.order_id);
          rows.push(["'"+r.order_id,r.item_id ? "'"+r.item_id : '',r.title,r.amount,r.quantity,labels[r.state],labels[r.seller_rating],labels[r.refund],date(r.created_at),date(r.completed_at)]);
        }
      }
      const blob = new Blob(['\uFEFF',rows.map(r=>r.map(csvField).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'});
      const a = document.createElement('a');a.href=URL.createObjectURL(blob);a.download='闲鱼交易-'+new Date().toISOString().slice(0,10)+'.csv';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
      env.toast(`已导出 ${rows.length-1} 条交易记录`);
    }
    form.onsubmit = e => {
      e.preventDefault();
      const fields=new FormData(form);
      search = new URLSearchParams({q:fields.get('q').trim()});
      for(const key of ['start','end']) if(fields.get(key)) search.set(key,Date.parse(fields.get(key)+'T00:00:00+08:00')/1000+(key==='end'?86400:0));
      page=1;load();
    };
    root.onclick = async event => {
      const el=event.target.closest('button'); if(!el || !current()) return;
      if(el.dataset.filter){filter=el.dataset.filter;page=1;load();return;}
      const key=el.dataset.trade; if(!key)return;
      if(key==='close') dialog.close();
      else if(key==='settings')showSettings();
      else if(key.startsWith('detail-'))showDetail(items[Number(key.slice(7))]);
      else if(key.startsWith('rate-'))showRating(items[Number(key.slice(5))]);
      else if(key==='reset'){form.reset();filter='all';form.requestSubmit();}
      else if(key==='prev'||key==='next'){page+=key==='next'?1:-1;load();}
      else if(key==='sync')updateSync(false);
      else if(key==='export') {
        el.disabled=true;
        try { await download(); }
        catch(e){ if(current())msg(e.message); }
        finally {el.disabled=false;}
      }
    };
    load();
    return () => {closed=true;stopPolling();dialog.close();root.onclick=null;root.replaceChildren();};
  }

  window.Trades = {mount};
})();
