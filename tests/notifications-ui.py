"""Offline, headless regression for shop notifications. No provider traffic or screenshots."""
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ASSETS = Path(__file__).resolve().parents[1] / 'frontend' / 'assets'
URL = 'https://shop.example.test/xianyu-saas/'
REASONS = {
    'smtp_auth': '认证失败', 'smtp_target': '公网域名', 'smtp_tls': '加密连接',
    'smtp_unavailable': '无法连接', 'smtp_rejected': '拒绝', 'smtp_partial': '部分收件',
    'smtp_unknown': '结果未知',
}

MOCK = r'''codes => {
  window.posts = []; window.toasts = []; window.confirms = []; window.accept = true;
  window.testReason = 'permission'; window.current = 0;
  // Generate the synthetic credential inside the page. Never return or record it.
  const token = crypto.randomUUID() + `!$%&'"+/:;=@[]\\#`;
  window.fillToken = input => {
    input.value = token;
    input.dispatchEvent(new Event('input', {bubbles:true}));
  };
  window.clean = () => !document.body.textContent.includes(token) &&
    !document.body.textContent.includes('UNSAFE_DETAILS') &&
    ![...document.querySelectorAll('input[type=password]')].some(i => i.value);
  window.leaked = false;
  function safe(text) {
    if (text.includes(token) || text.includes('UNSAFE_DETAILS')) { leaked = true; return ''; }
    return text;
  }
  window.confirm = text => { confirms.push(safe(text)); return accept; };
  window.start = legacy => {
    const shop = ++current;
    const off = {enabled:false, configured:false};
    const channels = {qq:off, wecom:off, email:{enabled:true,configured:true}};
    const events = {new_order:false, refund:false, delivery_failure:true, stock_zero:false,
      stock_low:false, needs_human:false, offline:false, auth:false, ai:false};
    let settings = {revision:0,enabled:false,cooldown_minutes:5,threshold:5,events,channels};
    if (!legacy) {
      channels.smtp = off; settings.mail_details = false; settings.mail_buyer_details = false;
      Object.assign(events, {buyer_message:false,order_paid:false,delivery_success:false});
    }
    const old = {message:'<img src=x>历史', created_at:1700000000, results:{email:'sent',webhook:'failed'}};
    const items = legacy ? [old] : [old, {...old, message:'测试',results:{smtp:'sent',wecom:'pending'}},
      ...[...codes,'UNSAFE_DETAILS'].map(reason => ({...old, message:'发货提醒',results:{smtp:'failed'},reasons:{smtp:reason}}))];
    const env = {valid: () => current === shop, toast: (text,tone) => toasts.push([safe(text),tone]),
      api: async (path, opts) => {
        if (path.endsWith('/events')) return {items};
        if (path.endsWith('/qq/bind')) return {binding_id:'test',code:'ABCDEF23',
          callback_path:'/xianyu-saas/api/bot/notifications/qq/callback/test',expires_at:Date.now()/1000+600};
        if (path.endsWith('/qq/bind/test')) return {status:'ready',openid:'QQ_test_receiver'};
        if (opts.method !== 'POST') return settings;
        const body = JSON.parse(opts.body);
        const config = body.channels?.smtp?.config;
        if (config) config.password = config.password === token;
        if (body.channels?.qq?.config) delete body.channels.qq.config.app_secret;
        if (JSON.stringify(body).includes(token)) { leaked = true; return; }
        posts.push(body);
        if (path.endsWith('/test')) {
          if (window.delayTest) {
            window.oldSignal = opts.signal;
            return new Promise(resolve => { window.finishTest = () => resolve({ok:true}); });
          }
          return testReason ? {ok:false,reason:testReason} : {ok:true};
        }
        if (window.failSave) throw {status:400,message:'UNSAFE_DETAILS'};
        const status = {};
        for (const [key, change] of Object.entries(body.channels)) {
          status[key] = {enabled:change.enabled, configured:!change.clear && (!!change.config || settings.channels[key].configured)};
        }
        settings = {...body,revision:settings.revision+1,channels:status};
        return settings;
      }};
    window.cleanup = ShopNotifications.mount(document.querySelector('#root'), env);
  };
  start(false);
}'''


