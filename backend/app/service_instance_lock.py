from __future__ import annotations

import errno
import fcntl
import os
from pathlib import Path


_BUSY_MESSAGE = "另一个 Tidemark 服务实例正在运行，请使用已经打开的工作台"


class ServiceInstanceLock:
    """Keep exactly one Tidemark service attached to a data directory at a time.

    The directory itself is flocked for the hold lifetime. A lock file could be
    unlinked or replaced while held, letting a second worker lock a new file and
    start recovery against a live database.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._dir_fd: int | None = None

    def acquire(self) -> None:
        if self._dir_fd is not None:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        dir_fd = os.open(self.directory, os.O_RDONLY)
        try:
            fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(dir_fd)
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                raise RuntimeError(_BUSY_MESSAGE) from exc
            raise
        self._dir_fd = dir_fd

    def release(self) -> None:
        dir_fd, self._dir_fd = self._dir_fd, None
        if dir_fd is not None:
            # Closing the only descriptor releases the flock.
            os.close(dir_fd)
