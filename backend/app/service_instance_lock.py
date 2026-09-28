from __future__ import annotations

import errno
import fcntl
import os
import stat
from pathlib import Path
from typing import TextIO


_BUSY_MESSAGE = "另一个 Tidemark 服务实例正在运行，请使用已经打开的工作台"
_REPLACED_MESSAGE = "服务实例锁在获取过程中被替换"


def _reraise_if_lock_busy(exc: OSError) -> None:
    if exc.errno in {errno.EACCES, errno.EAGAIN}:
        raise RuntimeError(_BUSY_MESSAGE) from exc


class ServiceInstanceLock:
    """Keep exactly one Tidemark service attached to a database at a time."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: TextIO | None = None
        self._dir_fd: int | None = None

    def acquire(self) -> None:
        if self._handle is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # flock is inode-based: unlinking service.lock would otherwise let a
        # second worker create a new file and start recovery against a live DB.
        # Exclusive-lock the parent directory for the hold lifetime so replacing
        # the lock file cannot split ownership.
        dir_fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(dir_fd)
            _reraise_if_lock_busy(exc)
            raise
        try:
            self._lock_file()
        except BaseException:
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
            finally:
                os.close(dir_fd)
            raise
        self._dir_fd = dir_fd

    def _lock_file(self) -> None:
        descriptor = self._open_lock_descriptor()
        try:
            self._require_regular_lock_file(descriptor)
        except BaseException:
            os.close(descriptor)
            raise
        handle = os.fdopen(descriptor, "r+", encoding="utf-8")
        self._lock_handle(handle)
        try:
            self._claim_lock_identity(handle)
        except BaseException:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()
            raise
        self._handle = handle

    def _open_lock_descriptor(self) -> int:
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_NONBLOCK"):
            flags |= os.O_NONBLOCK
        try:
            return os.open(self.path, flags, 0o600)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise RuntimeError("服务实例锁不得使用符号链接") from exc
            raise

    @staticmethod
    def _require_regular_lock_file(descriptor: int) -> None:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise RuntimeError("服务实例锁必须是独立的普通文件")
        os.fchmod(descriptor, 0o600)

    @staticmethod
    def _lock_handle(handle: TextIO) -> None:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            _reraise_if_lock_busy(exc)
            raise

    def _claim_lock_identity(self, handle: TextIO) -> None:
        locked = os.fstat(handle.fileno())
        try:
            path_meta = os.lstat(self.path)
        except OSError as exc:
            raise RuntimeError(_REPLACED_MESSAGE) from exc
        if (
            path_meta.st_ino != locked.st_ino
            or path_meta.st_dev != locked.st_dev
            or path_meta.st_nlink != 1
            or not stat.S_ISREG(path_meta.st_mode)
        ):
            raise RuntimeError(_REPLACED_MESSAGE)
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()

    def release(self) -> None:
        handle = self._handle
        dir_fd = self._dir_fd
        self._handle = None
        self._dir_fd = None
        if handle is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()
        if dir_fd is not None:
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
            finally:
                os.close(dir_fd)
