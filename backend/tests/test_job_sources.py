"""How a job gets its words and, when asked, its picture: subtitles, cloud or local
recognition, and video understanding, each with fakes."""

from __future__ import annotations

from pathlib import Path

import pytest

from app import job_processor
from app.checkpoints import JobCheckpointStore
from app.dashscope_client import BAILIAN_KEY_MISSING, DashScopeClient
from app.config import processing
from app.database import Database
from app.downloader import DownloadResult
from app.job_processor import JobProcessor
from app.local_asr import LocalAsrError
from app.messages import Message, MessageRuntimeError, msg
from app.models import (
    VISUAL_SPEAKER,
    Analysis,
    OrganizedNote,
    TranscriptSegment,
    TranscriptionResult,
    Usage,
    VideoMetadata,
    VisualFinding,
    VisualReading,
)
from app.pipeline import JobManager, StageLimiter
from app.runtime_credentials import RuntimeCredentialStore
from tests.fakes import FakeRuntimeCredentials, make_database, seed_job

SOURCE_URL = "https://www.youtube.com/watch?v=abc"
SUBTITLES = TranscriptionResult(
    text="看这段代码", segments=[TranscriptSegment("s1", 0, 4000, "看这段代码", language="zh-Hans")]
)


class Harness:
    def __init__(self, tmp_path: Path, *, details: dict | None = None, subtitles=None, language="zh-Hans") -> None:
        self.database = Database(tmp_path / "jobs.sqlite3")
        self.database.initialize()
        self.jobs_root = tmp_path / "jobs"
        self.work_dir = self.jobs_root / "job-1"
        self.work_dir.mkdir(parents=True)
        seed_job(self.database, "job-1", SOURCE_URL, str(self.work_dir))
        if details:
            self.database.update_job("job-1", details_json={"note_language": "zh", **details})
        self.store = JobCheckpointStore(self.jobs_root, self.work_dir, expected_job_id="job-1")
        self.requests: list = []
        self.transcribe_kwargs: list[dict] = []
        self.materials: list[TranscriptionResult] = []
        self.stages: list[Message] = []
        harness = self

        class Downloader:
            async def download(self, url: str, work_dir: Path, request):
                harness.requests.append(request)
                audio = None
                if request.transcript and subtitles is None:
                    audio = work_dir / "audio.mp3"
                    audio.write_bytes(b"audio")
                video = None
                if request.video:
                    video = work_dir / "video.mkv"
                    video.write_bytes(b"picture")
                metadata = VideoMetadata(url, url, title="缓存入门", author="示例作者", video_id="youtube:abc")
                return DownloadResult(metadata, audio_path=audio, video_path=video, subtitles=subtitles, language=language)

        class Client:
            async def transcribe(self, _audio: Path, **kwargs):
                harness.transcribe_kwargs.append(kwargs)
                return TranscriptionResult.from_text("云端转写"), Usage(asr_seconds=3)

        class Organizer:
            async def organize(self, _metadata, material, _progress, **_kwargs):
                harness.materials.append(material)
                return (
                    OrganizedNote("缓存入门", "Java", "# 缓存入门\n"),
                    Usage(input_tokens=1000, output_tokens=100),
                    Analysis("缓存入门", "Java", "知识讲解"),
                    [],
                )

        class Writer:
            def target_for(self, _note) -> Path:
                return tmp_path / "vault" / "Java" / "缓存入门.md"

        async def update(job_id: str, **fields):
            if "stage" in fields:
                harness.stages.append(fields["stage"])
            return self.database.update_job(job_id, **fields)

        async def fail(job_id: str, message: str) -> None:
            self.database.fail_active_job(job_id, message)

        self.processor = JobProcessor(
            database=self.database,
            jobs_root=self.jobs_root,
            downloader=Downloader(),
            writer=Writer(),
            category_registry=object(),
            credential_store=FakeRuntimeCredentials(),
            client_factory=lambda *_args, **_kwargs: Client(),
            organizer_factory=lambda *_args, **_kwargs: Organizer(),
            update=update,
            fail=fail,
            cleanup=lambda _path: None,
            stage_limiter=StageLimiter(),
        )

    async def run(self) -> dict:
        await self.processor.process("job-1")
        return self.database.get_job("job-1")


