from datetime import datetime
import json
from pathlib import Path

import pytest

from app.messages import msg
from app.models import Analysis
from app.note_format import NoteFormatter
from app.note_markdown import load_yaml_mapping, split_frontmatter_block
from app.note_quality_warnings import (
    content_unresolved_warnings,
    extract_quality_warnings,
    humanize_quality_warnings,
    insert_quality_warning,
    remove_quality_warnings,
)
from app.note_unverified import apply_unverified_callouts


CONTENT_LIMITATION = "重要证据局限：最低缴费年限政策进展"
CONTENT_CONFLICT = "公开来源与视频说法不一致：准确率为 99%"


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

def test_valid_markdown_passes_without_search() -> None:
    assert NoteFormatter.validate_markdown(VALID, language="zh") == []


def test_finalize_writes_trace_fields_without_body_urls() -> None:
    finalized = NoteFormatter.finalize_markdown(
        VALID.replace("正文内容。", "准确率为 99%。"),
        fallback_title="测试文章",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="实际原视频标题",
        original_video_url="https://www.douyin.com/video/123",
        author="示例作者",
        published="2026-08-10",
        content_type="观点型",
        verification="unresolved",
        evidence=[
            {
                "title": "官方文档",
                "site": "docs.python.org",
                "status": "unresolved",
            }
        ],
        unverified_claims=["准确率为 99%"],
        language="zh",
    )
    frontmatter = __import__("yaml").safe_load(finalized.split("---", 2)[1])
    body = finalized.split("---", 2)[2]
    assert frontmatter["author"] == "示例作者"
    assert frontmatter["published"] == "2026-08-10"
    assert frontmatter["content_type"] == "观点型"
    assert frontmatter["verification"] == "unresolved"
    assert frontmatter["evidence"] == [
        "官方文档（docs.python.org，未找到依据）"
    ]
    evidence_yaml = finalized.split("---", 2)[1].split("evidence:", 1)[1]
    assert '"title":' not in evidence_yaml
    assert "  - " in finalized.split("---", 2)[1]
    assert "准确率为 99%。\n\n> [!warning] 未核实\n> “准确率为 99%”与查到的来源不符" in body
    assert "（未核实）" not in body
    assert "http" not in body
    assert NoteFormatter.validate_markdown(
        finalized,
        expected_original_video_url="https://www.douyin.com/video/123",
        language="zh",
    ) == []


UNVERIFIED_99 = "> [!warning] 未核实\n> “准确率为 99%”与查到的来源不符，引用或照做前请自行核对。"


def test_unverified_mark_becomes_one_callout_for_marked_claim() -> None:
    marked = VALID.replace("正文内容。", "准确率为 99%（未核实）。")
    result = apply_unverified_callouts(marked, ["准确率为 99%"], language="zh")
    assert "（未核实）" not in result
    assert result.count("[!warning] 未核实") == 1
    assert "准确率为 99%。\n\n" + UNVERIFIED_99 + "\n\n## 总结" in result


@pytest.mark.parametrize(
    "sentence",
    [
        "准确率为 99%。（未核实）",
        "准确率为 99%。 （未核实）",
        "准确率为 99%”（未核实）",
        "准确率为 99%。(未核实)",
    ],
)
def test_unverified_mark_after_sentence_end_is_not_warned_twice(sentence: str) -> None:
    markdown = VALID.replace("正文内容。", sentence)
    result = apply_unverified_callouts(markdown, ["准确率为 99%"], language="zh")
    assert "未核实）" not in result and "(未核实)" not in result
    assert result.count("[!warning] 未核实") == 1
    assert "准确率为 99%" in result.split("[!warning] 未核实", 1)[1]


def test_unverified_callout_is_idempotent_with_repeated_claim() -> None:
    markdown = VALID.replace("正文内容。", "准确率为 99%。\n准确率为 99%。")
    once = apply_unverified_callouts(markdown, ["准确率为 99%"], language="zh")
    assert "准确率为 99%。\n准确率为 99%。\n\n" + UNVERIFIED_99 in once
    assert once.count("[!warning] 未核实") == 1
    assert apply_unverified_callouts(once, ["准确率为 99%"], language="zh") == once

def test_core_summary_allows_short_content_without_padding() -> None:
    too_short = VALID.replace("> - 要点三\n", "")
    errors = NoteFormatter.validate_markdown(too_short, language="zh")
    assert errors == []
    empty = too_short.replace("> - 要点一\n", "").replace("> - 要点二\n", "")
    assert msg("note.abstract_shape") in NoteFormatter.validate_markdown(empty, language="zh")

def test_duplicate_abstract_and_summary_are_rejected() -> None:
    duplicated = VALID + "\n> [!abstract] 核心摘要\n> 重复。\n> - 一\n> - 二\n> - 三\n\n## 总结\n\n重复。\n"
    errors = NoteFormatter.validate_markdown(duplicated, language="zh")
    assert msg("note.abstract_count") in errors
    assert msg("note.summary_section", heading="## 总结") in errors

def test_finalization_removes_transcript_footnotes_and_keeps_one_original_title() -> None:
    markdown = (
        VALID.replace(
            "source: https://v.douyin.com/a/",
            "source: https://v.douyin.com/a/\ncustom_field: 保留这个属性",
        )
        .replace("正文内容。", "正文内容[^1]。\n\n原视频标题：旧标题\n原视频标题: 重复标题")
        + "\n[^1]: 视频字幕 [00:02] - 这是一条无用的字幕脚注\n"
    )

    finalized = NoteFormatter.finalize_markdown(
        markdown,
        fallback_title="测试文章",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="实际原视频标题",
        original_video_url="https://www.douyin.com/video/123",
        language="zh",
    )

    frontmatter = __import__("yaml").safe_load(finalized.split("---", 2)[1])
    assert frontmatter["custom_field"] == "保留这个属性"
    assert frontmatter["source"] == "https://www.douyin.com/video/123"
    assert "[^1]" not in finalized
    assert "视频字幕 [00:02]" not in finalized
    assert finalized.count("原视频标题：") == 1
    assert NoteFormatter.validate_markdown(
        finalized,
        expected_original_video_url="https://www.douyin.com/video/123",
        language="zh",
    ) == []

def test_stamp_creates_frontmatter_when_markdown_has_none() -> None:
    stamped = NoteFormatter.stamp_note_metadata(
        "# 恢复笔记\n",
        original_video_url="https://www.douyin.com/video/123",
        completed_at="2026-08-10T12:34:56+08:00",
        original_title="原视频",
        language="zh",
    )
    frontmatter = __import__("yaml").safe_load(stamped.split("---", 2)[1])
    assert frontmatter["source"] == "https://www.douyin.com/video/123"
    assert frontmatter["录入时间"]
    assert NoteFormatter.has_recorded_stamp(stamped)


def test_success_stamp_writes_clickable_source_and_recorded_time_without_losing_unknown_yaml() -> None:
    markdown = VALID.replace(
        "source: https://v.douyin.com/a/",
        "source: https://v.douyin.com/a/\ncustom_field: keep\naliases:\n  - 原有别名",
    )

    stamped = NoteFormatter.stamp_note_metadata(
        markdown,
        original_video_url="https://www.douyin.com/video/123",
        completed_at="2026-08-10T12:34:56+08:00",
        original_title="原视频",
        language="zh",
    )

    frontmatter = __import__("yaml").safe_load(stamped.split("---", 2)[1])
    assert frontmatter["custom_field"] == "keep"
    assert frontmatter["aliases"] == ["原有别名"]
    assert frontmatter["source"] == "https://www.douyin.com/video/123"
    assert frontmatter["录入时间"]
    assert stamped.count("原视频标题：") == 1


