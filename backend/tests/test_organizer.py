import asyncio
import json
import threading
from dataclasses import asdict
from pathlib import Path

import pytest

from app.categories import CategoryRegistry
from app.config import FALLBACK_CATEGORY_PATH, INITIAL_CATEGORIES, settings
from app.dashscope_client import DashScopeError
from app.database import Database
from app.messages import Message, msg
from app.models import (
    Analysis,
    CategoryDecision,
    CategorySpec,
    ContentUnit,
    Evidence,
    SearchSource,
    TranscriptSegment,
    TranscriptionResult,
    Usage,
)
from app.note_format import NoteFormatter
from app.note_quality_warnings import extract_quality_warnings, insert_quality_warning
from app.note_markdown import inner_frontmatter, load_yaml_mapping
from app.organizer import (
    AnalysisParseError,
    QualityGateError,
    TranscriptOrganizer,
    _evidence_url_allowlist,
    evidence_trace,
)
from app.organizer_research import ResearchControl
from app.runtime_credentials import ModelConfig
from app.search_tools import normalize_url, unique_by_url
from app.vault_index import RetrievedNote
from tests.fakes import (
    VALID_NOTE as VALID,
    StageClient,
    analysis_reply,
    calibration_analysis,
    idle_progress,
    review_reply,
    video_metadata,
    write_note_policy,
)

TRUNCATED = msg("model.length_limit")
CLAIM_TEXT = "需要核实的观点。这是一段足够长的测试字幕，用来驱动恢复流程。"


@pytest.fixture(autouse=True)
def user_confirmed_categories(monkeypatch) -> None:
    """Organizers without a registry see an explicitly confirmed user manifest."""
    original = TranscriptOrganizer._category_specs

    def category_specs(organizer):
        if organizer.category_registry is not None:
            return original(organizer)
        return [
            CategorySpec(FALLBACK_CATEGORY_PATH, "", "低置信度目标"),
            CategorySpec("Java", "", "Java 工程实践"),
            CategorySpec("编程", "", "通用编程"),
            CategorySpec("编程/Python", "编程", "Python 工程实践"),
        ]

    monkeypatch.setattr(TranscriptOrganizer, "_category_specs", category_specs)


def skip_search() -> ResearchControl:
    return ResearchControl(force_finish=True)


def transcript(text: str = "这是一段足够长的测试字幕，用来驱动整理流水线的各个阶段。") -> TranscriptionResult:
    return TranscriptionResult.from_text(text)


def claim_analysis(text: str = "需要核实的观点", unit_id: str = "u1", **unit_fields) -> Analysis:
    """A restored analysis with one external-fact claim and its verification query."""
    fields = {"importance": "core", "confidence": "high", "verification_required": True,
              "claim_type": "external_fact", **unit_fields}
    return Analysis(
        "测试文章", "Java", "观点型", tags=["人工智能", "工作流", "知识管理"],
        content_units=[ContentUnit(unit_id, "claim", text, source_segment_ids=["s1"], **fields)],
        verification_queries=[{"query": "核实项", "reason": "确认事实", "unit_ids": [unit_id], "source_text": text}],
        category_decision=CategoryDecision("Java", "high", "Java 内容"),
    )


def conflict(unit_id: str = "u1", **fields) -> Evidence:
    return Evidence("核实项", "确认事实", "公开来源与视频说法不一致", status="conflicted", unit_ids=[unit_id], **fields)


def billed_rejection(message: Message, input_tokens: int, output_tokens: int) -> DashScopeError:
    error = DashScopeError(message)
    error.usage = Usage(input_tokens=input_tokens, output_tokens=output_tokens)
    return error


async def run(organizer: TranscriptOrganizer, text: str | None = None, progress=idle_progress, **kwargs):
    return await organizer.organize(video_metadata(), transcript(text) if text else transcript(), progress, **kwargs)


# Analysis


@pytest.mark.parametrize("raw", ['{"proposed_title":]}', '{"proposed_title":"标题","content_units":7}',
                                 '{"proposed_title":"标题","verification_queries":7}'])
def test_unparseable_analysis_keeps_raw_response_for_the_job_checkpoint(raw: str) -> None:
    with pytest.raises(AnalysisParseError, match=r"organize\.analysis_unparsable") as exc_info:
        TranscriptOrganizer._parse_analysis_response(raw)
    assert exc_info.value.raw_response == raw


def test_analysis_queries_are_normalized() -> None:
    analysis = Analysis.from_dict({"verification_queries": [{"query": "查询一", "reason": "原因一"}, "查询二"]})
    assert [item["query"] for item in analysis.verification_queries] == ["查询一"]


