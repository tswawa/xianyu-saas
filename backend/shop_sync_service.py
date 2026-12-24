"""Shared, side-effect-limited shop synchronization service.

The API and the durable job consumer both need the same account-scoped
snapshot update rules.  Keeping this module independent from ``app`` is
important: importing the consumer must not start FastAPI watchdogs or worker
recovery threads.
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable

from login_credentials import latest_cookie_header
from shop_sync import (
    PERSISTED_SYNC_CODES,
    SYNC_COOLDOWN_SECONDS,
    SYNC_MAX_SECONDS,
    REQUEST_INTERVAL,
    ShopSyncError,
    _circuit_until,
    check_sync_circuit,
    account_ref,
    note_sync,
    parse_cookie_header,
    reserve_sync,
    save_snapshot,
    save_sync_state,
    sync_shop,
)


class ShopSyncPersistenceError(RuntimeError):
    """A bounded error raised after platform verification but failed storage."""

    code = "sync_persistence_error"

    def __init__(self, message="店铺验证成功，但保存结果失败，请稍后重试"):
        super().__init__(message)


class ShopIdentityError(ShopSyncError):
    """An authenticated identity cannot replace another shop's private state."""

    def __init__(self, code="shop_identity_mismatch", target_account_key=None):
        messages = {
            "shop_identity_mismatch": "扫码账号与当前店铺不同，原资料未改动。请接入对应店铺或另存为新店铺。",
            "shop_already_connected": "这个闲鱼号已有保存的店铺，请接入已有店铺，避免重复绑定。",
            "shop_identity_unconfirmed": "店铺身份记录不一致，本次未覆盖资料，请先核对店铺。",
        }
        self.target_account_key = target_account_key
        super().__init__(code, messages[code])


def saved_shop_identity(db, read_secret, load_verified_snapshot, user_id, account):
    """Keep the durable binding authoritative even after credentials are cleared."""
    row = db.get_shop_account(user_id, account_id=int(account["id"]))
    if row is None or not row["enabled"]:
        raise ShopSyncPersistenceError("店铺已停用，本次结果未保存")
    refs = []
    raw = dict(row).get("account_ref")
    saved = load_verified_snapshot(user_id, str(row["account_key"]))
    for value in [raw, saved.get("account_ref") if saved else None]:
        if value:
            if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{16}", value):
                raise ShopIdentityError("shop_identity_unconfirmed")
            refs.append(value)
    header = read_secret(user_id, "cookies.txt", str(row["account_key"]))
    if header:
        try:
            _, cookies = parse_cookie_header(header)
            refs.append(account_ref(cookies))
        except ShopSyncError:
            if not refs:
                raise ShopIdentityError("shop_identity_unconfirmed") from None
    if len(set(refs)) > 1:
        raise ShopIdentityError("shop_identity_unconfirmed")
    return refs[0] if refs else ""


def check_shop_identity(db, read_secret, load_verified_snapshot, user_id, account, candidate_ref):
    bound = saved_shop_identity(db, read_secret, load_verified_snapshot, user_id, account)
    target = None
    for row in db.list_shop_accounts(user_id):
        if int(row["id"]) == int(account["id"]):
            continue
        other_ref = dict(row).get("account_ref")
        if not other_ref:
            try:
                other_ref = saved_shop_identity(db, read_secret, load_verified_snapshot, user_id, row)
            except ShopIdentityError:
                continue
        if other_ref == candidate_ref:
            target = str(row["account_key"])
            break
    if bound and bound != candidate_ref:
        raise ShopIdentityError(target_account_key=target)
    if target is not None:
        raise ShopIdentityError("shop_already_connected", target)


def control_lease_error(db, key, result) -> ShopSyncError:
    row = db.get_control_lease(key)
    deadline = max(float(row["lease_until"] or 0), float(row["cooldown_until"] or 0)) if row else 0
    code = "sync_cooldown" if result == "cooldown" else "sync_busy"
    return ShopSyncError(code, "店铺检测暂时等待，请稍后再试", max(1, deadline - time.time()))


