"""Offline full workbench smoke with real API, temporary tenants and no seller I/O."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from urllib.parse import urlsplit

import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'backend'), str(ROOT / 'worker')]


def check_relist(page):
    import relist
    import shop_sync
    from seller_products import SEARCH

    item = {'itemId': '202', 'itemStatus': '1', 'title': '离线下架商品', 'reservePrice': '7.50'}
    detail = {'itemId': '202', 'itemStatus': '-2', 'quantity': 2,
              'itemTextDTO': {'title': item['title'], 'desc': '模拟商品'}, 'itemCatDTO': {'catId': 11},
              'itemPriceDTO': {'priceInCent': '750'}, 'itemPostFeeDTO': {'canFreeShipping': 'true'},
              'itemAddrDTO': {'city': '测试'}, 'imageInfoDOList': [{'url': 'https://example.test/cover.jpg'}]}

    def reply(data):
        return {'ret': ['SUCCESS::成功'], 'data': data}

    responses = [reply({'code': 'success', 'data': {'itemSearchResponseList': [item]}}), reply(detail),
                 reply(detail), reply({'itemId': '202'}), reply({**detail, 'itemStatus': '0'})]
    panel = page.locator('#productActionsRoot')
    with patch.object(shop_sync, '_request', side_effect=responses) as platform:
        panel.locator('[data-offline]').click()
        panel.locator('[data-product-id="202"] [data-action="up"]').click()
        panel.get_by_text('确认提交上架', exact=True).wait_for()
        assert '保持库存 2 件' in panel.locator('[data-review]').inner_text()
        assert [c.args[2] for c in platform.call_args_list] == [SEARCH, relist.DETAIL]
        panel.locator('[data-confirm]').click()
        panel.locator('ol li').filter(has_text='已核验在售').wait_for()
        assert not panel.locator('[data-product-id="202"]').count()
        assert [c.args[2] for c in platform.call_args_list] == [SEARCH, relist.DETAIL, relist.DETAIL, relist.EDIT, relist.DETAIL]
        payload = platform.call_args_list[3].args[3]
        assert (payload['itemId'], payload['itemStatus'], payload['quantity']) == ('202', '0', 2)


def check_delivery_layout(page):
    panel = page.locator('#advancedDeliveryRoot .advanced-delivery')
    page.locator('#toastRegion').get_by_text('设置已保存').wait_for(state='hidden')
    panel.locator('.ad-copy summary').click()
    targets = panel.locator('.ad-targets')
    assert targets.locator('label').count() == 5
    assert '自动出现的新商品' in targets.inner_text()
    for width, height in [(2550, 1346), (1700, 897), (1366, 768), (768, 960), (390, 844), (320, 640)]:
        page.set_viewport_size({'width': width, 'height': height})
        page.wait_for_timeout(120)
        geometry = panel.evaluate('''el => {
          const checks = [...el.querySelectorAll('input[type=checkbox]')];
          const items = [...el.querySelectorAll('.ad-targets .ad-check')];
          const fitting = [...el.querySelectorAll('.ad-targets, .ad-check, .ad-rule, .ad-line')];
          return {
            count: checks.length,
            sizes: checks.map(c => [c.offsetWidth, c.offsetHeight]),
            narrow: items.some(c => c.querySelector('span').clientWidth < c.clientWidth * .6),
            wrapped: [...el.querySelectorAll('.ad-line .ad-check span,.ad-selectors .ad-check span')]
              .some(s => s.getBoundingClientRect().height > 28),
            overflow: fitting.some(c => c.scrollWidth > c.clientWidth + 1) || document.documentElement.scrollWidth > innerWidth + 1
          };
        }''')
        assert geometry['count'] == 7 and all(s == [16, 16] for s in geometry['sizes']), (width, geometry)
        assert not any(geometry[k] for k in ('narrow', 'wrapped', 'overflow')), (width, geometry)
        if os.getenv('SAAS_DELIVERY_PREVIEWS') and width in (1700, 390):
            panel.screenshot(path=str(Path(os.environ['SAAS_DELIVERY_PREVIEWS']) / f'delivery-{width}.png'))
    page.set_viewport_size({'width': 1440, 'height': 900})
    copy = panel.locator('.ad-copy button')
    assert copy.is_disabled()
    targets.locator('label').first.click()
    assert copy.is_enabled() and '1 个商品' in copy.inner_text()
    targets.locator('label').first.click()
    assert copy.is_disabled()
    panel.locator('select[aria-label="匹配方式"]').select_option('sku_id')
    panel.locator('input[list]').fill('30001')
    panel.locator('select[aria-label="交付方式"]').select_option('api')
    assert panel.locator('input[type=url]').is_visible()
    panel.get_by_text('添加规格', exact=True).click()
    assert panel.locator('.ad-rule').count() == 2
    panel.get_by_text('移除', exact=True).last.click()
    assert panel.locator('.ad-rule').count() == 1


def check_live_chat(page, view, uid, storage):
    """A buyer speaks before the catalog arrives. No page reload or second push."""
    from context_manager import ChatContextManager
    context = ChatContextManager(db_path=str(storage.account_dir(uid, 'default') / 'chat_history.db'))
    snapshot = json.loads(storage.read_text(uid, 'default', 'shop_snapshot.json'))
    assert context.add_message_by_chat('8001', '9001', '101', 'user', '原有会话', source_id='live-1')
    view('chat')
    page.locator('#chatMessages').get_by_text('原有会话', exact=True).wait_for()
    reply = page.locator('#manualReplyInput')
    reply.fill('还在编辑的回复')
    time_origin = page.evaluate('performance.timeOrigin')
    with page.expect_response(lambda r: '/api/bot/conversations?' in r.url and r.ok) as pending:
        context.set_customer_conversation_scope('8002', '303', snapshot['account_ref'], 'unknown')
        assert context.add_message_by_chat('8002', '9002', '303', 'user', '新商品的首条咨询', source_id='live-2')
    assert '8002' not in {row['chat_id'] for row in pending.value.json()['conversations']}
    snapshot['products'].append({'id':'303', 'title':'自动出现的新商品', 'price':'9.00', 'status':'在售', 'source':'cookie'})
    with page.expect_response(lambda r: '/api/bot/live?' in r.url and r.ok) as changed:
        storage.write_text(uid, 'default', 'shop_snapshot.json', json.dumps(snapshot))
    assert {'catalog','inbox'} <= set(changed.value.json()['changed'])
    new_chat = page.locator('#conversationItems [data-chat-id="8002"]')
    new_chat.wait_for()
    assert '原有会话' in page.locator('#chatMessages').inner_text()
    assert reply.input_value() == '还在编辑的回复'
    reply.fill('')
    new_chat.click()
    page.locator('#chatMessages').get_by_text('新商品的首条咨询', exact=True).wait_for()
    page.locator('#chatPinnedProductTitle').filter(has_text='自动出现的新商品').wait_for()
    assert page.evaluate('performance.timeOrigin') == time_origin
    view('home')


def check_chat(page, view):
    # Fixed local conversations exercise the same shell and controls as the live inbox.
    chats = [{'chat_id': str(i), 'buyer_label': '买家 · ' + name, 'item_id': '101', 'preview': last,
              'time': '2026-12-19 11:11:00', 'needs_human': i == 2, 'unread_count': int(i == 3)}
             for i, (name, last) in enumerate([('样例甲号', '收到，谢谢！'), ('样例乙号', '请问测试套装包含几件'),
                                               ('模拟长昵称丙号', '星球模型有几种？'), ('丁号', '我想试试演示套装')])]
    messages = [{'role':role, 'content':text, 'time':f'2026-12-19 11:{minute:02}:00'} for role,text,minute in [
        ('user','你好，能介绍一下演示店铺？',1), ('assistant','这是虚构模型小店，这里展示不同的星球纸模型。',2),
        ('user','这套星球模型有多少种颜色？',8), ('assistant','演示套装含有红黄蓝三种不同的配色。仅用于测试，可在样例页面查看配色。',9),
        ('user','收到，谢谢！',11)]]
    def mock(route):
        path = urlsplit(route.request.url)
        if path.path.endswith('/conversations'):
            route.fulfill(json={'conversations':chats,'needs_human_total':1})
        elif path.path.endswith('/buyer-note'):
            route.fulfill(json={'note':'','tags':[],'item_id':'101','revision':0})
        elif path.path.endswith('/messages'):
            data = [{**messages[0], 'matched':True}] if 'search=' in path.query else messages
            route.fulfill(json={'messages':data,'match_count':len(data)})
        else:
            route.fallback()
    page.route('**/api/bot/**', mock)
    view('chat')
    # The previous live conversation stays visible until the new reads finish.
    page.locator('#chatBuyerName').filter(has_text=chats[0]['buyer_label'].split(' · ')[1]).wait_for()
    page.locator('#chatMessages .message-row').nth(len(messages) - 1).wait_for()
    assert page.locator('#chatBuyerName').inner_text() == '样例甲号'
    assert page.get_by_role('button', name='整理知识').is_visible()
    assert page.locator('#chatMessageSearch').is_hidden()
    assert page.locator('#chatMessages .message-stamp').count() == 2
    page.locator('#chatSearchToggle').click()
    page.locator('#chatMessageSearch').fill('店铺')
    page.locator('.message-bubble.is-matched').wait_for()
    page.locator('#chatMessageSearch').press('Escape')
    page.locator('#chatMessages .message-row').nth(4).wait_for()
    for width, height in [(1440,900),(1024,768),(390,844),(320,690)]:
        page.set_viewport_size({'width':width,'height':height})
        if width <= 768:
            page.locator('.sidebar').evaluate('async node => { await Promise.all(node.getAnimations().map(a => a.finished)); }')
            bounds = page.locator('.sidebar').bounding_box()
            assert bounds is None or bounds['x'] + bounds['width'] <= 1, bounds
            if page.locator('#chatBack').is_visible():
                page.locator('#chatBack').click()
            page.locator('#conversationItems [data-chat-id="0"]').click()
            assert page.locator('#conversationItems').is_hidden()
            assert page.locator('#chatBack').is_visible()
        panel = page.locator('.chat-layout')
        assert page.locator('#chatMessages').is_visible()
        assert panel.evaluate('''node => [...node.querySelectorAll('.chat-head, .chat-window, .chat-messages, .reply-form, .message-bubble')]
            .every(n => n.scrollWidth <= n.clientWidth+1) && node.scrollWidth<=node.clientWidth+1'''), width
        assert not page.locator('#chatMessages .message-text').filter(has_text='undefined').count()
        if os.getenv('SAAS_DELIVERY_PREVIEWS'):
            page.screenshot(path=str(Path(os.environ['SAAS_DELIVERY_PREVIEWS']) / f'chat-{width}.png'), animations='disabled')
        if width <= 768:
            page.locator('#chatBack').click()
            assert page.locator('#conversationSearch').is_visible()
    page.set_viewport_size({'width':1440,'height':900})
    view('home')
    return mock


def test_ui(base, auth):
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={'width': 1440, 'height': 900}, service_workers='block')
        page.set_default_timeout(6500)
        errors = []
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        page.on('response', lambda resp: errors.append((urlsplit(resp.url).path, resp.status)) if resp.status >= 400 else None)
        page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base + '/') else route.abort())
        for path in ('register', 'login'):
            res = page.request.post(base + '/xianyu-saas/api/auth/' + path, data=auth,
                                    headers={'X-SaaS-Browser-Intent': 'browser-write', 'Origin': base})
            assert res.ok, res.status
        uid, storage = seed()
        page.goto(base + '/xianyu-saas/', wait_until='domcontentloaded')
        page.locator('#workspace:not([hidden])').wait_for()
        # This is a new temporary owner. The first-run notice can arrive
        # after the dashboard data, so wait for it rather than sampling once.
        page.locator('#releaseNoticeDialog[open] #acknowledgeReleaseNotice').click()
        page.locator('#releaseNoticeDialog[open]').wait_for(state='hidden')
        def view(name):
            page.locator(f'[data-view="{name}"]').first.evaluate('el=>el.click()')
            page.locator(f'[data-panel="{name}"]:visible').wait_for()
            page.wait_for_timeout(150)

        assert not page.locator('[data-view="business"], [data-view="advanced-delivery"], [data-panel="business"]').count()
        business = page.locator('#homeBusiness')
        business.get_by_text('¥0.10', exact=True).first.wait_for()
        for period in [1, 30, 7]:
            with page.expect_response(lambda r: r.url.endswith(f'/trades/analytics?days={period}')):
                page.locator(f'#analyticsPeriod [data-period="{period}"]').click()
            business.get_by_text('成交额', exact=True).wait_for()
            assert business.locator('dd').first.inner_text() == '¥0.10'
        business.locator('summary').first.click()
        assert '=1+2' in business.inner_text()
        assert page.locator('.overview-trend-card').is_hidden()
        check_live_chat(page, view, uid, storage)
        chat_mock = check_chat(page, view)
        for width in (1700, 1366, 768, 390, 320):
            page.set_viewport_size({'width': width, 'height': 844})
            expected = None
            for name in ('chat', 'ai-config', 'auto-reply', 'common-service'):
                view(name)
                bar = page.locator(f'[data-panel="{name}"] .service-tabs')
                assert bar.locator('button.is-active').get_attribute('data-view') == name
                bounds = bar.evaluate('''bar => [bar, ...bar.children].map(node => {
                  const {x, y, width, height} = node.getBoundingClientRect();
                  return [x, y + window.scrollY, width, height];
                })''')
                if expected is None:
                    expected = bounds
                assert len(bounds) == 5 and bounds == expected, (width, name, bounds, expected)
                assert bar.evaluate('bar => bar.scrollWidth <= bar.clientWidth + 1')
        page.unroute('**/api/bot/**', chat_mock)
        page.set_viewport_size({'width':1440,'height':900})
        view('ops')
        page.locator('.ops-examples button').first.wait_for()
        page.locator('.ops-examples button').first.click()
        assert '近 7 天' in page.locator('#opsPromptInput').input_value()
        page.locator('.ops-chip-mini').filter(has_text='检查通知').click()
        assert '企业微信' in page.locator('#opsPromptInput').input_value()
        page.locator('#opsPromptInput').fill('')
        view('orders')
        view('trades')
        page.get_by_text('70000000000000001', exact=True).first.wait_for()
        assert page.locator('#tradeRoot tbody tr').count() == 2
        assert not page.locator('#tradeRoot img').count()
        page.locator('#tradeRoot [data-trade="detail-0"]').click()
        page.locator('#tradeRoot dialog[open]').wait_for()
        page.keyboard.press('Escape')
        with page.expect_download() as event:
            page.locator('#tradeRoot [data-trade="export"]').click()
        csv = event.value.path().read_text(encoding='utf-8-sig')
        assert '70000000000000001' in csv and "'=1+2" in csv
        view('ratings')
        page.locator('#ratingRoot [data-filter="eligible"]').click()
        page.locator('#ratingRoot [data-trade="rate-0"]').click()
        page.locator('#ratingRoot dialog[open] textarea').wait_for()
        page.keyboard.press('Escape')
        assert page.locator('#ratingRoot [data-trade="settings"]').inner_text() == '自动评价'
        page.locator('#ratingRoot [data-trade="settings"]').click()
        assert page.locator('#ratingRoot dialog h2').inner_text() == '自动评价'
        page.locator('#ratingRoot dialog textarea').fill('仅用于离线验证')
        page.locator('#ratingRoot dialog button[type=submit]').click()
        page.locator('#ratingRoot dialog[open]').wait_for(state='hidden')
        view('refunds')
        page.locator('#refundRoot tbody tr').wait_for()
        view('notifications')
        page.locator('#notificationsRoot .sn-channel').first.wait_for()
        assert page.locator('#notificationsRoot .sn-channel').count() == 3
        assert page.locator('#notificationsRoot').get_by_text('邮件通知', exact=True).is_visible()
        assert page.locator('#notificationsRoot').get_by_text('买家付款', exact=True).is_visible()
        assert page.locator('#notificationsRoot').get_by_label('买家新消息', exact=True).is_visible()
        assert page.locator('#notificationsRoot').get_by_text('自动发货成功', exact=True).is_visible()
        view('goods')
        page.locator('[data-advanced-item="101"]:visible').first.click()
        page.locator('#deliveryRuleDialog[open] select').first.wait_for()
        assert not page.locator('#deliveryRuleDialog [aria-label="发货商品"]').count()
        check_delivery_layout(page)
        page.keyboard.press('Escape')
        page.locator('#deliveryRuleDialog').wait_for(state='hidden')
        view('product-actions')
        page.locator('#productActionsRoot [data-offline]').wait_for()
        check_relist(page)
        view('settings')
        page.locator('#modelProfilesRoot .mp-usage').wait_for()
        page.locator('[data-settings-tab="resources"]').click()
        page.locator('#storageRoot [data-size="database"]').wait_for()
        assert page.locator('#storageRoot [data-clean]').is_hidden()
        if os.getenv('SAAS_DELIVERY_PREVIEWS'):
            page.locator('#storageRoot').screenshot(path=str(Path(os.environ['SAAS_DELIVERY_PREVIEWS']) / 'storage.png'))
        page.locator('#toastRegion').get_by_text('已重新上架', exact=False).wait_for(state='hidden')
        for width in (1366,390):
            page.set_viewport_size({'width':width,'height':844})
            tab_bounds = []
            for name in ('orders','trades','ratings','refunds','home','notifications','product-actions','ops'):
                view(name)
                if name in ('orders', 'trades', 'ratings', 'refunds'):
                    bar = page.locator(f'[data-panel="{name}"] .business-tabs')
                    assert bar.locator('button').count() == 4
                    tab_bounds.append(bar.bounding_box())
                if os.getenv('SAAS_DELIVERY_PREVIEWS') and name in ('home','notifications','ratings','orders','product-actions','ops'):
                    page.screenshot(path=str(Path(os.environ['SAAS_DELIVERY_PREVIEWS']) / f'{name}-{width}.png'), animations='disabled')
                overflow = page.evaluate('document.documentElement.scrollWidth - window.innerWidth')
                assert overflow <= 1,(name,width,overflow)
            for axis in ('x', 'y', 'width', 'height'):
                assert max(b[axis] for b in tab_bounds) - min(b[axis] for b in tab_bounds) <= 1, (axis, tab_bounds)
        assert not errors, errors[:15]
        browser.close()
        print('Offline workbench passed: real API, CSV, ratings, refunds, business, notifications, relist, advanced delivery, models, storage, desktop and mobile')


def seed():
    import app
    import trade_api
    import trade_sync
    from account_storage import AccountStorage
    from shop_sync import account_ref
    uid = app.db.con.execute('SELECT id FROM users').fetchone()[0]
    storage = AccountStorage()
    ref = account_ref({'unb':'123123123'})
    app.db.update_shop_account(uid,account_ref=ref,status='ready',last_error_code='')
    storage.write_text(uid,'default','cookies.txt','unb=123123123; _m_h5_tk=fixture_test')
    storage.write_text(uid,'default','shop_snapshot.json',json.dumps({'version':1,'account_ref':ref,
        'nickname':'虚构店铺','synced_at':'2026-01-01T15:00:00+08:00','products':[
            {'id':'101','title':'虚构星球纸模型测试套装','price':'8.50','status':'在售','source':'cookie'},
            *[{'id':str(8000000000001+i),'title':title,'price':'8.50','status':'在售','source':'cookie'}
              for i,title in enumerate(['虚构星球纸模型测试套装', '模拟星图工坊AI配色练习虚构图集测试专用',
                                        '虚构云朵观测站纸模型演示套装', '演示店铺超长标题 · '+'DemoName'*6])]]}))
    app.fulfillment_config.write_products(uid, 'default', {'version': 1, 'types': [
        {'id':'fixed','name':'虚构星球纸模型测试套装','delivery':'material','payload':'离线测试','item_ids':['101']}],
        'advanced_delivery': {'101': {'match':'all','enabled':True,'rules':[
            {'sku':'','delivery':'template','template_id':'fixed'}]}}}, edit_advanced=True)
    now=time.time()
    rows = [{'order_id':'70000000000000001','title':'=1+2','amount':'0.10','quantity':1,'item_id':'101','buyer_id':'9901',
             'state':'completed','created_at':now-90,'completed_at':now-1,'seller_rating':'eligible','refund':'none'},
            {'order_id':'22','title':'<img src=x>','item_id':'101','state':'shipped','created_at':now-150,'refund':'active'}]
    with trade_api._database(uid,'default',write=True) as db:
        for r in rows:
            trade_sync.save_fact(db,'orders',r,now)
        trade_sync.save_fact(db,'ratings',rows[0],now)
        trade_sync.save_fact(db,'refunds',rows[1],now)
        db.execute("UPDATE streams SET status='ok',last_success=?", (now,))
    return uid, storage


def main():
    with tempfile.TemporaryDirectory(prefix='shop-modules-') as d, socket.socket() as sock:
        os.environ.update(SAAS_DB=str(Path(d)/'saas.db'),SAAS_TENANTS_DIR=str(Path(d)/'tenants'),
                          SAAS_COOKIE_SECURE='0',SAAS_TESTING='1',SAAS_BOOTSTRAP_ENABLED='0',
                          SAAS_BOT_ROOT=str(Path(d)/'offline'), SAAS_CURRENT_ROOT=str(ROOT))
        import app
        sock.bind(('127.0.0.1',0))
        server=uvicorn.Server(uvicorn.Config(app.app,log_level='error',lifespan='off'))
        thread=threading.Thread(target=server.run,kwargs={'sockets':[sock]},daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            assert server.started
            test_ui('http://127.0.0.1:'+str(sock.getsockname()[1]),{'username':'testowner','password':'temporary-password-42'})
        finally:
            server.should_exit=True
            # Allow the last long poll to finish before closing its SQLite
            # connection and Python's thread pool, including on Windows.
            thread.join(app.shop_changes.WAIT_SECONDS + 5)
            assert not thread.is_alive(), 'test server did not finish shutdown'
            app.db.con.close()
            app._api_process_lock.close()


if __name__ == '__main__':
    main()