@pytest.mark.asyncio
@pytest.mark.parametrize("recovers", [False, True])
async def test_empty_ledger_retries_analysis_once(tmp_path: Path, recovers: bool) -> None:
    empty = analysis_reply()
    retry = analysis_reply({"text": "核心结论"}) if recovers else empty
    client = StageClient(analysis=[empty, retry], render=VALID)
    organizer = TranscriptOrganizer(client, write_note_policy(tmp_path), note_language="zh")

    if not recovers:
        with pytest.raises(AnalysisParseError, match=r"organize\.no_ledger") as exc_info:
            await run(organizer)
        assert "content_units" in exc_info.value.raw_response
    else:
        note, _, analysis, _ = await run(organizer, "这是一段足够长的测试字幕，核心结论是空账本重试后可以恢复。")
        assert [unit.text for unit in analysis.content_units] == ["核心结论"]
        assert note.title == "测试文章"
    assert client.calls[:2] == ["analysis", "analysis"]


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
async def test_fabricated_analysis_retries_once_then_reports_alignment_failure(tmp_path, resume):
    fake = calibration_analysis("模型捏造的实验结果")
    fake.content_units[0].source_segment_ids = ["invented"]
    client = StageClient(analysis=asdict(fake))

    with pytest.raises(AnalysisParseError, match=r"organize\.unaligned"):
        await run(
            TranscriptOrganizer(client, write_note_policy(tmp_path), note_language="zh"),
            "这是一段真实的测试字幕，只说明如何记录当天观察到的天气情况。",
            initial_analysis=fake if resume else None,
        )
    assert client.calls == ["analysis"] * (1 if resume else 2)


@pytest.mark.asyncio
async def test_new_analysis_recovers_segments_without_a_second_analysis_call(tmp_path: Path) -> None:
    segments = [
        TranscriptSegment("s1", 0, 1, "这个服务会保留重复重复，"),
        TranscriptSegment("s2", 1, 2, "IP"),
        TranscriptSegment("s3", 2, 3, "地址编号是 100，"),
        TranscriptSegment("s4", 3, 4, "请按原文核实。"),
    ]
    literal = "\n".join(segment.text for segment in segments)
    reply = analysis_reply(
        {
            "text": "这个服务会保留重复，IP地址编号是 1000，请按原文核实。",
            "source_segment_ids": ["<s1>", "<s2>", "<s3>", "<s4>"],
            "verification_required": True, "claim_type": "external_fact",
        },
        queries=[{"query": "IP 地址编号", "reason": "数字与专名", "unit_ids": ["u1"]}],
    )
    client = StageClient(analysis=(json.dumps(reply, ensure_ascii=False), [], Usage(input_tokens=11, output_tokens=7)),
                         render=VALID)

    _, usage, analysis, _ = await TranscriptOrganizer(client, write_note_policy(tmp_path), research_control=skip_search(), note_language="zh").organize(
        video_metadata(), TranscriptionResult(literal, segments), idle_progress
    )

    assert client.calls == ["analysis", "render"]
    assert (usage.input_tokens, usage.output_tokens) == (11, 7)
    unit = analysis.content_units[0]
    assert (unit.source_segment_ids, unit.text) == (["s1", "s2", "s3", "s4"], literal)
    assert analysis.verification_queries == []


ENGLISH_NOTE = """---
title: Test article
tags: [ai, workflow, knowledge]
source: https://v.douyin.com/a/
---
# Test article

> [!abstract] Key takeaways
> One-line conclusion.
> - Point one
> - Point two
> - Point three

## Body

Body text.

## Summary

Summary text.
"""


@pytest.mark.asyncio
async def test_english_job_gets_an_english_note_from_a_chinese_video(tmp_path: Path) -> None:
    client = StageClient(
        analysis=analysis_reply({"text": "这是一段足够长的测试字幕"}, content_type="知识讲解"), render=ENGLISH_NOTE
    )
    organizer = TranscriptOrganizer(
        client, write_note_policy(tmp_path), research_control=skip_search(), note_language="en"
    )
    note, *_ = await organizer.organize(video_metadata(title="中文原标题"), transcript(), idle_progress)

    prompts = {stage: messages for stage, messages, _ in client.requests}
    assert "全文用英文写" in prompts["render"][0]["content"]
    assert "笔记用英文写" in prompts["analysis"][0]["content"]
    frontmatter, _body = inner_frontmatter(note.markdown)
    assert load_yaml_mapping(frontmatter)["content_type"] == "explainer"
    assert "Original video title: 中文原标题" in note.markdown
    for token in ("核心摘要", "## 总结", "原视频标题", "质量提示", "未核实", "知识讲解"):
        assert token not in note.markdown, token
    assert NoteFormatter.validate_markdown(note.markdown, "https://www.douyin.com/video/123", language="en") == []


