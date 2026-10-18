"""English notes: the words the system writes follow the job's note language."""

import ast
import asyncio
import io
import os
import sys
from pathlib import Path

import httpx
import pytest

from app import main
from app.config import _note_language_from_environment, note_output
from app.messages import msg
from app.note_format import NoteFormatter
from app.note_language import CHINESE, ENGLISH, wording
from app.note_markdown import inner_frontmatter, load_yaml_mapping
from app.note_quality_warnings import extract_quality_warnings, insert_quality_warning
from app.note_unverified import apply_unverified_callouts
from app.organizer_protocols import analysis_system_prompt, render_system_prompt, review_system_prompt
from app.pipeline import JobManager
from app.runtime_credentials import RuntimeCredentialStore
from tests.fakes import (
    FakeRuntimeCredentials,
    FakeWriter,
    bootstrap_payload,
    fake_downloader,
    fake_organizer,
    fake_transcriber,
    make_database,
    make_pipeline_job,
    restore_bootstrap_env,
)

SOURCE = "https://youtu.be/a"
# Fixed Chinese words the system writes; none may reach an English note.
CHINESE_FIXED = ("核心摘要", "## 总结", "原视频标题", "质量提示", "未核实", "补充", "已核实", "知识讲解", "视频原话")

ENGLISH_RENDER = f"""---
title: Compound interest basics
tags: [finance, saving, investing]
source: {SOURCE}
---
# Compound interest basics

> [!abstract] Key takeaways
> Start early; time matters more than rate.
> - Growth compounds on earlier growth.
> - Small rate gaps widen over decades.
> - Withdrawals reset the curve.

## How it grows

Money left alone earns returns on its earlier returns.

## Summary

Start saving now and leave it alone.
"""


def _frontmatter(markdown: str) -> dict:
    parsed = inner_frontmatter(markdown)
    assert parsed is not None
    return load_yaml_mapping(parsed[0])


def _finalize(markdown: str = ENGLISH_RENDER, **fields) -> str:
    options = {
        "fallback_title": "",
        "fallback_tags": ["finance"],
        "original_title": "复利入门：越早开始越好",
        "original_video_url": SOURCE,
        "content_type": "知识讲解",
        "evidence": [{"title": "Compound interest", "site": "www.investor.gov", "status": "verified"}],
        "language": "en",
        **fields,
    }
    return NoteFormatter.finalize_markdown(markdown, **options)


# Parameters named `language` that mean the spoken language of the audio, not the note's.
_SPOKEN_LANGUAGE_PARAMETERS = {("dashscope_client.py", "transcribe"), ("dashscope_client.py", "_build_asr_payload")}


def test_no_function_falls_back_to_a_note_language() -> None:
    """The note language is fixed at the job snapshot and the launch config, then passed down.

    A default anywhere below would let a call that forgets it write an English job in Chinese.
    """
    defaulted = []
    for path in sorted((Path(__file__).resolve().parents[1] / "app").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            positional = [*node.args.posonlyargs, *node.args.args]
            with_defaults = [arg.arg for arg in positional[len(positional) - len(node.args.defaults):]]
            with_defaults += [
                arg.arg for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults) if default is not None
            ]
            for name in with_defaults:
                if name in {"language", "note_language"} and (path.name, node.name) not in _SPOKEN_LANGUAGE_PARAMETERS:
                    defaulted.append(f"{path.name}:{node.lineno} {node.name}({name})")
    assert defaulted == []


def test_worker_without_a_note_language_does_not_start(monkeypatch) -> None:
    monkeypatch.delenv("TIDEMARK_NOTE_LANGUAGE", raising=False)
    with pytest.raises(ValueError, match="zh 或 en"):
        _note_language_from_environment()


def test_unknown_note_language_is_rejected() -> None:
    with pytest.raises(ValueError):
        wording("fr")
    with pytest.raises(ValueError):
        note_output.set_language("fr")


def test_english_finalize_writes_english_values_and_keeps_yaml_keys() -> None:
    final = _finalize()
    fields = _frontmatter(final)
    assert fields["content_type"] == "explainer"
    assert fields["evidence"] == ["Compound interest (investor.gov, verified)"]
    assert set(fields) >= {"title", "tags", "source", "content_type", "evidence"}
    assert "Original video title: 复利入门：越早开始越好" in final
    assert "> [!abstract] Key takeaways" in final and "## Summary" in final
    assert not any(token in final for token in CHINESE_FIXED), final
    assert NoteFormatter.validate_markdown(final, SOURCE, language="en") == []
    assert _finalize(final) == final


