from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.messages import msg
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
        fields["stage"] = msg("stage.succeeded")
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


@pytest.mark.parametrize(
    ("now", "history"),
    [
        (datetime(2026, 8, 11, 18, 30, tzinfo=SGT), HISTORY_START),
        (datetime(2027, 1, 15, 12, tzinfo=SGT), "2026-09-01T00:00:00+08:00"),
        (datetime(2024, 6, 30, 12, tzinfo=SGT), "2024-02-01T00:00:00+08:00"),
    ],
)
def test_local_date_bounds_cover_current_and_previous_four_calendar_months(now, history) -> None:
    today, start, tomorrow = local_date_bounds(now)

    assert start == history
    assert datetime.fromisoformat(tomorrow) == datetime.fromisoformat(today) + timedelta(days=1)
    assert local_today_start(now) == today


def test_midnight_delay_and_bounds_follow_local_and_dst_offsets() -> None:
    assert seconds_until_next_local_midnight(datetime(2026, 8, 11, 23, 0, tzinfo=SGT)) == 3600
    eastern = ZoneInfo("America/New_York")
    _today, history, _tomorrow = local_date_bounds(datetime(2026, 11, 20, 12, 0, tzinfo=eastern))
    assert datetime.fromisoformat(history).utcoffset() == timedelta(hours=-4)
    assert seconds_until_next_local_midnight(datetime(2026, 3, 8, 0, 30, tzinfo=eastern)) == 22.5 * 60 * 60