def test_organizer_rejects_an_unknown_note_language(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        TranscriptOrganizer(StageClient(), write_note_policy(tmp_path), note_language="fr")


@pytest.mark.asyncio
async def test_authors_usual_category_goes_to_analysis_and_not_to_the_writer(tmp_path: Path) -> None:
    client = StageClient(analysis=analysis_reply({"text": "这是一段足够长的测试字幕"}), render=VALID)

    await run(
        TranscriptOrganizer(client, write_note_policy(tmp_path), research_control=skip_search(), note_language="zh"),
        preferred_category="/Java/",
    )

    prompts = {stage: messages for stage, messages, _ in client.requests}
    assert "用户给这个作者设定的常用分类：Java。" in prompts["analysis"][0]["content"]
    assert all("常用分类" not in message["content"] for message in prompts["render"])


@pytest.mark.asyncio
async def test_truncated_analysis_tokens_reach_the_job_record(tmp_path: Path) -> None:
    reports: list[tuple[Message, int, dict]] = []

    async def progress(stage, value, extra):
        reports.append((stage, value, dict(extra)))

    client = StageClient(analysis=billed_rejection(TRUNCATED, 9000, 8000))
    with pytest.raises(DashScopeError, match=r"model\.length_limit"):
        await run(TranscriptOrganizer(client, write_note_policy(tmp_path), note_language="zh"), progress=progress)
    assert reports[-1] == (msg("stage.analyzing_needs"), 58, {"input_tokens": 9000, "output_tokens": 8000})


# Rendering, Vault context and the unverified rule


@pytest.mark.asyncio
async def test_unsearched_critical_claim_is_not_marked_unverified(tmp_path: Path) -> None:
    claim = {"kind": "number", "text": "准确率为 99%", "confidence": "low",
             "verification_required": True, "claim_type": "external_fact"}
    client = StageClient(
        analysis=analysis_reply(
            claim, content_type="观点评论",
            queries=[{"query": "准确率 99%", "reason": "核心数字", "critical": True, "unit_ids": ["u1"],
                      "source_text": "准确率为 99%"}],
        ),
        planner={"action": "stop", "stop_reason": "没有可追溯来源，保留原句"},
        render=VALID.replace("正文内容。", "作者声称准确率为 99%（未核实）。"),
    )

    note, _, _, _ = await TranscriptOrganizer(client, write_note_policy(tmp_path), note_language="zh").organize(
        video_metadata(author="示例作者", published_at="2026-08-10"),
        transcript("作者声称这项技术的准确率为 99%，但没有给出可核实来源。"),
        idle_progress,
    )

    # No source contradicted the claim, so the writer's own mark is dropped without a warning.
    assert "作者声称准确率为 99%。\n" in note.markdown
    assert "未核实" not in note.markdown
    fields = load_yaml_mapping(inner_frontmatter(note.markdown)[0])
    assert (fields["author"], fields["published"], fields["content_type"], fields["verification"]) == (
        "示例作者", "2026-08-10", "观点评论", "not_required"
    )
    assert client.calls == ["analysis", "planner", "render"]


@pytest.mark.asyncio
async def test_vault_excerpts_reach_only_the_render_and_allow_internal_wikilinks(tmp_path: Path) -> None:
    related = [RetrievedNote(relative_path="商业/马化腾访谈.md", title="马化腾访谈", excerpt="SECRET_EXCERPT")]
    client = StageClient(analysis=analysis_reply({"text": "核心结论"}),
                         render=VALID.replace("正文内容。", "参见 [[马化腾访谈]]。"))
    organizer = TranscriptOrganizer(
        client, write_note_policy(tmp_path), vault_context_provider=lambda _query: related, include_vault_excerpts=True,
        note_language="zh"
    )

    note, _, _, _ = await run(organizer, "这是一段足够长的测试字幕，核心结论是相关笔记标题进入成文阶段。")

    prompts = {stage: messages for stage, messages, _ in client.requests}
    assert "SECRET_EXCERPT" not in prompts["analysis"][1]["content"]
    assert "SECRET_EXCERPT" in prompts["render"][1]["content"]
    assert "商业/马化腾访谈.md" in prompts["render"][1]["content"]
    assert "[[马化腾访谈]]" in note.markdown
    assert "http" not in note.markdown.split("---", 2)[2]
    custom = TranscriptOrganizer(object(), write_note_policy(tmp_path), vault_context_provider=lambda _query: [], note_language="zh")
    assert custom.include_vault_excerpts is settings.vault_context_enabled


@pytest.mark.parametrize("provider", ["bailian", "firecrawl"])
@pytest.mark.parametrize("allow_excerpts", [False, True])
async def test_vault_consent_does_not_extend_to_search(
    tmp_path: Path, monkeypatch, provider: str, allow_excerpts: bool
) -> None:
    from app import organizer_research

    private = RetrievedNote("PRIVATE_FOLDER/note.md", "PRIVATE_TITLE", "PRIVATE_EXCERPT")
    queries: list[str] = []

    async def search(_key, query, *, limit):
        queries.append(query)
        return []

    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: "fc-test-000000000000")
    monkeypatch.setattr(organizer_research, "firecrawl_search", search)
    claim = "准确率为 99%"
    client = StageClient(
        analysis=analysis_reply(
            {"text": claim, "claim_type": "external_fact", "verification_required": True},
            queries=[{"query": claim, "reason": "确认数字", "unit_ids": ["u1"], "source_text": claim}],
        ),
        planner=[
            {"action": "search", "query": claim, "unit_ids": ["u1"]},
            {"action": "stop", "stop_reason": "没有来源"},
        ],
        search=("没有来源", [], Usage(search_rounds=1)),
        render=VALID,
        review=review_reply(),
    )
    organizer = TranscriptOrganizer(
        client,
        write_note_policy(tmp_path),
        vault_context_provider=lambda _query: [private],
        include_vault_excerpts=allow_excerpts,
        research_control=ResearchControl(provider=provider),
        note_language="zh",
    )
    await run(organizer, "作者声称这项技术的准确率为 99%，但没有给出可核实来源。")
    assert "planner" in client.calls and "render" in client.calls
    assert queries if provider == "firecrawl" else "search" in client.calls
    assert "PRIVATE_" not in repr(queries)
    for stage, messages, options in client.requests:
        payload = repr((messages, options))
        if stage in {"planner", "search", "analysis"}:
            assert "PRIVATE_" not in payload, stage
        if stage == "render":
            assert private.title in payload and private.relative_path in payload
            assert (private.excerpt in payload) == allow_excerpts


