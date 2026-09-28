from __future__ import annotations

import asyncio
import os
import shutil
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.database import Database
from app.models import VideoMetadata
from app.pipeline import JobManager
from app.service_instance_lock import ServiceInstanceLock
from tests.fakes import cleanup_raises_busy, seed_job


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


@pytest.mark.asyncio
async def test_cleanup_claim_blocks_retry_across_managers_until_delete_finishes(
    tmp_path: Path, monkeypatch
) -> None:
    database, job_id, work_dir = make_terminal_job(tmp_path)
    cleaner = JobManager(database, jobs_root=tmp_path / "jobs")
    retrier = JobManager(Database(database.path), jobs_root=tmp_path / "jobs")
    cleanup_started = threading.Event()
    allow_cleanup = threading.Event()

    def controlled_cleanup(path: Path) -> None:
        cleanup_started.set()
        assert allow_cleanup.wait(timeout=2)
        shutil.rmtree(path)

    monkeypatch.setattr(cleaner.cleanup, "remove_work_dir", controlled_cleanup)
    cleanup_task = asyncio.create_task(cleaner.cleanup.cleanup_failed(job_id))
    assert await asyncio.to_thread(cleanup_started.wait, 1)
    assert database.get_job(job_id)["cleanup_pending"] == 2

    with pytest.raises(ValueError, match="正在清理"):
        await retrier.retry(job_id)

    allow_cleanup.set()
    cleaned = await asyncio.wait_for(cleanup_task, timeout=2)
    assert cleaned["status"] == "failed"
    assert cleaned["cleanup_pending"] == 0
    assert cleaned["details"]["temp_cleaned"] is True
    assert not work_dir.exists()
    assert retrier.queue.empty()


@pytest.mark.asyncio
async def test_retry_claim_prevents_late_cleanup_from_deleting_checkpoints(
    tmp_path: Path,
) -> None:
    database, job_id, work_dir = make_terminal_job(tmp_path)
    retrier = JobManager(database, jobs_root=tmp_path / "jobs")
    cleaner = JobManager(Database(database.path), jobs_root=tmp_path / "jobs")

    retried = await retrier.retry(job_id)
    with pytest.raises(ValueError, match="只能清理"):
        await cleaner.cleanup.cleanup_failed(job_id)

    assert retried["status"] == "queued"
    assert retried["cleanup_pending"] == 0
    assert (work_dir / "checkpoint.json").is_file()


@pytest.mark.asyncio
async def test_retry_claims_before_mkdir_so_stale_cleanup_cannot_leave_empty_directory(
    tmp_path: Path, monkeypatch
) -> None:
    database, job_id, work_dir = make_terminal_job(tmp_path)
    retrier = JobManager(database, jobs_root=tmp_path / "jobs")
    cleaner = JobManager(Database(database.path), jobs_root=tmp_path / "jobs")
    mkdir_reached = threading.Event()
    directory_deleted = threading.Event()
    cleanup_done = threading.Event()
    allow_cleanup_finish = threading.Event()
    cleanup_errors: list[Exception] = []
    original_mkdir = Path.mkdir

    def controlled_cleanup(path: Path) -> None:
        shutil.rmtree(path)
        directory_deleted.set()
        assert allow_cleanup_finish.wait(timeout=2)

    def observed_mkdir(path: Path, *args, **kwargs) -> None:
        if path == work_dir and kwargs.get("exist_ok") is True:
            mkdir_reached.set()
            deadline = time.monotonic() + 2
            while (
                not directory_deleted.is_set()
                and not cleanup_done.is_set()
                and time.monotonic() < deadline
            ):
                time.sleep(0.001)
        original_mkdir(path, *args, **kwargs)

    def run_cleanup() -> None:
        assert mkdir_reached.wait(timeout=2)
        try:
            asyncio.run(cleaner.cleanup.cleanup_failed(job_id))
        except Exception as exc:
            cleanup_errors.append(exc)
        finally:
            cleanup_done.set()

    monkeypatch.setattr(cleaner.cleanup, "remove_work_dir", controlled_cleanup)
    monkeypatch.setattr(Path, "mkdir", observed_mkdir)
    cleanup_thread = threading.Thread(target=run_cleanup)
    cleanup_thread.start()

    retried = None
    retry_error = None
    try:
        retried = await retrier.retry(job_id)
    except Exception as exc:
        retry_error = exc
    finally:
        allow_cleanup_finish.set()
        await asyncio.to_thread(cleanup_thread.join, 2)

    assert retry_error is None
    assert retried is not None and retried["status"] == "queued"
    assert (work_dir / "checkpoint.json").is_file()
    assert cleanup_errors and "重试" in str(cleanup_errors[0])


