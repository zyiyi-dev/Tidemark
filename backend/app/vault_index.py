from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Iterable, Iterator

import yaml

from app.config import is_hidden_or_reserved_component
from app.database import SQLITE_CONNECT_TIMEOUT_SECONDS, apply_sqlite_performance_pragmas


MAX_NOTE_BYTES = 2 * 1024 * 1024
MAX_RESULTS = 5
MAX_SNIPPET_CHARS = 1_200
MAX_TOTAL_CHARS = 6_000
MAX_MATCH_TERMS = 24
MAX_SHORT_CJK_CHARS = 8
_TOKEN_RE = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9._-]*)|"
    r"([\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\u3040-\u30FF\uAC00-\uD7AF]+)"
)
_CJK_RUN_RE = re.compile(
    r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\u3040-\u30FF\uAC00-\uD7AF]+"
)
_INDEX_LOCK = threading.RLock()


def _serialized(method):
    @wraps(method)
    def wrapped(*args, **kwargs):
        with _INDEX_LOCK:
            return method(*args, **kwargs)

    return wrapped


SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    relative_path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    title TEXT NOT NULL,
    headings TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    body TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class RetrievedNote:
    relative_path: str
    title: str
    excerpt: str


def _is_excluded_relative(relative: Path) -> bool:
    parts = relative.parts
    if any(is_hidden_or_reserved_component(part) for part in parts[:-1]):
        return True
    name = parts[-1] if parts else ""
    return (not name) or name.startswith(".") or not name.lower().endswith(".md")


def _cjk_bigrams(run: str) -> list[str]:
    if len(run) < 2:
        return []
    return [run[index : index + 2] for index in range(len(run) - 1)]


def query_terms(query: str) -> list[str]:
    latin: list[str] = []
    short_cjk: list[str] = []
    trigrams: list[str] = []
    bigrams: list[str] = []
    for word, cjk in _TOKEN_RE.findall(query):
        if word:
            latin.append(word)
            continue
        if 2 <= len(cjk) <= MAX_SHORT_CJK_CHARS:
            short_cjk.append(cjk)
        if len(cjk) >= 3:
            trigrams.extend(cjk[index : index + 3] for index in range(len(cjk) - 2))
        bigrams.extend(_cjk_bigrams(cjk))
    return list(dict.fromkeys([*latin, *short_cjk, *trigrams, *bigrams]))[:MAX_MATCH_TERMS]


def _fts_phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _match_expression(terms: list[str]) -> str:
    return " OR ".join(_fts_phrase(term) for term in terms if term)


def _unicode61_index_text(text: str) -> str:
    grams: list[str] = []
    for run in _CJK_RUN_RE.findall(text):
        grams.extend(_cjk_bigrams(run))
    if not grams:
        return text
    return text + "\n" + " ".join(grams)


def _fts_index_text(text: str, tokenizer: str) -> str:
    if tokenizer == "trigram":
        return text
    return _unicode61_index_text(text)


def _is_indexed_directory(root: Path, name: str) -> bool:
    return (
        not is_hidden_or_reserved_component(name)
        and not (root / name).is_symlink()
    )


def _indexable_note(vault: Path, candidate: Path) -> Path | None:
    """Resolve a visible, regular, size-limited Markdown file inside vault."""
    name = candidate.name
    if name.startswith(".") or not name.lower().endswith(".md") or candidate.is_symlink():
        return None
    resolved = candidate.resolve(strict=True)
    if vault not in resolved.parents or resolved.stat().st_size > MAX_NOTE_BYTES:
        return None
    return resolved


def _safe_markdown_files(vault: Path) -> Iterable[Path]:
    vault = vault.resolve(strict=True)
    scan_errors: list[OSError] = []
    for root, directory_names, file_names in os.walk(
        vault, followlinks=False, onerror=scan_errors.append
    ):
        root_path = Path(root)
        directory_names[:] = [
            name for name in directory_names if _is_indexed_directory(root_path, name)
        ]
        for name in file_names:
            note = _indexable_note(vault, root_path / name)
            if note is not None:
                yield note
    if scan_errors:
        raise scan_errors[0]


def _parse_note(text: str, fallback_title: str) -> tuple[str, str, dict[str, object]]:
    frontmatter: dict[str, object] = {}
    body = text
    if text.startswith("---\n"):
        closing = re.search(r"(?m)^---\s*$", text[4:])
        if closing:
            raw = text[4 : 4 + closing.start()]
            try:
                loaded = yaml.safe_load(raw) or {}
                if isinstance(loaded, dict):
                    for key in ("tags", "aliases", "source"):
                        if key in loaded:
                            frontmatter[key] = loaded[key]
            # One odd note must not break the whole index: `2024-02-30` raises ValueError.
            except Exception:
                pass
            body = text[4 + closing.end() :].lstrip("\n")
    heading_matches = list(re.finditer(r"(?m)^(#{1,6})\s+(.+?)\s*$", body))
    headings = [f"{match.group(1)} {match.group(2).strip()}" for match in heading_matches]
    title = heading_matches[0].group(2).strip() if heading_matches else fallback_title
    return title, "\n".join(headings), frontmatter


class VaultIndex:
    def __init__(self, path: Path, vault_root: Path) -> None:
        self.path = path
        self.vault_root = vault_root.resolve(strict=True)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One transaction on a connection that is closed afterwards, not left to GC."""
        with closing(sqlite3.connect(self.path, timeout=SQLITE_CONNECT_TIMEOUT_SECONDS)) as conn:
            apply_sqlite_performance_pragmas(conn)
            with conn:
                yield conn

    @staticmethod
    def _create_search_table(conn: sqlite3.Connection) -> str:
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE note_search USING fts5("
                "relative_path UNINDEXED, title, headings, body, tokenize='trigram')"
            )
            return "trigram"
        except sqlite3.OperationalError:
            conn.execute(
                "CREATE VIRTUAL TABLE note_search USING fts5("
                "relative_path UNINDEXED, title, headings, body, tokenize='unicode61')"
            )
            return "unicode61"

    @staticmethod
    def _search_tokenizer(conn: sqlite3.Connection) -> str | None:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='note_search'"
        ).fetchone()
        if not row or not row[0]:
            return None
        return "trigram" if "trigram" in str(row[0]).casefold() else "unicode61"

    def _ensure_schema(self, conn: sqlite3.Connection) -> str:
        conn.executescript(SCHEMA)
        tokenizer = self._search_tokenizer(conn)
        if tokenizer is None:
            tokenizer = self._create_search_table(conn)
        return tokenizer

    def _write_note_rows(
        self,
        conn: sqlite3.Connection,
        relative: str,
        note: Path,
        tokenizer: str,
    ) -> None:
        stat = note.stat()
        raw = note.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        title, headings, metadata = _parse_note(text, note.stem)
        digest = hashlib.sha256(raw).hexdigest()
        conn.execute(
            "INSERT OR REPLACE INTO notes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                relative,
                stat.st_mtime_ns,
                stat.st_size,
                digest,
                title,
                headings,
                json.dumps(metadata, ensure_ascii=False, default=str),
                text,
            ),
        )
        conn.execute("DELETE FROM note_search WHERE relative_path=?", (relative,))
        conn.execute(
            "INSERT INTO note_search(relative_path, title, headings, body) VALUES (?, ?, ?, ?)",
            (
                relative,
                _fts_index_text(title, tokenizer),
                _fts_index_text(headings, tokenizer),
                _fts_index_text(text, tokenizer),
            ),
        )

    def _has_symlink_parent(self, path: Path) -> bool:
        current = path.parent
        while current != self.vault_root:
            if current == current.parent:
                return True
            if current.is_symlink():
                return True
            current = current.parent
        return False

    def _relative_posix(self, given: Path) -> str | None:
        # Joining an absolute path onto the root yields that absolute path unchanged.
        try:
            relative = (self.vault_root / given).resolve(strict=False).relative_to(self.vault_root)
        except ValueError:
            return None
        return relative.as_posix()

    @_serialized
    def rebuild(self) -> int:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            # DDL does not open a transaction by itself; keep the old table if the rebuild fails.
            conn.execute("BEGIN")
            conn.execute("DROP TABLE IF EXISTS note_search")
            tokenizer = self._create_search_table(conn)
            seen: set[str] = set()
            for note in _safe_markdown_files(self.vault_root):
                relative = note.relative_to(self.vault_root).as_posix()
                seen.add(relative)
                self._write_note_rows(conn, relative, note, tokenizer)
            existing = {
                row[0] for row in conn.execute("SELECT relative_path FROM notes").fetchall()
            }
            for stale in existing - seen:
                conn.execute("DELETE FROM notes WHERE relative_path=?", (stale,))
            return len(seen)

    @_serialized
    def sync(self) -> dict[str, int]:
        """Incrementally reconcile external Vault edits without rereading unchanged notes."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        added = updated = removed = 0
        with self._connect() as conn:
            tokenizer = self._ensure_schema(conn)
            existing = {
                row[0]: (int(row[1]), int(row[2]))
                for row in conn.execute(
                    "SELECT relative_path, mtime_ns, size FROM notes"
                ).fetchall()
            }
            seen: set[str] = set()
            for note in _safe_markdown_files(self.vault_root):
                relative = note.relative_to(self.vault_root).as_posix()
                seen.add(relative)
                stat = note.stat()
                current = (stat.st_mtime_ns, stat.st_size)
                if existing.get(relative) == current:
                    continue
                self._write_note_rows(conn, relative, note, tokenizer)
                if relative in existing:
                    updated += 1
                else:
                    added += 1
            for stale in set(existing) - seen:
                conn.execute("DELETE FROM notes WHERE relative_path=?", (stale,))
                conn.execute("DELETE FROM note_search WHERE relative_path=?", (stale,))
                removed += 1
            count = int(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])
        return {"added": added, "updated": updated, "removed": removed, "note_count": count}

    @_serialized
    def note_count(self) -> int:
        if not self.path.is_file():
            return 0
        with self._connect() as conn:
            try:
                return int(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])
            except sqlite3.OperationalError:
                return 0

    def _indexable_relative(self, relative: str) -> Path | None:
        if _is_excluded_relative(Path(relative)):
            return None
        absolute = self.vault_root / Path(relative)
        if absolute.is_symlink() or self._has_symlink_parent(absolute) or not absolute.is_file():
            return None
        resolved = absolute.resolve(strict=True)
        if self.vault_root not in resolved.parents or resolved.stat().st_size > MAX_NOTE_BYTES:
            return None
        return resolved

    @_serialized
    def upsert_note(self, relative_or_absolute_path: str | Path) -> None:
        relative = self._relative_posix(Path(relative_or_absolute_path))
        if relative is None:
            return
        resolved = self._indexable_relative(relative)
        if resolved is None:
            self.remove_note(relative)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            tokenizer = self._ensure_schema(conn)
            self._write_note_rows(conn, relative, resolved, tokenizer)

    @_serialized
    def remove_note(self, relative_path: str) -> None:
        if not self.path.is_file():
            return
        with self._connect() as conn:
            self._ensure_schema(conn)
            conn.execute("DELETE FROM notes WHERE relative_path=?", (relative_path,))
            conn.execute("DELETE FROM note_search WHERE relative_path=?", (relative_path,))

    @staticmethod
    def _like_pattern(term: str) -> str:
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    def _substring_rows(
        self,
        conn: sqlite3.Connection,
        terms: list[str],
    ) -> list[tuple[str, str, str]]:
        patterns = [self._like_pattern(term) for term in terms if len(term) >= 2]
        if not patterns:
            return []
        condition = "title LIKE ? ESCAPE '\\' OR headings LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\'"
        # One table scan for all fallback terms, instead of up to 24 scans.
        return conn.execute(
            "SELECT relative_path, title, body FROM notes WHERE "
            + " OR ".join(f"({condition})" for _ in patterns)
            + " ORDER BY relative_path LIMIT ?",
            (*[value for pattern in patterns for value in (pattern, pattern, pattern)], MAX_RESULTS),
        ).fetchall()

    @staticmethod
    def _fts_rows(
        conn: sqlite3.Connection, terms: list[str]
    ) -> list[tuple[str, str, str]]:
        expression = _match_expression(terms)
        if not expression:
            return []
        try:
            return conn.execute(
                "SELECT n.relative_path, n.title, n.body "
                "FROM note_search s JOIN notes n ON n.relative_path=s.relative_path "
                "WHERE note_search MATCH ? ORDER BY bm25(note_search) LIMIT ?",
                (expression, MAX_RESULTS),
            ).fetchall()
        except sqlite3.OperationalError:
            return []

    @_serialized
    def search(self, query: str) -> list[RetrievedNote]:
        terms = query_terms(query)
        if not terms or not self.path.is_file():
            return []
        with self._connect() as conn:
            if self._search_tokenizer(conn) is None:
                return []
            rows = self._fts_rows(conn, terms) or self._substring_rows(conn, terms)
        results: list[RetrievedNote] = []
        remaining = MAX_TOTAL_CHARS
        for relative, title, body in rows:
            if remaining <= 0:
                break
            excerpt = self._excerpt(body, terms, min(MAX_SNIPPET_CHARS, remaining))
            remaining -= len(excerpt)
            results.append(
                RetrievedNote(
                    relative_path=relative,
                    title=title,
                    excerpt=excerpt,
                )
            )
        return results

    @staticmethod
    def _excerpt(body: str, terms: list[str], limit: int) -> str:
        folded = body.casefold()
        positions = [folded.find(term.casefold()) for term in terms]
        positions = [position for position in positions if position >= 0]
        center = min(positions) if positions else 0
        start = max(0, center - limit // 3)
        end = min(len(body), start + limit)
        return body[start:end].strip()
