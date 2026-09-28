import asyncio
import json
import shutil
import threading
from pathlib import Path

import pytest

from app.checkpoints import JobCheckpointStore
from app.database import Database
from app.job_processor import JobProcessor
from app.models import Analysis, OrganizedNote, TranscriptionResult, Usage, VideoMetadata
from app.pipeline import JobManager, StageLimiter
from tests.fakes import seed_job


class FakeCredentialStore:
    @staticmethod
    def get() -> str:
        return "test-key"

    @staticmethod
    def get_model_configs() -> dict:
        return {}


def make_processor(tmp_path: Path):
    jobs_root = tmp_path / "jobs"
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    job_id = "job-1"
    work_dir = jobs_root / job_id
    work_dir.mkdir(parents=True)
    source_url = "https://v.douyin.com/source"
    seed_job(database, job_id, source_url, str(work_dir))
    calls: dict[str, object] = {
        "download": 0,
        "client": 0,
        "transcribe": 0,
        "transcribe_audio": b"",
        "organize": 0,
        "write": 0,
        "marker_during_download": False,
    }

    class Downloader:
        async def download(self, requested_url: str, requested_dir: Path):
            calls["download"] = int(calls["download"]) + 1
            calls["marker_during_download"] = (
                requested_dir / "download.in-progress"
            ).is_file()
            audio_path = requested_dir / "audio.mp3"
            audio_path.write_bytes(b"fresh-audio")
            return (
                VideoMetadata(
                    source_url=requested_url,
                    canonical_url="https://www.douyin.com/video/fresh",
                    title="重新下载",
                    video_id="fresh",
                ),
                audio_path,
            )

    class Client:
        async def transcribe(self, audio_path: Path, **_kwargs):
            calls["transcribe"] = int(calls["transcribe"]) + 1
            calls["transcribe_audio"] = audio_path.read_bytes()
            return TranscriptionResult.from_text("转写内容"), Usage(asr_seconds=1)

    def client_factory(_api_key, **_kwargs):
        calls["client"] = int(calls["client"]) + 1
        return Client()

    class Organizer:
        async def organize(self, *_args, **_kwargs):
            calls["organize"] = int(calls["organize"]) + 1
            return (
                OrganizedNote("恢复笔记", "Java", "# 恢复笔记\n"),
                Usage(),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    class Writer:
        target = tmp_path / "vault" / "Java" / "恢复笔记.md"

        def target_for(self, _note) -> Path:
            return self.target

        def write(self, note, **_kwargs) -> Path:
            calls["write"] = int(calls["write"]) + 1
            self.target.parent.mkdir(parents=True, exist_ok=True)
            self.target.write_text(note.markdown, encoding="utf-8")
            return self.target

    async def update(requested_job_id: str, **fields):
        return database.update_job(requested_job_id, **fields)

    async def fail(requested_job_id: str, message: str) -> None:
        database.fail_active_job(requested_job_id, message)

    processor = JobProcessor(
        database=database,
        jobs_root=jobs_root,
        downloader=Downloader(),
        writer=Writer(),
        category_registry=object(),
        credential_store=FakeCredentialStore(),
        client_factory=client_factory,
        organizer_factory=lambda *_args, **_kwargs: Organizer(),
        update=update,
        fail=fail,
        cleanup=lambda _path: None,
        stage_limiter=StageLimiter(),
    )
    store = JobCheckpointStore(jobs_root, work_dir, expected_job_id=job_id)
    return processor, database, store, job_id, source_url, calls


@pytest.mark.parametrize("payload", [[], None, "broken", 1])
def test_download_checkpoint_with_non_mapping_payload_is_ignored(
    tmp_path: Path, payload: object
) -> None:
    _processor, _database, store, _job_id, source_url, _calls = make_processor(tmp_path)
    store.audio_path.write_bytes(b"audio")
    store.download_result_path.write_text(json.dumps(payload), encoding="utf-8")

    assert store.load_download(source_url) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["source", "digest", "shape"])
