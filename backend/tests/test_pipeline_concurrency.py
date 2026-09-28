import asyncio
from pathlib import Path

import pytest

from app.config import settings
from app.database import Database
from app.models import Analysis, OrganizedNote, Usage, VideoMetadata
from app.pipeline import JobManager, StageLimiter
from tests.fakes import FakeRuntimeCredentials


@pytest.mark.asyncio
async def test_job_manager_runs_two_tasks_concurrently(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "待归类").mkdir()
    manager = JobManager(
        Database(tmp_path / "jobs.sqlite3"),
        jobs_root=tmp_path / "jobs",
        vault_path=vault,
    )
    active = 0
    maximum = 0
    both_started = asyncio.Event()

    async def fake_process(_job_id: str) -> None:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        if active == 2:
            both_started.set()
        await both_started.wait()
        await asyncio.sleep(0)
        active -= 1

    manager._process = fake_process  # type: ignore[method-assign]
    await manager.start()
    try:
        original_workers = tuple(manager.workers)
        await manager.start()
        assert tuple(manager.workers) == original_workers
        await manager.queue.put("one")
        await manager.queue.put("two")
        await asyncio.wait_for(manager.queue.join(), timeout=2)
    finally:
        await manager.stop()

    assert settings.max_inflight_jobs == 8
    assert len(original_workers) == settings.max_inflight_jobs
    assert maximum == 2


@pytest.mark.asyncio
async def test_worker_survives_unhandled_single_job_error(tmp_path: Path) -> None:
    manager = JobManager(Database(tmp_path / "jobs.sqlite3"), jobs_root=tmp_path / "jobs")
    processed: list[str] = []

    async def fake_process(job_id: str) -> None:
        processed.append(job_id)
        if job_id == "broken":
            raise RuntimeError("outside process guard")

    manager._process = fake_process  # type: ignore[method-assign]
    manager.db.initialize()
    manager.workers = [asyncio.create_task(manager._worker(0))]
    try:
        await manager.queue.put("broken")
        await manager.queue.put("next")
        await asyncio.wait_for(manager.queue.join(), timeout=2)
    finally:
        await manager.stop()

    assert processed == ["broken", "next"]


@pytest.mark.asyncio
async def test_duplicate_queue_entry_does_not_run_same_job_concurrently(tmp_path: Path) -> None:
    manager = JobManager(Database(tmp_path / "jobs.sqlite3"), jobs_root=tmp_path / "jobs")
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fake_process(_job_id: str) -> None:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()

    manager._process = fake_process  # type: ignore[method-assign]
    manager.workers = [
        asyncio.create_task(manager._worker(0)),
        asyncio.create_task(manager._worker(1)),
    ]
    try:
        await manager.queue.put("same")
        await manager.queue.put("same")
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(manager.queue.join(), timeout=1)
    finally:
        await manager.stop()

    assert calls == 1


class _FastOrganizer:
    def __init__(self, _client, **_kwargs) -> None:
        pass

    async def organize(self, _metadata, _transcript, _progress, **_kwargs):
        return (
            OrganizedNote(title="并发笔记", category="待归类", markdown="# 并发笔记\n"),
            Usage(),
            Analysis("并发笔记", "待归类", "知识讲解"),
            [],
        )


class InstantClient:
    def __init__(self, *_args, **_kwargs) -> None:
        pass

    async def transcribe(self, *_args, **_kwargs):
        return "字幕", Usage()


def _prepare_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "待归类").mkdir()
    return vault


@pytest.mark.asyncio
async def test_third_job_downloads_while_two_are_polling_asr(
    tmp_path: Path, monkeypatch
) -> None:
    two_in_asr = asyncio.Event()
    release_asr = asyncio.Event()
    third_download = asyncio.Event()
    state = {"asr": 0, "downloads": 0}

    class HoldingClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def transcribe(self, *_args, **_kwargs):
            state["asr"] += 1
            if state["asr"] >= 2:
                two_in_asr.set()
            await release_asr.wait()
            return "字幕", Usage(asr_seconds=1)

    class CountingDownloader:
        async def download(self, source_url: str, work_dir: Path):
            state["downloads"] += 1
            if state["downloads"] >= 3:
                third_download.set()
            audio = work_dir / "audio.mp3"
            audio.write_bytes(b"audio")
            return (
                VideoMetadata(
                    source_url,
                    source_url,
                    title="标题",
                    video_id=f"vid-{state['downloads']}",
                ),
                audio,
            )

    monkeypatch.setattr("app.pipeline.runtime_credentials", FakeRuntimeCredentials())
    monkeypatch.setattr("app.pipeline.DashScopeClient", HoldingClient)
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", _FastOrganizer)
    manager = JobManager(
        Database(tmp_path / "jobs.sqlite3"),
        jobs_root=tmp_path / "jobs",
        vault_path=_prepare_vault(tmp_path),
    )
    manager.downloader = CountingDownloader()
    manager.stages = StageLimiter(download=2, asr=2, organize=2, inflight=8)
    await manager.start()
    try:
        await manager.create_jobs(
            [
                "https://v.douyin.com/one",
                "https://v.douyin.com/two",
                "https://v.douyin.com/three",
            ]
        )
        await asyncio.wait_for(
            asyncio.gather(two_in_asr.wait(), third_download.wait()),
            timeout=3,
        )
        assert state["downloads"] == 3
        assert state["asr"] == 2
    finally:
        release_asr.set()
        await manager.stop()


