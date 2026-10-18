from __future__ import annotations

import os
import shutil
from pathlib import Path

from app.messages import MessageRuntimeError, msg

# The App starts the worker without a login shell, so Homebrew's bin may be
# missing from PATH.
FFMPEG_BINARY_DIRECTORIES = (
    Path("/opt/homebrew/bin"),
    Path("/usr/local/bin"),
)


class MediaToolMissing(MessageRuntimeError):
    pass


def find_media_tool(name: str) -> str | None:
    path = shutil.which(name)
    if path:
        return path
    for directory in FFMPEG_BINARY_DIRECTORIES:
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def require_media_tool(name: str) -> str:
    path = find_media_tool(name)
    if not path:
        raise MediaToolMissing(msg("media.tool_missing", tool=name))
    return path
