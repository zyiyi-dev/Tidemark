from dataclasses import replace

import pytest

from app.models import (
    Analysis,
    CategoryDecision,
    ContentUnit,
    Evidence,
    OrganizedNote,
    TranscriptionResult,
    Usage,
    VideoMetadata,
)
from app.note_format import NoteFormatter
from app.note_quality_warnings import extract_quality_warnings, insert_quality_warning, remove_quality_warnings
from app.note_markdown import split_frontmatter_block
from app.organizer import TranscriptOrganizer
from app.organizer_research import ResearchControl
from app.pipeline import JobManager
from tests.fakes import write_note_policy


VALID = """---
title: 测试文章
tags: [人工智能, 工作流, 知识管理]
source: https://v.douyin.com/a/
---
# 测试文章

> [!abstract] 核心摘要
> 一句话结论。
> - 要点一
> - 要点二
> - 要点三

## 正文

正文内容。

## 总结

总结内容。
"""

DETAILED = VALID.replace(
    "正文内容。",
    "先讲步骤。\n\n准确率为 99%。\n\n最低缴费年限政策进展。",
)
UNLOCATABLE = "重要证据局限：原视频中的一个局部细节"
LIMITED_RATE = "重要证据局限：准确率为 99%"
CONFLICT_RATE = "公开来源与视频说法不一致：准确率为 99%"
CONFLICT_POLICY = "公开来源与视频说法不一致：最低缴费年限政策进展"
ANCHORS = ["先讲步骤。", "准确率为 99%", "最低缴费年限政策进展"]


def test_unlocatable_content_warning_stays_after_abstract() -> None:
    warned = insert_quality_warning(DETAILED, [UNLOCATABLE], anchors=ANCHORS, language="zh")
    assert warned.index("[!abstract]") < warned.index("[!warning]") < warned.index("## 正文")
    assert warned.index(UNLOCATABLE) < warned.index("## 正文")
    assert NoteFormatter.validate_markdown(warned, language="zh") == []
    assert extract_quality_warnings(warned, language="zh") == [UNLOCATABLE]


def test_local_warning_follows_matching_body_and_keeps_detail() -> None:
    warned = insert_quality_warning(
        DETAILED,
        [UNLOCATABLE, LIMITED_RATE],
        anchors=ANCHORS,
        language="zh",
    )
    assert "准确率为 99%。" in warned
    assert "先讲步骤。" in warned
    assert "最低缴费年限政策进展。" in warned
    assert warned.index(UNLOCATABLE) < warned.index("## 正文")
    assert warned.index("## 正文") < warned.index("准确率为 99%。") < warned.index(LIMITED_RATE)
    assert warned.index(LIMITED_RATE) < warned.index("最低缴费年限政策进展。")
    assert warned.count("> [!warning] 质量提示") == 2
    assert NoteFormatter.validate_markdown(warned, language="zh") == []
    assert extract_quality_warnings(warned, language="zh") == [UNLOCATABLE, LIMITED_RATE]


def test_local_warnings_follow_video_anchor_order() -> None:
    warned = insert_quality_warning(
        DETAILED,
        [CONFLICT_POLICY, LIMITED_RATE, UNLOCATABLE],
        anchors=ANCHORS,
        language="zh",
    )
    extracted = extract_quality_warnings(warned, language="zh")
    assert extracted == [UNLOCATABLE, LIMITED_RATE, CONFLICT_POLICY]
    assert warned.index(LIMITED_RATE) < warned.index(CONFLICT_POLICY)
    assert "准确率为 99%。" in warned
    assert "最低缴费年限政策进展。" in warned


def test_unlocatable_warning_stays_visible_at_head() -> None:
    missing = "重要证据局限：从未出现过的局部细节XYZ"
    warned = insert_quality_warning(DETAILED, [missing], anchors=ANCHORS, language="zh")
    assert missing in warned
    assert warned.index("[!abstract]") < warned.index(missing) < warned.index("## 正文")
    assert extract_quality_warnings(warned, language="zh") == [missing]
    assert "先讲步骤。" in warned


