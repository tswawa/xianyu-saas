"""Windows process handles, Job Objects and account-local filesystem operations."""
from __future__ import annotations

import errno
import hashlib
import json
import mmap
import msvcrt
import ntsecuritycon
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid

import psutil
import pywintypes
import win32api
import win32con
import win32event
import win32file
import win32job
import win32process
import win32security


LOCK_EX, LOCK_NB, LOCK_UN = 2, 4, 8
_REPARSE = 0x400
_DELETE = 0x10000
_ALLOWED_SIDS = None


def flock(descriptor, flags):
    position = os.lseek(descriptor, 0, os.SEEK_CUR)
    try:
        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"\0")
        os.lseek(descriptor, 0, os.SEEK_SET)
        operation = msvcrt.LK_UNLCK if flags & LOCK_UN else msvcrt.LK_NBLCK
        try:
            msvcrt.locking(descriptor, operation, 1)
        except OSError as error:
            if error.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise BlockingIOError(errno.EAGAIN, "database supervisor is already running") from None
            raise
    finally:
        os.lseek(descriptor, position, os.SEEK_SET)


def is_reparse(metadata):
    return bool(getattr(metadata, "st_file_attributes", 0) & _REPARSE)


def _sids():
    global _ALLOWED_SIDS
    if _ALLOWED_SIDS is None:
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        finally:
            token.Close()
        _ALLOWED_SIDS = (user, win32security.CreateWellKnownSid(win32security.WinLocalSystemSid),
                         win32security.CreateWellKnownSid(win32security.WinBuiltinAdministratorsSid))
    return _ALLOWED_SIDS


def private_directory(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if is_reparse(path.lstat()):
        raise OSError("application data directory cannot be a junction")
    acl = win32security.ACL()
    inherit = win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE
    for sid in _sids():
        acl.AddAccessAllowedAceEx(win32security.ACL_REVISION_DS, inherit, ntsecuritycon.FILE_ALL_ACCESS, sid)
    win32security.SetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, acl, None)
    return path


def private_file(path, metadata=None):
    try:
        metadata = metadata or os.lstat(path)
        if not stat.S_ISREG(metadata.st_mode) or is_reparse(metadata) or metadata.st_nlink != 1:
            return False
        security = win32security.GetFileSecurity(str(path), win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION)
        allowed = {win32security.ConvertSidToStringSid(sid) for sid in _sids()}
        if win32security.ConvertSidToStringSid(security.GetSecurityDescriptorOwner()) not in allowed:
            return False
        # Python's Windows mode=0700 directories add the well-known OWNER RIGHTS SID.
        allowed.add("S-1-3-4")
        acl = security.GetSecurityDescriptorDacl()
        if acl is None:
            return False
        for index in range(acl.GetAceCount()):
            header, mask, sid = acl.GetAce(index)
            if header[1] & win32con.INHERIT_ONLY_ACE:
                continue
            if header[0] == win32security.ACCESS_ALLOWED_ACE_TYPE and mask and win32security.ConvertSidToStringSid(sid) not in allowed:
                return False
        return True
    except (OSError, pywintypes.error, ValueError):
        return False


def _create_file(*args):
    try:
        return win32file.CreateFile(*args)
    except pywintypes.error as error:
        if error.winerror in {2, 3}:
            raise FileNotFoundError(error.winerror, "local file is missing") from None
        raise OSError(error.winerror, "local file is unavailable") from None