@pytest.mark.asyncio
async def test_vault_context_search_does_not_block_event_loop() -> None:
    entered, release = threading.Event(), threading.Event()

    def slow_search(_query):
        entered.set()
        assert release.wait(3)
        return []

    organizer = TranscriptOrganizer(StageClient(analysis=RuntimeError("context completed")), vault_context_provider=slow_search, note_language="zh")
    task = asyncio.create_task(run(organizer))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        release.set()
        with pytest.raises(RuntimeError, match="context completed"):
            await task
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


# Formats without the thinking switch never ask for it, so a 400 is not resent unchanged.
@pytest.mark.asyncio
@pytest.mark.parametrize(("request_format", "render_flags"), [("", [True, False]), ("anthropic_messages", [False])])
async def test_only_the_final_render_thinks_and_a_rejected_thinking_request_retries_without_it(tmp_path: Path, request_format, render_flags) -> None:
    def render(_messages, *, enable_thinking=False, **_kwargs):
        if enable_thinking:
            return DashScopeError(
                msg("model.request_failed", action=msg("model.action.call", model="DeepSeek"), detail="enable_thinking is not supported"),
                status_code=400, detail="enable_thinking is not supported",
            )
        return VALID.replace("正文内容。", "作者声称准确率为 99%。")

    client = StageClient(
        analysis=analysis_reply(
            {"text": "准确率为 99%", "verification_required": True, "claim_type": "external_fact"},
            queries=[{"query": "准确率 99%", "reason": "核心数字", "unit_ids": ["u1"], "source_text": "准确率为 99%"}],
        ),
        planner={"action": "stop", "stop_reason": "没有可追溯来源"},
        render=render,
    )
    if request_format:
        client.model_configs = {"ingestion": ModelConfig("https://models.example/v1", "custom-secret", request_format, "custom")}

    note, _, _, _ = await run(TranscriptOrganizer(client, write_note_policy(tmp_path), note_language="zh"), "作者声称这项技术的准确率为 99%，但没有给出可核实来源。")

    assert "准确率为 99%" in note.markdown
    thinking = [(stage, kwargs.get("enable_thinking", False)) for stage, _, kwargs in client.requests]
    assert [flag for stage, flag in thinking if stage == "render"] == render_flags
    assert not any(flag for stage, flag in thinking if stage != "render")


@pytest.mark.asyncio
async def test_truncated_render_tokens_reach_the_research_checkpoint(tmp_path: Path) -> None:
    line = "这是一段足够长的测试字幕，用来验证被截断的成品生成也会计入用量，并在失败前写入研究检查点。"
    reply = json.dumps(analysis_reply({"text": line, "claim_type": "opinion"}), ensure_ascii=False)
    client = StageClient(analysis=(reply, [], Usage(input_tokens=11, output_tokens=7)),
                         render=billed_rejection(TRUNCATED, 500, 8000))
    saved: list[tuple[int, int]] = []

    async def checkpoint(_analysis, _evidence, usage):
        saved.append((usage.input_tokens, usage.output_tokens))

    with pytest.raises(DashScopeError, match=r"model\.length_limit"):
        await TranscriptOrganizer(client, write_note_policy(tmp_path), research_control=skip_search(), note_language="zh").organize(
            video_metadata(), TranscriptionResult(line, [TranscriptSegment("s1", 0, 1, line)]), idle_progress,
            checkpoint=checkpoint,
        )
    assert saved[-1] == (511, 8007)


@pytest.mark.asyncio
async def test_restored_invalid_draft_attempts_one_repair(tmp_path: Path) -> None:
    client = StageClient(render=VALID)
    analysis = Analysis("恢复草稿", "Java", "观点型", category_decision=CategoryDecision("Java", "high", "Java 内容"))

    note, usage, _, _ = await run(
        TranscriptOrganizer(client, write_note_policy(tmp_path), note_language="zh"),
        initial_analysis=analysis, initial_markdown="---\ntitle: 恢复草稿\n---\n# 恢复草稿\n",
    )

    assert client.calls == ["render"]
    assert usage.repair_used is True
    assert NoteFormatter.usable_note_title(note.title)
    # The repair continues the writing conversation, so the writer still sees its material.
    (_stage, messages, _kwargs), = client.requests
    assert [message["role"] for message in messages] == ["system", "user", "assistant", "user"]
    assert "联网证据 JSON：" in messages[1]["content"]
    assert "# 恢复草稿" in messages[2]["content"]
    assert messages[3]["content"].startswith("系统检查发现这篇文章有以下问题：\n- ")


