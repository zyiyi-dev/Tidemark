import asyncio
import sqlite3
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from app.config import settings
from app.database import Database
from app.downloader import DownloadResult
from app.messages import msg
from app.models import Analysis, Evidence, OrganizedNote, SearchSource, Usage, VideoMetadata
from app.note_format import NoteFormatter
from app.note_markdown import split_frontmatter_block
from app.organizer import AnalysisParseError, QualityGateError
from app.pipeline import JobManager
from app.vault import FileCollisionError, VaultWriteError, VaultWriter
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
    seed_download,
    seed_job,
    seed_transcript,
    workspace_manifest,
)

FakeClient = fake_transcriber(transcript="恢复后的转写", asr_seconds=12, record_task_id=True)
FakeOrganizer = fake_organizer(markdown="# 恢复笔记\n", input_tokens=10, output_tokens=5, record_attempts=True)
FakeDownloader = fake_downloader()
SOURCE_URL = "https://v.douyin.com/example"


def make_job(tmp_path: Path) -> tuple[JobManager, str, Path]:
    return make_pipeline_job(tmp_path, FakeDownloader, FakeWriter)


def organizer_returning(markdown: str = "# 恢复笔记\n", **note_fields):
    class Organizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            return (
                OrganizedNote(title="恢复笔记", category="Java", markdown=markdown, **note_fields),
                Usage(),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    return Organizer


def seed_succeeded(database: Database, tmp_path: Path, job_id: str, **fields) -> None:
    seed_job(database, job_id, f"https://v.douyin.com/{job_id}", str(tmp_path / job_id))
    note = tmp_path / f"{job_id}.md"
    note.write_text(f"# {job_id}\n", encoding="utf-8")
    database.update_job(job_id, status="succeeded", final_path=str(note), **fields)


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


# Processing and checkpoints


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("checkpoint", "transcribe_calls", "organize_calls"),
    [("download", 1, 1), ("transcript", 0, 1), ("organized", 0, 0)],
)
async def test_resume_from_safe_checkpoint(tmp_path: Path, checkpoint, transcribe_calls, organize_calls) -> None:
    manager, job_id, work = make_job(tmp_path)
    if checkpoint == "download":
        seed_download(work, SOURCE_URL, "audio-checkpoint")
    else:
        seed_transcript(work, "已有转写")
    if checkpoint == "organized":
        from app.checkpoints import JobCheckpointStore

        JobCheckpointStore(manager.jobs_root, work).save_organized(
            OrganizedNote("恢复笔记", "Java", "# 恢复笔记\n"),
            Usage(input_tokens=10, output_tokens=5),
            Analysis("恢复笔记", "Java", "知识讲解"),
        )

    await manager._process(job_id)

    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    assert (FakeDownloader.calls, FakeClient.transcribe_calls, FakeOrganizer.calls) == (
        0,
        transcribe_calls,
        organize_calls,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_download_checkpoint_restores_metadata_and_checks_duplicate_before_asr(tmp_path, duplicate) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_download(work, SOURCE_URL, "same")
    if duplicate:
        seed_succeeded(manager.db, tmp_path, "other", video_id="same")

    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert job["video_id"] == "same"
    assert job["title"] == "标题"
    assert FakeDownloader.calls == 0
    assert job["status"] == ("cancelled" if duplicate else "awaiting_confirmation")
    assert FakeClient.transcribe_calls == (0 if duplicate else 1)


@pytest.mark.asyncio
async def test_asr_task_id_is_reused_after_restart_and_cleared_on_redownload(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_download(work, SOURCE_URL, "asr-resume")
    manager.db.update_job(job_id, details_json={"note_language": "zh", "asr_task_id": "cloud-task-123"})
    await manager._process(job_id)
    assert FakeClient.existing_task_ids == ["cloud-task-123"]

    other, other_id, other_work = make_job(tmp_path / "second")
    (other_work / "audio.mp3").write_bytes(b"audio-without-checkpoint")
    other.db.update_job(other_id, details_json={"note_language": "zh", "asr_task_id": "stale-cloud-task"})
    await other._process(other_id)

    assert FakeDownloader.calls == 1
    assert FakeClient.existing_task_ids == ["cloud-task-123", None]
    assert "asr_task_id" not in other.db.get_job(other_id)["details"]


@pytest.mark.asyncio
async def test_two_processors_claim_same_job_only_once(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")
    second = JobManager(manager.db, jobs_root=manager.jobs_root, vault_path=tmp_path / "vault")
    second.writer = manager.writer

    await asyncio.gather(manager._process(job_id), second._process(job_id))

    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    assert FakeOrganizer.calls == 1


@pytest.mark.asyncio
async def test_concurrent_same_video_runs_paid_stages_once(tmp_path: Path) -> None:
    root = tmp_path / "jobs"
    database = make_database(tmp_path)
    for job_id in ("one", "two"):
        (root / job_id).mkdir(parents=True)
        seed_job(database, job_id, f"https://v.douyin.com/{job_id}", str(root / job_id))
    manager = JobManager(database, jobs_root=root, vault_path=tmp_path / "vault")
    manager.writer = FakeWriter(tmp_path / "vault" / "Java" / "恢复笔记.md")
    both_downloaded = asyncio.Event()
    downloads = 0

    class SameVideoDownloader:
        async def download(self, source_url: str, work_dir: Path, _request=None):
            nonlocal downloads
            downloads += 1
            audio = work_dir / "audio.mp3"
            audio.write_bytes(b"audio")
            if downloads == 2:
                both_downloaded.set()
            await both_downloaded.wait()
            return DownloadResult(
                VideoMetadata(source_url, "https://www.douyin.com/video/same", video_id="same"), audio_path=audio
            )

    manager.downloader = SameVideoDownloader()
    await asyncio.gather(manager._process("one"), manager._process("two"))

    assert {database.get_job(job_id)["status"] for job_id in ("one", "two")} == {"awaiting_confirmation", "cancelled"}
    assert FakeClient.transcribe_calls == FakeOrganizer.calls == 1


@pytest.mark.asyncio
async def test_invalid_analysis_response_is_saved_only_in_the_job_checkpoint(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")

    class InvalidAnalysisOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            raise AnalysisParseError(msg("organize.analysis_unparsable"), '{"未完成":')

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", InvalidAnalysisOrganizer)
    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert (job["status"], job["error"]) == ("failed", msg("organize.analysis_unparsable").to_dict())
    assert (work / "analysis.response.txt").read_text(encoding="utf-8") == '{"未完成":'


@pytest.mark.asyncio
async def test_search_budget_survives_failure_and_retry(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")

    class RetryBudgetOrganizer:
        initial_attempts: list[int] = []

        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, _metadata, _transcript, progress, *, initial_search_attempts=0, **_kwargs):
            type(self).initial_attempts.append(initial_search_attempts)
            if len(type(self).initial_attempts) == 1:
                for attempt in range(1, 4):
                    await progress(msg("stage.verifying"), 60 + attempt, {"search_count": attempt})
                raise RuntimeError("搜索后生成失败")
            return (
                OrganizedNote(title="恢复笔记", category="Java", markdown="# 恢复笔记\n"),
                Usage(search_rounds=initial_search_attempts),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", RetryBudgetOrganizer)
    await manager._process(job_id)
    assert manager.db.get_job(job_id)["search_count"] == 3

    await manager.retry(job_id)
    await manager._process(job_id)

    final = manager.db.get_job(job_id)
    assert RetryBudgetOrganizer.initial_attempts == [0, 3]
    assert (final["status"], final["search_count"]) == ("awaiting_confirmation", 3)


@pytest.mark.asyncio
async def test_research_checkpoint_survives_render_failure_and_retry(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")

    class CheckpointingOrganizer:
        restored_evidence = -1

        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, initial_analysis=None, initial_evidence=None, initial_usage=None, checkpoint=None, **_kwargs):
            if initial_analysis is None:
                evidence = [
                    Evidence(
                        "核实项", "关键事实", "已由官方确认",
                        sources=[SearchSource("官方", "https://official.example/doc")],
                        status="verified",
                    )
                ]
                await checkpoint(Analysis("标题", "Java", "观点型"), evidence, Usage(input_tokens=120, search_rounds=1))
                raise RuntimeError("最终生成失败")
            type(self).restored_evidence = len(initial_evidence or [])
            note = OrganizedNote(title="恢复笔记", category="Java", markdown="# 恢复笔记\n")
            return note, initial_usage, initial_analysis, initial_evidence

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", CheckpointingOrganizer)
    await manager._process(job_id)
    failed = manager.db.get_job(job_id)
    assert (failed["status"], failed["search_count"], failed["input_tokens"]) == ("failed", 1, 120)

    await manager.retry(job_id)
    await manager._process(job_id)
    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    assert CheckpointingOrganizer.restored_evidence == 1


@pytest.mark.asyncio
async def test_retry_reuses_failed_markdown_draft_without_regenerating(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")

    class DraftCheckpointingOrganizer:
        restored_draft = ""

        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, initial_markdown=None, draft_checkpoint=None, **_kwargs):
            if initial_markdown is None:
                await draft_checkpoint("---\ntitle: 草稿\n---\n# 草稿\n")
                raise QualityGateError(msg("organize.validation_failed", issues=[msg("note.tags_count")]))
            type(self).restored_draft = initial_markdown
            note = OrganizedNote(title="恢复笔记", category="Java", markdown="# 恢复笔记\n")
            return note, Usage(), Analysis("恢复笔记", "Java", "知识讲解"), []

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", DraftCheckpointingOrganizer)
    await manager._process(job_id)
    assert manager.db.get_job(job_id)["status"] == "needs_action"

    await manager.retry(job_id)
    await manager._process(job_id)

    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    assert DraftCheckpointingOrganizer.restored_draft.startswith("---\ntitle: 草稿")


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

        async def organize(self, _metadata, _transcript, progress, **_kwargs):
            await progress(msg("stage.analyzing_needs"), 58, {})
            await progress(msg("stage.verifying"), 64, {"search_count": 1})
            await progress(msg("stage.writing"), 84, {"search_count": 1})
            note = OrganizedNote(title="恢复笔记", category="Java", markdown="# 恢复笔记\n")
            return note, Usage(search_rounds=1), Analysis("恢复笔记", "Java", "知识讲解"), []

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", TimedOrganizer)
    await manager._process(job_id)

    assert {"analysis", "search", "render", "organize"} <= set(manager.db.get_job(job_id)["details"]["stage_timings"])
    assert ("analyzing", msg("stage.analyzing_needs")) in updates
    assert ("verifying", msg("stage.verifying")) in updates
    assert ("organizing", msg("stage.writing")) in updates


@pytest.mark.asyncio
async def test_author_category_preference_hints_later_jobs(tmp_path: Path, monkeypatch) -> None:
    manifest = tmp_path / "workspace.json"
    manifest.write_text(workspace_manifest(), encoding="utf-8")
    isolated = replace(settings, category_manifest_path=manifest)
    monkeypatch.setattr("app.pipeline.settings", isolated)
    monkeypatch.setattr("app.job_processor.settings", isolated)

    class AuthorDownloader:
        def __init__(self, video_id: str) -> None:
            self.video_id = video_id

        async def download(self, source_url: str, work_dir: Path, _request=None):
            audio = work_dir / "audio.mp3"
            audio.write_bytes(b"audio")
            return DownloadResult(
                VideoMetadata(source_url, source_url, author="示例作者", video_id=self.video_id), audio_path=audio
            )

    class HintOrganizer:
        preferred: list[str] = []

        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, preferred_category="", **_kwargs):
            type(self).preferred.append(preferred_category)
            note = OrganizedNote(title="恢复笔记", category="Java", markdown="# 恢复笔记\n")
            return note, Usage(), Analysis("恢复笔记", "Java", "知识讲解"), []

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", HintOrganizer)
    manager, job_id, _work = make_job(tmp_path)
    manager.downloader = AuthorDownloader("first")
    await manager._process(job_id)
    await manager.commit(job_id)
    assert load_author_categories(manifest) == {"示例作者": "Java"}

    (manager.jobs_root / "job-2").mkdir()
    seed_job(manager.db, "job-2", "https://v.douyin.com/second", str(manager.jobs_root / "job-2"))
    manager.downloader = AuthorDownloader("second")
    await manager._process("job-2")

    assert HintOrganizer.preferred == ["", "Java"]


# Drafts and commits


@pytest.mark.asyncio
async def test_process_parks_draft_then_commit_writes_vault(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert (job["status"], job["stage"], job["final_path"]) == ("awaiting_confirmation", msg("stage.awaiting_confirmation").to_dict(), "")
    assert job["target_path"]
    assert not manager.writer.target.exists()
    draft = await manager.draft(job_id)
    assert (draft["title"], draft["category"]) == ("恢复笔记", "Java")

    committed = await manager.commit(job_id)
    assert committed["status"] == "succeeded"
    assert committed["final_path"] == str(manager.writer.target)
    assert manager.writer.target.is_file()
    assert not work.exists()


@pytest.mark.asyncio
async def test_discard_leaves_no_file(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    await manager._process(job_id)

    discarded = await manager.discard(job_id)

    assert (discarded["status"], discarded["stage"], discarded["final_path"]) == ("cancelled", msg("stage.draft_discarded").to_dict(), "")
    assert not manager.writer.target.exists()
    assert not work.exists()


@pytest.mark.asyncio
async def test_commit_stamps_source_link_and_recorded_time(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")
    manager.db.update_job(job_id, title="原视频标题", canonical_url="https://www.douyin.com/video/123")
    markdown = (
        "---\ntitle: 恢复笔记\ntags: [人工智能, 工作流, 知识管理]\ncustom_field: 保留\n---\n"
        "# 恢复笔记\n\n> [!abstract] 核心摘要\n> 一句话结论。\n> - 要点一\n> - 要点二\n> - 要点三\n\n"
        "## 正文\n\n正文内容。\n\n## 总结\n\n总结内容。\n"
    )
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", organizer_returning(markdown))

    await manager._process(job_id)
    await manager.commit(job_id)

    job = manager.db.get_job(job_id)
    saved = manager.writer.target.read_text(encoding="utf-8")
    recorded = datetime.fromisoformat(job["completed_at"]).astimezone().strftime("%Y-%m-%d %H:%M")
    assert job["status"] == "succeeded"
    assert 'source: "https://www.douyin.com/video/123"' in saved
    assert f'录入时间: "{recorded}"' in saved
    assert "custom_field: 保留" in saved
    assert saved.count("原视频标题：") == 1


@pytest.mark.asyncio
async def test_vault_write_crash_retry_reuses_exact_recorded_time(tmp_path: Path, monkeypatch) -> None:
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

    monkeypatch.setattr(
        "app.pipeline.TranscriptOrganizer",
        organizer_returning("---\ntitle: 恢复笔记\ntags: [测试, 恢复, 时间]\n---\n# 恢复笔记\n"),
    )
    manager.writer = CrashOnceWriter(tmp_path / "vault" / "Java" / "恢复笔记.md")
    await manager._process(job_id)
    recorded_at = manager.db.get_job(job_id)["completed_at"]

    with pytest.raises(RuntimeError, match="模拟 Vault"):
        await manager.commit(job_id)
    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    await manager.commit(job_id)

    succeeded = manager.db.get_job(job_id)
    display = datetime.fromisoformat(recorded_at).astimezone().strftime("%Y-%m-%d %H:%M")
    assert (succeeded["status"], succeeded["completed_at"]) == ("succeeded", recorded_at)
    assert f'录入时间: "{display}"' in manager.writer.target.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_quality_warning_note_is_written_as_succeeded(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    seed_transcript(work, "已有转写")
    monkeypatch.setattr(
        "app.pipeline.TranscriptOrganizer", organizer_returning(unresolved=["重要证据局限：关键事实尚未核实"])
    )

    await manager._process(job_id)
    assert manager.db.get_job(job_id)["details"]["unresolved"] == ["重要证据局限：关键事实尚未核实"]
    await manager.commit(job_id)

    job = manager.db.get_job(job_id)
    assert (job["status"], job["stage"]) == ("succeeded", msg("stage.succeeded_with_warnings").to_dict())


@pytest.mark.asyncio
async def test_cleanup_failure_after_commit_keeps_success_and_marks_pending(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    monkeypatch.setattr(manager.cleanup, "remove_work_dir", cleanup_raises_busy)

    await manager._process(job_id)
    await manager.commit(job_id)

    job = manager.db.get_job(job_id)
    assert (job["status"], job["cleanup_pending"]) == ("succeeded", 1)
    assert job["cleanup_error"] == msg("error.unexpected", detail="目录正被占用").to_dict()
    assert work.exists()


@pytest.mark.asyncio
async def test_commit_with_new_title_changes_filename(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)

    class TitleWriter(VaultWriter):
        def target_for(self, note) -> Path:
            return self.vault_path / "Java" / f"{note.title}.md"

        def write(self, note, **_kwargs) -> Path:
            path = self.target_for(note)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(note.markdown, encoding="utf-8")
            return path

    manager.writer = TitleWriter(tmp_path / "vault")
    await manager._process(job_id)
    await manager.commit(job_id, title="改过的标题")

    expected = (tmp_path / "vault" / "Java" / "改过的标题.md").resolve()
    assert Path(manager.db.get_job(job_id)["final_path"]) == expected
    assert expected.is_file()
    assert not (tmp_path / "vault" / "Java" / "恢复笔记.md").exists()


@pytest.mark.parametrize(
    ("note_title", "job_title", "body_title", "expected"),
    [
        ("整理后的笔记标题", "", "", "整理后的笔记标题"),
        ("等待获取视频标题", "", "示例视频：新手常见的五个误区", "示例视频：新手常见的五个误区"),
        ("等待获取视频标题", "示例视频：新手常见的五个误区", "", "示例视频：新手常见的五个误区"),
    ],
)
def test_placeholder_title_is_never_kept(note_title, job_title, body_title, expected) -> None:
    body = f"原视频标题：{body_title}\n\n" if body_title else ""
    note = OrganizedNote(
        title=note_title,
        category="Java",
        markdown=f"---\ntitle: {note_title}\ntags: [人工智能, 工作流, 知识管理]\n---\n# {note_title}\n\n{body}正文。\n",
    )
    edited = JobManager._apply_draft_edits(note, title="等待获取视频标题", category=None, language="zh")
    repaired = JobManager._repair_placeholder_title(
        edited,
        {"source_url": SOURCE_URL, "canonical_url": SOURCE_URL, "title": job_title, "details": {"note_language": "zh"}},
    )
    assert repaired.title == expected
    assert "等待获取视频标题" not in repaired.markdown


def test_manual_draft_body_preserves_system_metadata_and_rejects_links():
    original = (
        "---\ntitle: 标题\ntags: [学习, 实践, 方法]\nsource: https://v.douyin.com/a\n"
        "evidence: [官方（example.org，已核实）]\n---\n# 标题\n\n> [!abstract] 核心摘要\n> 先检查。\n"
        "> - 检查条件。\n\n## 正文\n\n旧正文。\n\n## 总结\n\n条件满足后执行。\n"
    )
    note = OrganizedNote("标题", "待归类", original)
    _, body = split_frontmatter_block(original)
    edited = JobManager._apply_draft_edits(
        replace(note), title="新标题", category="学习", language="zh", body=body.replace("旧正文", "人工修正正文")
    )
    assert edited.category == "学习"
    assert "人工修正正文" in edited.markdown
    assert NoteFormatter.extract_title(edited.markdown) == "新标题"
    assert "source: https://v.douyin.com/a" in edited.markdown
    assert "evidence: [官方（example.org，已核实）]" in edited.markdown
    for invalid in ["", body + "\nhttps://untrusted.example", body + "\n[[不存在的笔记]]"]:
        with pytest.raises(ValueError):
            JobManager._apply_draft_edits(replace(note), title=None, category=None, language="zh", body=invalid)
    assert note.markdown == original


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["collision", "missing"])
async def test_failed_commit_keeps_awaiting_confirmation(tmp_path: Path, failure: str) -> None:
    manager, job_id, work = make_job(tmp_path)
    target = tmp_path / "vault" / "Java" / "恢复笔记.md"

    class BrokenWriter(FakeWriter):
        def write(self, note, **_kwargs) -> Path:
            if failure == "collision":
                raise FileCollisionError(msg("vault.note_exists_different", path=str(self.target)))
            return self.target

    manager.writer = BrokenWriter(target)
    await manager._process(job_id)
    with pytest.raises(FileCollisionError if failure == "collision" else VaultWriteError):
        await manager.commit(job_id)

    job = manager.db.get_job(job_id)
    assert (job["status"], job["final_path"]) == ("awaiting_confirmation", "")
    assert job["error"]
    assert work.exists()
    assert not target.exists()


@pytest.mark.asyncio
async def test_discard_after_write_crash_removes_only_its_note(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)

    class CrashAfterWrite(FakeWriter):
        def write(self, note, **kwargs) -> Path:
            super().write(note, **kwargs)
            raise RuntimeError("模拟 Vault 已写入但成功状态未落库")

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
async def test_awaiting_confirmation_is_not_requeued_on_recovery(tmp_path: Path) -> None:
    manager, job_id, _work = make_job(tmp_path)
    await manager._process(job_id)

    manager.db.initialize(recover_interrupted_jobs=True)

    assert manager.db.get_job(job_id)["status"] == "awaiting_confirmation"
    assert manager.db.queued_job_ids() == []


# Retry, cancel, delete


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [("queued", "job.retry_active"), ("awaiting_confirmation", "job.retry_awaiting_draft"), ("succeeded", "job.retry_succeeded"),
     ("cancelled", "job.retry_cancelled")],
)
async def test_retry_rejects_jobs_that_cannot_retry(tmp_path: Path, status: str, expected: str) -> None:
    manager, job_id, _ = make_job(tmp_path)
    manager.db.update_job(job_id, status=status)

    with pytest.raises(ValueError, match=expected):
        await manager.retry(job_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [("downloading", "job.cancel_started"), ("awaiting_confirmation", "job.use_discard_draft"), ("succeeded", "job.cancel_succeeded"),
     ("failed", "job.cancel_finished")],
)
async def test_cancel_rejects_jobs_that_already_started(tmp_path: Path, status: str, expected: str) -> None:
    manager, job_id, _ = make_job(tmp_path)
    manager.db.update_job(job_id, status=status)

    with pytest.raises(ValueError, match=expected):
        await manager.cancel(job_id)


@pytest.mark.asyncio
async def test_retry_and_cleanup_reject_work_dir_outside_jobs_root(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    outside = tmp_path / "outside" / "job-1"
    seed_job(database, "job-1", "https://v.douyin.com/job", str(outside))
    database.update_job("job-1", status="failed")
    manager = JobManager(database, jobs_root=tmp_path / "jobs")

    with pytest.raises(ValueError, match=r"checkpoint\.work_dir_outside"):
        await manager.retry("job-1")
    assert not outside.exists()

    outside.mkdir(parents=True)
    (outside / "keep").write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match=r"checkpoint\.work_dir_outside"):
        await manager.cleanup.cleanup_failed("job-1")
    assert (outside / "keep").is_file()


@pytest.mark.asyncio
async def test_start_fails_queued_job_with_work_dir_outside_jobs_root(tmp_path: Path) -> None:
    (tmp_path / "vault" / "待归类").mkdir(parents=True)
    database = make_database(tmp_path)
    seed_job(database, "job-bad", "https://v.douyin.com/bad", str(tmp_path / "outside" / "job-bad"))
    manager = JobManager(database, jobs_root=tmp_path / "jobs", vault_path=tmp_path / "vault")

    try:
        await manager.start()
        job = database.get_job("job-bad")
        assert (job["status"], job["error"]) == ("failed", msg("checkpoint.work_dir_outside").to_dict())
        assert manager.queue.empty()
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_cancel_queued_and_clean_its_files(tmp_path: Path) -> None:
    manager, job_id, work = make_job(tmp_path)
    assert (await manager.cancel(job_id))["status"] == "cancelled"
    (work / "partial.bin").write_bytes(b"partial")

    cleaned = await manager.cleanup.cleanup_failed(job_id)

    assert not work.exists()
    assert cleaned["cleanup_pending"] == 0


@pytest.mark.asyncio
async def test_delete_cancelled_job_cleans_then_hides_and_allows_resubmit(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = make_job(tmp_path)
    await manager.cancel(job_id)
    (work / "partial.bin").write_bytes(b"partial")
    original_cleanup = manager.cleanup.remove_work_dir
    monkeypatch.setattr(manager.cleanup, "remove_work_dir", cleanup_raises_busy)
    with pytest.raises(ValueError, match=r"job\.cleanup_failed .*目录正被占用"):
        await manager.cleanup.delete(job_id)
    assert manager.db.get_job(job_id)["deleted_at"] == ""
    assert [job["id"] for job in manager.db.list_jobs(view="current")] == [job_id]

    monkeypatch.setattr(manager.cleanup, "remove_work_dir", original_cleanup)
    events = manager.broker.subscribe()
    deleted = await manager.cleanup.delete(job_id)

    assert deleted["deleted_at"] and deleted["details"]["temp_cleaned"] is True
    assert not work.exists()
    assert manager.db.list_jobs(view="current") == []
    assert events.get_nowait()["type"] == "reset"
    created, duplicate = manager.db.create_job_if_available("again", SOURCE_URL, str(manager.jobs_root / "again"))
    assert created is not None and duplicate is None
    assert (await manager.cleanup.delete(job_id))["deleted_at"] == deleted["deleted_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [("queued", "job.delete_queued"), ("downloading", "job.delete_processing"), ("awaiting_confirmation", "job.use_discard_draft"),
     ("needs_action", "job.delete_needs_action")],
)
async def test_delete_rejects_active_needs_action_and_draft_jobs(tmp_path: Path, status: str, expected: str) -> None:
    manager, job_id, work = make_job(tmp_path)
    manager.db.update_job(job_id, status=status)
    (work / "keep.bin").write_bytes(b"keep")

    with pytest.raises(ValueError, match=expected):
        await manager.cleanup.delete(job_id)

    assert manager.db.get_job(job_id)["deleted_at"] == ""
    assert (work / "keep.bin").is_file()


@pytest.mark.asyncio
async def test_delete_succeeded_history_keeps_note_and_still_blocks_duplicate(tmp_path: Path) -> None:
    manager, job_id, _work = make_job(tmp_path)
    note = tmp_path / "vault" / "Java" / "保留笔记.md"
    note.parent.mkdir(parents=True)
    note.write_text("# 保留笔记\n", encoding="utf-8")
    manager.db.update_job(job_id, status="succeeded", completed_at="2026-08-09T10:00:00+00:00", final_path=str(note))
    today_start = "2026-08-10T00:00:00+00:00"

    deleted = await manager.cleanup.delete(job_id)

    assert (deleted["status"], bool(deleted["deleted_at"])) == ("succeeded", True)
    assert note.exists()
    assert manager.db.list_jobs(view="history", today_start=today_start) == []
    created, duplicate = manager.db.create_job_if_available("again", SOURCE_URL, str(manager.jobs_root / "again"))
    assert created is None and duplicate["id"] == job_id


# Batch submission


@pytest.mark.asyncio
async def test_batch_submission_skips_duplicates_and_records_per_url_failures(tmp_path: Path, monkeypatch) -> None:
    database = make_database(tmp_path)
    seed_succeeded(database, tmp_path, "existing")
    manager = JobManager(database, jobs_root=tmp_path / "jobs")
    bad_url = "https://v.douyin.com/bad"
    original = manager.db.create_job_if_available

    def flaky_create(job_id: str, url: str, temp_dir: str, details=None):
        if url == bad_url:
            raise sqlite3.OperationalError("database is locked")
        return original(job_id, url, temp_dir, details)

    monkeypatch.setattr(manager.db, "create_job_if_available", flaky_create)

    jobs, skipped, failed = await manager.create_jobs(
        ["https://v.douyin.com/existing", bad_url, "https://v.douyin.com/new"]
    )

    assert [job["source_url"] for job in jobs] == ["https://v.douyin.com/new"]
    assert [item["url"] for item in skipped] == ["https://v.douyin.com/existing"]
    assert failed == [{"url": bad_url, "reason": msg("error.unexpected", detail="database is locked").to_dict()}]
    assert sorted(path.name for path in manager.jobs_root.iterdir()) == [jobs[0]["id"]]
    with pytest.raises(ValueError, match=r"submission\.duplicate_links"):
        await manager.create_jobs(["https://v.douyin.com/dup", "https://v.douyin.com/dup"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["download", "transcribe", "organize"])
async def test_failed_stage_records_this_attempt_and_keeps_other_timings(tmp_path: Path, monkeypatch, stage: str) -> None:
    from app.dashscope_client import DashScopeError

    manager, job_id, work = make_job(tmp_path)
    previous = {"download": 100, "transcribe": 80, "organize": 70}
    if stage == "transcribe":
        seed_download(work, SOURCE_URL, "asr-fail")
    elif stage == "organize":
        seed_transcript(work, "已有转写")
    manager.db.update_job(job_id, details_json={"note_language": "zh", "stage_timings": previous, "asr_task_id": "keep"})

    class Boom:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def download(self, *_args):
            raise RuntimeError("下载失败")

        async def transcribe(self, *_args, **_kwargs):
            raise DashScopeError(msg("model.transcription_status_invalid"))

        async def organize(self, *_args, **_kwargs):
            raise RuntimeError("整理失败")

    manager.downloader = Boom()
    monkeypatch.setattr("app.pipeline.DashScopeClient", Boom)
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", Boom)
    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    timings = job["details"]["stage_timings"]
    assert job["status"] == "failed"
    assert 0 <= timings[stage] < 30
    assert {key: value for key, value in timings.items() if key in previous and key != stage} == {
        key: value for key, value in previous.items() if key != stage and key in timings
    }
    if stage == "transcribe":
        assert job["details"]["asr_task_id"] == "keep"