@pytest.mark.parametrize(
    ("body", "allowed", "valid"),
    [
        ("\n[[其他笔记]]\n", None, False),
        ("详见 [[深度学习]] 与 [[ai/深度学习|入门]]。", {"深度学习", "ai/深度学习"}, True),
        ("[[不存在的笔记]]", {"深度学习"}, False),
        ("[[https://example.com/note]]", {"深度学习", "https://example.com/note"}, False),
        ("[[深度学习|https://example.com]]", {"深度学习"}, False),
        ("\n```\n[[伪造笔记]]\n```\n", None, True),
    ],
)
def test_wiki_links_must_name_an_allowed_note(body, allowed, valid) -> None:
    errors = NoteFormatter.validate_markdown(VALID.replace("正文内容。", body), allowed_wiki_targets=allowed, language="zh")
    assert (msg("note.wiki_link") not in errors) is valid


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("```yaml\n" + VALID + "```", VALID.strip()),
        ("下面是修复后的内容：\n" + VALID, None),
        ("说明文字\n\n---\n\n正文中的分隔线", None),
        ("# 正文\n\n示例：\n\n---\ntitle: 示例\ntags: [示例]\n---\n", None),
        (VALID + "\n---\n正文水平线后的内容\n", None),
    ],
)
def test_fence_normalization_only_unwraps_a_whole_fenced_note(text: str, expected: str | None) -> None:
    assert NoteFormatter.strip_markdown_fence(text) == (expected if expected is not None else text.strip())


def test_links_to_unobserved_pages_on_an_observed_host_are_rejected() -> None:
    markdown = VALID.replace("正文内容。", "[同 host 虚构页](https://official.example/fabricated)")
    errors = NoteFormatter.validate_markdown(markdown, allowed_external_urls={"https://official.example/observed"}, language="zh")
    assert msg("note.unlinked_source") in errors


def test_title_and_tags_outside_frontmatter_do_not_pass_validation() -> None:
    invalid = "---\nsource: test\n---\ntitle: 正文伪字段\ntags: [正文伪字段]\n# 标题\n"
    errors = NoteFormatter.validate_markdown(invalid, language="zh")
    assert msg("note.title_missing") in errors
    assert msg("note.tags_count") in errors

def test_local_repair_fixes_missing_yaml_fields_without_model() -> None:
    broken = "---\nsource: https://v.douyin.com/a/\n---\n# 本地修复标题\n\n正文"
    repaired = NoteFormatter.local_repair_markdown(
        broken,
        fallback_tags=["人工智能", "知识管理", "工作流"],
        language="zh",
    )
    assert repaired.startswith("---\n")
    assert 'title: "本地修复标题"' in repaired.split("---", 2)[1]
    assert 'tags: ["人工智能", "知识管理", "工作流"]' in repaired.split("---", 2)[1]

def test_local_repair_replaces_invalid_source_tags_with_analysis_tags() -> None:
    broken = VALID.replace("tags: [人工智能, 工作流, 知识管理]", "tags: [抖音, 视频, 字幕]")
    repaired = NoteFormatter.local_repair_markdown(
        broken,
        fallback_tags=["人工智能", "知识管理", "工作流"],
        language="zh",
    )

    assert "抖音" not in repaired.split("---", 2)[1]
    assert NoteFormatter.validate_markdown(repaired, language="zh") == []


def test_topic_tags_containing_source_words_are_kept_but_source_tags_are_rejected() -> None:
    topics = ["短视频运营", "视频剪辑", "字幕翻译"]
    assert Analysis.from_dict({"tags": [*topics, "抖音", "视频", "字幕", "Douyin"]}).tags == topics
    kept = VALID.replace("tags: [人工智能, 工作流, 知识管理]", "tags: [短视频运营, 视频剪辑, 字幕翻译]")
    assert NoteFormatter.validate_markdown(kept, language="zh") == []
    for source in ("抖音", "视频", "字幕", "Douyin"):
        rejected = VALID.replace("tags: [人工智能, 工作流, 知识管理]", f"tags: [人工智能, 工作流, {source}]")
        assert msg("note.tags_source") in NoteFormatter.validate_markdown(rejected, language="zh")


def test_local_repair_replaces_scalar_and_multiline_invalid_tags_without_duplicate_key() -> None:
    for invalid_tags in (
        "tags: 人工智能",
        "tags:\n  - 人工智能\n  - 工作流",
    ):
        broken = VALID.replace(
            "tags: [人工智能, 工作流, 知识管理]",
            invalid_tags,
        )

        repaired = NoteFormatter.local_repair_markdown(
            broken,
            fallback_tags=["人工智能", "知识管理", "工作流"],
            language="zh",
        )

        frontmatter_text = repaired.split("---", 2)[1]
        assert frontmatter_text.count("\ntags:") == 1
        assert __import__("yaml").safe_load(frontmatter_text)["tags"] == [
            "人工智能",
            "知识管理",
            "工作流",
        ]
        assert NoteFormatter.validate_markdown(repaired, language="zh") == []

def test_local_repair_limits_extra_callouts_without_dropping_content() -> None:
    excessive = VALID.replace(
        "正文内容。",
        (
            "> [!note] 第一项\n> 第一项内容。\n\n"
            "> [!tip] 第二项\n> 第二项内容。\n\n"
            "> [!example] 第三项\n> 第三项内容。"
        ),
    )

    repaired = NoteFormatter.local_repair_markdown(excessive, language="zh")

    assert "> [!note] 第一项" in repaired
    assert "> [!tip] 第二项" in repaired
    assert "> **第三项**" in repaired
    assert "第三项内容。" in repaired
    assert NoteFormatter.validate_markdown(repaired, language="zh") == []

def test_local_repair_normalizes_abstract_from_existing_article_content() -> None:
    malformed = VALID.replace(
        (
            "> 一句话结论。\n"
            "> - 要点一\n"
            "> - 要点二\n"
            "> - 要点三"
        ),
        (
            "> 第一行结论。\n"
            "> 第二行补充结论。\n"
            "> - 已有要点"
        ),
    ).replace(
        "正文内容。",
        "正文第一项事实。\n\n正文第二项事实。",
    )

    repaired = NoteFormatter.local_repair_markdown(malformed, language="zh")

    assert "> 第一行结论。" in repaired
    assert "> - 第二行补充结论。" in repaired
    assert "> - 已有要点" in repaired
    assert "> - 正文第一项事实。" not in repaired
    assert NoteFormatter.validate_markdown(repaired, language="zh") == []


def test_local_repair_collapses_adjacent_summary_callout_headers_in_either_order() -> None:
    cases = (
        "> [!note] 核心摘要\n> [!abstract] 核心摘要",
        "> [!note] 核心摘要\n> \n> [!abstract] 核心摘要",
        "> [!abstract]\n> [!note] 核心摘要",
    )

    for duplicate_headers in cases:
        malformed = VALID.replace("> [!abstract] 核心摘要", duplicate_headers)

        repaired = NoteFormatter.local_repair_markdown(malformed, language="zh")

        assert repaired == VALID.strip()
        assert NoteFormatter.validate_markdown(repaired, language="zh") == []


def test_local_repair_does_not_modify_duplicate_summary_headers_inside_fence() -> None:
    fenced = (
        "```md\n"
        "> [!note] 核心摘要\n"
        "> [!abstract] 核心摘要\n"
        "> 围栏内第一句结论。\n"
        "> 围栏内第二句结论。\n"
        "> - 围栏内要点\n"
        "```"
    )
    malformed = VALID.replace(
        "# 测试文章\n\n",
        "# 测试文章\n\n" + fenced + "\n\n",
    )

    repaired = NoteFormatter.local_repair_markdown(malformed, language="zh")

    assert repaired == malformed.strip()


def test_local_repair_keeps_real_quoted_body_between_summary_like_headers() -> None:
    malformed = VALID.replace(
        "> [!abstract] 核心摘要",
        "> [!note] 核心摘要\n"
        "> 这是引用块正文，不能删除。\n"
        "> [!abstract] 核心摘要",
    )

    repaired = NoteFormatter.local_repair_markdown(malformed, language="zh")

    assert "> [!note] 核心摘要" in repaired
    assert "> 这是引用块正文，不能删除。" in repaired
    assert "> [!abstract] 核心摘要" in repaired
    assert "> 一句话结论。" in repaired