def check_layout(page):
    for width in (320, 390, 1440):
        page.set_viewport_size({'width': width, 'height': 900})
        assert page.evaluate('''document.documentElement.scrollWidth <= innerWidth &&
          [...document.querySelectorAll('.sn-form,.sn-channel,.sn-row,.sn-fields,.sn-events,.sn-list')]
          .every(el => el.scrollWidth <= el.clientWidth)'''), width


def configure(page):
    save = page.get_by_role('button', name='保存设置')
    assert page.locator('.sn-channel').count() == 3
    assert page.locator('.sn-events input').count() == 12
    assert not page.get_by_label('买家新消息', exact=True).is_checked()
    assert '不发送聊天正文' in page.locator('.sn-form').inner_text()
    assert not page.locator('img, .sn-record:first-child .badge').count()
    text = page.locator('body').inner_text()
    assert not any(k in text for k in ['桌面通知', '钉钉', '飞书', 'Telegram', 'Bark', 'UNSAFE_DETAILS'])
    assert '不受同类提醒间隔限制' in text and '不含卡密或买家隐私' in text
    assert not page.get_by_label('邮件包含订单详情').is_checked()
    details = page.get_by_label('邮件显示买家 ID 和消息内容', exact=True)
    assert not details.is_checked() and details.is_disabled()
    page.get_by_label('开启本店通知').check()
    page.get_by_label('买家新消息', exact=True).check()
    page.get_by_label('新订单', exact=True).check()
    page.get_by_label('买家付款', exact=True).check()
    page.get_by_label('QQ 机器人', exact=True).check()
    save.click()
    assert page.evaluate('!posts.length && toasts.length === 1')
    page.get_by_label('AppID', exact=True).fill('123456')
    page.get_by_label('AppSecret', exact=True).fill('test-only')
    page.get_by_label('接收类型').select_option('user')
    page.get_by_role('button', name='获取 OpenID').click()
    expect(page.get_by_label('QQ 开放平台事件回调地址')).to_have_value(
        'https://shop.example.test/xianyu-saas/api/bot/notifications/qq/callback/test')
    expect(page.get_by_text('绑定 ABCDEF23', exact=False)).to_be_visible()
    expect(page.get_by_label('接收对象 OpenID')).to_have_value('QQ_test_receiver')
    page.get_by_label('企业微信', exact=True).check()
    page.get_by_label('群机器人 Webhook 地址').fill('https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-only')
    page.get_by_label('邮件通知', exact=True).check()
    sender = page.get_by_label('发送邮箱', exact=True)
    recipients = page.get_by_label('收件邮箱', exact=True)
    password = page.get_by_label('授权码 / 应用密码')
    assert password.get_attribute('type') == 'password' and password.get_attribute('autocomplete') == 'new-password'
    sender.fill('bad-address')
    save.click()
    expect(sender).to_be_focused()
    for domain in ('qq.com', '163.com', '126.com', 'GMAIL.COM'):
        sender.fill('seller@' + domain)
        assert page.get_by_label('SMTP 服务器', exact=True).input_value() == 'smtp.' + domain.lower()
        assert page.locator('.sn-channel').last.locator('.field-group:visible').count() == 3
    save.click()
    expect(password).to_be_focused()
    password.evaluate('input => fillToken(input)')
    for invalid in ('', 'a@b.com，bad', 'a@b.com;A@b.com', ','.join(f'{n}@b.com' for n in range(6))):
        recipients.fill(invalid)
        save.click()
        expect(recipients).to_be_focused()
        assert page.evaluate('!posts.length && toasts.at(-1)[1] === "warning"')
    recipients.fill('a@b.com， b@b.com; c@b.com、d@b.com, e+1@b.com')
    expect(details).to_be_enabled()
    details.check()
    check_layout(page)
    page.evaluate('accept=false')
    save.click()
    assert page.evaluate("!posts.length && confirms.at(-1).includes('全部收件邮箱')")
    page.evaluate('accept=true')
    save.click()
    expect(page.get_by_label('邮件显示买家 ID 和消息内容', exact=True)).to_be_checked()
    assert page.evaluate('''posts.length===1 && posts[0].enabled && posts[0].events.new_order &&
      posts[0].events.buyer_message && posts[0].mail_buyer_details && !posts[0].events.needs_human &&
      posts[0].events.order_paid && !posts[0].events.delivery_success && posts[0].events.delivery_failure &&
      !posts[0].browser && posts[0].mail_details === false && !('email' in posts[0].channels) &&
      posts[0].channels.qq.config.openid==='QQ_test_receiver' && posts[0].channels.qq.config.target_type==='user' &&
      posts[0].channels.wecom.config.url.endsWith('test-only') && posts[0].channels.smtp.enabled && clean()''')
    assert page.evaluate('''() => {
      const c = posts[0].channels.smtp.config;
      return Object.keys(c).length === 5 && c.sender==='seller@GMAIL.COM' && c.password &&
        c.recipients==='a@b.com,b@b.com,c@b.com,d@b.com,e+1@b.com' && c.host==='smtp.gmail.com' && c.port==='465';
    }''')


