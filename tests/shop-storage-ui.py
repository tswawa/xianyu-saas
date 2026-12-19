"""Offline storage checks in the Settings template, with a fake shop-scoped API."""
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

FRONTEND = Path(__file__).resolve().parents[1] / 'frontend'
API = '/api/bot/storage'
PREVIEW = {
    'sizes': {'database': 1024, 'logs': 2048, 'archives': 4096, 'files': 0}, 'total_bytes': 7168,
    'archive_count': 2, 'protected_count': 1, 'cleanup_count': 1, 'cleanup_bytes': 2048,
    'limited': False, 'system_rotation': False, 'revision': 'a' * 64,
}
EMPTY = {
    'sizes': dict.fromkeys(PREVIEW['sizes'], 0), 'total_bytes': 0,
    'archive_count': 0, 'protected_count': 0, 'cleanup_count': 0, 'cleanup_bytes': 0,
    'limited': False, 'system_rotation': True, 'revision': 'b' * 64,
}


def local_files(route):
    # Load the real resources panel and fonts, without starting app.js or a server.
    path = urlsplit(route.request.url).path
    if path == '/xianyu-saas/':
        route.fulfill(path=FRONTEND / 'index.html')
    elif path in {f'/xianyu-saas/assets/{name}' for name in (
            'app.css', 'shop-storage.css', 'shop-storage.js', 'icons.svg', 'ui-sans-generated.woff2')}:
        route.fulfill(path=FRONTEND / 'assets' / Path(path).name)
    else:
        route.abort()


