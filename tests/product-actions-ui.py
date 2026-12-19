"""Offline browser contract for the product actions panel. No server or real shop."""
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ASSETS = Path(__file__).resolve().parents[1] / "frontend" / "assets"
WIDTHS = (1366, 1700, 390, 320)

FIXTURE = """many => {
  const base = '/api/bot/products/actions';
  const products = [
    {item_id:'101',title:'<img src=x> 测试商品'+'VeryLongName'.repeat(20),status:'在售',price:'12.00',actions:{price:'check',down:'check'}},
    {item_id:'102',title:'商品二',status:'已下架',price:'15.00',actions:{up:'web'}},
    {item_id:'103',title:'商品三',status:'已售出',price:'',actions:{}},
    {item_id:'106',title:'可下架商品',status:'在售',price:'8.00',actions:{down:'web'},image_url:'https://invalid.test/unsafe'},
    {item_id:'107',title:'旧操作',status:'在售',price:'9.00',actions:{price:'seller'}},
    {item_id:'108',title:'旧版响应',status:'已下架',price:'10.00',actions:{up:'check'}},
    {item_id:'109',title:'待同步商品',status:'在售',price:'11.00',actions:{down:'check'},needs_sync:true},
  ];
  if (many) {
    for (let i = 0; i < 24; i++) products.push({item_id:i ? String(300+i) : '9'.repeat(64),
      title:'库存商品'+i, status:'在售', price:'99999999.99', actions:{price:'web',down:'web'}});
    for (let i = 0; i < 12; i++) products.push({item_id:String(400+i),title:'下架商品'+i,
      status:'已下架',price:'1.00',actions:{up:'check'}});
  }
  const records = [{item_id:'107',state:'manual',confirmed_at:1700000000,action:'price'}];
  let preview;
  window.calls = []; window.notices = []; window.current = true; window.refreshes = 0;
  window.canLoad = true;
  window.env = {
    valid: () => window.current,
    products: () => [{id:101,title:'测试商品',image_url:'https://invalid.test/raw'}],
    refresh: async () => { window.refreshes++; },
    toast: (message, type) => window.notices.push([message, type]),
    api: async (url, options) => {
      const body = options.body && JSON.parse(options.body);
      const route = url.slice(base.length);
      calls.push({url, route, body, method:options.method || 'GET'});
      if (url === base) return {revision:'a'.repeat(64), synced_at:'2020-01-01T00:00:00Z',
        shop:'测试店铺',products:structuredClone(products),records:structuredClone(records),can_load_offline:canLoad};
      if (route === '/off-shelf') {
        if (body.page === 1) {
          products.push({item_id:'104',title:'带规格的下架商品',status:'已下架',price:'4.00',actions:{up:'check',price:'seller'}});
          return {item_ids:['104'], more:true};
        }
        products.push({item_id:'105',title:'受限类目商品',status:'已下架',price:'6.00',actions:{up:'check'}});
        return {item_ids:['105'], more:false};
      }
      if (route === '/preview') {
        const item = products.find(p => p.item_id === body.item_id);
        if (item.item_id === '105' || (item.item_id === '101' && body.action === 'down')) {
          throw {status:409, detail:{code:'action_unavailable', message:item.item_id === '105'
            ? '闲鱼网页版不支持编辑此分类' : '未能核实商品状态或操作权限'}};
        }
        preview = {...body, title:item.title, shop:'测试店铺', mode:'web', before_value:body.price ? item.price : item.status,
          target:body.price || (body.action === 'down' ? '已下架' : '在售'), preview_token:'f'.repeat(32)};
        if (item.item_id === '104' && body.action === 'up') Object.assign(preview, {
          mode:'web',quantity:3,relist:{price_min:'4.00',price_max:'5.25',sku_count:2,image_count:1}
        });
        if (item.item_id === '108') Object.assign(preview, {mode:'seller',reason:'请在闲鱼 App 中处理上架'});
        return {preview:{...preview,...window.overridePreview}};
      }
      if (route === '/confirm') {
        if (window.holdConfirm) await new Promise(resolve => { window.finish = resolve; });
        if (window.rejectChanged) throw {status:409,detail:{message:'商品编辑资料已变化，请重新预览'}};
        if (window.timeoutConfirm) throw {status:503};
        if (preview.mode !== 'web' || !body.confirmed || body.preview_token !== preview.preview_token) throw Error('Invalid confirmation');
        products.find(item => item.item_id === preview.item_id).needs_sync = true;
        const record = {...preview, state:preview.item_id === '102' ? 'unknown' : preview.item_id === '104' ? 'verified' : 'submitted',
          confirmed_at:1700000000,check:preview.item_id === '104' ? 'matched' : 'pending'};
        records.unshift(record);
        return {record};
      }
      throw Error('Unexpected endpoint');
    }
  };
  if (many) env.productThumb = product => {
    if (product.id !== 101) throw Error('Unexpected image source');
    return '<span class="product-thumb"><img alt="" referrerpolicy="no-referrer" src="data:image/gif;base64,R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs="></span>';
  };
  window.cleanup = ProductActions.mount(document.querySelector('#productActionsRoot'), env);
}"""