async def test_existing_download_sidecar_is_validated_even_with_database_video_id(
    tmp_path: Path, mismatch: str
) -> None:
    processor, database, store, job_id, source_url, calls = make_processor(tmp_path)
    store.audio_path.write_bytes(b"original-audio")
    store.save_download(
        "https://v.douyin.com/wrong" if mismatch == "source" else source_url,
        VideoMetadata(
            source_url=source_url,
            canonical_url="https://www.douyin.com/video/old",
            video_id="old",
        ),
    )
    if mismatch == "digest":
        store.audio_path.write_bytes(b"tampered-audio")
    elif mismatch == "shape":
        store.download_result_path.write_text("[]", encoding="utf-8")
    database.update_job(
        job_id,
        canonical_url="https://www.douyin.com/video/old",
        video_id="old",
    )

    await processor.process(job_id)

    assert database.get_job(job_id)["status"] == "awaiting_confirmation"
    assert calls["download"] == 1
    assert calls["marker_during_download"] is True
    assert calls["transcribe_audio"] == b"fresh-audio"


@pytest.mark.asyncio
async def test_valid_sidecar_with_conflicting_database_video_id_fails_closed(
    tmp_path: Path,
) -> None:
    processor, database, store, job_id, source_url, calls = make_processor(tmp_path)
    store.audio_path.write_bytes(b"audio")
    store.save_download(
        source_url,
        VideoMetadata(
            source_url=source_url,
            canonical_url="https://www.douyin.com/video/sidecar",
            video_id="sidecar-video",
        ),
    )
    database.update_job(
        job_id,
        canonical_url="https://www.douyin.com/video/database",
        video_id="database-video",
    )
    seed_job(database, "winner", "https://v.douyin.com/winner", str(tmp_path / "winner"))
    winner_note = tmp_path / "winner.md"
    winner_note.write_text("# winner\n", encoding="utf-8")
    database.update_job("winner", status="succeeded", video_id="database-video", final_path=str(winner_note))

    await processor.process(job_id)

    job = database.get_job(job_id)
    assert job["status"] == "failed"
    assert "视频 ID 冲突" in job["error"]
    assert "duplicate_of" not in job["details"]
    assert store.audio_path.exists()
    assert calls["download"] == 0
    assert calls["transcribe"] == 0


@pytest.mark.asyncio
async def test_bare_audio_without_sidecar_can_use_database_video_id(tmp_path: Path) -> None:
    processor, database, store, job_id, _source_url, calls = make_processor(tmp_path)
    store.audio_path.write_bytes(b"bare-audio")
    database.update_job(
        job_id,
        canonical_url="https://www.douyin.com/video/bare-audio",
        video_id="bare-audio",
    )

    await processor.process(job_id)

    assert database.get_job(job_id)["status"] == "awaiting_confirmation"
    assert calls["download"] == 0
    assert calls["transcribe_audio"] == b"bare-audio"


@pytest.mark.asyncio
async def test_interrupted_download_marker_prevents_bare_audio_reuse(
    tmp_path: Path,
) -> None:
    processor, database, store, job_id, source_url, calls = make_processor(tmp_path)
    store.mark_download_started(source_url)
    store.audio_path.write_bytes(b"uncommitted-audio")
    database.update_job(
        job_id,
        canonical_url="https://www.douyin.com/video/interrupted-download",
        video_id="interrupted-download",
    )

    await processor.process(job_id)

    assert database.get_job(job_id)["status"] == "awaiting_confirmation"
    assert calls["download"] == 1
    assert calls["marker_during_download"] is True
    assert calls["transcribe_audio"] == b"fresh-audio"
    assert not store.download_in_progress_path.exists()


@pytest.mark.asyncio
async def test_valid_sidecar_clears_stale_download_marker_and_is_reused(
    tmp_path: Path,
) -> None:
    processor, database, store, job_id, source_url, calls = make_processor(tmp_path)
    store.mark_download_started(source_url)
    store.audio_path.write_bytes(b"committed-audio")
    store.save_download(
        source_url,
        VideoMetadata(
            source_url=source_url,
            canonical_url="https://www.douyin.com/video/committed",
            video_id="committed",
        ),
    )
    store.mark_download_started(source_url)
    database.update_job(
        job_id,
        canonical_url="https://www.douyin.com/video/committed",
        video_id="committed",
    )

    await processor.process(job_id)

    assert database.get_job(job_id)["status"] == "awaiting_confirmation"
    assert calls["download"] == 0
    assert calls["transcribe_audio"] == b"committed-audio"
    assert not store.download_in_progress_path.exists()