def check_layout(page, root):
    assert root.locator('h2').inner_text() == '本店存储空间'
    assert root.locator('[data-total]').inner_text() == '总占用 7.0 KiB'
    assert root.locator('[data-size]').all_inner_texts() == ['1.0 KiB', '2.0 KiB', '4.0 KiB', '0 B']
    assert '轮转' not in root.inner_text() and '占用构成' in root.inner_text()
    assert not root.locator('progress, meter, [role=progressbar]').count()
    for width, columns in [(1366, 4), (768, 2), (390, 2), (320, 2)]:
        page.set_viewport_size({'width': width, 'height': 844})
        layout = root.evaluate('''el => {
          const box = s => el.querySelector(s).getBoundingClientRect();
          const title = box('h2'), button = box('[data-refresh]'), total = box('[data-total]');
          const items = [...el.querySelectorAll('[data-size]')];
          const bar = box('.storage-bar');
          return {
            columns: new Set(items.map(n => n.offsetLeft)).size,
            rows: new Set(items.map(n => n.offsetTop)).size,
            rightAligned: Math.abs(el.getBoundingClientRect().right - button.right) < 1 &&
              button.left >= title.right + 8 && Math.abs(title.y + title.height/2 - button.y - button.height/2) < 2,
            separated: total.top >= title.bottom + 6 && bar.top > total.bottom && items.every(n => {
              const label = n.previousElementSibling.getBoundingClientRect();
              return label.top > bar.bottom && n.getBoundingClientRect().top >= label.bottom + 6 &&
                parseFloat(getComputedStyle(n.querySelector('small')).fontSize) < parseFloat(getComputedStyle(n).fontSize);
            }),
            shares: [...el.querySelectorAll('.storage-bar span')].map(n => n.getBoundingClientRect().width / bar.width),
            overflow: el.getBoundingClientRect().right > innerWidth ||
              [...el.querySelectorAll('div, dt, dd, h2, p')].some(n => n.scrollWidth > n.clientWidth + 1)
          };
        }''')
        assert (layout['columns'], layout['rows']) == (columns, 4 // columns), (width, layout)
        assert layout['rightAligned'] and layout['separated'] and not layout['overflow'], (width, layout)
        assert len(layout['shares']) == 4 and all(abs(share - size / 7) < .001
            for share, size in zip(layout['shares'], (1, 2, 4, 0))), (width, layout)


def check_cleanup(page, root):
    clean = root.locator('[data-clean]')
    refresh = root.locator('[data-refresh]')
    status = root.locator('[role=status]')

    def hidden_clean():
        assert clean.count() == 1 and clean.is_hidden() and clean.is_disabled()

    def reload(data):
        page.evaluate('data => { window.reply = data; }', data)
        refresh.click()

    assert clean.is_visible() and clean.is_enabled() and '受保护' in status.inner_text()
    clean.click()  # Cancel.
    assert '1 份' in page.evaluate('question') and '2.0 KiB' in page.evaluate('question')
    assert page.evaluate('calls') == [[API, {}]]

    # A stale revision needs both a new GET and a new confirmation.
    page.evaluate('''() => { accept = true; reply = {error: '可清理的归档已变化，请刷新后重新确认'}; }''')
    clean.click()
    assert '请刷新后重新确认' in status.inner_text() and not page.evaluate('toasts')
    hidden_clean()
    assert root.locator('.storage-bar').is_hidden() and refresh.is_enabled()
    reload({**PREVIEW, 'revision': 'c' * 64})
    protected = {**EMPTY, 'sizes': {**PREVIEW['sizes'], 'archives': 2048}, 'total_bytes': 5120,
                 'archive_count': 1, 'protected_count': 1}
    page.evaluate('data => { window.reply = data; }', protected)
    clean.click()
    assert page.evaluate('calls.slice(1)') == [
        [API + '/clean-logs', {'method': 'POST', 'body': '{"revision":"' + 'a' * 64 + '"}'}],
        [API, {}],
        [API + '/clean-logs', {'method': 'POST', 'body': '{"revision":"' + 'c' * 64 + '"}'}],
    ]
    assert page.evaluate('confirmations') == 3 and page.evaluate('toasts[0][1]') == 'success'
    assert '受保护' in status.inner_text() and '5.0 KiB' in root.locator('[data-total]').inner_text()
    hidden_clean()

    reload({**PREVIEW, 'limited': True})
    assert '部分统计' in root.inner_text() and '不能清理' in status.inner_text()
    hidden_clean()
    reload({**PREVIEW, 'revision': ''})
    hidden_clean()
    reload(EMPTY)
    assert root.locator('[data-total]').inner_text() == '总占用 0 B'
    assert root.locator('.storage-bar').is_hidden() and not status.inner_text()
    assert '清理' not in root.inner_text() and '轮转' not in root.inner_text()
    hidden_clean()

    # A late cleanup result from another shop must not render or trigger a toast.
    reload(PREVIEW)
    page.evaluate('''() => { env.api = () => new Promise(resolve => { window.finishOldShop = resolve; }); }''')
    clean.click()
    assert refresh.is_disabled()
    hidden_clean()
    page.evaluate('''() => {
      window.shopValid = false;
      dispose();
      storageRoot.textContent = 'new shop';
      finishOldShop(reply);
    }''')
    assert root.inner_text() == 'new shop' and page.evaluate('toasts.length') == 1


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=['--disable-background-networking'])
        page = browser.new_page(offline=True, service_workers='block')
        page.set_default_timeout(4000)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/*', local_files)
        page.goto('https://storage.invalid/xianyu-saas/')
        page.evaluate('''async data => {
          workspace.hidden = false;
          document.querySelectorAll('[data-panel]').forEach(n => n.hidden = n.dataset.panel !== 'settings');
          document.querySelectorAll('[data-settings-panel]').forEach(n => n.hidden = n.dataset.settingsPanel !== 'resources');
          window.calls = [];
          window.toasts = [];
          window.shopValid = true;
          window.accept = false;
          window.confirmations = 0;
          window.confirm = text => { window.question = text; confirmations++; return accept; };
          window.reply = data;
          window.env = {
            valid: () => shopValid,
            toast: (...args) => toasts.push(args),
            api: async (path, options) => {
              calls.push([path, options]);
              if (reply.error) throw new Error(reply.error);
              return reply;
            }
          };
          window.dispose = ShopStorage.mount(storageRoot, env);
          await document.fonts.ready;
        }''', PREVIEW)
        root = page.locator('#settingsResourcesPanel #storageRoot')
        check_layout(page, root)
        check_cleanup(page, root)
        assert not errors, errors
        browser.close()
        print('Offline storage passed: wide/narrow layout, proportions, cleanup guards, empty archives and shop switch')


if __name__ == '__main__':
    main()