def action(page, item_id, key):
    return page.locator(f'#productActionsRoot [data-product-id="{item_id}"] [data-action="{key}"]')


def check_bounds(page):
    issues = page.evaluate("""() => {
      const bad = [];
      if (document.documentElement.scrollWidth > innerWidth) bad.push('page');
      for (const el of document.querySelectorAll(`.product-toolbar, .product-view-switch, .product-row, .product-cell,
        .product-card, .product-card-body, .product-card-actions, .product-actions, .product-pagination, .badge,
        button, input, dialog[open], .pa-body, .dialog-actions, ol`)) {
        const box = el.getBoundingClientRect();
        if (!box.width) continue;
        const parent = el.closest('[data-product-id]')?.getBoundingClientRect();
        if (box.left < -1 || box.right > innerWidth+1 || el.scrollWidth > el.clientWidth+1 ||
            (parent && (box.right > parent.right+1 || box.left < parent.left-1)) ||
            (el.matches('.badge') && box.width > 80)) bad.push([el.className, box.width, el.scrollWidth]);
      }
      for (const actions of document.querySelectorAll('.product-actions, .product-card-actions')) {
        const row = actions.closest('[data-product-id]');
        const boxes = [...actions.children].map(el => el.getBoundingClientRect());
        if (boxes.length === 2 && (boxes[0].right > boxes[1].left || boxes[0].top !== boxes[1].top)) bad.push('actions');
        if (row.matches('.product-row') && boxes.at(-1).right < row.getBoundingClientRect().right-24) bad.push('alignment');
      }
      return bad;
    }""")
    assert not issues, (page.viewport_size, issues)


def check_catalog(page):
    page.evaluate(FIXTURE, True)
    loc = page.locator
    expect(loc('.product-card-grid.is-list-view .product-row')).to_have_count(12)
    expect(loc('select')).to_have_count(1)
    expect(loc('.product-page-size-select')).to_have_value('12')
    expect(loc('[data-mode="list"]')).to_have_attribute('aria-pressed', 'true')
    expect(loc('[data-status="在售"]')).to_have_attribute('aria-pressed', 'true')
    expect(loc('.product-row').first).to_contain_text('ID 101')
    expect(loc('.product-row').first).to_contain_text('¥12.00')
    expect(loc('[data-product-id="106"] .product-monogram')).to_have_text('可')
    for mode in ('list', 'cards'):
        loc(f'[data-mode="{mode}"]').click()
        expect(loc('img')).to_have_count(1)
        assert loc('[data-product-id="101"] img').get_attribute('src').startswith('data:image/gif')
        for width in WIDTHS:
            page.set_viewport_size({'width': width, 'height': 844})
            check_bounds(page)
    expect(loc('.product-card')).to_have_count(12)
    expect(loc('[data-prev]')).to_be_disabled()
    loc('[data-next]').click()
    expect(loc('.product-page-label')).to_have_text('第 2 / 3 页')
    loc('[data-mode="list"]').click()
    expect(loc('.product-page-label')).to_have_text('第 2 / 3 页')
    loc('[data-prev]').click()
    loc('.product-page-size-select').select_option('24')
    expect(loc('.product-row')).to_have_count(24)
    loc('[data-next]').click()
    expect(loc('.product-row')).to_have_count(2)
    expect(loc('[data-next]')).to_be_disabled()
    search = loc('input[type=search]')
    search.fill('  verylongNAME ')
    expect(loc('.product-row')).to_have_count(1)
    expect(action(page, 101, 'price')).to_be_visible()
    search.fill('不存在')
    expect(loc('.product-grid-empty')).to_contain_text('没有找到')
    search.fill('323')
    expect(action(page, 323, 'down')).to_be_visible()
    expect(loc('.product-page-label')).to_have_text('第 1 / 1 页')
    loc('.product-page-size-select').select_option('12')
    assert page.evaluate('calls.length === 1')
    loc('[data-offline]').click()
    expect(search).to_have_value('')
    expect(loc('[data-status="已下架"]')).to_have_attribute('aria-pressed', 'true')
    expect(loc('.product-page-label')).to_have_text('第 2 / 2 页')
    loc('[data-mode="cards"]').click()
    action(page, 104, 'up').click()
    expect(loc('dialog[open] [data-review]')).to_contain_text('保持库存 3 件')
    page.keyboard.press('Escape')
    expect(loc('dialog')).to_be_hidden()
    assert page.evaluate("!calls.some(c => c.route === '/confirm')")
    page.evaluate('cleanup()')


