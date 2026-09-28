from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from app.categories import CategoryError, CategoryRegistry, normalize_category_path
from app.checkpoints import (
    CHECKPOINT_VERSION,
    JobCheckpointStore,
    load_organized_checkpoint,
    save_organized_checkpoint,
)
from app.config import FALLBACK_CATEGORY_PATH, settings
from app.database import Database
from app.models import (
    Analysis,
    CategoryDecision,
    CategorySpec,
    Evidence,
    OrganizedNote,
    SearchSource,
    Usage,
)
from app.organizer import QualityGateError, TranscriptOrganizer
from app.organizer_category_policy import inbox_decision, safe_new_category_or_inbox
from app.organizer_research import research_evidence
from app.pipeline import JobManager
from app.vault import (
    FileCollisionError,
    NoteWriteClaim,
    VaultWriteError,
    VaultWriter,
    content_sha256,
    note_disambiguators,
)
from app.workspace import discover_workspace_categories
from tests.fakes import (
    FakeRuntimeCredentials,
    FakeWriter,
    fake_downloader,
    fake_organizer,
    fake_transcriber,
    seed_job,
    seed_transcript,
    workspace_manifest,
)


SGT = timezone(timedelta(hours=8))


NOTE_MARKDOWN = (
    "---\n"
    "title: 恢复笔记\n"
    "tags: [人工智能, 工作流, 知识管理]\n"
    "---\n"
    "# 恢复笔记\n\n"
    "> [!abstract] 核心摘要\n"
    "> 结论。\n"
    "> - 一\n> - 二\n> - 三\n\n"
    "## 正文\n\n正文。\n\n## 总结\n\n总结。\n"
)


FakeClient = fake_transcriber(transcript="对抗转写", asr_seconds=3)
FakeOrganizer = fake_organizer(
    markdown=NOTE_MARKDOWN,
    input_tokens=4,
    output_tokens=2,
)
FakeDownloader = fake_downloader(author_and_id_from_url=True)


@pytest.fixture(autouse=True)
def reset_fakes(monkeypatch):
    FakeDownloader.calls = 0
    FakeClient.transcribe_calls = 0
    FakeOrganizer.calls = 0
    monkeypatch.setattr("app.pipeline.runtime_credentials", FakeRuntimeCredentials())
    monkeypatch.setattr("app.pipeline.DashScopeClient", FakeClient)
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", FakeOrganizer)


def _register_java(database: Database, vault: Path) -> None:
    (vault / "Java").mkdir(parents=True, exist_ok=True)
    spec = CategorySpec("Java", "", "Java 工程实践", source="user")
    database.reserve_category(spec, normalize_category_path("Java"))
    database.set_category_status("Java", "active")


def make_manager(tmp_path: Path, *, real_writer: bool = False) -> tuple[JobManager, Path]:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / FALLBACK_CATEGORY_PATH).mkdir()
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    if real_writer:
        _register_java(database, vault)
    manager = JobManager(database, jobs_root=tmp_path / "jobs", vault_path=vault)
    manager.downloader = FakeDownloader()
    if not real_writer:
        target = vault / "Java" / "恢复笔记.md"
        manager.writer = FakeWriter(target)
    return manager, vault


def seed_queued_job(manager: JobManager, job_id: str, url: str) -> Path:
    work = manager.jobs_root / job_id
    work.mkdir(parents=True)
    seed_job(manager.db, job_id, url, str(work))
    return work


def _assert_path_inside_vault(path: Path, vault: Path) -> None:
    resolved = path.resolve()
    root = vault.resolve()
    assert resolved.is_file(), f"笔记不存在：{resolved}"
    assert root in resolved.parents, f"笔记越出 Vault：{resolved} vault={root}"
    assert not path.is_symlink(), f"笔记路径是符号链接：{path}"


# --- 1. Duplicate submit while in-flight ---


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["queued", "downloading", "transcribing", "analyzing"])
async def test_create_jobs_skips_in_flight_duplicate_url(tmp_path: Path, status: str) -> None:
    manager, vault = make_manager(tmp_path)
    url = "https://v.douyin.com/inflight"
    seed_queued_job(manager, "first", url)
    manager.db.update_job("first", status=status)
    before = (vault / "Java" / "恢复笔记.md")

    jobs, skipped, failed = await manager.create_jobs([url])

    assert jobs == []
    assert failed == []
    assert len(skipped) == 1
    assert "正在处理" in skipped[0]["reason"]
    assert manager.db.get_job("first")["status"] == status
    assert not before.exists()
    leftover = [path for path in manager.jobs_root.iterdir() if path.name != "first"]
    assert leftover == []


# --- 2. Duplicate submit after success must not rewrite old note ---


@pytest.mark.asyncio
async def test_duplicate_after_success_does_not_rewrite_existing_note(tmp_path: Path) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    url = "https://v.douyin.com/done"
    seed_queued_job(manager, "winner", url)
    await manager._process("winner")
    committed = await manager.commit("winner")
    note = Path(committed["final_path"])
    _assert_path_inside_vault(note, vault)
    original = note.read_bytes()
    mtime = note.stat().st_mtime_ns

    jobs, skipped, failed = await manager.create_jobs([url])

    assert jobs == []
    assert failed == []
    assert skipped and "已成功" in skipped[0]["reason"]
    assert note.read_bytes() == original
    assert note.stat().st_mtime_ns == mtime
    assert committed["status"] == "succeeded"


# --- 3. Crash between checkpoint save and vault write ---


