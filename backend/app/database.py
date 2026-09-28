from __future__ import annotations

from contextlib import closing, contextmanager
import json
import re
import sqlite3
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.config import INITIAL_CATEGORIES, settings
from app.models import ACTIVE_STATUSES, DUPLICATE_BLOCKING_STATUSES, CategorySpec, VideoMetadata
from app.workspace import WorkspaceCategory, load_workspace_categories


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    source_url TEXT NOT NULL,
    canonical_url TEXT,
    video_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    progress INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    search_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    asr_seconds INTEGER NOT NULL DEFAULT 0,
    final_path TEXT NOT NULL DEFAULT '',
    temp_dir TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    target_path TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL DEFAULT '',
    cleanup_pending INTEGER NOT NULL DEFAULT 0,
    cleanup_error TEXT NOT NULL DEFAULT '',
    completed_at TEXT NOT NULL DEFAULT '',
    deleted_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    final_relative_path TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_video_id ON jobs(video_id);
CREATE INDEX IF NOT EXISTS idx_jobs_completed_at ON jobs(completed_at DESC);
CREATE TABLE IF NOT EXISTS categories (
    path TEXT PRIMARY KEY,
    normalized_path TEXT NOT NULL UNIQUE,
    parent_path TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL,
    include_rules_json TEXT NOT NULL DEFAULT '[]',
    exclude_rules_json TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    creation_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_categories_status ON categories(status);
"""
SCHEMA_VERSION = 1
SQLITE_BUSY_TIMEOUT_MS = 30_000
SQLITE_CONNECT_TIMEOUT_SECONDS = 30
_ACTIVE_STATUS_SQL = ",".join(f"'{status}'" for status in sorted(ACTIVE_STATUSES))
_RUNNING_STATUS_SQL = ",".join(
    f"'{status}'" for status in sorted(ACTIVE_STATUSES - {"queued"})
)
# Maintenance must not move a failed record to a new archival day.
_TOUCH_UNLESS_FAILED = "updated_at=CASE WHEN status='failed' THEN updated_at ELSE ? END"


def _table_layouts(conn: sqlite3.Connection) -> dict[str, tuple]:
    """Each table's columns (name, type, NOT NULL, default, primary key) and PK/UNIQUE indexes."""
    layouts = {}
    for table in ("jobs", "categories"):
        columns = tuple(tuple(row[1:]) for row in conn.execute(f"PRAGMA table_info({table})"))
        keys = tuple(
            sorted(
                (row[2], row[3], tuple(info[2] for info in conn.execute(f"PRAGMA index_info('{row[1]}')")))
                for row in conn.execute(f"PRAGMA index_list({table})")
                if row[3] != "c"
            )
        )
        layouts[table] = (columns, keys) if columns else ()
    return layouts


def _schema_layouts() -> dict[str, tuple]:
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(SCHEMA)
        return _table_layouts(conn)


_SCHEMA_LAYOUTS = _schema_layouts()


def apply_sqlite_performance_pragmas(conn: sqlite3.Connection) -> sqlite3.Connection:
    # WAL + synchronous=NORMAL is SQLite's recommended local-app pairing:
    # readers are not blocked, and a crash at most loses the last commit.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


HISTORY_WINDOW_MONTHS = 5
EFFECTIVE_INGEST_SQL = (
    "COALESCE(julianday(NULLIF(completed_at, '')), "
    "julianday(updated_at), julianday(created_at))"
)


def _local_now(now: datetime | None) -> tuple[datetime, datetime | None]:
    """Return the current instant and, for aware input, the tzinfo reference."""
    if now is None:
        return datetime.now().astimezone(), None
    if now.tzinfo is None:
        return now.astimezone(), None
    return now, now


def _local_midnight(day: date, reference: datetime | None) -> datetime:
    if reference is None:
        return datetime.combine(day, time.min).astimezone()
    return datetime.combine(day, time.min, tzinfo=reference.tzinfo)


def parse_timestamp(value: str | None) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def effective_ingest_at(job: dict[str, Any]) -> datetime | None:
    for key in ("completed_at", "updated_at", "created_at"):
        parsed = parse_timestamp(job.get(key))
        if parsed is not None:
            return parsed
    return None


def local_today_start(now: datetime | None = None) -> str:
    current, reference = _local_now(now)
    return _local_midnight(current.date(), reference).isoformat()


def history_start_date(today: date) -> date:
    month_index = today.year * 12 + today.month - 1 - (HISTORY_WINDOW_MONTHS - 1)
    return date(month_index // 12, month_index % 12 + 1, 1)


def local_date_bounds(now: datetime | None = None) -> tuple[str, str, str]:
    current, reference = _local_now(now)
    today_date = current.date()
    today = _local_midnight(today_date, reference)
    history = _local_midnight(history_start_date(today_date), reference)
    tomorrow = _local_midnight(today_date + timedelta(days=1), reference)
    return today.isoformat(), history.isoformat(), tomorrow.isoformat()


def bounds_from_today_start(today_start: str) -> tuple[str, str, str]:
    today = parse_timestamp(today_start)
    if today is None:
        raise ValueError("无效本地日期边界")
    today = today.replace(hour=0, minute=0, second=0, microsecond=0)
    history = _local_midnight(history_start_date(today.date()), today)
    tomorrow = today + timedelta(days=1)
    return today.isoformat(), history.isoformat(), tomorrow.isoformat()


def seconds_until_next_local_midnight(now: datetime | None = None) -> float:
    current, reference = _local_now(now)
    tomorrow = _local_midnight(current.date() + timedelta(days=1), reference)
    elapsed = tomorrow.astimezone(timezone.utc) - current.astimezone(timezone.utc)
    return max(elapsed.total_seconds(), 0.0)


def is_stale_duplicate(job: dict[str, Any], today_start: str) -> bool:
    """Whether a cancelled duplicate job belongs to a day before today."""
    if job.get("status") != "cancelled":
        return False
    if not (job.get("details") or {}).get("duplicate_of"):
        return False
    created_at = job.get("created_at") or job.get("updated_at") or ""
    try:
        return datetime.fromisoformat(created_at) < datetime.fromisoformat(today_start)
    except (TypeError, ValueError):
        return False


def _vault_note_missing(job: dict[str, Any]) -> bool:
    """Check only the exact recorded path; duplicate checks never scan a Vault."""
    if job.get("status") != "succeeded":
        return False
    raw_path = str(job.get("final_path") or "").strip()
    return not raw_path or not Path(raw_path).is_file()


def _first_live_duplicate(rows: list[sqlite3.Row]) -> sqlite3.Row | None:
    """A succeeded record whose note is gone from the Vault no longer counts."""
    for row in rows:
        if not _vault_note_missing(Database._decode(row)):
            return row
    return None


def normalize_category_path(path: str) -> str:
    components = []
    for raw in path.replace("\\", "/").split("/"):
        component = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", raw)).strip()
        if component:
            components.append(component.casefold())
    return "/".join(components)


class Database:
    JOB_UPDATE_FIELDS = {
        "final_relative_path",
        "canonical_url",
        "video_id",
        "status",
        "stage",
        "progress",
        "title",
        "description",
        "author",
        "published_at",
        "search_count",
        "input_tokens",
        "output_tokens",
        "asr_seconds",
        "final_path",
        "error",
        "details_json",
        "target_path",
        "content_sha256",
        "cleanup_pending",
        "cleanup_error",
        "completed_at",
    }

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or settings.db_path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One transaction on a connection that is closed afterwards, not left to GC."""
        with closing(sqlite3.connect(self.path, timeout=SQLITE_CONNECT_TIMEOUT_SECONDS)) as conn:
            conn.row_factory = sqlite3.Row
            apply_sqlite_performance_pragmas(conn)
            with conn:
                yield conn

    def initialize(self, *, recover_interrupted_jobs: bool = False) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            existing_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if existing_version not in (0, SCHEMA_VERSION):
                raise RuntimeError("任务数据库版本与当前 App 不一致，拒绝打开")
            # CREATE TABLE IF NOT EXISTS keeps an existing table as it is, so a
            # version-0 file with older tables must not be stamped current. Only
            # version 0 (a first start that stopped early) may still lack tables.
            existing = _table_layouts(conn)
            if any(
                (layout or existing_version) and layout != _SCHEMA_LAYOUTS[table]
                for table, layout in existing.items()
            ):
                raise RuntimeError("任务数据库版本与当前 App 不一致，拒绝打开")
            conn.executescript(SCHEMA)
            if recover_interrupted_jobs:
                now = utc_now()
                conn.execute(
                    "UPDATE jobs SET status='queued', stage='等待恢复', progress=0, updated_at=? "
                    f"WHERE status IN ({_RUNNING_STATUS_SQL})",
                    (now,),
                )
                conn.execute(
                    "UPDATE jobs SET cleanup_pending=1, "
                    "cleanup_error='上次临时文件清理被服务退出中断，可再次清理', "
                    f"{_TOUCH_UNLESS_FAILED} WHERE cleanup_pending=2",
                    (now,),
                )
                conn.execute(
                    "UPDATE jobs SET cleanup_pending=1, "
                    "cleanup_error='上次重试准备被服务退出中断，可再次重试', "
                    f"{_TOUCH_UNLESS_FAILED} WHERE cleanup_pending=3",
                    (now,),
                )
            self._seed_categories(conn)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @staticmethod
    def _seed_categories(conn: sqlite3.Connection) -> None:
        now = utc_now()
        configured = [
            (item.path, item.parent_path, item.description)
            for item in load_workspace_categories(
                settings.category_manifest_path, settings.vault_path
            )
        ]
        categories = list(INITIAL_CATEGORIES)
        categories.extend(item for item in configured if item[0] != INITIAL_CATEGORIES[0][0])
        for path, parent_path, description in categories:
            normalized = normalize_category_path(path)
            Database._respell_category(conn, path, normalized, now)
            conn.execute(
                "INSERT INTO categories "
                "(path, normalized_path, parent_path, description, source, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'seed', 'active', ?, ?) "
                "ON CONFLICT(path) DO UPDATE SET "
                "normalized_path=excluded.normalized_path, parent_path=excluded.parent_path, "
                "description=excluded.description, status='active', updated_at=excluded.updated_at "
                "WHERE categories.source='seed'",
                (path, normalized, parent_path, description, now, now),
            )

    @staticmethod
    def _respell_category(
        conn: sqlite3.Connection, path: str, normalized: str, now: str
    ) -> bool:
        """Point the row that owns `normalized` at `path` when the directory was only respelled
        (case or whitespace); `normalized_path` is UNIQUE, so a second row cannot be inserted."""
        return conn.execute(
            "UPDATE categories SET path=?, updated_at=? WHERE normalized_path=? AND path<>?",
            (path, now, normalized, path),
        ).rowcount > 0

    def list_categories(self, statuses: tuple[str, ...] = ("active",)) -> list[CategorySpec]:
        placeholders = ", ".join("?" for _ in statuses)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM categories WHERE status IN ({placeholders}) ORDER BY path",
                statuses,
            ).fetchall()
        return [self._decode_category(row) for row in rows]

    def get_category(self, path: str) -> CategorySpec | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM categories WHERE path=?", (path,)).fetchone()
        return self._decode_category(row) if row is not None else None

    def get_category_by_normalized_path(self, normalized_path: str) -> CategorySpec | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM categories WHERE normalized_path=?", (normalized_path,)
            ).fetchone()
        return self._decode_category(row) if row is not None else None

    def reserve_category(
        self,
        spec: CategorySpec,
        normalized_path: str,
    ) -> tuple[CategorySpec, bool]:
        now = utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM categories WHERE normalized_path=?", (normalized_path,)
            ).fetchone()
            if row is not None and row["status"] != "retired":
                conn.commit()
                return self._decode_category(row), False
            # A retired row belongs to a directory the user deleted; recreating it starts over.
            conn.execute("DELETE FROM categories WHERE normalized_path=?", (normalized_path,))
            conn.execute(
                "INSERT INTO categories "
                "(path, normalized_path, parent_path, description, include_rules_json, "
                "exclude_rules_json, source, status, creation_reason, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (
                    spec.path,
                    normalized_path,
                    spec.parent_path,
                    spec.description,
                    json.dumps(spec.include_rules, ensure_ascii=False),
                    json.dumps(spec.exclude_rules, ensure_ascii=False),
                    spec.source,
                    spec.creation_reason,
                    now,
                    now,
                ),
            )
            conn.commit()
        reserved = self.get_category(spec.path)
        if reserved is None:
            raise RuntimeError("分类预留失败")
        return reserved, True

    def set_category_status(self, path: str, status: str) -> CategorySpec:
        if status not in {"pending", "active", "failed", "retired"}:
            raise ValueError("无效分类状态")
        with self._connect() as conn:
            row = conn.execute(
                "UPDATE categories SET status=?, updated_at=? WHERE path=? RETURNING *",
                (status, utc_now(), path),
            ).fetchone()
        if row is None:
            raise KeyError(path)
        return self._decode_category(row)

    def reconcile_categories(self, categories: list[WorkspaceCategory]) -> int:
        """Make the active catalog match safe directories discovered in this Vault."""
        now = utc_now()
        paths = {item.path for item in categories}
        paths.add(INITIAL_CATEGORIES[0][0])
        changes = 0
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT path FROM categories WHERE status='active'"
            ).fetchall()
            for row in rows:
                if row[0] not in paths:
                    conn.execute(
                        "UPDATE categories SET status='retired', updated_at=? WHERE path=?",
                        (now, row[0]),
                    )
                    changes += 1
            for item in categories:
                path, parent, description = item.path, item.parent_path, item.description
                normalized = normalize_category_path(path)
                if self._respell_category(conn, path, normalized, now):
                    changes += 1
                existing = conn.execute(
                    "SELECT normalized_path, parent_path, description, source, status "
                    "FROM categories WHERE path=?", (path,)
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO categories "
                        "(path, normalized_path, parent_path, description, source, status, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, 'seed', 'active', ?, ?)",
                        (path, normalized, parent, description, now, now),
                    )
                    changes += 1
                else:
                    desired_description = description if existing[3] == "seed" else existing[2]
                    if (
                        existing[0] != normalized
                        or existing[1] != parent
                        or existing[2] != desired_description
                        or existing[4] != "active"
                    ):
                        conn.execute(
                            "UPDATE categories SET normalized_path=?, parent_path=?, "
                            "description=?, status='active', updated_at=? WHERE path=?",
                            (normalized, parent, desired_description, now, path),
                        )
                        changes += 1
            conn.commit()
        return changes

    @classmethod
    def _insert_queued_job(
        cls, conn: sqlite3.Connection, job_id: str, source_url: str, temp_dir: str
    ) -> dict[str, Any]:
        now = utc_now()
        row = conn.execute(
            "INSERT INTO jobs (id, source_url, status, stage, temp_dir, created_at, updated_at) "
            "VALUES (?, ?, 'queued', '等待处理', ?, ?, ?) RETURNING *",
            (job_id, source_url, temp_dir, now, now),
        ).fetchone()
        if row is None:
            raise RuntimeError("任务创建失败")
        return cls._decode(row)

    def create_job_if_available(
        self, job_id: str, source_url: str, temp_dir: str
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Atomically reject an active/succeeded duplicate URL or insert a queued job.

        A succeeded record whose note is gone from the Vault no longer counts as a duplicate.
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            placeholders = ", ".join("?" for _ in DUPLICATE_BLOCKING_STATUSES)
            duplicate = _first_live_duplicate(
                conn.execute(
                    "SELECT * FROM jobs WHERE source_url=? "
                    f"AND status IN ({placeholders}) ORDER BY created_at DESC",
                    (source_url, *DUPLICATE_BLOCKING_STATUSES),
                ).fetchall()
            )
            if duplicate is not None:
                conn.commit()
                return None, self._decode(duplicate)
            job = self._insert_queued_job(conn, job_id, source_url, temp_dir)
            conn.commit()
        return job, None

    @classmethod
    def _prepare_job_fields(
        cls, fields: dict[str, Any], *, touch: bool = True
    ) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in cls.JOB_UPDATE_FIELDS:
                raise ValueError(f"Unsupported job field: {key}")
            values[key] = json.dumps(value, ensure_ascii=False) if key == "details_json" else value
        if touch:
            values["updated_at"] = utc_now()
        return values

    def _update_job_returning(
        self,
        job_id: str,
        values: dict[str, Any],
        condition: str = "",
        params: tuple[Any, ...] = (),
    ) -> dict[str, Any] | None:
        """Apply prepared fields to one job when the extra condition still holds."""
        assignments = ", ".join(f"{key}=?" for key in values)
        with self._connect() as conn:
            row = conn.execute(
                f"UPDATE jobs SET {assignments} WHERE id=?{condition} RETURNING *",
                (*values.values(), job_id, *params),
            ).fetchone()
        return self._decode(row) if row is not None else None

    def update_job(self, job_id: str, **fields: Any) -> dict[str, Any]:
        job = self._update_job_returning(job_id, self._prepare_job_fields(fields))
        if job is None:
            raise KeyError(job_id)
        return job

    def update_job_if_status(
        self,
        job_id: str,
        expected_statuses: tuple[str, ...],
        **fields: Any,
    ) -> dict[str, Any] | None:
        if not expected_statuses:
            raise ValueError("expected_statuses must not be empty")
        placeholders = ", ".join("?" for _ in expected_statuses)
        return self._update_job_returning(
            job_id,
            self._prepare_job_fields(fields),
            f" AND status IN ({placeholders})",
            expected_statuses,
        )

    def claim_job_retry(self, job_id: str) -> dict[str, Any] | None:
        """Reserve retry preparation before recreating its work directory."""
        now = utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            cursor = conn.execute(
                f"UPDATE jobs SET cleanup_pending=3, {_TOUCH_UNLESS_FAILED} WHERE id=? "
                "AND status IN ('failed','needs_action') AND cleanup_pending IN (0,1) AND deleted_at=''",
                (now, job_id),
            )
            conn.commit()
        return self._decode(row) if cursor.rowcount == 1 else None

    def finish_job_retry_claim(
        self,
        job_id: str,
        expected_status: str,
        *,
        details: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Queue only the terminal job whose retry preparation is still owned."""
        values = self._prepare_job_fields(
            {
                "status": "queued",
                "stage": "等待重试",
                "progress": 0,
                "error": "",
                "cleanup_pending": 0,
                "cleanup_error": "",
                "details_json": details,
            }
        )
        return self._update_job_returning(
            job_id, values, " AND status=? AND cleanup_pending=3", (expected_status,)
        )

    def rollback_job_retry_claim(
        self,
        job_id: str,
        expected_status: str,
        *,
        cleanup_pending: int,
    ) -> dict[str, Any] | None:
        """Restore the prior cleanup flag when retry directory preparation fails."""
        if cleanup_pending not in {0, 1}:
            raise ValueError("retry rollback cleanup_pending must be 0 or 1")
        values = self._prepare_job_fields(
            {"cleanup_pending": cleanup_pending}, touch=expected_status != "failed"
        )
        return self._update_job_returning(
            job_id, values, " AND status=? AND cleanup_pending=3", (expected_status,)
        )

    def claim_job_cleanup(self, job_id: str) -> dict[str, Any] | None:
        """Claim destructive terminal-job cleanup across managers and processes."""
        with self._connect() as conn:
            row = conn.execute(
                f"UPDATE jobs SET cleanup_pending=2, cleanup_error='', {_TOUCH_UNLESS_FAILED} "
                "WHERE id=? AND status IN ('failed','needs_action','cancelled') "
                "AND cleanup_pending IN (0,1) AND deleted_at='' RETURNING *",
                (utc_now(), job_id),
            ).fetchone()
        return self._decode(row) if row is not None else None

    def finish_job_cleanup_claim(
        self,
        job_id: str,
        expected_status: str,
        *,
        cleanup_pending: int,
        cleanup_error: str,
        stage: str,
        details: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Finish only the still-owned cleanup claim; never overwrite newer state."""
        if cleanup_pending not in {0, 1}:
            raise ValueError("cleanup_pending must be 0 or 1 when finishing cleanup")
        # Maintenance must not move a failed record to a new archival day.
        values = self._prepare_job_fields(
            {
                "cleanup_pending": cleanup_pending,
                "cleanup_error": cleanup_error,
                "stage": stage,
                "details_json": details,
            },
            touch=expected_status != "failed",
        )
        return self._update_job_returning(
            job_id, values, " AND status=? AND cleanup_pending=2", (expected_status,)
        )

    def claim_queued_job(self, job_id: str) -> dict[str, Any] | None:
        return self.update_job_if_status(
            job_id,
            ("queued",),
            status="downloading",
            stage="准备处理",
            progress=0,
            error="",
        )

    def fail_active_job(self, job_id: str, message: str) -> dict[str, Any] | None:
        return self.update_job_if_status(
            job_id,
            tuple(sorted(ACTIVE_STATUSES)),
            status="failed",
            error=message,
        )

    def register_video_metadata(
        self, job_id: str, metadata: VideoMetadata
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Register metadata and claim a video ID in one write transaction.

        A succeeded winner whose note is gone from the Vault no longer counts as a duplicate.
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if current is None:
                raise KeyError(job_id)
            duplicate = None
            if metadata.video_id:
                placeholders = ", ".join("?" for _ in DUPLICATE_BLOCKING_STATUSES)
                duplicate = _first_live_duplicate(
                    conn.execute(
                        "SELECT * FROM jobs WHERE video_id=? "
                        "AND id<>? "
                        f"AND status IN ({placeholders}) ORDER BY created_at, id",
                        (metadata.video_id, job_id, *DUPLICATE_BLOCKING_STATUSES),
                    ).fetchall()
                )
            if duplicate is not None:
                state = ("cancelled", "已跳过同一视频的重复链接", 100, "", 2, "")
            else:
                state = (
                    str(current["status"]),
                    str(current["stage"]),
                    int(current["progress"]),
                    str(current["error"] or ""),
                    int(current["cleanup_pending"]),
                    str(current["cleanup_error"] or ""),
                )
            current = conn.execute(
                "UPDATE jobs SET canonical_url=?, video_id=?, title=?, description=?, "
                "author=?, published_at=?, status=?, stage=?, progress=?, error=?, "
                "cleanup_pending=?, cleanup_error=?, updated_at=? WHERE id=? RETURNING *",
                (
                    metadata.canonical_url,
                    metadata.video_id,
                    metadata.title,
                    metadata.description,
                    metadata.author,
                    metadata.published_at,
                    *state,
                    utc_now(),
                    job_id,
                ),
            ).fetchone()
            conn.commit()
        if current is None:
            raise KeyError(job_id)
        return (
            self._decode(current),
            self._decode(duplicate) if duplicate is not None else None,
        )

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return self._decode(row)

    def mark_job_deleted(self, job_id: str) -> dict[str, Any]:
        """Hide a succeeded record from the history view; idempotent."""
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET deleted_at=? WHERE id=? AND status='succeeded' AND deleted_at=''",
                (now, job_id),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        job = self._decode(row)
        if job["status"] != "succeeded":
            raise ValueError("只能删除已成功录入的历史记录")
        return job

    def finish_cancelled_job_delete(
        self, job_id: str, *, details: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Hide a cancelled or failed job only while this process owns the cleanup claim."""
        now = utc_now()
        details_json = json.dumps(details, ensure_ascii=False)
        with self._connect() as conn:
            row = conn.execute(
                "UPDATE jobs SET deleted_at=?, cleanup_pending=0, cleanup_error='', "
                f"details_json=?, {_TOUCH_UNLESS_FAILED} "
                "WHERE id=? AND status IN ('cancelled','failed') AND deleted_at='' "
                "AND cleanup_pending=2 RETURNING *",
                (now, details_json, now, job_id),
            ).fetchone()
        return self._decode(row) if row is not None else None

    def list_jobs(
        self,
        *,
        view: str = "current",
        today_start: str | None = None,
        history_start: str | None = None,
        tomorrow_start: str | None = None,
    ) -> list[dict[str, Any]]:
        if view not in {"current", "history"}:
            raise ValueError("无效任务视图")
        if today_start is None:
            today_start, derived_history, derived_tomorrow = local_date_bounds()
        else:
            _, derived_history, derived_tomorrow = bounds_from_today_start(today_start)
        history_start = history_start or derived_history
        tomorrow_start = tomorrow_start or derived_tomorrow
        with self._connect() as conn:
            if view == "history":
                rows = conn.execute(
                    "SELECT * FROM jobs "
                    "WHERE status IN ('succeeded','failed') "
                    "AND deleted_at='' "
                    f"AND {EFFECTIVE_INGEST_SQL} >= julianday(?) "
                    f"AND {EFFECTIVE_INGEST_SQL} < julianday(?) "
                    f"ORDER BY {EFFECTIVE_INGEST_SQL} DESC, id DESC",
                    (history_start, tomorrow_start),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs "
                    "WHERE deleted_at='' "
                    "AND NOT COALESCE("
                    f"status IN ('succeeded','failed') AND {EFFECTIVE_INGEST_SQL} < julianday(?), 0) "
                    f"ORDER BY CASE WHEN status IN ({_ACTIVE_STATUS_SQL}) THEN 0 ELSE 1 END, "
                    f"CASE WHEN status IN ({_ACTIVE_STATUS_SQL}) "
                    "THEN julianday(updated_at) ELSE "
                    f"{EFFECTIVE_INGEST_SQL} END DESC, "
                    "id DESC",
                    (today_start,),
                ).fetchall()
        jobs = [self._decode(row) for row in rows]
        if view == "current":
            jobs = [job for job in jobs if not is_stale_duplicate(job, today_start)]
        return jobs

    def expired_succeeded_jobs(
        self, *, history_start: str | None = None, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        cutoff = history_start or local_date_bounds(now)[1]
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs "
                "WHERE status IN ('succeeded','failed') "
                f"AND {EFFECTIVE_INGEST_SQL} < julianday(?) "
                f"ORDER BY {EFFECTIVE_INGEST_SQL}, id",
                (cutoff,),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def claim_expired_failed_job_cleanup(
        self, job_id: str, *, history_start: str
    ) -> dict[str, Any] | None:
        """Claim only still-expired failures, preserving their archival timestamp."""
        with self._connect() as conn:
            row = conn.execute(
                "UPDATE jobs SET cleanup_pending=2, cleanup_error='' "
                "WHERE id=? AND status='failed' AND cleanup_pending IN (0,1) "
                f"AND {EFFECTIVE_INGEST_SQL} < julianday(?) RETURNING *",
                (job_id, history_start),
            ).fetchone()
        return self._decode(row) if row is not None else None

    def release_expired_failed_job_cleanup(self, job_id: str, *, error: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET cleanup_pending=1, cleanup_error=? "
                "WHERE id=? AND status='failed' AND cleanup_pending=2",
                (error, job_id),
            )

    def permanently_delete_expired_job(
        self, job_id: str, *, history_start: str
    ) -> bool:
        cutoff = parse_timestamp(history_start)
        if cutoff is None:
            raise ValueError("无效本地日期边界")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                conn.commit()
                return False
            job = self._decode(row)
            instant = effective_ingest_at(job)
            if job.get("status") not in {"succeeded", "failed"} or instant is None or instant >= cutoff:
                conn.commit()
                return False
            conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            conn.commit()
        return True

    def queued_job_ids(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM jobs WHERE status='queued' ORDER BY created_at"
            ).fetchall()
        return [str(row["id"]) for row in rows]

    def _jobs_with_residuals(self, status: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status=? AND cleanup_pending=1 AND temp_dir<>''",
                (status,),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def succeeded_jobs_with_residuals(self) -> list[dict[str, Any]]:
        return self._jobs_with_residuals("succeeded")

    def cancelled_duplicate_jobs_with_residuals(self) -> list[dict[str, Any]]:
        return self._jobs_with_residuals("cancelled")

    @staticmethod
    def _load_json(value: object, default: Any) -> Any:
        try:
            loaded = json.loads(value or "")
        except (TypeError, json.JSONDecodeError):
            return default
        return loaded if isinstance(loaded, type(default)) else default

    @classmethod
    def _decode(cls, row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["details"] = cls._load_json(result.pop("details_json"), {})
        return result

    @classmethod
    def _decode_category(cls, row: sqlite3.Row) -> CategorySpec:
        include_rules = cls._load_json(row["include_rules_json"], [])
        exclude_rules = cls._load_json(row["exclude_rules_json"], [])
        return CategorySpec(
            path=str(row["path"]),
            parent_path=str(row["parent_path"] or ""),
            description=str(row["description"] or ""),
            include_rules=[str(item) for item in include_rules],
            exclude_rules=[str(item) for item in exclude_rules],
            source=str(row["source"]),
            status=str(row["status"]),
            creation_reason=str(row["creation_reason"] or ""),
        )


db = Database()
