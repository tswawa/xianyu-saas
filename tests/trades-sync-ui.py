"""Headless transaction views with a local snapshot mock and virtual time."""
from pathlib import Path

from playwright.sync_api import sync_playwright


ASSETS = Path(__file__).resolve().parents[1] / 'frontend' / 'assets'
MOCK = '''() => {
  window.writes = [];
  window.reads = 0;
  window.messages = [];
  window.shop = 1;
  window.data = {
    settings:{revision:5, auto_sync:false, mode:'off', text:'原草稿', delay:30, anonymous:false, level:'positive'},
    running:true, items:[], total:0,
    sources:{orders:{status:'queued'}, ratings:{status:'ok',last_success:1700000000}, refunds:{status:'never'},
             metrics:{status:'queued'}, metrics1:{status:'partial'}, metrics30:{status:'queued'}}
  };
  window.mount = view => {
    window.dispose?.();
    const account = shop;
    window.dispose = Trades.mount(document.querySelector('#ratingRoot'), {
      valid:() => account === shop,
      toast:message => messages.push(message),
      api:async (url, options) => {
        if (options.method) {
          const body = JSON.parse(options.body || '{}');
          writes.push([url,options.method,body]);
          if (url.endsWith('/sync')) return structuredClone(data);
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
    switch = page.get_by_role('switch', name='自动同步')
    sync = page.locator('[data-trade=sync]')
    source = page.locator('[data-source]')
    settings = page.locator('[data-trade=settings]')
    state = page.locator('[data-rating-state]')
    for view in ('orders', 'refunds', 'ratings'):
        page.evaluate('view => mount(view)', view)
        assert switch.is_visible() and not switch.is_checked()
        assert '15 分钟' in page.locator('.trade-sync-bar').inner_text()
        assert settings.count() == int(view == 'ratings')
        assert sync.is_enabled() == (view != 'orders')
        assert {'orders':'等待同步', 'refunds':'尚未同步', 'ratings':'上次同步'}[view] in source.inner_text()
        for width in (1366, 390, 320):
            page.set_viewport_size({'width':width, 'height':750})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), (view,width)
    assert settings.inner_text() == '自动评价' and state.inner_text() == '未启用'
    assert page.evaluate('writes.length') == 0
    reads = page.evaluate('reads')
    page.clock.fast_forward(60000)
    assert page.evaluate('reads') == reads
    sync.click()
    assert '冷却' in page.evaluate('messages.at(-1)')
    switch.click()
    assert page.evaluate('writes.at(-1)') == ['/api/bot/trades/auto-sync','PUT',{'revision':5,'auto_sync':True}]
    assert switch.is_checked() and state.inner_text() == '未启用'
    page.evaluate("Object.assign(data.sources.ratings,{status:'partial',seen:30,total:51})")
    page.clock.fast_forward(31000)
    assert sync.is_disabled() and '30 / 51' in source.inner_text()
    page.evaluate('''() => {
        data.sources.ratings.status='ok';
        data.items=[{order_id:'1',item_id:'2',buyer_id:'3',state:'completed',seller_rating:'eligible',refund:'none'}];
        data.total=1;
    }''')
    page.clock.fast_forward(4100)
    assert sync.is_enabled() and page.locator('[data-trade=export]').is_visible()
    page.locator('[data-trade=rate-0]').click()
    draft = page.locator('#ratingRoot dialog textarea')
    draft.fill('编辑中')
    submit = page.locator('dialog button[type=submit]')
    submit.click()  # Missing the mandatory confirmation.
    reads = page.evaluate('reads')
    page.clock.fast_forward(61000)
    assert draft.input_value() == '编辑中' and page.evaluate('reads') == reads
    assert page.evaluate('writes.length') == 2
    page.keyboard.press('Escape')
    switch.click()
    assert not switch.is_checked()
    settings.click()
    assert page.locator('dialog h2').inner_text() == '自动评价'
    assert '需要开启自动同步' in page.locator('dialog').inner_text()
    page.locator('dialog select[name=mode]').select_option('completed')
    draft.fill('仅供离线验证')
    prompts = []
    page.once('dialog', lambda d: (prompts.append(d.message), d.dismiss()))
    submit.click()
    assert '同时开启自动同步' in prompts[0] and '发布真实评价' in prompts[0]
    assert page.evaluate('writes.length') == 3 and draft.input_value() == '仅供离线验证'
    page.once('dialog', lambda d: d.accept())
    submit.click()
    page.get_by_text('已启用', exact=True).wait_for()
    assert switch.is_checked() and page.evaluate('writes.at(-1)[2].auto_sync')
    switch.click()
    assert switch.is_checked() and page.evaluate('writes.length') == 4
    assert '关闭自动评价' in page.evaluate('messages.at(-1)')
    page.evaluate('shop++')
    reads = page.evaluate('reads')
    page.clock.fast_forward(61000)
    assert page.evaluate('reads') == reads
    page.evaluate("mount('ratings'); window.hold = true")
    page.clock.fast_forward(31000)
    page.evaluate('dispose(); release()')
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
        print('Offline trade sync UI passed: responsive views, refresh, confirmations and disposal')