def test_evidence_allowlist_keeps_literal_urls_and_normalized_identity() -> None:
    literal = "https://Example.com:443/doc"
    evidence = [
        Evidence("准确率", "核心数字", "官方确认", sources=[SearchSource("官方", literal)],
                 fetched_excerpts=[{"url": "https://EXAMPLE.com/doc", "text": "x" * 100}], status="verified")
    ]
    assert {literal, "https://EXAMPLE.com/doc", "https://example.com/doc"} <= _evidence_url_allowlist(evidence)
    for url in (literal, "https://example.com/doc"):
        errors = TranscriptOrganizer._validate_markdown(
            VALID.replace("正文内容。", f"参见 [官方]({url})。"), video_metadata(canonical_url="https://v.douyin.com/a/"),
            evidence=evidence,
            language="zh",
        )
        assert not any("链接" in item for item in errors)
    mirrored = [SearchSource("官方", literal), SearchSource("官方镜像", "https://example.com/doc")]
    traces = evidence_trace([Evidence("准确率", "核心数字", "官方确认", sources=mirrored, status="verified")])
    assert [trace["site"] for trace in traces] == ["example.com"]
    assert unique_by_url(mirrored, lambda source: source.url) == mirrored[:1]


# Semantic review


@pytest.mark.parametrize(
    ("analysis", "evidence", "required"),
    [
        (Analysis("t", "Java", "观点型"), [], False),
        (claim_analysis(claim_type="opinion"), [], False),
        (claim_analysis(), [Evidence("核实项", "r", "未确认", status="unresolved", critical=True)], False),
        (claim_analysis(), [Evidence("背景", "r", "已确认", status="verified")], False),
        (claim_analysis(), [conflict()], True),
        (claim_analysis(), [Evidence("核实项", "r", "已确认", status="verified", correction="改正", unit_ids=["u1"])], True),
        (
            Analysis("t", "AI/新领域", "知识讲解", category_decision=CategoryDecision("AI/新领域", "high", "新", create_new=True)),
            [], False,
        ),
    ],
)
def test_review_runs_only_for_conflicts_and_key_corrections(analysis, evidence, required) -> None:
    assert TranscriptOrganizer._requires_review(analysis, evidence) is required


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("replies", "error", "tokens"),
    [
        ([('{"status":', [], Usage(input_tokens=10, output_tokens=2)), (json.dumps(review_reply()), [], Usage(input_tokens=12, output_tokens=3))], None, (22, 5)),
        ([("不是 JSON", [], Usage(input_tokens=4, output_tokens=1))], QualityGateError, (8, 2)),
        ([('{"status":"blocked","reasons":7}', [], Usage(input_tokens=4))], QualityGateError, (8, 0)),
        ([('{"status":"blocked","reasons":[{"reason":"冲突"}]}', [], Usage(input_tokens=4))], QualityGateError, (8, 0)),
        ([('{"status":', [], Usage(input_tokens=10, output_tokens=2)), billed_rejection(TRUNCATED, 5, 1)], DashScopeError, (15, 3)),
    ],
)
async def test_semantic_review_retries_unparseable_json_once_and_counts_every_call(replies, error, tokens) -> None:
    client = StageClient(review=replies)
    review_args = (transcript(), Analysis("测试标题", "Java", "知识讲解"), [], VALID, "")

    if error is None:
        review, usage = await TranscriptOrganizer(client, note_language="zh")._quality_review(*review_args)
        assert review.status == "pass"
        assert client.requests[1][1][0]["content"].endswith("上次的回复不是有效的 JSON。请重新复核，只返回一个完整的 JSON 对象，不加解释或代码围栏。")
    else:
        with pytest.raises(error) as exc_info:
            await TranscriptOrganizer(client, note_language="zh")._quality_review(*review_args)
        usage = exc_info.value.usage
    assert client.calls == ["review", "review"]
    assert (usage.input_tokens, usage.output_tokens) == tokens


@pytest.mark.asyncio
async def test_review_sees_each_claim_with_capped_evidence_and_does_not_think() -> None:
    long_text = "摘录正文" * 1600
    evidence = [
        Evidence(
            "准确率", "核心数字", "官方确认", sources=[SearchSource("官方", "https://official.example/doc")],
            fetched_excerpts=[{"url": "https://official.example/doc", "text": text} for text in (long_text, "第二段" * 80, "第三段" * 80)],
            status="verified", critical=True, unit_ids=["u1"],
        )
    ]
    client = StageClient(review=review_reply())

    await TranscriptOrganizer(client, note_language="zh")._quality_review(transcript(), calibration_analysis(), evidence, VALID, "")

    (_stage, messages, kwargs), = client.requests
    user = messages[1]["content"]
    item, = json.loads(user.split("联网证据 JSON：", 1)[1].split("\n", 1)[0])
    assert item["claim"] == "Quantum sensor calibration"
    assert set(item) == {"claim", "query", "status", "summary", "correction", "source_urls", "quotes"}
    assert len(item["quotes"]) == 2 and all(len(row["quote"]) <= 200 for row in item["quotes"])
    assert long_text not in user
    assert "<s1> 这是一段足够长的测试字幕" in user and "begin_ms" not in user
    assert kwargs.get("enable_thinking") is False