def test_local_repair_keeps_summary_like_callout_with_a_real_other_title() -> None:
    malformed = VALID.replace(
        "> [!abstract] 核心摘要",
        "> [!note] 核心摘要\n"
        "> [!abstract] 其他标题\n"
        "> 这是另一个有真实标题的引用块正文。\n"
        "> - 其他标题的要点",
    )

    repaired = NoteFormatter.local_repair_markdown(malformed, language="zh")

    assert repaired == malformed.strip()


def test_validation_rejects_abstract_marker_inside_an_existing_quote_block() -> None:
    nested = VALID.replace(
        "> [!abstract] 核心摘要",
        "> [!note] 其他标题\n"
        "> 这是同级引用块的正文。\n"
        "> [!abstract]",
    )

    errors = NoteFormatter.validate_markdown(nested, language="zh")

    assert msg("note.callout_marker") in errors


def test_validation_accepts_abstract_in_an_independent_quote_block() -> None:
    independent = VALID.replace(
        "> [!abstract] 核心摘要",
        "> [!note] 其他标题\n"
        "> 这是独立引用块的正文。\n\n"
        "> [!abstract]",
    )

    assert NoteFormatter.validate_markdown(independent, language="zh") == []


def test_local_repair_places_h1_before_the_abstract() -> None:
    malformed = VALID.replace(
        "# 测试文章\n\n> [!abstract] 核心摘要",
        "> [!abstract] 核心摘要",
    ).replace(
        "> - 要点三\n\n## 正文",
        "> - 要点三\n\n# 测试文章\n\n## 正文",
    )

    repaired = NoteFormatter.local_repair_markdown(malformed, language="zh")

    assert repaired.index("# 测试文章") < repaired.index("> [!abstract] 核心摘要")
    assert NoteFormatter.validate_markdown(repaired, language="zh") == []


def test_finalization_repairs_unclosed_yaml_and_leading_summary_quote() -> None:
    malformed = """---
title: 前端工具链
tags: [前端开发, 工具链, JavaScript]
source:
custom_field: keep

# 前端工具链

> 一句话结论。要点一。要点二。要点三。

## 正文

正文内容。

## 总结

总结内容。
"""

    finalized = NoteFormatter.finalize_markdown(
        malformed,
        fallback_title="前端工具链",
        fallback_tags=["前端开发", "工具链", "JavaScript"],
        original_title="原视频标题",
        original_video_url="https://www.douyin.com/video/123",
        language="zh",
    )

    frontmatter = __import__("yaml").safe_load(finalized.split("---", 2)[1])
    assert frontmatter["custom_field"] == "keep"
    assert frontmatter["source"] == "https://www.douyin.com/video/123"
    assert "> [!abstract] 核心摘要" in finalized
    assert NoteFormatter.validate_markdown(
        finalized,
        expected_original_video_url="https://www.douyin.com/video/123",
        language="zh",
    ) == []

def test_successful_note_rejects_unresolved_warning_callout() -> None:
    errors = NoteFormatter.validate_markdown(
        VALID + "\n> [!warning] 待核实\n> - 数字没有权威来源\n",
        language="zh",
    )
    assert msg("note.unverified_block") in errors

def test_only_content_limitations_are_written_to_final_body() -> None:
    warned = insert_quality_warning(
        VALID,
        [
            CONTENT_LIMITATION,
            "语义复核没有返回有效 JSON",
            "未搜索：没有找到可追溯来源",
            "归档目录“Java”仍需人工复核：分类还不够确定",
        ],
        language="zh",
    )
    assert "> [!warning] 质量提示" in warned
    assert warned.index("[!abstract]") < warned.index("[!warning]") < warned.index("## 正文")
    assert CONTENT_LIMITATION in warned
    assert "没有返回有效 JSON" not in warned
    assert "未搜索：没有找到可追溯来源" not in warned
    assert "归档目录“Java”仍需人工复核" not in warned
    assert extract_quality_warnings(warned, language="zh") == [CONTENT_LIMITATION]
    assert NoteFormatter.validate_markdown(warned, language="zh") == []

def test_pending_warning_and_inline_links_are_repaired_locally() -> None:
    repaired = NoteFormatter.replace_pending_warning(
        VALID + "\n> [!warning] 待核实\n> - [收益细节](https://official.example/doc)没有公开来源\n",
        language="zh"
    )
    repaired = NoteFormatter.remove_body_urls(repaired)

    assert "[!warning] 待核实" not in repaired
    assert "https://official.example/doc" not in repaired
    assert NoteFormatter.validate_markdown(repaired, language="zh") == []

def test_reference_section_is_removed() -> None:
    markdown = VALID + (
        "\n## 参考资料\n\n"
        "- [模型编造](https://made-up.example/path)\n"
        "- [真实来源](https://official.example/doc)\n"
    )
    repaired = NoteFormatter.remove_reference_section(markdown)
    assert "made-up.example" not in repaired
    assert "## 参考资料" not in repaired

def test_original_video_info_callout_is_removed() -> None:
    markdown = VALID.replace(
        "> [!abstract] 核心摘要",
        "> [!quote] 原视频信息\n> 无标题和描述信息。\n\n> [!abstract] 核心摘要",
    )
    repaired = NoteFormatter.remove_original_video_info_callout(markdown)

    assert "原视频信息" not in repaired
    assert "无标题和描述信息" not in repaired
    assert NoteFormatter.validate_markdown(repaired, language="zh") == []

def test_original_video_title_is_displayed_below_ai_article_title() -> None:
    repaired = NoteFormatter.insert_original_video_title(VALID, "真实的抖音作品文案", language="zh")
    repaired = NoteFormatter.insert_original_video_title(repaired, "真实的抖音作品文案", language="zh")

    assert "# 测试文章\n\n原视频标题：真实的抖音作品文案" in repaired
    assert repaired.count("原视频标题：") == 1
    assert "[!quote]" not in repaired
    assert NoteFormatter.validate_markdown(repaired, language="zh") == []

def test_fenced_markdown_example_survives_title_and_info_cleanup() -> None:
    example = (
        "```markdown\n# 示例笔记\n原视频标题：示例标题\n"
        "> [!quote] 原视频信息\n> 示例元数据\n```"
    )
    markdown = VALID.replace("正文内容。", example)
    finalized = NoteFormatter.finalize_markdown(markdown, **_FINALIZE_KWARGS)

    assert example in finalized
    assert "# 测试文章\n\n原视频标题：实际原视频标题" in finalized
    assert finalized.count("原视频标题：") == 2

    headless = VALID.replace("# 测试文章\n", "").replace("正文内容。", example)
    assert NoteFormatter.insert_original_video_title(headless, "实际原视频标题", language="zh") == headless


@pytest.mark.parametrize("title", [r"正则 \d 与数字", r"分组 \1 引用", r"换行 \n 字面"])
def test_apply_title_keeps_backslashes_literal(title: str) -> None:
    updated = NoteFormatter.apply_title(VALID, title)

    assert f"\n# {title}\n" in updated
    assert NoteFormatter.extract_title(updated) == title


def test_missing_original_video_title_does_not_leave_a_placeholder() -> None:
    assert NoteFormatter.insert_original_video_title(VALID, "", language="zh") == VALID


def test_placeholder_original_title_is_not_inserted() -> None:
    assert "原视频标题" not in NoteFormatter.insert_original_video_title(
        VALID, "等待获取视频标题",
        language="zh"
    )
    leftover = VALID.replace(
        "# 测试文章",
        "# 测试文章\n\n原视频标题：等待获取视频标题",
    )
    cleaned = NoteFormatter.insert_original_video_title(leftover, "", language="zh")
    assert "原视频标题" not in cleaned
    assert "等待获取视频标题" not in cleaned


