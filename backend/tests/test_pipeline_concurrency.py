import asyncio
from pathlib import Path

import pytest

from app.database import Database
from app.downloader import DownloadResult
from app.messages import msg
from app.models import Analysis, OrganizedNote, Usage, VideoMetadata
from app.pipeline import STOPPED_MESSAGE, JobManager, StageLimiter
from tests.fakes import FakeRuntimeCredentials, FakeWriter, fake_transcriber, make_pipeline_job


class FastOrganizer:
    def __init__(self, _client, **_kwargs) -> None:
        pass

    async def organize(self, *_args, **_kwargs):
        note = OrganizedNote(title="并发笔记", category="待归类", markdown="# 并发笔记\n")
        return note, Usage(), Analysis("并发笔记", "待归类", "知识讲解"), []


class InstantClient:
    def __init__(self, *_args, **_kwargs) -> None:
        pass

    async def transcribe(self, *_args, **_kwargs):
        return "字幕", Usage()


def make_manager(tmp_path: Path, monkeypatch=None, *, client=InstantClient, downloader=None, slots: int = 1) -> JobManager:
    (tmp_path / "vault" / "待归类").mkdir(parents=True)
    manager = JobManager(Database(tmp_path / "jobs.sqlite3"), jobs_root=tmp_path / "jobs", vault_path=tmp_path / "vault")
    if monkeypatch is not None:
        monkeypatch.setattr("app.pipeline.runtime_credentials", FakeRuntimeCredentials())
        monkeypatch.setattr("app.pipeline.DashScopeClient", client)
        monkeypatch.setattr("app.pipeline.TranscriptOrganizer", FastOrganizer)
    if downloader is not None:
        manager.downloader = downloader
    manager.stages = StageLimiter(download=slots, asr=slots, organize=slots, inflight=8)
    return manager


def write_audio(source_url: str, work_dir: Path, video_id: str):
    audio = work_dir / "audio.mp3"
    audio.write_bytes(b"audio")
    return DownloadResult(
        VideoMetadata(source_url, source_url, title="标题", video_id=video_id), audio_path=audio, language="zh"
    )


@pytest.mark.asyncio
async def test_job_manager_runs_tasks_concurrently_and_start_is_idempotent(tmp_path: Path) -> None:
    manager = make_manager(tmp_path)
    active = maximum = 0
    both_started = asyncio.Event()

    async def fake_process(_job_id: str) -> None:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        if active == 2:
            both_started.set()
        await both_started.wait()
        active -= 1

    manager._process = fake_process  # type: ignore[method-assign]
    await manager.start()
    try:
        workers = tuple(manager.workers)
        await manager.start()
        assert tuple(manager.workers) == workers
        await manager.queue.put("one")
        await manager.queue.put("two")
        await asyncio.wait_for(manager.queue.join(), timeout=2)
    finally:
        await manager.stop()
    assert maximum == 2


@pytest.mark.asyncio
async def test_worker_survives_errors_and_skips_a_job_already_running(tmp_path: Path) -> None:
    manager = make_manager(tmp_path)
    processed: list[str] = []
    release = asyncio.Event()

    async def fake_process(job_id: str) -> None:
        processed.append(job_id)
        if job_id == "broken":
            raise RuntimeError("outside process guard")
        await release.wait()

    manager._process = fake_process  # type: ignore[method-assign]
    manager.db.initialize()
    manager.workers = [asyncio.create_task(manager._worker(index)) for index in range(2)]
    try:
        for job_id in ("broken", "same", "same"):
            await manager.queue.put(job_id)
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.wait_for(manager.queue.join(), timeout=2)
    finally:
        await manager.stop()
    assert processed == ["broken", "same"]


@pytest.mark.asyncio
async def test_third_job_downloads_while_two_are_polling_asr(tmp_path: Path, monkeypatch) -> None:
    two_in_asr, release_asr, third_download = asyncio.Event(), asyncio.Event(), asyncio.Event()
    state = {"asr": 0, "downloads": 0}

    class HoldingClient(InstantClient):
        async def transcribe(self, *_args, **_kwargs):
            state["asr"] += 1
            if state["asr"] >= 2:
                two_in_asr.set()
            await release_asr.wait()
            return "字幕", Usage(asr_seconds=1)

    class CountingDownloader:
        async def download(self, source_url: str, work_dir: Path, _request=None):
            state["downloads"] += 1
            if state["downloads"] >= 3:
                third_download.set()
            return write_audio(source_url, work_dir, f"vid-{state['downloads']}")

    manager = make_manager(tmp_path, monkeypatch, client=HoldingClient, downloader=CountingDownloader(), slots=2)
    await manager.start()
    try:
        await manager.create_jobs([f"https://v.douyin.com/{name}" for name in ("one", "two", "three")])
        await asyncio.wait_for(asyncio.gather(two_in_asr.wait(), third_download.wait()), timeout=3)
        assert (state["downloads"], state["asr"]) == (3, 2)
    finally:
        release_asr.set()
        await manager.stop()