@pytest.mark.asyncio
async def test_retry_directory_failure_rolls_back_preparation_claim(
    tmp_path: Path, monkeypatch
) -> None:
    database, job_id, work_dir = make_terminal_job(tmp_path)
    shutil.rmtree(work_dir)
    database.update_job(
        job_id,
        cleanup_pending=1,
        cleanup_error="旧清理提示",
    )
    manager = JobManager(database, jobs_root=tmp_path / "jobs")
    original_mkdir = Path.mkdir

    def fail_target_mkdir(path: Path, *args, **kwargs) -> None:
        if path == work_dir:
            raise OSError("目录不可写")
        original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fail_target_mkdir)

    with pytest.raises(ValueError, match="目录不可写"):
        await manager.retry(job_id)

    rolled_back = database.get_job(job_id)
    assert rolled_back["status"] == "failed"
    assert rolled_back["cleanup_pending"] == 1
    assert rolled_back["cleanup_error"] == "旧清理提示"
    assert not work_dir.exists()
    assert manager.queue.empty()


@pytest.mark.asyncio
async def test_cleanup_failure_releases_claim_without_changing_terminal_status(
    tmp_path: Path, monkeypatch
) -> None:
    database, job_id, work_dir = make_terminal_job(tmp_path, status="needs_action")
    manager = JobManager(database, jobs_root=tmp_path / "jobs")

    monkeypatch.setattr(manager.cleanup, "remove_work_dir", cleanup_raises_busy)
    with pytest.raises(ValueError, match="目录正被占用"):
        await manager.cleanup.cleanup_failed(job_id)

    job = database.get_job(job_id)
    assert job["status"] == "needs_action"
    assert job["cleanup_pending"] == 1
    assert job["cleanup_error"] == "目录正被占用"
    assert work_dir.exists()


@pytest.mark.asyncio
async def test_stop_waits_for_independent_manual_cleanup_before_releasing_lock(
    tmp_path: Path, monkeypatch
) -> None:
    database, job_id, work_dir = make_terminal_job(tmp_path)
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "待归类").mkdir()
    manager = JobManager(
        database,
        jobs_root=tmp_path / "jobs",
        vault_path=vault,
    )
    cleanup_started = threading.Event()
    allow_cleanup = threading.Event()

    def blocked_cleanup(path: Path) -> None:
        cleanup_started.set()
        assert allow_cleanup.wait(timeout=3)
        shutil.rmtree(path)

    monkeypatch.setattr(manager.cleanup, "remove_work_dir", blocked_cleanup)
    await manager.start()
    cleanup_task = asyncio.create_task(manager.cleanup.cleanup_failed(job_id))
    assert await asyncio.to_thread(cleanup_started.wait, 1)

    stop_task = asyncio.create_task(manager.stop())
    await asyncio.sleep(0)
    stop_task.cancel()
    await asyncio.sleep(0)
    stop_task.cancel()
    await asyncio.sleep(0)
    assert not stop_task.done()
    competitor = ServiceInstanceLock(tmp_path / "service.lock")
    with pytest.raises(RuntimeError, match="另一个 Tidemark 服务实例"):
        competitor.acquire()

    allow_cleanup.set()
    await asyncio.wait_for(cleanup_task, timeout=2)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(stop_task, timeout=2)
    assert manager.workers == []
    assert not work_dir.exists()
    assert database.get_job(job_id)["cleanup_pending"] == 0

    competitor.acquire()
    competitor.release()


def test_initialize_only_recovers_interrupted_work_when_service_owns_recovery(
    tmp_path: Path,
) -> None:
    database, job_id, _ = make_terminal_job(tmp_path)
    database.update_job(
        job_id,
        status="downloading",
        stage="下载中",
        cleanup_pending=2,
        cleanup_error="",
    )

    database.initialize()
    untouched = database.get_job(job_id)
    assert untouched["status"] == "downloading"
    assert untouched["cleanup_pending"] == 2

    database.initialize(recover_interrupted_jobs=True)
    recovered = database.get_job(job_id)
    assert recovered["status"] == "queued"
    assert recovered["stage"] == "等待恢复"
    assert recovered["cleanup_pending"] == 1
    assert "中断" in recovered["cleanup_error"]


def test_initialize_recovers_interrupted_retry_preparation(tmp_path: Path) -> None:
    database, job_id, _ = make_terminal_job(tmp_path)
    database.update_job(job_id, cleanup_pending=3, cleanup_error="")

    database.initialize()
    assert database.get_job(job_id)["cleanup_pending"] == 3

    database.initialize(recover_interrupted_jobs=True)
    recovered = database.get_job(job_id)
    assert recovered["status"] == "failed"
    assert recovered["cleanup_pending"] == 1
    assert "重试准备" in recovered["cleanup_error"]