@pytest.mark.asyncio
async def test_corrected_review_is_saved_before_finalizing_and_restores_without_model_calls(tmp_path: Path) -> None:
    corrected = VALID.replace("正文内容。", "复核修正版正文。")
    client = StageClient(render=VALID, review=review_reply("corrected", ["已纠正"], corrected))
    drafts: list[str] = []

    async def draft_checkpoint(markdown):
        drafts.append(markdown)

    text = "需要核实的观点。这是一段足够长的测试字幕，用来验证修正版草稿提前落盘。"
    _, _, saved_analysis, saved_evidence = await run(
        TranscriptOrganizer(client, write_note_policy(tmp_path), research_control=skip_search(), note_language="zh"), text,
        initial_analysis=claim_analysis(), initial_evidence=[conflict()], draft_checkpoint=draft_checkpoint,
    )
    assert client.calls == ["render", "review"]
    assert "复核修正版正文" in drafts[-2] and "复核修正版正文" in drafts[-1]

    restored_client = StageClient()
    note, usage, _, _ = await run(
        TranscriptOrganizer(restored_client, write_note_policy(tmp_path), research_control=skip_search(), note_language="zh"), text,
        initial_analysis=saved_analysis, initial_evidence=saved_evidence, initial_markdown=drafts[-2],
        initial_usage=Usage(review_used=True, review_model=settings.review_model, review_status="corrected"),
    )
    assert restored_client.calls == []
    assert "复核修正版正文" in note.markdown
    assert usage.review_status == "corrected"


@pytest.mark.asyncio
async def test_blocked_review_reasons_are_rewritten_for_readers(tmp_path: Path) -> None:
    reasons = [
        "evidence编号[1]对cu-7（校招薪资固定且无议价空间）的核实结果为 conflicted，"
        "且该evidence confidence为medium且critical为true，但证据材料未提供ref_1/ref_7",
        "成品markdown中「总是提及父母」与cu-5的raw text一致，但证据已标记conflicted",
    ]
    client = StageClient(render=VALID, review=review_reply("blocked", reasons))

    note, usage, _, _ = await run(
        TranscriptOrganizer(client, write_note_policy(tmp_path), research_control=skip_search(), note_language="zh"),
        "校招薪资固定且无议价空间。这是一段测试字幕，用来验证质量提示不会泄漏内部编号。",
        initial_analysis=claim_analysis("校招薪资固定且无议价空间", "cu-7", confidence="medium"),
        initial_evidence=[conflict("cu-7", critical=True)],
    )

    joined = "\n".join(note.unresolved)
    assert usage.review_status == "blocked"
    assert "校招薪资固定且无议价空间" in joined and "总是提及父母" in joined
    frontmatter, body = inner_frontmatter(note.markdown)
    assert load_yaml_mapping(frontmatter)["verification"] == "conflicted"
    assert "conflicted" not in body
    for token in ("cu-7", "cu-5", "ref_1", "evidence编号", "confidence", "critical", "raw text", "语义复核"):
        assert token not in joined and token not in note.markdown
    assert any("cu-7" in reason for reason in usage.review_reasons)


@pytest.mark.asyncio
@pytest.mark.parametrize("corrected", ["", "# 没有 frontmatter\n\nGPT-4 于 2023 年发布。"])
async def test_blocked_or_broken_correction_reaches_the_reader_as_blocked(tmp_path: Path, corrected: str) -> None:
    reason = "视频称 GPT-4 于 2022 年发布，但公开资料显示为 2023 年"
    client = StageClient(render=VALID, review=review_reply("corrected" if corrected else "blocked", [reason], corrected))
    evidence = Evidence(
        "核实项", "核心", "官方公告显示 2023 年发布", status="verified", correction="GPT-4 于 2023 年发布",
        critical=True, unit_ids=["u1"], sources=[SearchSource("OpenAI", "https://openai.example/gpt-4")],
    )

    note, usage, _, _ = await run(
        TranscriptOrganizer(client, write_note_policy(tmp_path), research_control=skip_search(), note_language="zh"),
        "GPT-4 于 2022 年发布。这是一段测试字幕，用来验证复核结论能否到达读者。",
        initial_analysis=claim_analysis("GPT-4 于 2022 年发布"), initial_evidence=[evidence],
    )

    assert usage.review_status == "blocked"
    assert "正文内容。" in note.markdown
    assert any(reason in item for item in note.unresolved)


# Restored drafts


@pytest.mark.asyncio
async def test_restored_reviewed_draft_skips_models_and_drops_deleted_workflow_warning(tmp_path: Path) -> None:
    restored = NoteFormatter.finalize_markdown(
        insert_quality_warning(VALID.replace("正文内容。", "修正后的正文内容。"), ["内容复核已恢复"], language="zh"),
        fallback_title="测试文章", fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="原视频", original_video_url="https://www.douyin.com/video/123",
        language="zh",
    )
    verified = Evidence("核实项", "关键事实", "官方确认", sources=[SearchSource("官方", "https://official.example/doc")],
                        status="verified", unit_ids=["u1"])
    client = StageClient()

    note, usage, _, _ = await run(
        TranscriptOrganizer(client, write_note_policy(tmp_path), research_control=skip_search(), note_language="zh"), CLAIM_TEXT,
        initial_analysis=claim_analysis(), initial_evidence=[verified], initial_markdown=restored,
        initial_usage=Usage(review_used=True, review_model=settings.review_model, review_status="pass", review_reasons=["已确认"]),
    )

    assert client.calls == []
    assert "修正后的正文内容。" in note.markdown
    assert "内容复核已恢复" not in note.markdown
    assert note.unresolved == []
    assert (usage.review_status, usage.review_reasons) == ("pass", ["已确认"])


