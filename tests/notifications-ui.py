"""QQ and WeCom settings using simulated events and an offline browser."""
from pathlib import Path
from playwright.sync_api import expect, sync_playwright

ASSETS = Path(__file__).resolve().parents[1] / 'frontend' / 'assets'


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(offline=True, viewport={'width': 390, 'height': 860})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('dialog', lambda dialog: dialog.accept())
        page.set_default_timeout(6000)
        page.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html',
                                                       body='<main id="root"></main>'))
        page.goto('https://shop.example.test/xianyu-saas/')
        for name in ('app.css', 'notifications.css'):
            page.add_style_tag(path=ASSETS / name)
        page.add_script_tag(path=ASSETS / 'notifications.js')
        page.evaluate('''() => {
          window.toasts = []; window.requests = []; window.posts = []; window.current = true;
          const channels = {qq:{enabled:false,configured:false}, wecom:{enabled:false,configured:false}};
          const settings = {revision:0,enabled:false,cooldown_minutes:5,threshold:5,events:{},channels};
          const old = {message:'<img src=x>历史', created_at:1700000000, results:{webhook:'failed'}};
          const env = {valid: () => current, toast: (...args) => toasts.push(args),
            api: async (path, opts) => {
              requests.push(path);
              if (path.endsWith('/events')) return {items:[old]};
              if (path.endsWith('/qq/bind')) return {binding_id:'test', code:'ABCDEF23',
                callback_path:'/xianyu-saas/api/bot/notifications/qq/callback/test', expires_at:Date.now()/1000+600};
              if (path.endsWith('/qq/bind/test')) return {status:'ready',openid:'QQ_test_receiver'};
              if (opts.method === 'POST') {
                const body = JSON.parse(opts.body); posts.push(body);
                if (path.endsWith('/test')) return {ok:false,reason:'permission'};
                return {...body, revision:1, channels:{qq:{enabled:true,configured:true},wecom:{enabled:true,configured:true}}};
              }
              return settings;
            }};
          window.cleanup = ShopNotifications.mount(document.querySelector('#root'), env);
        }''')
        assert page.locator('.sn-channel').count() == 2
        assert page.locator('img').count() == 0
        assert not any(k in page.locator('body').inner_text() for k in ['桌面通知', '钉钉', '飞书', 'Telegram', 'Bark', '邮件'])
        page.get_by_label('开启本店通知').check()
        page.get_by_label('新订单', exact=True).check()
        page.get_by_label('QQ 机器人', exact=True).check()
        page.get_by_role('button', name='保存设置').click()
        assert page.evaluate('!posts.length && toasts.length === 1')
        page.get_by_label('AppID', exact=True).fill('123456')
        page.get_by_label('AppSecret', exact=True).fill('hidden-credential')
        page.get_by_label('接收类型').select_option('user')
        page.get_by_role('button', name='获取 OpenID').click()
        expect(page.get_by_label('QQ 开放平台事件回调地址')).to_have_value(
            'https://shop.example.test/xianyu-saas/api/bot/notifications/qq/callback/test')
        expect(page.get_by_text('绑定 ABCDEF23', exact=False)).to_be_visible()
        expect(page.get_by_label('接收对象 OpenID')).to_have_value('QQ_test_receiver')
        page.get_by_label('企业微信', exact=True).check()
        page.get_by_label('群机器人 Webhook 地址').fill('https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-only')
        for width in (320, 390, 1440):
            page.set_viewport_size({'width': width, 'height': 900})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.get_by_role('button', name='保存设置').click()
        assert page.evaluate('''posts.length===1 && posts[0].enabled && posts[0].events.new_order &&
          !posts[0].browser && posts[0].channels.qq.config.openid==='QQ_test_receiver' &&
          posts[0].channels.qq.config.target_type==='user' && posts[0].channels.wecom.config.url.endsWith('test-only') &&
          ![...document.querySelectorAll('input')].some(i => i.value.includes('hidden-credential'))''')
        page.get_by_role('button', name='测试发送').first.click()
        assert page.evaluate("posts[1].channel==='qq' && toasts.at(-1)[0].includes('权限') && toasts.at(-1)[1]==='error'")
        page.get_by_role('button', name='修改').first.click()
        page.get_by_label('删除已保存的配置').first.check()
        page.get_by_role('button', name='保存设置').click()
        assert page.evaluate('posts.at(-1).channels.qq.clear && !posts.at(-1).channels.qq.enabled')
        page.evaluate('current=false;cleanup()')
        assert not page.locator('#root > *').count()
        assert not errors, errors
        browser.close()
    print('Notification UI: two channels, binding, credential clearing, test failure and mobile layout passed')


if __name__ == '__main__':
    main()
