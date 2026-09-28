from __future__ import annotations

import os
import tempfile
from pathlib import Path


def write_synced_temp(
    directory: Path, text: str, *, prefix: str, suffix: str | None = None
) -> str:
    """Write text to a new fsynced temporary file in directory and return its name."""
    fd, temp_name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise
    return temp_name


def fsync_directory(directory: Path) -> None:
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def replace_synced_temp(temp_name: str, destination: Path) -> None:
    """Atomically replace destination with an fsynced temp, then fsync its directory."""
    try:
        os.replace(temp_name, destination)
        fsync_directory(destination.parent)
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise
