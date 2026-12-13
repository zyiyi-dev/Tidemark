from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import wraps
import hashlib
from itertools import islice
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
_INDEX_LOCK = threading.RLock()
_FTS_BATCH_SIZE = 128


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
# Trigram needs SQLite 3.34+; Homebrew Python 3.13 on macOS 26 ships a newer one.
SEARCH_SCHEMA = (
    "CREATE VIRTUAL TABLE note_search USING fts5("
    "relative_path UNINDEXED, title, headings, body, tokenize='trigram')"
)


@dataclass(frozen=True)
class RetrievedNote:
    relative_path: str
    title: str
    excerpt: str


def authorized_notes(notes: Iterable[RetrievedNote], *, include_excerpts: bool) -> list[RetrievedNote]:
    """Apply consent and the disclosure budget, including for non-index providers."""
    remaining = MAX_TOTAL_CHARS if include_excerpts else 0
    result = []
    for note in islice(notes, MAX_RESULTS):
        excerpt = note.excerpt[: min(remaining, MAX_SNIPPET_CHARS)] if remaining else ""
        remaining -= len(excerpt)
        result.append(RetrievedNote(note.relative_path, note.title, excerpt))
    return result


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
    def _has_search_table(conn: sqlite3.Connection) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='note_search'"
        ).fetchone() is not None

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(SCHEMA)
        if not self._has_search_table(conn):
            conn.execute(SEARCH_SCHEMA)

    @staticmethod
    def _search_rowids(conn: sqlite3.Connection) -> dict[str, list[int]]:
        # FTS5's relative_path is UNINDEXED. Scan it once per changed batch,
        # not once per file. The two tables do not share rowids after a rebuild.
        rows: dict[str, list[int]] = {}
        for path, rowid in conn.execute("SELECT relative_path, rowid FROM note_search"):
            rows.setdefault(path, []).append(rowid)
        return rows

    @staticmethod
    def _remove_search_rows(
        conn: sqlite3.Connection, relative: str, previous: Iterable[int] | None = None
    ) -> None:
        if previous is None:
            # A single write (or a repeated path in one walk) needs a live lookup.
            conn.execute("DELETE FROM note_search WHERE relative_path=?", (relative,))
            return
        for rowid in previous:
            conn.execute("DELETE FROM note_search WHERE rowid=?", (rowid,))

    @staticmethod
    def _bound_fts_batch(conn: sqlite3.Connection, written: int) -> None:
        if written % _FTS_BATCH_SIZE == 0:
            # Let FTS5 flush pending terms without committing the outer transaction.
            # Unbounded batches can leave a large free list on the next folder move.
            conn.execute("SAVEPOINT note_segment")
            conn.execute("RELEASE note_segment")

    def _write_note_rows(
        self,
        conn: sqlite3.Connection,
        relative: str,
        note: Path,
        previous: Iterable[int] | None = None,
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
        self._remove_search_rows(conn, relative, previous)
        conn.execute(
            "INSERT INTO note_search(relative_path, title, headings, body) VALUES (?, ?, ?, ?)",
            (relative, title, headings, text),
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
            conn.execute(SEARCH_SCHEMA)
            seen: set[str] = set()
            for written, note in enumerate(_safe_markdown_files(self.vault_root), 1):
                relative = note.relative_to(self.vault_root).as_posix()
                # The replacement table is empty except for paths seen on this walk.
                previous = None if relative in seen else ()
                self._write_note_rows(conn, relative, note, previous)
                seen.add(relative)
                self._bound_fts_batch(conn, written)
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
            self._ensure_schema(conn)
            existing = {
                row[0]: (int(row[1]), int(row[2]))
                for row in conn.execute(
                    "SELECT relative_path, mtime_ns, size FROM notes"
                ).fetchall()
            }
            seen: set[str] = set()
            batch = None
            for note in _safe_markdown_files(self.vault_root):
                relative = note.relative_to(self.vault_root).as_posix()
                repeated = relative in seen
                seen.add(relative)
                stat = note.stat()
                current = (stat.st_mtime_ns, stat.st_size)
                if existing.get(relative) == current:
                    continue
                if batch is None:
                    batch = self._search_rowids(conn)
                previous = None if repeated else batch.get(relative, ())
                self._write_note_rows(conn, relative, note, previous)
                if relative in existing:
                    updated += 1
                else:
                    added += 1
                self._bound_fts_batch(conn, added + updated)
            for stale in set(existing) - seen:
                conn.execute("DELETE FROM notes WHERE relative_path=?", (stale,))
                if batch is None:
                    batch = self._search_rowids(conn)
                self._remove_search_rows(conn, stale, batch.get(stale, ()))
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
            self._ensure_schema(conn)
            self._write_note_rows(conn, relative, resolved)

    @_serialized
    def remove_note(self, relative_path: str) -> None:
        if not self.path.is_file():
            return
        with self._connect() as conn:
            self._ensure_schema(conn)
            conn.execute("DELETE FROM notes WHERE relative_path=?", (relative_path,))
            self._remove_search_rows(conn, relative_path)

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
    ) -> list[tuple[str, str, str]] | None:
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
            return None

    @staticmethod
    def _trigram_coverage(conn: sqlite3.Connection) -> bool:
        # Only our own trigram schema can rule out literal substrings of 3+
        # characters. Its documented FTS5 docsize table has one row per document.
        # Older/partial indexes without that evidence keep the full LIKE fallback.
        try:
            return conn.execute(
                "SELECT sql = ? AND (SELECT count(*) FROM notes) = "
                "(SELECT count(*) FROM note_search_docsize) "
                "FROM sqlite_master WHERE type='table' AND name='note_search'",
                (SEARCH_SCHEMA,),
            ).fetchone() == (1,)
        except sqlite3.OperationalError:
            return False

    @_serialized
    def search(self, query: str) -> list[RetrievedNote]:
        terms = query_terms(query)
        if not terms or not self.path.is_file():
            return []
        with self._connect() as conn:
            if not self._has_search_table(conn):
                return []
            rows = self._fts_rows(conn, terms)
            if not rows:
                fallback = terms
                if (
                    rows is not None
                    and any(len(term) >= 3 for term in terms)
                    and self._trigram_coverage(conn)
                ):
                    # A successful MATCH miss already excluded longer phrases.
                    # Keep the original terms for excerpt positioning below.
                    fallback = [term for term in terms if len(term) == 2]
                rows = self._substring_rows(conn, fallback)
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


def discard_vault_index(path: Path) -> None:
    """Delete the index and its WAL files; it holds note bodies, so none is kept without consent."""
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
