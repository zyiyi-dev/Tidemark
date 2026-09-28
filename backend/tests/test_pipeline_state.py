from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from app.database import SCHEMA, Database
from app.models import VideoMetadata
from tests.fakes import make_database, seed_job


def test_schema_declares_deleted_at_for_new_databases() -> None:
    assert "deleted_at TEXT NOT NULL DEFAULT ''" in SCHEMA


def test_duplicate_url_check_and_insert_are_atomic(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    barrier = Barrier(2)

    def create(index: int):
        barrier.wait()
        return database.create_job_if_available(
            f"job-{index}",
            "https://v.douyin.com/same",
            str(tmp_path / "jobs" / f"job-{index}"),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, range(2)))

    assert sum(job is not None for job, _duplicate in results) == 1
    assert sum(duplicate is not None for _job, duplicate in results) == 1


def test_awaiting_confirmation_url_still_blocks_duplicates(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    first, duplicate = database.create_job_if_available(
        "draft", "https://v.douyin.com/draft", str(tmp_path / "draft")
    )
    assert first is not None and duplicate is None
    database.update_job("draft", status="awaiting_confirmation")

    created, duplicate = database.create_job_if_available(
        "again", "https://v.douyin.com/draft", str(tmp_path / "again")
    )
    assert created is None
    assert duplicate is not None and duplicate["id"] == "draft"
    assert "draft" not in database.queued_job_ids()
    database.initialize(recover_interrupted_jobs=True)
    assert database.get_job("draft")["status"] == "awaiting_confirmation"
    assert database.queued_job_ids() == []
    assert database.fail_active_job("draft", "不应失败") is None
    assert database.get_job("draft")["status"] == "awaiting_confirmation"


def test_needs_action_url_still_blocks_duplicates(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    first, duplicate = database.create_job_if_available(
        "gated", "https://v.douyin.com/gated", str(tmp_path / "gated")
    )
    assert first is not None and duplicate is None
    database.update_job("gated", status="needs_action")

    created, duplicate = database.create_job_if_available(
        "again", "https://v.douyin.com/gated", str(tmp_path / "again")
    )
    assert created is None
    assert duplicate is not None and duplicate["id"] == "gated"


def test_failed_or_cancelled_url_can_be_submitted_again(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    first, duplicate = database.create_job_if_available(
        "first", "https://v.douyin.com/retry", str(tmp_path / "first")
    )
    assert first is not None and duplicate is None
    database.update_job("first", status="failed")

    second, duplicate = database.create_job_if_available(
        "second", "https://v.douyin.com/retry", str(tmp_path / "second")
    )
    assert second is not None and duplicate is None


def test_only_one_worker_can_claim_a_queued_job(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    seed_job(database, "job", "https://v.douyin.com/job", str(tmp_path / "job"))
    barrier = Barrier(2)

    def claim(_index: int):
        barrier.wait()
        return database.claim_queued_job("job")

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, range(2)))

    assert sum(claim is not None for claim in claims) == 1
    assert database.get_job("job")["status"] == "downloading"


def test_video_id_is_claimed_by_first_successful_registrar_not_creation_order(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    seed_job(database, "older", "https://v.douyin.com/older", str(tmp_path / "older"))
    seed_job(database, "newer", "https://v.douyin.com/newer", str(tmp_path / "newer"))
    database.claim_queued_job("older")
    database.claim_queued_job("newer")
    metadata = VideoMetadata(
        source_url="https://v.douyin.com/newer",
        canonical_url="https://www.douyin.com/video/123",
        video_id="123",
    )

    _newer, newer_duplicate = database.register_video_metadata("newer", metadata)
    _older, older_duplicate = database.register_video_metadata("older", metadata)

    assert newer_duplicate is None
    assert older_duplicate is not None
    assert older_duplicate["id"] == "newer"
    assert database.get_job("newer")["video_id"] == "123"
    assert database.get_job("older")["video_id"] == "123"
    assert database.get_job("older")["canonical_url"] == "https://www.douyin.com/video/123"
    assert database.get_job("older")["status"] == "cancelled"


def test_url_dedup_releases_when_succeeded_record_note_missing(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    seed_job(database, "winner", "https://v.douyin.com/same", "")
    database.update_job(
        "winner",
        status="succeeded",
        canonical_url="https://www.douyin.com/video/123",
    )

    created, duplicate = database.create_job_if_available(
        "again", "https://v.douyin.com/same", str(tmp_path / "again")
    )

    assert created is not None
    assert duplicate is None


def test_url_dedup_keeps_succeeded_record_when_note_found(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    seed_job(database, "winner", "https://v.douyin.com/same", "")
    note = tmp_path / "note.md"
    note.write_text("# note\n", encoding="utf-8")
    database.update_job(
        "winner",
        status="succeeded",
        canonical_url="https://www.douyin.com/video/123",
        final_path=str(note),
    )

    created, duplicate = database.create_job_if_available(
        "again", "https://v.douyin.com/same", str(tmp_path / "again")
    )

    assert created is None
    assert duplicate is not None and duplicate["id"] == "winner"


def test_video_id_dedup_releases_when_succeeded_winner_note_missing(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    seed_job(database, "winner", "https://v.douyin.com/winner", "")
    database.update_job(
        "winner",
        status="succeeded",
        canonical_url="https://www.douyin.com/video/123",
        video_id="123",
    )
    seed_job(database, "newer", "https://v.douyin.com/newer", str(tmp_path / "newer"))
    database.claim_queued_job("newer")

    _newer, duplicate = database.register_video_metadata(
        "newer",
        VideoMetadata(
            source_url="https://v.douyin.com/newer",
            canonical_url="https://www.douyin.com/video/123",
            video_id="123",
        ),
    )

    assert duplicate is None
    assert database.get_job("newer")["status"] == "downloading"


def test_video_id_dedup_keeps_succeeded_winner_when_note_found(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    seed_job(database, "winner", "https://v.douyin.com/winner", "")
    note = tmp_path / "note.md"
    note.write_text("# note\n", encoding="utf-8")
    database.update_job(
        "winner",
        status="succeeded",
        canonical_url="https://www.douyin.com/video/123",
        video_id="123",
        final_path=str(note),
    )
    seed_job(database, "newer", "https://v.douyin.com/newer", str(tmp_path / "newer"))
    database.claim_queued_job("newer")

    _newer, duplicate = database.register_video_metadata(
        "newer",
        VideoMetadata(
            source_url="https://v.douyin.com/newer",
            canonical_url="https://www.douyin.com/video/123",
            video_id="123",
        ),
    )

    assert duplicate is not None and duplicate["id"] == "winner"
    assert database.get_job("newer")["status"] == "cancelled"


def test_concurrent_video_registration_has_one_winner(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    for job_id in ("one", "two"):
        seed_job(database, job_id, f"https://v.douyin.com/{job_id}", str(tmp_path / job_id))
        database.claim_queued_job(job_id)
    barrier = Barrier(2)

    def register(job_id: str):
        barrier.wait()
        return database.register_video_metadata(
            job_id,
            VideoMetadata(
                source_url=f"https://v.douyin.com/{job_id}",
                canonical_url="https://www.douyin.com/video/456",
                video_id="456",
            ),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(register, ("one", "two")))

    assert sum(duplicate is None for _job, duplicate in results) == 1
    jobs = [database.get_job(job_id) for job_id in ("one", "two")]
    assert sum(job["status"] == "downloading" for job in jobs) == 1
    assert sum(job["status"] == "cancelled" for job in jobs) == 1
    assert all(job["video_id"] == "456" for job in jobs)


def test_conditional_transitions_do_not_overwrite_terminal_state(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    seed_job(database, "job", "https://v.douyin.com/job", str(tmp_path / "job"))
    assert database.claim_queued_job("job") is not None
    assert database.update_job_if_status(
        "job", ("queued",), status="cancelled", stage="已取消"
    ) is None
    database.update_job("job", status="succeeded", stage="已完成")

    assert database.fail_active_job("job", "迟到异常") is None
    assert database.get_job("job")["status"] == "succeeded"


def make_succeeded_job(database: Database, job_id: str, source_url: str) -> None:
    note = database.path.parent / f"{job_id}.md"
    note.write_text(f"# {job_id}\n", encoding="utf-8")
    seed_job(database, job_id, source_url, "")
    database.update_job(
        job_id,
        status="succeeded",
        completed_at="2026-08-09T10:00:00+00:00",
        final_path=str(note),
    )


def test_mark_job_deleted_hides_record_from_history_but_keeps_dedup(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    make_succeeded_job(database, "kept", "https://v.douyin.com/kept")
    make_succeeded_job(database, "deleted", "https://v.douyin.com/deleted")

    marked = database.mark_job_deleted("deleted")

    assert marked["deleted_at"]
    history = database.list_jobs(view="history", today_start="2026-08-10T00:00:00+00:00")
    assert [job["id"] for job in history] == ["kept"]
    created, duplicate = database.create_job_if_available(
        "again", "https://v.douyin.com/deleted", ""
    )
    assert created is None
    assert duplicate is not None and duplicate["id"] == "deleted"


def test_mark_job_deleted_hides_today_record_from_current_but_keeps_dedup(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    note = database.path.parent / "today.md"
    note.write_text("# today\n", encoding="utf-8")
    seed_job(database, "today", "https://v.douyin.com/today", "")
    database.update_job(
        "today",
        status="succeeded",
        completed_at="2026-08-10T12:00:00+00:00",
        final_path=str(note),
    )
    today_start = "2026-08-10T00:00:00+00:00"
    assert [
        job["id"]
        for job in database.list_jobs(view="current", today_start=today_start)
    ] == ["today"]

    marked = database.mark_job_deleted("today")

    assert marked["deleted_at"]
    assert database.list_jobs(view="current", today_start=today_start) == []
    assert database.list_jobs(view="history", today_start=today_start) == []
    created, duplicate = database.create_job_if_available(
        "again", "https://v.douyin.com/today", ""
    )
    assert created is None
    assert duplicate is not None and duplicate["id"] == "today"


def test_mark_job_deleted_rejects_non_succeeded_and_missing_jobs(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    seed_job(database, "queued-job", "https://v.douyin.com/queued", "")
    seed_job(database, "cancelled-job", "https://v.douyin.com/cancelled", "")
    database.update_job("cancelled-job", status="cancelled")

    with pytest.raises(ValueError):
        database.mark_job_deleted("queued-job")
    with pytest.raises(ValueError, match="只能删除已成功录入的历史记录"):
        database.mark_job_deleted("cancelled-job")
    with pytest.raises(KeyError):
        database.mark_job_deleted("missing")
    assert database.get_job("cancelled-job")["deleted_at"] == ""


def test_finish_cancelled_job_delete_requires_cleanup_claim_then_hides(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    source = "https://v.douyin.com/cancelled-hide"
    seed_job(database, "cancelled-job", source, str(tmp_path / "cancelled-job"))
    database.update_job("cancelled-job", status="cancelled")

    assert database.finish_cancelled_job_delete("cancelled-job", details={}) is None
    assert database.get_job("cancelled-job")["deleted_at"] == ""
    assert [
        job["id"] for job in database.list_jobs(view="current")
    ] == ["cancelled-job"]

    claimed = database.claim_job_cleanup("cancelled-job")
    assert claimed is not None
    hidden = database.finish_cancelled_job_delete(
        "cancelled-job", details={"temp_cleaned": True}
    )

    assert hidden is not None
    assert hidden["deleted_at"]
    assert hidden["cleanup_pending"] == 0
    assert hidden["details"]["temp_cleaned"] is True
    assert database.list_jobs(view="current") == []
    assert database.list_jobs(view="history") == []
    created, duplicate = database.create_job_if_available(
        "again", source, str(tmp_path / "again")
    )
    assert created is not None
    assert duplicate is None


def test_finish_cancelled_job_delete_does_not_hide_succeeded_jobs(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    make_succeeded_job(database, "done", "https://v.douyin.com/done")
    database.update_job("done", cleanup_pending=2)

    assert database.finish_cancelled_job_delete("done", details={}) is None
    assert database.get_job("done")["deleted_at"] == ""
    assert database.get_job("done")["status"] == "succeeded"


def test_mark_job_deleted_is_idempotent(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    make_succeeded_job(database, "job-1", "https://v.douyin.com/idem")

    first = database.mark_job_deleted("job-1")
    second = database.mark_job_deleted("job-1")

    assert second["deleted_at"] == first["deleted_at"]
