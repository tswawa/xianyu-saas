#!/usr/bin/env python3
"""Offline SMTP contract: script wire replies, never open a socket or touch shop data."""
import base64
from contextlib import redirect_stderr, redirect_stdout
from email import policy
from email.parser import BytesParser
import io
import json
import os
from pathlib import Path
import socket
import ssl
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

import notification_channels as channels  # noqa: E402
import notification_smtp as smtp  # noqa: E402


CONFIG = dict(host='smtp.example.com', port='465', sender='shop+alert@example.com', password='fake-secret',
              recipients='one@example.org,two@example.org')
EVENT = {'kind': 'order_paid', 'message': '收到付款',
         'mail_detail': '店铺：私密别名\n商品：示例商品\n金额：12.00\n方式：自动\n时间：12:00'}
HELLO = b'220 ready\r\n'
UPGRADE = b'250-server\r\n250-AUTH PLAIN\r\n250 STARTTLS\r\n'
FEATURES = b'250-server\r\n250 AUTH PLAIN LOGIN\r\n'
AUTH = b'235 authenticated\r\n'
OK = b'250 accepted\r\n'
DATA = b'354 continue\r\n'
NO = b'550 hidden-provider-text\r\n'
ENVELOPE = [OK, OK, OK, DATA]


def answer(ip='8.8.8.8', port=465):
    v6 = ':' in ip
    return (socket.AF_INET6 if v6 else socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
            (ip, port, 0, 0) if v6 else (ip, port))


class Wire:
    def __init__(self, replies):
        self.sent = []
        self.sendall = self.sent.append
        self.recv = Mock(side_effect=replies)
        self.settimeout = Mock()
        self.connect = Mock()
        self.close = Mock()


