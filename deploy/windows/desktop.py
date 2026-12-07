"""Self-contained Windows local server, worker dispatcher and notification-area app."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import webbrowser

ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
for directory in (ROOT / "worker", ROOT / "backend"):
    sys.path.insert(0, str(directory))


def _replace_file(source, destination):
    delay = 0.01
    for attempt in range(10):
        try:
            os.replace(source, destination)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in {5, 32} or attempt == 9:
                raise
            time.sleep(delay)
            delay = min(delay * 2.0, 0.1)


def _write_json(path, value):
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=True), encoding="utf-8")
        _replace_file(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _health(origin):
    try:
        with urllib.request.urlopen(origin + "/health", timeout=2) as response:
            return json.load(response)
    except (OSError, ValueError):
        return {}


def _origin_valid(origin):
    from urllib.parse import urlsplit
    try:
        url = urlsplit(origin)
        return url.scheme == "http" and url.hostname == "127.0.0.1" and 1024 <= url.port <= 65535 and not url.username and url.path == ""
    except (ValueError, TypeError):
        return False


def _existing(data):
    from windows_runtime import process_identity
    value = _read_json(data / "running.json")
    origin = value.get("origin", "")
    if not _origin_valid(origin) or process_identity(value.get("pid")) != value.get("identity"):
        return None
    return value if _health(origin).get("desktop_instance") == value.get("instance") else None


def _child_stream(data, mode):
    path = Path(os.environ.get("SAAS_DESKTOP_LOG_FILE", str(data / "logs" / (mode + ".log"))))
    stream = path.open("a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream
    return stream


def _run_child(mode):
    import _thread
    import traceback
    from windows_runtime import watch_stop, wait_worker_gate, register_process
    wait_worker_gate()
    data = Path(os.environ["SAAS_DESKTOP_DATA_DIR"])
    stream = _child_stream(data, mode)
    try:
        os.chdir(ROOT / ("worker" if mode == "worker" else "backend"))
        if mode == "api":
            import uvicorn
            config = uvicorn.Config("app:app", host="127.0.0.1", port=int(os.environ["SAAS_DESKTOP_PORT"]),
                access_log=False, log_level="info", loop="asyncio", use_colors=False, proxy_headers=False)
            server = uvicorn.Server(config)
            stop = watch_stop(lambda: setattr(server, "should_exit", True))
            register_process()
            server.run()
        elif mode == "consumer":
            import job_consumer
            stop = watch_stop(_thread.interrupt_main)
            register_process()
            sys.argv = ["job_consumer"]
            job_consumer.main()
        elif mode == "worker":
            sys.path.insert(0, str(ROOT / "worker"))
            sys.argv = [str(ROOT / "worker/main.py")]
            runpy.run_path(str(ROOT / "worker/main.py"), run_name="__main__")
        return 0
    except KeyboardInterrupt:
        return 0
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
    except Exception as error:
        # Log unhandled child exceptions and exit cleanly instead of letting
        # PyInstaller's windowed bootloader block the dead process on a popup.
        try:
            traceback.print_exception(error, file=stream)
            stream.flush()
        except OSError:
            pass
        return 1
    finally:
        try:
            stream.flush()
            stream.close()
        except OSError:
            pass


class LocalServer:
    def __init__(self, data):
        from windows_runtime import private_directory
        self.data = private_directory(data)
        for name in ("logs", "tenants", "updates"):
            private_directory(self.data / name)
        self.instance = uuid.uuid4().hex
        self.origin = ""
        self.children = []
        self.streams = []
        self.stopping = threading.Event()
        self.job = None
        self.stop_event = None
        self.failed = False
        self.environment = None

    def _configuration(self):
        from ai_customer_service import ensure_development_master_key
        preferences = _read_json(self.data / "preferences.json")
        preferred = preferences.get("port", 8097)
        if type(preferred) is not int or not 1024 <= preferred <= 65535:
            preferred = 8097
        probe = socket.socket()
        try:
            try:
                probe.bind(("127.0.0.1", preferred))
            except OSError:
                probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        finally:
            probe.close()
        self.origin = f"http://127.0.0.1:{port}"
        _write_json(self.data / "preferences.json", {"port": port})
        environment = {key: value for key, value in os.environ.items()
            if not key.startswith(("SAAS_", "XIAN_YU_", "MODEL_", "SSH_")) and key not in {"API_KEY", "COOKIES_STR", "GH_TOKEN", "GITHUB_TOKEN"}}
        environment.update(SAAS_DB=str(self.data / "saas.db"), SAAS_TENANTS_DIR=str(self.data / "tenants"),
            SAAS_DESKTOP_DATA_DIR=str(self.data), SAAS_DESKTOP_PORT=str(port), SAAS_DESKTOP_INSTANCE=self.instance,
            SAAS_DEPLOYMENT_MODE="desktop", SAAS_ENV="desktop", SAAS_COOKIE_SECURE="0", SAAS_PUBLIC_ORIGIN=self.origin,
            SAAS_TRUSTED_HOSTS=f"127.0.0.1:{port}", SAAS_CURRENT_ROOT=str(ROOT), SAAS_BOT_ROOT=str(ROOT / "worker"),
            SAAS_BOT_PYTHON=sys.executable, SAAS_BOT_PYTHONPATH=os.pathsep.join([str(ROOT / "worker"), str(ROOT / "backend")]),
            SAAS_WORKER_AI_PROXY_URL=self.origin + "/internal/v1", SAAS_LOGIN_TRANSPORT="http",
            SAAS_UPDATE_STATUS_DIR=str(self.data / "updates/status"), SAAS_RESTORE_WORKERS="1",
            SAAS_PLATFORM_AI_BASE_URL="", SAAS_PLATFORM_AI_KEY="", SAAS_PLATFORM_AI_MODEL="",
            PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1", PYTHONUTF8="1")
        if getattr(sys, "frozen", False):
            environment["SAAS_DESKTOP_FROZEN"] = "1"
        previous = os.environ.get("SAAS_DB")
        os.environ["SAAS_DB"] = environment["SAAS_DB"]
        try:
            environment["SAAS_AI_MASTER_KEY"] = ensure_development_master_key(self.data / "ai-master-key", self.data / "tenants")
        finally:
            if previous is None:
                os.environ.pop("SAAS_DB", None)
            else:
                os.environ["SAAS_DB"] = previous
        self.environment = environment

    def _spawn(self, mode):
        from windows_runtime import spawn_worker
        command = [sys.executable, "--" + mode] if getattr(sys, "frozen", False) else [sys.executable, str(Path(__file__).resolve()), "--" + mode]
        log = (self.data / "logs" / (mode + ".log")).open("a", encoding="utf-8", buffering=1)
        self.streams.append(log)
        process = spawn_worker(command, env=self.environment, cwd=str(ROOT), log=log)
        self.children.append(process)
        return process

    def start(self):
        import win32event
        mutex = win32event.CreateMutex(None, False, "Local\\XianyuSaaS-port-startup")
        acquired = win32event.WaitForSingleObject(mutex, 60_000)
        if acquired not in {win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED}:
            mutex.Close()
            raise RuntimeError("another local server is still starting")
        try:
            return self._start()
        finally:
            win32event.ReleaseMutex(mutex)
            mutex.Close()

    def _start(self):
        from windows_runtime import create_job, process_identity, watch_stop
        self._configuration()
        self.job = create_job()
        self.stop_event = watch_stop(self.stopping.set)
        api = self._spawn("api")
        end = time.monotonic() + 60
        while time.monotonic() < end:
            if api.poll() is not None:
                raise RuntimeError("local API exited during startup")
            status = _health(self.origin)
            if status.get("ok") is True and status.get("desktop_instance") == self.instance:
                break
            time.sleep(0.25)
        else:
            raise RuntimeError("local API did not become ready")
        self._spawn("consumer")
        _write_json(self.data / "running.json", {"pid": os.getpid(), "identity": process_identity(os.getpid()),
            "origin": self.origin, "instance": self.instance, "version": "0.5.1"})
        return self.origin + "/xianyu-saas/"

    def close(self):
        from windows_runtime import process_identity, request_stop
        self.stopping.set()
        for process in reversed(self.children):
            if process.poll() is None:
                request_stop(process.pid, process_identity(process.pid))
        end = time.monotonic() + 25
        for process in reversed(self.children):
            try:
                process.wait(timeout=max(0.1, end - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if self.job is not None:
            self.job.Close()
            self.job = None
        for stream in self.streams:
            stream.close()
        if _read_json(self.data / "running.json").get("instance") == self.instance:
            (self.data / "running.json").unlink(missing_ok=True)

    def monitor(self, notify):
        while not self.stopping.wait(1):
            if any(process.poll() is not None for process in self.children):
                self.failed = True
                self.stopping.set()
                break
        notify()


def _check_runtime(output):
    import importlib.metadata
    import qrcode
    import psutil
    import win32job
    from openai import OpenAI
    sys.path.insert(0, str(ROOT / "worker"))
    worker = runpy.run_path(str(ROOT / "worker/main.py"), run_name="windows_worker_check")
    assert callable(worker["XianyuLive"]) and callable(worker["load_private_json_file"])
    client = OpenAI(api_key="offline-diagnostics-key", base_url="http://127.0.0.1:1/v1")
    client.close()
    assert qrcode.make("offline-runtime-check").size[0] > 0
    record = {"ok": True, "frozen": bool(getattr(sys, "frozen", False)), "worker_imported": True,
        "openai_client_initialized": True, "qr_renderer_available": True, "platform_requests": 0,
        "dependencies": {name: importlib.metadata.version(name) for name in ("openai", "websockets", "requests", "cryptography", "psutil")}}
    output.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return 0


def _show_error():
    import ctypes
    ctypes.windll.user32.MessageBoxW(None, "\u672c\u5730\u670d\u52a1\u542f\u52a8\u5931\u8d25\uff0c\u8bf7\u67e5\u770b\u6570\u636e\u76ee\u5f55\u4e2d\u7684 logs\u3002", "\u95f2\u9c7c\u591a\u5e97\u94fa\u52a9\u624b", 0x10)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", action="store_true")
    parser.add_argument("--consumer", action="store_true")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--check-runtime", action="store_true")
    parser.add_argument("--diagnostics-output", type=Path)
    args = parser.parse_args(argv)
    if args.check_runtime:
        if args.diagnostics_output is None:
            parser.error("--check-runtime requires --diagnostics-output")
        return _check_runtime(args.diagnostics_output)
    if sys.platform != "win32":
        raise RuntimeError("this launcher requires Windows")
    for mode in ("api", "consumer", "worker"):
        if getattr(args, mode):
            return _run_child(mode)
    import win32api
    import win32event
    from windows_runtime import private_directory, request_stop
    data = args.data_dir or Path(os.environ["LOCALAPPDATA"]) / "XianyuSaaS"
    data = private_directory(data.resolve())
    mutex = win32event.CreateMutex(None, False, "Local\\XianyuSaaS-" + hashlib.sha256(str(data).casefold().encode()).hexdigest())
    acquired = win32event.WaitForSingleObject(mutex, 0)
    if acquired not in {win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED}:
        existing = _existing(data)
        if existing:
            if args.stop:
                request_stop(existing["pid"], existing["identity"])
            elif not args.no_browser:
                webbrowser.open(existing["origin"] + "/xianyu-saas/")
        mutex.Close()
        return 0 if existing else 2
    if args.stop:
        win32event.ReleaseMutex(mutex)
        mutex.Close()
        return 0
    server = LocalServer(data)
    icon = None
    try:
        url = server.start()
        if not args.no_browser:
            webbrowser.open(url)
        if args.headless:
            server.monitor(lambda: None)
        else:
            import pystray
            from PIL import Image
            def quit_app(_icon, _item=None):
                server.stopping.set()
                _icon.stop()
            icon = pystray.Icon("XianyuSaaS", Image.open(ROOT / "deploy/windows/app.ico"), "\u95f2\u9c7c\u591a\u5e97\u94fa\u52a9\u624b",
                pystray.Menu(pystray.MenuItem("\u6253\u5f00\u5de5\u4f5c\u53f0", lambda: webbrowser.open(url), default=True),
                             pystray.MenuItem("\u9000\u51fa", quit_app)))
            threading.Thread(target=server.monitor, args=(icon.stop,), daemon=True).start()
            icon.run()
        if server.failed:
            raise RuntimeError("local service exited unexpectedly")
        return 0
    except Exception as error:
        import traceback
        with (data / "logs/launcher.log").open("a", encoding="utf-8") as output:
            traceback.print_exception(error, file=output)
        if not args.headless:
            _show_error()
        return 1
    finally:
        if icon is not None:
            icon.stop()
        server.close()
        win32event.ReleaseMutex(mutex)
        mutex.Close()


if __name__ == "__main__":
    raise SystemExit(main())
