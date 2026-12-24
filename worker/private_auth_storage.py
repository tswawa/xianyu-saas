"""Keep account login cookies, their scopes and renewal timing in private files."""

import copy
import hashlib
import io
import json
import os
import re
import stat
import time
import uuid
from http.cookiejar import CookieJar, LWPCookieJar, LoadError


MTOP_COOKIE_NAMES = frozenset({"_m_h5_tk", "_m_h5_tk_enc"})
MAX_COOKIE_FILE_BYTES = 256 * 1024
MAX_SHORT_COOKIE_VALUE_CHARS = 8192


def parse_cookie_header(cookie_header):
    if not isinstance(cookie_header, str):
        return {}
    cookies = {}
    for part in cookie_header.split(";"):
        name, separator, value = part.strip().partition("=")
        if not separator or not name or any(character in name for character in "\r\n;="):
            continue
        if any(character in value for character in "\r\n;"):
            continue
        cookies[name] = value
    return cookies


def cookie_header(cookies):
    return "; ".join(
        f"{name}={value}"
        for name, value in cookies.items()
        if isinstance(name, str)
        and isinstance(value, str)
        and name
        and not any(character in name for character in "\r\n;=")
        and not any(character in value for character in "\r\n;")
    )


def _replace_file(source, destination):
    if os.name != "nt":
        os.replace(source, destination)
        return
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