class ShopConnectionCoordinator:
    """Persistent per-shop QR ownership; no lock/transaction spans platform I/O."""

    def __init__(self, db):
        self.db = db

    def acquire_qr(self, user_id, account_key, owner, seconds):
        """Explicit QR authorization does not inherit a completed sync's cooldown."""
        return self.acquire(
            user_id, account_key, owner, seconds, ignore_sync_cooldown=True,
        )

    def acquire(self, user_id, account_key, owner, seconds, *, ignore_sync_cooldown=False):
        account = self.db.get_shop_account(user_id, account_key=account_key)
        if account is None or not account["enabled"]:
            raise ShopSyncPersistenceError("店铺账号已停用")
        lease = {
            "key": f"shop-connect:{int(user_id)}:{int(account['id'])}",
            "sync_key": f"shop-sync:{int(user_id)}:{int(account['id'])}",
            "owner": owner, "user_id": int(user_id), "account_id": int(account["id"]),
            "generation": int(account["generation"] or 0),
        }
        result = self.db.reserve_shop_connection(
            lease["key"], owner, lease["sync_key"], lease_seconds=seconds,
            risk_until=_circuit_until(),
            ignore_sync_cooldown=ignore_sync_cooldown,
        )
        if result["code"] != "acquired":
            raise ShopSyncError(result["code"], "店铺连接暂时等待，请稍后再试", result["retry_after"])
        return lease

    def renew(self, lease, seconds):
        if not self.db.account_is_current(lease["user_id"], lease["account_id"], lease["generation"]):
            raise ShopSyncPersistenceError("店铺账号已变更，请重新扫码")
        if not self.db.renew_control_lease(lease["key"], lease["owner"], seconds):
            raise ShopSyncPersistenceError("扫码连接租约已失效，请重新扫码")

    def release(self, lease):
        self.db.release_control_lease(lease["key"], lease["owner"])

    def before_request(self, lease, seconds):
        check_sync_circuit()
        # Only this HTTP request holds global egress, never the user's scan.
        result = self.db.acquire_control_lease(
            "shop-sync:egress", lease["owner"], lease_seconds=seconds,
            cooldown_seconds=REQUEST_INTERVAL,
        )
        if result == "cooldown":
            row = self.db.get_control_lease("shop-sync:egress")
            remaining = float(row["cooldown_until"] or 0) - time.time() if row else 0
            if 0 < remaining <= REQUEST_INTERVAL:
                # The bounded rate interval is not a retry loop; no lock or
                # reservation is held while waiting between QR HTTP calls.
                time.sleep(remaining)
                result = self.db.acquire_control_lease(
                    "shop-sync:egress", lease["owner"], lease_seconds=seconds,
                    cooldown_seconds=REQUEST_INTERVAL,
                )
        if result != "acquired":
            raise control_lease_error(self.db, "shop-sync:egress", result)
        try:
            check_sync_circuit()
        except Exception:
            self.after_request(lease)
            raise

    def after_request(self, lease):
        self.db.release_control_lease("shop-sync:egress", lease["owner"])


def run_shop_sync_inner(*, connection_lease=None, **kwargs) -> dict:
    """Keep per-shop ownership through validation AND durable persistence."""
    db, user_id = kwargs["db"], kwargs["user_id"]
    account = kwargs.get("account") or db.ensure_default_shop_account(user_id)
    if account is None:
        raise ShopSyncPersistenceError()
    kwargs["account"] = account
    coordinator = ShopConnectionCoordinator(db)
    owned_here = connection_lease is None
    lease = connection_lease or coordinator.acquire(
        user_id, str(account["account_key"]),
        f"sync:{os.getpid()}:{threading.get_ident()}:{time.time_ns()}", SYNC_MAX_SECONDS + 120,
    )
    identity_key = ""
    try:
        if (lease["user_id"] != int(user_id) or lease["account_id"] != int(account["id"])
                or lease["generation"] != int(account["generation"] or 0)):
            raise ShopSyncPersistenceError("店铺账号已变更，请重新扫码")
        _, candidate = parse_cookie_header(kwargs["cookie_header"])
        identity_key = f"shop-identity:{int(user_id)}:{account_ref(candidate)}"
        result = db.acquire_control_lease(identity_key, lease["owner"],
            lease_seconds=SYNC_MAX_SECONDS + 120, cooldown_seconds=0)
        if result != "acquired":
            raise control_lease_error(db, identity_key, result)

        def ensure_owned():
            coordinator.renew(lease, SYNC_MAX_SECONDS + 120)
            if not db.renew_control_lease(identity_key, lease["owner"], SYNC_MAX_SECONDS + 120):
                raise ShopSyncPersistenceError("店铺身份保存租约已失效，本次未保存")

        ensure_owned()
        return _run_shop_sync_owned(**kwargs, ensure_connection=ensure_owned)
    finally:
        if identity_key:
            db.release_control_lease(identity_key, lease["owner"])
        if owned_here:
            coordinator.release(lease)


