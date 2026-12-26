"""Pinned outbound notifications. Never forward provider diagnostics."""
from __future__ import annotations

import ipaddress
import json
import os
import re
from urllib.parse import urlsplit

import notification_smtp


CHANNELS = ('wecom', 'qq', 'smtp')
_WECOM = re.compile(r'https://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[\w-]+', re.ASCII)
_QQ_API = 'https://api.bot.qq.com'
_QQ_TARGETS = {'group': 'groups', 'user': 'users'}


def validate(channel: str, fields: dict):
    """Only accept complete replacements. The openid is a single path segment."""
    if channel not in CHANNELS or not isinstance(fields, dict) or any(
        not isinstance(v, str) or not v.strip() or not re.fullmatch(
            r'[ -~]{1,2048}' if channel == 'smtp' and key == 'password' else r'[!-~]{1,2048}', v)
        for key, v in fields.items()
    ):
        raise ValueError
    if channel == 'smtp':
        notification_smtp.validate(fields)
    elif channel == 'wecom':
        if set(fields) != {'url'} or not _WECOM.fullmatch(fields['url']):
            raise ValueError
    elif (set(fields) != {'app_id', 'app_secret', 'target_type', 'openid'}
          or not re.fullmatch(r'[0-9]{1,32}', fields['app_id'])
          or fields['target_type'] not in _QQ_TARGETS
          or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', fields['openid'])):
        raise ValueError


def _public(ip):
    # Reject transition, mapped, NAT64 and scoped forms even where is_global
    # alone accepts them. Only global unicast IPv6 is usable here.
    return (ip.is_global and not ip.is_multicast and not ip.is_reserved
            and (ip.version == 4 or (ip in ipaddress.ip_network('2000::/3')
                 and ip.sixtofour is None and ip.teredo is None and not ip.scope_id)))


class _Rejected(Exception):
    """Only local, fixed reason codes may reach the API or history."""


def _qq_reason(code):
    # QQ uses code for token errors and err_code for OpenAPI errors, even on HTTP 200.
    if code in {'10004', '100007', '100016', '11243', '11251', '40011027', '40012002'}:
        return 'auth'
    if code in {'11253', '11254', '40023002', '40034035', '40034102', '40034105',
                '40054002', '40054013', '40073004'}:
        return 'permission'
    if code in {'40011028', '40011036', '40034101', '40054003', '40054004', '40071001', '40071002'}:
        return 'target'
    if code in {'100001', '40023001', '40034100', '40034133', '40034145', '40034146', '40073001'}:
        return 'rate_limit'
    return 'rejected'


def _resolved_target(service, url):
    target = service._bounded_resolved_target(url, allow_loopback=False, timeout=3, agent=True)
    resolved, addresses = target
    if resolved != urlsplit(url) or not addresses or any(not _public(ipaddress.ip_address(a[3][0])) for a in addresses):
        raise ValueError
    return target


def _post(service, url, payload, before_send, *, token=None):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.netloc not in {'api.bot.qq.com', 'qyapi.weixin.qq.com'}:
        raise ValueError
    target = _resolved_target(service, url)
    headers = {'Content-Type': 'application/json; charset=utf-8', 'Accept-Encoding': 'identity'}
    if token is not None:
        headers['Authorization'] = f'QQBot {token}'
    status, raw = service._request_pinned(
        url, json.dumps(payload, ensure_ascii=False).encode(), headers,
        allow_loopback=False, timeout=6, agent=True, resolved_target=target, before_send=before_send,
    )
    if status in (401, 403, 429):
        raise _Rejected({401: 'auth', 403: 'permission', 429: 'rate_limit'}[status])
    if len(raw) > 65536:
        raise _Rejected('invalid_response')
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise _Rejected('invalid_response') from None
    if not isinstance(data, dict):
        raise _Rejected('invalid_response')
    for key in ('code', 'err_code', 'errcode'):
        if key in data and str(data[key]) != '0':
            reason = _qq_reason(str(data[key])) if parsed.netloc == 'api.bot.qq.com' else 'rejected'
            raise _Rejected(reason)
    # In particular, redirects and asynchronous audit responses are not sent receipts.
    if status != 200 or data.get('error'):
        raise _Rejected('rejected')
    return data


def _qq(service, fields, text, before_send):
    # Exchange per delivery. No bearer credential is persisted or shared between shops.
    auth = _post(service, _QQ_API + '/app/getAppAccessToken', {
        'appId': fields['app_id'], 'clientSecret': fields['app_secret'],
    }, before_send)
    token = auth.get('access_token')
    if not isinstance(token, str) or not re.fullmatch(r'[!-~]{1,4096}', token):
        raise _Rejected('invalid_response')
    if 'expires_in' in auth and not re.fullmatch(r'[1-9][0-9]*', str(auth['expires_in'])):
        raise _Rejected('invalid_response')

    # Proactive text only. Never manufacture a reply context or try another target.
    resource = _QQ_TARGETS[fields['target_type']]
    url = f"{_QQ_API}/v2/{resource}/{fields['openid']}/messages"
    receipt = _post(service, url, {'msg_type': 0, 'content': text}, before_send, token=token)
    message_id = receipt.get('id')
    if not isinstance(message_id, str) or not message_id.strip():
        raise _Rejected('invalid_response')


def send(service, channel: str, fields: dict, events: list[dict], *, before_send=None, reasons=None) -> bool:
    """One attempt only. No proxies, redirects, raw responses or exception logging."""
    if os.environ.get('SAAS_TESTING') == '1':
        return False
    validate(channel, fields)
    try:
        if channel == 'smtp':
            reason = notification_smtp.deliver(
                fields, events, resolve=lambda url: _resolved_target(service, url), before_send=before_send,
            )
            if reason is not None:
                raise _Rejected(reason)
            return True
        text = '【店铺通知】' + '；'.join(item['message'] for item in events)
        if channel == 'qq':
            _qq(service, fields, text, before_send)
        else:
            reply = _post(service, fields['url'], {'msgtype': 'text', 'text': {'content': text}}, before_send)
            if 'errcode' not in reply:
                raise _Rejected('invalid_response')
    except _Rejected as exc:
        if reasons is not None:
            reasons[channel] = exc.args[0]
        return False
    return True