class Directory:
    """Keep a directory pinned against rename while opening its local files."""
    def __init__(self, path):
        self.path = Path(path)
        self.handle = _create_file(str(self.path), ntsecuritycon.FILE_READ_ATTRIBUTES,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE, None, win32con.OPEN_EXISTING,
            win32con.FILE_FLAG_BACKUP_SEMANTICS | win32file.FILE_FLAG_OPEN_REPARSE_POINT, None)
        if win32file.GetFileInformationByHandle(self.handle)[0] & _REPARSE:
            self.close()
            raise OSError("directory cannot be a junction")

    def _path(self, name):
        if not isinstance(name, str) or Path(name).name != name or name in {"", ".", ".."} or ":" in name:
            raise OSError("invalid local file name")
        return self.path / name

    def stat(self, name):
        result = self._path(name).lstat()
        if is_reparse(result):
            raise OSError("file cannot be a reparse point")
        return result

    def open(self, name, flags=os.O_RDONLY):
        path = self._path(name)
        handle = _create_file(str(path), win32con.GENERIC_READ,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
            None, win32con.OPEN_EXISTING, win32file.FILE_FLAG_OPEN_REPARSE_POINT, None)
        try:
            attributes = win32file.GetFileInformationByHandle(handle)[0]
            if attributes & (_REPARSE | win32con.FILE_ATTRIBUTE_DIRECTORY):
                raise OSError("invalid local file")
            return msvcrt.open_osfhandle(handle.Detach(), os.O_RDONLY | os.O_BINARY)
        finally:
            handle.Close()

    def unlink(self, name):
        import ctypes
        from ctypes import wintypes
        path = self._path(name)
        try:
            handle = _create_file(str(path), _DELETE | ntsecuritycon.FILE_READ_ATTRIBUTES,
                win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
                None, win32con.OPEN_EXISTING, win32file.FILE_FLAG_OPEN_REPARSE_POINT, None)
        except pywintypes.error as error:
            if error.winerror in {2, 3}:
                raise FileNotFoundError(str(path)) from None
            raise
        try:
            if win32file.GetFileInformationByHandle(handle)[0] & (_REPARSE | win32con.FILE_ATTRIBUTE_DIRECTORY):
                raise OSError("invalid local file")
            delete = wintypes.BOOL(True)
            setter = ctypes.windll.kernel32.SetFileInformationByHandle
            setter.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
            setter.restype = wintypes.BOOL
            if not setter(int(handle), 4, ctypes.byref(delete), ctypes.sizeof(delete)):
                raise ctypes.WinError()
        finally:
            handle.Close()

    def close(self):
        if self.handle is not None:
            self.handle.Close()
            self.handle = None


def process_identity(pid):
    import ctypes
    from ctypes import wintypes
    handle = None
    try:
        handle = win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION | win32con.SYNCHRONIZE, False, int(pid))
        if win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_OBJECT_0:
            return None
        values = [wintypes.FILETIME() for _ in range(4)]
        read_times = ctypes.windll.kernel32.GetProcessTimes
        read_times.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
        read_times.restype = wintypes.BOOL
        if not read_times(int(handle), *(ctypes.byref(value) for value in values)):
            return None
        return str((values[0].dwHighDateTime << 32) | values[0].dwLowDateTime)
    except (pywintypes.error, ValueError, TypeError):
        return None
    finally:
        if handle is not None:
            handle.Close()


def process_alive(pid):
    try:
        return psutil.Process(int(pid)).is_running()
    except (psutil.Error, ValueError, TypeError):
        return False


def process_command(pid):
    try:
        return psutil.Process(int(pid)).cmdline()
    except (psutil.Error, ValueError, TypeError):
        return []