def test_finalize_replaces_placeholder_title_with_original_video_title() -> None:
    markdown = VALID.replace("测试文章", "等待获取视频标题")
    finalized = NoteFormatter.finalize_markdown(
        markdown,
        fallback_title="等待获取视频标题",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="示例视频：新手常见的五个误区",
        original_video_url="https://www.douyin.com/video/123",
        evidence=[
            {
                "title": "示例术语表：常用的20+概念,一文详解",
                "site": "news.example.org",
                "status": "verified",
            },
            {
                "title": "面试常见问题",
                "site": "www.example.com",
                "status": "unresolved",
            },
        ],
        language="zh",
    )
    frontmatter = __import__("yaml").safe_load(finalized.split("---", 2)[1])
    assert frontmatter["title"] == "示例视频：新手常见的五个误区"
    assert "# 示例视频：新手常见的五个误区" in finalized
    assert "等待获取视频标题" not in finalized
    assert "原视频标题：示例视频：新手常见的五个误区" in finalized
    assert frontmatter["evidence"] == [
        "示例术语表：常用的20+概念,一文详解（news.example.org，已核实）",
        "面试常见问题（example.com，未找到依据）",
    ]
    assert NoteFormatter.validate_markdown(
        finalized,
        expected_original_video_url="https://www.douyin.com/video/123",
        language="zh",
    ) == []


def test_finalize_uses_body_original_title_when_download_title_is_missing() -> None:
    markdown = VALID.replace("测试文章", "等待获取视频标题").replace(
        "# 等待获取视频标题",
        "# 等待获取视频标题\n\n原视频标题：示例视频：新手常见的五个误区",
    )
    finalized = NoteFormatter.finalize_markdown(
        markdown,
        fallback_title="等待获取视频标题",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="",
        original_video_url="https://www.douyin.com/video/7000000000000000002",
        evidence=[{"title": "示例术语表：常用的20+概念,一文详解", "site": "news.example.org", "status": "verified"}],
        language="zh",
    )
    frontmatter = __import__("yaml").safe_load(finalized.split("---", 2)[1])
    assert frontmatter["title"] == "示例视频：新手常见的五个误区"
    assert "# 示例视频：新手常见的五个误区" in finalized
    assert "等待获取视频标题" not in finalized
    assert frontmatter["evidence"] == [
        "示例术语表：常用的20+概念,一文详解（news.example.org，已核实）"
    ]
    assert '"title":' not in finalized.split("---", 2)[1].split("evidence:", 1)[1]
    assert NoteFormatter.validate_markdown(
        finalized,
        expected_original_video_url="https://www.douyin.com/video/7000000000000000002",
        language="zh",
    ) == []


def test_stamp_repairs_placeholder_title_and_json_evidence() -> None:
    markdown = VALID.replace("测试文章", "等待获取视频标题").replace(
        "source: https://v.douyin.com/a/",
        (
            "source: https://v.douyin.com/a/\n"
            'evidence: [{"title": "官方文档", "site": "docs.python.org",'
            ' "status": "verified"}]'
        ),
    )
    stamped = NoteFormatter.stamp_note_metadata(
        markdown,
        original_video_url="https://www.douyin.com/video/123",
        completed_at="2026-08-10T12:34:56+08:00",
        original_title="示例视频：新手常见的五个误区",
        language="zh",
    )
    frontmatter = __import__("yaml").safe_load(stamped.split("---", 2)[1])
    assert frontmatter["title"] == "示例视频：新手常见的五个误区"
    assert "等待获取视频标题" not in stamped
    assert frontmatter["evidence"] == ["官方文档（docs.python.org，已核实）"]
    assert '"title":' not in stamped.split("---", 2)[1].split("evidence:", 1)[1]

def test_researched_markdown_requires_exact_observed_body_links() -> None:
    with_reference_only = VALID + "\n## 参考资料\n\n- [官方](https://official.example/doc)\n"
    errors = NoteFormatter.validate_markdown(with_reference_only, language="zh")
    assert msg("note.references_section") in errors

    cited = VALID.replace("正文内容。", "[官方资料](https://official.example/doc)支持该结论。")
    error = msg("note.unlinked_source")
    assert error in NoteFormatter.validate_markdown(cited, language="zh")
    assert NoteFormatter.validate_markdown(
        cited,
        allowed_external_urls={"https://official.example/doc"},
        language="zh",
    ) == []
    assert NoteFormatter.remove_body_urls(
        cited,
        allowed_external_urls={"https://official.example/doc"},
    ) == cited

    forged = cited.replace(
        "https://official.example/doc",
        "https://official.example/fabricated",
    )
    assert error in NoteFormatter.validate_markdown(
        forged,
        allowed_external_urls={"https://official.example/doc"},
        language="zh",
    )


def test_allowed_balanced_url_preserves_adjacent_text_and_rejects_unknown_link() -> None:
    observed = "https://official.example/docs/(guide)"
    unknown = "https://official.example/docs/forged"
    markdown = VALID.replace(
        "正文内容。",
        (
            f"[官方资料]({observed})紧接正文。"
            f"[未知资料]({unknown})随后文字。"
        ),
    )

    error = msg("note.unlinked_source")
    assert error in NoteFormatter.validate_markdown(
        markdown,
        allowed_external_urls={observed},
        language="zh",
    )
    cleaned = NoteFormatter.remove_body_urls(
        markdown,
        allowed_external_urls={observed},
    )
    assert f"[官方资料]({observed})紧接正文。" in cleaned
    assert "未知资料随后文字。" in cleaned
    assert unknown not in cleaned


def test_link_policy_keeps_code_and_capitalized_names() -> None:
    code = (
        "```python\n"
        "class A:\n"
        "    def __init__(self, name):\n"
        "        self.name = name\n"
        "        logging.info(\"hi %s\", os.name)\n"
        "```\n\n"
        "用 `git config --global user.name \"张三\"` 设置用户名，Java 里 `new Scanner(System.in)` 读输入。"
    )
    prose = "ASP.NET Core、Socket.IO 和 Character.AI 都是名字。去 evil.com 或 https://evil.example/x 看。"
    finalized = NoteFormatter.finalize_markdown(
        VALID.replace("正文内容。", f"{code}\n\n{prose}").replace("测试文章", "ASP.NET Core 入门"),
        fallback_title="ASP.NET Core 入门",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="",
        original_video_url="https://v.douyin.com/a/",
        author="Tony.AI",
        language="zh",
    )

    assert code in finalized
    assert "ASP.NET Core、Socket.IO 和 Character.AI 都是名字。" in finalized
    assert "evil.com" not in finalized
    assert "evil.example" not in finalized
    assert "# ASP.NET Core 入门" in finalized
    assert NoteFormatter.validate_markdown(finalized, "https://v.douyin.com/a/", language="zh") == []

    for value in ("https://evil.example/profile", "www.evil.example"):
        linked_author = finalized.replace('author: "Tony.AI"', f'author: "{value}"')
        assert msg("note.yaml_external_link") in NoteFormatter.validate_markdown(
            linked_author,
            language="zh",
        )


def test_finalize_leaves_code_alone_and_skips_fences_for_abstract_bullets() -> None:
    code = (
        "```python\nre.sub(r'[^0-9]+', '', s)\n```\n\n"
        "用 `[^a-z]` 匹配非小写字母，用 `np.array([[1, 2], [3, 4]])` 创建二维数组。"
    )
    markdown = VALID.replace("正文内容。", f"{code}\n\n脚注[^1]要删。\n\n[^1]: 字幕脚注")
    finalized = NoteFormatter.finalize_markdown(markdown, **_FINALIZE_KWARGS)
    assert code in finalized
    assert "脚注要删。" in finalized
    assert "[^1]" not in finalized
    assert NoteFormatter.validate_markdown(finalized, "https://www.douyin.com/video/123", language="zh") == []

    with_diagram = VALID.replace("> - 要点一\n> - 要点二\n> - 要点三\n", "").replace(
        "正文内容。",
        '```mermaid\nflowchart TD\n  A["安装"] --> B["配置"]\n```\n\n先安装再配置。',
    )
    finalized = NoteFormatter.finalize_markdown(with_diagram, **_FINALIZE_KWARGS)
    assert "> - 先安装再配置。" in finalized
    assert "> - flowchart TD" not in finalized


