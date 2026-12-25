#!/usr/bin/env python3
"""Offline contracts for supported AI provider request and response adapters."""

from __future__ import annotations

import base64
import json
import socket
import ssl
import tempfile
from pathlib import Path
import sys
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import ai_customer_service as ai_service_module  # noqa: E402
from ai_customer_service import AIService, AIServiceError  # noqa: E402
from ai_provider_adapters import (  # noqa: E402
    ProviderAdapterError,
    TEXT_MAX_TOKENS,
    build_request,
    normalize_base_url,
    normalize_provider,
    parse_response,
    provider_catalog,
)


MESSAGES = [
    {"role": "system", "content": "准确回答。"},
    {"role": "user", "content": "你好"},
    {"role": "assistant", "content": "你好。"},
    {"role": "user", "content": "怎么使用？"},
]


def assert_adapter_shapes() -> None:
    providers = {item["code"] for item in provider_catalog()}
    assert providers == {
        "openai_chat_completions",
        "openai_responses",
        "anthropic_messages",
        "google_gemini",
        "ollama_chat",
    }
    assert normalize_provider("gemini_generate_content") == "google_gemini"

    openai_chat = build_request(
        "openai_chat_completions", "https://example.com/v1", "vendor/model", "secret-chat",
        {"messages": MESSAGES, "max_tokens": 40, "temperature": 0.2},
    )
    assert openai_chat["url"] == "https://example.com/v1/chat/completions"
    assert openai_chat["headers"]["Authorization"] == "Bearer secret-chat"
    assert openai_chat["payload"]["messages"] == MESSAGES
    assert openai_chat["payload"]["messages"][-1] == {"role": "user", "content": "怎么使用？"}
    assert parse_response("openai_chat_completions", {"choices": [{"message": {"content": "openai-chat"}}]})["choices"][0]["message"]["content"] == "openai-chat"

    openai_responses = build_request(
        "openai_responses", "https://api.openai.com/v1", "gpt-test", "secret-responses",
        {"messages": MESSAGES, "max_tokens": 40, "reasoning_effort": "low"},
    )
    assert openai_responses["url"] == "https://api.openai.com/v1/responses"
    assert openai_responses["headers"]["Authorization"] == "Bearer secret-responses"
    assert openai_responses["payload"]["input"] == MESSAGES
    assert openai_responses["payload"]["input"][-1] == {"role": "user", "content": "怎么使用？"}
    assert openai_responses["payload"]["max_output_tokens"] == 40
    assert openai_responses["payload"]["reasoning"] == {"effort": "low"}
    assert parse_response("openai_responses", {"output_text": "openai-responses"})["choices"][0]["message"]["content"] == "openai-responses"
    raw_responses = {
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "raw-response"}],
            }
        ]
    }
    assert parse_response("openai_responses", raw_responses)["choices"][0]["message"]["content"] == "raw-response"
    compatible_responses = {"choices": [{"message": {"role": "assistant", "content": "compatible-response"}}]}
    assert parse_response("openai_responses", compatible_responses)["choices"][0]["message"]["content"] == "compatible-response"

    anthropic = build_request(
        "anthropic_messages", "https://api.anthropic.com/v1", "claude-model", "secret",
        {"messages": MESSAGES, "max_tokens": 40},
    )
    assert anthropic["url"] == "https://api.anthropic.com/v1/messages"
    assert anthropic["headers"]["x-api-key"] == "secret"
    assert anthropic["headers"]["anthropic-version"] == "2023-06-01"
    assert anthropic["payload"]["system"] == "准确回答。"
    assert all(item["role"] != "system" for item in anthropic["payload"]["messages"])
    assert anthropic["payload"]["messages"][-1] == {"role": "user", "content": "怎么使用？"}
    assert parse_response("anthropic_messages", {"content": [{"type": "text", "text": "anthropic"}]})["choices"][0]["message"]["content"] == "anthropic"

    gemini = build_request(
        "google_gemini", "https://generativelanguage.googleapis.com/v1beta", "gemini-test", "secret",
        {"messages": MESSAGES, "max_tokens": 40},
    )
    assert gemini["url"].endswith("/v1beta/models/gemini-test:generateContent")
    assert gemini["headers"]["x-goog-api-key"] == "secret"
    assert gemini["payload"]["systemInstruction"]["parts"][0]["text"] == "准确回答。"
    assert {item["role"] for item in gemini["payload"]["contents"]} == {"user", "model"}
    assert gemini["payload"]["contents"][-1] == {"role": "user", "parts": [{"text": "怎么使用？"}]}
    assert parse_response("google_gemini", {"candidates": [{"content": {"parts": [{"text": "gemini"}]}}]})["choices"][0]["message"]["content"] == "gemini"

    ollama = build_request(
        "ollama_chat", "https://ollama.example/api", "qwen2.5:7b", "",
        {"messages": MESSAGES, "max_tokens": 40},
    )
    assert ollama["url"] == "https://ollama.example/api/chat"
    assert "Authorization" not in ollama["headers"]
    assert ollama["payload"]["options"]["num_predict"] == 40
    assert ollama["payload"]["messages"][-1] == {"role": "user", "content": "怎么使用？"}
    assert parse_response("ollama_chat", {"message": {"role": "assistant", "content": "ollama"}})["choices"][0]["message"]["content"] == "ollama"
    decision_text = '{"decision":"no_reply","reply":"","reason_code":"needs_owner"}'
    assert parse_response(
        "openai_responses", {"output_text": decision_text}
    )["choices"][0]["message"]["content"] == decision_text

    assert normalize_base_url("https://api.openai.com", "openai_responses") == "https://api.openai.com/v1"
    assert normalize_base_url("https://api.anthropic.com", "anthropic_messages") == "https://api.anthropic.com/v1"
    assert normalize_base_url("https://generativelanguage.googleapis.com", "google_gemini") == "https://generativelanguage.googleapis.com/v1beta"
    assert normalize_base_url("https://ollama.example", "ollama_chat") == "https://ollama.example/api"
    for provider, url in (
        ("openai_chat_completions", "https://example.com/v1/chat/completions"),
        ("openai_responses", "https://example.com/v1/responses"),
        ("anthropic_messages", "https://example.com/v1/messages"),
        ("google_gemini", "https://example.com/v1beta/models/x:generateContent"),
        ("ollama_chat", "https://example.com/api/chat"),
    ):
        try:
            normalize_base_url(url, provider)
            raise AssertionError("complete upstream endpoint must be rejected")
        except ProviderAdapterError as error:
            assert error.code == "address_unsafe"

    for provider, response in (
        ("openai_chat_completions", {"choices": [{"finish_reason": "length", "message": {"content": ""}}]}),
        ("openai_chat_completions", {"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]}),
        ("openai_responses", {"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]}),
        ("openai_responses", {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output_text": "partial"}),
    ):
        try:
            parse_response(provider, response)
            raise AssertionError("truncated text must never be normalized as complete")
        except ProviderAdapterError as error:
            assert error.code == "output_truncated"

    for provider, response in (
        ("openai_chat_completions", {"choices": []}),
        ("openai_chat_completions", {"choices": [{"finish_reason": "content_filter", "message": {"content": "partial"}}]}),
        ("openai_responses", {"output": []}),
        ("anthropic_messages", {"content": []}),
        ("google_gemini", {"candidates": []}),
        ("ollama_chat", {"message": {"content": ""}}),
    ):
        try:
            parse_response(provider, response)
            raise AssertionError("empty provider responses must be rejected")
        except ProviderAdapterError as error:
            assert error.code == "response_invalid"


def assert_text_budgets() -> None:
    assert TEXT_MAX_TOKENS == 16_384

    def payload(provider, **options):
        return build_request(provider, "https://example.com", "model", "key", {
            "messages": MESSAGES, **options,
        })["payload"]

    for provider, path in (
        ("openai", ("max_tokens",)),
        ("responses", ("max_output_tokens",)),
        ("anthropic", ("max_tokens",)),
        ("gemini", ("generationConfig", "maxOutputTokens")),
        ("ollama", ("options", "num_predict")),
    ):
        for requested, expected in ((0, 1), (20, 20), (8192, 8192), (16_384, 16_384),
                                    (16_385, 16_384), (10**500, 16_384), (1e300, 16_384)):
            body = payload(provider, max_tokens=requested)
            assert "max_completion_tokens" not in body
            value = body
            for key in path:
                value = value[key]
            assert type(value) is int and value == expected, (provider, requested)
        for invalid in (True, None, float("inf"), float("-inf"), float("nan")):
            body = payload(provider, max_tokens=invalid, temperature=float("inf"), top_p=10**500)
            assert body == payload(provider)

    assert "max_tokens" in payload("openai")
    for requested, expected in ((13, 13), (16_384, 16_384), (10**500, 16_384), (float("inf"), 512)):
        body = payload("openai", max_tokens=42, max_completion_tokens=requested)
        assert body["max_completion_tokens"] == expected and "max_tokens" not in body


def assert_response_error(provider, response, code) -> None:
    try:
        parse_response(provider, response)
    except ProviderAdapterError as error:
        assert error.code == code, (provider, code, error.code)
        assert "private" not in str(error)
        if code == "output_truncated":
            assert "未生成完整答复" in str(error)
        return
    raise AssertionError(f"{provider} should have rejected the response with {code}")


def assert_text_responses() -> None:
    def chat(content, finish="stop", **fields):
        return {"choices": [{"finish_reason": finish, "message": {"content": content, **fields}}]}

    def gemini(finish, *parts):
        return {"candidates": [{"finishReason": finish, "content": {"parts": list(parts)}}]}

    text = {"type": "text", "text": "answer"}
    thought = {"type": "thinking", "text": "private"}
    reasoning = {"type": "reasoning", "content": [{"type": "output_text", "text": "private"}]}
    for provider, response in (
        ("openai", chat("", "max_tokens", reasoning_content="private")),
        ("openai", chat("partial", "incomplete")),
        ('openai', {'choices':[{'native_finish_reason':'MAX_TOKENS', 'finish_reason':None,
                                'message':{'content':'partial'}}]}),
        ("responses", {"status": "incomplete", "output_text": "partial"}),
        ("responses", {"output_text": "partial", "output": [
            {"type": "message", "status": "incomplete", "content": [text]},
        ]}),
        ("anthropic", {"stop_reason": "max_tokens", "content": [text]}),
        ("anthropic", {"stop_reason": "model_context_window_exceeded", "content": []}),
        ("gemini", gemini("MAX_TOKENS", {"text": "partial"})),
        ("gemini", {"candidates": [{"finishReason": "MAX_TOKENS"}]}),
        ("ollama", {"done": True, "done_reason": "length", "message": {"content": "partial"}}),
    ):
        assert_response_error(provider, response, "output_truncated")

    for provider in ("openai", "responses"):
        for body in (
            chat(None, reasoning_content="private"), chat(" ", reasoning="private"),
            chat("", reasoning_details=[{"type": "reasoning.text", "text": "private"}]),
            chat([thought]), chat("\n<THINK>private\ntext</THINK>\n"),
            {**chat(""), "usage": {"completion_tokens_details": {"reasoning_tokens": 1}}},
            {**chat(""), "usage": {"reasoning_tokens": 1}},
        ):
            assert_response_error(provider, body, "reasoning_only")
        for value in (None, "", " \t\n", [], [{"type": "text", "text": " "}]):
            assert_response_error(provider, chat(value), "empty_output")
        for count in (0, -1, True, "3", 1.0, float("inf"), 2**31, 10**500):
            usage = {"completion_tokens": 42, "completion_tokens_details": {"reasoning_tokens": count}}
            assert_response_error(provider, {**chat("", reasoning_content=" "), "usage": usage}, "empty_output")
    assert_response_error('responses', {'output':[], 'usage':{'output_tokens_details':{'reasoning_tokens':7}}}, 'reasoning_only')
    assert_response_error("responses", {"output": [reasoning]}, "reasoning_only")
    assert_response_error("responses", {
        "output_text": "", "usage": {"output_tokens_details": {"reasoning_tokens": 9}},
    }, "reasoning_only")

    for provider, response in (
        ("openai", chat("<think>private</think>answer<think>private</think>", reasoning_content="private")),
        ("openai", chat([thought, {"text": "<think>private"}, {"text": "</think>answer"}])),
        ("responses", {"output": [reasoning, {"type": "message", "content": [text]}]}),
        ("anthropic", {"stop_reason": "end_turn", "content": [thought, text]}),
        ("gemini", gemini("STOP", {"text": "private", "thought": True}, {"text": "answer"})),
        ("ollama", {"done": True, "message": {"thinking": "private", "content": "answer"}}),
    ):
        result = parse_response(provider, response)
        assert result["choices"][0]["message"]["content"] == "answer"
        assert "private" not in json.dumps(result)

    # Explicit refusal, filtering and tool activity take priority over retryable failures.
    for provider, response in (
        ("openai", {"choices": [{"message": {}}]}),
        ("openai", chat({"text": "private"})),
        ("openai", chat("bad\x00text")),
        ("openai", chat("", "length", content_filter_results={"category": {"filtered": True}})),
        ("openai", chat("<think>private")),
        ("openai", chat("private</think>answer")),
        ("openai", chat("partial", None)),
        ('openai', {'choices':[{'native_finish_reason':'SAFETY','finish_reason':'length',
                                'message':{'content':'private'}}]}),
        ("openai", chat("", "length", refusal="private")),
        ("openai", chat(None, "content_filter", reasoning_content="private")),
        ("openai", chat("", "tool_calls", reasoning_content="private")),
        ("openai", chat("answer", "length", tool_calls=[{}])),
        ("openai", chat(None, function_call={"name": "test"})),
        ("openai", chat([text, {"type": "refusal", "refusal": "private"}])),
        ("responses", {"status": "failed", "output_text": "partial"}),
        ("responses", {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}}),
        ("responses", {"output_text": "answer", "output": [reasoning, {"type": "function_call"}]}),
        ("responses", {"output_text": "answer", "output": [{"type": "message", "content": [{"type": "refusal"}]}]}),
        ("anthropic", {"stop_reason": "refusal", "content": [text]}),
        ("anthropic", {"stop_reason": "max_tokens", "content": [text, {"type": "tool_use"}]}),
        ("gemini", gemini("SAFETY", text)),
        ("gemini", {"candidates": [{"finishReason": "MAX_TOKENS", "safetyRatings": [{"blocked": True}]}]}),
        ("gemini", gemini("STOP", {"thought": True, "text": "private"})),
        ("gemini", gemini("STOP", text, {"functionCall": {}})),
        ("ollama", {"done": False, "message": {"content": "partial"}}),
        ("ollama", {"message": {"content": "answer", "tool_calls": [{}]}}),
    ):
        assert_response_error(provider, response, "response_invalid")


def assert_service_provider_flow() -> None:
    calls: list[dict] = []

    def resolver(_host, port, type=None):
        return [(None, None, None, None, ("93.184.216.34", port))]

    def requester(url, api_key, payload, headers):
        calls.append({"url": url, "api_key": api_key, "payload": payload, "headers": headers})
        if url.endswith("/chat/completions"):
            return {"choices": [{"message": {"content": "openai-chat"}}]}
        if url.endswith("/responses"):
            return {"output": [{"type": "message", "content": [{"type": "output_text", "text": "openai-responses"}]}]}
        if url.endswith("/messages"):
            return {"content": [{"type": "text", "text": "anthropic"}]}
        if url.endswith(":generateContent"):
            return {"candidates": [{"content": {"parts": [{"text": "gemini"}]}}]}
        if url.endswith("/chat"):
            return {"message": {"role": "assistant", "content": "ollama"}}
        raise AssertionError(url)

    env = {"SAAS_AI_MASTER_KEY": base64.b64encode(b"p" * 32).decode("ascii")}
    with tempfile.TemporaryDirectory(prefix="xianyu-provider-contract-") as root:
        service = AIService(Path(root) / "tenants", environ=env, resolver=resolver, requester=requester)
        formats = [
            ("openai_chat_completions", "https://openai-chat.example/v1", "openai/model", "key-openai-chat"),
            ("openai_responses", "https://openai-responses.example/v1", "responses-model", "key-openai-responses"),
            ("anthropic_messages", "https://anthropic.example/v1", "claude-model", "key-anthropic"),
            ("google_gemini", "https://gemini.example/v1beta", "gemini-model", "key-gemini"),
            ("ollama_chat", "https://ollama.example/api", "local-model", ""),
        ]
        for index, (provider, base_url, model, api_key) in enumerate(formats, 1):
            scope = (11, index, f"shop-{index}")
            tested = service.test_connection(
                *scope,
                provider=provider,
                base_url=base_url,
                model=model,
                api_key=api_key,
                expected_revision=0,
            )
            saved = service.save_connection(
                *scope,
                provider=provider,
                base_url=base_url,
                model=model,
                api_key=api_key,
                verification_token=tested["verification_token"],
                expected_revision=0,
            )
            assert saved["provider"] == provider
            assert saved["api_key_configured"] is bool(api_key)
            status, body = service.forward_payload(
                *scope,
                {"messages": [{"role": "user", "content": "你好"}], "max_tokens": 20},
            )
            assert status == 200 and b'"choices"' in body

        first = service.get_connection(11, 1, "shop-1")
        try:
            service.test_connection(
                11,
                1,
                "shop-1",
                provider="anthropic_messages",
                base_url="https://anthropic.example/v1",
                model="claude-model",
                api_key="",
                expected_revision=first["revision"],
            )
            raise AssertionError("provider changes must not reuse the previous provider key")
        except AIServiceError as error:
            assert error.code == "connection_unconfigured"

        candidate = service.test_connection(
            11,
            1,
            "shop-1",
            provider="anthropic_messages",
            base_url="https://anthropic.example/v1",
            model="claude-model",
            api_key="replacement-key",
            expected_revision=first["revision"],
        )
        try:
            service.save_connection(
                11,
                1,
                "shop-1",
                provider="openai_chat_completions",
                base_url="https://openai-chat.example/v1",
                model="openai/model",
                api_key="replacement-key",
                verification_token=candidate["verification_token"],
                expected_revision=first["revision"],
            )
            raise AssertionError("verification tokens must bind the provider format")
        except AIServiceError as error:
            assert error.code == "verification_invalid"

        responses_calls = [call for call in calls if call["url"].endswith("/responses")]
        assert responses_calls[0]["payload"]["max_output_tokens"] == 4096
        assert responses_calls[-1]["payload"]["max_output_tokens"] == 20
        assert all("input" in call["payload"] for call in responses_calls)
        assert any(call["headers"].get("x-api-key") == "key-anthropic" for call in calls)
        assert any(call["headers"].get("x-goog-api-key") == "key-gemini" for call in calls)
        assert any(call["url"].endswith("/api/chat") and not call["api_key"] for call in calls)


def assert_pinned_real_network_path() -> None:
    """The non-mock path must connect to the exact address it validated."""
    dns_calls: list[tuple[str, int]] = []
    socket_calls: list[tuple] = []
    request_calls: list[dict] = []
    tls_calls: list[str] = []
    response_state = {
        "status": 200,
        "body": json.dumps({"choices": [{"message": {"content": "pinned"}}]}).encode(),
    }

    def resolver(host, port, type=None):
        assert type == socket.SOCK_STREAM
        dns_calls.append((host, port))
        if host == "127.0.0.1":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    class FakeSocket:
        def __init__(self, family, socktype, protocol):
            self.family = family
            self.socktype = socktype
            self.protocol = protocol
            self.closed = False

        def settimeout(self, timeout):
            self.timeout = timeout

        def connect(self, sockaddr):
            socket_calls.append(sockaddr)

        def close(self):
            self.closed = True

    class FakeTLSContext:
        check_hostname = True
        verify_mode = ssl.CERT_REQUIRED

        def wrap_socket(self, raw_socket, server_hostname):
            assert self.check_hostname is True
            assert self.verify_mode == ssl.CERT_REQUIRED
            tls_calls.append(server_hostname)
            return raw_socket

    class FakeResponse:
        @property
        def status(self):
            return response_state["status"]

        def read(self, maximum):
            assert maximum == ai_service_module.MAX_RESPONSE_BYTES + 1
            return response_state["body"]

    class FakeConnection:
        def __init__(self, host, port, timeout):
            self.host = host
            self.port = port
            self.timeout = timeout
            self.sock = None

        def request(self, method, target, body=None, headers=None):
            assert self.sock is not None
            request_calls.append({
                "host": self.host,
                "port": self.port,
                "method": method,
                "target": target,
                "body": body,
                "headers": dict(headers or {}),
            })

        def getresponse(self):
            return FakeResponse()

        def close(self):
            if self.sock is not None:
                self.sock.close()

    env = {
        "SAAS_AI_MASTER_KEY": base64.b64encode(b"n" * 32).decode("ascii"),
        "SAAS_AI_ALLOW_OLLAMA_LOCAL": "1",
    }
    with tempfile.TemporaryDirectory(prefix="xianyu-provider-pinned-") as root:
        service = AIService(Path(root) / "tenants", environ=env, resolver=resolver)
        with (
            patch.object(ai_service_module.socket, "socket", FakeSocket),
            patch.object(ai_service_module.ssl, "create_default_context", return_value=FakeTLSContext()),
            patch.object(ai_service_module.http.client, "HTTPConnection", FakeConnection),
        ):
            https_result = service._request_json(
                "openai_chat_completions",
                "https://provider.example/v1",
                "model",
                "key",
                {"messages": [{"role": "user", "content": "hello"}]},
            )
            assert https_result["choices"][0]["message"]["content"] == "pinned"
            assert dns_calls == [("provider.example", 443)]
            assert socket_calls == [("93.184.216.34", 443)]
            assert tls_calls == ["provider.example"]
            assert request_calls[-1]["headers"]["Host"] == "provider.example"
            assert request_calls[-1]["target"] == "/v1/chat/completions"

            response_state["body"] = json.dumps(
                {"message": {"role": "assistant", "content": "local-pinned"}}
            ).encode()
            http_result = service._request_json(
                "ollama_chat",
                "http://127.0.0.1:11434/api",
                "model",
                "",
                {"messages": [{"role": "user", "content": "hello"}]},
            )
            assert http_result["choices"][0]["message"]["content"] == "local-pinned"
            assert dns_calls[-1] == ("127.0.0.1", 11434)
            assert socket_calls[-1] == ("127.0.0.1", 11434)
            assert tls_calls == ["provider.example"]
            assert request_calls[-1]["headers"]["Host"] == "127.0.0.1:11434"

            response_state.update(status=302, body=b"{}")
            try:
                service._request_json(
                    "openai_chat_completions",
                    "https://provider.example/v1",
                    "model",
                    "key",
                    {"messages": [{"role": "user", "content": "redirect"}]},
                )
                raise AssertionError("redirects must not be followed")
            except AIServiceError as error:
                assert error.code == "address_unsafe"

            response_state.update(
                status=200,
                body=b"x" * (ai_service_module.MAX_RESPONSE_BYTES + 1),
            )
            try:
                service._request_json(
                    "openai_chat_completions",
                    "https://provider.example/v1",
                    "model",
                    "key",
                    {"messages": [{"role": "user", "content": "large"}]},
                )
                raise AssertionError("oversized responses must be rejected")
            except AIServiceError as error:
                assert error.code == "response_invalid"

        # One resolver call per real request proves no validation/connection
        # re-resolution occurs. Every connect used the address from that call.
        assert dns_calls == [
            ("provider.example", 443),
            ("127.0.0.1", 11434),
            ("provider.example", 443),
            ("provider.example", 443),
        ]
        assert len(socket_calls) == len(dns_calls)


def main() -> None:
    assert_adapter_shapes()
    assert_text_budgets()
    assert_text_responses()
    assert_service_provider_flow()
    assert_pinned_real_network_path()
    print("AI provider adapter contract: five formats, pinned DNS connections and unified responses passed")


if __name__ == "__main__":
    main()