@pytest.fixture
def reading_spy(monkeypatch):
    calls: list[dict] = []
    outcome: dict = {
        "reading": VisualReading(
            findings=[VisualFinding("v1", 0, 4000, "代码", "def get(k): ...")],
            shots=2, looks=1, input_tokens=300, output_tokens=30,
        )
    }

    class FakeUnderstanding:
        def __init__(self, client) -> None:
            self.client = client

        async def read(self, video, metadata, transcription, progress):
            calls.append({"video": video, "exists": video.exists(), "transcription": transcription})
            await progress(msg("stage.vision_glance"))
            if isinstance(outcome["reading"], Exception):
                raise outcome["reading"]
            return outcome["reading"]

    monkeypatch.setattr(job_processor, "VideoUnderstanding", FakeUnderstanding)
    return calls, outcome


@pytest.fixture
def engine():
    original = processing.asr_engine
    yield processing.set_asr_engine
    processing.set_asr_engine(original)


@pytest.mark.asyncio
async def test_without_video_understanding_no_picture_is_downloaded(tmp_path: Path, reading_spy) -> None:
    harness = Harness(tmp_path)
    job = await harness.run()

    assert [(r.transcript, r.video) for r in harness.requests] == [(True, False)]
    assert reading_spy[0] == []
    assert harness.materials[0].text == "云端转写"
    assert not harness.store.visual_path.exists()
    assert job["status"] == "awaiting_confirmation" and job["stage"] == msg("stage.awaiting_confirmation").to_dict()
    assert msg("stage.fetching_video", platform=msg("platform.youtube")) in harness.stages
    assert job["details"]["transcript_source"] == "cloud"


@pytest.mark.asyncio
async def test_video_understanding_reads_the_picture_then_frees_it(tmp_path: Path, reading_spy) -> None:
    calls, _outcome = reading_spy
    harness = Harness(tmp_path, details={"video_understanding": True})
    job = await harness.run()

    assert [(r.transcript, r.video) for r in harness.requests] == [(True, True)]
    assert calls[0]["exists"] and calls[0]["transcription"].text == "云端转写"
    assert not (harness.work_dir / "video.mkv").exists()
    material = harness.materials[0]
    assert [(s.segment_id, s.speaker) for s in material.segments] == [("s1", ""), ("v1", VISUAL_SPEAKER)]
    details = job["details"]
    assert (details["visual_findings"], details["visual_looks"], details["visual_error"]) == (1, 1, None)
    # The job's token columns include what reading the picture spent.
    assert (job["input_tokens"], job["output_tokens"]) == (1300, 130)
    assert msg("stage.vision_index") in harness.stages and msg("stage.vision_glance") in harness.stages
    assert harness.store.load_research(material.text) is None  # nothing researched in this fake


@pytest.mark.asyncio
async def test_a_failed_reading_costs_the_picture_not_the_job(tmp_path: Path, reading_spy) -> None:
    calls, outcome = reading_spy
    outcome["reading"] = MessageRuntimeError(msg("model.vision_model_unavailable", model="qwen3.8-flash"))
    harness = Harness(tmp_path, details={"video_understanding": True})
    job = await harness.run()

    assert job["status"] == "awaiting_confirmation"
    assert job["details"]["visual_error"] == msg("model.vision_model_unavailable", model="qwen3.8-flash").to_dict()
    assert harness.materials[0].text == "云端转写"
    assert not (harness.work_dir / "video.mkv").exists()

    # A retry keeps the recorded outcome instead of paying for the picture again.
    harness.store.organized_result_path.unlink()
    harness.database.update_job("job-1", status="queued")
    await harness.run()
    assert len(calls) == 1 and len(harness.requests) == 1


@pytest.mark.asyncio
async def test_creator_subtitles_skip_recognition(tmp_path: Path, reading_spy) -> None:
    harness = Harness(tmp_path, subtitles=SUBTITLES)
    job = await harness.run()

    assert harness.transcribe_kwargs == []
    assert harness.store.load_transcription() == SUBTITLES
    assert harness.materials[0] == SUBTITLES
    assert job["details"]["transcript_source"] == "subtitles"
    assert not {"stage.uploading_audio", "stage.transcribing_local"} & {stage.code for stage in harness.stages}


