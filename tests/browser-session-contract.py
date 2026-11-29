"""Exercise the browser adapter and QR manager together without platform traffic."""

import importlib.util
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
import xianyu_login
import xianyu_browser_session

spec = importlib.util.spec_from_file_location("browser_qr_fixtures", ROOT / "tests/xianyu-login-contract.py")
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)


class OfficialBrowserFixture:
    def __init__(self):
        self.calls = []
        self.choice = None
        self.cookies = [
            {"name": "_m_h5_tk", "value": "browser-token_9999999999999", "domain": ".goofish.com", "path": "/", "expires": -1, "secure": True, "httpOnly": False},
            {"name": "XSRF-TOKEN", "value": "passport-contract-token", "domain": "passport.goofish.com", "path": "/", "expires": -1, "secure": True, "httpOnly": True},
        ]

    def __call__(self, command, identity=None, **fields):
        self.calls.append((command, fields))
        if command == "new":
            return {"identity": "a" * 43}
        if command == "close":
            return {"closed": True}
        if identity != "a" * 43:
            raise AssertionError("Wrong browser session")
        if command == "mini":
            form = {"appName": "xianyu", "appEntrance": "web", "fromSite": 77,
                    "_csrf_token": "passport-contract-token", "hsiz": "session-contract"}
            payload = {"html": "<script>window.viewData = " + json.dumps({"loginFormData": form}) + ";</script>"}
        elif command == "generate":
            payload = {"content": {"success": True, "data": {
                "codeContent": "https://passport.goofish.com/qrcodeCheck.htm?k=browser-contract-qr",
                "t": "1795700000000", "ck": "browser-query-contract",
            }}}
        elif command == "poll":
            url = "https://passport.goofish.com/login_token/login.do?" + urlencode({
                "token": "browser-confirmation-contract", "confirm": "true",
                "subFlow": "DIALOG_CHECK_LOGIN_RPC", "nextCode": "0018", "bizScene": "qrcode",
            })
            payload = {"content": {"success": True, "data": {
                "qrCodeStatus": "CONFIRMED", "dialogAction": "keepLoginConfirm",
                "feedbackPayload": {"dynamicUrl": {"dialogConfirmLoginUrl": url}},
            }}}
        elif command == "confirm":
            self.choice = fields["enabled"]
            self.cookies.extend([
                {"name": "unb", "value": "123456", "domain": ".goofish.com", "path": "/", "expires": -1, "secure": True, "httpOnly": False},
                {"name": "cookie2", "value": "browser-session-contract", "domain": ".goofish.com", "path": "/", "expires": -1, "secure": True, "httpOnly": True},
            ])
            if self.choice:
                for name, value, http_only in [
                    ("havana_lgc_exp", str(int((time.time() + 2592000) * 1000)), False),
                    ("havana_lgc2_77", "long-browser-contract", True),
                    ("_hvn_lgc_", "long-browser-contract", True),
                ]:
                    self.cookies.append({"name": name, "value": value, "domain": ".goofish.com", "path": "/",
                                         "expires": time.time() + 2592000, "secure": True, "httpOnly": http_only})
            payload = {"content": {"success": True, "data": {"processFinished": True, "resultCode": 100}}}
        elif command == "mtop":
            payload = {"ret": ["SUCCESS::ok"], "data": {"userId": "123456"}}
        else:
            raise AssertionError("Unexpected browser operation")
        return {"status": 200, "payload": payload, "cookies": self.cookies}


class BrowserSessionContract(unittest.TestCase):
    def flow(self, enabled):
        bridge = OfficialBrowserFixture()
        with patch.object(xianyu_browser_session, "browser_call", side_effect=bridge):
            manager = xianyu_login.XianyuLoginManager(
                session_factory=xianyu_browser_session.BrowserLoginSession,
                qr_factory=fixtures.svg_factory, poll_interval_seconds=0,
            )
            try:
                started = manager.start(10)
                identity = started["login_id"]
                self.assertEqual(manager.poll(10, identity)["status"], "keep_login")
                self.assertIsNone(bridge.choice)
                self.assertFalse(any(command == "confirm" for command, _ in bridge.calls))
                self.assertEqual(manager.confirm_keep_login(10, identity, enabled)["status"], "confirmed")
                self.assertEqual(bridge.choice, enabled)
                commands = [command for command, _ in bridge.calls]
                self.assertEqual(commands, ["new", "mini", "generate", "poll", "confirm", "mtop", "close"])
                header = manager.begin_consume(10, identity)
                self.assertIn("unb=123456", header)
                self.assertNotIn("XSRF-TOKEN", header)
                self.assertEqual("havana_lgc2_77" in header, enabled)
                snapshot = manager.credential_snapshot(10, identity)
                self.assertIn("passport.goofish.com", snapshot)
                self.assertEqual("havana_lgc2_77" in snapshot, enabled)
                if enabled:
                    self.assertIn("expires=", snapshot)
                manager.finish_consume(10, identity, True)
            finally:
                manager.shutdown()

    def test_ordinary_browser_login_preserves_explicit_long_login(self):
        self.flow(True)

    def test_ordinary_browser_login_preserves_the_decline_choice(self):
        self.flow(False)

    def test_browser_adapter_has_no_arbitrary_url_or_method(self):
        bridge = OfficialBrowserFixture()
        with patch.object(xianyu_browser_session, "browser_call", side_effect=bridge):
            session = xianyu_browser_session.BrowserLoginSession()
            try:
                for method, url in [
                    ("GET", "https://example.com/mini_login.htm"),
                    ("GET", "https://passport.goofish.com/arbitrary"),
                    ("DELETE", "https://passport.goofish.com/mini_login.htm"),
                ]:
                    with self.subTest(method=method, url=url), self.assertRaises(ValueError):
                        session.request(method, url)
                self.assertEqual([command for command, _ in bridge.calls], ["new"])
            finally:
                session.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
