from __future__ import annotations

import asyncio
import os
import shutil
import stat
import threading
from pathlib import Path

import pytest

from app.database import Database
from app.models import VideoMetadata
from app.pipeline import JobManager
from app.service_instance_lock import ServiceInstanceLock
from tests.fakes import cleanup_raises_busy, seed_job

LOCK_HELD = "另一个 Tidemark 服务实例"


def make_terminal_job(tmp_path: Path, status: str = "failed") -> tuple[Database, str, Path]:
    jobs_root = tmp_path / "jobs"
    work_dir = jobs_root / "job-1"
    work_dir.mkdir(parents=True)
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    seed_job(database, "job-1", "https://v.douyin.com/job", str(work_dir))
    database.update_job("job-1", status=status, stage="处理失败")
    (work_dir / "checkpoint.json").write_text("{}", encoding="utf-8")
    return database, "job-1", work_dir


def make_started_manager(tmp_path: Path, database: Database | None = None) -> JobManager:
    vault = tmp_path / "vault"
    (vault / "待归类").mkdir(parents=True, exist_ok=True)
    return JobManager(database or Database(tmp_path / "jobs.sqlite3"), jobs_root=tmp_path / "jobs", vault_path=vault)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["cleanup", "delete"])
async def test_running_cleanup_blocks_retry_cleanup_and_delete(tmp_path: Path, monkeypatch, operation: str) -> None:
    database, job_id, work_dir = make_terminal_job(tmp_path)
    manager = JobManager(database, jobs_root=tmp_path / "jobs")
    started, release = threading.Event(), threading.Event()

    def blocked_cleanup(path: Path) -> None:
        started.set()
        assert release.wait(timeout=3)
        shutil.rmtree(path)

    monkeypatch.setattr(manager.cleanup, "remove_work_dir", blocked_cleanup)
    action = manager.cleanup.cleanup_failed if operation == "cleanup" else manager.cleanup.delete
    task = asyncio.create_task(action(job_id))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        assert database.get_job(job_id)["cleanup_pending"] == 2
        with pytest.raises(ValueError, match="正在清理"):
            await manager.retry(job_id)
    finally:
        release.set()
        result = await asyncio.wait_for(task, timeout=2)
    assert not work_dir.exists()
    assert manager.queue.empty()
    assert result["cleanup_pending"] == 0
    assert bool(result["deleted_at"]) is (operation == "delete")


@pytest.mark.asyncio
async def test_retry_keeps_checkpoints_and_rejects_later_cleanup(tmp_path: Path) -> None:
    database, job_id, work_dir = make_terminal_job(tmp_path)
    manager = JobManager(database, jobs_root=tmp_path / "jobs")

    retried = await manager.retry(job_id)
    with pytest.raises(ValueError, match="只能清理"):
        await manager.cleanup.cleanup_failed(job_id)

    assert retried["status"] == "queued"
    assert (work_dir / "checkpoint.json").is_file()


@pytest.mark.asyncio
async def test_retry_directory_failure_leaves_job_untouched(tmp_path: Path, monkeypatch) -> None:
    database, job_id, work_dir = make_terminal_job(tmp_path)
    shutil.rmtree(work_dir)
    database.update_job(job_id, cleanup_pending=1, cleanup_error="旧清理提示")
    manager = JobManager(database, jobs_root=tmp_path / "jobs")
    original_mkdir = Path.mkdir

    def fail_target_mkdir(path: Path, *args, **kwargs) -> None:
        if path == work_dir:
            raise OSError("目录不可写")
        original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fail_target_mkdir)
    with pytest.raises(ValueError, match="目录不可写"):
        await manager.retry(job_id)

    job = database.get_job(job_id)
    assert (job["status"], job["cleanup_pending"], job["cleanup_error"]) == ("failed", 1, "旧清理提示")
    assert manager.queue.empty()


@pytest.mark.asyncio
async def test_cleanup_failure_keeps_status_and_records_error(tmp_path: Path, monkeypatch) -> None:
    database, job_id, work_dir = make_terminal_job(tmp_path, status="needs_action")
    manager = JobManager(database, jobs_root=tmp_path / "jobs")
    monkeypatch.setattr(manager.cleanup, "remove_work_dir", cleanup_raises_busy)

    with pytest.raises(ValueError, match="目录正被占用"):
        await manager.cleanup.cleanup_failed(job_id)

    job = database.get_job(job_id)
    assert (job["status"], job["cleanup_pending"], job["cleanup_error"]) == ("needs_action", 1, "目录正被占用")
    assert work_dir.exists()


@pytest.mark.asyncio
async def test_failed_delete_keeps_record_on_cleanup_failure_and_rejects_unsafe_path(tmp_path, monkeypatch):
    database, job_id, work_dir = make_terminal_job(tmp_path)
    manager = JobManager(database, jobs_root=tmp_path / "jobs")
    monkeypatch.setattr(manager.cleanup, "remove_work_dir", cleanup_raises_busy)
    with pytest.raises(ValueError, match="临时文件清理失败"):
        await manager.cleanup.delete(job_id)
    assert database.get_job(job_id)["deleted_at"] == ""
    assert database.get_job(job_id)["cleanup_pending"] == 1

    outside = tmp_path / "note.md"
    outside.write_bytes(b"keep")
    seed_job(database, "unsafe", "https://v.douyin.com/unsafe", str(outside))
    database.update_job("unsafe", status="failed")
    with pytest.raises(ValueError):
        await manager.cleanup.delete("unsafe")
    assert outside.read_bytes() == b"keep"
    assert work_dir.exists()


