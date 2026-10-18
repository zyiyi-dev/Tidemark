"""A contradicted claim is warned once; only listed claims keep 未核实 callouts; one name for conflicted."""

from pathlib import Path

from app.models import Analysis, ContentUnit, Evidence, SearchSource
from app.note_format import NoteFormatter
from app.note_language import ALL_WORDINGS
from app.note_quality_warnings import extract_quality_warnings, insert_quality_warning
from app.note_unverified import apply_unverified_callouts
from app.organizer import TranscriptOrganizer
from app.organizer_protocols import unverified_claim_texts

ROOT = Path(__file__).resolve().parents[2]

NOTE = """---
title: 测试文章
tags: [人工智能, 工作流, 知识管理]
source: https://v.douyin.com/a/
---
# 测试文章

> [!abstract] 核心摘要
> 一句话结论。

## 正文

{body}

## 总结

总结内容。
"""

FINALIZE = {
    "fallback_title": "测试文章",
    "fallback_tags": ["人工智能", "工作流", "知识管理"],
    "original_title": "",
    "original_video_url": "https://v.douyin.com/a/",
    "language": "zh",
}
SUFFIX = "与查到的来源不符，引用或照做前请自行核对。"
CLAIM = "这项技术的准确率为 99%"


def _conflicted(query: str, unit_ids: list[str], reason: str = "核实") -> Evidence:
    return Evidence(
        query, reason, "来源称 80%",
        sources=[SearchSource("来源", "https://a.example/doc")],
        status="conflicted", unit_ids=unit_ids,
    )


def test_listed_contradiction_is_summarized_once_and_unlisted_ones_stay_itemized() -> None:
    analysis = Analysis(
        "标题", "待归类", "知识讲解",
        content_units=[ContentUnit("u1", "number", CLAIM, verification_required=True)],
    )
    evidence = [_conflicted("q1", ["u1"]), _conflicted("q2", [], reason="某机构称该产品已停产")]
    assert unverified_claim_texts(analysis, evidence) == [CLAIM]

    warnings = TranscriptOrganizer._content_unresolved_from_evidence(analysis, evidence, language="zh")
    assert all(CLAIM not in warning for warning in warnings)
    assert "公开来源与视频说法不一致：某机构称该产品已停产" in warnings
    assert len(warnings) == 2

    # The summary is still a content warning, so the job keeps "含质量提示".
    markdown = insert_quality_warning(NOTE.replace("{body}", CLAIM + "。"), warnings, language="zh")
    assert len(extract_quality_warnings(markdown, language="zh")) == 2
    assert markdown.count(CLAIM) == 1


def test_model_written_callout_keeps_only_listed_items() -> None:
    body = (
        "正文一句。\n\n> [!warning] 未核实\n> 以下说法暂未证实：\n"
        "> - 我每天吃 5 个鸡蛋\n> - 这项技术准确率高达 99%\n\n"
        "另一段。\n\n> [!warning] 未核实\n> “一般人每天需要 60 克蛋白质”没有来源。"
    )
    first = apply_unverified_callouts(NOTE.replace("{body}", body), [CLAIM], language="zh")
    assert "我每天吃 5 个鸡蛋" not in first
    assert "60 克蛋白质" not in first
    assert first.count("[!warning] 未核实") == 1
    assert f"> [!warning] 未核实\n> “这项技术准确率高达 99%”{SUFFIX}\n\n另一段。" in first
    assert "另一段。\n\n## 总结" in first
    assert apply_unverified_callouts(first, [CLAIM], language="zh") == first


def test_without_listed_claims_no_unverified_callout_survives() -> None:
    body = "正文一句（未核实）。\n\n> [!warning] 未核实\n> “某个说法”" + SUFFIX
    finalized = NoteFormatter.finalize_markdown(NOTE.replace("{body}", body), unverified_claims=[], **FINALIZE)
    assert "未核实" not in finalized
    assert "正文一句。\n\n## 总结" in finalized


def test_system_callouts_are_stable_across_refinalize() -> None:
    long_sentence = "作者说" + "这项技术在各种复杂场景下都表现稳定" * 5 + "，准确率为 99%"
    body = f"{long_sentence}（未核实）。\n\n短句段落。"
    claims = [long_sentence, CLAIM, "从未出现在正文里的说法"]
    first = NoteFormatter.finalize_markdown(NOTE.replace("{body}", body), unverified_claims=claims, **FINALIZE)
    assert first.count("[!warning] 未核实") == 2
    assert NoteFormatter.finalize_markdown(first, unverified_claims=claims, **FINALIZE) == first


def test_conflicted_has_one_name_in_notes_and_app() -> None:
    lines = NoteFormatter.format_evidence_lines([{"title": "某文章", "site": "a.example", "status": "conflicted"}], language="zh")
    assert lines == ["某文章（a.example，来源不符）"]
    research = (ROOT / "macos/Sources/TidemarkApp/Research.swift").read_text(encoding="utf-8")
    assert 'case "conflicted": "来源不符"' in research
    strings = ROOT / "macos/Sources/TidemarkApp/Resources"
    assert '"来源不符" = "Contradicted by sources";' in (strings / "en.lproj/Localizable.strings").read_text()
    assert '"来源不符" = "来源不符";' in (strings / "zh-Hans.lproj/Localizable.strings").read_text()
    for words in ALL_WORDINGS:
        assert set(words.evidence_status_labels) == {"verified", "unresolved", "conflicted"}