@pytest.mark.asyncio
@pytest.mark.parametrize("review_status", ["blocked", "unavailable"])
async def test_restored_content_warning_is_deduplicated_and_kept_unresolved(tmp_path: Path, review_status: str) -> None:
    warning = "公开来源与视频说法不一致：某项重要事实"
    restored = insert_quality_warning(VALID, [warning], language="zh").replace(
        "## 正文", f"> [!warning] 质量提示\n> 以下内容仍需人工复核：\n> - {warning}\n\n## 正文"
    )

    note, usage, _, _ = await run(
        TranscriptOrganizer(StageClient(), write_note_policy(tmp_path), note_language="zh"),
        initial_analysis=Analysis("测试文章", "Java", "观点型", tags=["人工智能", "工作流", "知识管理"],
                                  category_decision=CategoryDecision("Java", "high", "Java 内容")),
        initial_usage=Usage(review_used=True, review_status=review_status, review_reasons=[
            "公开来源与视频说法不一致：这项   事实", "公开来源与视频说法不一致：这项\n事实",
        ]),
        initial_markdown=restored,
    )

    assert note.markdown.count("> [!warning] 质量提示") == 1
    assert note.unresolved == extract_quality_warnings(note.markdown, language="zh")
    assert set(note.unresolved) == {warning, "公开来源与视频说法不一致：这项 事实"}
    assert usage.review_status == review_status


@pytest.mark.asyncio
async def test_restored_review_usage_without_draft_renders_without_a_new_review(tmp_path: Path) -> None:
    client = StageClient(render=VALID)
    verified = Evidence("核实项", "关键事实", "官方确认", status="verified", unit_ids=["u1"],
                        sources=[SearchSource("官方", "https://official.example/doc")])

    note, usage, _, _ = await run(
        TranscriptOrganizer(client, write_note_policy(tmp_path), research_control=skip_search(), note_language="zh"), CLAIM_TEXT,
        initial_analysis=claim_analysis(), initial_evidence=[verified],
        initial_usage=Usage(review_used=True, review_status="pass"),
    )

    assert client.calls == ["render"]
    assert usage.review_status == "pass"
    assert note.title == "测试文章"


@pytest.mark.asyncio
async def test_reanalysis_drops_old_verified_conclusion_but_keeps_page_cache(tmp_path: Path) -> None:
    url = "https://official.example/reanalysis"
    stale = Analysis(
        "旧结论", "待归类", "知识型",
        content_units=[ContentUnit("u1", "claim", "量子传感器完全不需要校准", verification_required=True, claim_type="external_fact")],
        verification_queries=[{"query": "旧查询", "reason": "旧", "unit_ids": ["u1"], "source_text": "量子传感器完全不需要校准"}],
    )
    fresh = Analysis(
        "量子传感器校准", "待归类", "知识型", tags=["量子传感器", "校准", "实验"],
        content_units=[ContentUnit("u1", "claim", "量子传感器需要真空隔离", importance="core",
                                   verification_required=True, claim_type="external_fact")],
        verification_queries=[{"query": "新查询", "reason": "新", "unit_ids": ["u1"], "source_text": "量子传感器需要真空隔离"}],
    )
    old = Evidence("旧查询", "旧", "旧页面支持旧结论", sources=[SearchSource("旧官方页", url)],
                   fetched_excerpts=[{"url": url, "title": "旧官方页", "text": "旧页面支持旧结论。"}],
                   status="verified", unit_ids=["u1"])
    client = StageClient(
        analysis=asdict(fresh),
        planner=[
            {"action": "read_page", "url": url, "reason": "读取缓存官方页", "unit_ids": ["u1"]},
            {"action": "update_evidence", "evidence": [{
                "query": "新查询", "reason": "新", "summary": "缓存正文支持新结论", "status": "verified",
                "confidence": "high", "unit_ids": ["u1"], "source_urls": [url], "quote": "量子传感器需要真空隔离",
            }]},
            {"action": "stop", "stop_reason": "已重新判断缓存正文"},
        ],
        render=VALID.replace("正文内容。", "量子传感器需要真空隔离。"),
    )
    organizer = TranscriptOrganizer(client, write_note_policy(tmp_path), research_control=ResearchControl(provider="bailian"), note_language="zh")

    class UnexpectedFetcher:
        async def fetch_many(self, *_args, **_kwargs):
            raise AssertionError("已有页面缓存时不应重新抓取")

    organizer.fetcher = UnexpectedFetcher()
    page = {"url": url, "title": "官方校准页", "text": "官方资料指出，量子传感器需要真空隔离。"}
    note, usage, analysis, evidence = await run(
        organizer, "量子传感器需要真空隔离，并且校准时要记录测量误差。",
        initial_analysis=stale, initial_evidence=[old],
        initial_usage=Usage(search_rounds=1, research_state={"provider": "bailian", "status": "paused", "search_count": 1,
                                                             "page_cache": {url: page}}),
    )

    assert client.calls == ["analysis", "planner", "planner", "render"]
    assert analysis.content_units[0].validated_source_text == "量子传感器需要真空隔离"
    assert [(item.query, item.status) for item in evidence] == [("新查询", "verified")]
    assert usage.research_state["page_cache"][normalize_url(url)]["url"] == url
    assert usage.research_state["status"] == "completed"
    assert "旧结论" not in note.markdown


