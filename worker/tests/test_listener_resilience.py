import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from context_manager import ChatContextManager
from main import AuthenticationUnavailableError, XianyuLive


class _FakeApi:
    def __init__(self):
        self.session = SimpleNamespace(cookies={})
        self.token_calls = 0

    def get_token(self, _device_id):
        self.token_calls += 1
        return {"ret": ["SUCCESS::调用成功"], "data": {"accessToken": f"token-{self.token_calls}"}}

    def cookie_header_snapshot(self):
        return "unb=seller-test; _m_h5_tk=tok_1"


class ListenerResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = Path(self.temp.name)
        (self.state / "redeem_codes.json").write_text("[]", encoding="utf-8")
        (self.state / "pan_links.json").write_text('{"links": []}', encoding="utf-8")
        self.products = self.state / "products_config.json"
        self.products.write_text('{"types": []}', encoding="utf-8")
        self.api = _FakeApi()
        self.agent = XianyuLive(
            "unb=seller-test",
            api_client=self.api,
            data_dir=str(self.state),
            products_config_path=str(self.products),
            automation_mode="rules",
        )
        self.agent.websocket_registration_wait_seconds = 0

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def test_heartbeat_send_failure_closes_and_aborts_stuck_socket(self):
        transport = MagicMock()
        ws = SimpleNamespace(
            send=AsyncMock(side_effect=OSError("half-open socket")),
            close=AsyncMock(side_effect=OSError("close failed")),
            transport=transport,
        )
        self.agent.heartbeat_interval = 5
        self.agent.heartbeat_timeout = 90
        self.agent.last_heartbeat_time = time.time() - 10
        self.agent.last_heartbeat_response = time.time()

        await asyncio.wait_for(self.agent.heartbeat_loop(ws), timeout=2)

        ws.close.assert_awaited_once()
        transport.abort.assert_called_once()

    async def test_heartbeat_timeout_checked_before_sending_after_sleep(self):
        ws = SimpleNamespace(
            send=AsyncMock(),
            close=AsyncMock(),
            transport=MagicMock(),
        )
        self.agent.heartbeat_interval = 15
        self.agent.heartbeat_timeout = 90
        self.agent.last_heartbeat_time = time.time() - 300
        self.agent.last_heartbeat_response = time.time() - 300

        await asyncio.wait_for(self.agent.heartbeat_loop(ws), timeout=2)

        ws.send.assert_not_awaited()
        ws.close.assert_awaited_once()

    async def test_heartbeat_recovers_from_backward_clock_jump(self):
        sent = asyncio.Event()

        async def send(_payload):
            sent.set()

        ws = SimpleNamespace(send=AsyncMock(side_effect=send), close=AsyncMock())
        self.agent.heartbeat_interval = 15
        self.agent.heartbeat_timeout = 90
        # Simulate NTP jumping the wall clock backward by 10 minutes.
        self.agent.last_heartbeat_time = time.time() + 600
        self.agent.last_heartbeat_response = time.time() + 600

        task = asyncio.create_task(self.agent.heartbeat_loop(ws))
        try:
            await asyncio.wait_for(sent.wait(), timeout=2)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        ws.send.assert_awaited()

    async def test_token_refresh_loop_survives_transient_unexpected_error(self):
        calls = 0
        ws = AsyncMock()
        self.agent.ws = ws
        self.agent.connection_ready.set()
        self.agent.next_token_refresh_at = 0
        self.agent.token_retry_interval = 0.01

        async def flaky_refresh():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise PermissionError("transient windows sharing violation")
            self.agent._token_refresh_generation += 1
            return "recovered-token"

        self.agent.refresh_token = flaky_refresh
        with patch("main.asyncio.sleep", new=AsyncMock()):
            await asyncio.wait_for(self.agent.token_refresh_loop(), timeout=2)

        self.assertEqual(calls, 2)
        self.assertTrue(self.agent.connection_restart_flag)
        ws.close.assert_awaited_once()

    async def test_rejected_registration_response_invalidates_token_and_closes_ws(self):
        ws = SimpleNamespace(send=AsyncMock(), close=AsyncMock())
        self.agent.ws = ws
        self.agent.current_token = "stale-token"
        self.agent.next_token_refresh_at = time.time() + 3600
        await self.agent.init(ws)
        reg_mid = self.agent.registration_mid
        self.assertTrue(reg_mid)

        outcome = await self.agent._handle_registration_response(
            ws, {"code": 401, "headers": {"mid": reg_mid}}
        )

        self.assertEqual(outcome, "rejected")
        self.assertIsNone(self.agent.current_token)
        self.assertEqual(self.agent.next_token_refresh_at, 0.0)
        ws.close.assert_awaited_once()

    async def test_main_survives_transient_auth_state_write_error_on_reconnect(self):
        attempts = 0

        class FakeWebSocket:
            def __init__(self, fail_auth):
                self._fail_auth = fail_auth

            async def send(self, _raw):
                return None

            async def close(self):
                return None

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._fail_auth:
                    raise AuthenticationUnavailableError("session_expired")
                raise ConnectionResetError("transient reset")

        class FakeConnection:
            def __init__(self, fail_auth):
                self._ws = FakeWebSocket(fail_auth)

            async def __aenter__(self):
                return self._ws

            async def __aexit__(self, _t, _e, _tb):
                return False

        def connect(_url, *, extra_headers):
            nonlocal attempts
            attempts += 1
            return FakeConnection(fail_auth=(attempts >= 2))

        def failing_write(_state):
            raise PermissionError("simulated AV lock")

        real_sleep = asyncio.sleep

        async def fast_sleep(delay, *args, **kwargs):
            await real_sleep(0 if delay == 5 else min(delay, 0.05), *args, **kwargs)

        self.agent.auth_state_store.write = failing_write
        with patch("main.websockets.connect", side_effect=connect), patch(
            "main.asyncio.sleep", side_effect=fast_sleep
        ):
            with self.assertRaises(AuthenticationUnavailableError):
                await asyncio.wait_for(self.agent.main(), timeout=5)

        self.assertEqual(attempts, 2)

    def test_context_manager_handles_near_epoch_and_negative_timestamps_on_windows(self):
        db_path = self.state / "small-clock.db"
        manager = ChatContextManager(db_path=str(db_path), now_fn=lambda: 100.0)
        self.assertTrue(
            manager.add_message_by_chat("chat-1", "buyer-1", "1001", "user", "hi", source_id="s1")
        )
        self.assertEqual(len(manager.get_context_by_chat("chat-1")), 1)


if __name__ == "__main__":
    unittest.main()
