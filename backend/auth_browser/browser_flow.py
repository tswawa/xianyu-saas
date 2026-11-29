"""Run one official Goofish QR flow in ordinary sandboxed Chrome."""

import asyncio
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import time
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

from playwright.async_api import Error as BrowserError
from playwright.async_api import async_playwright
from .browser_results import redirect_summary, requires_navigation, keep_login_action

INSTALL = Path(os.environ.get("SAAS_AUTH_BROWSER_ROOT", "/opt/xianyu-saas-auth-browser"))
STATE = Path(os.environ.get("SAAS_AUTH_BROWSER_STATE", "/var/lib/xianyu-saas/browser-login"))
MAX_BODY = 256 * 1024


def available_display():
    for number in range(91, 131):
        if Path(f"/tmp/.X11-unix/X{number}").exists() or Path(f"/tmp/.X{number}-lock").exists():
            continue
        # Abstract Unix sockets remain shared even when PrivateTmp hides paths.
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(0.2)
            try:
                probe.connect(f"\0/tmp/.X11-unix/X{number}")
            except (ConnectionRefusedError, FileNotFoundError):
                return number
            except (TimeoutError, PermissionError):
                continue
    raise ValueError("display_capacity")


class LoginFlow:
    def __init__(self, identity, probe=False):
        self.identity = identity
        self.probe = probe
        self.directory = STATE / identity
        self.directory.mkdir(mode=0o700)
        self.started = time.monotonic()
        self.deadline = self.started + 150
        self.closed = False
        self.failure = None
        self.cache = {}
        self.cookies = []
        self.condition = asyncio.Condition()
        self.choice_event = asyncio.Event()
        self.choice = None
        self.pending_confirmation = False
        self.awaiting_navigation = False
        self.identity_valid = False
        self.final_payload = None
        self.inspection = None
        self.verification_png = None
        self.settings_cache = {}
        self.next_query = 0.0
        self.generated = False
        self.tasks = set()
        self.context = None
        self.page = None
        self.task = None

    def log(self, stage, **fields):
        print(json.dumps({"stage": stage, **fields}), flush=True)

    async def changed(self):
        async with self.condition:
            self.condition.notify_all()

    def schedule(self, operation):
        task = asyncio.create_task(operation)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(self.finished_task)

    def finished_task(self, task):
        if not task.cancelled() and task.exception() is not None:
            self.failure = "browser_response_error"
            self.log("browser_response_error", error_class=type(task.exception()).__name__)
            asyncio.create_task(self.changed())

    async def response(self, response):
        try:
            await self.capture_response(response)
        except (BrowserError, json.JSONDecodeError, UnicodeDecodeError) as error:
            parsed = urlsplit(response.url)
            self.log("official_response_unavailable", host=parsed.hostname, path=parsed.path[:160],
                     error_class=type(error).__name__)

    async def capture_response(self, response):
        url = urlsplit(response.url)
        path = url.path
        if url.hostname == "passport.goofish.com" and response.status in {403, 429}:
            self.failure = "platform_restriction"
            await self.changed()
            return
        if url.hostname == "passport.goofish.com" and path in {
            "/mini_login.htm", "/newlogin/qrcode/generate.do", "/newlogin/qrcode/query.do", "/login_token/login.do",
        }:
            if response.status in {301, 302, 303, 307, 308}:
                location = response.headers.get("location", "")
                target = urlsplit(location)
                self.log("official_http_redirect", source=path, host=target.hostname, path=target.path[:160])
                return
            raw = await response.body()
            if len(raw) > MAX_BODY:
                self.failure = "response_too_large"
                await self.changed()
                return
            value = {"html": raw.decode("utf-8")} if path == "/mini_login.htm" else json.loads(raw)
            self.cache[path] = {"status": response.status, "payload": value}
            self.cookies = await self.context.cookies()
            if path == "/newlogin/qrcode/query.do":
                data = value.get("content", {}).get("data", {})
                status = data.get("qrCodeStatus")
                if status == "CONFIRMED":
                    self.deadline = time.monotonic() + 90
                    self.awaiting_navigation = requires_navigation(data)
                    self.log("official_qr_confirmed", keep_login=keep_login_action(data),
                             navigation=redirect_summary(data), long_cookie_names=self.long_cookie_names())
                # iframeRedirect is used for ordinary post-login navigation too.
                # The official page follows it; only a real rejected response ends the flow.
            if path == "/login_token/login.do":
                data = value.get("content", {}).get("data", {})
                self.log("official_keep_login_response", completed=data.get("processFinished") is True,
                         long_cookie_names=self.long_cookie_names())
            await self.changed()
        elif url.hostname in {"h5api.m.goofish.com", "h5api.m.taobao.com"} and "loginuser.get" in path:
            raw = await response.body()
            if len(raw) <= MAX_BODY:
                value = json.loads(raw)
                if any(str(code).split("::", 1)[0] == "SUCCESS" for code in value.get("ret", [])):
                    self.cache["mtop_login"] = {"status": response.status, "payload": value}
                    self.identity_valid = True
                    self.cookies = await self.context.cookies()
                    self.log("official_identity_confirmed", long_cookie_names=self.long_cookie_names())
                    await self.changed()

    def frame_navigated(self, frame):
        parsed = urlsplit(frame.url)
        if parsed.hostname == "passport.goofish.com" and (
            parsed.path.startswith("/iv/") or parsed.path == "/newlogin/safe/ivCheckLogin.htm"
        ):
            self.awaiting_navigation = True

    async def message(self, source, payload):
        if not isinstance(payload, dict):
            return
        if payload.get("action") not in {"loginResult", "hasLoginResult"}:
            return
        self.final_payload = payload
        self.log("official_login_message", action=payload.get("action"), keep_login=keep_login_action(payload),
                 navigation=redirect_summary(payload))
        await self.changed()

    async def verification_image(self):
        if self.verification_png is not None:
            return self.verification_png
        if self.context is None or self.closed:
            return None
        for frame in self.page.frames:
            parsed = urlsplit(frame.url)
            if parsed.hostname != "passport.goofish.com" or not parsed.path.startswith("/iv/"):
                continue
            if not any(name in parsed.path for name in ["identity_verify", "normal_validate", "verify_modes"]):
                continue
            for selector in ["#qrcode", "#J_QRCode", "[id*='qrcode']", "canvas", "img[src^='data:image/']"]:
                for locator in await frame.locator(selector).all():
                    box = await locator.bounding_box()
                    if box and 100 <= box["width"] <= 500 and 100 <= box["height"] <= 500:
                        ratio = box["width"] / box["height"]
                        if 0.85 <= ratio <= 1.18 and await locator.is_visible():
                            self.verification_png = await locator.screenshot(type="png")
                            self.deadline = max(self.deadline, time.monotonic() + 600)
                            self.log("official_verification_qr_ready", path=parsed.path)
                            return self.verification_png
        return None

    async def keep_login_settings(self, set_enabled=False):
        key = "settings_set" if set_enabled else "settings_query"
        if key in self.settings_cache:
            return {**self.settings_cache[key], "cookies": await self.context.cookies()}
        path = "/ac/account/setLoginSettings.do" if set_enabled else "/ac/account/queryLoginSettings.do"
        result = await self.page.evaluate("""async ({path, enabled}) => {
            const response = await fetch('https://passport.goofish.com' + path +
              '?fromSite=77&appName=xianyu&bizEntrance=web', {
                method:'POST', credentials:'include',
                headers:{'Content-Type':'application/x-www-form-urlencoded'},
                body:enabled ? 'status=0' : ''
              });
            return {status:response.status,payload:await response.json()};
        }""", {"path": path, "enabled": set_enabled})
        self.settings_cache[key] = result
        if set_enabled:
            self.settings_cache.pop("settings_query", None)
        self.cookies = await self.context.cookies()
        self.log("official_keep_login_setting", operation=key, http=result["status"], long_cookie_names=self.long_cookie_names())
        return {**result, "cookies": self.cookies}

    async def describe(self):
        frames = []
        if self.context is not None and not self.closed:
            for frame in self.page.frames:
                parsed = urlsplit(frame.url)
                if parsed.hostname not in {"passport.goofish.com", "www.goofish.com"}:
                    continue
                frames.append({"host": parsed.hostname, "path": parsed.path[:160]})
        return {"awaiting_navigation": self.awaiting_navigation, "identity_valid": self.identity_valid,
                "long_cookie_names": self.long_cookie_names(), "frames": frames,
                "failure": self.failure, "closed": self.closed}

    def long_cookie_names(self):
        return sorted({cookie["name"] for cookie in self.cookies if cookie["name"] in {
            "havana_lgc2_77", "_hvn_lgc_", "havana_lgc_exp", "cookie3_bak_exp",
        }})

    async def route_query(self, route):
        if self.closed or time.monotonic() >= self.deadline:
            await route.abort()
            return
        # The component is configured to wait before creating the request.
        # Holding a request after it is issued interferes with native timing.
        try:
            await route.continue_()
        except BrowserError:
            if not self.closed:
                raise

    async def route_generation(self, route):
        if self.generated:
            if not (self.awaiting_navigation or self.final_payload or self.identity_valid):
                self.failure = "qr_expired"
            await route.abort()
            await self.changed()
            return
        self.generated = True
        await route.continue_()

    def chosen_confirmation_url(self):
        record = self.cache.get("/newlogin/qrcode/query.do", {})
        data = record.get("payload", {}).get("content", {}).get("data", {})
        if keep_login_action(self.final_payload or {}):
            data = self.final_payload
        urls = data.get("feedbackPayload", {}).get("dynamicUrl", {})
        name = "dialogConfirmLoginUrl" if self.choice else "dialogRefuseLoginUrl"
        value = urls.get(name)
        if not isinstance(value, str):
            raise ValueError("official_confirmation_missing")
        parsed = urlsplit(value)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if (parsed.scheme != "https" or parsed.hostname != "passport.goofish.com"
                or parsed.path != "/login_token/login.do" or parsed.port not in (None, 443)
                or parsed.username or parsed.password or parsed.fragment
                or query.get("confirm") != ["true" if self.choice else "false"]):
            raise ValueError("official_confirmation_invalid")
        return value

    async def route_confirmation(self, route):
        self.pending_confirmation = True
        data = self.cache.get("/newlogin/qrcode/query.do", {}).get("payload", {}).get("content", {}).get("data", {})
        if not keep_login_action(data) and not keep_login_action(self.final_payload or {}):
            self.pending_confirmation = False
            await route.continue_()
            return
        await self.changed()
        try:
            await asyncio.wait_for(self.choice_event.wait(), timeout=max(1, self.deadline - time.monotonic()))
            target = self.chosen_confirmation_url()
            # The website may select its default after five seconds. Hold that request
            # until the workbench user's explicit choice, then use the provided URL.
            await route.continue_(url=target)
        except (TimeoutError, ValueError):
            await route.abort()
            self.failure = "confirmation_expired"
            await self.changed()

    async def confirm(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("invalid_confirmation")
        if self.choice is not None and self.choice != enabled:
            raise ValueError("confirmation_already_selected")
        self.choice = enabled
        self.choice_event.set()
        if not self.pending_confirmation and "/login_token/login.do" not in self.cache:
            clicked = False
            for frame in self.page.frames:
                if urlsplit(frame.url).hostname != "passport.goofish.com":
                    continue
                selector = ".keep-login-confirm-btn.primary" if enabled else ".keep-login-confirm-btn.normal"
                for button in await frame.locator(selector).all():
                    if await button.is_visible():
                        await button.click(timeout=5000)
                        clicked = True
                        break
                if clicked:
                    break
            if not clicked and not self.pending_confirmation:
                end = time.monotonic() + 6
                while not self.pending_confirmation and "/login_token/login.do" not in self.cache:
                    if time.monotonic() >= end or self.failure or self.closed:
                        raise ValueError("official_confirmation_button_missing")
                    await asyncio.sleep(0.2)
        return await self.read("/login_token/login.do", 15)

    async def read(self, key, timeout=15):
        end = time.monotonic() + timeout
        async with self.condition:
            while key not in self.cache:
                if self.failure or self.closed:
                    raise ValueError(self.failure or "browser_session_closed")
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise ValueError("browser_result_not_ready")
                await asyncio.wait_for(self.condition.wait(), timeout=remaining)
        if self.context is not None and not self.closed:
            self.cookies = await self.context.cookies()
        return {**self.cache[key], "cookies": self.cookies}

    async def poll(self):
        if self.failure:
            raise ValueError(self.failure)
        value = self.cache.get("/newlogin/qrcode/query.do")
        if value is None:
            value = {"status": 200, "payload": {"content": {"success": True, "data": {"qrCodeStatus": "NEW"}}}}
        if self.context is not None and not self.closed:
            self.cookies = await self.context.cookies()
        if self.final_payload and keep_login_action(self.final_payload):
            return {"status": 200, "payload": {"content": {"success": True, "data": {
                **self.final_payload, "qrCodeStatus": "CONFIRMED",
            }}}, "cookies": self.cookies}
        if self.awaiting_navigation:
            if not self.identity_valid and await self.verification_image() is not None:
                payload = {"content": {"success": True, "data": {"qrCodeStatus": "VERIFICATION"}}}
                return {"status": 200, "payload": payload, "cookies": self.cookies}
            if self.identity_valid:
                payload = {"content": {"success": True, "data": {
                    "qrCodeStatus": "CONFIRMED", "processFinished": True, "resultCode": 100,
                }}}
                return {"status": 200, "payload": payload, "cookies": self.cookies}
            # Do not feed an intermediate redirect to the HTTP-only finalizer.
            payload = {"content": {"success": True, "data": {"qrCodeStatus": "SCANED"}}}
            return {"status": 200, "payload": payload, "cookies": self.cookies}
        return {**value, "cookies": self.cookies}

    async def run(self):
        display = None
        chrome = None
        log = None
        browser = None
        try:
            authority = self.directory / "Xauthority"
            authority.touch(mode=0o600)
            display_number = available_display()
            subprocess.run(["/usr/bin/xauth", "-f", str(authority), "add", f":{display_number}",
                            "MIT-MAGIC-COOKIE-1", secrets.token_hex(16)], check=True, timeout=5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            env = dict(os.environ)
            optional_env = {
                "LD_LIBRARY_PATH": INSTALL / "dependencies/usr/lib/x86_64-linux-gnu",
                "FONTCONFIG_FILE": INSTALL / "fonts.conf",
                "CHROME_DEVEL_SANDBOX": INSTALL / "chrome-package/opt/google/chrome/chrome-sandbox",
            }
            for name, path in optional_env.items():
                if path.exists():
                    env[name] = str(path)
            env.update({"DISPLAY": f":{display_number}", "XAUTHORITY": str(authority)})
            xvfb = INSTALL / "dependencies/usr/bin/Xvfb"
            xvfb_command = str(xvfb) if xvfb.is_file() else shutil.which("Xvfb")
            browser_command = os.environ.get("SAAS_AUTH_BROWSER_EXECUTABLE")
            if not browser_command:
                packaged = INSTALL / "chrome-package/opt/google/chrome/chrome"
                browser_command = str(packaged) if packaged.is_file() else (shutil.which("google-chrome") or shutil.which("chromium"))
            if not xvfb_command or not browser_command:
                raise ValueError("browser_dependencies_unavailable")
            log = (self.directory / "browser.private.log").open("wb")
            display = subprocess.Popen([
                xvfb_command, f":{display_number}", "-screen", "0", "1280x900x24",
                "-nolisten", "tcp", "-auth", str(authority),
            ], env=env, stdout=log, stderr=log)
            for _ in range(50):
                if Path(f"/tmp/.X11-unix/X{display_number}").exists():
                    break
                if display.poll() is not None:
                    raise ValueError("display_start_failed")
                await asyncio.sleep(0.1)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            chrome = subprocess.Popen([
                browser_command,
                f"--user-data-dir={self.directory / 'profile'}", f"--remote-debugging-port={port}",
                "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
                "--new-window", "about:blank",
            ], env=env, stdout=log, stderr=log)
            async with async_playwright() as playwright:
                for _ in range(100):
                    if chrome.poll() is not None:
                        raise ValueError("browser_start_failed")
                    try:
                        with urlopen(f"http://127.0.0.1:{port}/json/version", timeout=0.3):
                            break
                    except OSError:
                        await asyncio.sleep(0.1)
                browser = await playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=5000)
                self.context = browser.contexts[0]
                self.page = self.context.pages[0]
                self.page.on("framenavigated", self.frame_navigated)
                await self.context.expose_binding("__xianyuCaptureLoginResult", self.message)
                await self.context.add_init_script("""(() => {
                    let config;
                    Object.defineProperty(window, 'viewConfig', {
                        configurable:true, enumerable:true,
                        get(){return config;},
                        set(value){
                            if(value && value.viewCfg && value.viewCfg.qrcode){
                                value.viewCfg.qrcode.interval=Math.max(5000,value.viewCfg.qrcode.interval||0);
                            }
                            config=value;
                        }
                    });
                    window.addEventListener('message', event => {
                        if (event.origin !== 'https://passport.goofish.com') return;
                        let value = event.data;
                        if (typeof value === 'string') {
                            try { value = JSON.parse(value); } catch { return; }
                        }
                        if (value && ['loginResult', 'hasLoginResult'].includes(value.action)) {
                            window.__xianyuCaptureLoginResult(value).catch(() => {});
                        }
                    });
                })();""")
                self.context.on("response", lambda response: self.schedule(self.response(response)))
                await self.context.route("**/newlogin/qrcode/generate.do*", self.route_generation)
                await self.context.route("**/newlogin/qrcode/query.do*", self.route_query)
                await self.context.route("**/login_token/login.do*", self.route_confirmation)
                await self.context.route("**/newlogin/silentHasLogin.do*", lambda route: route.abort())
                self.log("official_browser_open", webdriver=await self.page.evaluate("navigator.webdriver"))
                if self.probe:
                    self.cache["probe"] = {"ready": True, "browser_version": browser.version,
                                           "webdriver": await self.page.evaluate("navigator.webdriver")}
                    self.closed = True
                else:
                    await self.page.goto("https://www.goofish.com/", wait_until="domcontentloaded", timeout=30000)
                while not self.closed and time.monotonic() < self.deadline and not self.failure:
                    await asyncio.sleep(0.5)
                if self.failure:
                    self.log("official_browser_stopped", reason=self.failure)
                elif not self.closed:
                    self.failure = "browser_session_expired"
                if self.tasks:
                    await asyncio.wait(self.tasks, timeout=2)
                session = await self.context.new_cdp_session(self.page)
                await session.send("Browser.close")
                browser = None
        except (BrowserError, OSError, ValueError, subprocess.SubprocessError) as error:
            reason = str(error) if type(error) is ValueError else ""
            safe_reason = reason if reason.replace("_", "").isalpha() and len(reason) < 64 else "browser_flow_failed"
            self.failure = self.failure or safe_reason
            self.log("official_browser_error", error_class=type(error).__name__, reason=self.failure)
        finally:
            if self.context is not None:
                try:
                    self.inspection = await self.describe()
                    self.cookies = await self.context.cookies()
                    self.inspection["long_cookie_names"] = self.long_cookie_names()
                    audit = STATE / "last-browser-result.json"
                    temporary = audit.with_suffix(".tmp")
                    temporary.write_text(json.dumps(self.inspection, indent=2))
                    os.chmod(temporary, 0o600)
                    os.replace(temporary, audit)
                except (BrowserError, OSError):
                    pass
            self.closed = True
            await self.changed()
            if browser is not None:
                try:
                    await browser.close()
                except BrowserError:
                    pass
            for process in [chrome, display]:
                if process is not None and process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
            if log is not None:
                log.close()
            if self.failure and (self.directory / "browser.private.log").is_file():
                error_log = STATE / "last-browser-error.private.log"
                shutil.copyfile(self.directory / "browser.private.log", error_log)
                os.chmod(error_log, 0o600)
            shutil.rmtree(self.directory)