def test_english_evidence_labels_cover_every_status() -> None:
    items = [
        {"title": "A", "site": "a.example", "status": "unresolved"},
        {"title": "B", "site": "b.example", "status": "conflicted"},
    ]
    assert NoteFormatter.format_evidence_lines(items, language="en") == [
        "A (a.example, no supporting source found)",
        "B (b.example, conflicts with sources)",
    ]
    assert NoteFormatter.format_evidence_lines(items, language="zh") == ["A（a.example，未找到依据）", "B（b.example，来源不符）"]


def test_english_note_needs_the_english_summary_heading() -> None:
    assert not any(error.code == "note.summary_section" for error in NoteFormatter.validate_markdown(ENGLISH_RENDER, SOURCE, language="en"))
    errors = NoteFormatter.validate_markdown(ENGLISH_RENDER, SOURCE, language="zh")
    assert msg("note.summary_section", heading="## 总结") in errors
    chinese = ENGLISH_RENDER.replace("## Summary", "## 总结")
    assert msg("note.summary_section", heading="## Summary") in NoteFormatter.validate_markdown(
        chinese, SOURCE, language="en"
    )


def test_untitled_english_note_gets_an_english_title() -> None:
    assert NoteFormatter.fallback_note_title(language="en") == "Untitled video note"
    assert NoteFormatter.fallback_note_title(language="zh") == "未命名视频笔记"


def test_prompts_state_the_language_and_use_its_fixed_words() -> None:
    render = render_system_prompt("规则", language="en")
    assert "全文用英文写" in render
    for token in ("`## Summary`", "> [!abstract] Key takeaways", "> [!tip] Added context", "(unverified N)", "Quality warning"):
        assert token in render, token
    assert "核心摘要`" not in render and "`## 总结`" not in render
    analysis = analysis_system_prompt("规则", language="en")
    assert "笔记用英文写" in analysis and "content_units 的 text 保持字幕原文" in analysis
    assert ENGLISH.tag_rule in analysis
    review = review_system_prompt("规则", language="en")
    assert "Original video title:" in review and "[!warning] Unverified" in review
    assert "全文用中文写" in render_system_prompt("规则", language="zh") and "`## 总结`" in render_system_prompt("规则", language="zh")


def test_english_quality_warning_uses_english_words_and_is_idempotent() -> None:
    warning = f"{ENGLISH.conflict_prefix}: growth compounds on earlier growth"
    once = insert_quality_warning(ENGLISH_RENDER, [warning], language="en")
    assert f"> [!warning] {ENGLISH.quality_title}" in once and f"> {ENGLISH.quality_intro}" in once
    assert not any(token in once for token in CHINESE_FIXED)
    assert insert_quality_warning(once, [warning], language="en") == once
    assert extract_quality_warnings(once, language="en") == [warning]


def _with_body(sentence: str) -> str:
    return ENGLISH_RENDER.replace("Money left alone earns returns on its earlier returns.", sentence)


def test_english_unverified_mark_becomes_an_english_warning() -> None:
    claim = "The method is 99% accurate."
    once = apply_unverified_callouts(_with_body(f"The method is 99% accurate (unverified 1)."), [claim], language="en")
    assert "(unverified" not in once
    assert f"> [!warning] {ENGLISH.unverified_title}" in once and ENGLISH.unverified_single_suffix.strip() in once
    assert not any(token in once for token in CHINESE_FIXED)
    assert apply_unverified_callouts(once, [claim], language="en") == once


def test_cross_language_mark_names_the_claim_and_quotes_it() -> None:
    claim = "这项技术的准确率为 99%"
    once = apply_unverified_callouts(_with_body("This technique is 99% accurate (unverified 1)."), [claim], language="en")
    assert f"> [!warning] {ENGLISH.unverified_title}" in once
    assert ENGLISH.unverified_original.format(claim=claim) in once
    assert "This technique is 99% accurate" in once and "(unverified" not in once
    assert apply_unverified_callouts(once, [claim], language="en") == once


def test_cross_language_mark_without_the_claims_numbers_is_dropped() -> None:
    claim = "这项技术的准确率为 99%"
    once = apply_unverified_callouts(_with_body("This technique works well (unverified 1)."), [claim], language="en")
    assert "(unverified" not in once
    # The claim is still warned about, in the leftover list before the summary.
    assert ENGLISH.unverified_leftover_intro in once and claim in once
    assert once.index(ENGLISH.unverified_leftover_intro) < once.index("## Summary")
    assert apply_unverified_callouts(once, [claim], language="en") == once


