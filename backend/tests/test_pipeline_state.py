from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from app.database import Database
from app.messages import msg
from app.models import VideoMetadata
from tests.fakes import make_database, seed_job


def run_together(count: int, action):
    barrier = Barrier(count)

    def run(index):
        barrier.wait()
        return action(index)

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(run, range(count)))


def seed_succeeded(database: Database, job_id: str, source_url: str, *, note: bool = True, **fields) -> None:
    seed_job(database, job_id, source_url, "")
    path = database.path.parent / f"{job_id}.md"
    if note:
        path.write_text(f"# {job_id}\n", encoding="utf-8")
    fields = {"completed_at": "2026-08-09T10:00:00+00:00", **fields}
    database.update_job(job_id, status="succeeded", final_path=str(path), **fields)


def video(job_id: str, video_id: str = "123") -> VideoMetadata:
    return VideoMetadata(f"https://v.douyin.com/{job_id}", f"https://www.douyin.com/video/{video_id}", video_id=video_id)


def test_duplicate_url_check_and_insert_are_atomic(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    url = "https://v.douyin.com/same"
    candidates = [f"job-{index}" for index in range(4)]

    results = run_together(
        len(candidates),
        lambda index: database.create_job_if_available(
            candidates[index], url, str(tmp_path / "jobs" / candidates[index])
        ),
    )

    # Read all committed rows on a fresh connection, independently of the four replies.
    with database._connect() as conn:
        rows = conn.execute("SELECT id, source_url, status FROM jobs").fetchall()
    assert len(rows) == 1
    winner, stored_url, status = rows[0]
    assert winner in candidates
    assert (stored_url, status) == (url, "queued")
    for candidate, (created, duplicate) in zip(candidates, results, strict=True):
        if candidate == winner:
            assert created is not None and created["id"] == winner
            assert duplicate is None
        else:
            assert created is None
            assert duplicate is not None and duplicate["id"] == winner


@pytest.mark.parametrize(
    ("status", "blocks"),
    [("awaiting_confirmation", True), ("needs_action", True), ("failed", False), ("cancelled", False)],
)
def test_url_dedup_by_status(tmp_path: Path, status: str, blocks: bool) -> None:
    database = make_database(tmp_path)
    database.create_job_if_available("first", "https://v.douyin.com/same", str(tmp_path / "first"))
    database.update_job("first", status=status)

    created, duplicate = database.create_job_if_available("again", "https://v.douyin.com/same", str(tmp_path / "again"))

    assert (created is None) is blocks
    assert (duplicate is not None) is blocks


@pytest.mark.parametrize("note_exists", [True, False])
def test_succeeded_job_blocks_duplicates_only_while_its_note_exists(tmp_path: Path, note_exists: bool) -> None:
    database = make_database(tmp_path)
    seed_succeeded(database, "winner", "https://v.douyin.com/winner", note=note_exists, video_id="123")
    seed_job(database, "newer", "https://v.douyin.com/newer", str(tmp_path / "newer"))
    database.claim_queued_job("newer")

    created, url_duplicate = database.create_job_if_available(
        "again", "https://v.douyin.com/winner", str(tmp_path / "again")
    )
    _newer, video_duplicate = database.register_video_metadata("newer", video("newer"))

    assert (created is None, url_duplicate is not None, video_duplicate is not None) == (note_exists,) * 3
    assert database.get_job("newer")["status"] == ("cancelled" if note_exists else "downloading")


def test_awaiting_confirmation_is_not_recovered_or_failed(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    database.create_job_if_available("draft", "https://v.douyin.com/draft", str(tmp_path / "draft"))
    database.update_job("draft", status="awaiting_confirmation")

    database.initialize(recover_interrupted_jobs=True)

    assert database.queued_job_ids() == []
    assert database.fail_active_job("draft", msg("error.unexpected", detail="should not fail")) is None
    assert database.get_job("draft")["status"] == "awaiting_confirmation"


def test_only_one_worker_can_claim_a_queued_job(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    seed_job(database, "job", "https://v.douyin.com/job", str(tmp_path / "job"))

    claims = run_together(2, lambda _index: database.claim_queued_job("job"))

    assert sum(claim is not None for claim in claims) == 1
    assert database.get_job("job")["status"] == "downloading"


def test_video_id_goes_to_first_registrar_not_creation_order(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    for job_id in ("older", "newer"):
        seed_job(database, job_id, f"https://v.douyin.com/{job_id}", str(tmp_path / job_id))
        database.claim_queued_job(job_id)

    _newer, newer_duplicate = database.register_video_metadata("newer", video("newer"))
    _older, older_duplicate = database.register_video_metadata("older", video("older"))

    assert newer_duplicate is None
    assert older_duplicate["id"] == "newer"
    older = database.get_job("older")
    assert (older["status"], older["video_id"]) == ("cancelled", "123")


def test_concurrent_video_registration_has_one_winner(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    for job_id in ("one", "two"):
        seed_job(database, job_id, f"https://v.douyin.com/{job_id}", str(tmp_path / job_id))
        database.claim_queued_job(job_id)

    results = run_together(2, lambda index: database.register_video_metadata(("one", "two")[index], video("x", "456")))

    assert sum(duplicate is None for _job, duplicate in results) == 1
    statuses = sorted(database.get_job(job_id)["status"] for job_id in ("one", "two"))
    assert statuses == ["cancelled", "downloading"]


def test_conditional_transitions_do_not_overwrite_terminal_state(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    seed_job(database, "job", "https://v.douyin.com/job", str(tmp_path / "job"))
    assert database.claim_queued_job("job") is not None
    assert database.update_job_if_status("job", ("queued",), status="cancelled") is None
    database.update_job("job", status="succeeded", stage=msg("stage.succeeded"))

    assert database.fail_active_job("job", msg("error.unexpected", detail="late failure")) is None
    assert database.get_job("job")["status"] == "succeeded"


@pytest.mark.parametrize("completed_at", ["2026-08-09T10:00:00+00:00", "2026-08-10T12:00:00+00:00"])
def test_mark_job_deleted_hides_record_but_keeps_dedup(tmp_path: Path, completed_at: str) -> None:
    database = make_database(tmp_path)
    seed_succeeded(database, "kept", "https://v.douyin.com/kept")
    seed_succeeded(database, "deleted", "https://v.douyin.com/deleted", completed_at=completed_at)
    today_start = "2026-08-10T00:00:00+00:00"

    first = database.mark_job_deleted("deleted")

    assert database.mark_job_deleted("deleted")["deleted_at"] == first["deleted_at"]
    assert [job["id"] for job in database.list_jobs(view="history", today_start=today_start)] == ["kept"]
    assert "deleted" not in {job["id"] for job in database.list_jobs(view="current", today_start=today_start)}
    created, duplicate = database.create_job_if_available("again", "https://v.douyin.com/deleted", "")
    assert created is None and duplicate["id"] == "deleted"


def test_mark_job_deleted_rejects_non_succeeded_and_missing_jobs(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    seed_job(database, "cancelled-job", "https://v.douyin.com/cancelled", "")
    database.update_job("cancelled-job", status="cancelled")

    with pytest.raises(ValueError, match=r"job\.delete_only_succeeded"):
        database.mark_job_deleted("cancelled-job")
    with pytest.raises(KeyError):
        database.mark_job_deleted("missing")
    assert database.get_job("cancelled-job")["deleted_at"] == ""


def test_finish_cancelled_job_delete_requires_cleanup_claim(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    seed_job(database, "cancelled-job", "https://v.douyin.com/cancelled", str(tmp_path / "cancelled-job"))
    database.update_job("cancelled-job", status="cancelled")
    seed_succeeded(database, "done", "https://v.douyin.com/done", cleanup_pending=2)

    assert database.finish_cancelled_job_delete("cancelled-job", details={}) is None
    assert database.finish_cancelled_job_delete("done", details={}) is None
    assert database.claim_job_cleanup("cancelled-job") is not None
    hidden = database.finish_cancelled_job_delete("cancelled-job", details={"temp_cleaned": True})

    assert hidden["deleted_at"] and hidden["cleanup_pending"] == 0
    assert database.get_job("done")["deleted_at"] == ""
    created, duplicate = database.create_job_if_available("again", "https://v.douyin.com/cancelled", "")
    assert created is not None and duplicate is None
