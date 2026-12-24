"""Headless transaction views with a local snapshot mock and virtual time."""
from pathlib import Path

from playwright.sync_api import sync_playwright


ASSETS = Path(__file__).resolve().parents[1] / 'frontend' / 'assets'
MOCK = '''() => {
  window.writes = [];
  window.reads = 0;
  window.messages = [];
  window.shop = 'first';
  window.data = {
    settings:{revision:5, auto_sync:true, interval_minutes:5, interval_revision:2,
              mode:'off', text:'原草稿', delay:30, anonymous:false, level:'positive'},
    running:true, items:[], total:0,
    sources:{orders:{status:'queued'}, ratings:{status:'ok',last_success:1700000000}, refunds:{status:'never'},
             metrics:{status:'queued'}, metrics1:{status:'partial'}, metrics30:{status:'queued'}}
  };
  window.notify = (accountKey = shop) => window.dispatchEvent(new CustomEvent('shop-trades-updated', {detail:{accountKey}}));
  window.mount = view => {
    window.dispose?.();
    const account = shop;
    window.dispose = Trades.mount(document.querySelector('#ratingRoot'), {
      accountKey:account, valid:() => account === shop,
      toast:message => messages.push(message),
      api:async (url, options) => {
        if (options.method) {
          const body = JSON.parse(options.body || '{}');
          writes.push([url,options.method,body]);
          if (window.holdWrite) await new Promise(resolve => window.finishWrite = resolve);
          if (url.endsWith('/sync')) return structuredClone(data);
          if (url.endsWith('/sync-interval')) {
            if (body.interval_revision !== data.settings.interval_revision) throw Object.assign(new Error('版本冲突'), {status:409});
            const result = {...body,interval_revision:body.interval_revision+1};
            Object.assign(data.settings, result);
            return result;
          }
          if (url.endsWith('/rating')) return {queued:true};
          if (body.revision !== data.settings.revision) throw new Error('版本冲突');
          Object.assign(data.settings, body, {revision:body.revision+1});
          return structuredClone(data.settings);
        }
        reads++;
        window.signal = options.signal;
        if (window.hold) return new Promise(resolve => window.release = () => resolve(structuredClone(data)));
        return structuredClone(data);
      }
    }, view);
  };
}'''