def test_reference_only_markdown_passes_without_a_contextual_citation() -> None:
    markdown = VALID + "\n## 参考资料\n\n- [官方](https://official.example/doc)\n"
    markdown = NoteFormatter.remove_reference_section(markdown)
    assert NoteFormatter.validate_markdown(markdown, language="zh") == []

def test_repeated_markdown_finalization_does_not_restore_removed_content() -> None:
    markdown = VALID.replace(
        "正文内容。",
        "[正文内容](https://example.com/detail)[^1]。\n\n原视频标题：旧标题",
    ) + "\n[^1]: 字幕脚注\n"

    first = NoteFormatter.finalize_markdown(
        markdown,
        fallback_title="测试文章",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="真实标题",
        original_video_url="https://www.douyin.com/video/123",
        language="zh",
    )
    second = NoteFormatter.finalize_markdown(
        first,
        fallback_title="测试文章",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="真实标题",
        original_video_url="https://www.douyin.com/video/123",
        language="zh",
    )

    assert "https://example.com/detail" not in second
    assert "[^1]" not in second
    assert second.count("原视频标题：真实标题") == 1
    assert second.count("source: \"https://www.douyin.com/video/123\"") == 1


def test_finalization_removes_every_body_url_form_but_keeps_frontmatter_urls() -> None:
    markdown = VALID.replace(
        "正文内容。",
        (
            "[官方资料](https://official.example/doc)支持该结论。\n\n"
            "自动链接 <https://official.example/auto>。\n\n"
            "裸链接 https://official.example/bare?x=1。链接后的正文必须保留。\n\n"
            "括号链接（https://official.example/parenthesized）括号后的正文也必须保留。"
        ),
    )

    finalized = NoteFormatter.finalize_markdown(
        markdown,
        fallback_title="测试文章",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="原视频 https://title.example/leak",
        original_video_url="https://www.douyin.com/video/123",
        language="zh",
    )

    frontmatter, body = finalized.split("---", 2)[1:]
    assert "https://v.douyin.com/a/" not in frontmatter
    assert "https://www.douyin.com/video/123" in frontmatter
    assert "http://" not in body
    assert "https://" not in body
    assert "官方资料支持该结论" in body
    assert "链接后的正文必须保留" in body
    assert "括号后的正文也必须保留" in body
    assert NoteFormatter.validate_markdown(
        finalized,
        expected_original_video_url="https://www.douyin.com/video/123",
        language="zh",
    ) == []


def test_validation_rejects_bare_and_autolink_urls_in_body() -> None:
    markdown = VALID.replace(
        "正文内容。",
        "裸链接 https://official.example/bare 和 <https://official.example/auto>。",
    )

    assert msg("note.unlinked_source") in NoteFormatter.validate_markdown(
        markdown,
        language="zh",
    )


def test_quality_warning_insertion_merges_existing_blocks_idempotently() -> None:
    first = insert_quality_warning(VALID, [CONTENT_LIMITATION], language="zh")
    duplicated = insert_quality_warning(
        first,
        [CONTENT_LIMITATION, CONTENT_CONFLICT],
        language="zh",
    )

    assert duplicated.count("> [!warning] 质量提示") == 1
    assert extract_quality_warnings(duplicated, language="zh") == [
        CONTENT_LIMITATION,
        CONTENT_CONFLICT,
    ]


def test_quality_warning_remove_insert_roundtrip_keeps_single_blank() -> None:
    canonical = insert_quality_warning(VALID, [CONTENT_LIMITATION], language="zh")
    stripped = remove_quality_warnings(canonical)

    assert "[!warning] 质量提示" not in stripped
    assert "> - 要点三\n\n## 正文" in stripped
    assert insert_quality_warning(stripped, [CONTENT_LIMITATION], language="zh") == canonical


def test_quality_warning_roundtrip_normalizes_extra_blank_line() -> None:
    canonical = insert_quality_warning(VALID, [CONTENT_LIMITATION], language="zh")
    spaced = canonical.replace(
        "> - 要点三\n\n> [!warning] 质量提示",
        "> - 要点三\n\n\n> [!warning] 质量提示",
    )
    assert "\n\n\n> [!warning]" in spaced
    assert insert_quality_warning(
        remove_quality_warnings(spaced), [CONTENT_LIMITATION],
        language="zh"
    ) == canonical


def test_quality_warning_stops_at_unquoted_blank_line() -> None:
    markdown = VALID.replace(
        "## 正文",
        (
            "> [!warning] 质量提示\n"
            f"> - {CONTENT_LIMITATION}\n\n"
            "> 这是独立的普通引用，不属于质量提示。\n\n"
            "## 正文"
        ),
    )

    assert extract_quality_warnings(markdown, language="zh") == [
        CONTENT_LIMITATION
    ]
    cleaned = remove_quality_warnings(markdown)
    assert "[!warning] 质量提示" not in cleaned
    assert "> 这是独立的普通引用，不属于质量提示。" in cleaned


def test_quality_warning_removal_preserves_following_quote_block_without_blank() -> None:
    markdown = VALID.replace(
        "## 正文",
        (
            "> [!warning] 质量提示\n"
            f"> - {CONTENT_LIMITATION}\n"
            "> 这是普通引用，不该被吞。\n\n"
            "## 正文"
        ),
    )

    cleaned = remove_quality_warnings(markdown)
    assert "[!warning] 质量提示" not in cleaned
    assert "> 这是普通引用，不该被吞。" in cleaned


def test_quality_warning_two_blocks_merge_into_one() -> None:
    first = CONTENT_LIMITATION
    second = CONTENT_CONFLICT
    markdown = VALID.replace(
        "## 正文",
        (
            "> [!warning] 质量提示\n"
            "> 以下内容仍需人工复核：\n"
            f"> - {first}\n\n"
            "> [!warning] 质量提示\n"
            f"> - {second}\n\n"
            "## 正文"
        ),
    )

    merged = insert_quality_warning(markdown, [first], language="zh")
    assert merged.count("> [!warning] 质量提示") == 1
    assert extract_quality_warnings(merged, language="zh") == [first, second]


def test_quality_warning_corrupted_block_leaves_orphan_lines_untouched() -> None:
    markdown = VALID.replace(
        "## 正文",
        (
            "> [!warning] 质量提示\n"
            "正文行\n"
            "> - 孤儿子弹\n\n"
            "## 正文"
        ),
    )

    assert extract_quality_warnings(markdown, language="zh") == []
    cleaned = remove_quality_warnings(markdown)
    assert "正文行" in cleaned
    assert "> - 孤儿子弹" in cleaned


def test_quality_warning_insertion_without_abstract_keeps_warnings_at_head() -> None:
    markdown = VALID.replace(
        (
            "> [!abstract] 核心摘要\n"
            "> 一句话结论。\n"
            "> - 要点一\n"
            "> - 要点二\n"
            "> - 要点三\n\n"
        ),
        "",
    ).replace(
        "## 正文",
        f"> [!warning] 质量提示\n> - {CONTENT_LIMITATION}\n\n## 正文",
    )

    result = insert_quality_warning(markdown, [CONTENT_CONFLICT], language="zh")
    assert extract_quality_warnings(result, language="zh") == [CONTENT_LIMITATION, CONTENT_CONFLICT]
    assert result.index("# 测试文章") < result.index("[!warning] 质量提示")
    assert result.index(CONTENT_LIMITATION) < result.index("## 正文")
    assert result.index(CONTENT_CONFLICT) < result.index("## 正文")
    assert "正文内容。" in result


