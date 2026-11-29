"""Offline regression for keep-login confirmation, cookie scopes and daily renewal."""

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "worker"))
sys.path.insert(0, str(ROOT / "backend"))

import requests
from login_credentials import export_snapshot, latest_cookie_header
from passport_renewal import FIRST_ATTEMPT_DELAY, MIN_ATTEMPT_INTERVAL, PassportRenewal
from private_auth_storage import PrivateAuthStorage
profile_spec = importlib.util.spec_from_file_location("worker_profile_for_auth_test", ROOT / "worker/platform_profile.py")
worker_profile = importlib.util.module_from_spec(profile_spec)
profile_spec.loader.exec_module(worker_profile)
with patch.dict(sys.modules, {"platform_profile": worker_profile}):
    from XianyuApis import XianyuApis
from xianyu_login_flow import keep_login_token, login_form_data, response_summary
import xianyu_login

spec = importlib.util.spec_from_file_location("qr_contract_fixtures", ROOT / "tests/xianyu-login-contract.py")
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)

TOKEN = "login-token-contract"
BASELINE = "unb=123456; cookie2=baseline; _m_h5_tk=baseline_9999999999999"


def dialog_data(url=None):
    if url is None:
        url = "https://passport.goofish.com/login_token/login.do?" + urlencode({
            "token": TOKEN, "confirm": "true", "subFlow": "DIALOG_CHECK_LOGIN_RPC",
            "nextCode": "0018", "bizScene": "qrcode",
        })
    return {
        "qrCodeStatus": "CONFIRMED", "dialogAction": "keepLoginConfirm", "st": "not-the-login-token",
        "feedbackPayload": {"dynamicUrl": {"dialogConfirmLoginUrl": url}},
    }


class DialogSession(fixtures.FakeSession):
    def request(self, method, url, **kwargs):
        if url == xianyu_login.QUERY_URL:
            self.calls.append((method, url, kwargs))
            return fixtures.Response(url, {"content": {"success": True, "data": dialog_data()}})
        response = super().request(method, url, **kwargs)
        if url == xianyu_login.LOGIN_URL:
            self.cookies.values.append(fixtures.cookie("havana_lgc_exp", str(int((time.time() + 2592000) * 1000))))
            if kwargs["params"]["confirm"] == "true":
                self.cookies.values.append(fixtures.cookie("havana_lgc2_77", "long-login-contract"))
            return fixtures.Response(url, {"content": {"success": True, "data": {
                "processFinished": True, "resultCode": 100,
            }}})
        return response


def jar(now):
    result = requests.cookies.RequestsCookieJar()
    for name, value, domain, http_only in [
        ("unb", "123456", ".goofish.com", False),
        ("cookie2", "current-session", ".goofish.com", True),
        ("_m_h5_tk", "current_9999999999999", ".goofish.com", False),
        ("havana_lgc_exp", str(int((now + 2592000) * 1000)), ".goofish.com", False),
        ("havana_lgc2_77", "long-contract", ".goofish.com", True),
        ("XSRF-TOKEN", "passport-only", "passport.goofish.com", True),
        ("other", "outside", ".example.com", False),
    ]:
        result.set_cookie(requests.cookies.create_cookie(
            name, value, domain=domain, path="/", secure=True,
            rest={"HttpOnly": None} if http_only else {},
        ))
    return result