def test_abstract_only_match_is_not_forged_into_body() -> None:
    markdown = VALID.replace("> 一句话结论。", "> 准确率为 99%。").replace(
        "正文内容。",
        "其他正文，不含该数字。",
    )
    warned = insert_quality_warning(
        markdown,
        [LIMITED_RATE],
        anchors=ANCHORS,
        language="zh",
    )
    _, body = split_frontmatter_block(warned)
    after_abstract = body.split("## 正文", 1)[1]
    assert LIMITED_RATE in body
    assert LIMITED_RATE not in after_abstract
    assert "其他正文，不含该数字。" in after_abstract


def test_same_paragraph_groups_local_warnings() -> None:
    markdown = VALID.replace(
        "正文内容。",
        "准确率为 99%，同时提到最低缴费年限政策进展。",
    )
    warned = insert_quality_warning(
        markdown,
        [CONFLICT_POLICY, LIMITED_RATE],
        anchors=ANCHORS,
        language="zh",
    )
    assert warned.count("> [!warning] 质量提示") == 1
    block_start = warned.index("> [!warning] 质量提示")
    assert warned.index("准确率为 99%，同时提到最低缴费年限政策进展。") < block_start
    assert extract_quality_warnings(warned, language="zh") == [LIMITED_RATE, CONFLICT_POLICY]


def test_split_warning_insert_is_idempotent() -> None:
    first = insert_quality_warning(
        DETAILED,
        [UNLOCATABLE, LIMITED_RATE, CONFLICT_POLICY],
        anchors=ANCHORS,
        language="zh",
    )
    second = insert_quality_warning(
        first,
        [UNLOCATABLE, LIMITED_RATE, CONFLICT_POLICY],
        anchors=ANCHORS,
        language="zh",
    )
    assert second == first
    stripped = remove_quality_warnings(first)
    assert "[!warning] 质量提示" not in stripped
    assert "准确率为 99%。" in stripped
    assert "最低缴费年限政策进展。" in stripped
    restored = insert_quality_warning(
        stripped,
        extract_quality_warnings(first, language="zh"),
        anchors=ANCHORS,
        language="zh",
    )
    assert restored == first


def test_draft_reapply_keeps_local_warning_when_detail_remains() -> None:
    original = insert_quality_warning(
        DETAILED,
        [UNLOCATABLE, LIMITED_RATE],
        anchors=ANCHORS,
        language="zh",
    )
    unresolved = extract_quality_warnings(original, language="zh")
    _, body = split_frontmatter_block(original)
    edited_body = body.replace("先讲步骤。", "先讲修订后的步骤。")
    note = OrganizedNote("测试文章", "Java", original, unresolved=unresolved)
    edited = JobManager._apply_draft_edits(
        replace(note),
        title=None,
        category=None,
        language="zh",
        body=edited_body,
    )
    assert "先讲修订后的步骤。" in edited.markdown
    assert "准确率为 99%。" in edited.markdown
    assert extract_quality_warnings(edited.markdown, language="zh") == unresolved
    assert edited.markdown.index("## 正文") < edited.markdown.index("准确率为 99%。")
    assert edited.markdown.index("准确率为 99%。") < edited.markdown.index(LIMITED_RATE)
    assert edited.markdown.index(UNLOCATABLE) < edited.markdown.index("## 正文")


def test_draft_body_can_remove_a_warning_without_it_being_reinserted() -> None:
    original = insert_quality_warning(
        DETAILED,
        [LIMITED_RATE],
        anchors=ANCHORS,
        language="zh",
    )
    unresolved = extract_quality_warnings(original, language="zh")
    _, body = split_frontmatter_block(original)
    edited_body = remove_quality_warnings(body)
    note = OrganizedNote("测试文章", "Java", original, unresolved=unresolved)
    edited = JobManager._apply_draft_edits(
        replace(note),
        title=None,
        category=None,
        language="zh",
        body=edited_body,
    )
    assert "准确率为 99%。" in edited.markdown
    assert LIMITED_RATE not in edited.markdown
    assert extract_quality_warnings(edited.markdown, language="zh") == []


