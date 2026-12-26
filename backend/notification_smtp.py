"""One pinned, TLS-only SMTP submission. Only fixed failure codes leave this module."""
from __future__ import annotations

from contextlib import suppress
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import ipaddress
import re
import smtplib
import socket
import ssl
from time import monotonic


_LABEL = re.compile(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?')
_LOCAL = re.compile(r'[a-zA-Z0-9_+%-]+(?:\.[a-zA-Z0-9_+%-]+)*')
_NON_PUBLIC = {'localhost', 'local', 'localdomain', 'internal', 'intranet', 'lan', 'home', 'corp',
               'private', 'arpa', 'onion', 'test', 'invalid', 'example', 'alt'}
_SUBJECTS = {
    'buyer_message': '买家新消息',
    'new_order': '新订单', 'order_paid': '订单已付款', 'delivery_success': '发货成功',
    'delivery_failure': '发货异常', 'refund': '退款动态', 'test': '渠道测试',
    'stock_zero': '库存已空', 'stock_low': '库存偏低', 'offline': '店铺离线',
    'auth': '登录状态异常', 'needs_human': '待人工处理', 'ai': 'AI 客服异常',
}


def _domain(value):
    labels = value.split('.')
    return (len(value) <= 253 and len(labels) >= 2 and re.fullmatch(r'[a-zA-Z]{2,63}', labels[-1])
            and all(_LABEL.fullmatch(label) for label in labels))


def _mailbox(value):
    local, _, domain = value.partition('@')
    return len(value) <= 254 and len(local) <= 64 and _LOCAL.fullmatch(local) and _domain(domain)


def validate(fields):
    # The channel entry point already enforces nonempty, bounded, visible ASCII strings.
    if set(fields) != {'sender', 'password', 'recipients', 'host', 'port'}:
        raise ValueError
    host = fields['host']
    recipients = fields['recipients'].split(',')
    if (fields['port'] not in ('465', '587') or not _domain(host)
            or host.rsplit('.', 1)[-1].lower() in _NON_PUBLIC or not _mailbox(fields['sender'])
            or not 1 <= len(recipients) <= 5 or not all(map(_mailbox, recipients))
            or len({r.lower() for r in recipients}) != len(recipients)):
        raise ValueError


def _message(sender, events):
    msg = EmailMessage(policy=policy.SMTP)
    msg['From'] = sender
    msg['To'] = 'undisclosed-recipients:;'
    msg['Date'] = formatdate(usegmt=True)
    msg['Message-ID'] = make_msgid(domain=sender.split('@')[1])  # No local hostname lookup.
    subject = _SUBJECTS.get(events[0].get('kind'), '事件提醒') if len(events) == 1 else '多项通知汇总'
    msg['Subject'] = '【店铺通知】' + subject
    sections = []
    for item in events:
        detail = item.get('mail_detail')
        sections.append(item['message'] + ('\n' + detail if isinstance(detail, str) and detail else ''))
    # Neither header-looking text nor a line containing just '.' can escape the MIME body.
    msg.set_content('\n\n'.join(sections), charset='utf-8', cte='base64')
    return msg.as_bytes()


def _target(resolve, host, port):
    # HTTPS is only the resolver's URL syntax. Never pass a hostname to connect().
    _, addresses = resolve(f'https://{host}:{port}')
    for family, kind, proto, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        expected = socket.AF_INET if ip.version == 4 else socket.AF_INET6
        if (family != expected or kind != socket.SOCK_STREAM or proto not in (0, socket.IPPROTO_TCP)
                or addr[1] != port or any(addr[2:])):
            raise ValueError
    family, kind, proto, addr = addresses[0]
    return family, kind, proto, (str(ipaddress.ip_address(addr[0])), port)


class _SMTP(smtplib.SMTP):
    def __init__(self, deadline):
        # No implicit connect, reverse DNS, or disclosure of the machine's hostname.
        super().__init__(local_hostname='[127.0.0.1]')
        self.deadline = deadline

    def arm(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.sock.settimeout(remaining)

    def send(self, data):
        self.arm()
        super().send(data)

    def getreply(self):
        # smtplib's buffered readline can run forever on a trickle of bytes. Bound
        # each recv and the entire multiline reply. We never pipeline commands.
        buf = b''
        lines = []
        code = None
        while len(lines) < 64:
            while b'\r\n' not in buf:
                if len(buf) >= 2048:
                    raise smtplib.SMTPServerDisconnected
                self.arm()
                chunk = self.sock.recv(2048 - len(buf))
                if not chunk:
                    raise smtplib.SMTPServerDisconnected
                buf += chunk
            line, _, buf = buf.partition(b'\r\n')
            match = re.fullmatch(rb'([2-5][0-5][0-9])(?:([ -])([^\r\n]*))?', line)
            if not match or (code is not None and code != match[1]):
                raise smtplib.SMTPServerDisconnected
            code = match[1]
            lines.append(match[3] or b'')
            if match[2] != b'-':
                if buf:
                    raise smtplib.SMTPServerDisconnected
                return int(code), b'\n'.join(lines)
        raise smtplib.SMTPServerDisconnected


def _negotiate(client, host, port):
    if port == 587:
        if client.getreply()[0] != 220:
            return 'smtp_unavailable'
        if (client.ehlo()[0] != 250 or not client.has_extn('starttls')
                or client.docmd('STARTTLS')[0] != 220):
            return 'smtp_tls'
    context = ssl.create_default_context()
    client.arm()
    client.sock = context.wrap_socket(client.sock, server_hostname=host)
    if port == 465 and client.getreply()[0] != 220:
        return 'smtp_unavailable'
    # EHLO replaces the entire pre-TLS extension list, including AUTH.
    if client.ehlo()[0] != 250:
        return 'smtp_unavailable'
    return None


def _authenticate(client, sender, password):
    # SMTP.login retries other mechanisms on failure. Pick just one, after TLS.
    methods = client.esmtp_features.get('auth', '').upper().split()
    client.user, client.password = sender, password
    if 'PLAIN' in methods:
        return client.auth('PLAIN', client.auth_plain)[0] == 235
    if 'LOGIN' in methods:
        return client.auth('LOGIN', client.auth_login, initial_response_ok=False)[0] == 235
    return False


def _submit(client, sender, recipients, message, before_send):
    if before_send is not None:
        before_send()
    try:
        if client.mail(sender)[0] != 250:
            return 'smtp_rejected'
        accepted = 0
        for recipient in recipients:
            code = client.rcpt(recipient)[0]
            if code in (250, 251):
                accepted += 1
            elif code == 421 or not 400 <= code < 600:
                return 'smtp_rejected'
        if not accepted or client.docmd('DATA')[0] != 354:
            return 'smtp_rejected'
    except Exception:
        return 'smtp_unavailable'

    # Recheck even if the server stalled during the envelope or DATA command.
    if before_send is not None:
        before_send()
    try:
        # SMTP policy supplies the final CRLF; a base64 body needs no dot stuffing.
        client.send(message + b'.\r\n')
        code = client.getreply()[0]
    except Exception:
        return 'smtp_unknown'
    if code == 250:
        return None if accepted == len(recipients) else 'smtp_partial'
    return 'smtp_rejected' if 400 <= code < 600 else 'smtp_unknown'


def deliver(fields, events, *, resolve, before_send):
    """Return None on full acceptance. Never catch the caller's cancellation checks."""
    host, port = fields['host'], int(fields['port'])
    sender = fields['sender']
    recipients = fields['recipients'].split(',')
    try:
        message = _message(sender, events)
    except (TypeError, ValueError):
        return 'smtp_rejected'
    deadline = monotonic() + 15
    try:
        family, kind, proto, addr = _target(resolve, host, port)
    except Exception as exc:
        if isinstance(exc, ValueError) or getattr(exc, 'code', None) in ('address_unsafe', 'dns_fake_ip'):
            return 'smtp_target'
        return 'smtp_unavailable'

    client = _SMTP(deadline)
    try:
        if before_send is not None:
            before_send()
        try:
            client.sock = socket.socket(family, kind, proto)
            client.arm()
            client.sock.connect(addr)
        except Exception:
            return 'smtp_unavailable'
        try:
            reason = _negotiate(client, host, port)
        except ssl.SSLError:
            return 'smtp_tls'
        except OSError:
            return 'smtp_unavailable'
        except Exception:
            return 'smtp_tls'
        if reason:
            return reason

        if before_send is not None:
            before_send()
        try:
            if not _authenticate(client, sender, fields['password']):
                return 'smtp_auth'
        except smtplib.SMTPAuthenticationError:
            return 'smtp_auth'
        except OSError:
            return 'smtp_unavailable'
        except Exception:
            return 'smtp_auth'
        return _submit(client, sender, recipients, message, before_send)
    finally:
        # No QUIT round trip that could obscure the final DATA receipt or cancellation.
        with suppress(OSError):
            client.close()
