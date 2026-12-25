#!/usr/bin/env python3
"""Offline model profiles, routing, usage, and browser integration against SQLite."""

import base64
import json
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "backend"))

from ai_customer_service import AIService, AIServiceError  # noqa: E402
from ai_provider_adapters import provider_token_usage  # noqa: E402
from model_profiles import router  # noqa: E402
from user_ai_connection import UserAIConnections  # noqa: E402

PATH = "/api/settings/ai/model-profiles"
SCOPE = (1, 11, "shop-a")
MESSAGES = [{"role": "user", "content": "private-customer-text"}]
CHAT = "openai_chat_completions"
KEY = "synthetic-contract-secret"
OK = {"choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}]}
TRUNCATED = {"choices": [{"message": {"content": "partial"}, "finish_reason": "length"}],
             "usage": {"prompt_tokens": 11, "completion_tokens": 30}}


class Profiles(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        con = sqlite3.connect(Path(temp.name) / "control.db", check_same_thread=False)
        self.addCleanup(con.close)
        con.row_factory = sqlite3.Row
        con.executescript("""
            CREATE TABLE users (id INTEGER PRIMARY KEY, disabled_at REAL);
            INSERT INTO users VALUES (1,NULL), (2,NULL);
        """)
        self.db = SimpleNamespace(con=con, _lock=threading.RLock())
        self.calls, self.audit = [], []
        self.uid, self.allowed = 1, True
        self.ai = AIService(Path(temp.name) / "tenants", environ={
            "SAAS_AI_MASTER_KEY": base64.b64encode(b"p" * 32).decode(),
        }, resolver=lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
            requester=self.request)
        block = patch.object(self.ai, "_request_pinned", side_effect=AssertionError("network forbidden"))
        block.start()
        self.addCleanup(block.stop)
        self.shared = self.ai.user_connections = UserAIConnections(self.db, self.ai)
        self.answer = lambda model: {"message": {"content": "OK"}} if model == "local" else OK

        def authorize(user, permission):
            self.assertEqual(permission, "automation.ai")
            if not self.allowed:
                raise HTTPException(403)

        def fail(error):
            raise HTTPException(error.status_code, detail={"code": error.code, "message": str(error)})

        ctx = SimpleNamespace(db=self.db, ai_service=self.ai,
                              Auth=SimpleNamespace(current_user=lambda: {"id": self.uid}),
                              _raise_ai_error=fail, _require_permission=authorize,
                              _audit=lambda event, request, **kw: self.audit.append((event, kw)))
        api = FastAPI()
        api.include_router(router(ctx))
        self.client = TestClient(api)
        self.addCleanup(self.client.close)
        self.store = self.ai.model_profiles

    def request(self, url, key, payload, headers):
        self.assertFalse(self.db.con.in_transaction)
        self.assertFalse(self.db._lock._is_owned())
        self.calls.append((payload, key, headers))
        return self.answer(payload["model"])

    def save(self, model="first", key=KEY):
        candidate = dict(provider="ollama_chat" if model == "local" else CHAT,
                         base_url="https://model.example.test", model=model, api_key=key,
                         expected_revision=self.shared.revision(self.uid))
        token = self.shared.test(self.uid, **candidate)["verification_token"]
        return self.shared.save(self.uid, **candidate, verification_token=token, confirm=True)

    def state(self):
        response = self.client.get(PATH)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def mutate(self, action, status=200, **fields):
        method, url = {"backup": ("POST", PATH), "delete": ("DELETE", PATH),
                       "primary": ("PUT", PATH + "/primary"), "secondary": ("PUT", PATH + "/secondary")}[action]
        data = self.state()
        body = {"confirm": True, "expected_revision": data["revision"], "expected_version": data["version"], **fields}
        response = self.client.request(method, url, json=body)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def pair(self):
        self.save("deepseek-v4-flash", "backup-credential")
        self.mutate("backup", name="备用")
        self.other = self.state()["primary_id"]
        self.save("first")
        self.assertIsNone(self.state()["primary_id"])
        self.mutate("backup", name="日常")
        self.mutate("secondary", profile_id=self.other)
        self.calls.clear()

    def chat(self):
        return self.ai._chat(SCOPE, MESSAGES)

    def test_owner_permissions_immutable_snapshots_tombstone_and_revisions(self):
        self.allowed = False
        self.assertEqual(self.client.get(PATH).status_code, 403)
        self.allowed = True
        self.mutate("backup", 503, name="未配置")
        self.assertFalse(self.shared.initialized(1))
        first = self.save()
        self.mutate("backup", 422, name="X", user_id=2)
        self.mutate("backup", 422, name="X", api_key="injected")
        self.mutate("backup", 409, name="X", confirm=False)
        self.mutate("backup", 409, name="X", expected_revision=0)
        self.mutate("backup", name="A")
        with patch.object(self.ai, "_master_keys", side_effect=AssertionError("no decryption on GET")):
            listing = self.state()
        pid = listing["primary_id"]
        self.assertEqual(listing["usage"]["responses"], 0)
        serialized = json.dumps([listing, self.audit])
        for private in (KEY, "api_key", "ciphertext", "nonce", "base_url", "model.example.test"):
            self.assertNotIn(private, serialized)
        row = self.db.con.execute("SELECT * FROM user_ai_profiles").fetchone()
        self.assertNotIn(KEY.encode(), row["ciphertext"])
        self.assertEqual(len(row["nonce"]), 12)
        self.mutate("secondary", 409, profile_id=pid)
        self.mutate("delete", 409, profile_id=pid, expected_version=0)
        self.uid = 2
        self.assertEqual(self.state()["profiles"], [])
        for action in ("primary", "secondary", "delete"):
            self.mutate(action, 404, profile_id=pid)
        self.assertFalse(self.shared.initialized(2))
        self.uid = 1
        self.shared.delete(1, expected_revision=first["revision"], confirm=True)
        self.assertIsNone(self.state()["primary_id"])
        with self.assertRaisesRegex(AIServiceError, "尚未配置"):
            self.chat()
        self.mutate("primary", 409, profile_id=pid, expected_revision=1)
        self.mutate("primary", profile_id=pid)
        self.assertEqual(self.shared.runtime(1)["api_key"], KEY)
        self.assertEqual(self.shared.read(1)["key_revision"], 3)
        self.assertEqual(self.shared.revision(1), 3)
        self.mutate("delete", profile_id=pid)
        self.assertEqual(self.shared.runtime(1)["api_key"], KEY)
        self.assertEqual(self.state()["profiles"], [])
        with self.db.con:
            self.db.con.execute("UPDATE users SET disabled_at=1 WHERE id=1")
        self.assertEqual(self.client.get(PATH).status_code, 404)

    def test_keyless_integrity_and_activation_rollback(self):
        self.save("local", "")
        self.mutate("backup", name="local")
        pid = self.state()["primary_id"]
        self.save()
        self.db.con.execute("CREATE TRIGGER refuse BEFORE UPDATE ON user_ai_routing BEGIN SELECT RAISE(ABORT, 'test'); END")
        self.mutate("primary", 503, profile_id=pid)
        self.assertEqual(self.shared.runtime(1)["api_key"], KEY)
        self.assertEqual(self.shared.revision(1), 2)
        self.db.con.execute("DROP TRIGGER refuse")
        self.mutate("primary", profile_id=pid)
        self.assertEqual(self.shared.runtime(1)["api_key"], "")
        with self.db.con:
            self.db.con.execute("UPDATE user_ai_profiles SET model='tampered'")
        result = self.mutate("primary", 503, profile_id=pid)
        self.assertEqual(result["detail"]["code"], "credential_unavailable")
        self.assertEqual(self.shared.revision(1), 3)

    def test_only_transient_text_failures_switch_once(self):
        self.pair()
        for status in (408, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.calls.clear()
                self.answer = lambda model: (status, {}) if model == "first" else OK
                self.assertEqual(self.chat(), "OK")
                self.assertEqual([item[1] for item in self.calls], [KEY, "backup-credential"])
                self.assertEqual(self.calls[0][0]["messages"], self.calls[1][0]["messages"])
                self.assertEqual(self.calls[0][2]["x-opencode-session"], self.calls[1][2]["x-opencode-session"])
                self.assertEqual(self.calls[1][0]["thinking"], {"type": "disabled"})
                self.assertEqual(self.shared.runtime(1)["model"], "first")
        self.calls.clear()
        self.answer = lambda model: (503, {})
        with self.assertRaises(AIServiceError):
            self.chat()
        self.assertEqual(len(self.calls), 2)
        for result in [(code, {}) for code in (302, 400, 401, 403, 404, 413, 422, 501)] + [{}, {"error": {}}]:
            self.calls.clear()
            self.answer = lambda model: result
            with self.assertRaises(AIServiceError):
                self.chat()
            self.assertEqual(len(self.calls), 1)
        self.calls.clear()
        self.answer = lambda model: TRUNCATED
        with self.assertRaises(AIServiceError) as error:
            self.chat()
        self.assertEqual(error.exception.code, "output_truncated")
        self.assertEqual([item[0]["max_tokens"] for item in self.calls], [8192, 16384])
        self.assertEqual([item[1] for item in self.calls], [KEY, KEY])
        self.calls.clear()
        self.ai.resolver = lambda *args, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with self.assertRaises(AIServiceError) as error:
            self.chat()
        self.assertEqual(error.exception.code, "address_unsafe")
        self.assertFalse(self.calls)

    def test_truncated_then_unavailable_never_sends_a_third_request(self):
        self.pair()
        self.calls.clear()
        self.answer = lambda model: TRUNCATED if len(self.calls) == 1 else (503, {})
        with self.assertRaises(AIServiceError) as raised:
            self.chat()
        self.assertEqual(raised.exception.code, 'service_unavailable')
        self.assertEqual([call[1] for call in self.calls], [KEY, KEY])

    def test_probes_agent_and_forwarder_are_single_destination(self):
        self.pair()
        self.answer = lambda model: (503, {})
        tools = [{"name": "save_note", "description": "保存", "parameters": {
            "type": "object", "properties": {}, "required": [], "additionalProperties": False}}]
        for operation in (self.save, lambda: self.ai.agent_turn(*SCOPE, MESSAGES, tools),
                          lambda: self.ai.forward_payload(*SCOPE, {"messages": MESSAGES})):
            self.calls.clear()
            with self.assertRaises(AIServiceError):
                operation()
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(self.calls[0][1], KEY)
        self.answer = lambda model: {**OK, "usage": {"total_tokens": 42}}
        self.ai.agent_turn(*SCOPE, MESSAGES, tools)
        self.ai.forward_payload(*SCOPE, {"messages": MESSAGES})
        self.assertEqual(self.state()["usage"]["total_tokens"], 84)

    def test_stale_retries_and_late_secondary_results_are_discarded(self):
        self.pair()
        for failure in ((429, {}), TRUNCATED):
            def disable(model):
                self.mutate("secondary", profile_id=None)
                return failure
            self.answer = disable
            self.calls.clear()
            with self.assertRaises(AIServiceError) as raised:
                self.chat()
            self.assertEqual(raised.exception.code, "revision_conflict")
            self.assertEqual(len(self.calls), 1)
            self.mutate("secondary", profile_id=self.other)

        def delete_during_fallback(model):
            if model == "first":
                raise TimeoutError()
            self.mutate("delete", profile_id=self.other)
            return OK
        self.answer = delete_during_fallback
        with self.assertRaises(AIServiceError) as raised:
            self.chat()
        self.assertEqual(raised.exception.code, "revision_conflict")
        self.assertIsNone(self.state()["secondary_id"])

    def test_unified_save_and_clear_detach_the_previous_secondary(self):
        self.pair()
        self.save("replacement")
        self.assertIsNone(self.state()["secondary_id"])
        self.mutate("secondary", profile_id=self.other)
        self.calls.clear()

        def clear(model):
            self.shared.delete(1, expected_revision=3, confirm=True)
            return (503, {})
        self.answer = clear
        with self.assertRaises(AIServiceError) as raised:
            self.chat()
        self.assertEqual(raised.exception.code, "revision_conflict")
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.state()["secondary_id"])

    def test_real_usage_and_missing_counts_are_isolated_and_aggregated(self):
        self.pair()
        self.chat()
        self.chat()
        self.assertIsNone(self.state()["usage"]["total_tokens"])
        sequence = iter([TRUNCATED, {**OK, "usage": {"prompt_tokens": 7, "completion_tokens": 5}},
                         (429, {}), {**OK, "usage": {"total_tokens": 8}}, OK])
        self.answer = lambda model: next(sequence)
        self.chat()
        self.chat()
        self.chat()
        usage = self.state()["usage"]
        self.assertEqual((usage["responses"], usage["reported"], usage["fallback_responses"]), (6, 3, 1))
        self.assertEqual((usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]), (18, 35, 61))
        self.assertEqual(usage["models"][1]["model"], "deepseek-v4-flash")
        self.assertIsNone(usage["models"][1]["input_tokens"])
        self.assertNotIn("private-customer-text", "".join(self.db.con.iterdump()))
        self.assertNotIn(KEY, "".join(self.db.con.iterdump()))
        self.uid = 2
        self.assertEqual(self.state()["usage"]["responses"], 0)

    def test_native_counters(self):
        fixtures = [
            (CHAT, {"usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5}}, (4, 1, 5)),
            ("openai_responses", {"usage": {"input_tokens": 0, "output_tokens": 1}}, (0, 1, 1)),
            ("anthropic_messages", {"usage": {"input_tokens": 2, "output_tokens": 3,
                "cache_creation_input_tokens": 4, "cache_read_input_tokens": 5}}, (11, 3, 14)),
            ("google_gemini", {"usageMetadata": {"promptTokenCount": 6, "candidatesTokenCount": 2,
                "totalTokenCount": 12, "thoughtsTokenCount": 4}}, (6, 2, 12)),
            ("ollama_chat", {"prompt_eval_count": 9, "eval_count": 4}, (9, 4, 13)),
            (CHAT, {"usage": {"prompt_tokens": True, "completion_tokens": "20", "total_tokens": -1}}, (None, None, None)),
            (CHAT, {"usage": {"prompt_tokens": 2**80, "completion_tokens": 1.1}}, (None, None, None)),
        ]
        for provider, body, expected in fixtures:
            self.assertEqual(tuple(provider_token_usage(provider, body).values()), expected)

    def test_browser_mount_and_actions(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("optional offline browser requires Playwright")
        self.save("first")
        self.chat()
        assets = ROOT / "frontend" / "assets"
        errors = []

        def scoped_api(path, options):
            self.assertTrue(path.startswith(PATH))
            response = self.client.request(options.get("method", "GET"), path, content=options.get("body"),
                                           headers={"Content-Type": "application/json"})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        with sync_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).exists():
                self.skipTest("no local Chromium")
            browser = playwright.chromium.launch()
            page = browser.new_page(offline=True, viewport={"width": 360, "height": 850})
            page.set_default_timeout(4000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("dialog", lambda dialog: dialog.accept())
            page.set_content('<div id="root"></div>')
            page.add_style_tag(path=assets / "app.css")
            page.add_style_tag(path=assets / "model-profiles.css")
            page.add_script_tag(path=assets / "model-profiles.js")
            page.expose_function("api", scoped_api)
            page.evaluate("""() => {
                window.refreshed = 0;
                window.cleanup = ModelProfiles.mount(document.querySelector('#root'), {
                    api, valid: () => true, toast: () => {}, refresh: async () => { refreshed++; }
                });
            }""")
            page.get_by_label("方案名称").fill("<img src=x>方案")
            page.get_by_role("button", name="备份当前连接").click()
            page.get_by_text("删除备份").wait_for()
            self.assertFalse(page.locator("#root img").count())
            self.save("new-model", "another-key")
            page.get_by_text("刷新方案与用量").click()
            page.get_by_text("设为备用").click()
            page.get_by_text("关闭备用").wait_for()
            self.assertTrue(self.state()["secondary_id"])
            self.assertTrue(page.evaluate("document.body.scrollWidth <= innerWidth"))
            page.get_by_text("设为主模型").click()
            page.wait_for_function("refreshed === 1 && document.querySelector('.model-profiles').getAttribute('aria-busy') === 'false'")
            self.assertEqual(self.shared.runtime(1)["model"], "first")
            page.get_by_text("删除备份").click()
            page.get_by_role("button", name="备份当前连接").wait_for()
            self.assertFalse(self.state()["profiles"])
            page.evaluate("""() => {
                cleanup();
                const stop = ModelProfiles.mount(document.querySelector('#root'), {
                    api: () => new Promise(resolve => { window.finish = resolve; }), valid: () => true
                });
                stop(); finish({});
            }""")
            self.assertEqual(page.locator("#root").inner_text(), "")
            self.assertFalse(errors)
            browser.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
