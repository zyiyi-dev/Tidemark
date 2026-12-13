"""Start the actual service twice over a previously interrupted file cleanup."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import main
from app.checkpoints import JobCheckpointStore
from app.messages import msg
from app.models import Analysis, OrganizedNote, Usage
from app.pipeline import JobManager
from tests.fakes import cleanup_raises_busy, make_database, seed_job


def _manager(tmp_path: Path) -> JobManager:
    vault = tmp_path / "vault"
    (vault / "待归类").mkdir(parents=True, exist_ok=True)
    return JobManager(make_database(tmp_path), jobs_root=tmp_path / "jobs", vault_path=vault)


def _seed(manager: JobManager, job_id: str = "a") -> Path:
    work = manager.jobs_root / job_id
    work.mkdir(parents=True)
    seed_job(manager.db, job_id, f"https://example.test/{job_id}", str(work))
    return work


async def _restart(tmp_path, monkeypatch) -> JobManager:
    manager = _manager(tmp_path)
    monkeypatch.setattr(main, "manager", manager)
    async with main.app.router.lifespan_context(main.app):
        assert manager.workers
    return manager


@pytest.mark.parametrize("warnings", [[], ["保留此警告"]])
@pytest.mark.parametrize("already_removed", [False, True])
async def test_commit_cleanup_reattaches_to_note_without_rewriting_it(
    tmp_path: Path, monkeypatch, warnings: list[str], already_removed: bool
) -> None:
    manager = _manager(tmp_path)
    work = _seed(manager)
    store = JobCheckpointStore(manager.jobs_root, work)
    store.save_organized(
        OrganizedNote("可靠的笔记", "待归类", "# 可靠的笔记\n\n正文。\n", unresolved=warnings),
        Usage(), Analysis("可靠的笔记", "待归类", "知识讲解"),
    )
    manager.db.update_job("a", status="awaiting_confirmation")
    monkeypatch.setattr(manager.cleanup, "remove_work_dir", cleanup_raises_busy)
    result = await manager.commit("a")
    assert result["status"] == "succeeded" and result["cleanup_pending"] == 1
    assert result["stage"] == msg("stage.succeeded_cleanup_pending").to_dict()
    path = Path(result["final_path"])
    identity = path.stat().st_ino, path.read_bytes()
    if already_removed:
        # The directory disappeared before the successful cleanup could be recorded.
        _manager(tmp_path).cleanup.remove_work_dir(work)

    for _ in range(2):
        restarted = await _restart(tmp_path, monkeypatch)
        row = restarted.db.get_job("a")
        assert (row["status"], row["cleanup_pending"], row["cleanup_error"]) == ("succeeded", 0, None)
        assert row["details"] == {**result["details"], "temp_cleaned": True}
        assert row["stage"] == msg("stage.succeeded_with_warnings" if warnings else "stage.succeeded").to_dict()
        assert not work.exists()
        assert (path.stat().st_ino, path.read_bytes()) == identity


async def test_recover_only_stale_duplicates_and_reject_unsafe_paths(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path)
    yesterday = datetime.now(timezone.utc) - timedelta(days=2)
    for job_id in ("stale", "today", "other", "unsafe"):
        work = _seed(manager, job_id)
        details = {"duplicate_of": "winner"} if job_id != "other" else {}
        manager.db.update_job(
            job_id, status="cancelled", stage=msg("stage.duplicate_skipped"),
            details_json=details, cleanup_pending=2,
        )
        if job_id != "today":
            with manager.db._connect() as conn:
                conn.execute("UPDATE jobs SET created_at=? WHERE id=?", (yesterday.isoformat(), job_id))
        if job_id == "unsafe":
            work.rmdir()
            work.symlink_to(manager.jobs_root / "other", target_is_directory=True)
    for _ in range(2):
        restarted = await _restart(tmp_path, monkeypatch)
        stale = restarted.db.get_job("stale")
        assert not (manager.jobs_root / "stale").exists()
        assert (stale["cleanup_pending"], stale["cleanup_error"]) == (0, None)
        assert stale["stage"] == msg("stage.duplicate_skipped").to_dict()
        assert stale["details"] == {"duplicate_of": "winner", "temp_cleaned": True}
        for job_id in ("today", "other", "unsafe"):
            assert (manager.jobs_root / job_id).is_dir()
            assert restarted.db.get_job(job_id)["cleanup_pending"] == 1
        assert restarted.db.get_job("unsafe")["cleanup_error"]["code"] == "checkpoint.work_dir_symlink"


async def test_stale_recovery_scan_cannot_steal_another_cleanup_claim(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    work = _seed(manager)
    manager.db.update_job("a", status="cancelled", cleanup_pending=1)
    scanned = manager.db.get_job("a")
    assert manager.db.claim_job_cleanup("a") is not None
    await manager.cleanup._cleanup_one_residual(scanned)
    assert work.is_dir()
    assert manager.db.get_job("a")["cleanup_pending"] == 2