def expected_worker(pid, python, main, cwd, data):
    try:
        process = psutil.Process(int(pid))
        command = process.cmdline()
        canonical = lambda value: os.path.normcase(os.path.realpath(value))
        interpreters = {canonical(python)}
        if canonical(python) == canonical(sys.executable):
            interpreters.add(canonical(getattr(sys, "_base_executable", sys.executable)))
        if len(command) < 2 or canonical(command[0]) not in interpreters:
            return False
        if command[1] == "--worker":
            if os.environ.get("SAAS_DESKTOP_FROZEN") != "1":
                return False
            actual_cwd = Path(process.cwd())
            if canonical(actual_cwd) != canonical(cwd):
                # Each frozen one-file child extracts its own _MEI* directory and
                # chdirs into <MEIPASS>/worker, so its cwd differs from the API's.
                if actual_cwd.name.casefold() != "worker" or not (actual_cwd / "main.py").is_file():
                    return False
        else:
            if canonical(command[1]) != canonical(main):
                return False
            if canonical(process.cwd()) != canonical(cwd):
                return False
        environment = process.environ()
        if canonical(environment.get("XIAN_YU_DATA_DIR", "")) != canonical(data):
            return False
        for key, name in (("PRODUCTS_CONFIG_FILE", "products_config.json"), ("REPLY_RULES_FILE", "reply_rules.json")):
            if environment.get(key) and canonical(environment[key]) != canonical(os.path.join(data, name)):
                return False
        return process.is_running()
    except (psutil.Error, OSError, ValueError, TypeError):
        return False


def stop_name(pid, identity):
    return "Local\\XianyuSaaS-stop-" + hashlib.sha256(f"{pid}:{identity}".encode()).hexdigest()


def watch_stop(callback):
    handle = win32event.CreateEvent(None, True, False, stop_name(os.getpid(), process_identity(os.getpid())))
    def wait():
        win32event.WaitForSingleObject(handle, win32event.INFINITE)
        callback()
    threading.Thread(target=wait, name="desktop-stop", daemon=True).start()
    return handle


def request_stop(pid, identity):
    try:
        event = win32event.OpenEvent(win32event.EVENT_MODIFY_STATE, False, stop_name(pid, identity))
        try:
            win32event.SetEvent(event)
        finally:
            event.Close()
        return True
    except pywintypes.error:
        return False


def create_job(memory_bytes=None, name=None):
    job = win32job.CreateJobObject(None, name or "")
    settings = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    settings["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if memory_bytes:
        settings["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY
        settings["ProcessMemoryLimit"] = int(memory_bytes)
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, settings)
    return job


class ManagedProcess:
    def __init__(self, process=None, *, pid=None, identity=None, job=None):
        self.process = process
        self.pid = int(pid if pid is not None else process.pid)
        self.start_time = identity or process_identity(self.pid)
        self.job = job
        self.handle = win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_TERMINATE | win32con.SYNCHRONIZE, False, self.pid)
        if not self.start_time or process_identity(self.pid) != self.start_time:
            self.close()
            raise ProcessLookupError("worker changed during handle acquisition")
        self.returncode = None

    def identity_matches(self):
        return self.poll() is None and process_identity(self.pid) == self.start_time

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        if win32event.WaitForSingleObject(self.handle, 0) == win32event.WAIT_OBJECT_0:
            self.returncode = win32process.GetExitCodeProcess(self.handle)
            if self.process is not None:
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=3)
            self.close()
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is not None:
            return self.returncode
        milliseconds = win32event.INFINITE if timeout is None else max(0, int(timeout * 1000))
        if win32event.WaitForSingleObject(self.handle, milliseconds) == win32event.WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired(["desktop-worker"], timeout)
        return self.poll()

    def send_signal(self, number):
        if self.poll() is not None:
            return True
        if number == signal.SIGTERM and request_stop(self.pid, self.start_time):
            return True
        win32api.TerminateProcess(self.handle, 1)
        return True

    def kill(self):
        if self.poll() is None:
            win32api.TerminateProcess(self.handle, 1)

    def close(self):
        if getattr(self, "handle", None) is not None:
            self.handle.Close()
            self.handle = None
        if self.job is not None:
            self.job.Close()
            self.job = None


