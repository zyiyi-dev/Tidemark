"""Long-transcript output budgets: id-only quotes, adaptive caps, length and limit retries."""

import json
from pathlib import Path

import httpx
import pytest

from app.config import expanded_output_tokens, lowered_output_tokens, output_token_budget, settings
from app.dashscope_client import DashScopeClient, DashScopeError
from app.messages import msg
from app.models import Analysis, ContentUnit, TranscriptSegment, TranscriptionResult, Usage
from app.note_quality_warnings import quality_warning_anchor_texts
from app.organizer import AnalysisParseError, TranscriptOrganizer
from app.organizer_research import _query_source_text
from app.runtime_credentials import ModelConfig
from tests.fakes import VALID_NOTE as VALID, StageClient, idle_progress, video_metadata, write_note_policy

# 5 characters/second: 5/30/60 minutes are 1_500/9_000/18_000 characters. The
# default cap is 24_000; custom formats cap at 16_384; the floor is 8_000.
CAPS = {"dashscope_native": 24_000, "anthropic_messages": 16_384, "openai_chat_completions": 16_384,
        "openai_responses": 16_384, "gemini_generate_content": 16_384}
LENGTH = msg("model.length_limit")
ANALYSIS = json.dumps({
    "proposed_title": "长视频笔记", "content_type": "知识型", "tags": ["口播", "步骤", "限制"],
    "content_units": [{"unit_id": "u1", "kind": "claim", "source_segment_ids": ["s1"], "claim_type": "opinion"}],
    "category_decision": {"path": "待归类", "confidence": "low", "reason": "测试", "create_new": False},
    "verification_queries": [],
}, ensure_ascii=False)
REVIEW_PASS = '{"status":"pass","reasons":[],"corrected_markdown":""}'