def test_retrying_older_job_detects_newer_video_winner(tmp_path: Path) -> None:
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    seed_job(database, "older", "https://v.douyin.com/older", str(tmp_path / "older"))
    database.update_job("older", status="failed", video_id="same")
    seed_job(database, "newer", "https://v.douyin.com/newer", str(tmp_path / "newer"))
    newer_note = tmp_path / "newer.md"
    newer_note.write_text("# newer\n", encoding="utf-8")
    database.update_job("newer", status="succeeded", video_id="same", final_path=str(newer_note))
    database.update_job("older", status="queued")
    database.claim_queued_job("older")

    job, duplicate = database.register_video_metadata(
        "older",
        VideoMetadata(
            source_url="https://v.douyin.com/older",
            canonical_url="https://www.douyin.com/video/same",
            video_id="same",
        ),
    )

    assert duplicate is not None
    assert duplicate["id"] == "newer"
    assert job["status"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", ["transcript", "organized"])
async def test_restored_downstream_checkpoint_checks_video_duplicate_before_work(
    tmp_path: Path, checkpoint: str
) -> None:
    processor, database, store, job_id, _source_url, calls = make_processor(tmp_path)
    database.update_job(
        job_id,
        canonical_url="https://www.douyin.com/video/same",
        video_id="same",
    )
    seed_job(database, "winner", "https://v.douyin.com/winner", str(tmp_path / "winner"))
    winner_note = tmp_path / "winner.md"
    winner_note.write_text("# winner\n", encoding="utf-8")
    database.update_job("winner", status="succeeded", video_id="same", final_path=str(winner_note))
    if checkpoint == "transcript":
        store.save_transcription(TranscriptionResult.from_text("已有转写"))
    else:
        store.save_organized(
            OrganizedNote("恢复笔记", "Java", "# 恢复笔记\n"),
            Usage(),
            Analysis("恢复笔记", "Java", "知识讲解"),
        )

    await processor.process(job_id)

    job = database.get_job(job_id)
    assert job["status"] == "cancelled"
    assert job["details"]["duplicate_of"] == "winner"
    assert calls["client"] == 0
    assert calls["organize"] == 0
    assert calls["write"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", ["transcript", "organized"])
async def test_restored_downstream_checkpoint_does_not_treat_itself_as_duplicate(
    tmp_path: Path, checkpoint: str
) -> None:
    processor, database, store, job_id, _source_url, calls = make_processor(tmp_path)
    database.update_job(
        job_id,
        canonical_url="https://www.douyin.com/video/owned",
        video_id="owned",
    )
    if checkpoint == "transcript":
        store.save_transcription(TranscriptionResult.from_text("已有转写"))
    else:
        store.save_organized(
            OrganizedNote("恢复笔记", "Java", "# 恢复笔记\n"),
            Usage(),
            Analysis("恢复笔记", "Java", "知识讲解"),
        )

    await processor.process(job_id)

    assert database.get_job(job_id)["status"] == "awaiting_confirmation"
    assert calls["write"] == 0
    assert calls["organize"] == (1 if checkpoint == "transcript" else 0)


@pytest.mark.asyncio
async def test_duplicate_auto_cleanup_owns_claim_until_directory_delete_finishes(
    tmp_path: Path,
) -> None:
    processor, database, store, job_id, _source_url, calls = make_processor(tmp_path)
    database.update_job(
        job_id,
        canonical_url="https://www.douyin.com/video/same",
        video_id="same",
    )
    seed_job(database, "winner", "https://v.douyin.com/winner", str(tmp_path / "winner"))
    winner_note = tmp_path / "winner.md"
    winner_note.write_text("# winner\n", encoding="utf-8")
    database.update_job("winner", status="succeeded", video_id="same", final_path=str(winner_note))
    cleanup_started = threading.Event()
    allow_cleanup = threading.Event()

    def blocked_cleanup(path: Path) -> None:
        cleanup_started.set()
        assert allow_cleanup.wait(timeout=3)
        shutil.rmtree(path)

    processor.cleanup = blocked_cleanup
    process_task = asyncio.create_task(processor.process(job_id))
    assert await asyncio.to_thread(cleanup_started.wait, 1)
    during_cleanup = database.get_job(job_id)
    assert during_cleanup["status"] == "cancelled"
    assert during_cleanup["cleanup_pending"] == 2

    manual_cleaner = JobManager(
        Database(database.path),
        jobs_root=tmp_path / "jobs",
        vault_path=tmp_path / "vault",
    )
    with pytest.raises(ValueError, match="正在清理"):
        await manual_cleaner.cleanup.cleanup_failed(job_id)

    allow_cleanup.set()
    await asyncio.wait_for(process_task, timeout=2)
    cleaned = database.get_job(job_id)
    assert cleaned["cleanup_pending"] == 0
    assert cleaned["details"]["temp_cleaned"] is True
    assert not store.work_dir.exists()
    assert calls["transcribe"] == 0
