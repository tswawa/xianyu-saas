"""Shop-local log I/O. The process that writes a live log owns its rotation."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import re
import stat


MAX_TAIL = 512 * 1024
MAX_LOG = 32 * 1024 * 1024
BACKUPS = 3
STARTUP = 'bot-startup.log'
# Legacy timestamped diagnostics and the two private rotation namespaces.
# In particular bot.log.1, .2.gz etc. belong exclusively to logrotate.
ARCHIVE = re.compile(r'bot\.log\.[0-9]{16,20}|bot(?:-startup)?\.log\.roll\.[1-3]')


def system_rotation():
    return os.environ.get('SAAS_DEPLOYMENT_MODE') == 'systemd'


def regular(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, 'st_file_attributes', 0) & 0x400)


class Directory:
    """Resolve children relative to an open directory, pinning ancestors on Windows."""

    def __init__(self, path, parent=None):
        self.path = path
        self.fd = None
        if os.name == 'nt':
            from windows_runtime import Directory as WindowsDirectory
            self.windows = WindowsDirectory(path)
        else:
            self.fd = os.open(path.name if parent else path,
                              os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                              dir_fd=parent.fd if parent else None)

    def close(self):
        if self.fd is None:
            self.windows.close()
        else:
            os.close(self.fd)

    def local(self, name):
        return self.path / name if self.fd is None else name

    def stat(self, name):
        return os.lstat(self.local(name), dir_fd=self.fd)

    def checked(self, name):
        try:
            info = self.stat(name)
        except FileNotFoundError:
            return None
        if not regular(info):
            raise OSError('unsafe worker log')
        return info

    def read(self, name):
        if self.fd is None:
            # FILE_SHARE_DELETE permits the Worker to roll even during a tail.
            return self.windows.open(name)
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)

    def append(self, name):
        prior = self.checked(name)

        def opener(_path, flags):
            if prior is None:
                flags |= os.O_EXCL
            flags |= getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
            fd = os.open(self.local(name), flags, 0o600, dir_fd=self.fd)
            try:
                actual = os.fstat(fd)
                if (not regular(actual) or not os.path.samestat(actual, self.stat(name))
                        or (prior is not None and not os.path.samestat(actual, prior))):
                    raise OSError('worker log changed')
                return fd
            except BaseException:
                os.close(fd)
                raise

        # The Windows desktop launcher also needs the full path in stream.name.
        return open(self.path / name, 'a', encoding='utf-8', opener=opener)

    def unlink_archive(self, name):
        if not ARCHIVE.fullmatch(name):
            raise OSError('unexpected archive')
        if self.fd is None:
            self.windows.unlink(name)
        else:
            os.unlink(name, dir_fd=self.fd)


@contextmanager
def directory(path, tenants_root=None):
    path = Path(path).absolute()
    root = Path(tenants_root) if tenants_root is not None else Path(path.anchor)
    parts = path.relative_to(root).parts
    if '..' in parts:
        raise OSError('invalid shop path')
    with ExitStack() as stack:
        current = Directory(root)
        stack.callback(current.close)
        for part in parts:
            current = Directory(current.path / part, current)
            stack.callback(current.close)
        yield current


def log_tail(path, lines, *, tenants_root=None):
    """Read complete trailing lines in bounded reverse blocks, including a final partial line."""
    if lines <= 0:
        return ''
    path = Path(path)
    lines = min(lines, 2000)
    try:
        with directory(path.parent, tenants_root) as folder:
            prior = folder.checked(path.name)
            if prior is None:
                return ''
            with os.fdopen(folder.read(path.name), 'rb', buffering=0) as stream:
                info = os.fstat(stream.fileno())
                if not regular(info) or not os.path.samestat(info, prior):
                    return ''
                end = info.st_size
                start = max(end - MAX_TAIL, 0)
                blocks = []
                newlines = 0
                while end > start and newlines <= lines:
                    length = min(16384, end - start)
                    end -= length
                    stream.seek(end)
                    block = stream.read(length)
                    if len(block) != length:  # external truncation during the read
                        return ''
                    blocks.append(block)
                    newlines += block.count(b'\n')
    except (OSError, ValueError):
        return ''
    raw = b''.join(reversed(blocks)).replace(b'\r\n', b'\n').replace(b'\r', b'\n')
    if end:
        # Do not return the unlabelled suffix of a potentially sensitive line.
        raw = raw.partition(b'\n')[2]
    return b''.join(raw.splitlines(keepends=True)[-lines:]).decode('utf-8', errors='replace')


def _rotate_diagnostics(folder):
    """Only called before spawn, after the previous process has exited."""
    current = folder.checked(STARTUP)
    if current is None or current.st_size < MAX_LOG:
        return
    names = [STARTUP] + [f'{STARTUP}.roll.{n}' for n in range(1, BACKUPS + 1)]
    existing = [folder.checked(name) for name in names]
    for index in reversed(range(BACKUPS)):
        if existing[index] is not None:
            os.replace(folder.local(names[index]), folder.local(names[index + 1]),
                       src_dir_fd=folder.fd, dst_dir_fd=folder.fd)


def open_worker_output(root, tenants_root, *, managed):
    with directory(root, tenants_root) as folder:
        if not managed:
            # systemd's existing copytruncate policy requires the inherited append fd.
            return folder.append('bot.log')
        # The Worker opens and rolls these files itself. Reject unsafe existing
        # destinations before handing it the account directory.
        folder.checked('bot.log')
        for n in range(1, BACKUPS + 1):
            folder.checked(f'bot.log.roll.{n}')
        _rotate_diagnostics(folder)
        return folder.append(STARTUP)