def test_warnings_survive_without_evidence_yaml() -> None:
    markdown = NoteFormatter.finalize_markdown(
        DETAILED,
        fallback_title="测试文章",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="原视频",
        original_video_url="https://www.douyin.com/video/123",
        evidence=[{"title": "官方文档", "site": "docs.python.org", "status": "unresolved"}],
        language="zh",
    )
    warned = insert_quality_warning(
        markdown,
        [UNLOCATABLE, LIMITED_RATE],
        anchors=ANCHORS,
        language="zh",
    )
    stripped = NoteFormatter.omit_evidence(warned)
    assert "evidence:" not in stripped.split("---", 2)[1]
    assert "source:" in stripped
    assert extract_quality_warnings(stripped, language="zh") == [UNLOCATABLE, LIMITED_RATE]
    assert stripped.index(UNLOCATABLE) < stripped.index("## 正文")
    assert stripped.index("准确率为 99%。") < stripped.index(LIMITED_RATE)
    assert "准确率为 99%。" in stripped
    assert NoteFormatter.validate_markdown(
        stripped,
        expected_original_video_url="https://www.douyin.com/video/123",
        language="zh",
    ) == []


@pytest.mark.asyncio
async def test_organizer_summarizes_listed_conflict_and_keeps_claim(tmp_path) -> None:
    class NoCallClient:
        async def generate(self, *_args, **_kwargs):
            raise AssertionError("已恢复终态时不应重复调用模型")

    organizer = TranscriptOrganizer(
        NoCallClient(),
        write_note_policy(tmp_path),
        research_control=ResearchControl(force_finish=True),
        note_language="zh",
    )

    def keep_decision(analysis, *_args, **_kwargs):
        return analysis.category_decision

    organizer._resolve_category = keep_decision  # type: ignore[method-assign]
    analysis = Analysis(
        proposed_title="测试文章",
        category="Java",
        content_type="观点型",
        tags=["人工智能", "工作流", "知识管理"],
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="number",
                text="准确率为 99%",
                source_segment_ids=["s1"],
                importance="core",
                verification_required=True,
                claim_type="external_fact",
            ),
            ContentUnit(
                unit_id="u2",
                kind="claim",
                text="最低缴费年限政策进展",
                source_segment_ids=["s2"],
                importance="core",
                claim_type="external_fact",
            ),
        ],
        verification_queries=[
            {
                "query": "准确率 99%",
                "reason": "核心数字",
                "critical": True,
                "unit_ids": ["u1"],
            }
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )

    async def progress(*_args, **_kwargs):
        return None

    note, _, _, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
        ),
        TranscriptionResult.from_text("作者声称准确率为 99%，并提到最低缴费年限政策进展。"),
        progress,
        initial_analysis=analysis,
        initial_evidence=[
            Evidence(
                query="准确率 99%",
                reason="核心数字",
                summary="没有来源",
                status="conflicted",
                critical=True,
                unit_ids=["u1"],
            )
        ],
        initial_usage=Usage(
            review_used=True,
            review_status="pass",
        ),
        initial_markdown=DETAILED,
    )

    assert "准确率为 99%" in note.markdown
    assert "最低缴费年限政策进展。" in note.markdown
    # The contradicted claim is warned once, in the body; the head keeps one summary line,
    # so the job still finishes "with quality warnings".
    summary = "公开来源与视频说法不一致：部分说法与查到的来源不符，见正文“未核实”提示"
    assert note.unresolved == [summary]
    assert note.unresolved == extract_quality_warnings(note.markdown, language="zh")
    assert CONFLICT_RATE not in note.markdown
    assert note.markdown.index(summary) < note.markdown.index("## 正文")
    assert "准确率为 99%。\n\n> [!warning] 未核实\n> “准确率为 99%”与查到的来源不符" in note.markdown