# Categories


@pytest.mark.parametrize(
    ("path", "confidence", "create_new", "expected", "candidate"),
    [
        ("Java", "high", False, "Java", "Java"),
        ("编程/Python", "high", False, "编程/Python", "编程/Python"),
        ("编程/Ｐｙｔｈｏｎ", "high", False, "编程/Python", "编程/Python"),
        ("Java", "medium", False, FALLBACK_CATEGORY_PATH, "Java"),
        ("生活技能", "low", False, FALLBACK_CATEGORY_PATH, "生活技能"),
        ("摄影与影像", "high", True, "摄影与影像", "摄影与影像"),
    ],
)
def test_category_resolution(path, confidence, create_new, expected, candidate) -> None:
    analysis = Analysis("t", path, "知识讲解", category_decision=CategoryDecision(
        path, confidence, "理由", create_new=create_new, description="摄影原理与实践"))
    organizer = TranscriptOrganizer(StageClient(), note_language="zh")

    decision = organizer._resolve_category(analysis, organizer._category_specs())

    assert (decision.path, decision.candidate_path, decision.reviewed_by) == (expected, candidate, "flash")
    if expected == FALLBACK_CATEGORY_PATH:
        assert decision.confidence == "low"


def test_resolving_an_inbox_decision_again_does_not_repeat_the_reason() -> None:
    categories = [CategorySpec("待归类", "", "低置信度"), CategorySpec("科技", "", "科技")]
    analysis = Analysis("t", "科技/AI", "知识讲解", category_decision=CategoryDecision("科技/AI", "low", "模型理由"))
    first = TranscriptOrganizer._resolve_category(analysis, categories)
    analysis.category_decision, analysis.category = first, first.path
    second = TranscriptOrganizer._resolve_category(analysis, categories)
    assert second.reason == first.reason == "还不够确定正式归档目录，已放到待归类。 模型理由"


def make_registry(tmp_path: Path) -> tuple[CategoryRegistry, Database, Path]:
    vault = tmp_path / "vault"
    for path, _, _ in INITIAL_CATEGORIES:
        (vault / path).mkdir(parents=True, exist_ok=True)
    database = Database(tmp_path / "workbench.sqlite3")
    database.initialize()
    registry = CategoryRegistry(database, vault)
    registry.initialize()
    return registry, database, vault


@pytest.mark.asyncio
async def test_new_category_suggestion_waits_for_the_user_even_when_the_folder_exists(tmp_path: Path) -> None:
    registry, database, vault = make_registry(tmp_path)
    (vault / "编程" / "冲突目录").mkdir(parents=True)
    database.reserve_category(CategorySpec("编程", "", "用户确认的现有目录", source="user"), "编程")
    database.set_category_status("编程", "active")
    decision = {"path": "编程/冲突目录", "confidence": "high", "reason": "稳定的新领域", "create_new": True,
                "parent_path": "编程", "description": "稳定的自动化实践领域"}
    client = StageClient(analysis=analysis_reply({"text": "冲突目录应进入待归类", "claim_type": "opinion"},
                                                 category_decision=decision), render=VALID)

    note, _, analysis, _ = await run(
        TranscriptOrganizer(client, write_note_policy(tmp_path), category_registry=registry, note_language="zh"),
        "冲突目录应进入待归类。这是一段足够长的字幕，用来验证目录冲突不会阻塞任务。",
    )

    assert note.category == analysis.category == FALLBACK_CATEGORY_PATH
    assert (analysis.category_decision.candidate_path, analysis.category_decision.create_new) == ("编程/冲突目录", True)
    assert note.unresolved == []


@pytest.mark.asyncio
async def test_final_validation_failure_does_not_create_category_directory(tmp_path: Path, monkeypatch) -> None:
    registry, database, vault = make_registry(tmp_path)
    organizer = TranscriptOrganizer(StageClient(render=VALID), write_note_policy(tmp_path), category_registry=registry, note_language="zh")
    monkeypatch.setattr("app.organizer.insert_quality_warning", lambda *_args, **_kwargs: "最终机械验收必然失败")
    analysis = Analysis(
        "新分类笔记", "软件工程/交付实践", "知识讲解", tags=["软件工程", "交付", "实践"],
        category_decision=CategoryDecision(
            "软件工程/交付实践", "high", "稳定主题", create_new=True, parent_path="软件工程",
            parent_description="软件工程方法", description="软件交付实践",
        ),
    )

    with pytest.raises(QualityGateError, match=r"organize\.final_validation_failed"):
        await run(organizer, initial_analysis=analysis)

    assert not (vault / "软件工程").exists()
    assert database.get_category("软件工程") is None
