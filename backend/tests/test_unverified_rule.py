"""“未核实” only for claims that were searched and contradicted by the sources found."""

import pytest

from app.config import settings
from app.models import Analysis, ContentUnit, Evidence, SearchSource, TranscriptionResult
from app.note_format import NoteFormatter
from app.note_unverified import apply_unverified_callouts
from app.organizer import TranscriptOrganizer
from app.organizer_research import _apply_evidence_updates, _invalid_unit_reason
from app.search_tools import ResearchLedger
from app.organizer_protocols import (
    align_analysis_sources,
    analysis_system_prompt,
    render_system_prompt,
    render_user_prompt,
    unverified_claim_texts,
)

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


def _analysis(text: str, claim_type: str = "external_fact") -> Analysis:
    return Analysis(
        "标题", "待归类", "知识讲解",
        content_units=[ContentUnit("u1", "number", text, verification_required=True, claim_type=claim_type)],
        verification_queries=[{"query": "q", "unit_ids": ["u1"]}],
    )


def _evidence(status: str, summary: str = "", unit_ids: list[str] | None = None) -> Evidence:
    return Evidence(
        "q", "核实", summary,
        sources=[SearchSource("来源", "https://a.example/doc")],
        status=status, critical=True,
        unit_ids=["u1"] if unit_ids is None else unit_ids,
    )


def test_personal_account_with_numbers_is_not_marked_even_if_misclassified() -> None:
    analysis = _analysis("我每天吃 5 个鸡蛋")
    assert unverified_claim_texts(analysis, []) == []
    assert unverified_claim_texts(analysis, [_evidence("unresolved", "没有找到相关来源")]) == []


def _aligned_conflict(text: str) -> tuple[Analysis, list[Evidence]]:
    analysis = _analysis(text)
    assert align_analysis_sources(analysis, TranscriptionResult.from_text(text)) == []
    url = "https://a.example/doc"
    quote = f"公开记录与“{text}”这句话相反。"
    ledger = ResearchLedger()
    ledger.store_query("q", [{"url": url, "title": "来源", "snippet": ""}])
    ledger.store_page(url, "来源", quote)
    evidence: list[Evidence] = []
    _apply_evidence_updates(
        analysis,
        evidence,
        [{"query": "q", "unit_ids": ["u1"], "source_urls": [url], "quote": quote, "status": "conflicted"}],
        ledger,
    )
    return analysis, evidence


@pytest.mark.parametrize(
    "text",
    [
        "我每天吃 5 个鸡蛋",
        "我月入三万",
        "我用了三个月感觉很好",
        "我是这么做的",
        "我每天吃 5 个鸡蛋，我每晚跑 3 公里",
        "我不喝咖啡",
        "I eat 5 eggs every day",
    ],
)
def test_aligned_personal_account_is_neither_searched_nor_marked_even_if_misclassified(
    text: str,
) -> None:
    analysis, evidence = _aligned_conflict(text)
    assert analysis.verification_queries == []
    assert analysis.content_units[0].claim_type == "personal_account"
    assert _invalid_unit_reason(analysis, ["u1"], "q")
    assert unverified_claim_texts(analysis, evidence) == []
    conflicted = [_evidence("conflicted")]
    assert unverified_claim_texts(analysis, conflicted) == []


@pytest.mark.parametrize(
    "text",
    [
        "这项技术的准确率为 99%",
        "我认为这项技术的准确率为 99%",
        "我们每天需要喝 8 杯水",
        "我每天吃 5 个鸡蛋，鸡蛋富含蛋白质",
        "我不喝咖啡，因为咖啡会导致失眠",
        "I think eggs can lower cholesterol",
        "I eat eggs because they reduce cholesterol",
    ],
)
def test_aligned_external_or_unclear_claims_are_still_searched_and_marked(text: str) -> None:
    analysis, evidence = _aligned_conflict(text)
    assert analysis.verification_queries
    assert _invalid_unit_reason(analysis, ["u1"], "q") == ""
    assert [item.status for item in evidence] == ["conflicted"]
    assert unverified_claim_texts(analysis, evidence) == [text]