def test_service_instance_lock_is_exclusive_and_reusable(tmp_path: Path) -> None:
    lock_path = tmp_path / "service.lock"
    first = ServiceInstanceLock(lock_path)
    second = ServiceInstanceLock(lock_path)

    first.acquire()
    try:
        with pytest.raises(RuntimeError, match="另一个 Tidemark 服务实例"):
            second.acquire()
    finally:
        first.release()

    second.acquire()
    second.release()


def test_service_instance_lock_rejects_hard_links_without_touching_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "unrelated.txt"
    target.write_text("keep-me", encoding="utf-8")
    lock_path = tmp_path / "service.lock"
    os.link(target, lock_path)

    with pytest.raises(RuntimeError, match="独立的普通文件"):
        ServiceInstanceLock(lock_path).acquire()

    assert target.read_text(encoding="utf-8") == "keep-me"


def test_service_instance_lock_tightens_existing_file_permissions(tmp_path: Path) -> None:
    lock_path = tmp_path / "service.lock"
    lock_path.write_text("old", encoding="utf-8")
    lock_path.chmod(0o666)

    lock = ServiceInstanceLock(lock_path)
    lock.acquire()
    try:
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
    finally:
        lock.release()


def test_custom_database_initialize_does_not_create_global_jobs_dir(
    tmp_path: Path, monkeypatch
) -> None:
    import app.database as database_module

    global_jobs_dir = tmp_path / "must-not-exist" / "jobs"
    monkeypatch.setattr(
        database_module,
        "settings",
        SimpleNamespace(
            jobs_dir=global_jobs_dir,
            category_manifest_path=tmp_path / "missing" / "workspace.json",
            vault_path=tmp_path / "missing" / "vault",
        ),
    )

    Database(tmp_path / "custom" / "jobs.sqlite3").initialize()

    assert not global_jobs_dir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_stop", [False, True])
async def test_stop_keeps_instance_lock_until_downloader_thread_finishes(
    tmp_path: Path, monkeypatch, cancel_stop: bool
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "待归类").mkdir()
    database = Database(tmp_path / "jobs.sqlite3")
    manager = JobManager(
        database,
        jobs_root=tmp_path / "jobs",
        vault_path=vault,
    )
    download_started = threading.Event()
    allow_download = threading.Event()

    def blocked_download(url: str, work_dir: Path, _method: str, _fallback_enabled: bool):
        download_started.set()
        assert allow_download.wait(timeout=3)
        audio_path = work_dir / "audio.mp3"
        audio_path.parent.mkdir(parents=True, exist_ok=True)
        audio_path.write_bytes(b"audio")
        return VideoMetadata(source_url=url, canonical_url=url, video_id="video"), audio_path

    monkeypatch.setattr(manager.downloader, "_download_sync", blocked_download)

    async def process(_job_id: str) -> None:
        await manager.downloader.download("https://v.douyin.com/test", tmp_path / "download")

    monkeypatch.setattr(manager, "_process", process)
    await manager.start()
    await manager.queue.put("job-1")
    assert await asyncio.to_thread(download_started.wait, 1)

    stop_task = asyncio.create_task(manager.stop())
    await asyncio.sleep(0)
    if cancel_stop:
        stop_task.cancel()
        await asyncio.sleep(0)
        stop_task.cancel()
        await asyncio.sleep(0)
    assert not stop_task.done()
    competitor = ServiceInstanceLock(tmp_path / "service.lock")
    with pytest.raises(RuntimeError, match="另一个 Tidemark 服务实例"):
        competitor.acquire()

    allow_download.set()
    if cancel_stop:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stop_task, timeout=2)
    else:
        await asyncio.wait_for(stop_task, timeout=2)
    assert manager.workers == []

    competitor.acquire()
    competitor.release()


def test_service_instance_lock_rejects_symlink_without_overwriting_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "unrelated.txt"
    target.write_text("keep me", encoding="utf-8")
    lock_path = tmp_path / "service.lock"
    lock_path.symlink_to(target)

    with pytest.raises(RuntimeError, match="不得使用符号链接"):
        ServiceInstanceLock(lock_path).acquire()

    assert target.read_text(encoding="utf-8") == "keep me"


@pytest.mark.asyncio
async def test_manager_holds_instance_lock_before_database_recovery_and_releases_on_stop(
    tmp_path: Path, monkeypatch
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "待归类").mkdir()
    database = Database(tmp_path / "jobs.sqlite3")
    manager = JobManager(
        database,
        jobs_root=tmp_path / "jobs",
        vault_path=vault,
    )
    competitor = ServiceInstanceLock(tmp_path / "service.lock")
    original_initialize = database.initialize

    def initialize(*, recover_interrupted_jobs: bool = False) -> None:
        assert recover_interrupted_jobs is True
        with pytest.raises(RuntimeError, match="另一个 Tidemark 服务实例"):
            competitor.acquire()
        original_initialize(recover_interrupted_jobs=recover_interrupted_jobs)

    monkeypatch.setattr(database, "initialize", initialize)
    await manager.start()
    await manager.stop()

    competitor.acquire()
    competitor.release()


