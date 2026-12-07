"""Attach an agent's native tools to an mvm instance.

A harness (dsh) keeps its own bash/file tools and swaps the backend behind
them: file operations and processes land in an mvm instance instead of the
harness's own container.  Three pieces live here:

* :class:`GuestFs` - file operations on a *running local* container, done by
  the daemon itself through ``/proc/<init pid>/root``.  Every path is resolved
  with ``openat2(RESOLVE_IN_ROOT)``, so ``..`` and absolute symlinks stay inside
  the container exactly as they would for a process in it.  Nothing has to be
  installed in the guest (minimal templates ship without python) and an
  operation costs well under a millisecond.  Writes are atomic (temp file +
  rename) and can be guarded by a version (inode:mtime_ns:size), so several
  agents editing one container detect each other instead of overwriting.
* :class:`SpawnSession` - one process in the guest via ``lxc-attach``, relayed
  over an upgraded HTTP connection as frames (stdin/stdout/stderr/signal/
  resize/exit).  ``pct exec`` is avoided: its Perl start-up alone is ~0.35 s.
* :class:`GuestSockets` - a unix socket per instance, bind-mounted into that
  instance at :data:`GUEST_MOUNT`.  The socket a request arrives on *is* the
  caller's identity: only tokens of that instance are accepted there, so a
  token copied out of one guest is useless from another, and nothing has to
  listen on the bridge.
"""
from __future__ import annotations

import base64
import ctypes
import errno
import json
import logging
import os
import posixpath
import queue
import secrets
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable, Sequence

from .pve import LXC_ATTACH

LOG = logging.getLogger("mvm.attach")

#: Where the per-instance socket directories live on the host.  Persistent
#: storage on purpose: a container whose bind-mount source is missing does
#: not start, and /run is empty after a reboot until mvm-api is up again.
DEFAULT_SOCKET_DIR = "/var/lib/mvm/guest-sockets"
#: Mount point of that directory inside the guest; the socket is
#: ``GUEST_MOUNT/api.sock``.  Not under /run: that is a tmpfs the guest's init
#: mounts *after* LXC has set up mount points, which would hide the socket.
GUEST_MOUNT = "/var/lib/mvm-api"
SOCKET_NAME = "api.sock"

DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


