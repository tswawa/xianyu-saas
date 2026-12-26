"""Exercise the real Windows launcher and local API with synthetic data only."""
from __future__ import annotations

import argparse
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", type=Path)
    parser.add_argument("--tray", action="store_true")
    args = parser.parse_args()
    if os.name != "nt":
        print("Windows standalone contracts require a Windows runner")
        return 0
    from windows_runtime import private_directory, process_alive
    data = private_directory(Path(tempfile.mkdtemp(prefix="xianyu-windows-contract-")) / "local state")
    command = [str(args.executable)] if args.executable else [sys.executable, str(ROOT / "deploy/windows/desktop.py")]
    log = (data / "test-launcher.log").open("wb")
    process = None
    phases = []
    username, password = "windows-test-owner", secrets.token_urlsafe(24)
    jar = CookieJar()
    http = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def launch():
        nonlocal process, origin
        flags = [] if args.tray else ["--headless"]
        process = subprocess.Popen([*command, "--data-dir", str(data), *flags, "--no-browser"], stdout=log, stderr=log)
        end = time.monotonic() + 70
        while time.monotonic() < end:
            assert process.poll() is None, "local launcher exited during startup"
            marker = data / "running.json"
            if marker.exists():
                value = json.loads(marker.read_text())
                origin = value["origin"]
                return value
            time.sleep(0.2)
        raise RuntimeError("local launcher startup timed out")

    def request(path, body=None, method=None):
        headers = {"Origin": origin, "X-SaaS-Browser-Intent": "browser-write"}
        raw = None if body is None else json.dumps(body).encode()
        if raw is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(origin + "/xianyu-saas/api" + path, data=raw, headers=headers, method=method)
        try:
            with http.open(req, timeout=15) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            payload = json.loads(error.read())
            raise RuntimeError(f"local_api_{error.code}_{path}_{payload.get('detail', '')}") from None

    def stop():
        if process is None or process.poll() is not None:
            return
        subprocess.run([*command, "--data-dir", str(data), "--stop", "--no-browser"], check=True, stdout=log, stderr=log, timeout=15)
        assert process.wait(timeout=40) == 0
        assert not (data / "running.json").exists()

    origin = ""
    try:
        first = launch()
        assert request("/version/public")[1]["version"] == "0.5.5"
        assert request("/auth/capabilities")[1]["first_registration_available"] is True
        result = request("/auth/register", {"username": username, "password": password})[1]
        assert result["role"] == "admin"
        request("/auth/login", {"username": username, "password": password})
        assert any(cookie.name == "xianyu_saas_desktop_session" for cookie in jar)
        phases.append("local-first-run-and-desktop-session")
        updates = request("/admin/updates")[1]
        assert updates["current"]["deployment"] == "desktop" and updates["capabilities"]["download"] is False
        phases.append("windows-update-capability-reported-correctly")
        notice = request("/version/notice")[1]
        assert notice["acknowledged"] is False
        request("/version/notice/acknowledge", {"version": "0.5.5", "acknowledged": True})
        phases.append("explicit-release-acknowledgement")
        notifications = request('/bot/notifications')[1]
        assert set(notifications['channels']) == {'smtp', 'qq', 'wecom'}
        assert not notifications['channels']['smtp']['configured'] and not notifications['mail_buyer_details']
        assert not notifications['enabled'] and not any(notifications['events'].values())
        phases.append('notifications-private-by-default')
        a = request("/bot/cards", {"name": "Offline pool A", "codes": [{"code": "SYNTHETIC-WINDOWS-ONLY-A"}]})[1]["pool"]["id"]
        b = request("/bot/cards", {"name": "Offline pool B", "codes": [{"code": "SYNTHETIC-WINDOWS-ONLY-B"}]})[1]["pool"]["id"]
        assert a != b and len(request("/bot/cards")[1]["pools"]) == 3
        saved = request("/bot/templates", {"template": {"name": "Offline material", "delivery": "material", "payload": "SYNTHETIC-WINDOWS-MATERIAL", "item_ids": [], "enabled": False}}, method="PUT")[1]["template"]
        assert request("/bot/templates/" + saved["id"])[1]["template"]["payload"] == "SYNTHETIC-WINDOWS-MATERIAL"
        phases.append("independent-card-pools-and-private-material-roundtrip")
        resources = request("/bot/resources")[1]
        assert isinstance(resources, dict)
        phases.append("native-resource-endpoint")
        secondary = subprocess.run([*command, "--data-dir", str(data), "--headless", "--no-browser"], stdout=log, stderr=log, timeout=15)
        assert secondary.returncode == 0 and process_alive(first["pid"])
        phases.append("single-instance-no-duplicate-server")
        stop()
        second = launch()
        assert second["instance"] != first["instance"]
        assert request("/me")[1]["username"] == username
        assert request("/version/notice")[1]["acknowledged"] is True
        assert any(value["id"] == a for value in request("/bot/cards")[1]["pools"])
        assert request("/bot/templates/" + saved["id"])[1]["template"]["payload"] == "SYNTHETIC-WINDOWS-MATERIAL"
        phases.append("restart-preserves-session-acknowledgement-stock-and-material")
        stop()
        result = {"ok": True, "executable": bool(args.executable), "tray": args.tray, "phases": phases, "real_account_operations": 0, "data_directory": str(data)}
        print(json.dumps(result))
        (data / "results.json").write_text(json.dumps(result, indent=2))
        return 0
    finally:
        try:
            stop()
        except Exception:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        log.close()


if __name__ == "__main__":
    raise SystemExit(main())
