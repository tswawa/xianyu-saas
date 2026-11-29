"""Adapt the official browser login to the existing QR manager's session interface."""

import copy
import base64
import json
import os
from pathlib import Path
import socket
import stat
from urllib.parse import urlsplit

import requests

SOCKET = Path(os.environ.get("SAAS_BROWSER_LOGIN_SOCKET", "/var/lib/xianyu-saas/browser-login/browser.sock"))
MAX_MESSAGE = 1024 * 1024


def browser_call(command, identity=None, **fields):
    request = dict(fields, command=command)
    if identity is not None:
        request["identity"] = identity
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(25)
        client.connect(str(SOCKET))
        client.sendall(json.dumps(request).encode() + b"\n")
        raw = bytearray()
        while b"\n" not in raw:
            block = client.recv(16384)
            if not block:
                raise RuntimeError("browser_helper_disconnected")
            raw.extend(block)
            if len(raw) > MAX_MESSAGE:
                raise RuntimeError("browser_helper_response_too_large")
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        error = payload.get("error") if isinstance(payload, dict) else "invalid_response"
        error = error if error in {"browser_login_busy", "verification_required", "platform_restriction",
                                  "browser_session_expired", "browser_result_not_ready"} else "browser_operation_failed"
        raise RuntimeError(error)
    return payload["result"]


def create_login_session():
    """Use a configured private browser helper; retain HTTP QR on ordinary installs."""
    mode = os.environ.get("SAAS_LOGIN_TRANSPORT", "auto").strip().lower()
    if mode not in {"auto", "browser", "http"}:
        raise RuntimeError("invalid_login_transport")
    if mode != "http":
        try:
            info = SOCKET.lstat()
        except FileNotFoundError:
            if mode == "browser":
                raise RuntimeError("browser_helper_unavailable") from None
        else:
            if not stat.S_ISSOCK(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                raise RuntimeError("browser_helper_socket_unsafe")
            return BrowserLoginSession()
    from xianyu_login import _new_requests_session
    return _new_requests_session()


class BrowserResponse:
    def __init__(self, url, record, html=False):
        self.url = url
        self.status_code = record["status"]
        payload = record["payload"]
        self.content = payload["html"].encode() if html else json.dumps(payload).encode()
        self.headers = {"Content-Length": str(len(self.content))}

    def iter_content(self, chunk_size=16384, decode_unicode=False):
        for offset in range(0, len(self.content), chunk_size):
            yield self.content[offset:offset + chunk_size]

    def close(self):
        pass


class BrowserLoginSession:
    def __init__(self):
        self.identity = browser_call("new")["identity"]
        self.cookies = requests.cookies.RequestsCookieJar()
        self.closed = False

    def request(self, method, url, **kwargs):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in {"passport.goofish.com", "h5api.m.goofish.com"}:
            raise ValueError("unsupported_official_browser_request")
        operations = {
            "/mini_login.htm": ("GET", "mini"),
            "/newlogin/qrcode/generate.do": ("GET", "generate"),
            "/newlogin/qrcode/query.do": ("POST", "poll"),
            "/login_token/login.do": ("POST", "confirm"),
            "/ac/account/setLoginSettings.do": ("POST", "settings_set"),
            "/ac/account/queryLoginSettings.do": ("POST", "settings_query"),
            "/h5/mtop.taobao.idlemessage.pc.loginuser.get/1.0/": ("POST", "mtop"),
        }
        allowed_method, command = operations.get(parsed.path, (None, None))
        if command is None or method != allowed_method:
            raise ValueError("unsupported_official_browser_request")
        fields = {}
        if command == "settings_set" and kwargs.get("data") != {"status": "0"}:
            raise ValueError("invalid_browser_keep_login_setting")
        if command == "confirm":
            value = kwargs.get("params", {}).get("confirm")
            if value not in {"true", "false"}:
                raise ValueError("invalid_browser_confirmation")
            fields["enabled"] = value == "true"
        record = browser_call(command, self.identity, **fields)
        jar = requests.cookies.RequestsCookieJar()
        for value in record.get("cookies", []):
            domain = str(value.get("domain", ""))
            host = domain.lstrip(".")
            if host != "goofish.com" and not host.endswith(".goofish.com"):
                continue
            expires = value.get("expires", -1)
            rest = {"HttpOnly": None} if value.get("httpOnly") else {}
            if isinstance(value.get("sameSite"), str):
                rest["SameSite"] = value["sameSite"]
            cookie = requests.cookies.create_cookie(
                value["name"], value["value"], domain=domain, path=value.get("path", "/"),
                secure=bool(value.get("secure")), expires=None if expires <= 0 else int(expires),
                discard=expires <= 0, rest=rest,
            )
            cookie.domain_specified = domain.startswith(".")
            jar.set_cookie(cookie)
        self.cookies = jar
        return BrowserResponse(url, record, html=command == "mini")

    def verification_image(self):
        record = browser_call("verification_image", self.identity)
        value = base64.b64decode(record["png_base64"], validate=True)
        if not value.startswith(b"\x89PNG\r\n\x1a\n") or len(value) > 512 * 1024:
            raise ValueError("invalid_official_verification_image")
        return value

    def close(self):
        if self.closed:
            return
        self.closed = True
        browser_call("close", self.identity)