class Contract(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, SAAS_TESTING='0')
        env.start()
        self.addCleanup(env.stop)
        for obj, name in [(socket, 'getaddrinfo'), (socket, 'getfqdn'), (socket, 'create_connection'),
                          (socket.socket, 'connect'), (socket.socket, 'connect_ex')]:
            guard = patch.object(obj, name, side_effect=AssertionError('network forbidden'))
            block = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(block.assert_not_called)
        sockets = patch.object(socket, 'socket')
        contexts = patch.object(ssl, 'create_default_context')
        self.socket = sockets.start()
        self.context = contexts.start()
        self.addCleanup(sockets.stop)
        self.addCleanup(contexts.stop)
        self.script()

    def script(self, port='465', *, clear=None, secured=None, addresses=None):
        self.config = {**CONFIG, 'port': port}
        self.url = f"https://{CONFIG['host']}:{port}"
        if addresses is None:
            addresses = [answer(port=int(port)), answer('1.1.1.1', int(port))]
        self.resolve = Mock(return_value=(urlsplit(self.url), addresses))
        self.service = SimpleNamespace(_bounded_resolved_target=self.resolve)
        if clear is None:
            clear = [HELLO, UPGRADE, HELLO] if port == '587' else []
        if secured is None:
            secured = [FEATURES, AUTH, *ENVELOPE, OK]
        self.raw = Wire(clear)
        self.tls = Wire(([HELLO] if port == '465' else []) + secured)
        self.socket.reset_mock()
        self.socket.return_value = self.raw
        self.context.reset_mock()
        self.ctx = Mock(check_hostname=True, verify_mode=ssl.CERT_REQUIRED)
        self.ctx.wrap_socket.return_value = self.tls
        self.context.return_value = self.ctx

    def send(self, reason=None, *, events=None, before_send=None):
        reasons = {}
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            sent = channels.send(self.service, 'smtp', self.config, events or [EVENT],
                                 before_send=before_send, reasons=reasons)
        self.assertEqual(output.getvalue(), '')
        self.assertIs(sent, reason is None)
        self.assertEqual(reasons, {} if reason is None else {'smtp': reason})
        self.resolve.assert_called_once_with(self.url, allow_loopback=False, timeout=3, agent=True)
        self.assertLessEqual(self.socket.call_count, 1)
        self.assertLessEqual(self.raw.connect.call_count, 1)
        self.assertLessEqual(self.tls.sent.count(b'DATA\r\n'), 1)
        self.assertLessEqual(len([s for s in self.tls.sent if s.startswith(b'From:')]), 1)

    def assert_tls(self, addr):
        self.raw.connect.assert_called_once_with(addr)
        self.context.assert_called_once_with()
        self.ctx.wrap_socket.assert_called_once_with(self.raw, server_hostname=CONFIG['host'])
        self.assertTrue(self.ctx.check_hostname)
        self.assertEqual(self.ctx.verify_mode, ssl.CERT_REQUIRED)
        self.tls.close.assert_called_once_with()

    def message(self):
        payload = self.tls.sent[-1]
        self.assertTrue(payload.endswith(b'\r\n.\r\n'))
        self.assertEqual(payload.count(b'\r\n.\r\n'), 1)
        return BytesParser(policy=policy.default).parsebytes(payload[:-3])

    def test_strict_config_retirement_and_testing_switch(self):
        self.assertEqual(channels.CHANNELS, ('wecom', 'qq', 'smtp'))
        with self.assertRaises(ValueError):
            channels.validate('email', CONFIG)
        channels.validate('smtp', CONFIG)
        channels.validate('smtp', {**CONFIG, 'password': 'test only with spaces!'})
        with self.assertRaises(ValueError):
            channels.validate('smtp', {**CONFIG, 'password': '    '})
        channels.validate('smtp', {**CONFIG, 'host': 'smtp.qq.com', 'port': '587',
                                   'recipients': ','.join(f'u{i}@example.com' for i in range(5))})
        bad = [{'username': 'other'}, {'tls': 'off'}, {'port': '25'}, {'port': '0587'}, {'password': 'a\nb'}]
        bad += [{key: value} for key in CONFIG for value in ('', 465, True, None, 'x' * 2049)]
        bad += [{'host': host} for host in (
            'localhost', 'smtp.localhost', 'smtp.LOCAL', 'smtp.lan', 'smtp.internal', 'example.home.arpa',
            '127.0.0.1', '8.8.8.8', '0177.0.0.1', '0x7f.0x0.0x0.0x1', '2130706433', '::1', '[::1]',
            'user@example.com', 'example.com:465', 'https://example.com', 'example.com/path', 'example.com#x',
            'example.com?x', '%41.example.com', 'mail..com', 'a.com.', '-x.com', 'x-.com', 'm_ail.com',
            'x' * 64 + '.com', 'smtp.com\r\nAUTH', 'smtp。com')]
        bad += [{key: mailbox} for key in ('sender', 'recipients') for mailbox in (
            'abc', 'x@@mail.com', 'x@localhost', 'x@1.2.3.4', '.x@mail.com', 'x..y@mail.com', 'x.@mail.com',
            'x' * 65 + '@mail.com', 'X<x@mail.com>', 'x@mail.com\r\nBcc:a@mail.com', 'x@mail.com\x00')]
        bad += [{'recipients': value} for value in ('x@a.com,', 'x@a.com，y@a.com', 'x@a.com;y@a.com',
                'x@a.com, y@a.com', 'x@a.com,X@A.COM', ','.join(f'u{i}@a.com' for i in range(6)))]
        for fields in [{**CONFIG, **change} for change in bad] + [
                {k: v for k, v in CONFIG.items() if k != key} for key in CONFIG]:
            with self.assertRaises(ValueError):
                channels.validate('smtp', fields)
        with patch.dict(os.environ, SAAS_TESTING='1'):
            self.assertFalse(channels.send(self.service, 'smtp', CONFIG, [EVENT]))
        self.resolve.assert_not_called()
        self.socket.assert_not_called()

    def test_dns_and_pinning_fail_closed(self):
        for ip in ['127.0.0.1', '10.0.0.1', '169.254.169.254', '100.64.0.1', '224.0.0.1', '198.18.0.1',
                   '::1', 'fc00::1', 'fe80::1', '::ffff:8.8.8.8', '64:ff9b::808:808', '2002:808:808::1',
                   '2001:4860:4860::8888%3']:
            self.script(addresses=[answer(), answer(ip)])
            self.send('smtp_target')
            self.socket.assert_not_called()
        for addresses in [[], [answer('10.0.0.1')], [answer(port=25)], [answer('not-an-ip')]]:
            self.script(addresses=addresses)
            self.send('smtp_target')
            self.socket.assert_not_called()
        self.script()
        self.resolve.return_value = (urlsplit('https://other.example.com:465'), [answer()])
        self.send('smtp_target')
        self.socket.assert_not_called()
        for code in ('address_unsafe', 'dns_fake_ip', 'dns_timeout'):
            self.script()
            exc = RuntimeError('hidden-provider-text')
            exc.code = code
            self.resolve.side_effect = exc
            self.send('smtp_unavailable' if code == 'dns_timeout' else 'smtp_target')
            self.socket.assert_not_called()

    def test_465_private_single_envelope_and_safe_body(self):
        event = {**EVENT, 'mail_detail': EVENT['mail_detail'] + '\r\n.\r\nBcc: other@example.org\r\nQUIT'}
        self.send(events=[event])
        self.assert_tls(('8.8.8.8', 465))
        self.assertFalse(self.raw.sent)
        self.raw.recv.assert_not_called()
        self.assertTrue(self.tls.sent[0].startswith(b'ehlo '))
        self.assertEqual(self.tls.sent[1].split()[:2], [b'AUTH', b'PLAIN'])
        self.assertEqual(base64.b64decode(self.tls.sent[1].split()[2]), b'\0shop+alert@example.com\0fake-secret')
        # Python versions differ in the case of SMTP verbs and FROM/TO.
        # Compare command names case-insensitively without normalizing addresses.
        envelope = [cmd.partition(b':')[0].lower() + b''.join(cmd.partition(b':')[1:])
                    for cmd in self.tls.sent[2:-1]]
        self.assertEqual(envelope, [b'mail from:<shop+alert@example.com>\r\n',
            b'rcpt to:<one@example.org>\r\n', b'rcpt to:<two@example.org>\r\n', b'data\r\n'])
        msg = self.message()
        self.assertEqual(str(msg['From']), CONFIG['sender'])
        self.assertEqual(str(msg['To']), 'undisclosed-recipients:;')
        self.assertFalse(msg['Bcc'] or msg['Cc'])
        self.assertEqual(str(msg['Subject']), '【店铺通知】订单已付款')
        self.assertEqual(msg.get_content_type(), 'text/plain')
        self.assertEqual(msg.get_content().splitlines(), [EVENT['message'], *event['mail_detail'].splitlines()])
        for private in [*CONFIG['recipients'].split(','), CONFIG['password']]:
            self.assertNotIn(private.encode(), self.tls.sent[-1])
        self.assertEqual(event['message'], '收到付款')

    def test_587_ipv6_starttls_discards_clear_auth(self):
        ipv6 = '2001:4860:4860::8888'
        self.script('587', addresses=[answer(ipv6, 587)], secured=[b'250-server\r\n250 AUTH LOGIN\r\n',
                    b'334 VXNlcm5hbWU6\r\n', b'334 UGFzc3dvcmQ6\r\n', AUTH, *ENVELOPE, OK])
        self.send()
        self.assert_tls((ipv6, 587))
        self.socket.assert_called_once_with(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        self.assertEqual(self.raw.sent, [b'ehlo [127.0.0.1]\r\n', b'STARTTLS\r\n'])
        self.assertEqual(self.tls.sent[:2], [self.raw.sent[0], b'AUTH LOGIN\r\n'])
        self.assertEqual([base64.b64decode(cmd) for cmd in self.tls.sent[2:4]],
                         [CONFIG['sender'].encode(), CONFIG['password'].encode()])

    def test_unavailable_tls_and_auth_never_downgrade(self):
        self.raw.connect.side_effect = TimeoutError('hidden-provider-text')
        self.send('smtp_unavailable')
        self.raw.close.assert_called_once_with()
        for replies in ([HELLO, FEATURES], [HELLO, UPGRADE, b'454 unavailable\r\n']):
            self.script('587', clear=replies)
            self.send('smtp_tls')
            self.context.assert_not_called()
            self.assertNotIn(b'AUTH', b''.join(self.raw.sent))
        for port in ('465', '587'):
            self.script(port)
            self.ctx.wrap_socket.side_effect = ssl.SSLCertVerificationError('hidden-provider-text')
            self.send('smtp_tls')
            self.assertNotIn(b'AUTH', b''.join(self.raw.sent))
            self.assertFalse(self.tls.sent)
        for replies in ([OK], [FEATURES, b'535 hidden-provider-text\r\n'], [FEATURES, b'503 already\r\n']):
            self.script('587', secured=replies)
            self.send('smtp_auth')
            self.assertLessEqual(len(self.tls.sent), 2)
            self.assertNotIn(b'mail from:', b''.join(self.tls.sent).lower())
            self.tls.close.assert_called_once_with()

    def test_receipts_rejected_partial_and_ambiguous_no_retry(self):
        for replies, reason, submitted in [([NO], 'smtp_rejected', False), ([OK, NO, NO], 'smtp_rejected', False),
                ([OK, OK, OK, NO], 'smtp_rejected', False), ([*ENVELOPE, NO], 'smtp_rejected', True),
                ([OK, NO, OK, DATA, OK], 'smtp_partial', True), ([OK, OK, NO, DATA, NO], 'smtp_rejected', True),
                ([*ENVELOPE, b'250 acc', b'epted\r\n'], None, True)]:
            self.script(secured=[FEATURES, AUTH, *replies])
            self.send(reason)
            self.assertEqual(self.tls.sent[-1].startswith(b'From:'), submitted)
        for final in [b'', TimeoutError('hidden-provider-text'), b'250', b'250bad\r\n', b'251 odd\r\n',
                      b'250-ok\r\n550 no\r\n', b'250 ok\r\n250 extra\r\n', b'250-more\r\n' * 65]:
            self.script(secured=[FEATURES, AUTH, *ENVELOPE, final, b''])
            self.send('smtp_unknown')
            self.assertTrue(self.tls.sent[-1].startswith(b'From:'))
            self.tls.close.assert_called_once_with()

    def test_checks_cancel_connect_auth_envelope_or_body(self):
        class _Cancelled(Exception):
            pass

        for stop in range(1, 5):
            self.script()
            checks = []

            def check():
                checks.append((self.raw.connect.call_count, len(self.tls.sent)))
                if len(checks) == stop:
                    raise _Cancelled

            reasons = {}
            with self.assertRaises(_Cancelled):
                channels.send(self.service, 'smtp', CONFIG, [EVENT], before_send=check, reasons=reasons)
            self.assertEqual(checks, [(0, 0), (1, 1), (1, 2), (1, 6)][:stop])
            self.assertEqual((self.raw.connect.call_count, len(self.tls.sent)), checks[-1])
            self.assertEqual(reasons, {})
            if stop > 1:
                self.tls.close.assert_called_once_with()

    def test_deadline_includes_dns_and_trickle(self):
        now = [0.0]

        def resolve(*args, **kwargs):
            now[0] += 3
            return urlsplit(self.url), [answer()]

        def trickle(size):
            now[0] += 1
            return b'2'

        self.resolve.side_effect = resolve
        self.tls.recv.side_effect = trickle
        with patch.object(smtp, 'monotonic', side_effect=lambda: now[0]):
            self.send('smtp_unavailable')
        self.assertEqual([call.args[0] for call in self.raw.settimeout.call_args_list], [12, 12])
        self.assertEqual(now[0], 15)
        self.assertEqual(self.tls.settimeout.call_args.args, (1,))
        self.assertFalse(self.tls.sent)
        self.tls.close.assert_called_once_with()

    def test_fixed_subjects_summary_fallback_and_non_mail_channels(self):
        for kind, label in [('new_order', '新订单'), ('delivery_success', '发货成功'), ('delivery_failure', '发货异常'),
                            ('buyer_message', '买家新消息'), ('refund', '退款动态'), ('test', '渠道测试'),
                            ('private', '事件提醒')]:
            self.script()
            self.send(events=[{'kind': kind, 'message': '仅摘要'}])
            msg = self.message()
            self.assertEqual(str(msg['Subject']), '【店铺通知】' + label)
            self.assertEqual(msg.get_content().strip(), '仅摘要')
        events = [EVENT, {'kind': 'refund', 'message': '退款提醒', 'mail_detail': '另一店铺'}]
        self.script()
        self.send(events=events)
        msg = self.message()
        self.assertEqual(str(msg['Subject']), '【店铺通知】多项通知汇总')
        self.assertEqual(msg.get_content().splitlines(), ['收到付款', *EVENT['mail_detail'].splitlines(), '', '退款提醒', '另一店铺'])
        self.service._bounded_resolved_target = Mock(side_effect=lambda url, **kw: (urlsplit(url), [answer(port=443)]))
        self.service._request_pinned = Mock(side_effect=[(200, b'{"access_token":"token"}'), (200, b'{"id":"ok"}'),
                                                       (200, b'{"errcode":0}')])
        qq = dict(app_id='123', app_secret='fake', target_type='user', openid='id')
        wecom = dict(url='https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fake')
        for key, config in [('qq', qq), ('wecom', wecom)]:
            self.assertTrue(channels.send(self.service, key, config, events))
            body = json.loads(self.service._request_pinned.call_args.args[1])
            text = body['content'] if key == 'qq' else body['text']['content']
            self.assertEqual(text, '【店铺通知】收到付款；退款提醒')


if __name__ == '__main__':
    unittest.main()