def test_extract_title_uses_parsed_yaml_block_scalar_and_rejects_non_string() -> None:
    folded = VALID.replace("title: 测试文章", "title: >-\n  测试文章")
    assert NoteFormatter.validate_markdown(folded, language="zh") == []
    assert NoteFormatter.extract_title(folded) == "测试文章"

    non_string = VALID.replace("title: 测试文章", "title: [测试文章]").replace(
        "# 测试文章",
        "# ['测试文章']",
    )
    assert msg("note.title_not_text") in NoteFormatter.validate_markdown(
        non_string,
        language="zh",
    )


def test_extract_title_folds_literal_scalar_newlines() -> None:
    literal = VALID.replace("title: 测试文章", "title: |\n  测试文章\n  副标题")
    title = NoteFormatter.extract_title(literal)

    assert title == "测试文章 副标题"
    assert "\n" not in title


def test_extract_title_handles_quoted_colon_unicode_and_non_string_fallback() -> None:
    assert (
        NoteFormatter.extract_title(
            VALID.replace("title: 测试文章", 'title: "文章：副标题"')
        )
        == "文章：副标题"
    )
    assert (
        NoteFormatter.extract_title(
            VALID.replace("title: 测试文章", 'title: "日本語タイトル"')
        )
        == "日本語タイトル"
    )
    for raw in ("title: 123", "title: true"):
        markdown = VALID.replace("title: 测试文章", raw)
        assert NoteFormatter.extract_title(markdown) == "测试文章"


def test_finalization_removes_non_http_external_links_and_html_links() -> None:
    external_forms = [
        "[协议相对链接](//evil.example/path)",
        "[邮箱](mailto:person@example.com)",
        "[文件](ftp://evil.example/file)",
        "[本地文件](file:///etc/passwd)",
        "[执行](javascript:alert(1))",
        "[数据](data:text/html,evil)",
        "<mailto:person@example.com>",
        "www.evil.example/path",
        "//evil.example/path",
        "//localhost:8000/path",
        "//127.0.0.1:8000/path",
        "https&#58;//evil.example/entity",
        "mailto&#58;person@example.com",
        '<a href="https&#58;//evil.example/path">外部页面</a>',
        '<img src="https://evil.example/image.png" alt="外部图片">',
        "[引用链接][external]\n\n[external]: https://evil.example/reference",
    ]
    markdown = VALID.replace("正文内容。", "\n\n".join(external_forms))

    finalized = NoteFormatter.finalize_markdown(
        markdown,
        fallback_title="测试文章",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="",
        original_video_url="https://www.douyin.com/video/123",
        language="zh",
    )
    body = finalized.split("---", 2)[2]

    assert "evil.example" not in body
    assert "mailto:" not in body
    assert "javascript:" not in body
    assert "data:" not in body
    assert "协议相对链接" in body
    assert "外部页面" in body
    assert "外部图片" in body
    assert "引用链接" in body
    assert NoteFormatter.validate_markdown(
        finalized,
        expected_original_video_url="https://www.douyin.com/video/123",
        language="zh",
    ) == []


def test_finalization_removes_bare_domains_without_path() -> None:
    markdown = VALID.replace(
        "正文内容。",
        (
            "裸域名 example.com 与 example.cn。"
            "多级域名 docs.python.org。\n\n"
            "技术 Node.js，版本 1.2.3，"
            "代码 app/main.py 与 config.json/path，"
            "邮箱 user@example.com。"
        ),
    )

    finalized = NoteFormatter.finalize_markdown(
        markdown,
        fallback_title="测试文章",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="",
        original_video_url="https://www.douyin.com/video/123",
        language="zh",
    )
    body = finalized.split("---", 2)[2]

    assert " example.com" not in body
    assert "example.cn" not in body
    assert "与 。多级域名" in body
    assert "docs.python.org" not in body
    for plain_text in (
        "Node.js",
        "1.2.3",
        "app/main.py",
        "config.json/path",
        "user@example.com",
    ):
        assert plain_text in body

    assert msg("note.unlinked_source") in NoteFormatter.validate_markdown(
        VALID.replace("正文内容。", "正文含 example.com 域名。"),
        language="zh",
    )


def test_finalization_cleans_orphan_scheme_after_cjk_glued_url() -> None:
    for body_text in ("见https://example.com/path 说明", "见https://example.com 说明"):
        markdown = VALID.replace("正文内容。", body_text)
        finalized = NoteFormatter.finalize_markdown(
            markdown,
            fallback_title="测试文章",
            fallback_tags=["人工智能", "工作流", "知识管理"],
            original_title="",
            original_video_url="https://www.douyin.com/video/123",
            language="zh",
        )
        body = finalized.split("---", 2)[2]

        assert "https://" not in body
        assert "example.com" not in body


def test_validation_rejects_non_http_external_links_before_finalization() -> None:
    for external in (
        "[协议相对链接](//evil.example/path)",
        "[邮箱](mailto:person@example.com)",
        "www.evil.example/path",
        "https&#58;//evil.example/entity",
        '<a href="https&#58;//evil.example/path">外部页面</a>',
    ):
        markdown = VALID.replace("正文内容。", external)
        assert msg("note.unlinked_source") in NoteFormatter.validate_markdown(
            markdown,
            language="zh",
        )

    local_anchor = VALID.replace(
        "正文内容。",
        "[文章章节](#section) 和 <a href=\"#section\">本地锚点</a>",
    )
    finalized = NoteFormatter.finalize_markdown(
        local_anchor,
        fallback_title="测试文章",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="",
        original_video_url="https://www.douyin.com/video/123",
        language="zh",
    )
    assert "[文章章节](#section)" in finalized
    assert '<a href="#section">本地锚点</a>' in finalized


def test_finalization_removes_email_autolink_and_bare_domain_paths_conservatively() -> None:
    markdown = VALID.replace(
        "正文内容。",
        (
            "邮箱 <user@example.com>；"
            "站点 example.com/path；"
            "文档 docs.python.org/guide；"
            "仓库 github.com/a/b。\n\n"
            "代码 app/main.py，配置 config.json/path，"
            "技术 Node.js，版本 1.2.3。"
        ),
    )

    finalized = NoteFormatter.finalize_markdown(
        markdown,
        fallback_title="测试文章",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="",
        original_video_url="https://www.douyin.com/video/123",
        language="zh",
    )
    body = finalized.split("---", 2)[2]

    for external in (
        "user@example.com",
        "example.com/path",
        "docs.python.org/guide",
        "github.com/a/b",
    ):
        assert external not in body
    for plain_text in ("app/main.py", "config.json/path", "Node.js", "1.2.3"):
        assert plain_text in body
    assert NoteFormatter.validate_markdown(
        finalized,
        expected_original_video_url="https://www.douyin.com/video/123",
        language="zh",
    ) == []


def test_validation_rejects_email_autolink_and_bare_domain_paths_without_false_positives() -> None:
    for external in (
        "<user@example.com>",
        "example.com/path",
        "docs.python.org/guide",
        "github.com/a/b",
    ):
        markdown = VALID.replace("正文内容。", external)
        assert msg("note.unlinked_source") in NoteFormatter.validate_markdown(
            markdown,
            language="zh",
        )

    safe_text = VALID.replace(
        "正文内容。",
        "app/main.py、config.json/path、Node.js 和版本 1.2.3。",
    )
    assert msg("note.unlinked_source") not in NoteFormatter.validate_markdown(
        safe_text,
        language="zh",
    )


