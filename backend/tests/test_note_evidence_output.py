from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import sys

import httpx
import pytest
import yaml

from app import main
from app.checkpoints import JobCheckpointStore
from app.config import _note_evidence_enabled_from_environment, note_output
from app.note_format import NoteFormatter
from app.pipeline import JobManager
from app.runtime_credentials import RuntimeCredentialStore, runtime_credentials
from tests.fakes import (
    TEST_BOOTSTRAP_API_KEY,
    FakeRuntimeCredentials,
    FakeWriter,
    bootstrap_payload as _bootstrap_payload,
    fake_downloader,
    fake_organizer,
    fake_transcriber,
    make_pipeline_job,
    restore_bootstrap_env,
)

_BOOTSTRAP_ENV_KEYS = (
    "TIDEMARK_PORT",
    "TIDEMARK_DATA_DIR",
    "TIDEMARK_VAULT_PATH",
    "TIDEMARK_CATEGORY_MANIFEST",
    "TIDEMARK_FALLBACK_PATH",
    "TIDEMARK_VAULT_INDEX_ENABLED",
    "TIDEMARK_VAULT_METADATA_CONTEXT_ENABLED",
    "TIDEMARK_VAULT_CONTEXT_ENABLED",
    "TIDEMARK_DOWNLOAD_METHOD",
    "TIDEMARK_NOTE_EVIDENCE_ENABLED",
)
CONTENT_WARNING = "重要证据局限：需要人工复核"


NOTE_MARKDOWN = """---
title: 恢复笔记
tags: [人工智能, 工作流, 知识管理]
source: https://v.douyin.com/a/
verification: unresolved
evidence:
  - "官方文档（docs.python.org，已核实）"
---
# 恢复笔记

> [!abstract] 核心摘要
> 结论。
> - 一
> - 二
> - 三

> [!warning] 质量提示
> 以下内容仍需人工复核：
> - 重要证据局限：需要人工复核

## 正文

正文。

## 总结

总结。
"""


FakeClient = fake_transcriber(transcript="恢复后的转写", asr_seconds=12)
FakeOrganizer = fake_organizer(
    markdown=NOTE_MARKDOWN,
    input_tokens=10,
    output_tokens=5,
    unresolved=[CONTENT_WARNING],
    fixed_search_rounds=1,
)
FakeDownloader = fake_downloader()


@pytest.fixture(autouse=True)
def restore_note_output():
    original = note_output.evidence_enabled
    try:
        yield
    finally:
        note_output.set_evidence_enabled(original)


@pytest.fixture(autouse=True)
def reset_fakes(monkeypatch):
    FakeDownloader.calls = 0
    FakeClient.transcribe_calls = 0
    FakeOrganizer.calls = 0
    monkeypatch.setattr("app.pipeline.runtime_credentials", FakeRuntimeCredentials())
    monkeypatch.setattr("app.pipeline.DashScopeClient", FakeClient)
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", FakeOrganizer)


def make_job(tmp_path: Path) -> tuple[JobManager, str, Path]:
    return make_pipeline_job(tmp_path, FakeDownloader, FakeWriter)


def _frontmatter(markdown: str) -> dict:
    return yaml.safe_load(markdown.split("---", 2)[1])


def _assert_source_and_quality_kept(markdown: str) -> None:
    loaded = _frontmatter(markdown)
    assert loaded.get("source")
    assert loaded.get("verification") == "unresolved"
    warnings = NoteFormatter.extract_quality_warnings(markdown)
    assert warnings
    assert any(CONTENT_WARNING in item for item in warnings)


def _track_bootstrap_env(monkeypatch: pytest.MonkeyPatch) -> None:
    restore_bootstrap_env(monkeypatch, _BOOTSTRAP_ENV_KEYS)


def _bootstrap_note_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **overrides: object
) -> None:
    import run as launcher

    monkeypatch.setattr("app.runtime_credentials.runtime_credentials", RuntimeCredentialStore())
    _track_bootstrap_env(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(_bootstrap_payload(tmp_path, **overrides)))
    launcher._bootstrap_from_parent()


def test_note_evidence_defaults_to_enabled() -> None:
    assert note_output.evidence_enabled is True
    assert _note_evidence_enabled_from_environment() is True


def test_bootstrap_note_evidence_false_matches_runtime_credentials(
    monkeypatch, tmp_path: Path
) -> None:
    _bootstrap_note_evidence(
        monkeypatch, tmp_path, note_evidence_enabled=False
    )
    assert os.environ.get("TIDEMARK_NOTE_EVIDENCE_ENABLED") == "0"
    assert note_output.evidence_enabled is False
    assert TEST_BOOTSTRAP_API_KEY not in json.dumps(dict(os.environ))
    assert os.environ.get("TIDEMARK_DOWNLOAD_METHOD") == "yt_dlp"


def test_bootstrap_note_evidence_rejects_non_bool(monkeypatch, tmp_path: Path) -> None:
    import run as launcher

    _track_bootstrap_env(monkeypatch)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(_bootstrap_payload(tmp_path, note_evidence_enabled="false")),
    )
    with pytest.raises(SystemExit, match="启动配置无效"):
        launcher._bootstrap_from_parent()


def test_environment_note_evidence_flag_is_validated(monkeypatch) -> None:
    monkeypatch.delenv("TIDEMARK_NOTE_EVIDENCE_ENABLED", raising=False)
    assert _note_evidence_enabled_from_environment() is True

    monkeypatch.setenv("TIDEMARK_NOTE_EVIDENCE_ENABLED", "0")
    assert _note_evidence_enabled_from_environment() is False

    monkeypatch.setenv("TIDEMARK_NOTE_EVIDENCE_ENABLED", "1")
    assert _note_evidence_enabled_from_environment() is True

    monkeypatch.setenv("TIDEMARK_NOTE_EVIDENCE_ENABLED", "maybe")
    with pytest.raises(ValueError, match="必须是 1 或 0"):
        _note_evidence_enabled_from_environment()