def test_remove_then_insert_without_anchors_restores_local_layout() -> None:
    generated = insert_quality_warning(
        DETAILED,
        [UNLOCATABLE, LIMITED_RATE, CONFLICT_POLICY],
        anchors=ANCHORS,
        language="zh",
    )
    unresolved = extract_quality_warnings(generated, language="zh")
    stripped = remove_quality_warnings(generated)
    assert "[!warning] 质量提示" not in stripped
    restored = insert_quality_warning(
        remove_quality_warnings(stripped),
        unresolved,
        language="zh",
    )
    assert restored == generated
    assert restored.index(UNLOCATABLE) < restored.index("## 正文")
    assert restored.index("准确率为 99%。") < restored.index(LIMITED_RATE)
    assert restored.index(LIMITED_RATE) < restored.index("最低缴费年限政策进展。")
    assert restored.index("最低缴费年限政策进展。") < restored.index(CONFLICT_POLICY)
    assert extract_quality_warnings(restored, language="zh") == unresolved


def test_draft_edits_restore_local_after_title_heading_and_paragraph_rewrite() -> None:
    original = insert_quality_warning(
        DETAILED,
        [UNLOCATABLE, LIMITED_RATE, CONFLICT_POLICY],
        anchors=ANCHORS,
        language="zh",
    )
    unresolved = extract_quality_warnings(original, language="zh")
    _, body = split_frontmatter_block(original)
    rewritten = (
        body.replace("# 测试文章", "# 人工改过的标题")
        .replace("## 正文", "## 方法说明")
        .replace("先讲步骤。", "开头改写成准备事项。")
        .replace("准确率为 99%。", "公开数字：准确率为 99%，作者未给出出处。")
        .replace("最低缴费年限政策进展。", "政策部分仍写最低缴费年限政策进展，只改了前后文。")
    )
    note = OrganizedNote("测试文章", "Java", original, unresolved=unresolved)
    edited = JobManager._apply_draft_edits(
        replace(note),
        title="人工改过的标题",
        category=None,
        language="zh",
        body=rewritten,
    )
    assert edited.title == "人工改过的标题"
    assert NoteFormatter.extract_title(edited.markdown) == "人工改过的标题"
    assert "## 方法说明" in edited.markdown
    assert "开头改写成准备事项。" in edited.markdown
    assert "公开数字：准确率为 99%，作者未给出出处。" in edited.markdown
    assert "最低缴费年限政策进展" in edited.markdown
    assert extract_quality_warnings(edited.markdown, language="zh") == unresolved
    assert edited.markdown.index(UNLOCATABLE) < edited.markdown.index("## 方法说明")
    assert (
        edited.markdown.index("公开数字：准确率为 99%，作者未给出出处。")
        < edited.markdown.index(LIMITED_RATE)
        < edited.markdown.index("最低缴费年限政策进展")
        < edited.markdown.index(CONFLICT_POLICY)
    )
    assert NoteFormatter.validate_markdown(edited.markdown, language="zh") == []


def test_remove_preserves_blockquote_and_fenced_code_lookalikes() -> None:
    markdown = VALID.replace(
        "正文内容。",
        (
            "准确率为 99%。\n\n"
            "> 这是普通引用，提到步骤但不是质量提示。\n\n"
            "```text\n"
            "> [!warning] 质量提示\n"
            "> - 假的代码块提示\n"
            "print('准确率为 99%')\n"
            "```\n\n"
            "最低缴费年限政策进展。"
        ),
    )
    generated = insert_quality_warning(
        markdown,
        [LIMITED_RATE, CONFLICT_POLICY],
        language="zh",
    )
    assert extract_quality_warnings(generated, language="zh") == [LIMITED_RATE, CONFLICT_POLICY]
    assert "假的代码块提示" not in extract_quality_warnings(generated, language="zh")
    stripped = remove_quality_warnings(generated)
    assert "> 这是普通引用，提到步骤但不是质量提示。" in stripped
    assert "```text" in stripped
    assert "> [!warning] 质量提示" in stripped
    assert "> - 假的代码块提示" in stripped
    assert "print('准确率为 99%')" in stripped
    restored = insert_quality_warning(
        remove_quality_warnings(stripped),
        [LIMITED_RATE, CONFLICT_POLICY],
        language="zh",
    )
    assert "> 这是普通引用，提到步骤但不是质量提示。" in restored
    assert "假的代码块提示" in restored
    assert extract_quality_warnings(restored, language="zh") == [LIMITED_RATE, CONFLICT_POLICY]
    fence = restored.split("```text", 1)[1].split("```", 1)[0]
    body_before_fence = restored.split("```text", 1)[0]
    assert LIMITED_RATE in body_before_fence
    assert "假的代码块提示" in fence
    assert restored.index("准确率为 99%。") < restored.index(LIMITED_RATE)
    assert restored.index("```text") < restored.index("最低缴费年限政策进展。")
    assert restored.index("最低缴费年限政策进展。") < restored.index(CONFLICT_POLICY)


