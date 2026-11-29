"""Preserve scoped login cookies and read the latest credentials for shop synchronization."""

import copy
import hashlib
import io
import json
import re
import time
from http.cookiejar import LWPCookieJar, LoadError
from urllib.request import Request

MTOP_TARGET = "https://h5api.m.goofish.com/h5/"
MAX_SNAPSHOT_BYTES = 256 * 1024


def baseline_digest(header):
    values = {}
    for part in header.split(";"):
        name, separator, value = part.strip().partition("=")
        if separator and name:
            values[name] = value
    raw = json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def export_snapshot(cookies, baseline, authorized_at=None):
    jar = LWPCookieJar()
    for cookie in cookies:
        domain = str(cookie.domain or "").lstrip(".").lower()
        if domain == "goofish.com" or domain.endswith(".goofish.com"):
            jar.set_cookie(copy.copy(cookie))
    when = time.time() if authorized_at is None else float(authorized_at)
    return (
        "#LWP-Cookies-2.0\n"
        f"# baseline-sha256={baseline_digest(baseline)}\n"
        f"# authorized-at={when:.6f}\n"
        + jar.as_lwp_str(ignore_discard=True, ignore_expires=True)
    )


def latest_cookie_header(snapshot, baseline):
    if not snapshot:
        return baseline
    if len(snapshot.encode()) > MAX_SNAPSHOT_BYTES:
        raise ValueError("login cookie snapshot is too large")
    marker = re.search(r"^# baseline-sha256=([a-f0-9]{64})$", snapshot, re.MULTILINE)
    if marker is None or marker.group(1) != baseline_digest(baseline):
        return baseline
    jar = LWPCookieJar()
    try:
        jar._really_load(io.StringIO(snapshot), "<private-login-cookies>", True, False)
    except (LoadError, ValueError, TypeError) as error:
        raise ValueError("login cookie snapshot is invalid") from error
    request = Request(MTOP_TARGET)
    jar.add_cookie_header(request)
    return request.get_header("Cookie", "")
