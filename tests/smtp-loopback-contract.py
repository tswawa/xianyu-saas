"""Capture one delivery on each TLS mode with a temporary loopback-only SMTP server."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path
import socket
import ssl
import sys
import tempfile
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
import notification_smtp as smtp  # noqa: E402


HOST = 'smtp.example.com'


def contexts(folder):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(minutes=30))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
            .sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    path = folder / 'fixture.pem'
    path.write_bytes(pem + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(path)
    client = ssl.create_default_context(cadata=pem.decode('ascii'))
    return server, client


def capture(listener, context, starttls):
    def line(sock, prefix):
        data = b''
        while not data.endswith(b'\r\n'):
            chunk = sock.recv(1)
            assert chunk and len(data) < 4096
            data += chunk
        assert data.lower().startswith(prefix)
        return data

    raw, _ = listener.accept()
    with raw:
        raw.settimeout(6)
        if starttls:
            raw.sendall(b'220 local\r\n')
            line(raw, b'ehlo ')
            raw.sendall(b'250-local\r\n250 STARTTLS\r\n')
            line(raw, b'starttls')
            raw.sendall(b'220 ready\r\n')
        with context.wrap_socket(raw, server_side=True) as tls:
            if not starttls:
                tls.sendall(b'220 ready\r\n')
            line(tls, b'ehlo ')
            tls.sendall(b'250-local\r\n250 AUTH PLAIN\r\n')
            line(tls, b'auth plain ')
            tls.sendall(b'235 accepted\r\n')
            for prefix in [b'mail from:<test@example.com>', b'rcpt to:<a@example.com>', b'rcpt to:<b@example.com>']:
                line(tls, prefix)
                tls.sendall(b'250 accepted\r\n')
            line(tls, b'data')
            tls.sendall(b'354 continue\r\n')
            data = b''
            while (block := line(tls, b'')) != b'.\r\n':
                data += block
                assert len(data) <= 32768
            tls.sendall(b'250 stored\r\n')
            return BytesParser(policy=policy.default).parsebytes(data)


def main():
    with tempfile.TemporaryDirectory() as temp, ThreadPoolExecutor(max_workers=1) as pool:
        server, client = contexts(Path(temp))
        for port in ('465', '587'):
            with socket.socket() as listener:
                listener.settimeout(6)
                listener.bind(('127.0.0.1', 0))
                listener.listen(1)
                receipt = pool.submit(capture, listener, server, port == '587')
                target = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, listener.getsockname())
                fields = dict(sender='test@example.com', recipients='a@example.com,b@example.com', password='offline',
                              host=HOST, port=port)
                smtp.validate(fields)
                # Limit the override to the test socket. Keep SNI and certificate verification enabled.
                with patch.object(smtp, '_target', return_value=target), patch.object(ssl, 'create_default_context', return_value=client):
                    result = smtp.deliver(fields, [{'kind':'delivery_success','message':'自动发货成功',
                                                   'mail_detail':'商品：演示套装'}], resolve=None, before_send=None)
                message = receipt.result(timeout=7)
                assert result is None and message['Subject'] == '【店铺通知】发货成功'
                assert message.get_content().splitlines() == ['自动发货成功','商品：演示套装']
                assert not message.get_all('Bcc') and 'a@example.com' not in str(message) and 'b@example.com' not in str(message)
    print('Loopback SMTP passed: implicit TLS, STARTTLS, authentication, private recipients, UTF-8 mail and receipt')


if __name__ == '__main__':
    main()
