#!/usr/bin/env python3
"""Offline Chromium fixture for the isolated chat header extension."""

from pathlib import Path

from playwright.sync_api import sync_playwright


ASSETS = Path(__file__).resolve().parents[1] / 'frontend' / 'assets'


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=['--disable-background-networking'])
        page = browser.new_page(offline=True, viewport={'width': 360, 'height': 740})
        page.route('**/*', lambda route: route.abort())
        page.set_default_timeout(3500)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.set_content('<main class="chat-window"><header class="chat-head">买家</header><div id="root"></div></main>')
        for name in ['app.css', 'buyer-notes.css']:
            page.add_style_tag(path=ASSETS / name)
        page.add_script_tag(path=ASSETS / 'buyer-notes.js')
        page.evaluate('''() => {
          window.calls = [];
          window.drafts = [];
          window.toasts = [];
          window.current = true;
          window.shop = { chat_id: 'chat 7', item_id: '123456' };
          window.env = {
            valid: () => current,
            toast: (...args) => toasts.push(args),
            draftKnowledge: async (...args) => drafts.push(args),
            api: async (path, options = {}) => {
              const body = options.body && JSON.parse(options.body);
              calls.push({path, method: options.method || 'GET', body});
              if (path.endsWith('/buyer-note')) return {
                note: body?.note ?? '<b>旧备注</b>', tags: body?.tags ?? ['常客'],
                revision: body ? 3 : 2, item_id: '123456',
              };
              if (path.endsWith('/faq-messages')) return { item_id: '123456', messages: [
                {id: 7, role: 'user', content: '可离线使用吗？'},
                {id: 8, role: 'assistant', content: '可以。<img src=x>'},
              ]};
              if (path.endsWith('/faq-draft')) return new Promise(resolve => {
                window.finish = () => resolve({item_id: '123456', content: '待审核草稿', saved: false, review_required: true});
              });
              if (path.endsWith('/buyer-notes/map')) return {notes: {'chat 7': {note: '熟客', tags: ['VIP']}}};
              throw new Error('unexpected API request');
            },
          };
          window.cleanup = BuyerNotes.mount(document.querySelector('#root'), env, shop);
        }''')
        assert page.evaluate('typeof cleanup') == 'function'
        assert '<b>旧备注</b>' in page.locator('#root').inner_text()
        assert page.locator('#root b').count() == 0
        page.locator('.buyer-notes-summary').click()
        page.locator('dialog textarea').fill('改过的备注')
        page.locator('dialog input').fill('VIP， 待回复,常客')
        page.get_by_text('保存备注', exact=True).click()
        page.wait_for_selector('dialog', state='detached')
        assert page.evaluate('calls[1]') == {'path': '/api/bot/conversations/chat%207/buyer-note', 'method': 'PUT',
                                             'body': {'note': '改过的备注', 'tags': ['VIP', '待回复', '常客'], 'expected_revision': 2}}
        assert '改过的备注' in page.locator('#root').inner_text()
        assert page.evaluate('document.body.scrollWidth <= innerWidth')
        assert page.evaluate('''async () => {
          const notes = await BuyerNotes.loadMap(env, [shop]);
          return BuyerNotes.matches(notes, shop, 'vip') && BuyerNotes.matches(notes, shop, '熟客')
                 && !BuyerNotes.matches(notes, shop, '其他');
        }''')

        def start_draft():
            page.get_by_role('button', name='整理知识', exact=True).click()
            generate = page.get_by_text('生成草稿', exact=True)
            assert generate.is_disabled()
            assert page.locator('#root img').count() == 0
            page.locator('dialog input').first.check()
            page.locator('dialog input').last.check()
            generate.click()
            assert generate.is_disabled()
            assert page.evaluate('calls.at(-1)') == {'path': '/api/bot/conversations/chat%207/faq-draft', 'method': 'POST',
                                                   'body': {'item_id': '123456', 'message_ids': [7, 8]}}

        start_draft()
        page.evaluate('finish()')
        page.wait_for_selector('dialog', state='detached')
        assert page.evaluate('drafts') == [['123456', '待审核草稿']]
        start_draft()
        page.keyboard.press('Escape')
        page.wait_for_selector('dialog', state='detached')
        page.evaluate('finish()')
        start_draft()
        page.evaluate('current = false; cleanup(); finish()')
        assert page.locator('#root > *').count() == 0
        assert page.evaluate('drafts.length') == 1
        assert page.evaluate('calls.filter(c => c.method === "PUT").length') == 1
        assert page.evaluate('toasts') == [['买家备注已保存', 'success']]
        assert not errors, errors
        browser.close()
    print('Buyer notes offline UI contract passed')


if __name__ == '__main__':
    main()
