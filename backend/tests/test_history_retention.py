from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.database import (
    Database,
    effective_ingest_at,
    local_date_bounds,
    local_today_start,
    seconds_until_next_local_midnight,
)
from app.pipeline import JobManager
from tests.fakes import cleanup_raises_busy, make_database, seed_job


SGT = timezone(timedelta(hours=8))
TODAY_START = "2026-08-11T00:00:00+08:00"
HISTORY_START = "2026-04-01T00:00:00+08:00"
TOMORROW_START = "2026-08-12T00:00:00+08:00"


def stamp_job(
    database: Database,
    tmp_path: Path,
    job_id: str,
    *,
    status: str = "succeeded",
    completed_at: str = "",
    updated_at: str | None = None,
    created_at: str | None = None,
    deleted_at: str = "",
    temp_dir: str | None = None,
    final_path: str = "",
    source_url: str | None = None,
) -> Path:
    work_dir = Path(temp_dir) if temp_dir is not None else tmp_path / "jobs" / job_id
    if temp_dir is None:
        work_dir.mkdir(parents=True, exist_ok=True)
    seed_job(
        database,
        job_id,
        source_url or f"https://v.douyin.com/{job_id}",
        str(work_dir) if work_dir else "",
    )
    fields: dict[str, object] = {"status": status, "final_path": final_path}
    if status == "succeeded":
        fields["stage"] = "已完成"
        fields["completed_at"] = completed_at
    database.update_job(job_id, **fields)
    created = created_at or completed_at or updated_at or TODAY_START
    updated = updated_at or completed_at or created
    with sqlite3.connect(database.path) as connection:
        connection.execute(
            "UPDATE jobs SET created_at=?, updated_at=?, completed_at=?, deleted_at=? WHERE id=?",
            (created, updated, completed_at, deleted_at, job_id),
        )
    return work_dir


def history_ids(database: Database) -> list[str]:
    return [
        job["id"]
        for job in database.list_jobs(
            view="history",
            today_start=TODAY_START,
            history_start=HISTORY_START,
            tomorrow_start=TOMORROW_START,
        )
    ]


def test_local_date_bounds_cover_current_and_previous_four_calendar_months() -> None:
    now = datetime(2026, 8, 11, 18, 30, tzinfo=SGT)
    today, history, tomorrow = local_date_bounds(now)

    assert today == TODAY_START
    assert history == HISTORY_START
    assert tomorrow == TOMORROW_START
    assert history == "2026-04-01T00:00:00+08:00"
    assert datetime.fromisoformat(tomorrow) == datetime.fromisoformat(today) + timedelta(days=1)
    assert local_today_start(now) == today


def test_local_date_bounds_cross_year_and_include_leap_month() -> None:
    _today, history, _tomorrow = local_date_bounds(
        datetime(2027, 1, 15, 12, tzinfo=SGT)
    )
    assert history == "2026-09-01T00:00:00+08:00"

    _today, history, _tomorrow = local_date_bounds(
        datetime(2024, 6, 30, 12, tzinfo=SGT)
    )
    assert history == "2024-02-01T00:00:00+08:00"