def test_validation_rejects_duplicate_yaml_keys_and_unsafe_tags() -> None:
    duplicate_title = VALID.replace(
        "title: 测试文章",
        "title: 测试文章\ntitle: 测试文章",
    )
    assert msg("note.frontmatter_duplicate_key") in NoteFormatter.validate_markdown(
        duplicate_title,
        language="zh",
    )

    duplicate_source = VALID.replace(
        "source: https://v.douyin.com/a/",
        (
            'source: "https://evil.example/video/123"\n'
            'source: "https://www.douyin.com/video/123"'
        ),
    )
    assert msg("note.frontmatter_duplicate_key") in NoteFormatter.validate_markdown(
        duplicate_source,
        expected_original_video_url="https://www.douyin.com/video/123",
        language="zh",
    )

    for tags, expected_error in (
        ("[{name: 人工智能}, 1, null]", msg("note.tags_empty")),
        ('["", " ", 知识管理]', msg("note.tags_empty")),
        ("[人工智能, 人工智能, 人工智能]", msg("note.tags_duplicate")),
    ):
        markdown = VALID.replace(
            "tags: [人工智能, 工作流, 知识管理]",
            f"tags: {tags}",
        )
        assert expected_error in NoteFormatter.validate_markdown(
            markdown,
            language="zh",
        )

    disallowed_frontmatter_url = VALID.replace(
        "source: https://v.douyin.com/a/",
        "source: https://v.douyin.com/a/\ncustom: https://evil.example/metadata",
    )
    assert msg("note.yaml_external_link") in NoteFormatter.validate_markdown(
        disallowed_frontmatter_url,
        language="zh",
    )


def test_quality_warning_normalization_deduplicates_visual_equivalents() -> None:
    warned = insert_quality_warning(
        VALID,
        [
            "  重要证据局限：准确率为 99%  ",
            "重要证据局限：准确率为 99%",
            "重要证据局限：准确率为\n99%",
        ],
        language="zh",
    )

    assert extract_quality_warnings(warned, language="zh") == [
        "重要证据局限：准确率为 99%"
    ]
    assert warned.count("> - 重要证据局限：准确率为 99%") == 1

    freeform = VALID.replace(
        "## 正文",
        "> [!warning] 质量提示\n> 重要证据局限：这条自由文本也需要保留\n\n## 正文",
    )
    assert extract_quality_warnings(freeform, language="zh") == [
        "重要证据局限：这条自由文本也需要保留"
    ]


def test_quality_warnings_are_rewritten_for_readers() -> None:
    rewritten = humanize_quality_warnings(
        [
            "关键内容尚未完成核实：这是视频中关于薪资谈判的核心论据，但缺乏权威来源支持。",
            "evidence编号[1]对cu-7（校招薪资固定且无议价空间）的核实结果为 conflicted，"
            "且该evidence confidence为medium且critical为true，但证据材料未提供ref_1/ref_7等具体引用内容，"
            "无法在成品中落实修正。",
            "成品markdown中'通常情况下，同职位本科和硕士的薪资区间固定，浮动不大，"
            "主要根据面试表现评估'与cu-7的raw text一致，但证据已标记conflicted，此句应修正但缺乏可靠来源。",
            "上游服务暂时不可用",
            "归档目录“求职”仍需人工复核：还不够确定正式归档目录，已放到待归类。",
            "复核模型无法确认「准确率为 99%」",
            "关键事实被外部证据证伪： content_units[10]和 markdown 正文中的'作者观点'部分，"
            "断言校招薪资'固定''浮动间极小'，但 evidence[0]指出同一公司同一岗位应届生薪资可能因面试表现、"
            "Offer 数量、谈判技巧等因素相差30%以上，签字费补贴等有协商空间。"
            "这导致该内容单元与 markdown 中的相应段落存在事实性错误。",
            "无法可靠修正：对于该争议性事实，无法确定仅保留作者原话或仅采用外部信息哪种更准确，"
            "且若修改会影响 markdown 中'总结'部分对作者观点与外部事实的衔接，故无法产出单一可靠的修正版本。",
        ],
        language="zh"
    )
    joined = "\n".join(rewritten)
    assert "关键内容尚未完成核实：这是视频中关于薪资谈判的核心论据，但缺乏权威来源支持。" in rewritten
    assert any("校招薪资固定且无议价空间" in item for item in rewritten)
    assert any("同职位本科和硕士的薪资区间固定" in item for item in rewritten)
    assert "内容复核暂时没完成，相关结论请人工核对。" in rewritten
    assert any("求职" in item for item in rewritten)
    assert any("准确率为 99%" in item for item in rewritten)
    assert not any("复核模型" in item for item in rewritten)
    assert any("校招薪资" in item and "固定" in item for item in rewritten)
    assert any("还不能自动改成唯一结论" in item for item in rewritten)
    for token in (
        "cu-7",
        "ref_1",
        "evidence编号",
        "evidence[0]",
        "content_units[10]",
        "content_units",
        "conflicted",
        "confidence",
        "critical",
        "raw text",
        "markdown",
        "内容单元",
        "作者观点",
    ):
        assert token not in joined
    assert rewritten == humanize_quality_warnings(rewritten, language="zh")


def test_content_warnings_keep_ordinary_words_and_drop_internal_ids() -> None:
    for warning in (
        "重要证据局限：Mate 60 Pro 使用了国产 5G 芯片",
        "公开来源与视频说法不一致：iPhone 15 Pro 的续航能达到 30 小时",
        "公开来源与视频说法不一致：用 Markdown 写笔记比 Word 快一倍",
        "重要证据局限：这款手机通过了 Verified 认证",
        "公开来源与视频说法不一致：Critical Thinking 能提升收入",
    ):
        assert humanize_quality_warnings([warning], language="zh") == [warning]
        assert content_unresolved_warnings([warning], language="zh") == [warning]

    cleaned = humanize_quality_warnings(
        ["公开来源与视频说法不一致：cu-12（unit_id）与 ref_3 所述 content_units[2] 的续航不符"],
        language="zh"
    )
    assert len(cleaned) == 1
    assert cleaned[0].startswith("公开来源与视频说法不一致：") and cleaned[0].endswith("的续航不符")
    for token in ("cu-12", "unit_id", "ref_3", "content_units", "（）", "请谨慎看待"):
        assert token not in cleaned[0]
    assert cleaned == humanize_quality_warnings(cleaned, language="zh")


def test_finalize_strips_body_timecodes_and_keeps_yaml_times() -> None:
    markdown = VALID.replace(
        "正文内容。",
        "准确率为 99%（00:23）。\n\n[00:12] 先讲步骤。\n\n- [01:02] 保持列表缩进。\n\n00:18 开头不要时间码。\n\n在 01:05 处停顿。\n\n在 09:30 处补充。\n\n口播时间见上。\n\n结论。 00:45",
    )
    finalized = NoteFormatter.finalize_markdown(
        markdown,
        fallback_title="测试文章",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="实际原视频标题",
        original_video_url="https://www.douyin.com/video/123",
        published="2026-08-10",
        language="zh",
    )
    body = finalized.split("---", 2)[2]
    assert "准确率为 99%。" in body
    assert "先讲步骤。" in body
    assert "- 保持列表缩进。" in body
    assert "开头不要时间码。" in body
    assert "00:18" not in body
    assert "01:05" not in body
    assert "口播时间" not in body
    assert "停顿。" in body
    assert "结论。" in body
    assert "[00:12]" not in body
    assert "00:23" not in body
    assert "09:30" not in body and "补充。" in body
    assert "00:45" not in body
    frontmatter = __import__("yaml").safe_load(finalized.split("---", 2)[1])
    assert frontmatter["published"] == "2026-08-10"
    stamped = NoteFormatter.stamp_note_metadata(
        finalized,
        original_video_url="https://www.douyin.com/video/123",
        completed_at="2026-08-10T12:34:56+08:00",
        original_title="实际原视频标题",
        language="zh",
    )
    stamped_frontmatter = __import__("yaml").safe_load(stamped.split("---", 2)[1])
    expected_recorded_at = datetime.fromisoformat(
        "2026-08-10T12:34:56+08:00"
    ).astimezone().strftime("%Y-%m-%d %H:%M")
    assert stamped_frontmatter["录入时间"] == expected_recorded_at
    assert NoteFormatter.validate_markdown(
        stamped,
        expected_original_video_url="https://www.douyin.com/video/123",
        language="zh",
    ) == []