def test_initialize_recovers_interrupted_work_only_when_asked(tmp_path: Path) -> None:
    database, job_id, _ = make_terminal_job(tmp_path)
    database.update_job(job_id, status="downloading", stage="下载中", cleanup_pending=2)

    database.initialize()
    assert database.get_job(job_id)["status"] == "downloading"

    database.initialize(recover_interrupted_jobs=True)
    recovered = database.get_job(job_id)
    assert (recovered["status"], recovered["stage"], recovered["cleanup_pending"]) == ("queued", "等待恢复", 1)
    assert "中断" in recovered["cleanup_error"]


def test_service_instance_lock_is_exclusive_and_reusable(tmp_path: Path) -> None:
    lock_path = tmp_path / "service.lock"
    lock_path.write_text("old", encoding="utf-8")
    lock_path.chmod(0o666)
    first, second = ServiceInstanceLock(lock_path), ServiceInstanceLock(lock_path)

    first.acquire()
    try:
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
        with pytest.raises(RuntimeError, match=LOCK_HELD):
            second.acquire()
    finally:
        first.release()
    second.acquire()
    second.release()


@pytest.mark.parametrize(("link", "message"), [("hard", "独立的普通文件"), ("symbolic", "不得使用符号链接")])
def test_service_instance_lock_rejects_links_without_touching_target(tmp_path: Path, link: str, message: str) -> None:
    target = tmp_path / "unrelated.txt"
    target.write_text("keep-me", encoding="utf-8")
    lock_path = tmp_path / "service.lock"
    if link == "hard":
        os.link(target, lock_path)
    else:
        lock_path.symlink_to(target)

    with pytest.raises(RuntimeError, match=message):
        ServiceInstanceLock(lock_path).acquire()
    assert target.read_text(encoding="utf-8") == "keep-me"


@pytest.mark.asyncio
async def test_second_manager_cannot_start_or_requeue_active_jobs(tmp_path: Path) -> None:
    first = make_started_manager(tmp_path)
    second = make_started_manager(tmp_path, Database(first.db.path))
    await first.start()
    try:
        work_dir = tmp_path / "jobs" / "active"
        work_dir.mkdir(parents=True)
        seed_job(first.db, "active", "https://v.douyin.com/active", str(work_dir))
        first.db.update_job("active", status="downloading", stage="下载中")

        with pytest.raises(RuntimeError, match=LOCK_HELD):
            await second.start()
        assert first.db.get_job("active")["status"] == "downloading"
        assert second.workers == []
    finally:
        await first.stop()
    competitor = ServiceInstanceLock(tmp_path / "service.lock")
    competitor.acquire()
    competitor.release()


@pytest.mark.asyncio
async def test_failed_manager_start_releases_instance_lock(tmp_path: Path, monkeypatch) -> None:
    manager = JobManager(Database(tmp_path / "jobs.sqlite3"), jobs_root=tmp_path / "jobs")

    def fail_initialize(*, recover_interrupted_jobs: bool = False) -> None:
        raise RuntimeError("schema failed")

    monkeypatch.setattr(manager.db, "initialize", fail_initialize)
    with pytest.raises(RuntimeError, match="schema failed"):
        await manager.start()
    competitor = ServiceInstanceLock(tmp_path / "service.lock")
    competitor.acquire()
    competitor.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_stop", [False, True])
async def test_stop_keeps_instance_lock_until_worker_thread_finishes(
    tmp_path: Path, monkeypatch, cancel_stop: bool
) -> None:
    manager = make_started_manager(tmp_path)
    started, release = threading.Event(), threading.Event()

    def blocked_download(url: str, work_dir: Path, _method: str, _fallback_enabled: bool):
        started.set()
        assert release.wait(timeout=3)
        audio_path = work_dir / "audio.mp3"
        audio_path.parent.mkdir(parents=True, exist_ok=True)
        audio_path.write_bytes(b"audio")
        return VideoMetadata(url, url, video_id="video"), audio_path

    monkeypatch.setattr(manager.downloader, "_download_sync", blocked_download)

    async def process(_job_id: str) -> None:
        await manager.downloader.download("https://v.douyin.com/test", tmp_path / "download")

    monkeypatch.setattr(manager, "_process", process)
    await manager.start()
    await manager.queue.put("job-1")
    assert await asyncio.to_thread(started.wait, 1)

    stop_task = asyncio.create_task(manager.stop())
    await asyncio.sleep(0)
    if cancel_stop:
        stop_task.cancel()
        await asyncio.sleep(0)
    assert not stop_task.done()
    competitor = ServiceInstanceLock(tmp_path / "service.lock")
    with pytest.raises(RuntimeError, match=LOCK_HELD):
        competitor.acquire()

    release.set()
    if cancel_stop:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stop_task, timeout=2)
    else:
        await asyncio.wait_for(stop_task, timeout=2)
    assert manager.workers == []
    competitor.acquire()
    competitor.release()