def estimate(chars: int, stage: str) -> int:
    return {"analysis": chars // 2 + 1_500, "render": chars * 7 // 10 + 2_000, "review": chars + 1_500}[stage]


def speech(chars: int) -> str:
    seed = "中文口播讨论具体步骤数字和限制条件。"
    return (seed * (chars // len(seed) + 1))[:chars]


def transcript(chars: int) -> TranscriptionResult:
    text = speech(chars)
    return TranscriptionResult(text, [TranscriptSegment("s1", 0, chars * 200, text)])


def length_error() -> DashScopeError:
    try:
        DashScopeClient._require_complete({"choices": [{"finish_reason": "length"}]})
    except DashScopeError as exc:
        exc.usage = Usage(input_tokens=10, output_tokens=20)
        return exc


def limit_error(message: str = "Range of max_tokens should be [1, 8192]") -> DashScopeError:
    try:
        DashScopeClient._ensure_success(httpx.Response(400, json={"message": message}), "调用自定义模型失败")
    except DashScopeError as exc:
        return exc


class Provider:
    """A model whose output needs ``ratio`` × the budget estimate and whose real limit is ``limit``.

    A larger max_tokens gets an HTTP 400; a smaller one than the output needs stops on length.
    """

    def __init__(self, chars: int, request_format: str = "", *, limit: int | None = None, ratio: float = 1.0,
                 message: str = "Range of max_tokens should be [1, 8192]", review_chars: int = len(VALID)) -> None:
        self.chars, self.limit, self.ratio, self.message, self.review_chars = chars, limit, ratio, message, review_chars
        self.calls: list[tuple[str, int]] = []
        self.rejected: list[tuple[str, int]] = []
        self.requests: list[tuple[str, list, dict]] = []
        self.model_configs = {"ingestion": ModelConfig("https://models.example/v1", "custom-secret", request_format, "custom")} if request_format else {}

    async def generate(self, messages, **kwargs):
        stage = StageClient.stage_of(messages, kwargs)
        max_tokens = kwargs.get("max_tokens") or 0
        self.requests.append((stage, messages, kwargs))
        if self.limit and max_tokens > self.limit:
            self.rejected.append((stage, max_tokens))
            raise limit_error(self.message)
        self.calls.append((stage, max_tokens))
        if int(estimate(self.review_chars if stage == "review" else self.chars, stage) * self.ratio) > max_tokens:
            raise length_error()
        return {"analysis": ANALYSIS, "render": VALID, "review": REVIEW_PASS}[stage], [], Usage(input_tokens=1, output_tokens=1)


def organizer(client, tmp_path: Path) -> TranscriptOrganizer:
    return TranscriptOrganizer(client, write_note_policy(tmp_path), note_language="zh")


async def organize(client, tmp_path: Path, chars: int = 40, text: TranscriptionResult | None = None):
    return await organizer(client, tmp_path).organize(video_metadata(), text or transcript(chars), idle_progress)


async def review(client, tmp_path: Path, draft: str, chars: int = 18_000):
    analysis = Analysis("标题", "待归类", "知识型", content_units=[ContentUnit("u1", "claim", "原句")])
    return await organizer(client, tmp_path)._quality_review(transcript(chars), analysis, [], draft, "")


# Budgets


@pytest.mark.parametrize(("chars", "analysis", "render", "review_budget"), [
    (1_500, 8_000, 8_000, 8_000), (9_000, 8_000, 8_300, 10_500), (18_000, 10_500, 14_600, 19_500),
])
def test_output_budgets_follow_length_floor_and_caps(chars, analysis, render, review_budget) -> None:
    assert [output_token_budget(chars, stage) for stage in ("analysis", "render", "review")] == [analysis, render, review_budget]
    for request_format, cap in CAPS.items():
        assert output_token_budget(chars, "review", request_format) == min(cap, review_budget)
        assert output_token_budget(chars, "render", request_format) == render
    assert settings.analysis_max_tokens == settings.render_max_tokens == 8_000


@pytest.mark.parametrize(("message", "requested", "expected"), [
    ("Range of max_tokens should be [1, 8192]", 10_500, 8_192),
    ("max_tokens must be at most 4096", 10_500, 4_096),
    ("The maximum is 12000", 14_600, 12_000),
    # A number that is not below the request cannot be the reason: fall back to the floor.
    ("Range of max_tokens should be [1, 32768]", 10_500, 8_000),
    ("max_tokens: 10500 > 8192, which is the maximum allowed for claude-3", 10_500, 8_000),
    ("（HTTP 400）", 10_500, 8_000),
    ("Range of max_tokens should be [1, 8192]", 8_000, None),
])
def test_lowered_output_tokens_parses_only_a_stated_limit(message, requested, expected) -> None:
    assert lowered_output_tokens(requested, message) == expected


@pytest.mark.parametrize("request_format", list(CAPS))
def test_planner_budget_never_rises_above_8000_so_a_400_is_not_retried(request_format) -> None:
    longest = expanded_output_tokens(settings.search_max_tokens, request_format)
    assert (settings.search_max_tokens, longest) == (2_000, 4_000)
    assert lowered_output_tokens(longest, "Range of max_tokens should be [1, 2048]") is None


@pytest.mark.asyncio
async def test_id_only_analysis_fills_subtitle_text_for_downstream(tmp_path: Path) -> None:
    text = "这是一段足够长的测试字幕，核心结论要按编号回填成字幕原文。"
    client = Provider(len(text))
    saved: list[str] = []

    async def checkpoint(analysis, _evidence, _usage):
        saved.append(analysis.content_units[0].text)

    _note, _usage, analysis, _evidence = await organizer(client, tmp_path).organize(
        video_metadata(), TranscriptionResult(text, [TranscriptSegment("s1", 0, 1_000, text)]), idle_progress,
        checkpoint=checkpoint,
    )
    await organizer(client, tmp_path)._quality_review(transcript(40), analysis, [], VALID, "")

    unit = analysis.content_units[0]
    assert unit.text == unit.validated_source_text == _query_source_text(analysis, "", ["u1"]) == saved[0] == text
    assert quality_warning_anchor_texts(analysis.content_units) == [text]
    prompts = {stage: messages for stage, messages, _ in client.requests}
    assert "整段引用时省略 text" in prompts["analysis"][0]["content"]
    assert text in prompts["render"][1]["content"].partition("视频资料：")[0]
    assert text in prompts["review"][1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("request_format", ["", "anthropic_messages"])
@pytest.mark.parametrize("chars", [1_500, 18_000])
async def test_long_speech_gets_budgets_that_fit_it(tmp_path: Path, request_format, chars) -> None:
    fmt = request_format or "dashscope_native"
    draft = speech(chars * 7 // 10)
    client = Provider(chars, request_format, review_chars=len(draft))

    await organize(client, tmp_path, chars)
    await review(client, tmp_path, draft, chars)

    budgets = [min(CAPS[fmt], max(8_000, estimate(size, stage))) for stage, size in
               (("analysis", chars), ("render", chars), ("review", len(draft)))]
    assert client.calls == [("analysis", budgets[0]), ("render", budgets[1]), ("review", budgets[2])]


# Length retries


@pytest.mark.asyncio
async def test_length_retry_doubles_the_budget_and_counts_both_calls(tmp_path: Path) -> None:
    client = StageClient(analysis=[length_error(), (ANALYSIS, [], Usage(input_tokens=4, output_tokens=6))],
                         render=(VALID, [], Usage(input_tokens=1, output_tokens=2)))
    text = "这是一段足够长的测试字幕，第一次分析被长度截断后扩大预算完成。"

    _note, usage, analysis, _evidence = await organize(client, tmp_path, text=TranscriptionResult(text, [TranscriptSegment("s1", 0, 1, text)]))

    assert [kwargs["max_tokens"] for _, _, kwargs in client.requests[:2]] == [8_000, 16_000]
    assert analysis.content_units[0].text == text
    assert (usage.input_tokens, usage.output_tokens) == (15, 28)


@pytest.mark.asyncio
async def test_length_at_the_cap_is_final(tmp_path: Path) -> None:
    chars = 31_429  # render estimate 0.7*chars+2_000 == 24_000, already the default cap
    client = StageClient(analysis=ANALYSIS, render=length_error())

    with pytest.raises(DashScopeError) as exc_info:
        await organize(client, tmp_path, chars)
    assert client.calls.count("render") == 1
    assert client.requests[-1][2]["max_tokens"] == 24_000
    assert (exc_info.value.message, exc_info.value.kind) == (LENGTH, "length")


@pytest.mark.asyncio
@pytest.mark.parametrize(("replies", "calls", "error"), [
    ([DashScopeError(msg("model.service_failed_code", code="server_error"))], 1, "server_error"),
    ([length_error(), "bad-ids", length_error(), "bad-ids"], 4, r"organize\.unaligned"),
])
async def test_analysis_retries_are_bounded(tmp_path: Path, replies, calls, error) -> None:
    bad_ids = ANALYSIS.replace('["s1"]', '["missing"]')
    client = StageClient(analysis=[bad_ids if reply == "bad-ids" else reply for reply in replies])

    with pytest.raises((DashScopeError, AnalysisParseError), match=error):
        await organize(client, tmp_path)
    assert client.calls == ["analysis"] * calls


# Provider output limits (HTTP 400)


@pytest.mark.asyncio
@pytest.mark.parametrize(("message", "budget"), [("Range of max_tokens should be [1, 8192]", 8_192), ("InvalidParameter", 8_000)])
async def test_raised_budget_rejected_by_the_provider_retries_at_its_limit(tmp_path: Path, message, budget) -> None:
    client = Provider(18_000, limit=8_192, ratio=0.5, message=message)

    _note, usage, analysis, _evidence = await organize(client, tmp_path, 18_000)

    assert client.rejected[:2] == [("analysis", 10_500), ("render", 14_600)]
    assert client.calls[:2] == [("analysis", budget), ("render", budget)]
    assert analysis.content_units
    # A 400 bills nothing; each accepted call is counted once.
    assert (usage.input_tokens, usage.output_tokens) == (len(client.calls), len(client.calls))
    # A 400 that names the output limit lowers the budget and keeps thinking on.
    render_thinking = [kwargs.get("enable_thinking") for stage, _, kwargs in client.requests if stage == "render"]
    if "max_tokens" in message:
        assert render_thinking == [True, True]


@pytest.mark.asyncio
async def test_review_retries_a_rejected_raised_budget(tmp_path: Path) -> None:
    draft = speech(12_600)
    client = Provider(18_000, limit=8_192, ratio=0.5, review_chars=len(draft))

    _review, usage = await review(client, tmp_path, draft)

    assert (client.rejected, client.calls) == ([("review", 14_100)], [("review", 8_192)])
    assert (usage.input_tokens, usage.output_tokens) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("request_format", ["", "openai_responses"])
async def test_sixty_minutes_under_an_8192_provider_limit_does_not_fail(tmp_path: Path, request_format) -> None:
    draft = speech(18_000 * 7 // 10)
    client = Provider(18_000, request_format, limit=8_192, ratio=0.5, review_chars=len(draft))

    await organize(client, tmp_path, 18_000)
    await review(client, tmp_path, draft)

    assert {stage for stage, _ in client.rejected} == {"analysis", "render", "review"}
    assert client.calls == [("analysis", 8_192), ("render", 8_192), ("review", 8_192)]


@pytest.mark.asyncio
async def test_output_longer_than_the_provider_limit_reports_length(tmp_path: Path) -> None:
    client = Provider(18_000, limit=8_192)

    with pytest.raises(DashScopeError) as exc_info:
        await organize(client, tmp_path, 18_000)
    assert exc_info.value.message == LENGTH
    assert (client.rejected, client.calls) == ([("analysis", 10_500)], [("analysis", 8_192)])


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "calls"), [(None, [8_000]), (12_000, [8_000, 16_000, 12_000]), (8_192, [8_000, 16_000, 8_192])])
async def test_http_400_is_retried_at_most_once_and_only_above_the_floor(tmp_path: Path, limit, calls) -> None:
    budgets: list[int] = []

    def reply(_messages, **kwargs):
        budgets.append(kwargs["max_tokens"])
        if limit is None:
            return limit_error("Range of max_tokens should be [1, 4096]")
        return limit_error(f"Range of max_tokens should be [1, {limit}]") if kwargs["max_tokens"] > limit else length_error()

    with pytest.raises(DashScopeError) as exc_info:
        await organize(StageClient(analysis=reply), tmp_path)
    assert budgets == calls
    assert (exc_info.value.message == LENGTH) is (limit is not None)