@pytest.mark.asyncio
async def test_second_manager_cannot_requeue_first_manager_active_job(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "待归类").mkdir()
    database = Database(tmp_path / "jobs.sqlite3")
    first = JobManager(
        database,
        jobs_root=tmp_path / "jobs",
        vault_path=vault,
    )
    second = JobManager(
        Database(database.path),
        jobs_root=tmp_path / "jobs",
        vault_path=vault,
    )

    await first.start()
    try:
        work_dir = tmp_path / "jobs" / "active"
        work_dir.mkdir(parents=True)
        seed_job(database, "active", "https://v.douyin.com/active", str(work_dir))
        database.update_job("active", status="downloading", stage="下载中")

        with pytest.raises(RuntimeError, match="另一个 Tidemark 服务实例"):
            await second.start()

        active = database.get_job("active")
        assert active["status"] == "downloading"
        assert active["stage"] == "下载中"
        assert second.workers == []
    finally:
        await first.stop()


@pytest.mark.asyncio
async def test_failed_manager_start_releases_instance_lock(tmp_path: Path, monkeypatch) -> None:
    database = Database(tmp_path / "jobs.sqlite3")
    manager = JobManager(database, jobs_root=tmp_path / "jobs")
    competitor = ServiceInstanceLock(tmp_path / "service.lock")

    def fail_initialize(*, recover_interrupted_jobs: bool = False) -> None:
        raise RuntimeError("schema failed")

    monkeypatch.setattr(database, "initialize", fail_initialize)
    with pytest.raises(RuntimeError, match="schema failed"):
        await manager.start()

    competitor.acquire()
    competitor.release()


@pytest.mark.asyncio
async def test_failed_delete_claim_blocks_retry_cleanup_and_other_delete(tmp_path, monkeypatch):
    database, job_id, work_dir = make_terminal_job(tmp_path)
    deleter = JobManager(database, jobs_root=tmp_path / "jobs")
    other = JobManager(Database(database.path), jobs_root=tmp_path / "jobs")
    started = threading.Event()
    release = threading.Event()
    def cleanup(path):
        started.set()
        assert release.wait(timeout=3)
        shutil.rmtree(path)
    monkeypatch.setattr(deleter.cleanup, "remove_work_dir", cleanup)
    task = asyncio.create_task(deleter.cleanup.delete(job_id))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        for action in [other.retry, other.cleanup.cleanup_failed, other.cleanup.delete]:
            with pytest.raises(ValueError, match="正在清理"):
                await action(job_id)
        assert database.get_job(job_id)["deleted_at"] == ""
    finally:
        release.set()
        result = await asyncio.wait_for(task, timeout=2)
    assert result["deleted_at"]
    assert not work_dir.exists()


@pytest.mark.asyncio
async def test_failed_delete_keeps_record_on_cleanup_failure_and_rejects_unsafe_path(tmp_path, monkeypatch):
    database, job_id, work_dir = make_terminal_job(tmp_path)
    manager = JobManager(database, jobs_root=tmp_path / "jobs")
    def fail_cleanup(path):
        raise OSError("busy directory")
    monkeypatch.setattr(manager.cleanup, "remove_work_dir", fail_cleanup)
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
    assert database.get_job(job_id)["deleted_at"] == ""


def test_failed_delete_requires_claim_and_does_not_hide_changed_status(tmp_path):
    database, job_id, _ = make_terminal_job(tmp_path)
    assert database.finish_cancelled_job_delete(job_id, details={}) is None
    assert database.claim_job_cleanup(job_id) is not None
    database.update_job(job_id, status="needs_action")
    assert database.finish_cancelled_job_delete(job_id, details={}) is None
    assert database.get_job(job_id)["deleted_at"] == ""


@pytest.mark.asyncio
async def test_failed_delete_can_resume_after_interrupted_claim_recovery(tmp_path):
    database, job_id, work_dir = make_terminal_job(tmp_path)
    assert database.claim_job_cleanup(job_id) is not None
    database.initialize(recover_interrupted_jobs=True)
    assert database.get_job(job_id)["cleanup_pending"] == 1
    manager = JobManager(database, jobs_root=tmp_path / "jobs")
    assert (await manager.cleanup.delete(job_id))["deleted_at"]
    assert not work_dir.exists()
