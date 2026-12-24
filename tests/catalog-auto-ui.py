"""Headless, offline workbench contract for account-scoped live updates."""
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


FRONTEND = Path(__file__).resolve().parents[1] / 'frontend'
BASE = 'https://workbench.invalid/xianyu-saas/'

# Keep the live request pending until the test supplies an event. Other reads
# can also be held, including responses arriving after a shop switch.
MOCK = r"""
const m = window.m = {
  calls: [], trades: [], aborted: [], errors: [], cursor: 0,
  accounts: [{key:'default', name:'一店'}, {key:'second', name:'二店'}],
  items: [], chats: [], revision: '',
  count(path) { return this.calls.filter(c => c.path === path).length; },
  hide(hidden) {
    Object.defineProperty(document, 'hidden', {value:hidden, configurable:true});
    document.dispatchEvent(new Event('visibilitychange'));
  },
  add(id, title, price) {
    this.items.unshift({id, title, price, price_display:'¥'+price, status:'在售'});
    this.revision += 'x';
  },
  buyer(id, name) {
    this.chats.unshift({chat_id:id, buyer_label:name, item_id:id, preview:'新咨询', manual_mode:false});
  }
};
window.addEventListener('shop-trades-updated', e => m.trades.push(e.detail.accountKey));
window.fetch = async (url, options = {}) => {
  const {pathname, searchParams} = new URL(url, location.href);
  const path = pathname.replace(/^\/xianyu-saas\/api\/(bot\/)?/, '');
  const key = new Headers(options.headers).get('X-Shop-Account');
  const method = options.method || 'GET';
  const cursor = searchParams.get('cursor');
  m.calls.push({path, key, method, cursor});
  const json = (data, status = 200) => new Response(JSON.stringify(data), {status, headers:{'Content-Type':'application/json'}});
  const second = key === 'second';
  const items = second ? [{id:'20',title:'二店独有',price_display:'¥20'}] : m.items;
  const meta = {revision:second ? 'other' : m.revision, synced_at:items.length ? '2026-05-06T15:45:00Z' : '', truncated:false};
  if (path === 'live') {
    if (m.send || cursor === null || !key) m.errors.push('overlapping or unscoped live request');
    if (!cursor) return json({cursor:m.legacy ? '' : 'cursor /+'+(++m.cursor), changed:[]});
    if (cursor !== 'cursor /+'+m.cursor) m.errors.push('stale cursor: '+cursor);
    return new Promise((resolve, reject) => {
      const abort = () => { m.aborted.push(key); m.send = null; reject(new DOMException('stopped','AbortError')); };
      options.signal.addEventListener('abort', abort, {once:true});
      m.send = (changed, status) => {
        options.signal.removeEventListener('abort', abort);
        m.send = null;
        resolve(json({cursor:'cursor /+'+(++m.cursor), changed}, status));
      };
    });
  }
  let response = {};
  switch (path) {
    case 'me': response = {username:'offline',role:'owner'}; break;
    case 'accounts': response = {accounts:m.accounts}; break;
    case 'status': response = {account:m.accounts[+second], connected:true, cookies_set:true, sync_status:'verified', product_count:items.length}; break;
    case 'products': response = m.oldProducts ? {products:items} : {...meta,products:items}; break;
    case 'products/revision': response = meta; break;
    case 'products/delivery-status': response = {available:true,items:[]}; break;
    case 'products/actions': response = {records:[],shop:'模拟店',revision:'actions'+meta.revision,
      products:items.map(p=>({...p,item_id:p.id,actions:{price:'web'}}))}; break;
    case 'ai/products': response = {products:items.map(p=>({item_id:p.id, facts:p}))}; break;
    case 'conversations': response = {conversations:second ? [] : m.chats}; break;
    case 'messages': response = {messages:[{role:'user',content:'咨询商品'+searchParams.get('chat_id')}]}; break;
    case 'conversations/2/takeover': m.chats[0].manual_mode = true; response = {conversation:m.chats[0]}; break;
    case 'trades': response = {sources:{},items:[],settings:{},total:0}; break;
    case 'shop/sync': response = {connected:true,product_count:items.length}; break;
    default:
      if (path.endsWith('/buyer-note')) response = {tags:[],note:''};
      if (path.endsWith('/knowledge')) response = {knowledge:{content:'已有知识'}};
  }
  const result = json(response);
  if (m.hold === path) {
    m.hold = null;
    await new Promise(resolve => { m.release = () => { m.release = null; resolve(); }; });
  }
  return result;
};
"""