def check_actions(page):
    page.evaluate(FIXTURE, False)
    loc = page.locator
    status = loc('[role=status]')
    confirm = loc('[data-confirm]')
    offline = loc('[data-offline]')
    review = loc('[data-review]')
    expect(action(page, 101, 'price')).to_be_visible()
    assert page.evaluate("typeof cleanup === 'function' && calls.length === 1 && calls[0].method === 'GET'")
    expect(loc('a, img, [data-product], dialog[open]')).to_have_count(0)
    expect(loc('details')).to_be_hidden()
    expect(status).to_contain_text('预览时核实')
    assert loc('[data-product-id]').evaluate_all('rows => rows.map(row => row.dataset.productId)') == ['101', '106']
    assert loc('[data-action]').all_text_contents() == ['改价', '下架', '下架']
    expect(loc('[data-product-id="101"] .product-monogram')).to_have_text('<')
    action(page, 101, 'price').click()
    expect(loc('dialog:modal [data-price]')).to_be_focused()
    expect(review).to_be_hidden()
    check_bounds(page)
    for value in ('0', '10.111'):
        loc('[data-price]').fill(value)
        loc('[data-preview]').click()
        expect(loc('[role=alert]')).to_contain_text('正数价格')
    assert page.evaluate("calls.length === 1 && notices[0][1] === 'warning'")
    loc('[data-cancel]').click()
    action(page, 101, 'down').click()
    expect(status).to_have_text('未能核实商品状态或操作权限')
    expect(confirm).to_be_hidden()
    expect(action(page, 101, 'down')).to_have_count(0)
    loc('[data-status="已下架"]').click()
    assert loc('[data-product-id]').evaluate_all('rows => rows.map(row => row.dataset.productId)') == ['102', '108']
    loc('[data-status="在售"]').click()
    expect(action(page, 101, 'down')).to_have_count(0)
    action(page, 101, 'price').click()
    loc('[data-price]').fill('10.01')
    loc('[data-price]').press('Enter')
    expect(loc('dialog:modal [data-review]')).to_contain_text('¥12.00 → ¥10.01')
    expect(review).to_contain_text('测试店铺 · <img src=x>')
    expect(loc('img')).to_have_count(0)
    for width in WIDTHS:
        page.set_viewport_size({'width': width, 'height': 844})
        check_bounds(page)
    loc('[data-cancel]').click()
    assert page.evaluate("calls.length === 3 && calls[2].body.price === '10.01' && !calls.some(c => c.route === '/confirm')")
    action(page, 101, 'price').click()
    loc('[data-price]').fill('10.01')
    loc('[data-preview]').click()
    expect(confirm).to_have_text('确认提交改价')
    page.evaluate('window.holdConfirm = true')
    confirm.click()
    expect(confirm).to_be_disabled()
    expect(loc('[data-cancel]')).to_be_disabled()
    expect(offline).to_be_disabled()
    page.keyboard.press('Escape')
    expect(loc('dialog:modal')).to_be_visible()
    confirm.evaluate('button => button.click()')
    page.evaluate('window.holdConfirm = false; finish()')
    expect(loc('ol')).to_contain_text('平台已受理')
    expect(loc('ol li')).to_have_count(1)
    assert page.evaluate("calls[4].method === 'POST' && calls[4].body.confirmed === true && refreshes === 0")
    assert page.evaluate("calls.filter(c => c.route === '/confirm').length === 1")
    expect(loc('[data-product-id="101"]')).to_have_count(0)
    loc('[data-status="已下架"]').click()
    action(page, 102, 'up').click()
    expect(loc('[data-price]')).to_be_hidden()
    expect(confirm).to_have_text('确认提交上架')
    confirm.click()
    expect(status).to_contain_text('勿重复提交')
    loc('[data-refresh]').click()
    assert page.evaluate("refreshes === 1 && calls.filter(c => c.route === '/confirm').length === 2")
    expect(offline).to_have_text('获取下架商品')
    offline.click()
    expect(offline).to_have_text('加载更多下架商品')
    expect(action(page, 104, 'price')).to_have_count(0)
    action(page, 104, 'up').click()
    expect(review).to_contain_text('¥4.00 – ¥5.25 · 2 个规格 · 1 张图片 · 保持库存 3 件')
    expect(confirm).to_have_text('确认提交上架')
    assert page.evaluate("calls.filter(c => c.route === '/confirm').length === 2")
    check_bounds(page)
    page.evaluate('window.rejectChanged = true')
    confirm.click()
    expect(status).to_contain_text('请重新预览')
    expect(confirm).to_be_hidden()
    page.evaluate('window.rejectChanged = false')
    action(page, 104, 'up').click()
    confirm.click()
    expect(status).to_contain_text('已重新上架')
    expect(loc('ol li').filter(has_text='已核验在售')).to_be_visible()
    offline.click()
    expect(offline).to_have_text('获取下架商品')
    action(page, 105, 'up').click()
    expect(review).to_be_hidden()
    expect(confirm).to_be_hidden()
    expect(status).to_have_text('闲鱼网页版不支持编辑此分类')
    expect(action(page, 105, 'up')).to_have_count(0)
    action(page, 108, 'up').click()
    expect(confirm).to_be_hidden()
    expect(loc('[data-product-id]')).to_have_count(0)
    expect(loc('ol li')).to_have_count(3)
    assert page.evaluate("calls.filter(c => c.route === '/off-shelf').map(c => c.body.page).join() === '1,2'")
    assert page.evaluate("calls.filter(c => c.route === '/confirm').length === 4")
    loc('[data-status="在售"]').click()
    for invalid in ({'item_id': '101'}, {'action': 'up'}, {'target': '在售'}, {'preview_token': 'invalid'}):
        page.evaluate('value => window.overridePreview = value', invalid)
        action(page, 106, 'down').click()
        expect(review).to_be_hidden()
        expect(confirm).to_be_hidden()
    expect(action(page, 106, 'down')).to_have_count(0)
    page.evaluate('window.overridePreview = null')
    loc('[data-refresh]').click()
    action(page, 106, 'down').click()
    expect(review).to_contain_text('在售 → 已下架')
    expect(confirm).to_have_text('确认提交下架')
    confirm.click()
    expect(loc('ol li')).to_have_count(4)
    expect(loc('[data-action]')).to_have_count(0)
    expect(offline).to_be_visible()
    expect(loc('details')).to_be_visible()
    assert page.evaluate("calls.filter(c => c.route === '/confirm').length === 5")
    assert page.evaluate("!/卖家中心|核对单|App|手动操作/.test(document.body.textContent + JSON.stringify(notices))")
    assert page.evaluate("calls.every(c => !c.route || (c.method === 'POST' && (c.route === '/confirm' ? "
                         "Object.keys(c.body).sort().join() === 'confirmed,preview_token' : c.body.revision === 'a'.repeat(64))))")
    check_bounds(page)
    loc('[data-status="已下架"]').click()
    page.evaluate('window.timeoutConfirm = true; window.overridePreview = {mode:"web"}')
    action(page, 108, 'up').click()
    confirm.click()
    expect(status).to_contain_text('勿重复提交')
    expect(loc('[data-action]')).to_have_count(0)
    expect(confirm).to_be_hidden()
    page.evaluate('window.canLoad = false')
    loc('[data-refresh]').click()
    expect(offline).to_be_hidden()
    page.evaluate("""() => {
      env.api = (path, opts) => new Promise(resolve => { window.finish = resolve; window.pending = opts.signal; });
      window.previousCount = notices.length;
    }""")
    action(page, 105, 'up').click()
    expect(action(page, 105, 'up')).to_be_disabled()
    expect(loc('[data-refresh]')).to_be_disabled()
    page.evaluate('current = false; cleanup(); finish({});')
    expect(loc('#productActionsRoot > *')).to_have_count(0)
    assert page.evaluate('pending.aborted && notices.length === previousCount')


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(offline=True, viewport={'width': 1366, 'height': 844})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.set_default_timeout(3000)
        page.set_content('''<div class="workspace"><aside class="sidebar"></aside><div class="workspace-main">
          <main class="main-content"><section class="view-panel is-visible"><div class="business-tabs"></div>
          <div id="productActionsRoot"></div></section></main></div></div>''')
        for name in ['app.css', 'product-actions.css']:
            page.add_style_tag(path=ASSETS / name)
        page.add_script_tag(path=ASSETS / 'product-actions.js')
        check_catalog(page)
        check_actions(page)
        assert not errors, errors
        browser.close()
    print('product actions browser contract passed (1366, 1700, 390, 320)')


if __name__ == '__main__':
    main()
