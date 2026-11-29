"""Serve fixed official QR-login operations over an account-private local Unix socket."""

import asyncio
import base64
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import struct
import time

from playwright.async_api import Error as BrowserError
from .browser_flow import LoginFlow, STATE

SOCKET = Path(os.environ.get("SAAS_BROWSER_LOGIN_SOCKET", str(STATE / "browser.sock")))
MAX_MESSAGE = 1024 * 1024


class BrowserService:
    def __init__(self):
        self.flows = {}
        self.stopped = asyncio.Event()

    async def dispatch(self, request):
        command = request.get("command")
        if command == "ping":
            return {"ready": True, "active_flows": sum(not flow.closed for flow in self.flows.values())}
        if command in {"new", "probe"}:
            for identity, flow in list(self.flows.items()):
                if flow.closed:
                    self.flows.pop(identity)
            if any(not flow.closed for flow in self.flows.values()):
                raise ValueError("browser_login_busy")
            identity = secrets.token_urlsafe(32)
            flow = LoginFlow(identity, probe=command == "probe")
            self.flows[identity] = flow
            flow.task = asyncio.create_task(flow.run())
            if command == "probe":
                await asyncio.wait_for(asyncio.shield(flow.task), timeout=20)
                self.flows.pop(identity, None)
                return flow.cache.get("probe", {"ready": False, "error": flow.failure})
            return {"identity": identity}
        identity = request.get("identity")
        if not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,96}", identity):
            raise ValueError("invalid_browser_session")
        flow = self.flows.get(identity)
        if flow is None:
            raise ValueError("browser_session_not_found")
        if command == "close":
            flow.closed = True
            if flow.task:
                await asyncio.wait_for(asyncio.shield(flow.task), timeout=10)
            self.flows.pop(identity, None)
            return {"closed": True}
        if command == "describe":
            return await flow.describe()
        if command == "verification_image":
            image = await flow.verification_image()
            if image is None:
                raise ValueError("verification_image_not_ready")
            return {"png_base64": base64.b64encode(image).decode()}
        if command == "settings_set":
            return await flow.keep_login_settings(set_enabled=True)
        if command == "settings_query":
            return await flow.keep_login_settings()
        if command == "mini":
            return await flow.read("/mini_login.htm")
        if command == "generate":
            return await flow.read("/newlogin/qrcode/generate.do")
        if command == "poll":
            return await flow.poll()
        if command == "confirm":
            return await flow.confirm(request.get("enabled"))
        if command == "mtop":
            return await flow.read("mtop_login")
        raise ValueError("unsupported_browser_operation")

    async def client(self, reader, writer):
        try:
            peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            _pid, uid, _gid = struct.unpack("3i", peer)
            if uid not in {os.getuid(), 0}:
                raise ValueError("browser_client_denied")
            data = await asyncio.wait_for(reader.readline(), timeout=5)
            if not data or len(data) > MAX_MESSAGE:
                raise ValueError("invalid_browser_message")
            request = json.loads(data)
            if not isinstance(request, dict):
                raise ValueError("invalid_browser_message")
            result = await asyncio.wait_for(self.dispatch(request), timeout=25)
            response = {"ok": True, "result": result}
        except (ValueError, OSError, TimeoutError, BrowserError) as error:
            code = str(error) if isinstance(error, ValueError) else type(error).__name__
            code = code if re.fullmatch(r"[A-Za-z_]{1,64}", code) else "browser_operation_failed"
            response = {"ok": False, "error": code}
        try:
            writer.write(json.dumps(response).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def run(self):
        os.umask(0o077)
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        if SOCKET.exists():
            SOCKET.unlink()
        server = await asyncio.start_unix_server(self.client, path=SOCKET, limit=MAX_MESSAGE)
        os.chmod(SOCKET, 0o600)
        loop = asyncio.get_running_loop()
        for sig in [signal.SIGINT, signal.SIGTERM]:
            loop.add_signal_handler(sig, self.stopped.set)
        print(json.dumps({"stage": "browser_service_ready", "socket_private": True}), flush=True)
        async with server:
            await self.stopped.wait()
        for flow in self.flows.values():
            flow.closed = True
        tasks = [flow.task for flow in self.flows.values() if flow.task is not None]
        if tasks:
            await asyncio.wait(tasks, timeout=10)
        SOCKET.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(BrowserService().run())
