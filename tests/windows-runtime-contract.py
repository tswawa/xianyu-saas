"""Native Windows supervision contracts using an offline dummy Worker."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


@unittest.skipUnless(os.name == "nt", "Windows process APIs")
class WindowsRuntimeContracts(unittest.TestCase):
    def setUp(self):
        import windows_runtime as runtime
        self.runtime = runtime
        self.temp = tempfile.TemporaryDirectory(prefix="xianyu-native-worker-")
        self.root = runtime.private_directory(Path(self.temp.name) / "fixture")
        self.code = self.root / "code"
        self.data = self.root / "data"
        self.code.mkdir()
        self.data.mkdir()
        (self.code / "main.py").write_text(
            "import sys,os,threading\n"
            "from windows_runtime import wait_worker_gate,watch_stop,process_identity,stop_name,register_process\n"
            "wait_worker_gate()\n"
            "stop=threading.Event()\n"
            "event=watch_stop(stop.set)\n"
            "register_process()\n"
            "print(stop_name(os.getpid(),process_identity(os.getpid())),flush=True)\n"
            "print('OFFLINE_WORKER_READY',flush=True)\n"
            "stop.wait(60)\n", encoding="utf-8")
        self.log = (self.root / "fixture.log").open("w+", encoding="utf-8")
        self.process = None

    def tearDown(self):
        if self.process is not None and self.process.poll() is None:
            self.process.send_signal(9)
            self.process.wait(timeout=5)
        if self.process is not None:
            self.process.close()
        self.log.close()
        self.temp.cleanup()

    def spawn(self):
        environment = dict(os.environ, XIAN_YU_DATA_DIR=str(self.data),
            PRODUCTS_CONFIG_FILE=str(self.data / "products_config.json"),
            REPLY_RULES_FILE=str(self.data / "reply_rules.json"),
            PYTHONPATH=str(ROOT / "backend"), PYTHONUTF8="1")
        self.process = self.runtime.spawn_worker([sys.executable, str(self.code / "main.py")],
            env=environment, cwd=str(self.code), log=self.log, memory_mib=128)
        end = time.monotonic() + 5
        while time.monotonic() < end:
            self.log.seek(0)
            if "OFFLINE_WORKER_READY" in self.log.read():
                return self.process
            self.assertIsNone(self.process.poll())
            time.sleep(0.05)
        self.fail("offline Worker did not become ready")

    def test_worker_handle_identity_scope_metrics_and_graceful_stop(self):
        import signal
        process = self.spawn()
        identity = self.runtime.process_identity(process.pid)
        self.assertTrue(self.runtime.expected_worker(process.pid, sys.executable, str(self.code / "main.py"), str(self.code), str(self.data)), self.runtime.process_command(process.pid))
        self.assertFalse(self.runtime.expected_worker(process.pid, sys.executable, str(self.code / "main.py"), str(self.code), str(self.root / "foreign")))
        sample = self.runtime.ProcReader().read(process.pid)
        self.assertEqual(sample["identity"], identity)
        self.assertEqual(sample["memory_limit_bytes"], 128 * 1024 * 1024)
        self.assertGreater(sample["rss_bytes"], 0)
        self.assertGreaterEqual(sample["uptime_seconds"], 0)
        self.log.seek(0)
        output = self.log.read()
        self.assertIn(self.runtime.stop_name(process.pid, identity), output, "process creation identity differs between parent and child")
        self.assertTrue(self.runtime.request_stop(process.pid, identity), "the worker stop event is missing")
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertFalse(self.runtime.process_alive(process.pid))

    def test_job_handle_close_reaps_owned_worker(self):
        process = self.spawn()
        process.job.Close()
        process.job = None
        self.assertIsNotNone(process.wait(timeout=5))
        self.assertFalse(self.runtime.process_alive(process.pid))

    def test_real_supervisor_registers_and_stops_windows_process(self):
        import bot_manager as manager
        process = self.spawn()
        original = manager.BOT_ROOT, manager.BOT_MAIN, manager.BOT_PYTHON, manager.TENANTS_ROOT
        try:
            manager.BOT_ROOT, manager.BOT_MAIN, manager.BOT_PYTHON = self.code, str(self.code / "main.py"), sys.executable
            target = self.root / "tenants" / "1"
            target.mkdir(parents=True)
            # Scope is checked against the actual process environment, not its PID alone.
            self.assertFalse(manager._expected_worker_pid(1, process.pid))
            self.assertTrue(manager._pid_alive(process.pid))
            self.assertEqual(manager._proc_start_time(process.pid), self.runtime.process_identity(process.pid))
            stopped, reason = manager._terminate_process(process)
            self.assertTrue(stopped, reason)
            self.assertEqual(reason, "stopped")
        finally:
            manager.BOT_ROOT, manager.BOT_MAIN, manager.BOT_PYTHON, manager.TENANTS_ROOT = original

    def test_actual_worker_private_settings_and_cookie_state_on_ntfs(self):
        sys.path.insert(0, str(ROOT / "worker"))
        import runpy
        from account_storage import AccountStorage
        from private_auth_storage import PrivateAuthStorage
        worker = runpy.run_path(str(ROOT / "worker/main.py"), run_name="offline_worker_contract")
        storage = AccountStorage(self.root / "tenants")
        storage.ensure_account_dir(1, "default")
        settings = {"version": 1, "enabled": True}
        import json
        path = storage.write_text(1, "default", "automation_settings.json", json.dumps(settings))
        self.assertEqual(worker["load_private_json_file"](path, dict), settings)
        directory = storage.account_dir(1)
        (directory / "cookies.txt").write_text("unb=100001; synthetic=offline-only", encoding="utf-8")
        auth = PrivateAuthStorage(str(directory))
        values = {"_m_h5_tk": "SYNTHETIC_OFFLINE_TOKEN", "_m_h5_tk_enc": "SYNTHETIC_OFFLINE_ENCODING"}
        auth.persist_short_cookies(values)
        self.assertEqual(auth.load_short_cookies(), values)
        self.assertTrue(self.runtime.private_file(directory / "mtop_cookies.json"))

    def test_directory_handle_reads_and_removes_only_regular_file(self):
        path = self.data / "image.png"
        path.write_bytes(b"offline image fixture")
        self.assertTrue(self.runtime.private_file(path))
        directory = self.runtime.Directory(self.data)
        try:
            descriptor = directory.open(path.name)
            try:
                self.assertEqual(os.read(descriptor, 100), b"offline image fixture")
            finally:
                os.close(descriptor)
            directory.unlink(path.name)
            self.assertFalse(path.exists())
            with self.assertRaises(OSError):
                directory.open("../foreign")
        finally:
            directory.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
