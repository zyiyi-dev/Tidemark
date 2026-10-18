import pytest

from app.messages import msg
from app.note_format import NoteFormatter
from app.note_markdown import mermaid_errors
from app.note_unverified import apply_unverified_callouts, is_covered

NOTE = """---
title: 测试文章
tags: [人工智能, 工作流, 知识管理]
source: https://v.douyin.com/a/
---
# 测试文章

> [!abstract] 核心摘要
> 一句话结论。
> - 要点一

## 正文

{body}

## 总结

总结内容。
"""

SUFFIX = "与查到的来源不符，引用或照做前请自行核对。"


def note(body: str) -> str:
    return NOTE.replace("{body}", body)


def test_marks_in_one_paragraph_merge_into_a_list_callout() -> None:
    result = apply_unverified_callouts(
        note("作者说**速度**提升 3 倍（未核实）。[官方文档](https://a.example)称免费（未核实）。\n第二行。"),
        ["作者说速度提升 3 倍", "官方文档称免费"],
        language="zh",
    )
    assert result.count("[!warning] 未核实") == 1
    assert (
        "作者说**速度**提升 3 倍。[官方文档](https://a.example)称免费。\n第二行。\n\n"
        "> [!warning] 未核实\n"
        "> 以下说法与查到的来源不符，引用或照做前请自行核对：\n"
        "> - 作者说速度提升 3 倍\n"
        "> - 官方文档称免费\n\n## 总结"
    ) in result


def test_claim_equal_to_title_is_warned_in_the_body_and_refinalize_is_stable() -> None:
    title = "每天喝八杯水会伤肾"
    markdown = note("医生说每天喝八杯水会伤肾，这个说法有争议。").replace("测试文章", title)
    kwargs = {
        "fallback_title": title,
        "fallback_tags": ["人工智能", "工作流", "知识管理"],
        "original_video_url": "https://v.douyin.com/a/",
        "unverified_claims": [title],
        "language": "zh",
    }
    for original_title in ("每天喝八杯水会伤肾吗", title):
        first = NoteFormatter.finalize_markdown(markdown, original_title=original_title, **kwargs)
        assert f"# {title}\n\n原视频标题：{original_title}\n\n> [!abstract] 核心摘要" in first
        assert f"这个说法有争议。\n\n> [!warning] 未核实\n> “医生说{title}”{SUFFIX}" in first
        assert NoteFormatter.finalize_markdown(first, original_title=original_title, **kwargs) == first


def test_abstract_mark_is_removed_without_a_callout() -> None:
    markdown = note("正文内容。").replace("> 一句话结论。", "> 准确率为 99%（未核实）。")
    result = apply_unverified_callouts(markdown, [], language="zh")
    assert "> 准确率为 99%。\n" in result
    assert "[!warning] 未核实" not in result


def test_mark_in_other_callout_puts_warning_after_that_callout() -> None:
    result = apply_unverified_callouts(
        note("> [!tip] 补充\n> 这类工具通常免费（未核实）。\n\n正文。"), ["这类工具通常免费"],
        language="zh"
    )
    assert (
        "> [!tip] 补充\n> 这类工具通常免费。\n\n"
        f"> [!warning] 未核实\n> “这类工具通常免费”{SUFFIX}\n\n正文。"
    ) in result


def test_list_and_table_marks_warn_after_the_whole_block() -> None:
    body = "- 第一步（未核实）\n- 第二步\n\n| 项目 | 价格 |\n|---|---|\n| 会员 | 30 元（未核实） |\n| 其它 | 免费 |"
    result = apply_unverified_callouts(note(body), ["第一步", "会员 30 元"], language="zh")
    assert f"- 第一步\n- 第二步\n\n> [!warning] 未核实\n> “第一步”{SUFFIX}\n\n| 项目" in result
    assert f"| 其它 | 免费 |\n\n> [!warning] 未核实\n> “会员，30 元”{SUFFIX}\n\n## 总结" in result


def test_long_sentence_is_truncated_with_ellipsis() -> None:
    sentence = "这" * 100
    result = apply_unverified_callouts(note(f"{sentence}（未核实）。"), [sentence], language="zh")
    assert f"> “{'这' * 80}…”{SUFFIX}" in result


def test_mark_in_code_fence_stays() -> None:
    body = "```text\n示例（未核实）\n```"
    assert apply_unverified_callouts(note(body), [], language="zh") == note(body)


def test_unmatched_claim_goes_to_one_callout_before_summary() -> None:
    claims = ["视频里说这个方法三天就能见效", "作者提到 2024 年用户增长两倍"]
    once = apply_unverified_callouts(note("正文内容。"), claims, language="zh")
    assert (
        "正文内容。\n\n> [!warning] 未核实\n"
        "> 视频中还有以下说法与查到的来源不符，引用或照做前请自行核对：\n"
        "> - 视频里说这个方法三天就能见效\n"
        "> - 作者提到 2024 年用户增长两倍\n\n## 总结"
    ) in once
    assert apply_unverified_callouts(once, claims, language="zh") == once
    extended = apply_unverified_callouts(once, [*claims, "另一个完全不同的说法需要核对"], language="zh")
    assert extended.count("[!warning] 未核实") == 1
    assert "> - 另一个完全不同的说法需要核对\n\n## 总结" in extended