def test_history_window_uses_local_day_boundaries_and_stable_order(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    for job_id, completed_at in [
        ("before-window", "2026-03-31T15:59:59+00:00"),
        ("window-start", "2026-03-31T16:00:00+00:00"),
        ("tie-a", "2026-08-10T10:00:00+00:00"),
        ("tie-b", "2026-08-10T18:00:00+08:00"),
        ("today-midnight", "2026-08-11T00:00:00+08:00"),
        ("today-utc", "2026-08-10T16:00:01+00:00"),
        ("tomorrow", "2026-08-12T00:00:00+08:00"),
    ]:
        stamp_job(database, tmp_path, job_id, completed_at=completed_at)

    assert history_ids(database) == ["today-utc", "today-midnight", "tie-b", "tie-a", "window-start"]


@pytest.mark.parametrize("completed_at", ["", "not-a-timestamp"])
def test_history_window_falls_back_for_missing_or_invalid_completed_at(tmp_path: Path, completed_at: str) -> None:
    database = make_database(tmp_path)
    stamp_job(
        database, tmp_path, "updated-fallback", completed_at=completed_at,
        updated_at="2026-08-10T15:59:59+00:00", created_at="2026-08-10T15:00:00+00:00",
    )
    stamp_job(
        database, tmp_path, "created-only", completed_at="bad", updated_at="also-bad",
        created_at="2026-04-01T08:00:00+08:00",
    )

    assert history_ids(database) == ["updated-fallback", "created-only"]
    assert effective_ingest_at(database.get_job("updated-fallback")) == datetime.fromisoformat(
        "2026-08-10T15:59:59+00:00"
    )


def test_current_view_keeps_today_and_unfinished_jobs(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    stamp_job(database, tmp_path, "history", completed_at="2026-08-10T15:59:59+00:00")
    stamp_job(database, tmp_path, "today", completed_at="2026-08-10T16:00:01+00:00")
    stamp_job(database, tmp_path, "today-failed", status="failed", updated_at=TODAY_START)
    stamp_job(database, tmp_path, "yesterday-failed", status="failed", updated_at="2026-08-10T15:59:59Z")
    stamp_job(database, tmp_path, "hidden-failed", status="failed", updated_at=TODAY_START, deleted_at=TODAY_START)
    stamp_job(database, tmp_path, "old-needs-action", status="needs_action", updated_at="2026-08-09T00:00:00Z")
    stamp_job(database, tmp_path, "active", status="queued", updated_at="2026-08-11T09:00:00+08:00")
    for job_id, created_at, duplicate_of in [
        ("stale-duplicate", "2026-08-10T10:00:00+00:00", "winner"),
        ("today-duplicate", "2026-08-10T17:00:00+00:00", "winner"),
        ("old-user-cancelled", "2026-08-10T10:00:00+00:00", ""),
    ]:
        stamp_job(database, tmp_path, job_id, status="cancelled", created_at=created_at, updated_at=TODAY_START)
        database.update_job(job_id, details_json={"duplicate_of": duplicate_of} if duplicate_of else {})

    current = [job["id"] for job in database.list_jobs(today_start=TODAY_START)]

    assert current[0] == "active"
    assert set(current) == {
        "active", "today", "today-failed", "old-needs-action", "today-duplicate", "old-user-cancelled",
    }
    assert history_ids(database) == ["today", "today-failed", "yesterday-failed", "history"]


def test_only_still_expired_finished_records_are_deleted(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    stamp_job(database, tmp_path, "expired", completed_at="2026-03-31T23:00:00+08:00")
    stamp_job(
        database, tmp_path, "hidden-expired", completed_at="2026-03-01T10:00:00+08:00",
        deleted_at="2026-07-20T10:00:00+08:00",
    )
    stamp_job(database, tmp_path, "kept", completed_at=HISTORY_START)
    for status in ("queued", "needs_action", "cancelled"):
        stamp_job(database, tmp_path, f"old-{status}", status=status, updated_at="2026-03-01T10:00:00+08:00")

    assert [job["id"] for job in database.expired_succeeded_jobs(history_start=HISTORY_START)] == [
        "hidden-expired",
        "expired",
    ]
    for job_id in ("kept", "old-queued", "old-needs_action", "old-cancelled"):
        assert database.permanently_delete_expired_job(job_id, history_start=HISTORY_START) is False
    assert database.permanently_delete_expired_job("expired", history_start=HISTORY_START) is True
    with pytest.raises(KeyError):
        database.get_job("expired")


def make_manager(tmp_path: Path) -> tuple[JobManager, Database, Path]:
    vault = tmp_path / "vault"
    (vault / "待归类").mkdir(parents=True)
    (tmp_path / "jobs").mkdir()
    database = make_database(tmp_path)
    return JobManager(database, jobs_root=tmp_path / "jobs", vault_path=vault), database, vault


@pytest.mark.asyncio
async def test_purge_deletes_expired_records_and_keeps_vault_markdown(tmp_path: Path) -> None:
    manager, database, vault = make_manager(tmp_path)
    note = vault / "kept.md"
    note.write_text("# 保留笔记\n", encoding="utf-8")
    succeeded = stamp_job(database, tmp_path, "expired", completed_at="2026-03-01T10:00:00+08:00", final_path=str(note))
    (succeeded / "audio.mp3").write_bytes(b"temp")
    failed = stamp_job(
        database, tmp_path, "expired-failed", status="failed", updated_at="2026-03-31T23:59:59+08:00",
        final_path=str(note),
    )
    (failed / "audio.mp3").write_bytes(b"temp")
    stamp_job(database, tmp_path, "fresh-failed", status="failed", updated_at=HISTORY_START)

    await manager.cleanup.purge_expired_succeeded_jobs(now=datetime(2026, 8, 11, 9, tzinfo=SGT))

    for job_id in ("expired", "expired-failed"):
        with pytest.raises(KeyError):
            database.get_job(job_id)
    assert not succeeded.exists() and not failed.exists()
    assert note.read_text(encoding="utf-8") == "# 保留笔记\n"
    assert database.get_job("fresh-failed")["status"] == "failed"
    created, duplicate = database.create_job_if_available(
        "again", "https://v.douyin.com/expired", str(tmp_path / "jobs" / "again")
    )
    assert created is not None and duplicate is None


@pytest.mark.asyncio
async def test_purge_cleanup_failure_retries_later_but_history_hides_row(tmp_path: Path, monkeypatch) -> None:
    manager, database, vault = make_manager(tmp_path)
    work_dir = stamp_job(database, tmp_path, "stuck", completed_at="2026-03-01T10:00:00+08:00")
    (work_dir / "audio.mp3").write_bytes(b"temp")
    monkeypatch.setattr(manager.cleanup, "remove_work_dir", cleanup_raises_busy)

    await manager.cleanup.purge_expired_succeeded_jobs(now=datetime(2026, 8, 11, 9, tzinfo=SGT))

    stuck = database.get_job("stuck")
    assert (stuck["status"], stuck["cleanup_pending"]) == ("succeeded", 1)
    assert "占用" in stuck["cleanup_error"]["params"]["detail"]
    assert work_dir.exists()
    assert "stuck" not in history_ids(database)


@pytest.mark.asyncio
async def test_start_runs_expiry_and_retention_task_can_be_cancelled(tmp_path: Path, monkeypatch) -> None:
    manager, database, _vault = make_manager(tmp_path)
    stamp_job(database, tmp_path, "expired", completed_at="2026-03-01T10:00:00+08:00")
    stamp_job(database, tmp_path, "expired-failed", status="failed", updated_at="2026-03-01T00:00:00Z")
    monkeypatch.setattr("app.job_cleanup.seconds_until_next_local_midnight", lambda now=None: 3600)

    await asyncio.wait_for(manager.start(), timeout=2)
    try:
        for job_id in ("expired", "expired-failed"):
            with pytest.raises(KeyError):
                database.get_job(job_id)
        task = manager._retention_task
        assert task is not None and not task.done()
    finally:
        await asyncio.wait_for(manager.stop(), timeout=2)

    assert task.done()
    assert manager._retention_task is None


@pytest.mark.asyncio
async def test_retention_loop_publishes_reset_after_midnight(tmp_path: Path, monkeypatch) -> None:
    manager, _database, _vault = make_manager(tmp_path)
    queue = manager.broker.subscribe()
    monkeypatch.setattr("app.job_cleanup.seconds_until_next_local_midnight", lambda now=None: 0.001)

    task = asyncio.create_task(manager.cleanup.retention_loop())
    try:
        assert (await asyncio.wait_for(queue.get(), timeout=1))["type"] == "reset"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cleanup", "cleanup_failure", "delete_failure"])
async def test_archived_failure_stays_in_history_after_temp_maintenance(tmp_path, monkeypatch, action):
    manager, database, _ = make_manager(tmp_path)
    original_date = "2026-08-10T15:59:59Z"
    work = stamp_job(database, tmp_path, "archived-failed", status="failed", updated_at=original_date)
    if action.endswith("failure"):
        monkeypatch.setattr(manager.cleanup, "remove_work_dir", cleanup_raises_busy)
        operation = manager.cleanup.delete if action == "delete_failure" else manager.cleanup.cleanup_failed
        with pytest.raises(ValueError, match=r"job\.cleanup_failed"):
            await operation("archived-failed")
        assert work.exists()
    else:
        await manager.cleanup.cleanup_failed("archived-failed")
        assert not work.exists()
    assert database.get_job("archived-failed")["updated_at"] == original_date
    assert database.list_jobs(today_start=TODAY_START) == []
    assert history_ids(database) == ["archived-failed"]
