"""Keep the largest observed GitHub download_count for each public release asset."""
from __future__ import annotations

import base64
import json
import subprocess

REPO = 'tswawa/xianyu-saas'
BRANCH = 'download-stats'
FILE = 'downloads.json'


def gh(*args, body=None):
    result = subprocess.run(['gh', 'api', *args], input=body, stdout=subprocess.PIPE, check=True, timeout=90)
    return json.loads(result.stdout)


def observe(assets, releases):
    """Merge snapshots, including older or overlapping pages, without double counting."""
    merged = dict(assets)
    for release in releases:
        if release['draft']:
            continue
        tag = release['tag_name']
        if not isinstance(tag, str) or not tag:
            raise ValueError('invalid tag')
        for asset in release['assets']:
            if asset['state'] != 'uploaded':
                continue
            asset_id, count = asset['id'], asset['download_count']
            if type(asset_id) is not int or asset_id <= 0 or type(count) is not int or count < 0:
                raise ValueError('invalid release asset counters')
            key = str(asset_id)
            if key not in merged or count > merged[key]['downloads']:
                merged[key] = {'tag': tag, 'downloads': count}
    return merged


def snapshot(assets):
    for key, entry in assets.items():
        if not (key.isascii() and key.isdecimal() and str(int(key)) == key and int(key) > 0
                and isinstance(entry['tag'], str) and entry['tag']
                and type(entry['downloads']) is int and entry['downloads'] >= 0):
            raise ValueError('corrupt download history')
    total = sum(item['downloads'] for item in assets.values())
    return {'schema': 1, 'repository': REPO, 'total': total, 'display': f'{total:,}+', 'assets': assets}


def public_releases():
    # gh follows the Link header. Large releases get their own paginated asset listing.
    for page in gh('--paginate', '--slurp', f'repos/{REPO}/releases?per_page=100'):
        for release in page:
            if not release['draft'] and len(release['assets']) >= 30:
                url = f"repos/{REPO}/releases/{int(release['id'])}/assets?per_page=100"
                release['assets'] = [item for batch in gh('--paginate', '--slurp', url) for item in batch]
            yield release


def main():
    path = f'repos/{REPO}/contents/{FILE}'
    stored = gh(f'{path}?ref={BRANCH}')
    # Never reset counters on a missing branch, a malformed response or a corrupt file.
    old = json.loads(base64.b64decode(stored['content']))
    if old != snapshot(old['assets']):
        raise ValueError('download history failed validation')
    current = snapshot(observe(old['assets'], public_releases()))
    print(f"Verified {len(current['assets'])} assets; downloads: {current['display']}")
    if current == old:
        return
    raw = (json.dumps(current, ensure_ascii=False, indent=2) + '\n').encode()
    # Optimistic concurrency: a conflicting update must fail rather than erase history.
    payload = {'branch': BRANCH, 'sha': stored['sha'], 'message': 'Update release download totals',
               'content': base64.b64encode(raw).decode('ascii')}
    gh('--method', 'PUT', path, '--input', '-', body=json.dumps(payload).encode())


if __name__ == '__main__':
    main()