@pytest.mark.asyncio
async def test_waiting_download_slot_stays_queued_and_can_be_cancelled(
    tmp_path: Path, monkeypatch
) -> None:
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    state = {"downloads": 0}

    class BlockingDownloader:
        async def download(self, source_url: str, work_dir: Path):
            state["downloads"] += 1
            if state["downloads"] == 1:
                first_started.set()
                await release_first.wait()
            audio = work_dir / "audio.mp3"
            audio.write_bytes(b"audio")
            return VideoMetadata(source_url, source_url, title="标题", video_id="one"), audio

    monkeypatch.setattr("app.pipeline.runtime_credentials", FakeRuntimeCredentials())
    monkeypatch.setattr("app.pipeline.DashScopeClient", InstantClient)
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", _FastOrganizer)
    manager = JobManager(
        Database(tmp_path / "jobs.sqlite3"),
        jobs_root=tmp_path / "jobs",
        vault_path=_prepare_vault(tmp_path),
    )
    manager.downloader = BlockingDownloader()
    manager.stages = StageLimiter(download=1, asr=1, organize=1, inflight=8)
    await manager.start()
    try:
        jobs, _skipped, _failed = await manager.create_jobs(
            ["https://v.douyin.com/first", "https://v.douyin.com/second"]
        )
        await asyncio.wait_for(first_started.wait(), timeout=2)

        async def waiting_queued() -> dict:
            while True:
                rows = [manager.db.get_job(job["id"]) for job in jobs]
                held = [row for row in rows if row["status"] == "queued"]
                if held and held[0]["stage"] == "等待下载":
                    return held[0]
                await asyncio.sleep(0.01)

        waiting_job = await asyncio.wait_for(waiting_queued(), timeout=2)
        cancelled = await manager.cancel(waiting_job["id"])
        assert cancelled["status"] == "cancelled"
        release_first.set()
        await asyncio.wait_for(manager.queue.join(), timeout=3)
        assert state["downloads"] == 1
        assert manager.db.get_job(waiting_job["id"])["status"] == "cancelled"
    finally:
        release_first.set()
        await manager.stop()


@pytest.mark.asyncio
async def test_stop_finishes_while_jobs_wait_for_download_slots(
    tmp_path: Path, monkeypatch
) -> None:
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class BlockingDownloader:
        async def download(self, source_url: str, work_dir: Path):
            first_started.set()
            await release_first.wait()
            audio = work_dir / "audio.mp3"
            audio.write_bytes(b"audio")
            return VideoMetadata(source_url, source_url, title="标题", video_id="one"), audio

    monkeypatch.setattr("app.pipeline.runtime_credentials", FakeRuntimeCredentials())
    monkeypatch.setattr("app.pipeline.DashScopeClient", InstantClient)
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", _FastOrganizer)
    manager = JobManager(
        Database(tmp_path / "jobs.sqlite3"),
        jobs_root=tmp_path / "jobs",
        vault_path=_prepare_vault(tmp_path),
    )
    manager.downloader = BlockingDownloader()
    manager.stages = StageLimiter(download=1, asr=1, organize=1, inflight=8)
    await manager.start()
    try:
        await manager.create_jobs(
            ["https://v.douyin.com/first", "https://v.douyin.com/second"]
        )
        await asyncio.wait_for(first_started.wait(), timeout=2)
        await asyncio.wait_for(manager.stop(), timeout=2)
        assert manager.workers == []
    finally:
        release_first.set()
        if manager.workers:
            await manager.stop()


@pytest.mark.asyncio
async def test_redownload_after_unusable_checkpoint_holds_a_download_slot(
    tmp_path: Path, monkeypatch
) -> None:
    from tests.fakes import FakeWriter, fake_organizer, make_pipeline_job

    held: list[bool] = []

    class Downloader:
        async def download(self, source_url: str, work_dir: Path):
            held.append(manager.stages.download._value < initial_slots)
            audio = work_dir / "audio.mp3"
            audio.write_bytes(b"audio")
            # No video id: the download checkpoint is saved but never accepted on resume.
            return VideoMetadata(source_url, "https://www.douyin.com/jingxuan", title="t"), audio

    class FlakyASR:
        calls = 0

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def transcribe(self, _audio, progress=None, existing_task_id=None, **_kwargs):
            type(self).calls += 1
            if type(self).calls == 1:
                raise RuntimeError("ASR quota exhausted")
            return "转写", Usage(asr_seconds=3)

    monkeypatch.setattr("app.pipeline.runtime_credentials", FakeRuntimeCredentials())
    monkeypatch.setattr("app.pipeline.DashScopeClient", FlakyASR)
    monkeypatch.setattr(
        "app.pipeline.TranscriptOrganizer",
        fake_organizer(markdown="# n\n", input_tokens=1, output_tokens=1),
    )
    manager, job_id, work = make_pipeline_job(tmp_path, Downloader, FakeWriter)
    initial_slots = manager.stages.download._value

    await manager._process(job_id)
    assert manager.db.get_job(job_id)["status"] == "failed"
    assert (work / "download.result.json").exists()
    await manager.retry(job_id)
    await manager._process(job_id)

    assert held == [True, True]