def check_receipts(page):
    history = page.locator('.sn-list').inner_text()
    assert '邮件服务已接受' in history and '企业微信 · 发送中' in history
    page.get_by_role('button', name='测试发送').first.click()
    assert page.evaluate("posts[1].channel==='qq' && toasts.at(-1)[0].includes('权限') && toasts.at(-1)[1]==='error'")
    send = page.locator('.sn-channel').last.get_by_role('button', name='测试发送')
    page.evaluate('accept=false')
    send.click()
    assert page.evaluate("posts.length===2 && confirms.at(-1).includes('所有收件邮箱')")
    page.evaluate('accept=true')
    for code, phrase in REASONS.items():
        assert phrase in history and code not in history
        page.evaluate('code => {testReason=code}', code)
        send.click()
        assert page.evaluate('phrase => toasts.at(-1)[1]==="error" && toasts.at(-1)[0].includes(phrase)', phrase)
    page.evaluate("testReason='UNSAFE_DETAILS'")
    send.click()
    page.evaluate('testReason=null')
    send.click()
    assert page.evaluate('''!leaked && toasts.at(-1)[1]==='success' && toasts.at(-1)[0].includes('不代表已送达') &&
      posts.slice(2).every(p => p.channel==='smtp' && p.revision===1 && Object.keys(p).length===2)''')
    expect(page.get_by_label('买家新消息', exact=True)).to_be_checked()
    page.get_by_label('买家新消息', exact=True).uncheck()
    expect(page.get_by_label('邮件显示买家 ID 和消息内容')).to_be_disabled()
    page.get_by_label('邮件包含订单详情').check()
    page.get_by_label('自动发货成功', exact=True).check()
    page.get_by_label('买家付款', exact=True).uncheck()
    page.get_by_label('新订单', exact=True).uncheck()
    count = page.evaluate('posts.length')
    send.click()
    assert page.evaluate('posts.length') == count and page.evaluate("toasts.at(-1)[0].includes('先保存')")
    page.get_by_role('button', name='保存设置').click()
    assert page.evaluate('''posts.at(-1).mail_details === true && posts.at(-1).mail_buyer_details === false && !posts.at(-1).events.new_order &&
      !posts.at(-1).events.buyer_message && !posts.at(-1).events.order_paid && posts.at(-1).events.delivery_success && posts.at(-1).cooldown_minutes===5 &&
      Object.values(posts.at(-1).channels).every(c => c.enabled && !c.config && !c.clear)''')
    expect(page.get_by_label('邮件包含订单详情')).to_be_checked()