# ---------------------------------------------------------------------------
# errors
# ---------------------------------------------------------------------------
class FsError(Exception):
    """A file operation failed; ``code`` is dsh's FsErrorCode vocabulary."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class AttachError(Exception):
    """The guest cannot be attached to (not running, not local, ...)."""


def _fs_error(exc: OSError, path: str) -> FsError:
    code = {
        errno.ENOENT: "FS_NOT_FOUND",
        errno.ENOTDIR: "FS_NOT_DIRECTORY",
        errno.EISDIR: "FS_NOT_REGULAR_FILE",
        errno.EACCES: "FS_PERMISSION_DENIED",
        errno.EPERM: "FS_PERMISSION_DENIED",
        errno.EROFS: "FS_PERMISSION_DENIED",
        errno.EEXIST: "FS_ALREADY_EXISTS",
        errno.EFBIG: "FS_TOO_LARGE",
        errno.ELOOP: "FS_IO_ERROR",
        errno.EXDEV: "FS_IO_ERROR",
    }.get(exc.errno or 0, "FS_IO_ERROR")
    return FsError(code, f"{path}: {exc.strerror or exc}")


# ---------------------------------------------------------------------------
# container root
# ---------------------------------------------------------------------------
_libc = ctypes.CDLL(None, use_errno=True)
_SYS_OPENAT2 = {"x86_64": 437, "aarch64": 437}.get(os.uname().machine, 437)
_RESOLVE_NO_MAGICLINKS = 0x02
_RESOLVE_IN_ROOT = 0x10


def _openat2(dirfd: int, path: str, flags: int, mode: int = 0) -> int:
    how = struct.pack("QQQ", flags | os.O_CLOEXEC, mode,
                      _RESOLVE_IN_ROOT | _RESOLVE_NO_MAGICLINKS)
    buf = ctypes.create_string_buffer(how, len(how))
    while True:
        fd = _libc.syscall(_SYS_OPENAT2, dirfd, os.fsencode(path), buf, len(how))
        if fd >= 0:
            return fd
        err = ctypes.get_errno()
        if err in (errno.EAGAIN, errno.EINTR):
            continue  # EAGAIN: a concurrent rename raced the in-root walk
        raise OSError(err, os.strerror(err), path)


_PID_CACHE: dict[int, int] = {}
_PID_LOCK = threading.Lock()


def _pid_is_container_init(pid: int, vmid: int) -> bool:
    try:
        with open(f"/proc/{pid}/cgroup", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return False
    return f"/lxc/{vmid}/" in text or text.rstrip().endswith(f"/lxc/{vmid}")


def container_init_pid(vmid: int) -> int:
    """Host pid of the container's init; AttachError when it is not running."""
    vmid = int(vmid)
    with _PID_LOCK:
        cached = _PID_CACHE.get(vmid)
        if cached and _pid_is_container_init(cached, vmid):
            return cached
        _PID_CACHE.pop(vmid, None)
    try:
        out = subprocess.run(["lxc-info", "-n", str(vmid), "-p", "-H"],
                             capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AttachError(f"lxc-info failed for {vmid}: {exc}") from exc
    raw = (out.stdout or "").strip()
    if out.returncode != 0 or not raw.isdigit():
        raise AttachError(f"container '{vmid}' not running!")
    pid = int(raw)
    if not _pid_is_container_init(pid, vmid):
        raise AttachError(f"container '{vmid}' not running!")
    with _PID_LOCK:
        _PID_CACHE[vmid] = pid
    return pid


# ---------------------------------------------------------------------------
# file operations
# ---------------------------------------------------------------------------
def version_of(st: os.stat_result) -> str:
    return f"{st.st_ino}:{st.st_mtime_ns}:{st.st_size}"


def _kind(mode: int, *, symlink: bool = False) -> str:
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISDIR(mode):
        return "directory"
    if symlink and stat.S_ISLNK(mode):
        return "symlink"
    return "other"


def _decode_text(data: bytes, path: str) -> str:
    if b"\0" in data:
        raise FsError("FS_NOT_TEXT", f"{path}: binary file (contains NUL bytes)")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FsError("FS_NOT_TEXT", f"{path}: not UTF-8 text ({exc.reason})") from exc


#: One lock per container: version checks and the write that follows them are
#: atomic with respect to every other caller of this daemon.
_VMID_LOCKS: dict[int, threading.Lock] = {}
_VMID_LOCKS_GUARD = threading.Lock()


def _vmid_lock(vmid: int) -> threading.Lock:
    with _VMID_LOCKS_GUARD:
        return _VMID_LOCKS.setdefault(int(vmid), threading.Lock())


class GuestFs:
    """File operations inside one running container (see module docstring)."""

    def __init__(self, vmid: int, *, max_read_bytes: int = 8 * 1024 * 1024,
                 root_dir: str | None = None):
        """``root_dir`` replaces the container root (tests)."""
        self.vmid = int(vmid)
        self.max_read_bytes = int(max_read_bytes)
        self.root = -1
        if root_dir is None:
            pid = container_init_pid(self.vmid)
            root_dir = f"/proc/{pid}/root"
        try:
            self.root = os.open(root_dir, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError as exc:
            raise AttachError(f"cannot open the root of container {self.vmid}: {exc}") from exc

    def close(self) -> None:
        if self.root >= 0:
            os.close(self.root)
            self.root = -1

    def __enter__(self) -> "GuestFs":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # -- path plumbing --------------------------------------------------
    @staticmethod
    def normalise(path: Any, cwd: Any = None) -> str:
        text = str(path or "")
        if not text:
            raise FsError("FS_NOT_FOUND", "empty path")
        if "\0" in text:
            raise FsError("FS_NOT_FOUND", "path contains NUL")
        if not text.startswith("/"):
            base = str(cwd or "")
            if not base.startswith("/"):
                raise FsError("FS_NOT_FOUND", f"{text}: relative path without an absolute cwd")
            text = posixpath.join(base, text)
        return posixpath.normpath(text).replace("//", "/")

    def _open(self, path: str, flags: int, mode: int = 0) -> int:
        try:
            return _openat2(self.root, path, flags, mode)
        except OSError as exc:
            raise _fs_error(exc, path) from exc

    def _parent(self, path: str) -> tuple[int, str]:
        """(fd of the parent directory, final component) - the final component
        itself is never followed by the caller."""
        parent, name = posixpath.split(path)
        if name in ("", ".", ".."):
            raise FsError("FS_NOT_REGULAR_FILE", f"{path}: not a file path")
        return self._open(parent or "/", os.O_PATH | os.O_DIRECTORY), name

    def _lstat_at(self, dirfd: int, name: str) -> os.stat_result | None:
        try:
            return os.stat(name, dir_fd=dirfd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def _stat_follow(self, path: str) -> os.stat_result | None:
        try:
            fd = _openat2(self.root, path, os.O_PATH)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                return None
            raise _fs_error(exc, path) from exc
        try:
            return os.fstat(fd)
        finally:
            os.close(fd)

    def _read_fd(self, fd: int, path: str, limit: int) -> bytes:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FsError("FS_NOT_REGULAR_FILE", f"{path}: not a regular file")
        if st.st_size > limit:
            raise FsError("FS_TOO_LARGE", f"{path}: {st.st_size} bytes (limit {limit})")
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise FsError("FS_TOO_LARGE", f"{path}: larger than {limit} bytes")
            chunks.append(chunk)
        return b"".join(chunks)

    def _read_text_quiet(self, path: str) -> str | None:
        """Current text of ``path`` for before/after reporting; None if absent
        or not text."""
        try:
            fd = _openat2(self.root, path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        try:
            return _decode_text(self._read_fd(fd, path, self.max_read_bytes), path)
        except FsError:
            return None
        finally:
            os.close(fd)

    def _check_version(self, path: str, current: os.stat_result | None,
                       expected: Any) -> None:
        if expected in (None, ""):
            return
        if current is None:
            raise FsError("FS_STALE_VERSION", f"{path}: file no longer exists")
        if version_of(current) != str(expected):
            raise FsError("FS_STALE_VERSION",
                          f"{path}: changed since it was read (expected {expected},"
                          f" now {version_of(current)})")

    def _ensure_dirs(self, path: str) -> None:
        """mkdir -p for the parent of ``path``; new directories take the owner
        of the directory they are created in."""
        parent = posixpath.dirname(path) or "/"
        parts = [part for part in parent.split("/") if part]
        current = "/"
        fd = self._open("/", os.O_PATH | os.O_DIRECTORY)
        try:
            for part in parts:
                nxt = posixpath.join(current, part)
                try:
                    child = _openat2(self.root, nxt, os.O_PATH | os.O_DIRECTORY)
                except FileNotFoundError:
                    pst = os.fstat(fd)
                    created = True
                    try:
                        os.mkdir(part, 0o755, dir_fd=fd)
                    except FileExistsError:
                        # Raced another writer, or a dangling symlink: the
                        # open below decides which.
                        created = False
                    if created:
                        os.chown(part, pst.st_uid, pst.st_gid, dir_fd=fd,
                                 follow_symlinks=False)
                    child = self._open(nxt, os.O_PATH | os.O_DIRECTORY)
                except OSError as exc:
                    raise _fs_error(exc, nxt) from exc
                os.close(fd)
                fd = child
                current = nxt
        finally:
            os.close(fd)

    def _atomic_write(self, path: str, data: bytes) -> os.stat_result:
        dirfd, name = self._parent(path)
        try:
            old = self._lstat_at(dirfd, name)
            if old is not None and stat.S_ISLNK(old.st_mode):
                # Write through the link like a normal open(2) would.
                fd = self._open(path, os.O_WRONLY | os.O_TRUNC)
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise FsError("FS_NOT_REGULAR_FILE", f"{path}: not a regular file")
                    _write_all(fd, data)
                    os.fsync(fd)
                    return os.fstat(fd)
                finally:
                    os.close(fd)
            if old is not None and not stat.S_ISREG(old.st_mode):
                raise FsError("FS_NOT_REGULAR_FILE", f"{path}: not a regular file")
            tmp = f".{name[:64]}.mvm-{secrets.token_hex(4)}.tmp"
            try:
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                             | os.O_CLOEXEC, 0o600, dir_fd=dirfd)
            except OSError as exc:
                raise _fs_error(exc, path) from exc
            try:
                try:
                    _write_all(fd, data)
                    if old is not None:
                        os.fchown(fd, old.st_uid, old.st_gid)
                        os.fchmod(fd, stat.S_IMODE(old.st_mode))
                    else:
                        pst = os.fstat(dirfd)
                        os.fchown(fd, pst.st_uid, pst.st_gid)
                        os.fchmod(fd, 0o644)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.rename(tmp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
            except BaseException:
                try:
                    os.unlink(tmp, dir_fd=dirfd)
                except OSError as cleanup_exc:
                    LOG.warning("vmid %s: could not remove temp file %s next to %s: %s",
                                self.vmid, tmp, path, cleanup_exc)
                raise
            return os.stat(name, dir_fd=dirfd, follow_symlinks=False)
        except OSError as exc:
            raise _fs_error(exc, path) from exc
        finally:
            os.close(dirfd)

    # -- operations (names follow dsh's FileSystem seam) -------------------
    def stat(self, path: str) -> dict[str, Any] | None:
        st = self._stat_follow(path)
        if st is None:
            return None
        return {"version": version_of(st), "type": _kind(st.st_mode), "size": st.st_size}

    def lstat(self, path: str) -> dict[str, Any] | None:
        dirfd, name = (self._parent(path) if path != "/" else
                       (self._open("/", os.O_PATH | os.O_DIRECTORY), "."))
        try:
            st = self._lstat_at(dirfd, name)
        except OSError as exc:
            raise _fs_error(exc, path) from exc
        finally:
            os.close(dirfd)
        if st is None:
            return None
        return {"version": version_of(st), "type": _kind(st.st_mode, symlink=True),
                "size": st.st_size}

    def read_text(self, path: str, max_bytes: int | None = None) -> dict[str, Any]:
        limit = min(int(max_bytes or self.max_read_bytes), self.max_read_bytes)
        fd = self._open(path, os.O_RDONLY)
        try:
            data = self._read_fd(fd, path, limit)
            st = os.fstat(fd)
        finally:
            os.close(fd)
        return {"text": _decode_text(data, path), "version": version_of(st)}

    def read_bytes(self, path: str, offset: int = 0, length: int | None = None,
                   max_bytes: int | None = None) -> dict[str, Any]:
        limit = min(int(max_bytes or self.max_read_bytes), self.max_read_bytes)
        want = limit if length is None else min(int(length), limit)
        fd = self._open(path, os.O_RDONLY)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise FsError("FS_NOT_REGULAR_FILE", f"{path}: not a regular file")
            if length is None and offset == 0 and st.st_size > limit:
                raise FsError("FS_TOO_LARGE", f"{path}: {st.st_size} bytes (limit {limit})")
            data = os.pread(fd, want, int(offset))
        finally:
            os.close(fd)
        return {"data": base64.b64encode(data).decode("ascii"), "size": st.st_size,
                "version": version_of(st), "eof": int(offset) + len(data) >= st.st_size}

    def list_dir(self, path: str) -> dict[str, Any]:
        fd = self._open(path, os.O_RDONLY | os.O_DIRECTORY)
        entries = []
        try:
            with os.scandir(fd) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode):
                        # Resolve inside the container, never on the host.
                        target = self._stat_follow(posixpath.join(path, entry.name))
                        st = target if target is not None else st
                    row: dict[str, Any] = {
                        "name": entry.name,
                        "type": _kind(st.st_mode),
                        "path": posixpath.join(path, entry.name),
                    }
                    if stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode):
                        row["version"] = version_of(st)
                    if stat.S_ISREG(st.st_mode):
                        row["size"] = st.st_size
                    entries.append(row)
        except OSError as exc:
            raise _fs_error(exc, path) from exc
        finally:
            os.close(fd)
        entries.sort(key=lambda row: row["name"])
        return {"entries": entries}

    def write_text(self, path: str, content: str, intent: dict[str, Any] | None = None,
                   *, mkdirs: bool = True) -> dict[str, Any]:
        data = str(content).encode("utf-8")
        intent = intent or {}
        kind = str(intent.get("kind") or "")
        with _vmid_lock(self.vmid):
            current = self._stat_follow(path)
            if kind == "createIfAbsent" and current is not None:
                raise FsError("FS_ALREADY_EXISTS", f"{path}: already exists")
            if kind == "replaceIfVersion":
                self._check_version(path, current, intent.get("version"))
            before = self._read_text_quiet(path) if current is not None else None
            if current is not None and stat.S_ISDIR(current.st_mode):
                raise FsError("FS_NOT_REGULAR_FILE", f"{path}: is a directory")
            if mkdirs and current is None:
                self._ensure_dirs(path)
            st = self._atomic_write(path, data)
        return {"operation": "update" if current is not None else "create",
                "version": version_of(st), "before": before}

    def write_bytes(self, path: str, data: bytes, *, mode: int | None = None,
                    mkdirs: bool = True) -> dict[str, Any]:
        """Binary write (tools a harness ships into the guest, e.g. a static rg)."""
        with _vmid_lock(self.vmid):
            current = self._stat_follow(path)
            if current is not None and stat.S_ISDIR(current.st_mode):
                raise FsError("FS_NOT_REGULAR_FILE", f"{path}: is a directory")
            if mkdirs and current is None:
                self._ensure_dirs(path)
            self._atomic_write(path, data)
            if mode is not None:
                fd = self._open(path, os.O_RDONLY)
                try:
                    os.fchmod(fd, int(mode) & 0o7777)
                finally:
                    os.close(fd)
            st = self._stat_follow(path)
            assert st is not None
        return {"operation": "update" if current is not None else "create",
                "version": version_of(st)}

    def edit_text(self, path: str, old: str, new: str, *, replace_all: bool = False,
                  expected_version: Any = None) -> dict[str, Any]:
        old = str(old)
        new = str(new)
        if old == "":
            raise FsError("FS_EDIT_NOT_FOUND", f"{path}: empty old_string")
        with _vmid_lock(self.vmid):
            fd = self._open(path, os.O_RDONLY)
            try:
                st = os.fstat(fd)
                self._check_version(path, st, expected_version)
                before = _decode_text(self._read_fd(fd, path, self.max_read_bytes), path)
            finally:
                os.close(fd)
            count = before.count(old)
            if count == 0:
                raise FsError("FS_EDIT_NOT_FOUND", f"{path}: old_string not found")
            if count > 1 and not replace_all:
                raise FsError("FS_AMBIGUOUS_EDIT",
                              f"{path}: old_string occurs {count} times;"
                              " add context or use replaceAll")
            after = before.replace(old, new) if replace_all else before.replace(old, new, 1)
            st = self._atomic_write(path, after.encode("utf-8"))
        return {"version": version_of(st), "before": before, "after": after,
                "replacements": count if replace_all else 1}

    def delete(self, path: str, expected_version: Any = None) -> dict[str, Any]:
        with _vmid_lock(self.vmid):
            dirfd, name = self._parent(path)
            try:
                st = self._lstat_at(dirfd, name)
                if st is None:
                    raise FsError("FS_NOT_FOUND", f"{path}: no such file")
                if stat.S_ISDIR(st.st_mode):
                    raise FsError("FS_NOT_REGULAR_FILE", f"{path}: is a directory")
                self._check_version(path, self._stat_follow(path) or st, expected_version)
                before = (self._read_text_quiet(path)
                          if stat.S_ISREG(st.st_mode) else None)
                os.unlink(name, dir_fd=dirfd)
            except OSError as exc:
                raise _fs_error(exc, path) from exc
            finally:
                os.close(dirfd)
        return {"before": before}

    def move(self, source: str, destination: str, *, overwrite: bool = False,
             expected_version: Any = None) -> dict[str, Any]:
        if source == destination:
            raise FsError("FS_SAME_TARGET", f"{source}: source and destination are the same")
        with _vmid_lock(self.vmid):
            src_st = self._stat_follow(source)
            if src_st is None:
                raise FsError("FS_NOT_FOUND", f"{source}: no such file")
            if not stat.S_ISREG(src_st.st_mode):
                raise FsError("FS_NOT_REGULAR_FILE", f"{source}: not a regular file")
            self._check_version(source, src_st, expected_version)
            dst_st = self._stat_follow(destination)
            if dst_st is not None and not overwrite:
                raise FsError("FS_ALREADY_EXISTS", f"{destination}: already exists")
            if dst_st is not None and not stat.S_ISREG(dst_st.st_mode):
                raise FsError("FS_NOT_REGULAR_FILE", f"{destination}: not a regular file")
            if (dst_st is not None and dst_st.st_ino == src_st.st_ino
                    and dst_st.st_dev == src_st.st_dev):
                raise FsError("FS_SAME_TARGET", f"{destination}: same file as {source}")
            source_before = self._read_text_quiet(source)
            dest_before = self._read_text_quiet(destination) if dst_st is not None else None
            self._ensure_dirs(destination)
            sfd, sname = self._parent(source)
            dfd, dname = self._parent(destination)
            try:
                os.rename(sname, dname, src_dir_fd=sfd, dst_dir_fd=dfd)
                st = os.stat(dname, dir_fd=dfd, follow_symlinks=False)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise _fs_error(exc, source) from exc
                # Across mounts inside the guest: copy, then remove the source.
                fd = self._open(source, os.O_RDONLY)
                try:
                    data = self._read_fd(fd, source, 1 << 62)
                finally:
                    os.close(fd)
                st = self._atomic_write(destination, data)
                try:
                    os.unlink(sname, dir_fd=sfd)
                except OSError as unlink_exc:
                    failure = _fs_error(unlink_exc, source)
                    return {"sourceBefore": source_before, "sourceDeleted": False,
                            "sourceFailure": {"code": failure.code, "message": failure.message},
                            "destination": {"operation": "update" if dst_st else "create",
                                            "version": version_of(st), "before": dest_before}}
            finally:
                os.close(sfd)
                os.close(dfd)
        return {"sourceBefore": source_before, "sourceDeleted": True,
                "destination": {"operation": "update" if dst_st else "create",
                                "version": version_of(st), "before": dest_before}}

    def mkdir(self, path: str) -> dict[str, Any]:
        self._ensure_dirs(posixpath.join(path, "x"))
        st = self._stat_follow(path)
        assert st is not None
        return {"version": version_of(st), "type": _kind(st.st_mode)}

    # -- users ------------------------------------------------------------
    def passwd(self) -> list[dict[str, Any]]:
        try:
            text = self.read_text("/etc/passwd", 4 * 1024 * 1024)["text"]
        except FsError:
            return []
        rows = []
        for line in text.splitlines():
            parts = line.split(":")
            if len(parts) < 7 or not parts[2].isdigit() or not parts[3].isdigit():
                continue
            rows.append({"name": parts[0], "uid": int(parts[2]), "gid": int(parts[3]),
                         "home": parts[5] or "/", "shell": parts[6] or "/bin/sh"})
        return rows

    def user(self, wanted: Any = None, default: str = "") -> dict[str, Any]:
        """Resolve a user name/uid inside the guest.  Without one: ``default``
        (api.agent_user), else the first regular user (uid 1000-65533), else root."""
        rows = self.passwd()
        ref = str(wanted if wanted not in (None, "") else default or "").strip()
        if ref:
            for row in rows:
                if row["name"] == ref or (ref.isdigit() and row["uid"] == int(ref)):
                    return row
            if ref.isdigit():
                return {"name": ref, "uid": int(ref), "gid": int(ref), "home": "/",
                        "shell": "/bin/sh"}
            raise FsError("FS_NOT_FOUND", f"no user {ref!r} in the guest")
        for row in rows:
            if 1000 <= row["uid"] < 65534:
                return row
        return {"name": "root", "uid": 0, "gid": 0, "home": "/root", "shell": "/bin/sh"}

    def exists(self, path: str) -> bool:
        return self._stat_follow(path) is not None


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


FS_OPS = ("stat", "lstat", "read", "readBytes", "list", "write", "writeBytes", "edit",
          "delete", "move", "mkdir", "user")
#: Internal ops (not part of the public /fs route).
_INTERNAL_OPS = ("spawnInfo",)
_SETSID_PATHS = ("/usr/bin/setsid", "/bin/setsid", "/usr/sbin/setsid")


def _run_fs_op_local(body: dict[str, Any], *, max_read_bytes: int, agent_user: str,
                     root_dir: str = "/") -> dict[str, Any]:
    """Dispatch one request against ``root_dir`` (the guest root, from inside
    the worker; a plain directory in tests)."""
    op = str(body.get("op") or "")
    if op not in FS_OPS + _INTERNAL_OPS:
        raise FsError("FS_IO_ERROR", f"unknown fs op {op!r} (one of {', '.join(FS_OPS)})")
    cwd = body.get("cwd")
    with GuestFs(0, max_read_bytes=max_read_bytes, root_dir=root_dir) as fs:
        if op == "user":
            return {"result": fs.user(body.get("user"), agent_user)}
        if op == "spawnInfo":
            return {"result": {
                "user": fs.user(body.get("user"), agent_user),
                "setsid": next((p for p in _SETSID_PATHS if fs.exists(p)), None),
            }}
        path = fs.normalise(body.get("path"), cwd)
        if op == "stat":
            return {"result": fs.stat(path)}
        if op == "lstat":
            return {"result": fs.lstat(path)}
        if op == "read":
            return {"result": fs.read_text(path, body.get("maxBytes"))}
        if op == "readBytes":
            length = body.get("length")
            return {"result": fs.read_bytes(path, int(body.get("offset") or 0),
                                            None if length is None else int(length),
                                            body.get("maxBytes"))}
        if op == "list":
            return {"result": fs.list_dir(path)}
        if op == "write":
            content = body.get("content")
            if not isinstance(content, str):
                raise FsError("FS_IO_ERROR", "write needs 'content' as a string")
            return {"result": fs.write_text(path, content, body.get("intent"),
                                            mkdirs=bool(body.get("mkdirs", True)))}
        if op == "writeBytes":
            try:
                data = base64.b64decode(str(body.get("data") or ""), validate=True)
            except ValueError as exc:
                raise FsError("FS_IO_ERROR", f"writeBytes needs base64 'data': {exc}") from exc
            mode = body.get("mode")
            return {"result": fs.write_bytes(path, data,
                                             mode=None if mode is None else int(mode),
                                             mkdirs=bool(body.get("mkdirs", True)))}
        if op == "edit":
            return {"result": fs.edit_text(path, body.get("oldString", ""),
                                           body.get("newString", ""),
                                           replace_all=bool(body.get("replaceAll")),
                                           expected_version=body.get("expectedVersion"))}
        if op == "delete":
            return {"result": fs.delete(path, body.get("expectedVersion"))}
        if op == "move":
            dest = fs.normalise(body.get("destination"), cwd)
            return {"result": fs.move(path, dest, overwrite=bool(body.get("overwrite")),
                                      expected_version=body.get("expectedVersion"))}
        if op == "mkdir":
            return {"result": fs.mkdir(path)}
    raise FsError("FS_IO_ERROR", f"unhandled op {op}")  # pragma: no cover


# ---------------------------------------------------------------------------
# per-container fs worker
# ---------------------------------------------------------------------------
# Host root cannot create files in an unprivileged container: uid 0 has no
# mapping on its filesystem (EOVERFLOW), and anything it did create would not
# belong to the guest.  So file operations run in a small worker process that
# joined the container's user and mount namespaces as the container's root:
# ownership, permissions and path resolution are exactly the guest's own.
# One worker per container, kept alive between requests (joining takes
# ~0.1 ms, a fresh interpreter ~25 ms) and serial, which also makes a version
# check and the write that follows it atomic.

_CLONE_NEWNS = 0x00020000
_CLONE_NEWUSER = 0x10000000
_PKG_PARENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_WORKER_BOOT = ("import sys; sys.path.insert(0, sys.argv[1]); "
                "from mvm.attach import worker_main; worker_main(int(sys.argv[2]))")
WORKER_IDLE_SECONDS = 600.0


def _setns(fd: int, nstype: int, what: str) -> None:
    if _libc.setns(fd, nstype) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"setns({what}): {os.strerror(err)}")


def worker_main(pid: int) -> None:
    """Entry point of the worker process (see above)."""
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    user_ns = os.open(f"/proc/{pid}/ns/user", os.O_RDONLY | os.O_CLOEXEC)
    mnt_ns = os.open(f"/proc/{pid}/ns/mnt", os.O_RDONLY | os.O_CLOEXEC)
    root = os.open(f"/proc/{pid}/root", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    # A privileged container shares our user namespace; joining it is EINVAL.
    if os.fstat(user_ns).st_ino != os.stat("/proc/self/ns/user").st_ino:
        _setns(user_ns, _CLONE_NEWUSER, "user")
    _setns(mnt_ns, _CLONE_NEWNS, "mnt")
    os.fchdir(root)
    os.chroot(".")
    os.chdir("/")
    os.setgroups([])
    os.setgid(0)
    os.setuid(0)
    for fd in (user_ns, mnt_ns, root):
        os.close(fd)
    out = sys.stdout.buffer
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line)
            reply = {"ok": True, **_run_fs_op_local(
                request.get("body") or {},
                max_read_bytes=int(request.get("max_read_bytes") or 8 * 1024 * 1024),
                agent_user=str(request.get("agent_user") or ""))}
        except FsError as exc:
            reply = {"ok": False, "code": exc.code, "message": exc.message}
        except (ValueError, TypeError, OSError) as exc:
            reply = {"ok": False, "code": "FS_IO_ERROR", "message": str(exc)}
        out.write(json.dumps(reply).encode("utf-8") + b"\n")
        out.flush()


class FsWorker:
    def __init__(self, vmid: int, pid: int):
        self.vmid = vmid
        self.pid = pid
        self.lock = threading.Lock()
        self.used = time.monotonic()
        self.proc = subprocess.Popen(
            [sys.executable, "-I", "-c", _WORKER_BOOT, _PKG_PARENT, str(pid)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, close_fds=True)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def call(self, request: dict[str, Any]) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.used = time.monotonic()
        self.proc.stdin.write(json.dumps(request).encode("utf-8") + b"\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            code = self.proc.wait(timeout=5)
            raise AttachError(f"fs worker for container {self.vmid} exited ({code})")
        return json.loads(line)

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


_WORKERS: dict[int, FsWorker] = {}
_WORKERS_GUARD = threading.Lock()


def _reap_idle_workers(now: float) -> None:
    stale = []
    with _WORKERS_GUARD:
        for vmid, worker in list(_WORKERS.items()):
            if now - worker.used > WORKER_IDLE_SECONDS and not worker.lock.locked():
                stale.append(_WORKERS.pop(vmid))
    for worker in stale:
        worker.close()


def _worker_for(vmid: int) -> FsWorker:
    pid = container_init_pid(vmid)
    _reap_idle_workers(time.monotonic())
    with _WORKERS_GUARD:
        worker = _WORKERS.get(vmid)
        if worker is not None and (worker.pid != pid or not worker.alive()):
            # The container restarted (new namespaces) or the worker died.
            _WORKERS.pop(vmid)
            old = worker
            worker = None
            threading.Thread(target=old.close, daemon=True).start()
        if worker is None:
            worker = FsWorker(vmid, pid)
            _WORKERS[vmid] = worker
    return worker


def fs_call(vmid: int, body: dict[str, Any], *, max_read_bytes: int = 8 * 1024 * 1024,
            agent_user: str = "") -> dict[str, Any]:
    """Run one fs request in the container's worker; raises FsError/AttachError."""
    worker = _worker_for(int(vmid))
    request = {"body": body, "max_read_bytes": max_read_bytes, "agent_user": agent_user}
    with worker.lock:
        try:
            reply = worker.call(request)
        except (OSError, ValueError) as exc:
            raise AttachError(f"fs worker for container {vmid} failed: {exc}") from exc
    if not reply.get("ok"):
        raise FsError(str(reply.get("code") or "FS_IO_ERROR"), str(reply.get("message")))
    return {"result": reply.get("result")}


def run_fs_op(vmid: int, body: dict[str, Any], *, max_read_bytes: int,
              agent_user: str = "") -> dict[str, Any]:
    """``POST /v1/instances/<name>/fs``: one public op in the container."""
    if str(body.get("op") or "") not in FS_OPS:
        raise FsError("FS_IO_ERROR",
                      f"unknown fs op {body.get('op')!r} (one of {', '.join(FS_OPS)})")
    return fs_call(vmid, body, max_read_bytes=max_read_bytes, agent_user=agent_user)


# ---------------------------------------------------------------------------
# streaming spawn
# ---------------------------------------------------------------------------
# Frame: 1 byte type, 4 bytes big-endian length, payload.
F_STDIN, F_STDIN_EOF, F_SIGNAL, F_RESIZE = 0x00, 0x01, 0x02, 0x03
F_STARTED, F_STDOUT, F_STDERR, F_EXIT = 0x10, 0x11, 0x12, 0x13
FRAME_HEADER = struct.Struct(">BI")
MAX_FRAME = 1 << 20

_PID_MARK = b"\x1eMVMPID "
#: Runs in the guest: report the pid (= process group, under setsid), enter
#: the working directory, then become the command.
_WRAPPER = (
    "printf '\\036MVMPID %s\\n' \"$$\" >&2; "
    "cd -- \"$1\" 2>/dev/null || { printf 'mvm: cannot cd to %s\\n' \"$1\" >&2; exit 126; }; "
    "shift; exec \"$@\""
)
_SIGNALS = {"TERM", "KILL", "INT", "HUP", "QUIT", "USR1", "USR2", "STOP", "CONT", "WINCH"}


def read_frame(sock: socket.socket) -> tuple[int, bytes] | None:
    header = _recv_exact(sock, FRAME_HEADER.size)
    if header is None:
        return None
    kind, length = FRAME_HEADER.unpack(header)
    if length > MAX_FRAME:
        raise ValueError(f"frame too large: {length}")
    payload = _recv_exact(sock, length) if length else b""
    if payload is None:
        return None
    return kind, payload


def _recv_exact(sock: socket.socket, size: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


def build_spawn_argv(vmid: int, argv: Sequence[str], *, uid: int, gid: int,
                     env: dict[str, str], cwd: str, setsid: str | None,
                     pty: bool) -> list[str]:
    cmd = [LXC_ATTACH, "-n", str(int(vmid)), "--clear-env",
           "-u", str(int(uid)), "-g", str(int(gid))]
    for key, value in env.items():
        cmd += ["-v", f"{key}={value}"]
    cmd.append("--")
    if setsid and not pty:
        # Own process group, so a signal reaches the whole job.  With a pty,
        # lxc-attach already makes the command a session leader on its tty.
        cmd += [setsid, "-w"]
    cmd += ["/bin/sh", "-c", _WRAPPER, "sh", cwd, *[str(part) for part in argv]]
    return cmd


class SpawnSession:
    """One guest process relayed over a framed, upgraded HTTP connection."""

    def __init__(self, conn: socket.socket, vmid: int, argv: Sequence[str], *,
                 uid: int, gid: int, env: dict[str, str], cwd: str,
                 setsid: str | None, pty: bool, cols: int = 80, rows: int = 24,
                 on_exit: Callable[[int], None] | None = None):
        self.conn = conn
        self.vmid = int(vmid)
        self.pty = pty
        self.setsid = setsid
        self.uid = uid
        self.gid = gid
        self.on_exit = on_exit
        self.send_lock = threading.Lock()
        self.inner_pid: int | None = None
        self.stdin_queue: "queue.Queue[bytes | None]" = queue.Queue()
        cmd = build_spawn_argv(vmid, argv, uid=uid, gid=gid, env=env, cwd=cwd,
                               setsid=setsid, pty=pty)
        self.master: int | None = None
        if pty:
            master, slave = os.openpty()
            _set_winsize(slave, cols, rows)
            host_setsid = shutil.which("setsid") or "/usr/bin/setsid"
            try:
                self.proc = subprocess.Popen([host_setsid, "--ctty", *cmd], stdin=slave,
                                             stdout=slave, stderr=slave, close_fds=True)
            except OSError:
                os.close(master)
                raise
            finally:
                os.close(slave)
            self.master = master
        else:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, close_fds=True,
                                         start_new_session=True)

    # -- output ----------------------------------------------------------
    def send(self, kind: int, payload: bytes = b"") -> None:
        frame = FRAME_HEADER.pack(kind, len(payload)) + payload
        with self.send_lock:
            self.conn.sendall(frame)

    # -- input -----------------------------------------------------------
    def _stdin_writer(self) -> None:
        target = self.master if self.master is not None else self.proc.stdin.fileno()
        while True:
            data = self.stdin_queue.get()
            if data is None:
                if self.master is None and self.proc.stdin:
                    try:
                        self.proc.stdin.close()
                    except OSError as exc:
                        LOG.debug("spawn in %s: closing stdin: %s", self.vmid, exc)
                return
            try:
                _write_all(target, data)
            except OSError:
                return

    def _reader(self) -> None:
        try:
            while True:
                frame = read_frame(self.conn)
                if frame is None:
                    break
                kind, payload = frame
                if kind == F_STDIN:
                    self.stdin_queue.put(payload)
                elif kind == F_STDIN_EOF:
                    self.stdin_queue.put(None)
                elif kind == F_SIGNAL:
                    self.signal(payload.decode("ascii", "replace").strip().upper())
                elif kind == F_RESIZE and self.master is not None:
                    try:
                        cols, rows = (int(x) for x in payload.decode().split())
                        _set_winsize(self.master, cols, rows)
                    except (ValueError, OSError) as exc:
                        LOG.debug("spawn in %s: bad resize %r: %s", self.vmid, payload, exc)
        except (OSError, ValueError) as exc:
            LOG.debug("spawn in %s: client stream ended: %s", self.vmid, exc)
        # Client is gone (or closed its side): make sure the process goes too.
        if self.proc.poll() is None:
            self.terminate()

    # -- control ---------------------------------------------------------
    def signal(self, name: str) -> None:
        name = name.removeprefix("SIG")
        if name not in _SIGNALS or self.proc.poll() is not None:
            return
        if self.inner_pid and self.setsid and not self.pty:
            # The whole process group inside the guest (setsid made it).
            done = subprocess.run([LXC_ATTACH, "-n", str(self.vmid), "--clear-env", "--",
                                   "kill", f"-{name}", "--", f"-{self.inner_pid}"],
                                  capture_output=True, text=True, timeout=15)
            if done.returncode == 0:
                return
            # Group already gone, or no kill(1) in the guest: fall back to
            # the host-side lxc-attach, which takes the process with it.
            LOG.debug("spawn in %s: kill -%s -%s: %s", self.vmid, name,
                      self.inner_pid, (done.stderr or "").strip())
        try:
            os.killpg(self.proc.pid, getattr(signal, f"SIG{name}"))
        except ProcessLookupError:
            LOG.debug("spawn in %s: SIG%s: already gone", self.vmid, name)

    def terminate(self) -> None:
        for name, grace in (("TERM", 2.0), ("KILL", 3.0)):
            if self.proc.poll() is not None:
                return
            self.signal(name)
            try:
                self.proc.wait(timeout=grace)
                return
            except subprocess.TimeoutExpired:
                continue
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            LOG.debug("spawn in %s: already gone", self.vmid)

    # -- main loop ---------------------------------------------------------
    def run(self) -> int:
        threading.Thread(target=self._stdin_writer, daemon=True).start()
        threading.Thread(target=self._reader, daemon=True).start()
        streams: dict[int, int] = {}
        if self.master is not None:
            streams[self.master] = F_STDOUT
        else:
            streams[self.proc.stdout.fileno()] = F_STDOUT
            streams[self.proc.stderr.fileno()] = F_STDERR
        # The wrapper's pid line arrives first on stderr (on the pty in pty mode).
        pending = {fd: b"" for fd in streams}
        marker_fd = self.master if self.master is not None else self.proc.stderr.fileno()
        awaiting_marker = True
        started = False
        client_alive = True
        while streams:
            try:
                ready, _, _ = select.select(list(streams), [], [], 0.5)
            except InterruptedError:
                continue
            for fd in ready:
                try:
                    data = os.read(fd, 65536)
                except OSError:  # EIO on the pty once every holder is gone
                    data = b""
                if not data:
                    if pending.get(fd) and client_alive:
                        client_alive = self._emit(streams[fd], pending[fd])
                    streams.pop(fd, None)
                    pending.pop(fd, None)
                    continue
                if awaiting_marker and fd == marker_fd:
                    pending[fd] += data
                    buf = pending[fd]
                    idx = buf.find(_PID_MARK)
                    if idx >= 0 and b"\n" in buf[idx:]:
                        end = buf.index(b"\n", idx)
                        try:
                            self.inner_pid = int(buf[idx + len(_PID_MARK):end].strip(b"\r"))
                        except ValueError:
                            self.inner_pid = None
                        data = buf[:idx] + buf[end + 1:]
                        pending[fd] = b""
                        awaiting_marker = False
                    elif len(buf) > 4096 or (idx < 0 and not _PID_MARK.startswith(buf[:len(_PID_MARK)])):
                        data = buf  # no marker (lxc-attach failed early): pass through
                        pending[fd] = b""
                        awaiting_marker = False
                    else:
                        continue
                    if not started and client_alive:
                        client_alive = self._emit(F_STARTED, json.dumps(
                            {"pid": self.inner_pid}).encode())
                        started = True
                if data and client_alive:
                    client_alive = self._emit(streams[fd], data)
        code = self.proc.wait()
        code = 128 - code if code < 0 else code
        if self.master is not None:
            os.close(self.master)
            self.master = None
        self.stdin_queue.put(None)
        if client_alive:
            if not started:
                self._emit(F_STARTED, json.dumps({"pid": None}).encode())
            self._emit(F_EXIT, json.dumps({"code": code}).encode())
        if self.on_exit:
            self.on_exit(code)
        return code

    def _emit(self, kind: int, payload: bytes) -> bool:
        try:
            self.send(kind, payload)
            return True
        except OSError:
            if self.proc.poll() is None:
                threading.Thread(target=self.terminate, daemon=True).start()
            return False


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    import fcntl
    import termios
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", int(rows), int(cols), 0, 0))


def prepare_spawn(vmid: int, body: dict[str, Any], *, agent_user: str = "") -> dict[str, Any]:
    """Validate a spawn request and resolve user/env/cwd inside the guest."""
    argv = body.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(p, str) for p in argv):
        raise ValueError("spawn needs 'argv' as a non-empty list of strings")
    env_in = body.get("env") or {}
    if not isinstance(env_in, dict):
        raise ValueError("'env' must be an object")
    info = fs_call(vmid, {"op": "spawnInfo", "user": body.get("user")},
                   agent_user=agent_user)["result"]
    user = info["user"]
    setsid = info["setsid"]
    cwd = str(body.get("cwd") or user["home"] or "/")
    if not cwd.startswith("/"):
        raise ValueError("'cwd' must be absolute")
    env = {"PATH": DEFAULT_PATH, "HOME": user["home"], "USER": user["name"],
           "LOGNAME": user["name"], "SHELL": user["shell"], "LANG": "C.UTF-8"}
    if body.get("pty"):
        env["TERM"] = "xterm-256color"
    for key, value in env_in.items():
        key = str(key)
        if not key or "=" in key or "\0" in key or "\0" in str(value):
            raise ValueError(f"invalid environment variable {key!r}")
        env[key] = str(value)
    return {"argv": [str(p) for p in argv], "uid": user["uid"], "gid": user["gid"],
            "user": user["name"], "env": env, "cwd": cwd, "setsid": setsid,
            "pty": bool(body.get("pty")), "cols": int(body.get("cols") or 80),
            "rows": int(body.get("rows") or 24)}


# ---------------------------------------------------------------------------
# per-guest sockets
# ---------------------------------------------------------------------------
class GuestSockets:
    """One unix socket per enabled instance (``<dir>/<name>/api.sock``).

    The set of enabled instances is the set of directories: no database
    state, so it survives restarts and needs no migration.
    """

    def __init__(self, root: str, make_server: Callable[[str, str], Any]):
        self.root = root
        self.make_server = make_server
        self.servers: dict[str, Any] = {}
        self.lock = threading.Lock()

    def path_for(self, name: str) -> str:
        return os.path.join(self.root, name)

    def socket_path(self, name: str) -> str:
        return os.path.join(self.path_for(name), SOCKET_NAME)

    def enabled(self) -> list[str]:
        try:
            return sorted(entry for entry in os.listdir(self.root)
                          if os.path.isdir(os.path.join(self.root, entry)))
        except FileNotFoundError:
            return []

    def prepare_dir(self, name: str) -> str:
        os.makedirs(self.root, mode=0o755, exist_ok=True)
        os.chmod(self.root, 0o755)
        path = self.path_for(name)
        os.makedirs(path, mode=0o755, exist_ok=True)
        os.chmod(path, 0o755)
        return path

    def serve(self, name: str) -> None:
        with self.lock:
            if name in self.servers:
                return
            self.prepare_dir(name)
            server = self.make_server(name, self.socket_path(name))
            thread = threading.Thread(target=server.serve_forever, name=f"guest-sock-{name}",
                                      daemon=True)
            thread.start()
            self.servers[name] = server
            LOG.info("guest socket for %s on %s", name, self.socket_path(name))

    def stop(self, name: str) -> None:
        with self.lock:
            server = self.servers.pop(name, None)
        if server is not None:
            server.shutdown()
            server.server_close()

    def serve_all(self, names: Iterable[str]) -> None:
        for name in names:
            try:
                self.serve(name)
            except OSError as exc:
                LOG.error("guest socket for %s failed: %s", name, exc)