def check(page):
    page.route('**/*', lambda route: route.abort())
    page.set_content('<!doctype html><html lang="zh-CN"><body><div id="ratingRoot"></div></body></html>')
    for name in ('app.css', 'trades.css'):
        page.add_style_tag(path=ASSETS / name)
    page.add_script_tag(path=ASSETS / 'trades.js')
    page.clock.install()
    page.evaluate(MOCK)
    interval = page.get_by_role('spinbutton', name='本店自动同步时间（分钟）')
    save = page.locator('[data-trade=save-interval]')
    sync = page.locator('[data-trade=sync]')
    source = page.locator('[data-source]')
    settings = page.locator('[data-trade=settings]')
    state = page.locator('[data-rating-state]')
    for view in ('orders', 'refunds', 'ratings'):
        page.evaluate('view => mount(view)', view)
        assert not page.locator('[role=switch], [name=auto_sync]').count()
        assert interval.is_visible() and interval.input_value() == '5' and save.is_disabled()
        assert interval.get_attribute('value') == '5'
        assert settings.count() == int(view == 'ratings')
        assert sync.is_enabled() == (view != 'orders')
        assert {'orders':'等待同步', 'refunds':'尚未同步', 'ratings':'上次同步'}[view] in source.inner_text()
        for width in (1366, 390, 320):
            page.set_viewport_size({'width':width, 'height':750})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), (view,width)
    assert settings.inner_text() == '自动评价' and state.inner_text() == '未启用'
    reads = page.evaluate('reads')
    page.evaluate("notify('other')")
    page.clock.fast_forward(60000)
    assert page.evaluate('reads') == reads
    for value in ('', '4', '7.5', '1441', '5'):
        interval.fill(value)
        assert save.is_disabled()
    assert page.evaluate('writes.length') == 0
    interval.fill('1440')
    page.evaluate('notify(); notify(); notify()')
    page.clock.fast_forward(250)
    assert page.evaluate('reads') == reads + 1 and interval.input_value() == '1440'
    save.click()
    assert page.evaluate('writes.at(-1)') == ['/api/bot/trades/sync-interval','PUT',{'interval_minutes':1440,'interval_revision':2}]
    for view in ('orders', 'refunds', 'ratings'):
        page.evaluate('view => mount(view)', view)
        assert interval.input_value() == '1440' and save.is_disabled()
    assert state.inner_text() == '未启用'
    page.evaluate("""() => {
      data.items=[{order_id:'1',item_id:'2',buyer_id:'3',state:'completed',seller_rating:'eligible',refund:'none',
                   task_status:'rejected',task_origin:'manual',task_updated_at:1700000001}];
      data.total=1; notify();
    }""")
    page.clock.fast_forward(250)
    page.locator('[data-trade=detail-0]').click()
    detail = page.locator('dialog').inner_text()
    assert all(label in detail for label in ('交易成功','待我评价','手动评价','提交未通过','未记录具体原因'))
    assert not page.locator('[data-trade=rate-0]').count() and page.evaluate('writes.length') == 1
    page.keyboard.press('Escape')
    page.evaluate("Object.assign(data.items[0], {task_reason:'rating_not_allowed',orders_at:1700000020,ratings_at:1700000020}); notify()")
    page.clock.fast_forward(250)
    assert '暂不可评' in page.locator('[data-body]').inner_text()
    assert not page.locator('[data-trade=rate-0]').count()
    page.locator('[data-trade=detail-0]').click()
    assert '闲鱼暂不允许评价这笔订单' in page.locator('dialog').inner_text()
    assert '待我评价' not in page.locator('dialog').inner_text()
    page.keyboard.press('Escape')
    page.evaluate("Object.assign(data.items[0], {rating_permission:'eligible'}); notify()")
    page.clock.fast_forward(250)
    assert page.locator('[data-trade=rate-0]').is_visible()
    assert page.evaluate('writes.length') == 1
    page.evaluate("Object.assign(data.items[0], {task_reason:'rating_expired',orders_at:1700000020,ratings_at:1700000020}); notify()")
    page.clock.fast_forward(250)
    assert '已超过闲鱼评价期限' in page.locator('[data-body]').inner_text()
    assert not page.locator('[data-trade=rate-0]').count()
    page.locator('[data-trade=detail-0]').click()
    assert '已超过闲鱼评价期限' in page.locator('dialog').inner_text()
    page.keyboard.press('Escape')
    sync.click()
    assert '冷却' in page.evaluate('messages.at(-1)')
    page.evaluate("Object.assign(data.sources.ratings,{status:'partial',seen:30,total:51}); notify()")
    page.clock.fast_forward(250)
    assert sync.is_disabled() and '30 / 51' in source.inner_text()
    page.evaluate('''() => {
        data.sources.ratings.status='ok';
        data.items=[{order_id:'1',item_id:'2',buyer_id:'3',state:'completed',seller_rating:'eligible',refund:'none'}];
        data.total=1;
    }''')
    page.clock.fast_forward(4100)
    assert sync.is_enabled() and page.locator('[data-trade=export]').is_visible()
    page.locator('[name=q]').fill('未提交的搜索词')
    page.locator('[data-trade=rate-0]').click()
    draft = page.locator('#ratingRoot dialog textarea')
    draft.fill('编辑中')
    submit = page.locator('dialog button[type=submit]')
    submit.click()  # Missing the mandatory confirmation.
    reads = page.evaluate('reads')
    page.evaluate("data.items[0].title='新商品名'; notify(); notify()")
    page.clock.fast_forward(61000)
    assert draft.input_value() == '编辑中' and page.evaluate('reads') == reads
    assert page.evaluate('writes.length') == 2
    page.keyboard.press('Escape')
    page.get_by_text('新商品名', exact=True).wait_for()
    assert page.evaluate('reads') == reads + 1 and page.locator('[name=q]').input_value() == '未提交的搜索词'
    settings.click()
    assert page.locator('dialog h2').inner_text() == '自动评价'
    assert '自动同步' not in page.locator('dialog').inner_text()
    page.locator('dialog select[name=mode]').select_option('completed')
    draft.fill('仅供离线验证')
    prompts = []
    page.once('dialog', lambda d: (prompts.append(d.message), d.dismiss()))
    submit.click()
    assert '发布真实评价' in prompts[0] and '自动同步' not in prompts[0]
    assert page.evaluate('writes.length') == 2 and draft.input_value() == '仅供离线验证'
    page.evaluate('window.holdWrite = true')
    page.once('dialog', lambda d: d.accept())
    submit.click()
    page.evaluate("notify(); document.querySelector('dialog form').requestSubmit()")
    page.keyboard.press('Escape')
    assert submit.is_disabled() and draft.input_value() == '仅供离线验证'
    assert page.evaluate('writes.length') == 3
    body = page.evaluate('writes.at(-1)[2]')
    assert body['revision'] == 5 and body['confirmed'] and 'auto_sync' not in body and 'interval_minutes' not in body
    page.evaluate('window.holdWrite = false; finishWrite()')
    page.get_by_text('已启用', exact=True).wait_for()
    interval.fill('5')
    save.click()
    assert state.inner_text() == '已启用' and page.evaluate('writes.length') == 4
    assert page.evaluate('writes.at(-1)[2]') == {'interval_minutes':5,'interval_revision':3}
    assert page.evaluate('data.settings.revision') == 6
    page.evaluate("shop='second'; notify('first')")
    reads = page.evaluate('reads')
    page.clock.fast_forward(61000)
    assert page.evaluate('reads') == reads
    page.evaluate("mount('ratings'); window.hold = true; notify()")
    page.clock.fast_forward(250)
    page.evaluate('dispose(); release(); notify()')
    assert page.evaluate('signal.aborted') and not page.locator('.trade-board').count()
    reads = page.evaluate('reads')
    page.clock.fast_forward(61000)
    assert page.evaluate('reads') == reads


if __name__ == '__main__':
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(service_workers='block')
        page.set_default_timeout(4000)
        errors = []
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        check(page)
        assert not errors, errors
        browser.close()
        print('Offline trade sync UI passed: shared interval, scoped refresh, confirmations and disposal')
