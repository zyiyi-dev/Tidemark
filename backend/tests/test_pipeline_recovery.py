import asyncio
import json
import shutil
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dataclasses import replace

from app.checkpoints import JobCheckpointStore, load_organized_checkpoint, save_organized_checkpoint
from app.config import settings
from app.database import Database, local_today_start
from app.models import (
    Analysis,
    Evidence,
    OrganizedNote,
    SearchSource,
    TranscriptionResult,
    Usage,
    VideoMetadata,
)
from app.note_format import NoteFormatter
from app.note_markdown import split_frontmatter_block
from app.organizer import AnalysisParseError, QualityGateError
from app.pipeline import JobManager
from app.vault import FileCollisionError, VaultWriteError, VaultWriter, content_sha256
from app.workspace import load_author_categories
from tests.fakes import (
    FakeRuntimeCredentials,
    FakeWriter,
    cleanup_raises_busy,
    fake_downloader,
    fake_organizer,
    fake_transcriber,
    make_database,
    make_pipeline_job,
    seed_job,
    seed_transcript,
    workspace_manifest,
)


FakeClient = fake_transcriber(
    transcript="恢复后的转写", asr_seconds=12, record_task_id=True
)
FakeOrganizer = fake_organizer(
    markdown="# 恢复笔记\n",
    input_tokens=10,
    output_tokens=5,
    record_attempts=True,
)
FakeDownloader = fake_downloader()


def make_job(tmp_path: Path) -> tuple[JobManager, str, Path]:
    return make_pipeline_job(tmp_path, FakeDownloader, FakeWriter)


@pytest.fixture(autouse=True)
def reset_fakes(monkeypatch):
    FakeDownloader.calls = 0
    FakeClient.transcribe_calls = 0
    FakeClient.existing_task_ids = []
    FakeOrganizer.calls = 0
    FakeOrganizer.initial_search_attempts = 0
    monkeypatch.setattr("app.pipeline.runtime_credentials", FakeRuntimeCredentials())
    monkeypatch.setattr("app.pipeline.DashScopeClient", FakeClient)
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", FakeOrganizer)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("checkpoint", "download_calls", "transcribe_calls", "organize_calls"),
    [
        ("audio", 0, 1, 1),
        ("transcript", 0, 0, 1),
        ("organized", 0, 0, 0),
    ],
)
async def test_resume_from_safe_checkpoint(
    tmp_path: Path,
    checkpoint: str,
    download_calls: int,
    transcribe_calls: int,
    organize_calls: int,
) -> None:
    manager, job_id, work = make_job(tmp_path)
    if checkpoint == "audio":
        (work / "audio.mp3").write_bytes(b"audio")
        manager.db.update_job(
            job_id,
            canonical_url="https://www.douyin.com/video/audio-checkpoint",
            video_id="audio-checkpoint",
            title="已下载视频标题",
        )
    if checkpoint in {"transcript", "organized"}:
        seed_transcript(work, "已有转写")
    if checkpoint == "organized":
        save_organized_checkpoint(
            work / "organized.md",
            work / "organized.result.json",
            OrganizedNote("恢复笔记", "Java", "# 恢复笔记\n"),
            Usage(input_tokens=10, output_tokens=5),
            Analysis("恢复笔记", "Java", "知识讲解"),
        )

    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "awaiting_confirmation"
    assert FakeDownloader.calls == download_calls
    assert FakeClient.transcribe_calls == transcribe_calls
    assert FakeOrganizer.calls == organize_calls


@pytest.mark.asyncio
async def test_organized_restore_survives_corrupted_transcript_file(
    tmp_path: Path, monkeypatch
) -> None:
    manager, job_id, work = make_job(tmp_path)
    # 保留首轮成功后的任务目录（organized 检查点 + 转写检查点），模拟转写被写坏
    monkeypatch.setattr(manager.cleanup, "remove_work_dir", lambda _path: None)

    await manager._process(job_id)
    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"

    (work / "transcript.json").write_bytes(b"\xff\xfe")
    manager.db.update_job(job_id, status="queued")

    await manager._process(job_id)

    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"


