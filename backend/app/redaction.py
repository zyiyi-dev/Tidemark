from __future__ import annotations

import os
from pathlib import Path
import re
from urllib.parse import quote


KEY_PATTERN = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b", re.IGNORECASE)
BEARER_PATTERN = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+=]+")
USER_PATH_PATTERN = re.compile("/" + "Users" + r"/[^/\s]+")
_FORMAT_CHARS = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"), None)
_runtime_secrets: set[str] = set()


def register_runtime_secrets(*values: str) -> None:
    """Register process-memory credentials that must never reach worker logs."""
    _runtime_secrets.update(value for value in values if len(value) >= 8)


def _replace_registered_secrets(text: str) -> str:
    for secret in sorted(_runtime_secrets, key=len, reverse=True):
        compact = secret.translate(_FORMAT_CHARS)
        for item in (secret, compact):
            if item and item in text:
                text = text.replace(item, "<secret>")
        quoted = quote(secret, safe="")
        if quoted != secret and quoted in text:
            text = text.replace(quoted, "<secret>")
        if secret and re.search(r"\s", text):
            flexible = r"[\s]*".join(re.escape(character) for character in secret)
            text = re.sub(flexible, "<secret>", text)
    return text


def redact(value: object) -> str:
    text = _replace_registered_secrets(str(value).translate(_FORMAT_CHARS))
    text = text.replace("\r", " ").replace("\n", " ")
    text = _replace_registered_secrets(text)
    for environment_name in ("TIDEMARK_VAULT_PATH", "TIDEMARK_DATA_DIR"):
        raw = os.environ.get(environment_name)
        if raw:
            text = text.replace(str(Path(raw)), f"<{environment_name.lower()}>")
    text = text.replace(str(Path.home()), "<home>")
    text = USER_PATH_PATTERN.sub("<home>", text)
    text = KEY_PATTERN.sub("sk-***", text)
    return BEARER_PATTERN.sub(r"\1***", text)