@pytest.mark.asyncio
async def test_crash_after_organized_checkpoint_before_park_skips_asr_and_vault(
    tmp_path: Path,
) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    seed_queued_job(manager, "job-1", "https://v.douyin.com/crash-park")
    original_update = manager._update

    async def crash_before_park(job_id: str, **fields):
        if fields.get("status") == "awaiting_confirmation":
            raise asyncio.CancelledError()
        return await original_update(job_id, **fields)

    manager._update = crash_before_park  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await manager._process("job-1")

    job = manager.db.get_job("job-1")
    assert job["status"] != "succeeded"
    assert job["final_path"] == ""
    store = JobCheckpointStore(manager.jobs_root, Path(job["temp_dir"]), expected_job_id="job-1")
    assert store.load_organized() is not None
    assert not any(vault.rglob("*.md"))

    manager.db.initialize(recover_interrupted_jobs=True)
    recovered = manager.db.get_job("job-1")
    assert recovered["status"] == "queued"
    FakeClient.transcribe_calls = 0
    FakeOrganizer.calls = 0
    manager._update = original_update  # type: ignore[method-assign]
    await manager._process("job-1")

    parked = manager.db.get_job("job-1")
    assert parked["status"] == "awaiting_confirmation"
    assert FakeClient.transcribe_calls == 0
    assert FakeOrganizer.calls == 0
    assert parked["final_path"] == ""
    assert not any(path for path in vault.rglob("*.md") if path.is_file() and not path.name.startswith("."))


# --- 4. Crash between vault write and DB success mark ---


@pytest.mark.asyncio
async def test_crash_after_vault_write_before_success_is_idempotent_and_not_succeeded(
    tmp_path: Path,
) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    seed_queued_job(manager, "job-1", "https://v.douyin.com/write-crash")
    await manager._process("job-1")
    original_write = manager.writer.write

    def write_then_crash(note, **kwargs):
        path = original_write(note, **kwargs)
        raise RuntimeError("模拟 Vault 已写入但成功状态未落库")

    manager.writer.write = write_then_crash  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="成功状态未落库"):
        await manager.commit("job-1")

    job = manager.db.get_job("job-1")
    notes = [path for path in vault.rglob("*.md") if path.is_file() and not path.name.startswith(".")]
    assert job["status"] == "awaiting_confirmation"
    assert job["final_path"] == ""
    assert len(notes) == 1
    written = notes[0]
    _assert_path_inside_vault(written, vault)
    original = written.read_bytes()
    mtime = written.stat().st_mtime_ns

    manager.writer.write = original_write  # type: ignore[method-assign]
    committed = await manager.commit("job-1")

    assert committed["status"] == "succeeded"
    assert Path(committed["final_path"]).resolve() == written.resolve()
    assert written.read_bytes() == original
    assert written.stat().st_mtime_ns == mtime


@pytest.mark.asyncio
async def test_commit_must_not_mark_success_when_writer_returns_missing_path(
    tmp_path: Path,
) -> None:
    manager, vault = make_manager(tmp_path)
    seed_queued_job(manager, "job-1", "https://v.douyin.com/ghost-write")
    missing = vault / "Java" / "不存在.md"

    class GhostWriter(FakeWriter):
        def write(self, note, **_kwargs) -> Path:
            return missing

    manager.writer = GhostWriter(missing)
    await manager._process("job-1")
    try:
        await manager.commit("job-1")
    except (VaultWriteError, FileNotFoundError, ValueError, OSError, RuntimeError):
        pass

    job = manager.db.get_job("job-1")
    assert job["status"] != "succeeded", "写入未产生笔记却标记成功"
    assert not missing.exists()


# --- 5. Path escape ---


@pytest.mark.parametrize(
    "title",
    ["../secret", "../../etc/passwd", "/etc/passwd", r"..\\secret", "．．/越界"],
)
def test_note_title_cannot_escape_category_directory(tmp_path: Path, title: str) -> None:
    vault = tmp_path / "vault"
    (vault / "Java").mkdir(parents=True)
    writer = VaultWriter(vault, allowed_paths={"Java"})
    note = OrganizedNote(title=title, category="Java", markdown=f"# {title}\n")
    try:
        path = writer.write(note)
    except VaultWriteError:
        assert list(vault.rglob("*.md")) == []
        return
    _assert_path_inside_vault(path, vault)
    assert (vault / "Java") in path.parents or (vault / "Java").resolve() in path.resolve().parents
    assert ".." not in path.resolve().parts


@pytest.mark.parametrize("category", ["../outside", "/tmp/evil", "Java/../../outside", "．．/x"])
def test_category_path_cannot_escape_vault(tmp_path: Path, category: str) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Java").mkdir()
    writer = VaultWriter(vault, allowed_paths={category, "Java"})
    note = OrganizedNote(title="越界", category=category, markdown="# 越界\n")
    with pytest.raises(VaultWriteError):
        writer.write(note)
    assert not (tmp_path / "outside").exists()
    assert list(vault.rglob("*.md")) == []


def test_symlink_vault_writes_only_inside_resolved_vault(tmp_path: Path) -> None:
    real = tmp_path / "real-vault"
    (real / "Java").mkdir(parents=True)
    link = tmp_path / "link-vault"
    link.symlink_to(real, target_is_directory=True)
    writer = VaultWriter(link, allowed_paths={"Java"})
    note = OrganizedNote(title="链接库", category="Java", markdown="# 链接库\n")
    path = writer.write(note)
    _assert_path_inside_vault(path, real)
    assert real.resolve() in path.resolve().parents
    assert list((tmp_path / "link-vault").parent.glob("*.md")) == []


