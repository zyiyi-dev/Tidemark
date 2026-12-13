"""A draft publishes as a single snapshot, including for v2 jobs already on disk."""

import json
import os
from pathlib import Path

import pytest

from app import checkpoints, main
from app.checkpoints import CheckpointPathError, JobCheckpointStore
from app.models import Analysis, OrganizedNote, Usage
from app.pipeline import JobManager
from app.vault import content_sha256
from tests.fakes import make_database, seed_job


def _store(tmp_path: Path) -> JobCheckpointStore:
    work = tmp_path / "jobs" / "a"
    work.mkdir(parents=True, exist_ok=True)
    return JobCheckpointStore(work.parent, work, expected_job_id="a")


def _snapshot(title: str, tokens: int = 12):
    return (
        OrganizedNote(title, "待归类", f"# {title}\n\n草稿正文。\n"),
        Usage(input_tokens=tokens),
        Analysis(title, "待归类", "知识讲解"),
    )


def _check_v2_pair(store: JobCheckpointStore, title: str) -> None:
    markdown = store.organized_path.read_text(encoding="utf-8")
    payload = json.loads(store.organized_result_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 2
    assert payload["markdown_sha256"] == content_sha256(markdown)
    assert payload["note"]["markdown"] == markdown
    assert payload["note"]["title"] == title


def _interrupt_at_result(monkeypatch, store, *, after: bool) -> None:
    write = checkpoints.atomic_write_text

    def interrupt(path, text):
        if path != store.organized_result_path:
            return write(path, text)
        if after:
            write(path, text)
        raise OSError("interrupted at draft commit point")

    monkeypatch.setattr(checkpoints, "atomic_write_text", interrupt)


@pytest.mark.parametrize("after", [False, True])
async def test_edit_interrupted_at_json_commit_survives_reopen_and_another_commit(
    tmp_path: Path, monkeypatch, after: bool
) -> None:
    store = _store(tmp_path)
    vault = tmp_path / "vault"
    (vault / "待归类").mkdir(parents=True)
    db = make_database(tmp_path)
    seed_job(db, "a", "https://example.test/a", str(store.work_dir))
    db.update_job("a", status="awaiting_confirmation")
    store.save_organized(*_snapshot("原来的标题"))
    monkeypatch.setattr(main, "manager", JobManager(db, store.jobs_root, vault))
    with monkeypatch.context() as crash:
        _interrupt_at_result(crash, store, after=after)
        with pytest.raises(OSError, match="interrupted"):
            await main.commit_job_draft("a", main.DraftCommitRequest(title="用户修改后的标题"))

    assert db.get_job("a")["status"] == "awaiting_confirmation"
    assert not list(vault.rglob("*.md"))
    expected = "用户修改后的标题" if after else "原来的标题"
    for _ in range(2):
        monkeypatch.setattr(main, "manager", JobManager(make_database(tmp_path), store.jobs_root, vault))
        async with main.app.router.lifespan_context(main.app):
            draft = await main.get_job_draft("a")
            assert draft["title"] == expected and "草稿正文" in draft["markdown"]
            _check_v2_pair(store, expected)

    row = await main.commit_job_draft("a")
    assert row["status"] == "succeeded"
    assert expected in Path(row["final_path"]).read_text(encoding="utf-8")
    assert len(list(vault.rglob("*.md"))) == 1


@pytest.mark.parametrize("existing", [False, True])
def test_recover_the_committed_generation_even_after_a_second_failed_save(
    tmp_path: Path, monkeypatch, existing: bool
) -> None:
    store = _store(tmp_path)
    if existing:
        store.save_organized(*_snapshot("起点"))
    for title, after in [("已提交的版本", True), ("未提交的版本", False)]:
        with monkeypatch.context() as crash:
            _interrupt_at_result(crash, store, after=after)
            with pytest.raises(OSError, match="interrupted"):
                store.save_organized(*_snapshot(title, 123 if after else 456))
    assert _store(tmp_path).load_organized() == _snapshot("已提交的版本", 123)
    _check_v2_pair(store, "已提交的版本")


@pytest.mark.parametrize("tamper", ["mirror", "missing", "json", "pending", "link"])
def test_unfinished_mirror_is_bound_to_exact_previous_body_and_new_snapshot(
    tmp_path: Path, monkeypatch, tamper: str
) -> None:
    store = _store(tmp_path)
    store.save_organized(*_snapshot("原来的标题"))
    with monkeypatch.context() as crash:
        _interrupt_at_result(crash, store, after=True)
        with pytest.raises(OSError, match="interrupted"):
            store.save_organized(*_snapshot("新的标题"))

    (pending,) = store.work_dir.glob("*.pending")
    if tamper == "mirror":
        store.organized_path.write_text("未授权的变更", encoding="utf-8")
    elif tamper == "missing":
        store.organized_path.unlink()
    elif tamper == "json":
        payload = json.loads(store.organized_result_path.read_text(encoding="utf-8"))
        payload["usage"]["input_tokens"] = 999
        store.organized_result_path.write_text(json.dumps(payload), encoding="utf-8")
    elif tamper == "pending":
        pending.write_text("无关的正文", encoding="utf-8")
    else:
        target = tmp_path / "elsewhere.txt"
        pending.rename(target)
        pending.symlink_to(target)
        with pytest.raises(CheckpointPathError):
            store.load_organized()
        assert target.read_text(encoding="utf-8") == _snapshot("新的标题")[0].markdown
        return
    assert store.load_organized() is None


@pytest.mark.parametrize("entry", ["mirror", "result", "pending"])
def test_draft_never_reads_or_replaces_a_fifo(tmp_path: Path, monkeypatch, entry: str) -> None:
    store = _store(tmp_path)
    store.save_organized(*_snapshot("旧标题"))
    with monkeypatch.context() as crash:
        _interrupt_at_result(crash, store, after=True)
        with pytest.raises(OSError, match="interrupted"):
            store.save_organized(*_snapshot("新标题"))

    (pending,) = store.work_dir.glob("*.pending")
    path = {"mirror": store.organized_path, "result": store.organized_result_path, "pending": pending}[entry]
    path.unlink()
    os.mkfifo(path)

    # Fail before opening the pipe rather than blocking the suite on regression.
    original_open = Path.open

    def guard(candidate, *args, **kwargs):
        assert candidate != path, "attempted to open the FIFO"
        return original_open(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard)
    assert store.load_organized() is None
    with pytest.raises(OSError):
        store.save_organized(*_snapshot("新标题"))
    assert path.is_fifo()


def test_existing_v2_pair_requires_both_texts_and_hash_to_agree(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save_organized(*_snapshot("原来的标题"))
    _check_v2_pair(store, "原来的标题")
    assert not list(store.work_dir.glob("*.pending"))
    original = store.organized_result_path.read_text(encoding="utf-8")
    payload = json.loads(original)
    payload["note"]["markdown"] = "改动过的内嵌正文"
    store.organized_result_path.write_text(json.dumps(payload), encoding="utf-8")
    assert store.load_organized() is None
    store.organized_result_path.write_text(original, encoding="utf-8")
    store.organized_path.write_text("另一个版本", encoding="utf-8")
    assert store.load_organized() is None
    store.organized_path.unlink()
    assert store.load_organized() is None


def test_failed_mirror_rename_keeps_verified_preview_until_a_writable_restart(
    tmp_path: Path, monkeypatch
) -> None:
    store = _store(tmp_path)
    store.save_organized(*_snapshot("旧标题"))
    replace = checkpoints.os.replace

    def no_mirror(source, destination):
        if Path(destination) == store.organized_path:
            raise PermissionError("read-only mirror")
        return replace(source, destination)

    with monkeypatch.context() as blocked:
        blocked.setattr(checkpoints.os, "replace", no_mirror)
        with pytest.raises(PermissionError, match="read-only mirror"):
            store.save_organized(*_snapshot("新标题", 42))
        assert store.load_organized() == _snapshot("新标题", 42)
        assert store.organized_path.read_text(encoding="utf-8") == _snapshot("旧标题")[0].markdown
    assert _store(tmp_path).load_organized() == _snapshot("新标题", 42)
    _check_v2_pair(store, "新标题")
    assert not list(store.work_dir.glob("*.pending"))