def test_paraphrased_claim_is_covered_by_marked_sentence() -> None:
    body = "这项技术准确率高达 99%（未核实）。"
    result = apply_unverified_callouts(note(body), ["作者声称这项技术的准确率为 99%"], language="zh")
    assert result.count("[!warning] 未核实") == 1
    assert "视频中还有" not in result


def test_coverage_needs_matching_numbers_and_enough_overlap() -> None:
    assert is_covered("作者声称这项技术的准确率为 99%", "这项技术准确率高达 99%")
    assert not is_covered("A 模型准确率为 80%", "A 模型准确率为 99%")
    assert not is_covered("每天喝八杯水有助于减肥", "这项技术准确率高达 99%")


def test_coverage_keeps_subject_and_polarity() -> None:
    claim = "该产品适合所有儿童长期使用"
    assert is_covered(claim, "该产品适合所有儿童长期服用")
    assert not is_covered(claim, "我不认为该产品适合所有儿童长期使用")
    assert not is_covered(claim, "该产品并不适合所有儿童长期使用")
    assert not is_covered("这项技术的准确率为 99%", "我在测试中测得这项技术的准确率为 99%")
    assert is_covered("这个药没有副作用", "这个药没有任何副作用")


def test_personal_or_opposite_sentence_is_not_warned_for_a_listed_claim() -> None:
    claim = "这项技术的准确率为 99%"
    personal = "我在测试中测得这项技术的准确率为 99%"
    result = apply_unverified_callouts(note(f"{personal}（未核实）。"), [claim], language="zh")
    assert f"{personal}。" in result
    assert f"“{personal}”" not in result
    assert f"> - {claim}\n" in result or f"“{claim}”" in result
    assert result.count("[!warning] 未核实") == 1
    assert apply_unverified_callouts(result, [claim], language="zh") == result

    listed = "该产品适合所有儿童长期使用"
    opposite = "我不认为该产品适合所有儿童长期使用"
    written = note(f"{opposite}。\n\n> [!warning] 未核实\n> “{opposite}”{SUFFIX}")
    result = apply_unverified_callouts(written, [listed], language="zh")
    assert f"“{opposite}”" not in result
    assert f"> - {listed}\n" in result


@pytest.mark.parametrize(
    ("claim", "opposite"),
    [
        ("这种方法影响正常运行", "这种方法毫不影响正常运行"),
        ("This device is waterproof", "This device is not waterproof"),
        ("This device is waterproof", "This device isn't waterproof"),
    ],
)
def test_opposite_marked_sentence_is_not_warned_for_a_listed_claim(claim: str, opposite: str) -> None:
    result = apply_unverified_callouts(note(f"{opposite}（未核实）。"), [claim], language="zh")
    assert f"“{opposite}”" not in result
    assert f"{opposite}。" in result
    assert f"“{claim}”" in result or f"> - {claim}\n" in result
    assert apply_unverified_callouts(result, [claim], language="zh") == result


def test_double_negation_keeps_the_listed_stance() -> None:
    assert is_covered("这种药能够治疗感冒", "这种药不是不能治疗感冒")
    assert is_covered("这款设备具有防水功能", "这款设备并非没有防水功能")


@pytest.mark.parametrize(
    "item",
    [
        "我用了这款设备并且它不具有防水功能…",
        "这款设备不具有防水功能…",
        "这款设备具有 3 级防水功能…",
    ],
)
def test_truncated_unlisted_callout_item_is_dropped(item: str) -> None:
    claim = "这款设备具有防水功能"
    written = note(f"说明。\n\n> [!warning] 未核实\n> - {item}\n> - 另一条也写在这里")
    result = apply_unverified_callouts(written, [claim], language="zh")
    assert item not in result
    assert f"“{claim}”" in result or f"> - {claim}\n" in result
    assert apply_unverified_callouts(result, [claim], language="zh") == result


@pytest.mark.parametrize(
    "claim",
    ["这" * 78 + "不行了啊啊啊", "这" * 78 + "12345 个", "我" * 100],
)
def test_system_truncated_item_survives_refinalize(claim: str) -> None:
    once = apply_unverified_callouts(note("正文内容。"), [claim, "另一个完全不同的说法需要核对"], language="zh")
    assert "…\n" in once
    assert apply_unverified_callouts(once, [claim, "另一个完全不同的说法需要核对"], language="zh") == once


def test_new_mark_merges_into_following_callout_on_refinalize() -> None:
    claims = ["甲说法成立", "乙说法也成立"]
    once = apply_unverified_callouts(note("甲说法成立（未核实）。"), claims[:1], language="zh")
    again = apply_unverified_callouts(once.replace("甲说法成立。", "甲说法成立。乙说法也成立（未核实）。"), claims, language="zh")
    assert again.count("[!warning] 未核实") == 1
    assert "> - 甲说法成立\n> - 乙说法也成立\n" in again