def check_replacement(page):
    save = page.get_by_role('button', name='保存设置')
    mail = page.locator('.sn-channel').last
    mail.get_by_role('button', name='修改').click()
    assert page.evaluate('clean()') and not page.get_by_label('发送邮箱', exact=True).input_value()
    sender = page.get_by_label('发送邮箱', exact=True)
    host = page.get_by_label('SMTP 服务器', exact=True)
    port = page.get_by_role('combobox', name='端口')
    sender.fill('seller@qq.com')
    page.locator('.sn-server summary').click()
    host.fill('override.example.com')
    port.select_option('587')
    sender.fill('seller@company.com')
    expect(host).to_have_value('')
    expect(port).to_have_value('465')
    assert port.locator('option').all_text_contents() == ['465 · TLS', '587 · STARTTLS']
    page.get_by_label('授权码 / 应用密码').evaluate('input => fillToken(input)')
    page.get_by_label('收件邮箱', exact=True).fill('ops@company.com')
    count = page.evaluate('posts.length')
    for invalid in ('', '127.0.0.1', 'http://mail.example.com', 'mail.local', 'localhost', 'mail.example.com:25'):
        host.fill(invalid)
        save.click()
        expect(host).to_be_focused()
        assert page.evaluate('posts.length') == count
    host.fill('Mail.Company.com')
    port.select_option('587')
    check_layout(page)
    page.evaluate('accept=false')
    save.click()
    assert page.evaluate("posts.length===%d && confirms.at(-1).includes('订单详情')" % count)
    page.evaluate('accept=true; failSave=true')
    save.click()
    assert page.evaluate("!leaked && toasts.at(-1)[1]==='error'")
    page.evaluate('failSave=false')
    save.click()
    assert page.evaluate('''clean() && posts.at(-1).channels.smtp.config.host==='mail.company.com' &&
      posts.at(-1).channels.smtp.config.port==='587' && posts.at(-1).channels.smtp.config.password''')
    for channel in (mail, page.locator('.sn-channel').first):
        channel.get_by_role('button', name='修改').click()
        channel.get_by_label('删除已保存的配置').check()
    expect(page.get_by_label('邮件通知', exact=True)).not_to_be_checked()
    count = page.evaluate('posts.length')
    page.evaluate('accept=false')
    save.click()
    assert page.evaluate('posts.length') == count
    assert page.evaluate("['删除','邮件通知','QQ 机器人'].every(t => confirms.at(-1).includes(t))")
    page.evaluate('accept=true')
    save.click()
    assert page.evaluate('''['qq','smtp'].every(k => {
      const c = posts.at(-1).channels[k]; return c.clear && !c.enabled && !c.config;
    })''')


def check_switch(page):
    page.evaluate('delayTest=true')
    page.get_by_role('button', name='测试发送').click()
    page.evaluate('window.before=toasts.length; cleanup(); start(true); finishTest()')
    expect(page.locator('.sn-channel')).to_have_count(2)
    assert page.evaluate('oldSignal.aborted && toasts.length===before && clean()')
    assert not page.get_by_label('邮件通知', exact=True).count()
    page.get_by_role('button', name='保存设置').click()
    assert page.evaluate('''!('mail_buyer_details' in posts.at(-1)) && !('mail_details' in posts.at(-1)) && !('smtp' in posts.at(-1).channels) &&
      !('email' in posts.at(-1).channels) && !('order_paid' in posts.at(-1).events) &&
      !('buyer_message' in posts.at(-1).events) && !('delivery_success' in posts.at(-1).events) && posts.at(-1).events.delivery_failure && !leaked''')
    page.evaluate('cleanup()')
    assert not page.locator('#root > *').count()


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(offline=True, service_workers='block', viewport={'width': 390, 'height': 860})
        errors = []

        def intercept(route):
            if route.request.url == URL and route.request.is_navigation_request():
                route.fulfill(content_type='text/html', body='<!doctype html><main class="main-content" id="root"></main>')
            elif route.request.url.split('?')[0] == URL + 'assets/ui-sans-generated.woff2':
                route.fulfill(content_type='font/woff2', path=ASSETS / 'ui-sans-generated.woff2')
            else:
                errors.append('unexpected network request')
                route.abort()

        context.route('**/*', intercept)
        page = context.new_page()
        page.on('pageerror', lambda _: errors.append('page error'))
        page.on('console', lambda _: errors.append('unexpected console output'))
        page.set_default_timeout(6000)
        page.goto(URL)
        for name in ('app.css', 'notifications.css'):
            page.add_style_tag(path=ASSETS / name)
        page.add_script_tag(path=ASSETS / 'notifications.js')
        page.evaluate(MOCK, list(REASONS))
        configure(page)
        check_receipts(page)
        check_replacement(page)
        check_switch(page)
        assert not errors, errors
        browser.close()
    print('Notification UI passed: QQ, WeCom, SMTP, receipts, privacy, shop switching, legacy and mobile layouts')


if __name__ == '__main__':
    main()