def test_apply_evidence_output_only_drops_frontmatter_evidence() -> None:
    kept = JobManager._apply_evidence_output(NOTE_MARKDOWN, enabled=True)
    assert kept == NOTE_MARKDOWN
    assert _frontmatter(kept)["evidence"]

    omitted = JobManager._apply_evidence_output(NOTE_MARKDOWN, enabled=False)
    loaded = _frontmatter(omitted)
    assert "evidence" not in loaded
    _assert_source_and_quality_kept(omitted)
    assert "官方文档" not in omitted


def test_evidence_url_allowlist_ignores_host_case_port_and_slash() -> None:
    markdown = NOTE_MARKDOWN.replace(
        "正文。",
        "[来源](https://Docs.Python.org:443/3/)正文。",
    )
    allowed = {"https://docs.python.org/3"}
    assert NoteFormatter.validate_markdown(markdown, allowed_external_urls=allowed) == []
    assert (
        NoteFormatter.remove_body_urls(markdown, allowed_external_urls=allowed)
        == markdown
    )


def test_runtime_configure_applies_note_evidence_flag() -> None:
    original_snapshot = runtime_credentials._snapshot
    try:
        runtime_credentials.configure(
            api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
            session_token="t" * 64,
            startup_proof_secret="p" * 64,
            note_evidence_enabled=False,
        )
        assert note_output.evidence_enabled is False

        runtime_credentials.configure(
            api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
            session_token="t" * 64,
            startup_proof_secret="p" * 64,
        )
        assert note_output.evidence_enabled is False

        note_output.set_evidence_enabled(True)
        assert note_output.evidence_enabled is True
    finally:
        runtime_credentials._snapshot = original_snapshot


def test_note_evidence_api_updates_status_and_rejects_unknown_value(monkeypatch) -> None:
    monkeypatch.setattr(main.DouyinDownloader, "_find_media_tool", lambda _name: None)
    monkeypatch.setattr(main, "CHROME_PATHS", ())
    original = note_output.evidence_enabled

    async def verify() -> None:
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            status = await client.get("/api/settings/status")
            assert status.status_code == 200
            assert status.json()["note_evidence_enabled"] is True

            updated = await client.post(
                "/api/settings/note-evidence", json={"note_evidence_enabled": False}
            )
            assert updated.status_code == 200
            assert updated.json() == {"note_evidence_enabled": False}
            assert (await client.get("/api/settings/status")).json()[
                "note_evidence_enabled"
            ] is False

            restored = await client.post(
                "/api/settings/note-evidence", json={"note_evidence_enabled": True}
            )
            assert restored.status_code == 200
            assert restored.json() == {"note_evidence_enabled": True}

            invalid = await client.post(
                "/api/settings/note-evidence", json={"note_evidence_enabled": "unknown"}
            )
            assert invalid.status_code == 422

    try:
        asyncio.run(verify())
    finally:
        note_output.set_evidence_enabled(original)


@pytest.mark.asyncio
async def test_generated_draft_omits_evidence_when_disabled_but_keeps_checkpoint(
    tmp_path: Path,
) -> None:
    manager, job_id, work = make_job(tmp_path)
    note_output.set_evidence_enabled(False)
    await manager._process(job_id)

    assert FakeOrganizer.calls == 1
    draft = await manager.draft(job_id)
    loaded = _frontmatter(draft["markdown"])
    assert "evidence" not in loaded
    _assert_source_and_quality_kept(draft["markdown"])
    assert draft["unresolved"] == [CONTENT_WARNING]

    restored, _usage, _analysis = JobCheckpointStore(
        manager.jobs_root, work, expected_job_id=job_id
    ).load_organized()
    assert _frontmatter(restored.markdown)["evidence"]

    note_output.set_evidence_enabled(True)
    enabled_draft = await manager.draft(job_id)
    assert _frontmatter(enabled_draft["markdown"])["evidence"]


@pytest.mark.asyncio
async def test_commit_default_keeps_evidence_source_and_quality(tmp_path: Path) -> None:
    manager, job_id, _work = make_job(tmp_path)
    await manager._process(job_id)
    committed = await manager.commit(job_id)

    assert committed["status"] == "succeeded"
    written = manager.writer.target.read_text(encoding="utf-8")
    assert _frontmatter(written)["evidence"]
    _assert_source_and_quality_kept(written)
    assert committed["details"]["unresolved"] == [CONTENT_WARNING]


@pytest.mark.asyncio
async def test_commit_existing_draft_respects_current_switch_and_leaves_other_notes(
    tmp_path: Path,
) -> None:
    existing = tmp_path / "vault" / "already.md"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing_text = (
        "---\nsource: https://v.douyin.com/old\nevidence: [旧证据]\n---\n# 旧笔记\n"
    )
    existing.write_text(existing_text, encoding="utf-8")

    manager, job_id, _work = make_job(tmp_path)
    await manager._process(job_id)
    assert "evidence" in _frontmatter((await manager.draft(job_id))["markdown"])

    note_output.set_evidence_enabled(False)
    committed = await manager.commit(job_id)
    assert committed["status"] == "succeeded"
    written = manager.writer.target.read_text(encoding="utf-8")
    loaded = _frontmatter(written)
    assert "evidence" not in loaded
    _assert_source_and_quality_kept(written)
    assert committed["details"]["unresolved"] == [CONTENT_WARNING]
    assert existing.read_text(encoding="utf-8") == existing_text