@pytest.mark.asyncio
async def test_cloud_recognition_gets_the_spoken_language(tmp_path: Path, reading_spy) -> None:
    harness = Harness(tmp_path, language="en")
    await harness.run()

    assert harness.transcribe_kwargs[0]["language"] == "en"


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "label"), [("qwen3", "engine.qwen3"), ("apple", "engine.apple")])
async def test_a_local_engine_recognizes_on_this_mac(
    tmp_path: Path, monkeypatch, reading_spy, engine, name: str, label: str
) -> None:
    seen: dict = {}

    async def fake_local(chosen, audio, *, language, hotwords, progress):
        seen.update(engine=chosen, audio=audio.read_bytes(), language=language, hotwords=hotwords)
        await progress(40)
        return TranscriptionResult.from_text("本机转写")

    monkeypatch.setattr(job_processor, "transcribe_locally", fake_local)
    engine(name)
    harness = Harness(tmp_path)
    job = await harness.run()

    assert harness.transcribe_kwargs == []
    assert seen["engine"] == name and seen["audio"] == b"audio" and seen["language"] == "zh-Hans"
    assert "示例作者" in seen["hotwords"]
    assert msg("stage.transcribing_local", engine=msg(label)) in harness.stages
    assert msg("stage.transcribing_local_progress", engine=msg(label), percent=40) in harness.stages
    assert harness.materials[0].text == "本机转写"
    assert job["details"]["transcript_source"] == name and job["asr_seconds"] == 0


@pytest.mark.asyncio
async def test_a_local_engine_failure_fails_the_job_with_its_message(
    tmp_path: Path, monkeypatch, reading_spy, engine
) -> None:
    async def missing(*_args, **_kwargs):
        raise LocalAsrError(msg("asr.qwen3_missing"))

    monkeypatch.setattr(job_processor, "transcribe_locally", missing)
    engine("qwen3")
    job = await Harness(tmp_path).run()

    assert job["status"] == "failed" and job["error"] == msg("asr.qwen3_missing").to_dict()


@pytest.mark.asyncio
async def test_cloud_recognition_without_a_bailian_key_fails_with_the_way_out(tmp_path: Path, reading_spy) -> None:
    harness = Harness(tmp_path)
    harness.processor.credential_store = RuntimeCredentialStore()
    harness.processor.client_factory = DashScopeClient
    job = await harness.run()

    assert job["status"] == "failed" and job["error"] == BAILIAN_KEY_MISSING.to_dict()
    assert "stage.transcribing_cloud" not in {stage.code for stage in harness.stages}


@pytest.mark.asyncio
async def test_a_restart_after_reading_resumes_from_the_checkpoints(tmp_path: Path, reading_spy) -> None:
    calls, _outcome = reading_spy
    harness = Harness(tmp_path, details={"video_understanding": True})
    spoken = TranscriptionResult.from_text("已有转写")
    harness.store.save_transcription(spoken)
    harness.store.save_visual(spoken.text, VisualReading(findings=[VisualFinding("v1", 0, 1, "表格", "列：值")]))
    await harness.run()

    assert harness.requests == [] and calls == []
    assert [s.speaker for s in harness.materials[0].segments] == ["", VISUAL_SPEAKER]


@pytest.mark.asyncio
async def test_new_jobs_keep_the_video_understanding_choice_they_were_submitted_under(tmp_path: Path) -> None:
    manager = JobManager(make_database(tmp_path), jobs_root=tmp_path / "jobs")
    original = processing.video_understanding_enabled
    try:
        processing.set_video_understanding_enabled(True)
        (on,), _skipped, _failed = await manager.create_jobs(["https://youtu.be/on"])
        processing.set_video_understanding_enabled(False)
        (off,), _skipped, _failed = await manager.create_jobs(["https://youtu.be/off"])
    finally:
        processing.set_video_understanding_enabled(original)

    assert on["details"] == {"video_understanding": True, "note_language": "zh"}
    assert off["details"] == {"video_understanding": False, "note_language": "zh"}