def test_finalize_is_idempotent_and_valid_with_callouts() -> None:
    kwargs = {
        "fallback_title": "测试文章",
        "fallback_tags": ["人工智能", "工作流", "知识管理"],
        "original_title": "",
        "original_video_url": "https://v.douyin.com/a/",
        "language": "zh",
    }
    markdown = note("甲说法成立（未核实）。\n\n乙段落有原句这个方法三天就能见效。")
    claims = ["甲说法成立", "这个方法三天就能见效", "从未出现在正文里的说法"]
    first = NoteFormatter.finalize_markdown(markdown, unverified_claims=claims, **kwargs)
    assert NoteFormatter.finalize_markdown(first, unverified_claims=claims, **kwargs) == first
    assert first.count("[!warning] 未核实") == 3
    assert NoteFormatter.validate_markdown(first, language="zh") == []


# --- Callout and Mermaid limits ----------------------------------------------------------------


def tips(count: int) -> str:
    return "\n\n".join(f"> [!tip] 补充\n> 解释 {index}。" for index in range(count))


def test_four_supplements_and_two_other_callouts_pass() -> None:
    body = tips(4) + "\n\n> [!note] 注意\n> 一。\n\n> [!info] 背景\n> 二。\n\n" + (
        f"> [!warning] 未核实\n> “某句”{SUFFIX}"
    )
    assert NoteFormatter.validate_markdown(note(body), language="zh") == []


def test_fifth_supplement_and_third_other_callout_fail() -> None:
    errors = NoteFormatter.validate_markdown(note(tips(5)), language="zh")
    assert msg("note.tip_callouts") in errors
    others = "\n\n".join(f"> [!note] 注意{index}\n> 内容。" for index in range(3))
    assert msg("note.other_callouts") in NoteFormatter.validate_markdown(note(others), language="zh")


def test_extra_supplements_are_downgraded_instead_of_failing() -> None:
    body = tips(5) + "\n\n" + "\n\n".join(f"> [!note] 注意{index}\n> 内容。" for index in range(3))
    limited = NoteFormatter.limit_non_abstract_callouts(note(body))
    assert limited.count("> [!tip] 补充") == 4
    assert limited.count("> **补充**") == 1
    assert "> **注意2**" in limited
    assert NoteFormatter.validate_markdown(limited, language="zh") == []


def mermaid(content: str) -> str:
    return f"```mermaid\n{content}\n```"


def test_three_valid_mermaid_diagrams_pass() -> None:
    body = "\n\n".join(
        [
            mermaid('flowchart TD\n  A["准备(可选)"] --> B["完成"]\n  C[(数据库)] --> B'),
            mermaid("sequenceDiagram\n  用户->>系统: 请求"),
            mermaid("mindmap\n  root((主题))\n    分支"),
        ]
    )
    assert NoteFormatter.validate_markdown(note(body), language="zh") == []


def test_fourth_mermaid_diagram_fails() -> None:
    body = "\n\n".join(mermaid("graph LR\n  A --> B") for _ in range(4))
    assert msg("note.mermaid_count") in NoteFormatter.validate_markdown(note(body), language="zh")


@pytest.mark.parametrize(
    "block,code",
    [
        ("```mermaid\nflowchart TD\n  A --> B", "note.mermaid_unclosed"),
        ("```mermaid\n\n```", "note.mermaid_empty"),
        ("```mermaid\nflowchart TD\n```", "note.mermaid_no_nodes"),
        ("```mermaid\nA --> B\n```", "note.mermaid_type"),
        ("```mermaid\nflowchart TD\n  A[开始(准备)] --> B\n```", "note.mermaid_parentheses"),
    ],
)
def test_mermaid_syntax_errors_tell_the_model_what_to_fix(block: str, code: str) -> None:
    assert mermaid_errors(note(block)) == [msg(code)]


def test_parentheses_outside_flowcharts_and_in_other_fences_are_allowed() -> None:
    body = mermaid("sequenceDiagram\n  A->>B: 调用 f(x)") + "\n\n```python\nprint([f(x)])\n```"
    assert mermaid_errors(note(body)) == []


def test_rich_article_keeps_tables_diagrams_and_supplements_across_refinalize() -> None:
    import json
    from pathlib import Path

    cases = json.loads((Path(__file__).parent / "fixtures/note_quality_cases.json").read_text(encoding="utf-8"))
    case = next(item for item in cases if item["name"] == "富文章")
    kwargs = {
        "fallback_title": case["name"],
        "fallback_tags": ["学习", "实践", "方法"],
        "original_title": "",
        "original_video_url": "https://v.douyin.com/fixture",
        "unverified_claims": case["unverified_claims"],
        "language": "zh",
    }
    first = NoteFormatter.finalize_markdown(case["reference_markdown"], **kwargs)
    assert NoteFormatter.finalize_markdown(first, **kwargs) == first
    assert first.count("[!warning] 未核实") == 1
    assert NoteFormatter.validate_markdown(first, language="zh") == []
    for phrase in case["required"]:
        assert phrase in first