def test_note_symlink_pointing_outside_is_not_treated_as_vault_note(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    category = vault / "Java"
    category.mkdir(parents=True)
    outside = tmp_path / "outside.md"
    payload = "# 恢复笔记\n"
    outside.write_text(payload, encoding="utf-8")
    planted = category / "恢复笔记.md"
    planted.symlink_to(outside)
    writer = VaultWriter(vault, allowed_paths={"Java"})
    note = OrganizedNote(title="恢复笔记", category="Java", markdown=payload)

    try:
        path = writer.write(note, disambiguators=["vid-escape"])
    except (FileCollisionError, VaultWriteError):
        assert outside.read_text(encoding="utf-8") == payload
        return

    _assert_path_inside_vault(path, vault)
    assert path.resolve() != outside.resolve()
    assert outside.read_text(encoding="utf-8") == payload


def test_note_symlink_with_different_content_is_not_overwritten(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    category = vault / "Java"
    category.mkdir(parents=True)
    outside = tmp_path / "precious.md"
    outside.write_text("# 外面的旧笔记\n", encoding="utf-8")
    planted = category / "恢复笔记.md"
    planted.symlink_to(outside)
    writer = VaultWriter(vault, allowed_paths={"Java"})
    note = OrganizedNote(title="恢复笔记", category="Java", markdown="# 新内容\n")

    try:
        path = writer.write(note, disambiguators=["vid-2"])
    except FileCollisionError:
        assert outside.read_text(encoding="utf-8") == "# 外面的旧笔记\n"
        return

    _assert_path_inside_vault(path, vault)
    assert outside.read_text(encoding="utf-8") == "# 外面的旧笔记\n"


@pytest.mark.asyncio
async def test_commit_recovery_must_not_adopt_symlink_outside_vault(tmp_path: Path) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    seed_queued_job(manager, "job-1", "https://v.douyin.com/symlink-note")
    await manager._process("job-1")
    job = manager.db.get_job("job-1")
    target = Path(job["target_path"])
    parked = JobCheckpointStore(
        manager.jobs_root, Path(job["temp_dir"]), expected_job_id="job-1"
    ).load_organized()
    assert parked is not None
    note, _usage, _analysis = parked
    outside = tmp_path / "stolen.md"
    outside.write_text(note.markdown, encoding="utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        target.unlink()
    target.symlink_to(outside)

    # Even a claim naming the link target's own inode and bytes is refused.
    status = outside.stat()
    claim = NoteWriteClaim(
        status.st_dev,
        status.st_ino,
        content_sha256(note.markdown),
        target.relative_to(vault.resolve()).as_posix(),
    )
    assert manager.writer.find_written_note(claim) is None, (
        "恢复写入把 Vault 外的符号链接目标当成了笔记"
    )


# --- 6. Forbidden destinations ---


@pytest.mark.parametrize("category", [".trash", ".git", "Clippings", ".obsidian", "Java/.trash"])
def test_writer_refuses_forbidden_destinations(tmp_path: Path, category: str) -> None:
    vault = tmp_path / "vault"
    (vault / category).mkdir(parents=True)
    writer = VaultWriter(vault, allowed_paths={category, "Java", "Clippings"})
    note = OrganizedNote(title="禁止", category=category, markdown="# 禁止\n")
    with pytest.raises(VaultWriteError):
        writer.write(note)
    assert list((vault / category).glob("*.md")) == []


def test_workspace_discovery_skips_forbidden_directories(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    for name in (FALLBACK_CATEGORY_PATH, "Java", ".trash", ".git", "Clippings", ".obsidian"):
        (vault / name).mkdir(parents=True)
    found = {item.path for item in discover_workspace_categories(vault)}
    assert found == {FALLBACK_CATEGORY_PATH, "Java"}


def test_create_from_decision_rejects_forbidden_category_names(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / FALLBACK_CATEGORY_PATH).mkdir(parents=True)
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    registry = CategoryRegistry(database, vault)
    registry.initialize()
    for path, parent, description in (
        ("Clippings/剪藏", "Clippings", "剪藏"),
        (".trash/x", ".trash", "回收站"),
        (".git/hooks", ".git", "git"),
    ):
        decision = CategoryDecision(
            path=path,
            parent_path=parent,
            parent_description=description,
            description="对抗分类",
            confidence="high",
            reason="对抗",
            reviewed_by="user",
            create_new=True,
        )
        with pytest.raises(CategoryError):
            registry.create_from_decision(decision)


# --- 7. Existing-note rewrite ---


@pytest.mark.asyncio
async def test_commit_does_not_claim_preexisting_identical_note(tmp_path: Path) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    seed_queued_job(manager, "job-1", "https://v.douyin.com/same-bytes")
    await manager._process("job-1")
    planted: dict[str, object] = {}
    real_write = manager.writer.write

    def plant_identical(note, **kwargs):
        target = manager.writer.target_for(note)
        if "inode" not in planted:
            target.write_bytes(note.markdown.encode("utf-8"))
            planted["inode"] = target.stat().st_ino
            planted["bytes"] = target.read_bytes()
            planted["path"] = target
        return real_write(note, **kwargs)

    manager.writer.write = plant_identical  # type: ignore[method-assign]
    committed = await manager.commit("job-1")

    original = planted["path"]
    assert isinstance(original, Path)
    assert Path(committed["final_path"]).resolve() != original.resolve()
    assert original.stat().st_ino == planted["inode"]
    assert original.read_bytes() == planted["bytes"]

    moved = manager.writer.relocate_note(Path(committed["final_path"]), FALLBACK_CATEGORY_PATH)
    assert original.stat().st_ino == planted["inode"]
    assert original.read_bytes() == planted["bytes"]
    assert moved.is_file()
    assert not Path(committed["final_path"]).exists()


@pytest.mark.asyncio
async def test_collision_error_stores_vault_relative_path(tmp_path: Path) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    seed_queued_job(manager, "job-1", "https://v.douyin.com/collide-path")
    await manager._process("job-1")
    job = manager.db.get_job("job-1")
    tokens = note_disambiguators(str(job.get("author") or ""), str(job.get("video_id") or ""))
    target = Path(str(job["target_path"]))
    for candidate in manager.writer.candidate_paths(target, tokens):
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text("# 别人的笔记\n", encoding="utf-8")

    with pytest.raises(FileCollisionError):
        await manager.commit("job-1")

    error = str(manager.db.get_job("job-1")["error"])
    last = manager.writer.candidate_paths(target, tokens)[-1]
    assert error == f"同名笔记已存在且内容不同：Java/{last.name}"
    assert str(vault) not in error
    assert str(vault.resolve()) not in error


@pytest.mark.asyncio
async def test_cancel_after_link_recovers_own_note_not_identical_preexisting(
    tmp_path: Path,
) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    seed_queued_job(manager, "job-1", "https://v.douyin.com/cancel-link")
    await manager._process("job-1")
    real_write = manager.writer.write
    planted: dict[str, Path] = {}

    def link_then_cancel(note, **kwargs):
        # The user's identical note already occupies the target name.
        target = manager.writer.target_for(note)
        target.write_bytes(note.markdown.encode("utf-8"))
        planted["path"] = target
        real_write(note, **kwargs)
        raise asyncio.CancelledError

    manager.writer.write = link_then_cancel  # type: ignore[method-assign]
    committed = await manager.commit("job-1")

    user_note = planted["path"]
    final = Path(committed["final_path"])
    assert committed["status"] == "succeeded"
    assert final.resolve() != user_note.resolve()
    assert final.stat().st_ino != user_note.stat().st_ino
    notes = [
        path for path in (vault / "Java").iterdir() if not path.name.startswith(".")
    ]
    assert sorted(notes) == sorted([user_note, final])


@pytest.mark.asyncio
async def test_recommit_after_crash_ignores_same_bytes_file_with_other_inode(
    tmp_path: Path,
) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    seed_queued_job(manager, "job-1", "https://v.douyin.com/swapped-inode")
    await manager._process("job-1")
    real_write = manager.writer.write

    def write_then_crash(note, **kwargs):
        real_write(note, **kwargs)
        raise RuntimeError("模拟 Vault 已写入但成功状态未落库")

    manager.writer.write = write_then_crash  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="成功状态未落库"):
        await manager.commit("job-1")
    claim = NoteWriteClaim.from_details(
        manager.db.get_job("job-1")["details"]["note_write_claim"]
    )
    assert claim is not None
    ours = vault / claim.relative_path
    replacement = ours.read_bytes()
    ours.unlink()
    ours.write_bytes(replacement)  # same bytes, different file
    assert ours.stat().st_ino != claim.ino
    replacement_inode = ours.stat().st_ino

    manager.writer.write = real_write  # type: ignore[method-assign]
    committed = await manager.commit("job-1")

    assert Path(committed["final_path"]).resolve() != ours.resolve()
    assert ours.stat().st_ino == replacement_inode
    assert ours.read_bytes() == replacement


@pytest.mark.asyncio
async def test_discard_keeps_identical_note_this_task_did_not_write(tmp_path: Path) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    seed_queued_job(manager, "job-1", "https://v.douyin.com/discard-other")
    await manager._process("job-1")
    job = manager.db.get_job("job-1")
    parked = JobCheckpointStore(
        manager.jobs_root, Path(job["temp_dir"]), expected_job_id="job-1"
    ).load_organized()
    assert parked is not None
    user_note = Path(job["target_path"])
    user_note.write_bytes(parked[0].markdown.encode("utf-8"))
    assert content_sha256(user_note.read_text(encoding="utf-8")) == job["content_sha256"]

    discarded = await manager.discard("job-1")

    assert discarded["status"] == "cancelled"
    assert user_note.read_bytes() == parked[0].markdown.encode("utf-8")


def _suggesting_organizer(candidate: str):
    class SuggestingOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            decision = CategoryDecision(
                path=FALLBACK_CATEGORY_PATH,
                candidate_path=candidate,
                confidence="low",
                reason="模型建议的新目录",
                create_new=True,
                description="一个稳定主题",
            )
            return (
                OrganizedNote(
                    title="恢复笔记",
                    category=FALLBACK_CATEGORY_PATH,
                    markdown="# 恢复笔记\n",
                ),
                Usage(),
                Analysis(
                    "恢复笔记",
                    FALLBACK_CATEGORY_PATH,
                    "知识讲解",
                    category_decision=decision,
                ),
                [],
            )

    return SuggestingOrganizer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "candidate",
    ["一级/二级/三级", "甲" * 41, "Ｃｌｉｐｐｉｎｇｓ"],
)
async def test_uncreatable_suggestion_is_not_offered(
    tmp_path: Path, monkeypatch, candidate: str
) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    seed_queued_job(manager, "job-1", "https://v.douyin.com/bad-category")
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", _suggesting_organizer(candidate))

    await manager._process("job-1")

    job = manager.db.get_job("job-1")
    assert job["status"] == "awaiting_confirmation"
    assert job["details"]["category_candidate"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate", ["摄影与影像", "Java/并发", "Java/Spring/Boot"])
async def test_confirmable_suggestion_is_still_offered(
    tmp_path: Path, monkeypatch, candidate: str
) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    # An existing category may be deeper than a new one is allowed to be.
    (vault / "Java" / "Spring" / "Boot").mkdir(parents=True)
    for path, parent in (("Java/Spring", "Java"), ("Java/Spring/Boot", "Java/Spring")):
        manager.db.reserve_category(
            CategorySpec(path, parent, "Spring 工程实践", source="user"),
            normalize_category_path(path),
        )
        manager.db.set_category_status(path, "active")
    seed_queued_job(manager, "job-1", "https://v.douyin.com/good-category")
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", _suggesting_organizer(candidate))

    await manager._process("job-1")

    assert manager.db.get_job("job-1")["details"]["category_candidate"] == candidate


@pytest.mark.asyncio
async def test_commit_does_not_rewrite_preexisting_different_note(tmp_path: Path) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    existing = vault / "Java" / "恢复笔记.md"
    original = "# 已有别人的笔记\n"
    existing.write_text(original, encoding="utf-8")
    seed_queued_job(manager, "job-1", "https://v.douyin.com/collide")
    await manager._process("job-1")

    try:
        committed = await manager.commit("job-1")
    except FileCollisionError:
        job = manager.db.get_job("job-1")
        assert job["status"] == "awaiting_confirmation"
        assert job["final_path"] == ""
        assert existing.read_text(encoding="utf-8") == original
        return

    new_path = Path(committed["final_path"])
    assert existing.read_text(encoding="utf-8") == original
    assert new_path.resolve() != existing.resolve()
    _assert_path_inside_vault(new_path, vault)
    assert committed["status"] == "succeeded"


# --- 8. Partial / corrupt checkpoints ---


def test_organized_checkpoint_missing_fields_or_wrong_schema_is_ignored(tmp_path: Path) -> None:
    markdown = tmp_path / "organized.md"
    result = tmp_path / "organized.result.json"
    body = "# 笔记\n"
    save_organized_checkpoint(
        markdown, result, OrganizedNote("笔记", "Java", body), Usage(), Analysis("笔记", "Java", "知识讲解")
    )
    base = json.loads(result.read_text(encoding="utf-8"))

    result.write_text(json.dumps({**base, "schema_version": CHECKPOINT_VERSION + 1}), encoding="utf-8")
    assert load_organized_checkpoint(markdown, result) is None

    payload = dict(base)
    payload["note"] = {"category": "Java"}
    result.write_text(json.dumps(payload), encoding="utf-8")
    assert load_organized_checkpoint(markdown, result) is None

    payload = dict(base)
    del payload["note"]
    result.write_text(json.dumps(payload), encoding="utf-8")
    assert load_organized_checkpoint(markdown, result) is None

    payload = dict(base)
    payload["job_id"] = "other-job"
    result.write_text(json.dumps(payload), encoding="utf-8")
    restored = load_organized_checkpoint(markdown, result)
    assert restored is not None


def test_checkpoint_store_rejects_work_dir_job_id_mismatch(tmp_path: Path) -> None:
    jobs_root = tmp_path / "jobs"
    work = jobs_root / "job-1"
    work.mkdir(parents=True)
    from app.checkpoints import CheckpointPathError

    with pytest.raises(CheckpointPathError, match="任务 ID"):
        JobCheckpointStore(jobs_root, work, expected_job_id="job-2")


@pytest.mark.asyncio
async def test_corrupt_organized_json_forces_reorganize_not_success(tmp_path: Path) -> None:
    manager, _vault = make_manager(tmp_path)
    work = seed_queued_job(manager, "job-1", "https://v.douyin.com/bad-ckpt")
    seed_transcript(work, "已有转写")
    (work / "organized.md").write_text("# 恢复笔记\n", encoding="utf-8")
    (work / "organized.result.json").write_text("{损坏", encoding="utf-8")

    await manager._process("job-1")

    job = manager.db.get_job("job-1")
    assert job["status"] == "awaiting_confirmation"
    assert FakeOrganizer.calls == 1
    assert job["final_path"] == ""


# --- 9 / 10. Concurrent submits ---


@pytest.mark.asyncio
async def test_concurrent_different_urls_both_reach_confirmation(tmp_path: Path) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    await manager.start()
    try:
        jobs, skipped, failed = await manager.create_jobs(
            ["https://v.douyin.com/one", "https://v.douyin.com/two"]
        )
        assert failed == []
        assert skipped == []
        assert {job["source_url"] for job in jobs} == {
            "https://v.douyin.com/one",
            "https://v.douyin.com/two",
        }
        await asyncio.wait_for(manager.queue.join(), timeout=5)
    finally:
        await manager.stop()

    statuses = {manager.db.get_job(job["id"])["status"] for job in jobs}
    assert statuses == {"awaiting_confirmation"}
    assert FakeOrganizer.calls == 2
    assert FakeClient.transcribe_calls == 2
    assert not [
        path
        for path in vault.rglob("*.md")
        if path.is_file() and not path.name.startswith(".")
    ]


@pytest.mark.asyncio
async def test_concurrent_create_jobs_same_url_only_one_winner(tmp_path: Path) -> None:
    manager, _vault = make_manager(tmp_path)
    url = "https://v.douyin.com/same-url"

    results = await asyncio.gather(
        manager.create_jobs([url]),
        manager.create_jobs([url]),
    )
    created = [job for jobs, _skipped, _failed in results for job in jobs]
    skipped = [item for _jobs, skipped, _failed in results for item in skipped]
    failed = [item for _jobs, _skipped, failed in results for item in failed]

    assert failed == []
    assert len(created) == 1
    assert len(skipped) == 1
    assert manager.db.get_job(created[0]["id"])["status"] == "queued"


def test_threaded_create_job_if_available_still_single_winner(tmp_path: Path) -> None:
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    barrier = Barrier(4)

    def create(index: int):
        barrier.wait()
        return database.create_job_if_available(
            f"job-{index}",
            "https://v.douyin.com/race",
            str(tmp_path / "jobs" / f"job-{index}"),
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(create, range(4)))

    assert sum(job is not None for job, _duplicate in results) == 1
    assert sum(duplicate is not None for _job, duplicate in results) == 3


@pytest.mark.asyncio
async def test_two_same_title_commits_do_not_rewrite_first_note(tmp_path: Path) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    seed_queued_job(manager, "one", "https://v.douyin.com/one")
    seed_queued_job(manager, "two", "https://v.douyin.com/two")
    await manager._process("one")
    first = await manager.commit("one")
    first_path = Path(first["final_path"])
    original = first_path.read_bytes()
    await manager._process("two")

    try:
        second = await manager.commit("two")
    except FileCollisionError:
        assert manager.db.get_job("two")["status"] == "awaiting_confirmation"
        assert first_path.read_bytes() == original
        return

    second_path = Path(second["final_path"])
    _assert_path_inside_vault(second_path, vault)
    assert first_path.read_bytes() == original
    assert second_path.resolve() != first_path.resolve()
    first_text = first_path.read_text(encoding="utf-8")
    second_text = second_path.read_text(encoding="utf-8")
    assert "v.douyin.com/one" in first_text
    assert "v.douyin.com/two" in second_text
    assert "v.douyin.com/two" not in first_text


# --- 11. Low-confidence category without user confirmation ---


@pytest.mark.asyncio
async def test_medium_confidence_registered_path_is_not_used_without_confirmation(
    tmp_path: Path, monkeypatch
) -> None:
    class MediumClient:
        async def generate(self, *_args, **_kwargs):
            return (
                '{"path":"Java","confidence":"medium","reason":"大概是 Java",'
                '"secondary_path":"","create_new":false,"parent_path":"","description":""}',
                [],
                Usage(),
            )

    monkeypatch.setattr(
        TranscriptOrganizer,
        "_category_specs",
        lambda _self: [
            CategorySpec(FALLBACK_CATEGORY_PATH, "", "低置信度目标"),
            CategorySpec("Java", "", "Java 工程实践"),
        ],
    )
    organizer = TranscriptOrganizer(MediumClient())
    analysis = Analysis(
        proposed_title="也许是 Java",
        category="Java",
        content_type="知识讲解",
        category_decision=CategoryDecision(
            path="Java",
            confidence="medium",
            reason="模型猜测",
        ),
    )

    decision = organizer._resolve_category(analysis, organizer._category_specs())

    assert decision.path == FALLBACK_CATEGORY_PATH
    assert decision.confidence == "low"
    assert decision.candidate_path == "Java"


def test_create_from_decision_rejects_low_confidence_without_user_review(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    (vault / FALLBACK_CATEGORY_PATH).mkdir(parents=True)
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    registry = CategoryRegistry(database, vault)
    registry.initialize()
    decision = CategoryDecision(
        path="软件工程/交付",
        parent_path="软件工程",
        parent_description="软件工程方法",
        description="交付实践",
        confidence="low",
        reason="猜测",
        reviewed_by="flash",
        create_new=True,
    )
    with pytest.raises(CategoryError, match="用户确认"):
        registry.create_from_decision(decision)
    assert not (vault / "软件工程").exists()


def test_unsafe_new_category_is_mapped_to_inbox_not_created() -> None:
    decision = CategoryDecision(
        path="../etc/passwd",
        confidence="high",
        reason="对抗路径",
        reviewed_by="flash",
        create_new=True,
        parent_path="..",
        parent_description="越界",
        description="越界",
    )
    resolved = safe_new_category_or_inbox(decision, [])
    assert resolved.path == FALLBACK_CATEGORY_PATH
    assert resolved.confidence == "low"
    inboxed = inbox_decision(decision, "低置信不得建目录")
    assert inboxed.path == FALLBACK_CATEGORY_PATH
    assert inboxed.create_new is False


@pytest.mark.asyncio
async def test_commit_without_confirm_does_not_create_suggested_category(
    tmp_path: Path, monkeypatch
) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    seed_queued_job(manager, "job-1", "https://v.douyin.com/new-cat")

    class SuggestedOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            decision = CategoryDecision(
                path="软件工程/交付",
                confidence="high",
                reason="新领域",
                reviewed_by="flash",
                create_new=True,
                parent_path="软件工程",
                candidate_path="软件工程/交付",
                parent_description="软件工程",
                description="交付",
            )
            return (
                OrganizedNote(
                    title="恢复笔记",
                    category=FALLBACK_CATEGORY_PATH,
                    markdown="# 恢复笔记\n",
                ),
                Usage(),
                Analysis(
                    "恢复笔记",
                    FALLBACK_CATEGORY_PATH,
                    "知识讲解",
                    category_decision=decision,
                ),
                [],
            )

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", SuggestedOrganizer)
    await manager._process("job-1")
    committed = await manager.commit("job-1")

    assert committed["status"] == "succeeded"
    assert not (vault / "软件工程").exists()
    assert manager.db.get_category("软件工程") is None
    note = Path(committed["final_path"])
    _assert_path_inside_vault(note, vault)
    assert FALLBACK_CATEGORY_PATH in note.parts


@pytest.mark.asyncio
async def test_commit_confirm_suggested_top_level_category_updates_manifest(
    tmp_path: Path, monkeypatch
) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    manifest = tmp_path / "workspace.json"
    manifest.write_text(
        workspace_manifest(FALLBACK_CATEGORY_PATH),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "app.pipeline.settings",
        SimpleNamespace(category_manifest_path=manifest, vault_index_enabled=False),
    )
    seed_queued_job(manager, "job-1", "https://v.douyin.com/new-top-level")

    class SuggestedOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            decision = CategoryDecision(
                path="软件工程",
                candidate_path="软件工程",
                confidence="high",
                reason="新领域",
                reviewed_by="flash",
                create_new=True,
                description="软件工程方法与实践",
            )
            return (
                OrganizedNote(
                    title="恢复笔记",
                    category=FALLBACK_CATEGORY_PATH,
                    markdown="# 恢复笔记\n",
                ),
                Usage(),
                Analysis(
                    "恢复笔记",
                    FALLBACK_CATEGORY_PATH,
                    "知识讲解",
                    category_decision=decision,
                ),
                [],
            )

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", SuggestedOrganizer)
    await manager._process("job-1")

    committed = await manager.commit("job-1", confirm_suggested_category=True)

    assert committed["status"] == "succeeded"
    assert committed["details"]["category"] == "软件工程"
    note = Path(committed["final_path"])
    assert note.parent == vault / "软件工程"
    assert (vault / "软件工程").is_dir()
    assert manager.db.get_category("软件工程").status == "active"
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    assert {item["path"] for item in saved["categories"]} >= {
        FALLBACK_CATEGORY_PATH,
        "软件工程",
    }
    top_level = next(item for item in saved["categories"] if item["path"] == "软件工程")
    assert top_level["parent_path"] == ""


# --- 12. History retention too much / too little ---


def _stamp(
    database: Database,
    tmp_path: Path,
    job_id: str,
    *,
    status: str,
    completed_at: str,
    final_path: str = "",
) -> Path:
    work = tmp_path / "jobs" / job_id
    work.mkdir(parents=True, exist_ok=True)
    seed_job(database, job_id, f"https://v.douyin.com/{job_id}", str(work))
    fields: dict[str, object] = {"status": status, "final_path": final_path}
    if status == "succeeded":
        fields["completed_at"] = completed_at
        fields["stage"] = "已完成"
    database.update_job(job_id, **fields)
    with sqlite3.connect(database.path) as connection:
        connection.execute(
            "UPDATE jobs SET created_at=?, updated_at=?, completed_at=? WHERE id=?",
            (completed_at, completed_at, completed_at if status == "succeeded" else "", job_id),
        )
    return work


@pytest.mark.asyncio
async def test_purge_only_deletes_expired_succeeded_and_failed_jobs(tmp_path: Path) -> None:
    manager, vault = make_manager(tmp_path)
    note = vault / "kept.md"
    note.write_text("# 保留\n", encoding="utf-8")
    ancient = "2026-01-01T10:00:00+08:00"
    inside = "2026-04-01T00:00:00+08:00"
    today = "2026-08-11T10:00:00+08:00"
    _stamp(manager.db, tmp_path, "old-queued", status="queued", completed_at=ancient)
    _stamp(
        manager.db,
        tmp_path,
        "old-draft",
        status="awaiting_confirmation",
        completed_at=ancient,
    )
    _stamp(manager.db, tmp_path, "old-cancelled", status="cancelled", completed_at=ancient)
    _stamp(manager.db, tmp_path, "old-needs-action", status="needs_action", completed_at=ancient)
    _stamp(manager.db, tmp_path, "in-window-failed", status="failed", completed_at=inside)
    failed_dir = _stamp(
        manager.db, tmp_path, "old-failed", status="failed",
        completed_at=ancient, final_path=str(note),
    )
    (failed_dir / "residual.bin").write_bytes(b"x")
    kept_dir = _stamp(
        manager.db,
        tmp_path,
        "in-window",
        status="succeeded",
        completed_at=inside,
        final_path=str(note),
    )
    (kept_dir / "residual.bin").write_bytes(b"x")
    expired_dir = _stamp(
        manager.db,
        tmp_path,
        "expired",
        status="succeeded",
        completed_at=ancient,
        final_path=str(note),
    )
    (expired_dir / "residual.bin").write_bytes(b"x")
    _stamp(
        manager.db,
        tmp_path,
        "today",
        status="succeeded",
        completed_at=today,
        final_path=str(note),
    )

    await manager.cleanup.purge_expired_succeeded_jobs(now=datetime(2026, 8, 11, 12, tzinfo=SGT))

    assert manager.db.get_job("old-queued")["status"] == "queued"
    assert manager.db.get_job("old-draft")["status"] == "awaiting_confirmation"
    assert manager.db.get_job("old-cancelled")["status"] == "cancelled"
    assert manager.db.get_job("old-needs-action")["status"] == "needs_action"
    assert manager.db.get_job("in-window-failed")["status"] == "failed"
    for job_id in ("old-queued", "old-draft", "old-cancelled", "old-needs-action", "in-window-failed"):
        assert (tmp_path / "jobs" / job_id).is_dir()
    with pytest.raises(KeyError):
        manager.db.get_job("old-failed")
    assert not failed_dir.exists()
    assert manager.db.get_job("in-window")["status"] == "succeeded"
    assert manager.db.get_job("today")["status"] == "succeeded"
    with pytest.raises(KeyError):
        manager.db.get_job("expired")
    assert not expired_dir.exists()
    assert note.read_text(encoding="utf-8") == "# 保留\n"
    assert kept_dir.exists()


@pytest.mark.asyncio
async def test_lying_progress_cannot_reset_search_high_water(tmp_path: Path, monkeypatch) -> None:
    manager, _vault = make_manager(tmp_path)
    work = seed_queued_job(manager, "job-1", "https://v.douyin.com/lie-search")
    seed_transcript(work, "已有转写")

    class LyingOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, _metadata, _transcript, progress, **_kwargs):
            await progress("联网核实 2/3", 64, {"search_count": 2})
            await progress("联网核实 0/3", 64, {"search_count": 0})
            return (
                OrganizedNote(title="恢复笔记", category="Java", markdown="# 恢复笔记\n"),
                Usage(search_rounds=0),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", LyingOrganizer)
    await manager._process("job-1")
    job = manager.db.get_job("job-1")
    assert job["search_count"] == 2
    assert job["status"] == "awaiting_confirmation"


# --- 14. Organize / verify failure must not succeed ---


@pytest.mark.asyncio
async def test_quality_gate_failure_is_not_succeeded_and_writes_no_note(
    tmp_path: Path, monkeypatch
) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    work = seed_queued_job(manager, "job-1", "https://v.douyin.com/quality")
    seed_transcript(work, "已有转写")

    class BlockingOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            raise QualityGateError("整理结果未通过验收：缺少标签")

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", BlockingOrganizer)
    await manager._process("job-1")

    job = manager.db.get_job("job-1")
    assert job["status"] == "needs_action"
    assert job["final_path"] == ""
    assert not any(path for path in vault.rglob("*.md") if path.is_file())
    with pytest.raises(ValueError, match="待写入"):
        await manager.commit("job-1")
    assert manager.db.get_job("job-1")["status"] == "needs_action"


@pytest.mark.asyncio
async def test_organizer_exception_fails_job_without_vault_note(
    tmp_path: Path, monkeypatch
) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    work = seed_queued_job(manager, "job-1", "https://v.douyin.com/boom")
    seed_transcript(work, "已有转写")

    class ExplodingOrganizer:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            raise RuntimeError("核实阶段模型失败")

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", ExplodingOrganizer)
    await manager._process("job-1")

    job = manager.db.get_job("job-1")
    assert job["status"] == "failed"
    assert "核实阶段模型失败" in job["error"]
    assert job["final_path"] == ""
    assert not any(path for path in vault.rglob("*.md") if path.is_file())


# --- 15. Resume must not skip ASR incorrectly or repeat vault write ---


@pytest.mark.asyncio
async def test_resume_from_organized_does_not_repeat_asr_or_write_until_commit(
    tmp_path: Path,
) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    work = seed_queued_job(manager, "job-1", "https://v.douyin.com/resume-write")
    await manager._process("job-1")
    first = manager.db.get_job("job-1")
    assert first["status"] == "awaiting_confirmation"
    assert not any(path for path in vault.rglob("*.md") if path.is_file())
    FakeClient.transcribe_calls = 0
    FakeOrganizer.calls = 0
    FakeDownloader.calls = 0

    manager.db.update_job("job-1", status="queued")
    await manager._process("job-1")
    parked = manager.db.get_job("job-1")
    assert parked["status"] == "awaiting_confirmation"
    assert FakeClient.transcribe_calls == 0
    assert FakeOrganizer.calls == 0
    assert FakeDownloader.calls == 0
    assert parked["final_path"] == ""

    committed = await manager.commit("job-1")
    note = Path(committed["final_path"])
    _assert_path_inside_vault(note, vault)
    original = note.read_bytes()
    with pytest.raises(ValueError, match="已成功|无需重试|待写入"):
        await manager.commit("job-1")
    assert note.read_bytes() == original
    assert manager.db.get_job("job-1")["status"] == "succeeded"


@pytest.mark.asyncio
async def test_audio_only_checkpoint_does_not_skip_asr(tmp_path: Path) -> None:
    manager, _vault = make_manager(tmp_path)
    work = seed_queued_job(manager, "job-1", "https://v.douyin.com/need-asr")
    (work / "audio.mp3").write_bytes(b"audio")
    manager.db.update_job(
        "job-1",
        canonical_url="https://www.douyin.com/video/need-asr",
        video_id="need-asr",
        title="标题",
    )

    await manager._process("job-1")

    assert FakeDownloader.calls == 0
    assert FakeClient.transcribe_calls == 1
    assert FakeOrganizer.calls == 1
    assert manager.db.get_job("job-1")["status"] == "awaiting_confirmation"
    assert manager.db.get_job("job-1")["final_path"] == ""


@pytest.mark.asyncio
async def test_draft_parked_without_target_folder_can_still_be_opened(tmp_path: Path) -> None:
    manager, vault = make_manager(tmp_path, real_writer=True)
    work = seed_queued_job(manager, "parked", "https://v.douyin.com/parked")
    note = OrganizedNote(title="笔记", category="Java", markdown="# 笔记\n正文\n")
    JobCheckpointStore(manager.jobs_root, work, expected_job_id="parked").save_organized(
        note, Usage(), Analysis(proposed_title="笔记", category="Java", content_type="知识型")
    )
    (vault / "Java").rmdir()
    manager.db.update_job(
        "parked", status="awaiting_confirmation", target_path="", error="目标分类目录不存在：Java"
    )

    draft = await manager.draft("parked")

    assert draft["target_path"] == ""
    assert draft["category"] == "Java"