def test_finalize_keeps_clock_times_in_body() -> None:
    body = (
        "作者每天在 5:30 起床，闹钟定在6:30。\n\n发布会在 10:00 开始。\n\n"
        "直播时间是晚上 20:00。\n\n上午场（9:00-12:00）适合新手。\n\n"
        "发布会在 09:00 开始。\n\n每天 05:30 起床。\n\n闹钟定在 05:30。\n\n"
        "上午场（09:00–12:00）适合新手。\n\n09:00 签到。"
    )
    markdown = VALID.replace("正文内容。", body)
    finalized = NoteFormatter.finalize_markdown(markdown, **_FINALIZE_KWARGS)

    assert body in finalized
    assert not NoteFormatter.body_has_timecode(finalized)
    assert NoteFormatter.validate_markdown(finalized, "https://www.douyin.com/video/123", language="zh") == []


def test_validate_rejects_remaining_body_timecodes() -> None:
    markdown = VALID.replace("正文内容。", "结论（00:23）。")
    assert msg("note.timecodes") in NoteFormatter.validate_markdown(markdown, language="zh")


_FINALIZE_KWARGS = {
    "fallback_title": "测试文章",
    "fallback_tags": ["人工智能", "工作流", "知识管理"],
    "original_title": "实际原视频标题",
    "original_video_url": "https://www.douyin.com/video/123",
    "language": "zh",
}


def test_unverified_claim_warns_body_sentence_once_skips_substring_and_abstract() -> None:
    claim = "准确率为 99%"
    markdown = VALID.replace(
        "> 一句话结论。",
        "> 准确率为 99%。",
    ).replace(
        "正文内容。",
        "最终准确率为 99%以上。\n\n作者声称准确率为 99%。\n\n准确率为 99%。",
    )

    result = apply_unverified_callouts(markdown, [claim], language="zh")
    body = result.split("---", 2)[2]

    assert "> [!abstract] 核心摘要\n> 准确率为 99%。\n" in body
    assert "（未核实）" not in body
    assert body.count("[!warning] 未核实") == 1
    assert (
        "作者声称准确率为 99%。\n\n> [!warning] 未核实\n"
        "> “作者声称准确率为 99%”与查到的来源不符，引用或照做前请自行核对。\n\n准确率为 99%。"
    ) in body


def test_allowlist_url_normalizes_host_case_default_port_and_trailing_slash() -> None:
    cited = VALID.replace(
        "正文内容。",
        "[官方资料](https://Example.com:443/doc/)支持该结论。",
    )
    allowed = {"https://example.com/doc"}
    error = msg("note.unlinked_source")
    assert NoteFormatter.validate_markdown(cited, allowed_external_urls=allowed, language="zh") == []
    assert (
        NoteFormatter.remove_body_urls(cited, allowed_external_urls=allowed) == cited
    )
    forged = cited.replace(
        "https://Example.com:443/doc/",
        "https://example.com/other",
    )
    assert error in NoteFormatter.validate_markdown(
        forged,
        allowed_external_urls=allowed,
        language="zh",
    )


def test_local_repair_and_finalize_are_idempotent() -> None:
    leading_quote = """---
title: 前端工具链
tags: [前端开发, 工具链, JavaScript]
source:
custom_field: keep

# 前端工具链

> 一句话结论。要点一。要点二。要点三。

## 正文

正文内容。

## 总结

总结内容。
"""
    samples = (
        VALID,
        VALID.replace(
            "> [!abstract] 核心摘要",
            "> [!note] 核心摘要\n> [!abstract] 核心摘要",
        ),
        VALID.replace(
            "> [!abstract] 核心摘要",
            "> [!note] 核心摘要\n"
            "> [!abstract] 其他标题\n"
            "> 这是另一个有真实标题的引用块正文。\n"
            "> - 其他标题的要点",
        ),
        VALID.replace(
            (
                "> 一句话结论。\n"
                "> - 要点一\n"
                "> - 要点二\n"
                "> - 要点三"
            ),
            (
                "> 第一行结论。\n"
                "> 第二行补充结论。\n"
                "> - 已有要点"
            ),
        ),
        leading_quote,
    )
    for sample in samples:
        repaired = NoteFormatter.local_repair_markdown(sample, language="zh")
        assert NoteFormatter.local_repair_markdown(repaired, language="zh") == repaired
        first = NoteFormatter.finalize_markdown(sample, **_FINALIZE_KWARGS)
        second = NoteFormatter.finalize_markdown(first, **_FINALIZE_KWARGS)
        assert second == first
        hedged = NoteFormatter.finalize_markdown(
            sample.replace("正文内容。", "准确率为 99%。"),
            unverified_claims=["准确率为 99%"],
            **_FINALIZE_KWARGS,
        )
        assert NoteFormatter.finalize_markdown(
            hedged,
            unverified_claims=["准确率为 99%"],
            **_FINALIZE_KWARGS,
        ) == hedged


def test_finalize_drops_evidence_the_model_wrote_without_research() -> None:
    markdown = VALID.replace(
        "source: https://v.douyin.com/a/",
        "source: https://v.douyin.com/a/\nevidence:\n  - 某权威机构报告（已核实）",
    )
    finalized = NoteFormatter.finalize_markdown(markdown, evidence=[], **_FINALIZE_KWARGS)
    assert "evidence" not in load_yaml_mapping(finalized.split("---", 2)[1])


@pytest.mark.parametrize("status,enabled", [("verified", True), ("conflicted", True), ("verified", False)])
def test_refresh_changes_only_managed_properties(status, enabled):
    original = '---\ntitle: 用户标题\ncustom: 保留\nverification: unresolved\nevidence: [旧值]\n---\n\n# 用户标题\n\n用户编辑；已删提示。  \n\n'
    result = NoteFormatter.refresh_research_metadata(
        original, verification=status, evidence=[{"title": "新来源", "site": "example.com", "status": status}],
        evidence_enabled=enabled,
        language="zh",
    )
    before_body = split_frontmatter_block(original)[1]
    after_body = split_frontmatter_block(result)[1]
    assert after_body == before_body
    fields = load_yaml_mapping(result.split("---", 2)[1])
    assert fields["title"] == "用户标题"
    assert fields["custom"] == "保留"
    assert fields["verification"] == status
    assert ("evidence" in fields) == enabled
    if enabled:
        assert "新来源" in fields["evidence"][0]
        assert ("已核实" if status == "verified" else "来源不符") in fields["evidence"][0]
    assert "[!warning]" not in result


QUALITY_CASES = json.loads((Path(__file__).parent / "fixtures/note_quality_cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", QUALITY_CASES, ids=lambda case: case["name"])
def test_quality_reference_corpus_survives_formatting(case):
    """Synthetic annotated reference outputs, not a claim about live model quality."""
    result = NoteFormatter.finalize_markdown(
        case["reference_markdown"], fallback_title=case["name"],
        fallback_tags=["学习", "实践", "方法"], original_title="",
        original_video_url="https://v.douyin.com/fixture",
        unverified_claims=case.get("unverified_claims", []),
        language="zh",
    )
    assert NoteFormatter.validate_markdown(result, language="zh") == []
    _, body = split_frontmatter_block(result)
    for phrase in case["required"]:
        assert phrase in body, f"遗漏或改意：{phrase}"
    for phrase in case["forbidden"]:
        assert phrase not in body
    positions = [body.index(phrase) for phrase in case["required"]]
    if case["name"] == "教程步骤":
        assert positions == sorted(positions)


VALID_NOTE = """---
title: Test
tags: [one, two, three]
source: https://v.douyin.com/a/
---
# Test

> [!abstract] 核心摘要
> conclusion
> - one
> - two
> - three

## 正文
body

## 总结
summary
"""


@pytest.mark.parametrize(
    "opening,closing",
    [("```", "```"), ("```python", "```"), ("````md", "````"), ("~~~", "~~~"), ("~~~text", "~~~"), ("   ```swift", "   ```")],
)
def test_fenced_code_cannot_forge_note_structure(opening: str, closing: str) -> None:
    fake = f"\n{opening}\n# Fake\n> [!abstract] Fake\n## 总结\n## 参考资料\n{closing}\n"
    assert NoteFormatter.validate_markdown(VALID_NOTE + fake, language="zh") == []