def test_claim_only_inside_fence_or_quote_falls_back_visibly() -> None:
    fence_only = VALID.replace(
        "正文内容。",
        "```text\n准确率为 99%。\n```\n\n其他无关段落。",
    )
    fenced = insert_quality_warning(
        remove_quality_warnings(fence_only),
        [LIMITED_RATE],
        language="zh",
    )
    assert LIMITED_RATE in fenced
    assert extract_quality_warnings(fenced, language="zh") == [LIMITED_RATE]
    assert fenced.index(LIMITED_RATE) < fenced.index("## 正文")
    assert "```text\n准确率为 99%。\n```" in fenced.replace("\r\n", "\n")

    quote_and_body = VALID.replace(
        "正文内容。",
        "> 引用里也有准确率为 99%。\n\n准确率为 99%。\n\n其他无关段落。",
    )
    placed = insert_quality_warning(
        remove_quality_warnings(quote_and_body),
        [LIMITED_RATE],
        language="zh",
    )
    assert "> 引用里也有准确率为 99%。" in placed
    assert placed.index("> 引用里也有准确率为 99%。") < placed.index("\n准确率为 99%。\n")
    assert placed.index("\n准确率为 99%。\n") < placed.index(LIMITED_RATE)


def test_draft_body_warning_removal_stays_removed_when_existing_callouts_are_present() -> None:
    original = insert_quality_warning(
        DETAILED,
        [UNLOCATABLE, LIMITED_RATE],
        language="zh",
    )
    unresolved = extract_quality_warnings(original, language="zh")
    _, body = split_frontmatter_block(original)
    note = OrganizedNote("测试文章", "Java", original, unresolved=unresolved)
    edited = JobManager._apply_draft_edits(
        replace(note),
        title=None,
        category=None,
        language="zh",
        body=body,
    )
    assert extract_quality_warnings(edited.markdown, language="zh") == unresolved
    assert edited.markdown.index("准确率为 99%。") < edited.markdown.index(LIMITED_RATE)
    cleared_body = remove_quality_warnings(body)
    cleared = JobManager._apply_draft_edits(
        replace(note),
        title=None,
        category=None,
        language="zh",
        body=cleared_body,
    )
    assert extract_quality_warnings(cleared.markdown, language="zh") == []
    assert "准确率为 99%。" in cleared.markdown
    assert LIMITED_RATE not in cleared.markdown


def test_fenced_abstract_does_not_swallow_warnings() -> None:
    markdown = DETAILED.replace(
        (
            "> [!abstract] 核心摘要\n"
            "> 一句话结论。\n"
            "> - 要点一\n"
            "> - 要点二\n"
            "> - 要点三\n\n"
        ),
        "```md\n> [!abstract] 核心摘要\n```\n\n",
    )
    result = insert_quality_warning(markdown, [UNLOCATABLE, LIMITED_RATE], language="zh")
    assert extract_quality_warnings(result, language="zh") == [UNLOCATABLE, LIMITED_RATE]
    assert "```md\n> [!abstract] 核心摘要\n```" in result.replace("\r\n", "\n")
    assert result.index("# 测试文章") < result.index(UNLOCATABLE) < result.index("## 正文")
    assert result.index("准确率为 99%。") < result.index(LIMITED_RATE)
    assert "先讲步骤。" in result