class PrivateAuthStorage:
    def __init__(self, state_dir):
        self.state_dir = os.path.abspath(state_dir)
        self.long_cookie_path = os.path.join(self.state_dir, "cookies.txt")
        self.short_cookie_path = os.path.join(self.state_dir, "mtop_cookies.json")
        self.snapshot_path = os.path.join(self.state_dir, "passport_cookies.lwp")
        self.renewal_path = os.path.join(self.state_dir, "passport_renewal.json")
        self.baseline_fingerprint = None
        self.authorized_at = 0.0

    @staticmethod
    def _baseline_digest(header):
        values = parse_cookie_header(header)
        raw = json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(raw).hexdigest()

    def load_cookie_jar(self, fallback=""):
        baseline = self.load_long_cookie_header(fallback)
        try:
            raw = self._read_regular_file(self.snapshot_path, MAX_COOKIE_FILE_BYTES, require_private=True)
        except FileNotFoundError:
            return None
        marker = re.search(r"^# baseline-sha256=([a-f0-9]{64})$", raw, re.MULTILINE)
        digest = self._baseline_digest(baseline)
        if marker is None or marker.group(1) != digest:
            return None
        jar = LWPCookieJar()
        try:
            jar._really_load(io.StringIO(raw), "<private-login-cookies>", True, False)
        except (LoadError, TypeError, ValueError) as error:
            raise RuntimeError("login cookie snapshot is invalid") from error
        issued = re.search(r"^# authorized-at=([0-9.]+)$", raw, re.MULTILINE)
        self.authorized_at = float(issued.group(1)) if issued else time.time()
        self.baseline_fingerprint = digest
        return jar

    def _current_baseline(self):
        baseline = self.load_long_cookie_header()
        if self.baseline_fingerprint != self._baseline_digest(baseline):
            raise RuntimeError("login credentials were replaced")
        return baseline

    def persist_session_cookies(self, cookies):
        if self.baseline_fingerprint is None or not isinstance(cookies, CookieJar):
            return
        baseline = self._current_baseline()
        expected_user = parse_cookie_header(baseline).get("unb")
        jar = LWPCookieJar()
        for cookie in cookies:
            domain = str(cookie.domain or "").lstrip(".").lower()
            if domain != "goofish.com" and not domain.endswith(".goofish.com"):
                continue
            if cookie.name == "unb" and cookie.value != expected_user:
                raise RuntimeError("login account changed")
            jar.set_cookie(copy.copy(cookie))
        raw = (
            "#LWP-Cookies-2.0\n"
            f"# baseline-sha256={self.baseline_fingerprint}\n"
            f"# authorized-at={self.authorized_at:.6f}\n"
            + jar.as_lwp_str(ignore_discard=True, ignore_expires=True)
        )
        try:
            previous = self._read_regular_file(self.snapshot_path, MAX_COOKIE_FILE_BYTES, require_private=True)
        except FileNotFoundError:
            previous = None
        if raw != previous:
            self._write_private_file(self.snapshot_path, raw)

    def load_renewal_state(self):
        self._current_baseline()
        try:
            raw = self._read_regular_file(self.renewal_path, 8192, require_private=True)
        except FileNotFoundError:
            return {}
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise RuntimeError("renewal state is invalid")
        return value if value.get("baseline") == self.baseline_fingerprint else {}

    def save_renewal_state(self, value):
        self._current_baseline()
        payload = dict(value, baseline=self.baseline_fingerprint)
        self._write_private_file(self.renewal_path, json.dumps(payload, separators=(",", ":")))

    def _write_private_file(self, target, content):
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        temporary = os.path.join(self.state_dir, f".auth.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            _replace_file(temporary, target)
            os.chmod(target, 0o600)
            if os.name != "nt":
                directory = os.open(self.state_dir, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    @staticmethod
    def _read_regular_file(path, maximum_bytes, *, require_private=False):
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = None
        try:
            descriptor = os.open(path, flags)
            file_stat = os.fstat(descriptor)
            if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size > maximum_bytes:
                raise RuntimeError("private auth file is invalid")
            private = stat.S_IMODE(file_stat.st_mode) == 0o600
            if require_private and os.name == "nt":
                from windows_runtime import private_file
                private = private_file(path, file_stat)
            if require_private and not private:
                raise RuntimeError("private auth file mode is invalid")
            with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
                descriptor = None
                return handle.read()
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def request_catalog_refresh(self, account_ref, requested_at):
        """Notify the shop consumer without copying any inbox data or credentials."""
        self._write_private_file(
            os.path.join(self.state_dir, 'catalog_refresh.json'),
            json.dumps({'version': 1, 'account_ref': account_ref, 'requested_at': requested_at},
                       allow_nan=False, separators=(',', ':')),
        )

    def load_long_cookie_header(self, fallback=""):
        """读取长期 Cookie 基线；文件不存在时兼容现有环境变量注入。"""
        try:
            raw = self._read_regular_file(
                self.long_cookie_path, MAX_COOKIE_FILE_BYTES
            )
        except FileNotFoundError:
            raw = fallback
        return cookie_header(parse_cookie_header(raw.strip()))

    def load_short_cookies(self):
        try:
            raw = self._read_regular_file(
                self.short_cookie_path, 32 * 1024, require_private=True
            )
        except FileNotFoundError:
            return {}
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("mtop cookie file is invalid") from exc
        if not isinstance(payload, dict) or set(payload) - MTOP_COOKIE_NAMES:
            raise RuntimeError("mtop cookie file contains unsupported fields")
        normalized = {}
        for name, value in payload.items():
            if (
                name not in MTOP_COOKIE_NAMES
                or not isinstance(value, str)
                or not value
                or len(value) > MAX_SHORT_COOKIE_VALUE_CHARS
                or any(character in value for character in "\r\n;")
            ):
                raise RuntimeError("mtop cookie value is invalid")
            normalized[name] = value
        return normalized

    def merged_cookie_header(self, fallback=""):
        merged = parse_cookie_header(self.load_long_cookie_header(fallback))
        merged.update(self.load_short_cookies())
        return cookie_header(merged)

    @staticmethod
    def _cookie_mapping(cookies):
        values = {}
        if hasattr(cookies, "__iter__") and not isinstance(cookies, dict):
            try:
                for item in cookies:
                    name = str(item.name)
                    value = str(item.value)
                    if name in MTOP_COOKIE_NAMES:
                        values[name] = value
                return values
            except (AttributeError, TypeError):
                pass
        if hasattr(cookies, "items"):
            for name, value in cookies.items():
                if str(name) in MTOP_COOKIE_NAMES:
                    values[str(name)] = str(value)
        return values

    def persist_short_cookies(self, cookies):
        """仅原子写入白名单短期 Cookie，绝不触碰 cookies.txt。"""
        values = self._cookie_mapping(cookies)
        values = {
            name: value
            for name, value in values.items()
            if value
            and len(value) <= MAX_SHORT_COOKIE_VALUE_CHARS
            and not any(character in value for character in "\r\n;")
        }
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        temporary_path = os.path.join(
            self.state_dir,
            f".mtop_cookies.{os.getpid()}.{uuid.uuid4().hex}.tmp",
        )
        descriptor = None
        try:
            descriptor = os.open(
                temporary_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                descriptor = None
                json.dump(values, handle, ensure_ascii=True, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            _replace_file(temporary_path, self.short_cookie_path)
            os.chmod(self.short_cookie_path, 0o600)
            if os.name != "nt":
                directory_descriptor = os.open(self.state_dir, os.O_RDONLY)
                try:
                    os.fsync(directory_descriptor)
                finally:
                    os.close(directory_descriptor)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass
        return values