def test_history_window_includes_today_and_first_day_of_fifth_month(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    stamp_job(
        database,
        tmp_path,
        "window-start",
        completed_at="2026-04-01T00:00:00+08:00",
    )
    stamp_job(
        database,
        tmp_path,
        "just-inside",
        completed_at="2026-03-31T16:00:00+00:00",
    )
    stamp_job(
        database,
        tmp_path,
        "today-midnight",
        completed_at="2026-08-11T00:00:00+08:00",
    )
    stamp_job(
        database,
        tmp_path,
        "today-utc",
        completed_at="2026-08-10T16:00:01+00:00",
    )
    stamp_job(
        database,
        tmp_path,
        "tomorrow",
        completed_at="2026-08-12T00:00:00+08:00",
    )
    stamp_job(
        database,
        tmp_path,
        "before-window",
        completed_at="2026-03-31T23:59:59+08:00",
    )

    assert history_ids(database) == [
        "today-utc",
        "today-midnight",
        "window-start",
        "just-inside",
    ]


def test_utc_instants_archive_against_singapore_date_boundaries(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    stamp_job(
        database,
        tmp_path,
        "still-march-31",
        completed_at="2026-03-31T15:59:59+00:00",
    )
    stamp_job(
        database,
        tmp_path,
        "april-1-local",
        completed_at="2026-03-31T16:00:00+00:00",
    )
    stamp_job(
        database,
        tmp_path,
        "aug-10-local",
        completed_at="2026-08-10T15:59:59+00:00",
    )
    stamp_job(
        database,
        tmp_path,
        "aug-11-local",
        completed_at="2026-08-10T16:00:00+00:00",
    )

    ids = history_ids(database)
    assert "still-march-31" not in ids
    assert ids[:3] == ["aug-11-local", "aug-10-local", "april-1-local"]


@pytest.mark.parametrize("completed_at", ["", "not-a-timestamp"])
def test_history_window_falls_back_for_missing_or_invalid_completed_at(
    tmp_path: Path, completed_at: str
) -> None:
    database = make_database(tmp_path)
    stamp_job(
        database,
        tmp_path,
        "updated-fallback",
        completed_at=completed_at,
        updated_at="2026-08-10T15:59:59+00:00",
        created_at="2026-08-10T15:00:00+00:00",
    )
    stamp_job(
        database,
        tmp_path,
        "created-only",
        completed_at="bad",
        updated_at="also-bad",
        created_at="2026-04-01T08:00:00+08:00",
    )

    assert history_ids(database) == ["updated-fallback", "created-only"]
    updated_fallback = database.get_job("updated-fallback")
    assert effective_ingest_at(updated_fallback) == datetime.fromisoformat("2026-08-10T15:59:59+00:00")


def test_history_query_includes_today_and_keeps_stable_descending_order(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    stamp_job(
        database, tmp_path, "older", completed_at="2026-08-09T20:00:00+08:00"
    )
    stamp_job(
        database, tmp_path, "tie-a", completed_at="2026-08-10T10:00:00+00:00"
    )
    stamp_job(
        database, tmp_path, "tie-b", completed_at="2026-08-10T18:00:00+08:00"
    )
    stamp_job(
        database, tmp_path, "today", completed_at="2026-08-11T09:30:00+08:00"
    )

    assert history_ids(database) == ["today", "tie-b", "tie-a", "older"]


def test_expired_succeeded_jobs_are_listed_including_hidden_records(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    stamp_job(
        database,
        tmp_path,
        "expired",
        completed_at="2026-03-31T23:00:00+08:00",
    )
    stamp_job(
        database,
        tmp_path,
        "hidden-expired",
        completed_at="2026-03-01T10:00:00+08:00",
        deleted_at="2026-07-20T10:00:00+08:00",
    )
    stamp_job(
        database,
        tmp_path,
        "kept",
        completed_at="2026-04-01T00:00:00+08:00",
    )

    expired = [
        job["id"]
        for job in database.expired_succeeded_jobs(history_start=HISTORY_START)
    ]
    assert expired == ["hidden-expired", "expired"]
    assert "kept" not in expired


@pytest.mark.parametrize(
    "status",
    ["queued", "downloading", "failed", "needs_action", "cancelled"],
)
def test_non_succeeded_jobs_are_not_expired(tmp_path: Path, status: str) -> None:
    database = make_database(tmp_path)
    stamp_job(
        database,
        tmp_path,
        "old-other",
        status=status,
        completed_at="2026-06-01T10:00:00+08:00",
        updated_at="2026-06-01T10:00:00+08:00",
        created_at="2026-06-01T10:00:00+08:00",
    )

    assert database.expired_succeeded_jobs(history_start=HISTORY_START) == []
    assert database.permanently_delete_expired_job("old-other", history_start=HISTORY_START) is False
    assert database.get_job("old-other")["status"] == status


def test_permanently_delete_expired_job_rechecks_status_and_cutoff(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    stamp_job(
        database,
        tmp_path,
        "fresh",
        completed_at="2026-08-11T10:00:00+08:00",
    )
    stamp_job(
        database,
        tmp_path,
        "expired",
        completed_at="2026-03-01T10:00:00+08:00",
    )

    assert database.permanently_delete_expired_job("fresh", history_start=HISTORY_START) is False
    assert database.get_job("fresh")["id"] == "fresh"
    assert database.permanently_delete_expired_job("expired", history_start=HISTORY_START) is True
    with pytest.raises(KeyError):
        database.get_job("expired")


def make_manager(tmp_path: Path) -> tuple[JobManager, Database, Path]:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "待归类").mkdir()
    jobs_root = tmp_path / "jobs"
    jobs_root.mkdir()
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    manager = JobManager(database, jobs_root=jobs_root, vault_path=vault)
    return manager, database, vault


@pytest.mark.asyncio
async def test_purge_deletes_expired_success_and_keeps_vault_markdown(tmp_path: Path) -> None:
    manager, database, vault = make_manager(tmp_path)
    note = vault / "kept.md"
    note.write_text("# 保留笔记\n", encoding="utf-8")
    work_dir = stamp_job(
        database,
        tmp_path,
        "expired",
        completed_at="2026-03-01T10:00:00+08:00",
        final_path=str(note),
    )
    (work_dir / "audio.mp3").write_bytes(b"temp")
    (work_dir / "checkpoint.json").write_text("{}", encoding="utf-8")
    stamp_job(
        database,
        tmp_path,
        "hidden-expired",
        completed_at="2026-03-02T10:00:00+08:00",
        deleted_at="2026-07-20T10:00:00+08:00",
        final_path=str(note),
    )
    stamp_job(
        database,
        tmp_path,
        "active-old",
        status="failed",
        completed_at="2026-06-01T10:00:00+08:00",
        updated_at="2026-06-01T10:00:00+08:00",
        created_at="2026-06-01T10:00:00+08:00",
    )

    await manager.cleanup.purge_expired_succeeded_jobs(
        now=datetime(2026, 8, 11, 9, tzinfo=SGT)
    )

    with pytest.raises(KeyError):
        database.get_job("expired")
    with pytest.raises(KeyError):
        database.get_job("hidden-expired")
    assert not work_dir.exists()
    assert note.is_file()
    assert note.read_text(encoding="utf-8") == "# 保留笔记\n"
    assert database.get_job("active-old")["status"] == "failed"
    created, duplicate = database.create_job_if_available(
        "again", "https://v.douyin.com/expired", str(tmp_path / "jobs" / "again")
    )
    assert created is not None
    assert duplicate is None


@pytest.mark.asyncio
async def test_purge_cleanup_failure_retries_later_but_history_hides_row(
    tmp_path: Path, monkeypatch
) -> None:
    manager, database, vault = make_manager(tmp_path)
    note = vault / "kept.md"
    note.write_text("# 笔记\n", encoding="utf-8")
    work_dir = stamp_job(
        database,
        tmp_path,
        "stuck",
        completed_at="2026-03-01T10:00:00+08:00",
        final_path=str(note),
    )
    (work_dir / "audio.mp3").write_bytes(b"temp")

    monkeypatch.setattr(manager.cleanup, "remove_work_dir", cleanup_raises_busy)
    await manager.cleanup.purge_expired_succeeded_jobs(
        now=datetime(2026, 8, 11, 9, tzinfo=SGT)
    )

    stuck = database.get_job("stuck")
    assert stuck["status"] == "succeeded"
    assert stuck["cleanup_pending"] == 1
    assert "占用" in stuck["cleanup_error"]
    assert work_dir.exists()
    assert note.is_file()
    assert "stuck" not in history_ids(database)


@pytest.mark.asyncio
async def test_missing_temp_dir_is_treated_as_cleanup_success(tmp_path: Path) -> None:
    manager, database, _vault = make_manager(tmp_path)
    work_dir = stamp_job(
        database,
        tmp_path,
        "already-clean",
        completed_at="2026-03-01T10:00:00+08:00",
    )
    work_dir.rmdir()

    await manager.cleanup.purge_expired_succeeded_jobs(
        now=datetime(2026, 8, 11, 9, tzinfo=SGT)
    )

    with pytest.raises(KeyError):
        database.get_job("already-clean")


@pytest.mark.asyncio
async def test_start_runs_expiry_and_retention_task_can_be_cancelled(tmp_path: Path, monkeypatch) -> None:
    manager, database, vault = make_manager(tmp_path)
    note = vault / "kept.md"
    note.write_text("# 笔记\n", encoding="utf-8")
    stamp_job(
        database,
        tmp_path,
        "expired",
        completed_at="2026-03-01T10:00:00+08:00",
        final_path=str(note),
    )
    monkeypatch.setattr(
        "app.job_cleanup.seconds_until_next_local_midnight",
        lambda now=None: 3600,
    )

    await manager.start()
    try:
        with pytest.raises(KeyError):
            database.get_job("expired")
        assert note.is_file()
        task = manager._retention_task
        assert task is not None and not task.done()
        assert task not in manager.workers
    finally:
        await asyncio.wait_for(manager.stop(), timeout=2)

    assert task.done()
    assert manager._retention_task is None
    assert manager.workers == []


def test_seconds_until_next_local_midnight_uses_local_timezone() -> None:
    now = datetime(2026, 8, 11, 23, 0, tzinfo=SGT)
    delay = seconds_until_next_local_midnight(now)
    assert delay == 3600


def test_local_date_bounds_and_midnight_delay_follow_dst_offsets() -> None:
    eastern = ZoneInfo("America/New_York")
    autumn = datetime(2026, 11, 20, 12, 0, tzinfo=eastern)
    _today, history, _tomorrow = local_date_bounds(autumn)
    assert datetime.fromisoformat(history).utcoffset() == timedelta(hours=-4)

    spring = datetime(2026, 3, 8, 0, 30, tzinfo=eastern)
    assert seconds_until_next_local_midnight(spring) == 22.5 * 60 * 60


@pytest.mark.asyncio
async def test_retention_loop_publishes_reset_after_midnight(
    tmp_path: Path, monkeypatch
) -> None:
    manager, _database, _vault = make_manager(tmp_path)
    queue = manager.broker.subscribe()
    monkeypatch.setattr(
        "app.job_cleanup.seconds_until_next_local_midnight",
        lambda now=None: 0.001,
    )

    task = asyncio.create_task(manager.cleanup.retention_loop())
    try:
        event = await asyncio.wait_for(queue.get(), timeout=1)
        assert event["type"] == "reset"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        manager.broker.unsubscribe(queue)


def test_failed_records_follow_local_day_and_hidden_record_filters(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    stamp_job(database, tmp_path, "today-failed", status="failed", updated_at=TODAY_START)
    stamp_job(database, tmp_path, "yesterday-failed", status="failed", updated_at="2026-08-10T15:59:59Z")
    stamp_job(database, tmp_path, "hidden-failed", status="failed", updated_at=TODAY_START, deleted_at=TODAY_START)
    stamp_job(database, tmp_path, "old-needs-action", status="needs_action", updated_at="2026-08-09T00:00:00Z")
    current = {job["id"] for job in database.list_jobs(today_start=TODAY_START)}
    assert current == {"today-failed", "old-needs-action"}
    assert history_ids(database) == ["today-failed", "yesterday-failed"]
    assert effective_ingest_at(database.get_job("yesterday-failed")) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("hidden", [False, True])
async def test_purge_expired_failed_records_preserves_notes_and_fresh_records(tmp_path: Path, hidden: bool) -> None:
    manager, database, vault = make_manager(tmp_path)
    note = vault / "keep.md"
    note.write_bytes(b"existing note\n")
    work = stamp_job(database, tmp_path, "expired-failed", status="failed", updated_at="2026-03-31T23:59:59+08:00", deleted_at=TODAY_START if hidden else "", final_path=str(note))
    (work / "audio.mp3").write_bytes(b"temp")
    stamp_job(database, tmp_path, "fresh-failed", status="failed", updated_at=HISTORY_START)
    stamp_job(database, tmp_path, "old-needs-action", status="needs_action", updated_at="2026-03-01T00:00:00Z")
    assert database.permanently_delete_expired_job("fresh-failed", history_start=HISTORY_START) is False
    assert database.permanently_delete_expired_job("old-needs-action", history_start=HISTORY_START) is False
    await manager.cleanup.purge_expired_succeeded_jobs(now=datetime(2026, 8, 11, 9, tzinfo=SGT))
    with pytest.raises(KeyError):
        database.get_job("expired-failed")
    assert not work.exists()
    assert note.read_bytes() == b"existing note\n"
    assert database.get_job("fresh-failed")["status"] == "failed"
    assert database.get_job("old-needs-action")["status"] == "needs_action"


@pytest.mark.asyncio
async def test_failed_retention_rechecks_expiry_and_keeps_failed_cleanup_date(tmp_path: Path, monkeypatch) -> None:
    manager, database, _ = make_manager(tmp_path)
    work = stamp_job(database, tmp_path, "expired-failed", status="failed", updated_at="2026-03-01T00:00:00Z")
    stale = database.get_job("expired-failed")
    database.update_job("expired-failed", stage="just retried")
    await manager.cleanup._purge_one_expired_job(stale, HISTORY_START)
    assert work.exists()
    with sqlite3.connect(database.path) as connection:
        connection.execute("UPDATE jobs SET updated_at=? WHERE id=?", (stale["updated_at"], stale["id"]))
    def fail_cleanup(_path):
        raise OSError("cleanup failed")
    monkeypatch.setattr(manager.cleanup, "remove_work_dir", fail_cleanup)
    await manager.cleanup._purge_one_expired_job(stale, HISTORY_START)
    latest = database.get_job(stale["id"])
    assert latest["cleanup_pending"] == 1
    assert latest["updated_at"] == stale["updated_at"]
    assert latest["cleanup_error"] == "cleanup failed"
    assert work.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_retention_claim_blocks_retry_and_releases_on_cancellation(tmp_path, monkeypatch, cancel):
    import threading
    manager, database, _ = make_manager(tmp_path)
    work = stamp_job(database, tmp_path, "expired-failed", status="failed", updated_at="2026-03-01T00:00:00Z")
    other = JobManager(Database(database.path), jobs_root=tmp_path / "jobs")
    started = threading.Event()
    release = threading.Event()
    def cleanup(path):
        started.set()
        assert release.wait(timeout=3)
        if cancel:
            raise OSError("interrupted cleanup")
        path.rmdir()
    monkeypatch.setattr(manager.cleanup, "remove_work_dir", cleanup)
    job = database.get_job("expired-failed")
    task = asyncio.create_task(manager.cleanup._purge_one_expired_job(job, HISTORY_START))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        for action in [other.retry, other.cleanup.cleanup_failed, other.cleanup.delete]:
            with pytest.raises(ValueError, match="正在清理"):
                await action(job["id"])
        if cancel:
            task.cancel()
    finally:
        release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
    if cancel:
        assert database.get_job(job["id"])["cleanup_pending"] == 1
        assert database.get_job(job["id"])["updated_at"] == job["updated_at"]
        assert work.exists()
    else:
        with pytest.raises(KeyError):
            database.get_job(job["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cleanup", "cleanup_failure", "delete_failure"])
async def test_archived_failure_stays_in_history_after_temp_maintenance(tmp_path, monkeypatch, action):
    manager, database, _ = make_manager(tmp_path)
    original_date = "2026-08-10T15:59:59Z"
    work = stamp_job(database, tmp_path, "archived-failed", status="failed", updated_at=original_date)
    if action.endswith("failure"):
        def fail_cleanup(_path):
            raise OSError("busy directory")
        monkeypatch.setattr(manager.cleanup, "remove_work_dir", fail_cleanup)
        operation = manager.cleanup.delete if action == "delete_failure" else manager.cleanup.cleanup_failed
        with pytest.raises(ValueError, match="临时文件清理失败"):
            await operation("archived-failed")
        assert work.exists()
    else:
        await manager.cleanup.cleanup_failed("archived-failed")
        assert not work.exists()
    assert database.get_job("archived-failed")["updated_at"] == original_date
    assert database.list_jobs(today_start=TODAY_START) == []
    assert history_ids(database) == ["archived-failed"]


def test_archived_failed_cleanup_claim_recovery_preserves_archival_date(tmp_path):
    database = make_database(tmp_path)
    original_date = "2026-08-10T15:59:59Z"
    stamp_job(database, tmp_path, "archived-failed", status="failed", updated_at=original_date)
    claimed = database.claim_job_cleanup("archived-failed")
    assert claimed["updated_at"] == original_date
    database.initialize(recover_interrupted_jobs=True)
    recovered = database.get_job("archived-failed")
    assert recovered["cleanup_pending"] == 1
    assert recovered["updated_at"] == original_date
    assert database.list_jobs(today_start=TODAY_START) == []
    assert history_ids(database) == ["archived-failed"]


@pytest.mark.parametrize("recover", [False, True])
def test_failed_retry_preparation_keeps_archive_date_until_queued(tmp_path, recover):
    database = make_database(tmp_path)
    original_date = "2026-08-10T15:59:59Z"
    stamp_job(database, tmp_path, "archived-failed", status="failed", updated_at=original_date)
    assert database.claim_job_retry("archived-failed") is not None
    if recover:
        database.initialize(recover_interrupted_jobs=True)
    else:
        database.rollback_job_retry_claim("archived-failed", "failed", cleanup_pending=0)
    assert database.get_job("archived-failed")["updated_at"] == original_date
    assert database.list_jobs(today_start=TODAY_START) == []
    assert history_ids(database) == ["archived-failed"]
    assert database.claim_job_retry("archived-failed") is not None
    queued = database.finish_job_retry_claim("archived-failed", "failed", details={})
    assert queued["status"] == "queued"
    assert queued["updated_at"] != original_date
    assert [job["id"] for job in database.list_jobs(today_start=TODAY_START)] == ["archived-failed"]


@pytest.mark.asyncio
async def test_start_purges_expired_failed_record_without_reentering_lifecycle_lock(tmp_path, monkeypatch):
    manager, database, vault = make_manager(tmp_path)
    note = vault / "keep.md"
    note.write_bytes(b"existing note\n")
    work = stamp_job(
        database, tmp_path, "expired-failed", status="failed",
        updated_at="2026-03-01T00:00:00Z", final_path=str(note),
    )
    monkeypatch.setattr("app.job_cleanup.local_date_bounds", lambda now=None: (TODAY_START, HISTORY_START, TOMORROW_START))
    try:
        await asyncio.wait_for(manager.start(), timeout=2)
        with pytest.raises(KeyError):
            database.get_job("expired-failed")
        assert not work.exists()
        assert note.read_bytes() == b"existing note\n"
        assert manager.workers
    finally:
        await asyncio.wait_for(manager.stop(), timeout=2)


@pytest.mark.asyncio
async def test_failed_purge_releases_claim_without_false_error_when_delete_is_skipped(tmp_path, monkeypatch):
    manager, database, _ = make_manager(tmp_path)
    work = stamp_job(database, tmp_path, "expired-failed", status="failed", updated_at="2026-03-01T00:00:00Z")
    monkeypatch.setattr(database, "permanently_delete_expired_job", lambda *args, **kwargs: False)
    await manager.cleanup._purge_one_expired_job(database.get_job("expired-failed"), HISTORY_START)
    remaining = database.get_job("expired-failed")
    assert remaining["cleanup_pending"] != 2
    assert remaining["cleanup_error"] == ""
    assert not work.exists()