def test_chinese_wording_is_unchanged() -> None:
    assert (CHINESE.summary_heading, CHINESE.abstract_title, CHINESE.quality_title, CHINESE.unverified_title) == (
        "## 总结", "核心摘要", "质量提示", "未核实",
    )
    assert CHINESE.content_type_labels == {}


# --- The job snapshot and the settings channel -------------------------------------------------


@pytest.fixture
def restore_language():
    original = note_output.language
    try:
        yield
    finally:
        note_output.set_language(original)


@pytest.mark.asyncio
async def test_new_jobs_keep_the_language_they_were_submitted_under(tmp_path: Path, restore_language) -> None:
    manager = JobManager(make_database(tmp_path), jobs_root=tmp_path / "jobs")
    note_output.set_language("en")
    (english,), _skipped, _failed = await manager.create_jobs(["https://youtu.be/en"])
    note_output.set_language("zh")
    (chinese,), _skipped, _failed = await manager.create_jobs(["https://youtu.be/zh"])

    assert english["details"]["note_language"] == "en"
    assert chinese["details"]["note_language"] == "zh"
    assert manager.db.get_job(english["id"])["details"]["note_language"] == "en"


ENGLISH_DRAFT = _finalize()


@pytest.mark.asyncio
async def test_job_language_reaches_the_organizer_not_the_current_setting(
    tmp_path: Path, monkeypatch, restore_language
) -> None:
    base = fake_organizer(markdown=ENGLISH_DRAFT, input_tokens=1, output_tokens=1)
    seen: list[str] = []

    class RecordingOrganizer(base):
        def __init__(self, client, **kwargs) -> None:
            seen.append(kwargs["note_language"])
            super().__init__(client, **kwargs)

    monkeypatch.setattr("app.pipeline.runtime_credentials", FakeRuntimeCredentials())
    monkeypatch.setattr("app.pipeline.DashScopeClient", fake_transcriber(transcript="transcript", asr_seconds=1))
    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", RecordingOrganizer)
    manager, job_id, _work = make_pipeline_job(tmp_path, fake_downloader(), FakeWriter)
    manager.db.update_job(job_id, details_json={"note_language": "en"})
    note_output.set_language("zh")

    await manager._process(job_id)
    assert seen == ["en"]
    committed = await manager.commit(job_id)
    assert committed["status"] == "succeeded"
    written = manager.writer.target.read_text(encoding="utf-8")
    assert "## Summary" in written and not any(token in written for token in CHINESE_FIXED)


def test_note_language_api_updates_status_and_rejects_unknown_value(monkeypatch, restore_language) -> None:
    monkeypatch.setattr(main, "find_media_tool", lambda _name: None)
    monkeypatch.setattr(main, "CHROME_PATHS", ())

    async def verify() -> None:
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            updated = await client.post("/api/settings/note-language", json={"note_language": "en"})
            assert (updated.status_code, updated.json()) == (200, {"note_language": "en"})
            assert (await client.get("/api/settings/status")).json()["note_language"] == "en"
            invalid = await client.post("/api/settings/note-language", json={"note_language": "fr"})
            assert invalid.status_code == 422
            assert note_output.language == "en"

    asyncio.run(verify())


def test_bootstrap_exports_a_valid_note_language(monkeypatch, tmp_path: Path) -> None:
    import run as launcher

    monkeypatch.setattr("app.runtime_credentials.runtime_credentials", RuntimeCredentialStore())
    restore_bootstrap_env(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(bootstrap_payload(tmp_path, note_language="en")))
    launcher._bootstrap_from_parent()
    assert os.environ["TIDEMARK_NOTE_LANGUAGE"] == "en"

    restore_bootstrap_env(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(bootstrap_payload(tmp_path, note_language="fr")))
    with pytest.raises(SystemExit, match="笔记语言无效"):
        launcher._bootstrap_from_parent()


def test_environment_note_language_is_validated(monkeypatch) -> None:
    monkeypatch.setenv("TIDEMARK_NOTE_LANGUAGE", "zh")
    assert _note_language_from_environment() == "zh"
    monkeypatch.setenv("TIDEMARK_NOTE_LANGUAGE", "en")
    assert _note_language_from_environment() == "en"
    monkeypatch.setenv("TIDEMARK_NOTE_LANGUAGE", "fr")
    with pytest.raises(ValueError, match="zh 或 en"):
        _note_language_from_environment()