@pytest.mark.asyncio
async def test_job_waiting_for_download_slot_stays_queued_cancellable_and_stoppable(tmp_path: Path, monkeypatch) -> None:
    first_started, release_first = asyncio.Event(), asyncio.Event()
    downloads = 0

    class BlockingDownloader:
        async def download(self, source_url: str, work_dir: Path, _request=None):
            nonlocal downloads
            downloads += 1
            first_started.set()
            await release_first.wait()
            return write_audio(source_url, work_dir, "one")

    manager = make_manager(tmp_path, monkeypatch, downloader=BlockingDownloader())
    await manager.start()
    try:
        jobs, _skipped, _failed = await manager.create_jobs(["https://v.douyin.com/first", "https://v.douyin.com/second"])
        await asyncio.wait_for(first_started.wait(), timeout=2)

        async def waiting_job() -> dict:
            while True:
                for job in jobs:
                    row = manager.db.get_job(job["id"])
                    if row["status"] == "queued" and row["stage"] == msg("stage.waiting_download").to_dict():
                        return row
                await asyncio.sleep(0.01)

        waiting = await asyncio.wait_for(waiting_job(), timeout=2)
        assert (await manager.cancel(waiting["id"]))["status"] == "cancelled"
        await asyncio.wait_for(manager.stop(), timeout=2)
        assert manager.workers == []
        assert downloads == 1
    finally:
        release_first.set()
        await manager.stop()


@pytest.mark.asyncio
async def test_redownload_after_unusable_checkpoint_holds_a_download_slot(tmp_path: Path, monkeypatch) -> None:
    held: list[bool] = []

    class Downloader:
        async def download(self, source_url: str, work_dir: Path, _request=None):
            held.append(manager.stages.download._value < initial_slots)
            # No video id: the download checkpoint is saved but never accepted on resume.
            return write_audio(source_url, work_dir, "")

    class FlakyASR(InstantClient):
        calls = 0

        async def transcribe(self, *_args, **_kwargs):
            type(self).calls += 1
            if type(self).calls == 1:
                raise RuntimeError("ASR quota exhausted")
            return "转写", Usage(asr_seconds=3)

    monkeypatch.setattr("app.pipeline.runtime_credentials", FakeRuntimeCredentials())
    monkeypatch.setattr("app.pipeline.DashScopeClient", FlakyASR)
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", FastOrganizer)
    manager, job_id, _work = make_pipeline_job(tmp_path, Downloader, FakeWriter)
    initial_slots = manager.stages.download._value

    await manager._process(job_id)
    assert manager.db.get_job(job_id)["status"] == "failed"
    await manager.retry(job_id)
    await manager._process(job_id)

    assert held == [True, True]


async def wait_for_status(manager: JobManager, job_id: str, status: str) -> dict:
    async def reached() -> dict:
        while (job := manager.db.get_job(job_id))["status"] != status:
            await asyncio.sleep(0.01)
        return job

    return await asyncio.wait_for(reached(), timeout=2)


@pytest.mark.asyncio
async def test_stop_fails_a_processing_job_and_frees_its_worker_and_slots(tmp_path: Path, monkeypatch) -> None:
    organizing = asyncio.Event()

    class HangingOrganizer(FastOrganizer):
        async def organize(self, *_args, **_kwargs):
            organizing.set()
            await asyncio.Event().wait()

    class Downloader:
        async def download(self, source_url: str, work_dir: Path, _request=None):
            return write_audio(source_url, work_dir, source_url.rsplit("/", 1)[-1])

    client = fake_transcriber(transcript="字幕", asr_seconds=1)
    manager = make_manager(tmp_path, monkeypatch, client=client, downloader=Downloader())
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", HangingOrganizer)
    # One in-flight slot: a slot the stop failed to release would hold up the next job.
    manager.stages = StageLimiter(download=1, asr=1, organize=1, inflight=1)
    await manager.start()
    try:
        (stuck,), _skipped, _failed = await manager.create_jobs(["https://v.douyin.com/stuck"])
        await asyncio.wait_for(organizing.wait(), timeout=2)
        (waiting,), _skipped, _failed = await manager.create_jobs(["https://v.douyin.com/waiting"])
        with pytest.raises(ValueError, match=r"job\.stop_queued"):
            await manager.stop_job(waiting["id"])
        await manager.cancel(waiting["id"])

        assert (await manager.stop_job(stuck["id"]))["status"] == "analyzing"
        stopped = await wait_for_status(manager, stuck["id"], "failed")
        assert stopped["error"] == STOPPED_MESSAGE.to_dict()
        assert manager.workers and all(not worker.done() for worker in manager.workers)

        monkeypatch.setattr("app.pipeline.TranscriptOrganizer", FastOrganizer)
        await manager.retry(stuck["id"])
        await wait_for_status(manager, stuck["id"], "awaiting_confirmation")
        with pytest.raises(ValueError, match=r"job\.stop_not_processing"):
            await manager.stop_job(stuck["id"])
    finally:
        await manager.stop()
