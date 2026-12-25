#!/usr/bin/env python3
"""Offline #61 contract for shared OpenAI Chat connections and customer text."""

from __future__ import annotations

import base64
import http.client
import json
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from ai_customer_service import AIService, AIServiceError, empty_store_config  # noqa: E402
from user_ai_connection import UserAIConnections  # noqa: E402


SCOPE = (1, 11, "shop-reasoning")
CONFIG = {
    "provider": "openai_chat_completions",
    "base_url": "https://models.example.test/v1",
    "model": "synthetic-reasoner",
    "api_key": "synthetic-contract-key",
    "expected_revision": 0,
}
PRIVATE = "仅供推理的内部文字"
PARTIAL = "截断内容禁止展示"


def chat(content, finish="stop", **fields):
    message = {"role": "assistant", "content": content, **fields}
    return {"choices": [{"index": 0, "finish_reason": finish, "message": message}]}


def decision(text):
    return json.dumps({"decision": "reply", "reply": text, "reason_code": "answered"}, ensure_ascii=False)


class OpenAIHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, self.headers, payload))
        if not self.server.responses:
            self.send_error(400, "Unexpected extra request")
            return
        value = self.server.responses.pop(0)
        if value == 'slow-response':
            self.send_response(200)
            self.send_header('Content-Length', '60')
            self.end_headers()
            try:
                for _ in range(60):
                    self.wfile.write(b' ')
                    self.wfile.flush()
                    time.sleep(0.04)
            except OSError:
                pass  # The client closes the socket at its total deadline.
            return
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class ReasoningContract(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="ai-reasoning-contract-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        con = sqlite3.connect(root / "control.sqlite")
        self.addCleanup(con.close)
        con.row_factory = sqlite3.Row
        con.executescript("""
            CREATE TABLE users (id INTEGER PRIMARY KEY, disabled_at REAL);
            INSERT INTO users(id) VALUES (1);
        """)
        self.server = HTTPServer(("127.0.0.1", 0), OpenAIHandler)
        self.addCleanup(self.server.server_close)
        self.server.calls = []
        self.server.responses = []
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

        self.ai = AIService(
            root / "tenants",
            environ={"SAAS_AI_MASTER_KEY": base64.b64encode(b"r" * 32).decode("ascii")},
            resolver=self.resolve_fixture,
            requester=self.post_loopback,
        )
        self.shared = UserAIConnections(SimpleNamespace(con=con, _lock=threading.RLock()), self.ai)
        self.ai.user_connections = self.shared

    def resolve_fixture(self, host, port, type=None):
        # Synthetic DNS for normal target validation. The transport only dials the local fixture.
        self.assertEqual((host, port, type), ("models.example.test", 443, socket.SOCK_STREAM))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def post_loopback(self, url, api_key, payload, headers):
        self.assertEqual(url, CONFIG["base_url"] + "/chat/completions")
        self.assertEqual(api_key, CONFIG["api_key"])
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)) as client:
            client.request("POST", urlsplit(url).path, json.dumps(payload).encode(), headers)
            response = client.getresponse()
            return response.status, response.read()

    def check_retry(self, invoke, first, second, initial_budget, user_text=None):
        self.server.calls.clear()
        self.server.responses = [first, second]
        try:
            result = invoke()
        except AIServiceError as exc:
            budgets = [body.get("max_tokens") for _, _, body in self.server.calls]
            self.fail(f"{exc.code} after HTTP budgets {budgets}, expected [{initial_budget}, 16384] and success")
        calls = self.server.calls
        self.assertEqual([body.get("max_tokens") for _, _, body in calls], [initial_budget, 16384])
        self.assertEqual(self.server.responses, [])
        for path, headers, body in calls:
            self.assertEqual(path, "/v1/chat/completions")
            self.assertEqual(headers.get("Authorization"), "Bearer " + CONFIG["api_key"])
            self.assertEqual(body["model"], CONFIG["model"])
            self.assertNotIn("max_completion_tokens", body)
            self.assertEqual(body["messages"][-1]["role"], "user")
            if user_text is not None:
                self.assertIn(user_text, body["messages"][-1]["content"])
        self.assertEqual(calls[0][2]["messages"], calls[1][2]["messages"])
        self.assertEqual(calls[0][1]["x-opencode-session"], calls[1][1]["x-opencode-session"])
        public = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(PRIVATE, public)
        self.assertNotIn(PARTIAL, public)
        return result

    def test_trickling_response_cannot_extend_the_total_deadline(self):
        service = AIService(self.ai.storage.root, environ={'SAAS_AI_ALLOW_OLLAMA_LOCAL':'1'})
        self.server.responses = ['slow-response']
        start = time.monotonic()
        with self.assertRaises(AIServiceError) as caught:
            service._request_json('ollama_chat', f'http://127.0.0.1:{self.server.server_port}/api',
                                  'offline', '', {'messages':[{'role':'user','content':'test'}]}, timeout=0.35)
        self.assertEqual(caught.exception.code, 'timeout')
        self.assertLess(time.monotonic()-start, 1.8)
        self.assertEqual(len(self.server.calls), 1)

    def test_shared_connection(self):
        for cause, first in (
            ("reasoning_only", chat("", reasoning_content=PRIVATE)),
            ("no_finish_reason", {"choices":[{"message":{"content":"", "reasoning":PRIVATE}}]}),
            ("empty", chat("  ")),
            ("length", chat("", "length")),
        ):
            with self.subTest(cause=cause):
                tested = self.check_retry(lambda: self.shared.test(1, **CONFIG), first, chat("OK"), 4096)
                self.assertIs(tested["ok"], True)
                self.assertEqual(tested["status"], "verified")
                self.assertTrue(tested["verification_token"])
                self.assertFalse(self.shared.initialized(1))

    def test_customer_text(self):
        # A clean probe keeps the business cases independently runnable if probe retry regresses.
        self.server.responses = [chat("OK")]
        tested = self.shared.test(1, **CONFIG)
        saved = self.shared.save(1, **CONFIG, verification_token=tested["verification_token"], confirm=True)
        self.assertEqual(saved["connection_status"], "verified")
        self.ai.save_config(
            *SCOPE, action="publish", expected_revision=0,
            config={**empty_store_config(), "enabled": True, "store_content": "本店出售蓝色笔记本，每本八十页。"},
        )
        product = {"id": "1001", "title": "蓝色笔记本", "price": 12}
        self.ai._write_root_json(SCOPE, "shop_snapshot.json", {"products": [product]})
        source = "每本八十页，封面为蓝色。"
        for name, invoke, prompt, answer in (
            ("preview", lambda: self.ai.preview(*SCOPE, buyer_message="封面是什么颜色？"),
             "封面是什么颜色？", "封面是蓝色的。"),
            ("reply", lambda: self.ai.reply(*SCOPE, message="一本有多少页？"),
             "一本有多少页？", "每本有八十页。"),
            ("knowledge", lambda: self.ai.extract_knowledge(*SCOPE, "1001", source),
             source, "蓝色封面的笔记本，每本八十页。"),
        ):
            encode = str if name == "knowledge" else decision
            # A syntactically usable reply must still be rejected when marked as truncated.
            for cause, first in (
                ("reasoning_only", chat("", reasoning_content=PRIVATE)),
                ("length", chat(encode(PARTIAL), "length")),
            ):
                with self.subTest(operation=name, cause=cause):
                    second = chat(f"<think>{PRIVATE}</think>" + encode(answer), reasoning_content=PRIVATE)
                    result = self.check_retry(invoke, first, second, 8192, prompt)
                    if name == "knowledge":
                        self.assertEqual(result, {"content": answer, "saved": False})
                    else:
                        self.assertEqual(result["decision"], "reply")
                        self.assertEqual(result["reply"], answer)
                        if name == "preview":
                            self.assertIs(result["sent"], False)

        with self.subTest(operation="reply", cause="retry_also_truncated"):
            truncated = chat(decision(PARTIAL), "length", reasoning_content=PRIVATE)
            result = self.check_retry(lambda: self.ai.reply(*SCOPE, message="还有其他颜色吗？"),
                                      truncated, truncated, 8192, "还有其他颜色吗？")
            self.assertEqual(result["decision"], "no_reply")
            self.assertEqual(result["reply"], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
