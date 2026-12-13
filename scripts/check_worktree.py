#!/usr/bin/env python3
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
TEXT_SUFFIXES = {
    "",
    ".md",
    ".mdc",
    ".mdx",
    ".rst",
    ".adoc",
    ".strings",
    ".ini",
    ".py",
    ".swift",
    ".zsh",
    ".txt",
    ".json",
    ".html",
    ".css",
    ".js",
    ".yml",
    ".yaml",
    ".toml",
    ".env",
    ".plist",
    ".entitlements",
    ".lock",
    ".in",
    ".command",
}
FORBIDDEN_PARTS = {".data", ".venv", "__pycache__", ".pytest_cache"}
FORBIDDEN_SUFFIXES = {
    ".sqlite3",
    ".sqlite",
    ".db",
    ".log",
    ".key",
    ".pem",
    ".p12",
    ".mobileprovision",
    ".mp4",
    ".mov",
    ".wav",
    ".mp3",
    ".webm",
    ".m4a",
}
FORBIDDEN_NAMES = {"credentials.json"}
KEY_PATTERN = re.compile(
    r"(?:sk-(?!test-)[A-Za-z0-9_-]{20,}|fc-(?!test-)[A-Za-z0-9_-]{20,}|xai-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"
)


# Don't print the path or excerpt. Only literal local paths are in scope,
# not relative paths or web routes with a /Users/ segment.
_WEB_URL = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)
_PRIVATE_HOME = re.compile(
    r"(?:(?i:file://(?:localhost)?)|(?<![\w./\\%~-]))/Users/"
    r"(?!Shared(?:$|[^\w.-]))[\w-][\w.-]*"
)


def contains_private_home(line: str) -> bool:
    return "/Users/" in line and _PRIVATE_HOME.search(_WEB_URL.sub(" ", line)) is not None


def candidate_files(root: Path) -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    return [root / item.decode() for item in result.split(b"\0") if item]


def is_text_file(path: Path) -> bool:
    if path.suffix.lower() in TEXT_SUFFIXES:
        return True
    return path.name.startswith(".env")


def is_env_file(path: Path) -> bool:
    # Matches the release scan: .env and every .env.* variant, whatever it holds.
    return path.name == ".env" or path.name.startswith(".env.")


def is_forbidden(path: Path, relative: Path) -> bool:
    if FORBIDDEN_PARTS.intersection(relative.parts):
        return True
    if path.name in FORBIDDEN_NAMES or is_env_file(path):
        return True
    suffix = path.suffix.lower()
    # SQLite sidecars (-wal, -shm, -journal) hold the same data as the database.
    if suffix in FORBIDDEN_SUFFIXES or suffix.startswith((".sqlite", ".db-")):
        return True
    return False


def collect_errors(root: Path) -> list[str]:
    errors: list[str] = []
    for path in candidate_files(root):
        if not path.exists():
            continue
        relative = path.relative_to(root)
        if is_forbidden(path, relative):
            errors.append(f"禁止追踪的运行数据：{relative}")
            continue
        if not is_text_file(path):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if KEY_PATTERN.search(text):
            errors.append(f"{relative}: 疑似包含 API Key")
        for number, line in enumerate(text.splitlines(), start=1):
            if contains_private_home(line):
                errors.append(f"{relative}:{number}: 私人主目录路径")
            if line.endswith((" ", "\t")):
                errors.append(f"{relative}:{number}: 行尾空白")
    return errors


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    root = Path(args[0]).resolve() if args else ROOT
    errors = collect_errors(root)
    if errors:
        raise SystemExit("\n".join(errors))
    print("工作树边界与文本格式检查通过")


if __name__ == "__main__":
    main()