def check(page):
    js = page.evaluate
    wait = page.wait_for_function
    el = page.locator
    advance = page.clock.fast_forward

    def view(name):
        el(f'[data-view="{name}"]').first.evaluate('node => node.click()')
        el(f'[data-panel="{name}"]:visible').wait_for()

    def event(*changes, status=200):
        wait('!!m.send')
        js('([list,status]) => m.send(list,status)', [changes, status])

    def counts():
        return js("['products/revision','products','conversations','messages'].map(path=>m.count(path))")

    page.goto(BASE)
    el('#workspace:visible').wait_for()
    wait('!!m.send')
    assert counts() == [1, 1, 1, 0], counts()
    # Neither the home resource clock nor an empty live response should pull lists.
    advance(5500)
    event()
    wait('!!m.send')
    assert counts() == [1, 1, 1, 0]
    js("m.add('1','第一件','10')")
    event('catalog')
    expect(el('#homeProductGrid')).to_contain_text('第一件')
    view('goods')
    expect(el('#refreshProducts')).to_have_attribute('title', '手动同步闲鱼商品 · 最近同步 05/06 15:45')
    el('#productSearch').fill('件')
    event('catalog')
    wait("m.count('products/revision')===3")
    assert counts()[1] == 2
    js("m.add('2','第二件','18')")
    event('catalog')
    expect(el('#productGrid')).to_contain_text('第二件')
    expect(el('#productSearch')).to_have_value('件')

    view('chat')
    before = counts()
    advance(5500)
    assert counts() == before
    js("m.buyer('1','小树')")
    event('inbox')
    expect(el('#chatMessages')).to_contain_text('咨询商品1')
    el('#manualReplyInput').fill('尚未发送')
    js("m.buyer('2','新买家')")
    event('inbox')
    expect(el('#conversationItems')).to_contain_text('新买家')
    expect(el('#chatBuyerName')).to_have_text('小树')
    before = counts()
    js("Object.assign(m.items[1],{title:'新标题',price_display:'¥29'});m.revision+='y'")
    event('catalog')
    expect(el('#chatPinnedProductTitle')).to_have_text('新标题')
    expect(el('#chatPinnedProductPrice')).to_have_text('¥29')
    expect(el('#manualReplyInput')).to_have_value('尚未发送')
    assert counts()[2:] == before[2:]
    # A live event cannot supersede a user-selected chat or a takeover.
    js("m.hold='messages'")
    el('[data-chat-id="2"]').click()
    wait('!!m.release')
    event('inbox')
    assert counts()[2] == before[2]
    js('m.release()')
    expect(el('#chatMessages')).to_contain_text('咨询商品2')
    js("m.hold='conversations/2/takeover'")
    el('#chatTakeoverToggle').click()
    wait('!!m.release')
    event('inbox')
    expect(el('#chatTakeoverToggle')).to_be_disabled()
    js('m.release()')
    advance(1200)
    expect(el('#chatTakeoverToggle')).to_have_attribute('aria-pressed', 'true')
    expect(el('#chatBuyerName')).to_have_text('新买家')

    view('ai-config')
    expect(el('#aiKnowledgeContent')).to_have_value('已有知识')
    el('#aiStoreContent').fill('店铺说明草稿')
    el('#aiKnowledgeContent').fill('补充内容草稿')
    js("m.add('3','第三件','33')")
    event('catalog')
    expect(el('#aiProductList')).to_contain_text('第三件')
    expect(el('#aiProductList .is-active')).to_contain_text('第二件')
    expect(el('#aiStoreContent')).to_have_value('店铺说明草稿')
    expect(el('#aiKnowledgeContent')).to_have_value('补充内容草稿')
    page.once('dialog', lambda dialog: dialog.accept())
    view('product-actions')
    panel = el('#productActionsRoot')
    panel.locator('.product-search-input').fill('件')
    panel.locator('[data-product-id="3"] [data-action="price"]').click()
    panel.locator('[data-price]').fill('31.09')
    js("m.add('4','第四件','44')")
    event('catalog')
    advance(1200)
    expect(panel.locator('dialog[open] [data-price]')).to_have_value('31.09')
    panel.locator('[data-cancel]').click()
    advance(1200)
    expect(panel).to_contain_text('第四件')
    expect(panel.locator('.product-search-input')).to_have_value('件')
    assert js("m.count('products/actions')") == 2

    view('trades')
    before = counts()
    event('trades')
    wait('m.trades.length===1')
    assert js('m.trades') == ['default'] and counts() == before
    view('shops')
    el('#accountTabs [data-account-switch="second"]').wait_for()
    view('goods')
    js("m.hold='products';m.add('5','过期一店商品','51')")
    event('catalog')
    wait('!!m.release && !!m.send')
    page.once('dialog', lambda dialog: dialog.accept())
    el('#accountTabs [data-account-switch="second"]').click()
    expect(el('#productGrid')).to_contain_text('二店独有')
    wait("m.aborted.includes('default') && !!m.send")
    js('m.release()')
    expect(el('#productGrid')).not_to_contain_text('过期一店商品')
    assert js("m.calls.filter(r=>r.path==='live').at(-1).key") == 'second'
    js('m.hide(true)')
    wait("m.aborted.includes('second')")
    before = counts()
    reads = js("m.count('live')")
    advance(35000)
    assert not js('!!m.send') and counts() == before and js("m.count('live')") == reads
    js('m.hide(false)')
    wait('!!m.send')
    assert js("m.calls.filter(r=>r.path==='live').at(-2).cursor") == ''
    view('chat')
    event(status=503)
    before = counts()
    reads = js("m.count('live')")
    advance(2000)
    assert js("m.count('live')") == reads
    advance(3200)
    wait('!!m.send')
    assert counts()[2] > before[2]
    assert js('m.errors') == []
    assert js("m.calls.filter(r=>r.method!=='GET').map(r=>r.path)") == ['conversations/2/takeover']
    view('goods')
    el('#refreshProducts').click()
    expect(el('#toastRegion')).to_contain_text('已同步')
    assert js("m.count('shop/sync')") == 1
    el('#logoutButton').click()
    el('#authScreen:visible').wait_for()
    assert not js('!!m.send')

    # Old ui-check.mjs shape: empty cursor, no metadata, no hot loop.
    js("localStorage.legacyTest='1';localStorage.removeItem('xianyu-saas.active-account:offline')")
    page.reload()
    el('#workspace:visible').wait_for()
    view('chat')
    before = counts()
    js("m.buyer('1','回退买家')")
    advance(5100)
    expect(el('#conversationItems')).to_contain_text('回退买家')
    assert counts()[2] == before[2] + 1 and js("m.count('live')") == 1


def main():
    errors = []

    def assets(route):
        url = route.request.url
        path = urlsplit(url).path.removeprefix('/xianyu-saas/')
        file = FRONTEND / (path or 'index.html')
        if url.startswith(BASE) and file.is_file() and FRONTEND in file.resolve().parents:
            return route.fulfill(path=file)
        errors.append(url)
        route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(service_workers='block', timezone_id='UTC', viewport={'width': 1440, 'height': 950})
        page.set_default_timeout(5000)
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/*', assets)
        page.clock.install()
        page.add_init_script(MOCK + "\nif (localStorage.legacyTest) m.legacy=m.oldProducts=true;")
        try:
            check(page)
            assert not errors, errors
        finally:
            browser.close()
    print('Offline catalog UI passed: live cursors, scoped snapshots, chat, AI, actions, trades, cancellation and fallback')


if __name__ == '__main__':
    main()