@pytest.mark.parametrize(
    "evidence",
    [
        [],  # search disabled: no evidence at all
        [_evidence("unresolved", "预算用尽")],
        [_evidence("unresolved", "搜索失败")],
        [_evidence("unresolved", "证据不足以支持")],
    ],
)
def test_unsearched_or_inconclusive_claims_are_not_marked(evidence: list[Evidence]) -> None:
    analysis = _analysis("这项技术的准确率为 99%")
    assert unverified_claim_texts(analysis, evidence) == []
    assert "（未核实）" not in render_user_prompt("暂存", analysis, evidence)


def test_verified_claim_is_not_marked() -> None:
    assert unverified_claim_texts(_analysis("准确率为 99%"), [_evidence("verified")]) == []


def test_contradicted_claim_is_marked_and_must_not_be_asserted() -> None:
    analysis = _analysis("这项技术的准确率为 99%")
    evidence = [_evidence("verified", unit_ids=[]), _evidence("conflicted")]
    assert unverified_claim_texts(analysis, evidence) == ["这项技术的准确率为 99%"]
    prompt = render_user_prompt("暂存", analysis, evidence)
    assert "“来源不支持”清单" in prompt and "1. 这项技术的准确率为 99%" in prompt
    # Personal accounts stay unmarked even when a source contradicts them.
    personal = _analysis("我月入三万", claim_type="personal_account")
    assert unverified_claim_texts(personal, [_evidence("conflicted")]) == []


def test_model_marks_outside_the_list_are_dropped_without_a_warning() -> None:
    markdown = NOTE.replace("{body}", "我每天吃 5 个鸡蛋（未核实）。一般人每天需要 60 克蛋白质（未核实）。")
    result = apply_unverified_callouts(markdown, [], language="zh")
    assert result == NOTE.replace("{body}", "我每天吃 5 个鸡蛋。一般人每天需要 60 克蛋白质。")
    finalized = NoteFormatter.finalize_markdown(markdown, unverified_claims=[], **FINALIZE)
    assert "未核实" not in finalized


def test_listed_claims_get_one_stable_warning() -> None:
    body = "我每天吃 5 个鸡蛋（未核实）。\n\n这项技术准确率高达 99%（未核实）。"
    claims = ["这项技术的准确率为 99%"]
    first = NoteFormatter.finalize_markdown(NOTE.replace("{body}", body), unverified_claims=claims, **FINALIZE)
    assert first.count("[!warning] 未核实") == 1
    assert "（未核实）" not in first
    assert "我每天吃 5 个鸡蛋。\n\n这项技术准确率高达 99%。\n\n> [!warning] 未核实\n> “这项技术准确率高达 99%”" in first
    assert NoteFormatter.finalize_markdown(first, unverified_claims=claims, **FINALIZE) == first


def test_writer_prompts_only_mark_the_system_list() -> None:
    policy = settings.note_policy_path.read_text(encoding="utf-8")
    system = render_system_prompt(policy, language="zh")
    assert "写成作者的说法，不当确定事实" in system
    assert "其它句子一律不写 `（未核实）`" in system
    # Self-reported numbers are personal accounts, so analysis never sends them to research.
    analysis = analysis_system_prompt(policy, language="zh")
    for example in ("我每天吃 5 个鸡蛋", "我月入三万"):
        assert example in analysis


def test_inconclusive_evidence_raises_no_quality_warning_and_no_unverified_label() -> None:
    analysis = _analysis("这项技术的准确率为 99%")
    inconclusive = [_evidence("unresolved", "证据不足以支持该说法")]
    assert TranscriptOrganizer._content_unresolved_from_evidence(analysis, inconclusive, language="zh") == []
    assert TranscriptOrganizer._content_unresolved_from_evidence(analysis, [_evidence("conflicted")], language="zh") == [
        "公开来源与视频说法不一致：部分说法与查到的来源不符，见正文“未核实”提示"
    ]
    lines = NoteFormatter.format_evidence_lines([{"title": "某文章", "site": "a.example", "status": "unresolved"}], language="zh")
    assert lines and all("未核实" not in line for line in lines)
