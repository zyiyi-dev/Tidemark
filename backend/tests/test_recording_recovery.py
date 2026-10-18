import json
from pathlib import Path

import pytest

from app.checkpoints import JobCheckpointStore
from app.database import Database
from app.messages import msg
from app.job_processor import JobProcessor
from app.downloader import DownloadResult
from app.models import Analysis, OrganizedNote, TranscriptionResult, Usage, VideoMetadata
from app.pipeline import StageLimiter
from tests.fakes import FakeRuntimeCredentials, seed_download, seed_job

SOURCE_URL = "https://v.douyin.com/source"


def make_processor(tmp_path: Path):
    jobs_root = tmp_path / "jobs"
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    work_dir = jobs_root / "job-1"
    work_dir.mkdir(parents=True)
    seed_job(database, "job-1", SOURCE_URL, str(work_dir))
    calls = {"download": 0, "client": 0, "transcribe_audio": b"", "organize": 0}

    class Downloader:
        async def download(self, requested_url: str, requested_dir: Path, _request=None):
            calls["download"] += 1
            audio_path = requested_dir / "audio.mp3"
            audio_path.write_bytes(b"fresh-audio")
            return DownloadResult(
                VideoMetadata(requested_url, "https://www.douyin.com/video/fresh", video_id="fresh"),
                audio_path=audio_path,
                language="zh",
            )

    class Client:
        async def transcribe(self, audio_path: Path, **_kwargs):
            calls["transcribe_audio"] = audio_path.read_bytes()
            return TranscriptionResult.from_text("转写内容"), Usage(asr_seconds=1)

    def client_factory(_api_key, **_kwargs):
        calls["client"] += 1
        return Client()

    class Organizer:
        async def organize(self, *_args, **_kwargs):
            calls["organize"] += 1
            return (
                OrganizedNote("恢复笔记", "Java", "# 恢复笔记\n"),
                Usage(),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    class Writer:
        def target_for(self, _note) -> Path:
            return tmp_path / "vault" / "Java" / "恢复笔记.md"

    async def update(job_id: str, **fields):
        return database.update_job(job_id, **fields)

    async def fail(job_id: str, message: str) -> None:
        database.fail_active_job(job_id, message)

    processor = JobProcessor(
        database=database,
        jobs_root=jobs_root,
        downloader=Downloader(),
        writer=Writer(),
        category_registry=object(),
        credential_store=FakeRuntimeCredentials(),
        client_factory=client_factory,
        organizer_factory=lambda *_args, **_kwargs: Organizer(),
        update=update,
        fail=fail,
        cleanup=lambda _path: None,
        stage_limiter=StageLimiter(),
    )
    return processor, database, JobCheckpointStore(jobs_root, work_dir, expected_job_id="job-1"), calls


def seed_winner(tmp_path: Path, database: Database, video_id: str) -> None:
    seed_job(database, "winner", "https://v.douyin.com/winner", str(tmp_path / "winner"))
    note = tmp_path / "winner.md"
    note.write_text("# winner\n", encoding="utf-8")
    database.update_job("winner", status="succeeded", video_id=video_id, final_path=str(note))


@pytest.mark.asyncio
async def test_valid_download_checkpoint_skips_download(tmp_path: Path) -> None:
    processor, database, store, calls = make_processor(tmp_path)
    seed_download(store.work_dir, SOURCE_URL, "kept", b"kept-audio")

    await processor.process("job-1")

    assert database.get_job("job-1")["status"] == "awaiting_confirmation"
    assert calls["download"] == 0
    assert calls["transcribe_audio"] == b"kept-audio"


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["none", "source", "digest", "list", "null"])
async def test_unusable_download_checkpoint_redownloads(tmp_path: Path, damage: str) -> None:
    processor, database, store, calls = make_processor(tmp_path)
    if damage == "none":
        store.audio_path.write_bytes(b"audio-without-checkpoint")
    else:
        seed_download(store.work_dir, "https://v.douyin.com/wrong" if damage == "source" else SOURCE_URL, "old")
    if damage == "digest":
        store.audio_path.write_bytes(b"tampered-audio")
    elif damage in {"list", "null"}:
        store.download_result_path.write_text(json.dumps([] if damage == "list" else None), encoding="utf-8")

    await processor.process("job-1")

    assert database.get_job("job-1")["status"] == "awaiting_confirmation"
    assert calls["download"] == 1
    assert calls["transcribe_audio"] == b"fresh-audio"


@pytest.mark.asyncio
async def test_download_checkpoint_with_conflicting_database_video_id_fails_closed(tmp_path: Path) -> None:
    processor, database, store, calls = make_processor(tmp_path)
    seed_download(store.work_dir, SOURCE_URL, "sidecar-video")
    database.update_job("job-1", video_id="database-video")

    await processor.process("job-1")

    job = database.get_job("job-1")
    assert job["status"] == "failed"
    assert job["error"] == msg("checkpoint.download_video_id_conflict").to_dict()
    assert calls["download"] == calls["client"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", ["transcript", "organized"])
@pytest.mark.parametrize("duplicate", [True, False])
async def test_restored_checkpoint_checks_duplicate_video_before_paid_work(
    tmp_path: Path, checkpoint: str, duplicate: bool
) -> None:
    processor, database, store, calls = make_processor(tmp_path)
    database.update_job("job-1", video_id="same")
    if duplicate:
        seed_winner(tmp_path, database, "same")
    if checkpoint == "transcript":
        store.save_transcription(TranscriptionResult.from_text("已有转写"))
    else:
        store.save_organized(
            OrganizedNote("恢复笔记", "Java", "# 恢复笔记\n"), Usage(), Analysis("恢复笔记", "Java", "知识讲解")
        )

    await processor.process("job-1")

    job = database.get_job("job-1")
    if duplicate:
        assert job["status"] == "cancelled"
        assert job["details"]["duplicate_of"] == "winner"
        assert calls["client"] == calls["organize"] == 0
    else:
        assert job["status"] == "awaiting_confirmation"
        assert calls["organize"] == (1 if checkpoint == "transcript" else 0)


def test_retrying_older_job_detects_newer_video_winner(tmp_path: Path) -> None:
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    seed_job(database, "older", "https://v.douyin.com/older", str(tmp_path / "older"))
    seed_winner(tmp_path, database, "same")
    database.claim_queued_job("older")

    job, duplicate = database.register_video_metadata(
        "older", VideoMetadata("https://v.douyin.com/older", "https://www.douyin.com/video/same", video_id="same")
    )

    assert duplicate is not None and duplicate["id"] == "winner"
    assert job["status"] == "cancelled"