def spawn_worker(command, *, env, cwd, log, memory_mib=None):
    name = "Local\\XianyuSaaS-start-" + uuid.uuid4().hex
    gate = win32event.CreateEvent(None, True, False, name)
    ready_name, identity_name = name + "-ready", name + "-identity"
    ready = win32event.CreateEvent(None, True, False, ready_name)
    identity_map = mmap.mmap(-1, 256, tagname=identity_name)
    job_name = "Local\\XianyuSaaS-job-" + uuid.uuid4().hex
    job = create_job(memory_mib * 1024 * 1024 if memory_mib else None, job_name)
    process = None
    try:
        environment = dict(env, SAAS_DESKTOP_WORKER_GATE=name, SAAS_DESKTOP_WORKER_JOB=job_name,
            SAAS_DESKTOP_PROCESS_READY=ready_name, SAAS_DESKTOP_PROCESS_IDENTITY=identity_name,
            SAAS_DESKTOP_LOG_FILE=os.path.abspath(log.name))
        process = subprocess.Popen(command, env=environment, cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP | win32con.CREATE_SUSPENDED)
        win32job.AssignProcessToJobObject(job, int(process._handle))
        win32event.SetEvent(gate)
        psutil.Process(process.pid).resume()
        ready_wait = win32event.WaitForMultipleObjects([ready, int(process._handle)], False, 30_000)
        if ready_wait != win32event.WAIT_OBJECT_0:
            raise RuntimeError("local process did not register its runtime identity")
        identity_map.seek(0)
        hello = json.loads(identity_map.read(256).split(b"\0", 1)[0].decode("ascii"))
        result = ManagedProcess(process, pid=hello["pid"], identity=hello["identity"], job=job)
        if not win32job.IsProcessInJob(result.handle, job):
            result.close()
            raise RuntimeError("local process escaped its owning job")
        job = None
        return result
    except BaseException:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        raise
    finally:
        gate.Close()
        ready.Close()
        identity_map.close()
        if job is not None:
            job.Close()


def register_process():
    ready_name = os.environ.pop("SAAS_DESKTOP_PROCESS_READY", "")
    identity_name = os.environ.pop("SAAS_DESKTOP_PROCESS_IDENTITY", "")
    if not ready_name or not identity_name:
        return
    mapping = mmap.mmap(-1, 256, tagname=identity_name)
    ready = win32event.OpenEvent(win32con.EVENT_MODIFY_STATE, False, ready_name)
    try:
        value = json.dumps({"pid": os.getpid(), "identity": process_identity(os.getpid())}).encode("ascii")
        mapping.write(value + b"\0" * (256 - len(value)))
        mapping.flush()
        win32event.SetEvent(ready)
    finally:
        ready.Close()
        mapping.close()


def wait_worker_gate():
    name = os.environ.pop("SAAS_DESKTOP_WORKER_GATE", "")
    if not name:
        return
    gate = win32event.OpenEvent(win32con.SYNCHRONIZE, False, name)
    try:
        if win32event.WaitForSingleObject(gate, 30_000) != win32event.WAIT_OBJECT_0:
            raise RuntimeError("worker supervisor did not finish startup")
    finally:
        gate.Close()


class ProcReader:
    def identity(self, pid):
        result = process_identity(pid)
        if result is None:
            raise OSError("process is unavailable")
        return result

    def read(self, pid):
        try:
            process = psutil.Process(int(pid))
            with process.oneshot():
                identity = self.identity(pid)
                cpu, memory = process.cpu_times(), process.memory_info()
                uptime = max(0.0, time.time() - process.create_time())
                limit = None
                job_name = process.environ().get("SAAS_DESKTOP_WORKER_JOB")
                if job_name:
                    job = win32job.OpenJobObject(win32job.JOB_OBJECT_QUERY, False, job_name)
                    try:
                        limit = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)["ProcessMemoryLimit"]
                    finally:
                        job.Close()
                return {"identity": identity, "cpu_seconds": cpu.user + cpu.system, "rss_bytes": memory.rss,
                    "vms_bytes": memory.vms, "uptime_seconds": uptime, "memory_limit_bytes": limit}
        except psutil.Error as error:
            raise OSError("process is unavailable") from error