@pytest.mark.asyncio
async def test_cleanup_failure_keeps_success_and_marks_pending(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    monkeypatch.setattr(manager.cleanup, "remove_work_dir", lambda _path: (_ for _ in ()).throw(OSError("busy")))

    await manager._process(job_id)
    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    await manager.commit(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "succeeded"
    assert job["cleanup_pending"] == 1
    assert "busy" in job["cleanup_error"]
    assert work.exists()


@pytest.mark.asyncio
async def test_successful_write_stamps_source_link_and_recorded_time(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")
    manager.db.update_job(
        job_id,
        title="原视频标题",
        canonical_url="https://www.douyin.com/video/123",
    )

    class MetadataOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            return (
                OrganizedNote(
                    title="恢复笔记",
                    category="Java",
                    markdown=(
                        "---\n"
                        "title: 恢复笔记\n"
                        "tags: [人工智能, 工作流, 知识管理]\n"
                        "custom_field: 保留\n"
                        "---\n"
                        "# 恢复笔记\n\n"
                        "> [!abstract] 核心摘要\n"
                        "> 一句话结论。\n"
                        "> - 要点一\n> - 要点二\n> - 要点三\n\n"
                        "## 正文\n\n正文内容。\n\n## 总结\n\n总结内容。\n"
                    ),
                ),
                Usage(),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", MetadataOrganizer)

    await manager._process(job_id)
    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    await manager.commit(job_id)

    job = manager.db.get_job(job_id)
    saved = manager.writer.target.read_text(encoding="utf-8")
    assert job["status"] == "succeeded"
    assert job["completed_at"]
    assert 'source: "https://www.douyin.com/video/123"' in saved
    assert "录入时间:" in saved
    assert "custom_field: 保留" in saved
    assert saved.count("原视频标题：") == 1
    recorded_display = datetime.fromisoformat(job["completed_at"]).astimezone().strftime(
        "%Y-%m-%d %H:%M"
    )
    assert f'录入时间: "{recorded_display}"' in saved


@pytest.mark.asyncio
async def test_details_high_water_preserves_unknown_and_research_fields(
    tmp_path: Path, monkeypatch
) -> None:
    manager, job_id, work = make_job(tmp_path)
    (work / "audio.mp3").write_bytes(b"audio")
    manager.db.update_job(
        job_id,
        canonical_url="https://www.douyin.com/video/123",
        video_id="123",
        details_json={"unknown_field": "keep", "asr_task_id": "cloud-task"},
    )

    class CheckpointOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, checkpoint=None, **_kwargs):
            analysis = Analysis("恢复笔记", "Java", "知识讲解")
            usage = Usage(input_tokens=8, output_tokens=3, search_rounds=1)
            await checkpoint(analysis, [], usage)
            return (
                OrganizedNote(title="恢复笔记", category="Java", markdown="# 恢复笔记\n"),
                usage,
                analysis,
                [],
            )

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", CheckpointOrganizer)
    await manager._process(job_id)

    details = manager.db.get_job(job_id)["details"]
    assert details["unknown_field"] == "keep"
    assert details["research_checkpoint"] is True
    assert "asr_task_id" not in details
    assert "asr_wait_seconds" in details
    assert details["transcript_chars"] > 0
    assert details["transcript_segments"] > 0
    assert details["category"] == "Java"
    assert details["search_attempts"] == 1


@pytest.mark.asyncio
async def test_download_sidecar_recovery_checks_duplicate_before_asr(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    source_url = manager.db.get_job(job_id)["source_url"]
    store = JobCheckpointStore(manager.jobs_root, work, expected_job_id=job_id)
    store.audio_path.write_bytes(b"audio")
    store.save_download(
        source_url,
        VideoMetadata(
            source_url=source_url,
            canonical_url="https://www.douyin.com/video/same",
            title="恢复标题",
            video_id="same",
        ),
    )
    seed_job(manager.db, "other", "https://v.douyin.com/other", str(tmp_path / "other"))
    other_note = tmp_path / "other.md"
    other_note.write_text("# other\n", encoding="utf-8")
    manager.db.update_job("other", status="succeeded", video_id="same", final_path=str(other_note))

    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "cancelled"
    assert job["video_id"] == "same"
    assert job["title"] == "恢复标题"
    assert FakeDownloader.calls == 0
    assert FakeClient.transcribe_calls == 0


@pytest.mark.asyncio
async def test_valid_download_sidecar_restores_metadata_without_redownload(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    source_url = manager.db.get_job(job_id)["source_url"]
    store = JobCheckpointStore(manager.jobs_root, work, expected_job_id=job_id)
    store.audio_path.write_bytes(b"audio")
    store.save_download(
        source_url,
        VideoMetadata(
            source_url=source_url,
            canonical_url="https://www.douyin.com/video/restored",
            title="Sidecar 标题",
            author="作者",
            video_id="restored",
        ),
    )

    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "awaiting_confirmation"
    assert job["video_id"] == "restored"
    assert job["title"] == "Sidecar 标题"
    assert job["author"] == "作者"
    assert FakeDownloader.calls == 0
    assert FakeClient.transcribe_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["bare", "source", "digest"])
async def test_invalid_download_sidecar_redownloads(
    tmp_path: Path, mismatch: str
) -> None:
    manager, job_id, work = make_job(tmp_path)
    source_url = manager.db.get_job(job_id)["source_url"]
    store = JobCheckpointStore(manager.jobs_root, work, expected_job_id=job_id)
    store.audio_path.write_bytes(b"audio")
    if mismatch != "bare":
        store.save_download(
            "https://v.douyin.com/wrong" if mismatch == "source" else source_url,
            VideoMetadata(
                source_url=source_url,
                canonical_url="https://www.douyin.com/video/sidecar",
                video_id="sidecar",
            ),
        )
    if mismatch == "digest":
        store.audio_path.write_bytes(b"tampered")

    await manager._process(job_id)

    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    assert FakeDownloader.calls == 1


@pytest.mark.asyncio
async def test_vault_write_crash_retry_reuses_exact_recorded_time(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")

    class CrashOnceWriter(FakeWriter):
        calls = 0

        def write(self, note, **kwargs) -> Path:
            path = super().write(note, **kwargs)
            type(self).calls += 1
            if type(self).calls == 1:
                raise RuntimeError("模拟 Vault 已写入但成功状态未落库")
            return path

    class FrontmatterOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            return (
                OrganizedNote(
                    title="恢复笔记",
                    category="Java",
                    markdown=(
                        "---\ntitle: 恢复笔记\ntags: [测试, 恢复, 时间]\n---\n"
                        "# 恢复笔记\n"
                    ),
                ),
                Usage(),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", FrontmatterOrganizer)
    manager.writer = CrashOnceWriter(tmp_path / "vault" / "Java" / "恢复笔记.md")
    try:
        await manager._process(job_id)
        parked = manager.db.get_job(job_id)
        recorded_at = parked["completed_at"]
        assert parked["status"] == "awaiting_confirmation"
        assert recorded_at

        with pytest.raises(RuntimeError, match="模拟 Vault"):
            await manager.commit(job_id)
        assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
        await manager.commit(job_id)

        succeeded = manager.db.get_job(job_id)
        saved = manager.writer.target.read_text(encoding="utf-8")
        expected_display = datetime.fromisoformat(recorded_at).astimezone().strftime(
            "%Y-%m-%d %H:%M"
        )
        assert succeeded["status"] == "succeeded"
        assert succeeded["completed_at"] == recorded_at
        assert f'录入时间: "{expected_display}"' in saved
    finally:
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_two_processors_claim_same_job_only_once(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")
    second = JobManager(
        manager.db,
        jobs_root=manager.jobs_root,
        vault_path=tmp_path / "vault",
    )
    second.downloader = manager.downloader
    second.writer = manager.writer

    await asyncio.gather(manager._process(job_id), second._process(job_id))

    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    assert FakeOrganizer.calls == 1


@pytest.mark.asyncio
async def test_concurrent_same_video_runs_paid_stages_once(tmp_path: Path) -> None:
    root = tmp_path / "jobs"
    database = make_database(tmp_path)
    for job_id in ("one", "two"):
        work = root / job_id
        work.mkdir(parents=True)
        seed_job(
            database,
            job_id,
            f"https://v.douyin.com/{job_id}",
            str(work),
        )
    manager = JobManager(
        database,
        jobs_root=root,
        vault_path=tmp_path / "vault",
    )
    manager.writer = FakeWriter(tmp_path / "vault" / "Java" / "恢复笔记.md")
    both_downloaded = asyncio.Event()
    download_count = 0

    class SameVideoDownloader:
        async def download(self, source_url: str, work_dir: Path):
            nonlocal download_count
            download_count += 1
            audio = work_dir / "audio.mp3"
            audio.write_bytes(b"audio")
            if download_count == 2:
                both_downloaded.set()
            await both_downloaded.wait()
            return (
                VideoMetadata(
                    source_url=source_url,
                    canonical_url="https://www.douyin.com/video/same",
                    title="同一视频",
                    video_id="same",
                ),
                audio,
            )

    manager.downloader = SameVideoDownloader()
    await asyncio.gather(manager._process("one"), manager._process("two"))

    jobs = [database.get_job(job_id) for job_id in ("one", "two")]
    assert {job["status"] for job in jobs} == {"awaiting_confirmation", "cancelled"}
    assert FakeClient.transcribe_calls == 1
    assert FakeOrganizer.calls == 1


@pytest.mark.asyncio
async def test_duplicate_cancel_survives_process_cancellation(
    tmp_path: Path, monkeypatch
) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_job(
        manager.db,
        "earlier", "https://v.douyin.com/earlier", str(manager.jobs_root / "earlier")
    )
    earlier_note = tmp_path / "earlier.md"
    earlier_note.write_text("# earlier\n", encoding="utf-8")
    manager.db.update_job("earlier", status="succeeded", video_id="dup-video", final_path=str(earlier_note))

    class DuplicateVideoDownloader:
        async def download(self, source_url: str, work_dir: Path):
            audio = work_dir / "audio.mp3"
            audio.write_bytes(b"audio")
            return (
                VideoMetadata(
                    source_url=source_url,
                    canonical_url="https://www.douyin.com/video/dup-video",
                    title="重复视频",
                    video_id="dup-video",
                ),
                audio,
            )

    manager.downloader = DuplicateVideoDownloader()

    original_cleanup = manager.cleanup.remove_work_dir
    cleanup_started = threading.Event()
    release_cleanup = threading.Event()

    def blocking_cleanup(path: Path) -> None:
        cleanup_started.set()
        assert release_cleanup.wait(10)
        original_cleanup(path)

    monkeypatch.setattr(manager.cleanup, "remove_work_dir", blocking_cleanup)

    task = asyncio.create_task(manager._process(job_id))
    try:
        for _ in range(2000):
            if cleanup_started.is_set():
                break
            await asyncio.sleep(0.005)
        assert cleanup_started.is_set(), "下载后的重复判定未进入清理分支"
        task.cancel()
        # 让取消在 await_cancellation_safe 的屏蔽等待处投递并被吞掉
        await asyncio.sleep(0.01)
        release_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release_cleanup.set()

    job = manager.db.get_job(job_id)
    assert job["status"] == "cancelled"
    assert job["cleanup_pending"] == 0
    assert job["stage"] == "已跳过同一视频的重复链接"
    assert job["details"]["duplicate_of"] == "earlier"
    assert job["details"]["temp_cleaned"] is True
    assert not work.exists()
    assert FakeClient.transcribe_calls == 0


@pytest.mark.asyncio
async def test_retry_and_cleanup_reject_work_dir_outside_jobs_root(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    outside = tmp_path / "outside" / "job-1"
    seed_job(database, "job-1", "https://v.douyin.com/job", str(outside))
    database.update_job("job-1", status="failed")
    manager = JobManager(database, jobs_root=tmp_path / "jobs")

    with pytest.raises(ValueError, match="越出"):
        await manager.retry("job-1")
    assert not outside.exists()

    outside.mkdir(parents=True)
    marker = outside / "keep"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="越出"):
        await manager.cleanup.cleanup_failed("job-1")
    assert marker.is_file()


@pytest.mark.asyncio
async def test_invalid_analysis_response_is_saved_only_in_the_job_checkpoint(
    tmp_path: Path, monkeypatch
) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")

    class InvalidAnalysisOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            raise AnalysisParseError("分析 JSON 无法解析", '{"未完成":')

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", InvalidAnalysisOrganizer)

    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "failed"
    assert job["error"] == "分析 JSON 无法解析"
    assert (work / "analysis.response.txt").read_text(encoding="utf-8") == '{"未完成":'


@pytest.mark.asyncio
async def test_analysis_failure_keeps_latest_stage_and_token_usage(
    tmp_path: Path, monkeypatch
) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")

    class AnalysisFailureOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, _metadata, _transcript, progress, **_kwargs):
            await progress(
                "分析字幕与核实需求",
                58,
                {"input_tokens": 19, "output_tokens": 7},
            )
            raise AnalysisParseError("字幕原句无法对齐", '{"content_units":[]}')

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", AnalysisFailureOrganizer)

    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "failed"
    assert job["stage"] == "分析字幕与核实需求"
    assert job["progress"] == 58
    assert job["input_tokens"] == 19
    assert job["output_tokens"] == 7


@pytest.mark.asyncio
async def test_quality_warning_note_is_written_as_succeeded(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")

    class WarningOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            return (
                OrganizedNote(
                    title="恢复笔记",
                    category="Java",
                    markdown="# 恢复笔记\n",
                    unresolved=["重要证据局限：关键事实尚未核实"],
                ),
                Usage(),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", WarningOrganizer)

    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "awaiting_confirmation"
    assert job["details"]["unresolved"] == ["重要证据局限：关键事实尚未核实"]
    await manager.commit(job_id)
    job = manager.db.get_job(job_id)
    assert job["status"] == "succeeded"
    assert job["stage"] == "已完成（含质量提示）"
    assert job["details"]["unresolved"] == ["重要证据局限：关键事实尚未核实"]


@pytest.mark.asyncio
async def test_asr_task_id_is_reused_after_restart(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    source_url = manager.db.get_job(job_id)["source_url"]
    store = JobCheckpointStore(manager.jobs_root, work, expected_job_id=job_id)
    store.audio_path.write_bytes(b"audio")
    store.save_download(
        source_url,
        VideoMetadata(
            source_url=source_url,
            canonical_url=source_url,
            title="标题",
            video_id="asr-resume",
        ),
    )
    manager.db.update_job(job_id, details_json={"asr_task_id": "cloud-task-123"})

    await manager._process(job_id)

    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    assert FakeDownloader.calls == 0
    assert FakeClient.existing_task_ids == ["cloud-task-123"]


@pytest.mark.asyncio
async def test_forced_redownload_clears_stale_asr_task_id(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    source_url = manager.db.get_job(job_id)["source_url"]
    store = JobCheckpointStore(manager.jobs_root, work, expected_job_id=job_id)
    store.audio_path.write_bytes(b"stale-audio")
    store.mark_download_started(source_url)
    manager.db.update_job(job_id, details_json={"asr_task_id": "stale-cloud-task"})

    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "awaiting_confirmation"
    assert FakeDownloader.calls == 1
    assert FakeClient.existing_task_ids == [None]
    assert "asr_task_id" not in job["details"]


@pytest.mark.asyncio
async def test_startup_cleans_succeeded_residual_directory(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    (work / "residual.bin").write_bytes(b"residual")
    manager.db.update_job(job_id, status="succeeded", cleanup_pending=1)

    await manager.cleanup.cleanup_succeeded_residuals()

    job = manager.db.get_job(job_id)
    assert not work.exists()
    assert job["status"] == "succeeded"
    assert job["cleanup_pending"] == 0
    assert job["cleanup_error"] == ""


def _mark_stale_duplicate(manager: JobManager, job_id: str) -> None:
    with sqlite3.connect(manager.db.path) as connection:
        connection.execute(
            "UPDATE jobs SET created_at=? WHERE id=?",
            ("2020-01-01T00:00:00+00:00", job_id),
        )


@pytest.mark.asyncio
async def test_startup_cleans_stale_duplicate_residual_directory(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    (work / "residual.bin").write_bytes(b"residual")
    manager.db.update_job(
        job_id,
        status="cancelled",
        stage="已跳过同一视频的重复链接",
        cleanup_pending=1,
        details_json={"duplicate_of": "winner"},
    )
    _mark_stale_duplicate(manager, job_id)

    await manager.cleanup.cleanup_stale_duplicate_residuals()

    job = manager.db.get_job(job_id)
    assert not work.exists()
    assert job["status"] == "cancelled"
    assert job["stage"] == "已跳过同一视频的重复链接"
    assert job["cleanup_pending"] == 0
    assert job["cleanup_error"] == ""
    assert job["details"]["temp_cleaned"] is True


@pytest.mark.asyncio
async def test_startup_cleanup_skips_today_duplicate_residual(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    (work / "residual.bin").write_bytes(b"residual")
    manager.db.update_job(
        job_id,
        status="cancelled",
        stage="已跳过同一视频的重复链接",
        cleanup_pending=1,
        details_json={"duplicate_of": "winner"},
    )

    await manager.cleanup.cleanup_stale_duplicate_residuals()

    job = manager.db.get_job(job_id)
    assert work.exists()
    assert job["cleanup_pending"] == 1


@pytest.mark.asyncio
async def test_startup_cleanup_skips_user_cancelled_job(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    (work / "residual.bin").write_bytes(b"residual")
    manager.db.update_job(
        job_id, status="cancelled", stage="已取消", cleanup_pending=1
    )
    _mark_stale_duplicate(manager, job_id)

    await manager.cleanup.cleanup_stale_duplicate_residuals()

    job = manager.db.get_job(job_id)
    assert work.exists()
    assert job["cleanup_pending"] == 1


@pytest.mark.asyncio
async def test_startup_cleanup_marks_pending_on_cleanup_failure(
    tmp_path: Path, monkeypatch
) -> None:
    manager, job_id, work = make_job(tmp_path)
    (work / "residual.bin").write_bytes(b"residual")
    manager.db.update_job(
        job_id,
        status="cancelled",
        stage="已跳过同一视频的重复链接",
        cleanup_pending=1,
        details_json={"duplicate_of": "winner"},
    )
    _mark_stale_duplicate(manager, job_id)

    def fail_cleanup(_work_dir: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(manager.cleanup, "remove_work_dir", fail_cleanup)

    await manager.cleanup.cleanup_stale_duplicate_residuals()

    job = manager.db.get_job(job_id)
    assert work.exists()
    assert job["cleanup_pending"] == 1
    assert "disk full" in job["cleanup_error"]


@pytest.mark.asyncio
async def test_startup_cleanup_marks_clean_when_directory_missing(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    work.rmdir()
    manager.db.update_job(
        job_id,
        status="cancelled",
        stage="已跳过同一视频的重复链接",
        cleanup_pending=1,
        details_json={"duplicate_of": "winner"},
    )
    _mark_stale_duplicate(manager, job_id)

    await manager.cleanup.cleanup_stale_duplicate_residuals()

    job = manager.db.get_job(job_id)
    assert job["cleanup_pending"] == 0
    assert job["cleanup_error"] == ""


@pytest.mark.asyncio
async def test_startup_cleanup_rejects_work_dir_outside_jobs_root(tmp_path: Path) -> None:
    manager, job_id, _work = make_job(tmp_path)
    outside = tmp_path / "outside" / job_id
    outside.mkdir(parents=True)
    (outside / "residual.bin").write_bytes(b"residual")
    with sqlite3.connect(manager.db.path) as connection:
        connection.execute(
            "UPDATE jobs SET status='cancelled', stage='已跳过同一视频的重复链接', "
            "cleanup_pending=1, temp_dir=?, created_at=?, details_json=? WHERE id=?",
            (
                str(outside),
                "2020-01-01T00:00:00+00:00",
                json.dumps({"duplicate_of": "winner"}),
                job_id,
            ),
        )

    await manager.cleanup.cleanup_stale_duplicate_residuals()

    job = manager.db.get_job(job_id)
    assert outside.exists()
    assert job["cleanup_pending"] == 1
    assert job["cleanup_error"]


@pytest.mark.asyncio
async def test_retry_passes_persisted_search_budget_to_organizer(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")
    manager.db.update_job(job_id, search_count=3)

    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert FakeOrganizer.initial_search_attempts == 3
    assert job["search_count"] == 3


@pytest.mark.asyncio
async def test_search_budget_survives_failure_and_retry(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")

    class RetryBudgetOrganizer:
        calls = 0
        initial_attempts: list[int] = []

        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(
            self, _metadata, _transcript, progress, *, initial_search_attempts=0, **_kwargs
        ):
            type(self).calls += 1
            type(self).initial_attempts.append(initial_search_attempts)
            if type(self).calls == 1:
                for attempt in range(1, 4):
                    await progress(f"联网核实 {attempt}/3", 60 + attempt, {"search_count": attempt})
                raise RuntimeError("搜索后生成失败")
            return (
                OrganizedNote(title="恢复笔记", category="Java", markdown="# 恢复笔记\n"),
                Usage(search_rounds=initial_search_attempts),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", RetryBudgetOrganizer)

    await manager._process(job_id)
    first = manager.db.get_job(job_id)
    assert first["status"] == "failed"
    assert first["search_count"] == 3

    await manager.retry(job_id)
    await manager._process(job_id)

    final = manager.db.get_job(job_id)
    assert RetryBudgetOrganizer.initial_attempts == [0, 3]
    assert final["status"] == "awaiting_confirmation"
    assert final["search_count"] == 3


@pytest.mark.asyncio
async def test_cancel_queued_and_clean_failed_job(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    cancelled = await manager.cancel(job_id)
    assert cancelled["status"] == "cancelled"
    (work / "partial.bin").write_bytes(b"partial")
    cleaned = await manager.cleanup.cleanup_failed(job_id)
    assert not work.exists()
    assert cleaned["cleanup_pending"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("queued", "已在处理中"),
        ("downloading", "已在处理中"),
        ("transcribing", "已在处理中"),
        ("analyzing", "已在处理中"),
        ("verifying", "已在处理中"),
        ("organizing", "已在处理中"),
        ("awaiting_confirmation", "等待确认写入"),
        ("succeeded", "已成功完成"),
        ("cancelled", "请重新提交链接"),
    ],
)
async def test_retry_rejects_active_or_finished_jobs_with_specific_messages(
    tmp_path: Path, status: str, expected: str
) -> None:
    manager, job_id, _ = make_job(tmp_path)
    manager.db.update_job(job_id, status=status)

    with pytest.raises(ValueError, match=expected):
        await manager.retry(job_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("downloading", "已开始处理"),
        ("transcribing", "已开始处理"),
        ("analyzing", "已开始处理"),
        ("verifying", "已开始处理"),
        ("organizing", "已开始处理"),
        ("awaiting_confirmation", "放弃草稿"),
        ("succeeded", "已成功完成"),
        ("failed", "已处理完毕"),
        ("needs_action", "已处理完毕"),
        ("cancelled", "任务已取消"),
    ],
)
async def test_cancel_rejects_started_or_finished_jobs_with_specific_messages(
    tmp_path: Path, status: str, expected: str
) -> None:
    manager, job_id, _ = make_job(tmp_path)
    manager.db.update_job(job_id, status=status)

    with pytest.raises(ValueError, match=expected):
        await manager.cancel(job_id)


@pytest.mark.asyncio
async def test_retry_race_reports_stale_status_message(
    tmp_path: Path, monkeypatch
) -> None:
    manager, job_id, _ = make_job(tmp_path)
    manager.db.update_job(job_id, status="failed")
    monkeypatch.setattr(manager.db, "claim_job_retry", lambda *_args, **_kwargs: None)

    with pytest.raises(ValueError, match="已变化"):
        await manager.retry(job_id)


@pytest.mark.asyncio
async def test_cancel_race_reports_started_message(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, _ = make_job(tmp_path)
    monkeypatch.setattr(
        manager.db, "update_job_if_status", lambda *_args, **_kwargs: None
    )

    with pytest.raises(ValueError, match="已开始处理"):
        await manager.cancel(job_id)


@pytest.mark.asyncio
async def test_delete_cancelled_job_cleans_then_hides_and_allows_resubmit(
    tmp_path: Path,
) -> None:
    manager, job_id, work = make_job(tmp_path)
    source = manager.db.get_job(job_id)["source_url"]
    await manager.queue.put(job_id)
    cancelled = await manager.cancel(job_id)
    assert cancelled["status"] == "cancelled"
    leftover = work / "partial.bin"
    leftover.write_bytes(b"partial")
    events = manager.broker.subscribe()

    deleted = await manager.cleanup.delete(job_id)

    assert deleted["status"] == "cancelled"
    assert deleted["deleted_at"]
    assert deleted["cleanup_pending"] == 0
    assert deleted["details"]["temp_cleaned"] is True
    assert not work.exists()
    assert manager.db.list_jobs(view="current") == []
    stored = manager.db.get_job(job_id)
    assert stored["deleted_at"] == deleted["deleted_at"]
    payloads = []
    while not events.empty():
        payloads.append(events.get_nowait())
    assert any(event.get("type") == "reset" for event in payloads)
    assert all(event.get("type") != "job" for event in payloads)

    await manager._process(job_id)
    assert manager.db.get_job(job_id)["deleted_at"] == deleted["deleted_at"]
    created, duplicate = manager.db.create_job_if_available(
        "again", source, str(manager.jobs_root / "again")
    )
    assert created is not None
    assert duplicate is None

    again = await manager.cleanup.delete(job_id)
    assert again["deleted_at"] == deleted["deleted_at"]


@pytest.mark.asyncio
async def test_delete_cancelled_job_succeeds_when_work_dir_already_gone(
    tmp_path: Path,
) -> None:
    manager, job_id, work = make_job(tmp_path)
    await manager.cancel(job_id)
    shutil.rmtree(work)
    assert not work.exists()

    deleted = await manager.cleanup.delete(job_id)

    assert deleted["deleted_at"]
    assert not work.exists()
    assert manager.db.list_jobs(view="current") == []


@pytest.mark.asyncio
async def test_delete_cancelled_job_keeps_record_when_cleanup_fails(
    tmp_path: Path, monkeypatch
) -> None:
    manager, job_id, work = make_job(tmp_path)
    await manager.cancel(job_id)
    leftover = work / "partial.bin"
    leftover.write_bytes(b"partial")
    original_cleanup = manager.cleanup.remove_work_dir

    monkeypatch.setattr(manager.cleanup, "remove_work_dir", cleanup_raises_busy)
    with pytest.raises(ValueError, match="临时文件清理失败：目录正被占用"):
        await manager.cleanup.delete(job_id)

    visible = manager.db.get_job(job_id)
    assert visible["status"] == "cancelled"
    assert visible["deleted_at"] == ""
    assert visible["cleanup_pending"] == 1
    assert visible["cleanup_error"] == "目录正被占用"
    assert leftover.is_file()
    assert [
        job["id"] for job in manager.db.list_jobs(view="current")
    ] == [job_id]

    monkeypatch.setattr(manager.cleanup, "remove_work_dir", original_cleanup)
    deleted = await manager.cleanup.delete(job_id)
    assert deleted["deleted_at"]
    assert not work.exists()
    assert manager.db.list_jobs(view="current") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("queued", "请先取消再删除"),
        ("downloading", "正在处理"),
        ("transcribing", "正在处理"),
        ("analyzing", "正在处理"),
        ("verifying", "正在处理"),
        ("organizing", "正在处理"),
        ("awaiting_confirmation", "放弃草稿"),
        ("needs_action", "清理临时文件"),
    ],
)
async def test_delete_rejects_active_needs_action_and_draft_jobs(
    tmp_path: Path, status: str, expected: str
) -> None:
    manager, job_id, work = make_job(tmp_path)
    manager.db.update_job(job_id, status=status)
    marker = work / "keep.bin"
    marker.write_bytes(b"keep")

    with pytest.raises(ValueError, match=expected):
        await manager.cleanup.delete(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == status
    assert job["deleted_at"] == ""
    assert marker.is_file()


@pytest.mark.asyncio
async def test_delete_succeeded_history_keeps_note_and_still_blocks_duplicate(
    tmp_path: Path,
) -> None:
    manager, job_id, work = make_job(tmp_path)
    source = manager.db.get_job(job_id)["source_url"]
    note = tmp_path / "vault" / "Java" / "保留笔记.md"
    note.parent.mkdir(parents=True)
    note.write_text("# 保留笔记\n", encoding="utf-8")
    manager.db.update_job(
        job_id,
        status="succeeded",
        completed_at="2026-08-09T10:00:00+00:00",
        final_path=str(note),
    )
    today_start = "2026-08-10T00:00:00+00:00"
    assert [
        job["id"]
        for job in manager.db.list_jobs(view="history", today_start=today_start)
    ] == [job_id]
    events = manager.broker.subscribe()
    cleaned: list[Path] = []
    original_cleanup = manager.cleanup.remove_work_dir

    def track_cleanup(path: Path) -> None:
        cleaned.append(path)
        original_cleanup(path)

    manager.cleanup.remove_work_dir = track_cleanup

    deleted = await manager.cleanup.delete(job_id)

    assert deleted["status"] == "succeeded"
    assert deleted["deleted_at"]
    assert note.exists()
    assert cleaned == []
    assert manager.db.list_jobs(view="history", today_start=today_start) == []
    payloads = []
    while not events.empty():
        payloads.append(events.get_nowait())
    assert all(event.get("type") != "reset" for event in payloads)
    created, duplicate = manager.db.create_job_if_available(
        "again", source, str(manager.jobs_root / "again")
    )
    assert created is None
    assert duplicate is not None and duplicate["id"] == job_id


@pytest.mark.asyncio
async def test_delete_cancelled_is_blocked_by_in_flight_cleanup_claim(
    tmp_path: Path, monkeypatch
) -> None:
    manager, job_id, work = make_job(tmp_path)
    await manager.cancel(job_id)
    (work / "partial.bin").write_bytes(b"partial")
    other = JobManager(
        Database(manager.db.path),
        jobs_root=manager.jobs_root,
        vault_path=tmp_path / "vault",
    )
    cleanup_started = threading.Event()
    allow_cleanup = threading.Event()
    original_cleanup = manager.cleanup.remove_work_dir

    def blocked_cleanup(path: Path) -> None:
        cleanup_started.set()
        assert allow_cleanup.wait(timeout=2)
        original_cleanup(path)

    monkeypatch.setattr(manager.cleanup, "remove_work_dir", blocked_cleanup)
    cleanup_task = asyncio.create_task(manager.cleanup.cleanup_failed(job_id))
    assert await asyncio.to_thread(cleanup_started.wait, 1)

    with pytest.raises(ValueError, match="正在清理"):
        await other.cleanup.delete(job_id)
    assert manager.db.get_job(job_id)["deleted_at"] == ""
    assert work.exists()

    allow_cleanup.set()
    cleaned = await asyncio.wait_for(cleanup_task, timeout=2)
    assert cleaned["cleanup_pending"] == 0
    deleted = await other.cleanup.delete(job_id)
    assert deleted["deleted_at"]
    assert not work.exists()
    assert manager.db.list_jobs(view="current") == []


@pytest.mark.asyncio
async def test_start_fails_queued_job_with_work_dir_outside_jobs_root(
    tmp_path: Path,
) -> None:
    root = tmp_path / "jobs"
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "待归类").mkdir()
    database = make_database(tmp_path)
    seed_job(
        database,
        "job-bad",
        "https://v.douyin.com/bad",
        str(tmp_path / "outside" / "job-bad"),
    )
    manager = JobManager(
        database,
        jobs_root=root,
        vault_path=vault,
    )

    try:
        await manager.start()
        job = database.get_job("job-bad")
        assert job["status"] == "failed"
        assert "越出" in job["error"]
        assert manager.queue.empty()
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_batch_submission_skips_duplicate_without_blocking_new_url(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    seed_job(database, "existing", "https://v.douyin.com/same", str(tmp_path / "existing"))
    existing_note = tmp_path / "existing.md"
    existing_note.write_text("# existing\n", encoding="utf-8")
    database.update_job("existing", status="succeeded", final_path=str(existing_note))
    manager = JobManager(database, jobs_root=tmp_path / "jobs")

    jobs, skipped, failed = await manager.create_jobs(
        ["https://v.douyin.com/same", "https://v.douyin.com/new"]
    )

    assert len(jobs) == 1
    assert jobs[0]["source_url"] == "https://v.douyin.com/new"
    assert len(skipped) == 1
    assert failed == []


@pytest.mark.asyncio
async def test_batch_duplicate_path_survives_rmdir_failure(
    tmp_path: Path, monkeypatch
) -> None:
    database = make_database(tmp_path)
    seed_job(
        database,
        "existing", "https://v.douyin.com/same", str(tmp_path / "existing")
    )
    existing_note = tmp_path / "existing.md"
    existing_note.write_text("# existing\n", encoding="utf-8")
    database.update_job("existing", status="succeeded", final_path=str(existing_note))
    manager = JobManager(database, jobs_root=tmp_path / "jobs")
    jobs_root = manager.jobs_root
    original_rmdir = Path.rmdir

    def failing_rmdir(path: Path) -> None:
        if path.parent == jobs_root:
            raise OSError("目录被占用，无法删除")
        original_rmdir(path)

    monkeypatch.setattr(Path, "rmdir", failing_rmdir)

    jobs, skipped, failed = await manager.create_jobs(["https://v.douyin.com/same"])

    assert jobs == []
    assert len(skipped) == 1
    assert "已跳过" in skipped[0]["reason"]
    assert failed == []


@pytest.mark.asyncio
async def test_batch_submission_records_per_url_failure_and_continues(
    tmp_path: Path, monkeypatch
) -> None:
    database = make_database(tmp_path)
    manager = JobManager(database, jobs_root=tmp_path / "jobs")
    bad_url = "https://v.douyin.com/bad"
    original = manager.db.create_job_if_available
    bad_job_id: list[str] = []

    def fake_create(job_id: str, url: str, temp_dir: str):
        if url == bad_url:
            bad_job_id.append(job_id)
            raise sqlite3.OperationalError("database is locked")
        return original(job_id, url, temp_dir)

    monkeypatch.setattr(manager.db, "create_job_if_available", fake_create)

    jobs, skipped, failed = await manager.create_jobs(
        [bad_url, "https://v.douyin.com/good"]
    )

    assert len(jobs) == 1
    assert jobs[0]["source_url"] == "https://v.douyin.com/good"
    assert skipped == []
    assert failed == [{"url": bad_url, "reason": "database is locked"}]
    assert bad_job_id
    assert not (manager.jobs_root / bad_job_id[0]).exists()


@pytest.mark.asyncio
async def test_batch_submission_rejects_duplicate_links_in_same_batch(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    manager = JobManager(database, jobs_root=tmp_path / "jobs")

    with pytest.raises(ValueError, match="重复"):
        await manager.create_jobs(
            ["https://v.douyin.com/dup", "https://v.douyin.com/dup"]
        )


@pytest.mark.asyncio
async def test_research_checkpoint_survives_render_failure_and_retry(
    tmp_path: Path, monkeypatch
) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")

    class CheckpointingOrganizer:
        calls = 0
        restored_evidence = 0

        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(
            self,
            _metadata,
            _transcript,
            _progress,
            *,
            initial_analysis=None,
            initial_evidence=None,
            initial_usage=None,
            checkpoint=None,
            **_kwargs,
        ):
            type(self).calls += 1
            if type(self).calls == 1:
                analysis = Analysis("标题", "Java", "观点型")
                evidence = [
                    Evidence(
                        query="核实项",
                        reason="关键事实",
                        summary="已由官方确认",
                        sources=[SearchSource("官方", "https://official.example/doc")],
                        status="verified",
                        confidence="high",
                    )
                ]
                usage = Usage(input_tokens=120, output_tokens=30, search_rounds=1)
                await checkpoint(analysis, evidence, usage)
                raise RuntimeError("最终生成失败")
            type(self).restored_evidence = len(initial_evidence or [])
            return (
                OrganizedNote(title="恢复笔记", category="Java", markdown="# 恢复笔记\n"),
                initial_usage,
                initial_analysis,
                initial_evidence,
            )

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", CheckpointingOrganizer)
    await manager._process(job_id)
    failed = manager.db.get_job(job_id)
    assert failed["status"] == "failed"
    assert failed["search_count"] == 1
    assert failed["input_tokens"] == 120

    await manager.retry(job_id)
    await manager._process(job_id)
    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    assert CheckpointingOrganizer.restored_evidence == 1


@pytest.mark.asyncio
async def test_retry_reuses_failed_markdown_draft_without_regenerating(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")

    class DraftCheckpointingOrganizer:
        calls = 0
        restored_draft = ""

        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, initial_markdown=None, draft_checkpoint=None, **_kwargs):
            type(self).calls += 1
            if initial_markdown is None:
                await draft_checkpoint("---\ntitle: 草稿\n---\n# 草稿\n")
                raise QualityGateError("整理结果未通过验收：缺少标签")
            type(self).restored_draft = initial_markdown
            return (
                OrganizedNote(title="恢复笔记", category="Java", markdown="# 恢复笔记\n"),
                Usage(),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", DraftCheckpointingOrganizer)
    await manager._process(job_id)
    assert manager.db.get_job(job_id)["status"] == "needs_action"
    assert (work / "organized.draft.md").is_file()

    await manager.retry(job_id)
    await manager._process(job_id)

    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    assert DraftCheckpointingOrganizer.restored_draft.startswith("---\ntitle: 草稿")


def test_job_listing_keeps_active_jobs_first_then_sorts_by_completed_time(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    for job_id in ("active", "older", "newer"):
        seed_job(database, job_id, f"https://v.douyin.com/{job_id}", str(tmp_path / job_id))
    database.update_job("older", status="succeeded", completed_at="2026-08-10T10:00:00+00:00")
    database.update_job("newer", status="succeeded", completed_at="2026-08-10T17:00:00+08:00")

    jobs = database.list_jobs(today_start="2026-08-10T00:00:00+00:00")

    assert [job["id"] for job in jobs] == ["active", "older", "newer"]


def test_local_today_start_preserves_local_timezone() -> None:
    local_timezone = timezone(timedelta(hours=8))

    start = datetime.fromisoformat(
        local_today_start(datetime(2026, 8, 11, 18, 30, tzinfo=local_timezone))
    )

    assert start == datetime(2026, 8, 11, tzinfo=local_timezone)


def test_job_views_share_today_successes_and_keep_older_successes_in_history(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    job_ids = (
        "history",
        "midnight",
        "today",
        "missing-completion",
        "failed",
        "needs-action",
        "active",
        "cancelled",
    )
    for job_id in job_ids:
        seed_job(database, job_id, f"https://v.douyin.com/{job_id}", str(tmp_path / job_id))

    database.update_job(
        "history", status="succeeded", completed_at="2026-08-10T15:59:59+00:00"
    )
    database.update_job(
        "midnight", status="succeeded", completed_at="2026-08-11T00:00:00+08:00"
    )
    database.update_job(
        "today", status="succeeded", completed_at="2026-08-10T16:00:01+00:00"
    )
    database.update_job("missing-completion", status="succeeded")
    with sqlite3.connect(database.path) as connection:
        connection.execute(
            "UPDATE jobs SET completed_at='', updated_at=? WHERE id='missing-completion'",
            ("2026-08-11T09:00:00+08:00",),
        )
    database.update_job("failed", status="failed")
    database.update_job("needs-action", status="needs_action")
    database.update_job("cancelled", status="cancelled")

    today_start = "2026-08-11T00:00:00+08:00"
    current = database.list_jobs(view="current", today_start=today_start)
    history = database.list_jobs(view="history", today_start=today_start)
    current_ids = {job["id"] for job in current}
    history_ids = {job["id"] for job in history}

    assert history_ids == {"history", "midnight", "today", "missing-completion"}
    assert "history" not in current_ids
    assert {"midnight", "today", "missing-completion"} <= current_ids
    assert current_ids & history_ids == {"midnight", "today", "missing-completion"}
    assert {"failed", "needs-action", "active", "cancelled"} <= current_ids


def _insert_duplicate_job(
    database: Database,
    tmp_path: Path,
    job_id: str,
    *,
    created_at: str,
    updated_at: str | None = None,
    details: dict | None = None,
) -> None:
    seed_job(
        database,
        job_id, f"https://v.douyin.com/{job_id}", str(tmp_path / job_id)
    )
    database.update_job(
        job_id,
        status="cancelled",
        stage="已跳过同一视频的重复链接",
        details_json=details if details is not None else {"duplicate_of": "winner"},
    )
    with sqlite3.connect(database.path) as connection:
        connection.execute(
            "UPDATE jobs SET created_at=?, updated_at=? WHERE id=?",
            (created_at, updated_at or created_at, job_id),
        )


def test_list_jobs_current_hides_stale_duplicate_and_keeps_today_duplicate(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    _insert_duplicate_job(
        database, tmp_path, "stale-dup", created_at="2026-08-10T10:00:00+00:00"
    )
    _insert_duplicate_job(
        database, tmp_path, "today-dup", created_at="2026-08-10T17:00:00+00:00"
    )

    today_start = "2026-08-11T00:00:00+08:00"
    current_ids = {
        job["id"] for job in database.list_jobs(view="current", today_start=today_start)
    }
    history_ids = {
        job["id"] for job in database.list_jobs(view="history", today_start=today_start)
    }

    assert current_ids == {"today-dup"}
    assert history_ids == set()


def test_list_jobs_duplicate_staleness_uses_created_at_not_updated_at(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    _insert_duplicate_job(
        database,
        tmp_path,
        "resurrected-dup",
        created_at="2026-08-10T10:00:00+00:00",
        updated_at="2026-08-11T02:00:00+08:00",
    )

    jobs = database.list_jobs(
        view="current", today_start="2026-08-11T00:00:00+08:00"
    )

    assert [job["id"] for job in jobs] == []


def test_list_jobs_current_keeps_user_cancelled_without_duplicate_of(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    _insert_duplicate_job(
        database,
        tmp_path,
        "user-cancelled",
        created_at="2026-08-10T10:00:00+00:00",
        details={},
    )

    jobs = database.list_jobs(
        view="current", today_start="2026-08-11T00:00:00+08:00"
    )

    assert [job["id"] for job in jobs] == ["user-cancelled"]


def test_list_jobs_current_keeps_stale_failed_and_needs_action(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    for job_id in ("failed", "needs-action"):
        seed_job(
            database,
            job_id, f"https://v.douyin.com/{job_id}", str(tmp_path / job_id)
        )
    database.update_job("failed", status="failed")
    database.update_job("needs-action", status="needs_action")
    with sqlite3.connect(database.path) as connection:
        connection.execute(
            "UPDATE jobs SET created_at=? WHERE id IN ('failed', 'needs-action')",
            ("2026-08-10T10:00:00+00:00",),
        )

    jobs = database.list_jobs(
        view="current", today_start="2026-08-11T00:00:00+08:00"
    )

    assert {job["id"] for job in jobs} == {"failed", "needs-action"}


def test_list_jobs_duplicate_with_unparseable_created_time_stays_visible(
    tmp_path: Path,
) -> None:
    database = make_database(tmp_path)
    _insert_duplicate_job(
        database, tmp_path, "undated-dup", created_at="not-a-timestamp"
    )

    jobs = database.list_jobs(
        view="current", today_start="2026-08-11T00:00:00+08:00"
    )

    assert [job["id"] for job in jobs] == ["undated-dup"]


@pytest.mark.parametrize("completed_at", ["", "not-a-timestamp"])
def test_history_listing_falls_back_when_completion_time_is_missing_or_invalid(
    tmp_path: Path, completed_at: str
) -> None:
    database = make_database(tmp_path)
    seed_job(database, "undated", "https://v.douyin.com/undated", str(tmp_path / "undated"))
    with sqlite3.connect(database.path) as connection:
        connection.execute(
            "UPDATE jobs SET status='succeeded', completed_at=?, updated_at=?, created_at=? "
            "WHERE id='undated'",
            (
                completed_at,
                "2026-08-10T15:59:59+00:00",
                "2026-08-10T15:00:00+00:00",
            ),
        )

    history = database.list_jobs(
        view="history", today_start="2026-08-11T00:00:00+08:00"
    )

    assert [job["id"] for job in history] == ["undated"]


def test_history_listing_sorts_by_completed_instant_then_id(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    for job_id in ("older", "tie-a", "tie-b"):
        seed_job(database, job_id, f"https://v.douyin.com/{job_id}", str(tmp_path / job_id))
    database.update_job(
        "older", status="succeeded", completed_at="2026-08-09T20:00:00+08:00"
    )
    database.update_job(
        "tie-a", status="succeeded", completed_at="2026-08-10T10:00:00+00:00"
    )
    database.update_job(
        "tie-b", status="succeeded", completed_at="2026-08-10T18:00:00+08:00"
    )

    jobs = database.list_jobs(
        view="history", today_start="2026-08-11T00:00:00+08:00"
    )

    assert [job["id"] for job in jobs] == ["tie-b", "tie-a", "older"]


def test_history_listing_returns_more_than_one_hundred_jobs(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    for index in range(101):
        job_id = f"history-{index:03d}"
        seed_job(database, job_id, f"https://v.douyin.com/{job_id}", str(tmp_path / job_id))
        database.update_job(
            job_id,
            status="succeeded",
            completed_at=f"2026-08-10T10:{index % 60:02d}:00+08:00",
        )

    jobs = database.list_jobs(
        view="history", today_start="2026-08-11T00:00:00+08:00"
    )

    assert len(jobs) == 101


@pytest.mark.parametrize("stored_digest", [None, "incorrect"])
def test_organized_checkpoint_requires_matching_digest(tmp_path: Path, stored_digest: str | None) -> None:
    markdown = tmp_path / "organized.md"
    result = tmp_path / "organized.result.json"
    save_organized_checkpoint(
        markdown, result, OrganizedNote("笔记", "Java", "# 笔记\n"), Usage(), Analysis("笔记", "Java", "知识讲解")
    )
    payload = json.loads(result.read_text(encoding="utf-8"))
    if stored_digest is None:
        del payload["markdown_sha256"]
    else:
        payload["markdown_sha256"] = stored_digest
    result.write_text(json.dumps(payload), encoding="utf-8")

    assert load_organized_checkpoint(markdown, result) is None


@pytest.mark.asyncio
async def test_stage_timings_separate_analysis_search_and_render(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")
    updates: list[tuple[str | None, str | None]] = []
    original_update = manager._update

    async def recording_update(recording_job_id: str, **fields):
        if "status" in fields or "stage" in fields:
            updates.append((fields.get("status"), fields.get("stage")))
        return await original_update(recording_job_id, **fields)

    monkeypatch.setattr(manager, "_update", recording_update)

    class TimedOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(
            self, _metadata, _transcript, progress, *, initial_search_attempts=0, **_kwargs
        ):
            await progress("分析字幕与核实需求", 58, {})
            await progress("联网核实 1/3", 64, {"search_count": 1})
            await progress("按 Skill 生成知识文章", 84, {"search_count": 1})
            return (
                OrganizedNote(title="恢复笔记", category="Java", markdown="# 恢复笔记\n"),
                Usage(search_rounds=1),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", TimedOrganizer)
    await manager._process(job_id)

    timings = manager.db.get_job(job_id)["details"]["stage_timings"]
    assert {"analysis", "search", "render", "organize"}.issubset(timings)
    assert ("analyzing", "分析字幕与核实需求") in updates
    assert ("verifying", "联网核实 1/3") in updates
    assert ("organizing", "按 Skill 生成知识文章") in updates


@pytest.mark.asyncio
async def test_process_parks_draft_without_writing_vault(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "awaiting_confirmation"
    assert job["stage"] == "确认写入草稿"
    assert job["progress"] == 96
    assert job["final_path"] == ""
    assert job["target_path"]
    assert job["details"]["draft_title"] == "恢复笔记"
    assert work.exists()
    assert not manager.writer.target.exists()
    draft = await manager.draft(job_id)
    assert draft["title"] == "恢复笔记"
    assert draft["category"] == "Java"
    assert draft["markdown"].startswith("# 恢复笔记") or "恢复笔记" in draft["markdown"]


@pytest.mark.asyncio
async def test_commit_writes_vault_and_discard_leaves_no_file(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    await manager._process(job_id)
    committed = await manager.commit(job_id)

    assert committed["status"] == "succeeded"
    assert manager.writer.target.is_file()
    assert committed["final_path"] == str(manager.writer.target)
    assert not work.exists()

    manager, other_id, other_work = make_job(tmp_path / "second")
    await manager._process(other_id)
    assert not manager.writer.target.exists()
    discarded = await manager.discard(other_id)
    assert discarded["status"] == "cancelled"
    assert discarded["stage"] == "已放弃草稿"
    assert discarded["final_path"] == ""
    assert not manager.writer.target.exists()
    assert not other_work.exists()


@pytest.mark.asyncio
async def test_commit_with_new_title_changes_filename(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)

    class TitleWriter(VaultWriter):
        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.root = root

        def target_for(self, note) -> Path:
            return self.root / "Java" / f"{note.title}.md"

        def write(self, note, **_kwargs) -> Path:
            path = self.target_for(note)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(note.markdown, encoding="utf-8")
            return path

    manager.writer = TitleWriter(tmp_path / "vault")
    await manager._process(job_id)
    await manager.commit(job_id, title="改过的标题")

    job = manager.db.get_job(job_id)
    expected = tmp_path / "vault" / "Java" / "改过的标题.md"
    assert job["status"] == "succeeded"
    assert Path(job["final_path"]) == expected
    assert expected.is_file()
    assert not (tmp_path / "vault" / "Java" / "恢复笔记.md").exists()
    assert not work.exists()


def test_apply_draft_edits_ignores_placeholder_title() -> None:
    note = OrganizedNote(
        title="整理后的笔记标题",
        category="Java",
        markdown="---\ntitle: 整理后的笔记标题\n---\n# 整理后的笔记标题\n",
    )
    edited = JobManager._apply_draft_edits(
        note, title="等待获取视频标题", category=None
    )
    assert edited.title == "整理后的笔记标题"
    assert "等待获取视频标题" not in edited.markdown


def test_repair_placeholder_title_uses_body_original_title() -> None:
    note = OrganizedNote(
        title="等待获取视频标题",
        category="Java",
        markdown=(
            "---\ntitle: 等待获取视频标题\ntags: [人工智能, 工作流, 知识管理]\n"
            "source: https://v.douyin.com/a/\n"
            'evidence: [{"title": "官方文档", "site": "docs.python.org",'
            ' "status": "verified"}]\n'
            "---\n# 等待获取视频标题\n\n原视频标题：示例视频：新手常见的五个误区\n\n正文。\n"
        ),
    )
    repaired = JobManager._repair_placeholder_title(
        note,
        {
            "source_url": "https://v.douyin.com/a/",
            "canonical_url": "https://www.douyin.com/video/123",
            "title": "",
        },
    )
    assert repaired.title == "示例视频：新手常见的五个误区"
    assert "等待获取视频标题" not in repaired.markdown
    frontmatter = __import__("yaml").safe_load(repaired.markdown.split("---", 2)[1])
    assert frontmatter["evidence"] == ["官方文档（docs.python.org，已核实）"]


def test_repair_placeholder_title_uses_job_video_title() -> None:
    note = OrganizedNote(
        title="等待获取视频标题",
        category="Java",
        markdown=(
            "---\ntitle: 等待获取视频标题\ntags: [人工智能, 工作流, 知识管理]\n"
            "source: https://v.douyin.com/a/\n---\n# 等待获取视频标题\n\n正文。\n"
        ),
    )
    repaired = JobManager._repair_placeholder_title(
        note,
        {
            "source_url": "https://v.douyin.com/a/",
            "canonical_url": "https://www.douyin.com/video/123",
            "title": "示例视频：新手常见的五个误区",
        },
    )
    assert repaired.title == "示例视频：新手常见的五个误区"
    assert "等待获取视频标题" not in repaired.markdown
    assert "# 示例视频：新手常见的五个误区" in repaired.markdown


@pytest.mark.asyncio
async def test_commit_collision_keeps_awaiting_confirmation(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)

    class CollisionWriter(FakeWriter):
        def write(self, note, **_kwargs) -> Path:
            raise FileCollisionError(f"同名笔记已存在且内容不同：{self.target}")

    manager.writer = CollisionWriter(tmp_path / "vault" / "Java" / "恢复笔记.md")
    await manager._process(job_id)
    with pytest.raises(FileCollisionError):
        await manager.commit(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "awaiting_confirmation"
    assert "同名笔记" in job["error"]
    assert work.exists()
    assert not manager.writer.target.exists()


@pytest.mark.asyncio
async def test_awaiting_confirmation_is_not_requeued_on_recovery(tmp_path: Path) -> None:
    manager, job_id, _work = make_job(tmp_path)
    await manager._process(job_id)
    FakeOrganizer.calls = 0

    manager.db.initialize(recover_interrupted_jobs=True)
    job = manager.db.get_job(job_id)
    assert job["status"] == "awaiting_confirmation"
    assert manager.db.queued_job_ids() == []
    await manager._process(job_id)
    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    assert FakeOrganizer.calls == 0


def test_author_category_preference_keeps_fullwidth_folder_spelling(
    tmp_path: Path, monkeypatch
) -> None:
    from app.job_processor import JobProcessor
    from app.workspace import reconcile_workspace_manifest, save_author_category

    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / "待归类").mkdir()
    (vault / "读书（笔记）").mkdir()
    manifest = tmp_path / "workspace.json"
    manifest.write_text(workspace_manifest(), encoding="utf-8")
    reconcile_workspace_manifest(manifest, vault)
    monkeypatch.setattr("app.job_processor.settings", replace(settings, category_manifest_path=manifest))

    save_author_category(manifest, "小明（官方）", "读书（笔记）")
    assert JobProcessor._preferred_category("小明（官方）") == "读书（笔记）"
    reconcile_workspace_manifest(manifest, vault)
    assert load_author_categories(manifest) == {"小明(官方)": "读书（笔记）"}
    assert JobProcessor._preferred_category("小明(官方)") == "读书（笔记）"


@pytest.mark.asyncio
async def test_author_category_preference_hints_later_jobs(
    tmp_path: Path, monkeypatch
) -> None:
    manifest = tmp_path / "workspace.json"
    manifest.write_text(
        workspace_manifest(), encoding="utf-8"
    )
    isolated = replace(settings, category_manifest_path=manifest)
    monkeypatch.setattr("app.pipeline.settings", isolated)
    monkeypatch.setattr("app.job_processor.settings", isolated)

    class AuthorDownloader:
        def __init__(self, video_id: str) -> None:
            self.video_id = video_id

        async def download(self, source_url: str, work_dir: Path):
            audio = work_dir / "audio.mp3"
            audio.write_bytes(b"audio")
            return (
                VideoMetadata(
                    source_url,
                    source_url,
                    title="标题",
                    author="示例作者",
                    video_id=self.video_id,
                ),
                audio,
            )

    class HintOrganizer:
        preferred: list[str] = []

        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, preferred_category="", **_kwargs):
            type(self).preferred.append(preferred_category)
            return (
                OrganizedNote(title="恢复笔记", category="Java", markdown="# 恢复笔记\n"),
                Usage(),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", HintOrganizer)
    manager, job_id, _work = make_job(tmp_path)
    manager.downloader = AuthorDownloader("first")
    await manager._process(job_id)
    await manager.commit(job_id)

    assert load_author_categories(manifest) == {"示例作者": "Java"}
    assert HintOrganizer.preferred == [""]

    second_id = "job-2"
    second_work = manager.jobs_root / second_id
    second_work.mkdir()
    seed_job(manager.db, second_id, "https://v.douyin.com/second", str(second_work))
    manager.downloader = AuthorDownloader("second")
    await manager._process(second_id)

    assert HintOrganizer.preferred == ["", "Java"]
    staging = __import__(
        "app.organizer_protocols", fromlist=["staging_note"]
    ).staging_note(
        VideoMetadata(
            "https://v.douyin.com/second",
            "https://v.douyin.com/second",
            author="示例作者",
        ),
        TranscriptionResult.from_text("足够长的字幕内容用于整理"),
        preferred_category="Java",
    )
    assert "preferred_category: Java" in staging
    assert "优先考虑该目录，仍须高置信才选用" in staging


@pytest.mark.asyncio
async def test_commit_rejects_writer_path_that_does_not_exist(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    missing = tmp_path / "vault" / "Java" / "不存在.md"

    class GhostWriter(FakeWriter):
        def write(self, note, **_kwargs) -> Path:
            return missing

    manager.writer = GhostWriter(missing)
    await manager._process(job_id)
    with pytest.raises(VaultWriteError, match="写入未产生笔记文件"):
        await manager.commit(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "awaiting_confirmation"
    assert job["final_path"] == ""
    assert not missing.exists()
    assert work.exists()


@pytest.mark.asyncio
async def test_discard_after_write_crash_removes_note(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)

    class CrashAfterWrite(FakeWriter):
        def write(self, note, **_kwargs) -> Path:
            path = super().write(note, **_kwargs)
            raise RuntimeError("模拟 Vault 已写入但成功状态未落库")

        def candidate_paths(self, target: Path, disambiguators=None) -> list[Path]:
            return [target]

        def remove_if_digest_matches(self, path: Path, digest: str) -> bool:
            if not digest or not path.is_file():
                return False
            if content_sha256(path.read_text(encoding="utf-8")) != digest:
                return False
            path.unlink()
            return True

    manager.writer = CrashAfterWrite(tmp_path / "vault" / "Java" / "恢复笔记.md")
    await manager._process(job_id)
    with pytest.raises(RuntimeError, match="成功状态未落库"):
        await manager.commit(job_id)

    assert manager.writer.target.is_file()
    discarded = await manager.discard(job_id)
    assert discarded["status"] == "cancelled"
    assert not manager.writer.target.exists()
    assert not work.exists()


@pytest.mark.asyncio
async def test_shutdown_during_index_update_finishes_durable_note_record(tmp_path, monkeypatch):
    manager, job_id, work = make_job(tmp_path)
    await manager._process(job_id)
    entered = threading.Event()
    release = threading.Event()

    class SlowIndex:
        def __init__(self, *_args):
            pass

        def upsert_note(self, _path):
            entered.set()
            assert release.wait(3)

    monkeypatch.setattr("app.pipeline.VaultIndex", SlowIndex)
    monkeypatch.setattr("app.pipeline.settings", replace(settings, vault_index_enabled=True))
    task = asyncio.create_task(manager.commit(job_id))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        committed = await task
        assert committed["status"] == "succeeded"
        assert manager.writer.target.is_file()
        assert not work.exists()
        assert manager.db.get_job(job_id)["status"] == "succeeded"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


def test_manual_draft_body_preserves_system_metadata_and_rejects_links():
    from app.models import OrganizedNote
    original = "---\ntitle: 标题\ntags: [学习, 实践, 方法]\nsource: https://v.douyin.com/a\nevidence: [官方（example.org，已核实）]\n---\n# 标题\n\n> [!abstract] 核心摘要\n> 先检查。\n> - 检查条件。\n\n## 正文\n\n旧正文。\n\n## 总结\n\n条件满足后执行。\n"
    note = OrganizedNote("标题", "待归类", original)
    _, body = split_frontmatter_block(original)
    edited = JobManager._apply_draft_edits(replace(note), title="新标题", category="学习", body=body.replace("旧正文", "人工修正正文"))
    assert edited.category == "学习"
    assert "人工修正正文" in edited.markdown
    assert NoteFormatter.extract_title(edited.markdown) == "新标题"
    assert "source: https://v.douyin.com/a" in edited.markdown
    assert "evidence: [官方（example.org，已核实）]" in edited.markdown
    for invalid in ["", body + "\nhttps://untrusted.example", body + "\n[[不存在的笔记]]"]:
        with pytest.raises(ValueError):
            JobManager._apply_draft_edits(replace(note), title=None, category=None, body=invalid)
    assert note.markdown == original