class KeepLoginTests(unittest.TestCase):
    def manager(self):
        clock = fixtures.Clock()
        session = DialogSession()
        manager = fixtures.manager(clock, [session])
        self.addCleanup(manager.shutdown)
        return manager, session, clock

    def test_direct_completion_offers_the_separate_save_setting(self):
        clock = fixtures.Clock()

        class DirectSession(fixtures.FakeSession):
            def request(self, method, url, **kwargs):
                if url != xianyu_login.QUERY_URL:
                    return super().request(method, url, **kwargs)
                self.calls.append((method, url, kwargs))
                self.cookies.values.extend([
                    fixtures.cookie("unb", "123456"), fixtures.cookie("cookie2", "direct-contract"),
                    fixtures.cookie("sgcookie", "direct-cookie-contract"),
                ])
                return fixtures.Response(url, {"content": {"success": True, "data": {
                    "qrCodeStatus": "CONFIRMED", "processFinished": True, "resultCode": 100,
                    "loginResult": "success", "st": "direct-finished-result-not-confirmation-token",
                }}})

        session = DirectSession()
        manager = fixtures.manager(clock, [session])
        self.addCleanup(manager.shutdown)
        login_id = manager.start(10)["login_id"]
        result = manager.poll(10, login_id)
        self.assertEqual(result["status"], "keep_login")
        self.assertFalse(any(url == xianyu_login.LOGIN_URL for _, url, _ in session.calls))
        manager.confirm_keep_login(10, login_id, False)
        header = manager.begin_consume(10, login_id)
        self.assertNotIn("havana_lgc_exp", header)
        self.assertIn("unb=123456", header)

    def test_save_setting_can_enable_a_session_that_was_not_previously_long_login(self):
        clock = fixtures.Clock()
        session = fixtures.FakeSession(["CONFIRMED"])
        request = session.request

        def settings(method, url, **kwargs):
            if url == xianyu_login.SET_LOGIN_SETTINGS_URL:
                session.calls.append((method, url, kwargs))
                self.assertEqual(kwargs["data"], {"status": "0"})
                session.cookies.values.extend([
                    fixtures.cookie("havana_lgc_exp", str(int((time.time() + 2592000) * 1000))),
                    fixtures.cookie("havana_lgc2_77", "long-login-contract"),
                    fixtures.cookie("_hvn_lgc_", "long-login-contract"),
                ])
                return fixtures.Response(url, {"code": 0, "success": True})
            if url == xianyu_login.QUERY_LOGIN_SETTINGS_URL:
                session.calls.append((method, url, kwargs))
                return fixtures.Response(url, {"code": 0, "success": True, "returnValue": {
                    "canOpenLongLogin": True, "hasLongTokenLogin": True,
                }})
            return request(method, url, **kwargs)

        session.request = settings
        manager = fixtures.manager(clock, [session])
        self.addCleanup(manager.shutdown)
        login_id = manager.start(10)["login_id"]
        self.assertEqual(manager.poll(10, login_id)["status"], "keep_login")
        self.assertFalse(any(url == xianyu_login.SET_LOGIN_SETTINGS_URL for _, url, _ in session.calls))
        self.assertEqual(manager.confirm_keep_login(10, login_id, True)["status"], "confirmed")
        header = manager.begin_consume(10, login_id)
        self.assertIn("havana_lgc2_77", header)
        self.assertEqual(sum(url == xianyu_login.SET_LOGIN_SETTINGS_URL for _, url, _ in session.calls), 1)
        self.assertEqual(sum(url == xianyu_login.QUERY_LOGIN_SETTINGS_URL for _, url, _ in session.calls), 1)
        manager.finish_consume(10, login_id, False)
        self.assertEqual(manager.confirm_keep_login(10, login_id, True)["status"], "confirmed")
        self.assertEqual(sum(url == xianyu_login.SET_LOGIN_SETTINGS_URL for _, url, _ in session.calls), 1)

    def test_failed_save_keeps_the_authenticated_short_session_available(self):
        clock = fixtures.Clock()
        session = fixtures.FakeSession(["CONFIRMED"])
        request = session.request
        def reject_save(method, url, **kwargs):
            if url == xianyu_login.SET_LOGIN_SETTINGS_URL:
                session.calls.append((method, url, kwargs))
                return fixtures.Response(url, {"success": False})
            return request(method, url, **kwargs)
        session.request = reject_save
        manager = fixtures.manager(clock, [session])
        self.addCleanup(manager.shutdown)
        login_id = manager.start(10)["login_id"]
        self.assertEqual(manager.poll(10, login_id)["status"], "keep_login")
        with self.assertRaises(xianyu_login.XianyuLoginError):
            manager.confirm_keep_login(10, login_id, True)
        count = len(session.calls)
        self.assertEqual(manager.poll(10, login_id)["status"], "keep_login")
        with self.assertRaises(xianyu_login.XianyuLoginError):
            manager.confirm_keep_login(10, login_id, True)
        self.assertEqual(len(session.calls), count)
        self.assertEqual(manager.confirm_keep_login(10, login_id, False)["status"], "confirmed")
        self.assertIn("unb=123456", manager.begin_consume(10, login_id))
        self.assertEqual(len(session.calls), count)

    def test_official_verification_qr_is_available_only_to_the_correct_login(self):
        manager, session, _clock = self.manager()
        request = session.request
        png = b"\x89PNG\r\n\x1a\nfixture-image"

        def verify(method, url, **kwargs):
            if url == xianyu_login.QUERY_URL:
                session.calls.append((method, url, kwargs))
                return fixtures.Response(url, {"content": {"success": True, "data": {"qrCodeStatus": "VERIFICATION"}}})
            return request(method, url, **kwargs)

        session.request = verify
        session.verification_image = lambda: png
        login_id = manager.start(10)["login_id"]
        value = manager.poll(10, login_id)
        self.assertEqual(value["status"], "verification")
        self.assertEqual(value["expires_in"], 600)
        self.assertEqual(manager.verification_image(10, login_id), png)
        with self.assertRaises(xianyu_login.XianyuLoginError):
            manager.verification_image(11, login_id)
        with self.assertRaises(xianyu_login.XianyuLoginError):
            manager.begin_consume(10, login_id)
        self.assertNotIn("fixture-image", repr(value))

    def test_scanned_status_has_a_five_second_upstream_limit(self):
        clock = fixtures.Clock()
        session = fixtures.FakeSession(["SCANED", "SCANED"])
        manager = xianyu_login.XianyuLoginManager(
            session_factory=lambda: session, qr_factory=fixtures.svg_factory,
            clock=clock, poll_interval_seconds=1, sweep_interval_seconds=0.01,
        )
        self.addCleanup(manager.shutdown)
        login_id = manager.start(10)["login_id"]
        self.assertEqual(manager.poll(10, login_id)["status"], "scanned")
        calls = len(session.calls)
        clock.value += 2
        self.assertEqual(manager.poll(10, login_id)["status"], "scanned")
        self.assertEqual(len(session.calls), calls)
        clock.value += 4
        manager.poll(10, login_id)
        self.assertEqual(len(session.calls), calls + 1)

    def test_diagnostic_summary_contains_no_credentials_or_redirect_url(self):
        summary = response_summary({"content": {"success": True, "data": {
            "qrCodeStatus": "SCANED", "iframeRedirect": True, "token": "credential-secret",
            "iframeRedirectUrl": "https://passport.goofish.com/?token=credential-secret",
            "feedbackPayload": {"dynamicUrl": "credential-secret"},
            "titleMsg": "请完成安全验证，用户 credential-secret",
        }}}, [])
        text = json.dumps(summary)
        self.assertNotIn("credential-secret", text)
        self.assertNotIn("https://", text)
        self.assertEqual(summary["message_category"], "verification")
        self.assertTrue(summary["iframeRedirect"])

    def test_extra_verification_stops_without_following_the_redirect(self):
        manager, session, _clock = self.manager()
        request = session.request

        def verification(method, url, **kwargs):
            if url == xianyu_login.QUERY_URL:
                session.calls.append((method, url, kwargs))
                return fixtures.Response(url, {"content": {"success": True, "data": {
                    "qrCodeStatus": "SCANED", "iframeRedirect": True,
                    "iframeRedirectUrl": "https://passport.goofish.com/private-verification",
                }}})
            return request(method, url, **kwargs)

        session.request = verification
        login_id = manager.start(10)["login_id"]
        result = manager.poll(10, login_id)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "login_verification_required")
        self.assertFalse(any(url.endswith("/private-verification") for _, url, _ in session.calls))

    def test_server_login_context_is_forwarded_to_generation_and_polling(self):
        manager, session, _clock = self.manager()
        login_id = manager.start(10)["login_id"]
        manager.poll(10, login_id)
        generated = next(kwargs for _, url, kwargs in session.calls if url == xianyu_login.GENERATE_URL)
        polled = next(kwargs for _, url, kwargs in session.calls if url == xianyu_login.QUERY_URL)
        for name, expected in [("_csrf_token", "contract-csrf-token"), ("hsiz", "contract-login-context")]:
            self.assertEqual(generated["params"][name], expected)
            self.assertEqual(polled["data"][name], expected)
        self.assertEqual(polled["data"]["isIframe"], "true")
        self.assertEqual(polled["data"]["mainPage"], "false")

    def test_login_html_is_parsed_as_json_without_executing_scripts(self):
        html = "window.viewData = " + json.dumps({"loginFormData": {
            "appName": "xianyu", "fromSite": 77, "mainPage": False,
        }}) + "; arbitraryScript();"
        self.assertEqual(login_form_data(html)["mainPage"], "false")
        for text in ["window.viewData = arbitraryScript();", "no login context"]:
            with self.assertRaises(ValueError):
                login_form_data(text)

    def test_real_response_shape_waits_for_user_choice(self):
        manager, session, _clock = self.manager()
        started = manager.start(10)
        login_id = started["login_id"]
        self.assertEqual(session.calls[0][1], xianyu_login.MINI_LOGIN_URL)
        self.assertEqual(session.calls[0][2]["params"]["notKeepLogin"], "false")
        result = manager.poll(10, login_id)
        self.assertEqual(result["status"], "keep_login")
        self.assertFalse(any(url == xianyu_login.LOGIN_URL for _, url, _ in session.calls))
        calls = len(session.calls)
        self.assertEqual(manager.poll(10, login_id)["status"], "keep_login")
        self.assertEqual(len(session.calls), calls)
        self.assertNotIn(TOKEN, repr(result))
        self.assertEqual(manager.confirm_keep_login(10, login_id, True)["status"], "confirmed")
        confirmation = [kwargs for _, url, kwargs in session.calls if url == xianyu_login.LOGIN_URL]
        self.assertEqual(confirmation[0]["params"]["confirm"], "true")
        header = manager.begin_consume(10, login_id)
        self.assertIn("havana_lgc2_77", header)
        self.assertIn("#LWP-Cookies-2.0", manager.credential_snapshot(10, login_id))
        manager.finish_consume(10, login_id, True)

    def test_declining_uses_false_and_never_adds_long_cookie(self):
        manager, session, _clock = self.manager()
        login_id = manager.start(10)["login_id"]
        manager.poll(10, login_id)
        manager.confirm_keep_login(10, login_id, False)
        header = manager.begin_consume(10, login_id)
        self.assertNotIn("havana_lgc2_77", header)
        confirmation = [kwargs for _, url, kwargs in session.calls if url == xianyu_login.LOGIN_URL]
        self.assertEqual(confirmation[0]["params"]["confirm"], "false")

    def test_confirmation_is_account_scoped_and_expires(self):
        manager, _session, clock = self.manager()
        login_id = manager.start(10)["login_id"]
        manager.poll(10, login_id)
        with self.assertRaises(xianyu_login.XianyuLoginError):
            manager.confirm_keep_login(11, login_id, True)
        clock.value += 91
        with self.assertRaises(xianyu_login.XianyuLoginError):
            manager.confirm_keep_login(10, login_id, True)

    def test_confirmation_requires_completed_result(self):
        manager, session, _clock = self.manager()
        login_id = manager.start(10)["login_id"]
        manager.poll(10, login_id)
        request = session.request

        def incomplete(method, url, **kwargs):
            if url == xianyu_login.LOGIN_URL:
                return fixtures.Response(url, {"content": {"success": True, "data": {"resultCode": 100}}})
            return request(method, url, **kwargs)

        session.request = incomplete
        with self.assertRaises(xianyu_login.XianyuLoginError):
            manager.confirm_keep_login(10, login_id, True)

    def test_only_the_fixed_official_confirmation_is_accepted(self):
        self.assertEqual(keep_login_token(dialog_data()), TOKEN)
        for action in ["keepLoginConfirmDialog", "keepLoginSilentNoticeDialog"]:
            value = dialog_data()
            value["dialogAction"] = action
            self.assertEqual(keep_login_token(value), TOKEN)
        self.assertEqual(keep_login_token({"dialogAction": "keepLoginSilentNoticeDialog"}), "")
        normal = dialog_data()["feedbackPayload"]["dynamicUrl"]["dialogConfirmLoginUrl"]
        for url in [
            normal.replace("passport.goofish.com", "example.com"),
            normal.replace("https://", "http://"),
            normal.replace("/login_token/login.do", "/other"),
            normal + "&token=another-contract-token", normal + "#fragment",
            normal.replace("confirm=true", "confirm=false"),
        ]:
            with self.subTest(url=url.split("?", 1)[0]), self.assertRaises(ValueError):
                keep_login_token(dialog_data(url))


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = time.time()
        (self.root / "cookies.txt").write_text(BASELINE)
        (self.root / "mtop_cookies.json").write_text(json.dumps({"_m_h5_tk": "previous-login-value"}))
        raw = export_snapshot(jar(self.now), BASELINE, authorized_at=self.now)
        (self.root / "passport_cookies.lwp").write_text(raw)
        os.chmod(self.root / "passport_cookies.lwp", 0o600)
        self.storage = PrivateAuthStorage(self.root)
        self.loaded = self.storage.load_cookie_jar()

    def api(self):
        result = XianyuApis()
        result.restore_login_cookies(self.loaded, self.storage)
        return result

    def test_full_cookie_scope_survives_restart_and_ignores_old_short_cache(self):
        api = self.api()
        self.assertEqual(api._cookie_value("_m_h5_tk"), "current_9999999999999")
        self.assertNotIn("XSRF-TOKEN", api.cookie_header_snapshot())
        self.assertEqual(api._cookie_value("XSRF-TOKEN", "https://passport.goofish.com/"), "passport-only")
        self.assertNotIn("other=", api.cookie_header_snapshot())
        self.storage.persist_session_cookies(api.session.cookies)
        restarted = PrivateAuthStorage(self.root)
        restored = restarted.load_cookie_jar()
        current = next(cookie for cookie in restored if cookie.name == "havana_lgc2_77")
        self.assertTrue(current.has_nonstandard_attr("HttpOnly"))
        self.assertEqual(current.domain, ".goofish.com")
        self.assertEqual((self.root / "cookies.txt").read_text(), BASELINE)

    def test_backend_sync_reads_latest_runtime_cookie(self):
        api = self.api()
        api.session.cookies.set("_m_h5_tk", "latest_9999999999999", domain=".goofish.com", path="/")
        self.storage.persist_session_cookies(api.session.cookies)
        header = latest_cookie_header((self.root / "passport_cookies.lwp").read_text(), BASELINE)
        self.assertIn("_m_h5_tk=latest_", header)
        self.assertNotIn("passport-only", header)

    def test_replacement_fences_previous_writer(self):
        (self.root / "cookies.txt").write_text(BASELINE + "; replaced=yes")
        with self.assertRaises(RuntimeError):
            self.storage.persist_session_cookies(self.loaded)
        self.assertIsNone(PrivateAuthStorage(self.root).load_cookie_jar())

    def test_renewal_has_no_network_until_due_then_only_one_daily_attempt(self):
        api = self.api()
        clock = [self.now]
        api._passport_renewal.clock = lambda: clock[0]
        calls = []

        def post(url, **kwargs):
            calls.append((url, kwargs))
            return SimpleNamespace(status_code=200), {"content": {"success": True, "data": {
                "processFinished": True, "resultCode": 100,
            }}}

        api._post_json = post
        self.assertFalse(api._renew_login())
        self.assertEqual(calls, [])
        clock[0] += FIRST_ATTEMPT_DELAY + 1
        self.assertTrue(api._renew_login())
        self.assertFalse(api._renew_login(recovery=True))
        self.assertEqual(len(calls), 1)
        restarted = PrivateAuthStorage(self.root)
        restored = restarted.load_cookie_jar()
        api.restore_login_cookies(restored, restarted)
        api._passport_renewal.clock = lambda: clock[0]
        self.assertFalse(api._renew_login(recovery=True))
        self.assertEqual(len(calls), 1)
        clock[0] += MIN_ATTEMPT_INTERVAL
        self.assertTrue(api._renew_login())
        self.assertEqual(len(calls), 2)

    def test_platform_cooldown_can_require_more_than_a_day(self):
        api = self.api()
        api.session.cookies.set("sdkSilent", str(int((self.now + 172800) * 1000)),
                                domain=".goofish.com", path="/", rest={})
        api._passport_renewal.clock = lambda: self.now + FIRST_ATTEMPT_DELAY + 1
        with patch.object(api, "_post_json", side_effect=AssertionError("No renewal request allowed")):
            self.assertFalse(api._renew_login(recovery=True))

    def test_outer_success_does_not_count_as_finished_renewal(self):
        api = self.api()
        api._passport_renewal.clock = lambda: self.now + FIRST_ATTEMPT_DELAY + 1
        api._post_json = lambda *args, **kwargs: (
            SimpleNamespace(status_code=200), {"content": {"success": True, "data": {"resultCode": 100}}},
        )
        self.assertFalse(api._renew_login())
        self.assertEqual(self.storage.load_renewal_state()["result"], "not_confirmed")
        self.assertFalse(api._renew_login(recovery=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