def _run_shop_sync_owned(
    *,
    db,
    read_secret: Callable,
    write_secret: Callable,
    load_verified_snapshot: Callable,
    sync_account_state: Callable,
    user_id: int,
    cookie_header: str,
    replace_cookie: bool,
    account,
    sync_func: Callable = sync_shop,
    reserve_sync_func: Callable = reserve_sync,
    lease_owner_prefix: str = "sync",
    before_replace_persist: Callable | None = None,
    ensure_connection: Callable = lambda: None,
    refresh_guard: Callable | None = None,
    credential_snapshot: str | None = None,
    authorization_observer: Callable | None = None,
) -> dict:
    """Verify a Cookie and atomically persist the account snapshot.

    ``cookie_header`` is supplied directly only by the API's synchronous
    login/replacement path.  The consumer passes a Cookie read from the
    account's private directory.  Job payloads never reach this function.
    All platform calls and writes remain account-scoped and the durable
    control lease protects API/consumer overlap across processes.
    """
    if account is None:
        account = db.ensure_default_shop_account(user_id)
    if account is None:
        raise ShopSyncPersistenceError("店铺账号状态不可用，请稍后重试")

    account_key = str(account["account_key"])
    account_id = int(account["id"])
    try:
        account_generation = int(account["generation"] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        # ``DB`` migrates old installations before returning rows.  Keep the
        # fallback for narrow test doubles and legacy callers.
        account_generation = 0

    def ensure_account_current() -> None:
        ensure_connection()
        try:
            current = db.get_shop_account(user_id, account_id=account_id)
            current_generation = int(current["generation"] or 0) if current is not None else -1
        except (KeyError, IndexError, TypeError, ValueError):
            current = None
            current_generation = -1
        if (
            current is None
            or not bool(current["enabled"])
            or current_generation != account_generation
        ):
            raise ShopSyncPersistenceError("店铺已删除或停用，本次同步结果已丢弃")
        if refresh_guard is not None:
            refresh_guard()

    ensure_account_current()
    previous_cookie = read_secret(user_id, "cookies.txt", account_key) if replace_cookie else ""
    previous_snapshot = load_verified_snapshot(user_id, account_key) if replace_cookie else None
    previous_credentials = read_secret(user_id, "passport_cookies.lwp", account_key) if replace_cookie else ""
    previous_short = read_secret(user_id, "mtop_cookies.json", account_key) if replace_cookie else ""
    attempted_account_ref = ""
    sync_lease_owner = ""
    sync_lease_key = ""
    egress_lease_key = ""
    try:
        normalized, _ = parse_cookie_header(cookie_header)
        if not replace_cookie:
            saved, _ = parse_cookie_header(read_secret(user_id, "cookies.txt", account_key))
            if saved != normalized:
                raise ShopSyncPersistenceError("店铺登录信息已更新，请重新检测")
        _, attempted_cookies = parse_cookie_header(normalized)
        attempted_account_ref = account_ref(attempted_cookies)
        check_shop_identity(db, read_secret, load_verified_snapshot, user_id, account, attempted_account_ref)

        check_sync_circuit()
        sync_lease_key = f"shop-sync:{int(user_id)}:{int(account['id'])}"
        sync_lease_owner = (
            f"{lease_owner_prefix}:{os.getpid()}:{threading.get_ident()}:{time.time_ns()}"
        )
        # The in-process gate in ``shop_sync`` cannot coordinate the API and
        # the separate consumer. A short-lived persistent egress lease keeps
        # platform requests serialized across processes and machines sharing
        # the same SQLite control plane.
        egress_lease_key = "shop-sync:egress"
        egress_result = db.acquire_control_lease(
            egress_lease_key,
            sync_lease_owner,
            lease_seconds=SYNC_MAX_SECONDS + 120,
            cooldown_seconds=0,
        )
        if egress_result != "acquired":
            raise control_lease_error(db, egress_lease_key, egress_result)

        check_sync_circuit()
        # An explicit login/replace is user-initiated and must never be blocked
        # by the anti-abuse cooldown that guards background syncs; otherwise the
        # first scan always fails and only a manual retry after the timer works.
        if replace_cookie:
            clear_cooldown = getattr(db, "arm_control_lease_cooldown", None)
            if callable(clear_cooldown):
                try:
                    clear_cooldown(sync_lease_key, 0)
                except (OSError, ValueError, TypeError):
                    pass
        cooldown = 0 if (replace_cookie or os.environ.get("SAAS_TESTING") == "1") else SYNC_COOLDOWN_SECONDS
        lease_result = db.acquire_control_lease(
            sync_lease_key, sync_lease_owner,
            lease_seconds=SYNC_MAX_SECONDS + 120, cooldown_seconds=cooldown,
        )
        if lease_result != "acquired":
            raise control_lease_error(db, sync_lease_key, lease_result)
        ensure_account_current()
        if replace_cookie:
            # Explicit login bypasses the anti-abuse check but still records the
            # sync time so following background syncs stay cooled down.
            note_sync(user_id, account_key)
        elif account_key == "default":
            reserve_sync_func(user_id)
        else:
            reserve_sync_func(user_id, account_key)
        request_header = normalized
        if not replace_cookie:
            request_header = latest_cookie_header(
                read_secret(user_id, "passport_cookies.lwp", account_key), normalized,
            )
            if not request_header:
                raise ShopSyncError("cookie_expired", "登录已过期，请重新扫码")
        if refresh_guard is not None:
            # An unattended request must not follow a mismatched refreshed
            # login, even if the baseline Cookie itself is still valid.
            _, merged = parse_cookie_header(request_header)
            if account_ref(merged) != attempted_account_ref:
                raise ShopIdentityError("shop_identity_unconfirmed")
            refresh_guard()
        snapshot = sync_func(request_header)
        ensure_account_current()
        if snapshot.get("account_ref") != attempted_account_ref:
            raise ShopIdentityError("shop_identity_unconfirmed")
        check_shop_identity(db, read_secret, load_verified_snapshot, user_id, account, attempted_account_ref)
    except ShopSyncError as error:
        # A failed replacement must not make a still-valid previous account
        # look broken. Checks against a saved Cookie do persist a blocking
        # result so the next status request can explain what needs attention.
        # A background read can race the Worker's cookie renewal. Only an
        # explicit platform challenge or restriction should block the shop.
        if (error.code in PERSISTED_SYNC_CODES and not replace_cookie
                and (refresh_guard is None or error.code in {
                    "verification_required", "risk_control", "account_restricted"})):
            try:
                ensure_account_current()
                save_sync_state(
                    user_id,
                    error.code,
                    str(error),
                    account_ref_value=attempted_account_ref,
                    account_key=account_key,
                )
            except ShopSyncPersistenceError:
                if refresh_guard is not None:
                    raise
            except OSError:
                pass
            sync_account_state(user_id, error.code, account=account)
        raise
    finally:
        if egress_lease_key and sync_lease_owner:
            db.release_control_lease(egress_lease_key, sync_lease_owner)
        if sync_lease_key and sync_lease_owner:
            db.release_control_lease(sync_lease_key, sync_lease_owner)

    try:
        ensure_account_current()
        check_shop_identity(db, read_secret, load_verified_snapshot, user_id, account, attempted_account_ref)
        if replace_cookie and before_replace_persist is not None:
            before_replace_persist()
            ensure_account_current()
            check_shop_identity(db, read_secret, load_verified_snapshot, user_id, account, attempted_account_ref)
        if replace_cookie:
            ensure_account_current()
            write_secret(user_id, "cookies.txt", normalized, account_key)
            write_secret(user_id, "passport_cookies.lwp", credential_snapshot or "", account_key)
            write_secret(user_id, "mtop_cookies.json", "{}", account_key)
        ensure_account_current()
        save_snapshot(user_id, snapshot, account_key)
        if refresh_guard is not None and not replace_cookie:
            # Catalog freshness is not a new login verification.
            ensure_account_current()
            db.update_shop_account_if_current(
                user_id, account_id, account_generation, last_sync_at=time.time(),
            )
            return snapshot
        try:
            ensure_account_current()
            save_sync_state(
                user_id,
                "verified",
                checked_at=str(snapshot.get("synced_at") or ""),
                account_ref_value=str(snapshot.get("account_ref") or ""),
                account_key=account_key,
            )
        except OSError:
            # The snapshot and Cookie remain authoritative; a missing status
            # file simply falls back to the inferred verified state.
            pass
        ensure_account_current()
        sync_account_state(user_id, "verified", snapshot, account=account)
        ensure_account_current()
    except (OSError, ValueError, TypeError) as error:
        # A fenced/deleted account must not receive rollback writes from an
        # in-flight job.  Its private files are no longer part of an active
        # account and can be cleaned up by a separate retention process.
        still_current = False
        try:
            still_current = db.account_is_current(user_id, account_id, account_generation)
        except (AttributeError, TypeError, ValueError):
            still_current = True
        if replace_cookie and still_current:
            try:
                write_secret(user_id, "cookies.txt", previous_cookie, account_key)
                write_secret(user_id, "passport_cookies.lwp", previous_credentials, account_key)
                write_secret(user_id, "mtop_cookies.json", previous_short or "{}", account_key)
            except OSError:
                pass
            if previous_snapshot is not None:
                try:
                    save_snapshot(user_id, previous_snapshot, account_key)
                except (OSError, ValueError, TypeError):
                    pass
        raise ShopSyncPersistenceError() from error
    if replace_cookie and authorization_observer is not None:
        try:
            authorization_observer(user_id, account, normalized, credential_snapshot or "", previous_cookie, previous_credentials)
        except (OSError, ValueError, TypeError, ShopSyncError, sqlite3.Error):
            # Accounting is secondary to a durable verified login. The local
            # recorder recovers a missing checkpoint from its saved generation.
            pass
    return snapshot
