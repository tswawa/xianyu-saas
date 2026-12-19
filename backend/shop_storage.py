"""Bounded per-shop usage and metadata-only previews of private log archives."""
from __future__ import annotations

from contextlib import closing, nullcontext
import hashlib
import os
from pathlib import Path
import stat
from typing import NamedTuple

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from account_storage import AccountStorage, AccountStorageError
from log_files import ARCHIVE, Directory, directory, log_tail, regular, system_rotation


MAX_ENTRIES = 20_000
MAX_DEPTH = 8
MAX_CLEANUP = 16


class Archive(NamedTuple):
    name: str
    size: int
    modified: int
    device: int
    inode: int
    changed: int

    @classmethod
    def from_stat(cls, name, info):
        return cls(name, info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino, info.st_ctime_ns)


def snapshot(root, *, tenants_root=None, running=False):
    """Count logical bytes without opening business files or following links."""
    sizes = dict(database=0, logs=0, files=0, archives=0)
    archived = []
    seen = 0
    limited = False

    def scan(folder, depth):
        nonlocal seen, limited
        with os.scandir(folder.path if folder.fd is None else folder.fd) as entries:
            for entry in entries:
                if seen >= MAX_ENTRIES:
                    limited = True
                    break
                seen += 1
                name = entry.name
                # The default shop lives in the tenant root alongside other shops.
                if depth == 0 and name.casefold() == 'accounts':
                    continue
                try:
                    # Windows DirEntry.stat may omit the link count and file ID.
                    info = folder.stat(name)
                    if getattr(info, 'st_file_attributes', 0) & 0x400:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if depth >= MAX_DEPTH:
                            limited = True
                        else:
                            with closing(Directory(folder.path / name, folder)) as child:
                                scan(child, depth + 1)
                        continue
                except FileNotFoundError:
                    continue  # A transient file disappeared during enumeration.
                except OSError:
                    limited = True
                    continue
                if not regular(info):
                    continue
                if depth == 0 and ARCHIVE.fullmatch(name):
                    category = 'archives'
                    archived.append(Archive.from_stat(name, info))
                elif name.endswith(('.db', '.db-wal', '.db-shm', '.db-journal', '.sqlite', '.sqlite3')):
                    category = 'database'
                elif name.endswith('.log') or name.startswith(('bot.log.', 'bot-startup.log.')):
                    category = 'logs'
                else:
                    category = 'files'
                sizes[category] += info.st_size

    try:
        with directory(root, tenants_root) as folder:
            scan(folder, 0)
    except FileNotFoundError:
        pass  # A new shop need not have a directory yet. GET never creates one.

    # A running RotatingFileHandler reuses its numbered slots. Do not touch
    # them, even if they look old. Startup archives only change between runs.
    eligible = [item for item in archived if not (running and item.name.startswith('bot.log.roll.'))]
    batch = [] if limited else sorted(eligible, key=lambda item: (item.modified, item.name))[:MAX_CLEANUP]
    revision = hashlib.sha256(repr((str(root), batch)).encode()).hexdigest()
    return dict(sizes=sizes, total_bytes=sum(sizes.values()), archive_count=len(archived),
                cleanup_count=len(batch), cleanup_bytes=sum(item.size for item in batch),
                protected_count=len(archived) - len(eligible), limited=limited,
                system_rotation=system_rotation(), revision=revision), batch


class Cleanup(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: StrictStr = Field(pattern=r'^[0-9a-f]{64}$', max_length=64)


def _remove(folder, batch):
    def verify(item):
        info = folder.checked(item.name)
        if info is None or Archive.from_stat(item.name, info) != item:
            raise OSError('archive changed')

    for item in batch:
        verify(item)
    for item in batch:
        verify(item)
        folder.unlink_archive(item.name)


def router(ctx) -> APIRouter:
    routes = APIRouter(prefix='/api/bot/storage')

    def scope(user=Depends(ctx.Auth.current_user), account=Depends(ctx.current_shop_account)):
        ctx._require_permission(user, 'runtime.logs')
        try:
            storage = AccountStorage()
            key = account['account_key']
            root = storage.account_dir(user['id'], key)
            return user, key, root, storage.root
        except (OSError, AccountStorageError):
            raise HTTPException(409, '店铺目录不可用') from None

    def preview(shop):
        user, key, root, tenants_root = shop
        running = ctx.worker_manager.is_running(user['id'], key)
        try:
            return snapshot(root, tenants_root=tenants_root, running=running)
        except (OSError, ValueError):
            raise HTTPException(409, '店铺目录不可用') from None

    @routes.get('')
    def read(shop=Depends(scope)):
        return preview(shop)[0]

    @routes.post('/clean-logs')
    def clean_logs(body: Cleanup, shop=Depends(scope)):
        user, key, root, tenants_root = shop
        ctx._require_permission(user, 'shop.configure')
        data, batch = preview(shop)
        if data['revision'] != body.revision or not batch:
            raise HTTPException(409, '可清理的归档已变化，请刷新后重新确认')
        # Keep the expensive scan outside the supervisor lock. Only re-check
        # this bounded batch under the same lock used by spawn and adoption.
        guard = getattr(ctx.worker_manager, 'log_cleanup_guard', nullcontext)
        try:
            with directory(root, tenants_root) as folder, guard():
                if (any(item.name.startswith('bot.log.roll.') for item in batch)
                        and ctx.worker_manager.is_running(user['id'], key)):
                    raise HTTPException(409, '客服正在运行，请刷新后重新确认')
                _remove(folder, batch)
        except (OSError, ValueError):
            raise HTTPException(409, '归档正被使用或已变化，请刷新后核对清理结果') from None
        return preview(shop)[0]

    return routes
