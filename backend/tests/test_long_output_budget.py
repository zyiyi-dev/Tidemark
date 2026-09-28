"""Long-transcript output budget: truncation class, id-only quotes, adaptive caps."""

import json
from pathlib import Path

import httpx
import pytest

from app.config import settings
from app.dashscope_client import DashScopeClient, DashScopeError
from app.models import (
    Analysis,
    ContentUnit,
    TranscriptSegment,
    TranscriptionResult,
    Usage,
    VideoMetadata,
)
from app.note_quality_warnings import quality_warning_anchor_texts
from app.organizer import AnalysisParseError, TranscriptOrganizer
from app.organizer_research import _query_source_text
from app.runtime_credentials import ModelConfig
from app.search_tools import classify_exception

# Estimates locked here. 5 characters/second → 5/30/60 minutes are 1_500/9_000/18_000
# characters. Analysis keeps half a token per character after quotes are omitted;
# render keeps 0.7; review repeats the draft. Floor 8_000. Default cap 24_000 is
# 1.5× the 60-minute render estimate (14_600 → 21_900). Custom formats cap at 16_384.
_CAPS = {
    "dashscope_native": 24_000,
    "anthropic_messages": 16_384,
    "openai_chat_completions": 16_384,
    "openai_responses": 16_384,
    "gemini_generate_content": 16_384,
}
_NEW_LENGTH = "模型输出达到长度上限，内容不完整；可在 API 配置中换用输出上限更高的模型，或改用较短视频"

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


def _estimate(chars: int, stage: str) -> int:
    if stage == "analysis":
        return chars // 2 + 1_500
    if stage == "render":
        return chars * 7 // 10 + 2_000
    if stage == "review":
        return chars + 1_500
    raise AssertionError(stage)


def _budget(chars: int, stage: str, request_format: str = "dashscope_native") -> int:
    return min(_CAPS[request_format], max(8_000, _estimate(chars, stage)))


def _speech(chars: int) -> str:
    seed = "中文口播讨论具体步骤数字和限制条件。"
    return (seed * ((chars // len(seed)) + 1))[:chars]


def _transcript(chars: int) -> TranscriptionResult:
    text = _speech(chars)
    return TranscriptionResult(text, [TranscriptSegment("s1", 0, chars * 200, text)])


def _analysis_body() -> str:
    return json.dumps(
        {
            "proposed_title": "长视频笔记",
            "content_type": "知识型",
            "tags": ["口播", "步骤", "限制"],
            "content_units": [{
                "unit_id": "u1",
                "kind": "claim",
                "source_segment_ids": ["s1"],
                "importance": "supporting",
                "attribution": "author",
                "confidence": "medium",
                "verification_required": False,
                "claim_type": "opinion",
            }],
            "category_decision": {
                "path": "待归类",
                "confidence": "low",
                "reason": "测试",
                "create_new": False,
            },
            "verification_queries": [],
        },
        ensure_ascii=False,
    )


def _length_error() -> DashScopeError:
    try:
        DashScopeClient._require_complete({"choices": [{"finish_reason": "length"}]})
    except DashScopeError as exc:
        exc.usage = Usage(input_tokens=10, output_tokens=20)
        return exc
    raise AssertionError("length stop must be rejected")


class _ScaleClient:
    """Returns a valid completion unless the simulated output exceeds max_tokens."""

    def __init__(self, chars: int, request_format: str = "") -> None:
        self.chars = chars
        self.calls: list[tuple[str, int | None]] = []
        self.messages: list[list[dict[str, str]]] = []
        self.model_configs = {}
        if request_format:
            self.model_configs["ingestion"] = ModelConfig(
                base_url="https://models.example/v1",
                api_key="custom-secret",
                request_format=request_format,
                model="custom",
            )

    async def generate(self, messages, **kwargs):
        system = messages[0]["content"]
        max_tokens = kwargs.get("max_tokens")
        self.messages.append(messages)
        if "你是视频字幕整理工作台的分析器" in system:
            stage = "analysis"
            body = _analysis_body()
        elif "你是视频字幕整理工作台的最终编辑器" in system:
            stage = "render"
            body = VALID
        elif "你是知识笔记审校员" in system:
            stage = "review"
            body = '{"status":"pass","reasons":[],"corrected_markdown":"","category_path":"待归类"}'
        else:
            raise AssertionError(system[:80])
        self.calls.append((stage, max_tokens))
        need = _estimate(self.chars if stage != "review" else len(messages[1]["content"]), stage)
        # Review is budgeted on the draft, which is the whole user payload only in this
        # fake when the test passes the draft as the user message. organize() review
        # sends a larger JSON; the dedicated review call below uses len(markdown).
        if stage == "review":
            need = _estimate(self.review_chars, "review")
        if need > (max_tokens or 0):
            raise _length_error()
        return body, [], Usage(input_tokens=1, output_tokens=1)

    review_chars = 0


def _organizer(client, tmp_path: Path) -> TranscriptOrganizer:
    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    return TranscriptOrganizer(client, skill)


def _metadata() -> VideoMetadata:
    return VideoMetadata(
        source_url="https://v.douyin.com/a/",
        canonical_url="https://v.douyin.com/a/",
    )


async def _progress(*_args, **_kwargs):
    return None


def test_length_kind_is_not_auth_even_when_the_message_mentions_quota() -> None:
    exc = DashScopeError("请提高模型输出额度", kind="length")
    assert exc.kind == "length"
    assert classify_exception(exc) == "other"
    assert classify_exception(DashScopeError("账户额度不足")) == "auth"


def test_provider_length_stop_uses_the_new_message_and_kind() -> None:
    exc = _length_error()
    assert str(exc) == _NEW_LENGTH
    assert exc.kind == "length"


@pytest.mark.asyncio
async def test_id_only_analysis_fills_subtitle_text_for_downstream(tmp_path: Path) -> None:
    speech = "这是一段足够长的测试字幕，核心结论要按编号回填成字幕原文。"
    transcript = TranscriptionResult(speech, [TranscriptSegment("s1", 0, 1_000, speech)])
    client = _ScaleClient(len(speech))
    client.review_chars = len(VALID)
    saved: list[str] = []

    async def checkpoint(analysis, _evidence, _usage):
        saved.append(analysis.content_units[0].text)

    _note, _usage, analysis, _evidence = await _organizer(client, tmp_path).organize(
        _metadata(), transcript, _progress, checkpoint=checkpoint,
    )

    assert analysis.content_units[0].text == speech
    assert analysis.content_units[0].validated_source_text == speech
    assert _query_source_text(analysis, "", ["u1"]) == speech
    assert quality_warning_anchor_texts(analysis.content_units) == [speech]
    assert saved[0] == speech
    analysis_prompt = client.messages[0][0]["content"]
    assert "text 可以省略" in analysis_prompt
    assert "优先抄 content_units.text" not in analysis_prompt
    render_user = client.messages[1][1]["content"]
    ledger, _, _staging = render_user.partition("暂存笔记：")
    assert speech in ledger
    review_messages_at = len(client.messages)
    await _organizer(client, tmp_path)._quality_review(
        transcript, analysis, [], VALID, [],
    )
    review_user = client.messages[review_messages_at][1]["content"]
    assert speech in review_user


@pytest.mark.asyncio
async def test_empty_text_and_invalid_segment_ids_still_fail_alignment(tmp_path: Path) -> None:
    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, messages, **_kwargs):
            self.calls += 1
            body = json.loads(_analysis_body())
            body["content_units"][0]["source_segment_ids"] = ["missing"]
            return json.dumps(body, ensure_ascii=False), [], Usage()

    client = Client()
    with pytest.raises(AnalysisParseError, match="对齐"):
        await _organizer(client, tmp_path).organize(
            _metadata(),
            _transcript(40),
            _progress,
        )
    assert client.calls == 2


@pytest.mark.asyncio
async def test_checkpoint_with_full_text_still_loads(tmp_path: Path) -> None:
    speech = "这是一段足够长的测试字幕，旧检查点里已经带有完整原句"
    transcript = TranscriptionResult(speech, [TranscriptSegment("s1", 0, 1_000, speech)])
    restored = Analysis(
        proposed_title="旧笔记",
        category="待归类",
        content_type="知识型",
        tags=["口播", "步骤", "限制"],
        content_units=[ContentUnit(
            "u1", "claim", speech, ["s1"],
            importance="supporting", attribution="author", confidence="medium",
            verification_required=False, claim_type="opinion",
        )],
    )

    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, messages, **_kwargs):
            self.calls += 1
            assert "分析器" not in messages[0]["content"]
            return VALID, [], Usage()

    client = Client()
    _note, _usage, analysis, _evidence = await _organizer(client, tmp_path).organize(
        _metadata(), transcript, _progress, initial_analysis=restored,
    )
    assert client.calls == 1
    assert analysis.content_units[0].text == speech


@pytest.mark.parametrize(
    ("minutes", "chars", "analysis", "render", "review"),
    [
        (5, 1_500, 8_000, 8_000, 8_000),
        (30, 9_000, 8_000, 8_300, 10_500),
        (60, 18_000, 10_500, 14_600, 19_500),
    ],
)
def test_output_budgets_follow_length_floor_and_default_cap(minutes, chars, analysis, render, review) -> None:
    from app.config import output_token_budget

    assert minutes * 60 * 5 == chars
    assert output_token_budget(chars, "analysis") == analysis
    assert output_token_budget(chars, "render") == render
    assert output_token_budget(chars, "review") == review
    assert settings.analysis_max_tokens == settings.render_max_tokens == 8_000


def test_custom_formats_cap_a_long_review_at_16384() -> None:
    from app.config import output_token_budget

    for request_format, cap in _CAPS.items():
        if request_format == "dashscope_native":
            assert output_token_budget(18_000, "review", request_format) == 19_500
        else:
            assert cap == 16_384
            assert output_token_budget(18_000, "review", request_format) == 16_384
        assert output_token_budget(18_000, "render", request_format) == 14_600


@pytest.mark.asyncio
async def test_short_subtitle_requests_the_8000_floor_with_the_native_payload(monkeypatch, tmp_path: Path) -> None:
    client = _ScaleClient(1_500)
    await _organizer(client, tmp_path).organize(_metadata(), _transcript(1_500), _progress)
    assert client.calls == [("analysis", 8_000), ("render", 8_000)]

    recorded = []

    async def post(self, url, headers, payload, **kwargs):
        recorded.append((url, payload))
        return httpx.Response(200, json={
            "output": {"choices": [{"finish_reason": "stop", "message": {"content": "好"}}]},
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })

    monkeypatch.setattr(DashScopeClient, "_post_generation", post)
    messages = [{"role": "system", "content": "系统"}, {"role": "user", "content": "短字幕"}]
    await DashScopeClient("native-secret").generate(messages, enable_thinking=False, max_tokens=8_000)
    url, payload = recorded[0]
    assert url.endswith("/services/aigc/text-generation/generation")
    assert payload == {
        "model": settings.organizer_model,
        "input": {"messages": messages},
        "parameters": {
            "result_format": "message",
            "enable_thinking": False,
            "max_tokens": 8_000,
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("request_format", "expected"), [
    ("openai_chat_completions", {
        "model": "custom",
        "messages": [{"role": "system", "content": "系统"}, {"role": "user", "content": "短字幕"}],
        "max_tokens": 8_000,
    }),
    ("openai_responses", {
        "model": "custom",
        "input": [{"role": "system", "content": "系统"}, {"role": "user", "content": "短字幕"}],
        "store": False,
        "max_output_tokens": 8_000,
    }),
    ("anthropic_messages", {
        "model": "custom",
        "max_tokens": 8_000,
        "messages": [{"role": "user", "content": "短字幕"}],
        "system": "系统",
    }),
    ("gemini_generate_content", {
        "contents": [{"role": "user", "parts": [{"text": "短字幕"}]}],
        "systemInstruction": {"parts": [{"text": "系统"}]},
        "generationConfig": {"maxOutputTokens": 8_000},
    }),
    ("dashscope_native", {
        "model": "custom",
        "input": {"messages": [{"role": "system", "content": "系统"}, {"role": "user", "content": "短字幕"}]},
        "parameters": {"result_format": "message", "enable_thinking": False, "max_tokens": 8_000},
    }),
])
async def test_short_budget_custom_payload_matches_the_8000_request(monkeypatch, request_format, expected) -> None:
    recorded = []

    async def post(self, url, headers, payload, **kwargs):
        recorded.append(payload)
        body = {
            "openai_chat_completions": {"choices": [{"message": {"content": "好"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
            "openai_responses": {"output": [{"type": "message", "content": [{"type": "output_text", "text": "好"}]}], "usage": {"input_tokens": 1, "output_tokens": 1}},
            "anthropic_messages": {"content": [{"type": "text", "text": "好"}], "usage": {"input_tokens": 1, "output_tokens": 1}},
            "gemini_generate_content": {"candidates": [{"content": {"parts": [{"text": "好"}]}}], "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}},
            "dashscope_native": {"output": {"choices": [{"message": {"content": "好"}}]}, "usage": {"input_tokens": 1, "output_tokens": 1}},
        }[request_format]
        return httpx.Response(200, json=body)

    monkeypatch.setattr(DashScopeClient, "_post_generation", post)
    messages = [{"role": "system", "content": "系统"}, {"role": "user", "content": "短字幕"}]
    client = DashScopeClient("native-secret", model_configs={"ingestion": ModelConfig(
        base_url="https://models.example/v1", api_key="custom-secret", request_format=request_format, model="custom",
    )})
    await client.generate(messages, enable_thinking=False, max_tokens=8_000)
    assert recorded[0] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("request_format", [
    "",
    "anthropic_messages",
    "openai_chat_completions",
    "openai_responses",
    "gemini_generate_content",
])
@pytest.mark.parametrize("minutes,chars", [(5, 1_500), (30, 9_000), (60, 18_000)])
async def test_long_speech_does_not_fail_on_length(tmp_path: Path, request_format, minutes, chars) -> None:
    fmt = request_format or "dashscope_native"
    # The note is shorter than the speech (the 0.7 render estimate). Review budgets that draft.
    draft = _speech(max(20, chars * 7 // 10))
    client = _ScaleClient(chars, request_format)
    client.review_chars = len(draft)
    await _organizer(client, tmp_path).organize(_metadata(), _transcript(chars), _progress)
    await _organizer(client, tmp_path)._quality_review(
        _transcript(chars),
        Analysis("标题", "待归类", "知识型", content_units=[ContentUnit("u1", "claim", "原句")]),
        [],
        draft,
        [],
    )
    assert ("analysis", _budget(chars, "analysis", fmt)) in client.calls
    assert ("render", _budget(chars, "render", fmt)) in client.calls
    assert ("review", _budget(len(draft), "review", fmt)) in client.calls
    assert minutes


@pytest.mark.asyncio
async def test_length_retry_succeeds_and_counts_both_calls_once(tmp_path: Path) -> None:
    speech = "这是一段足够长的测试字幕，第一次分析被长度截断后扩大预算完成。"

    class Client:
        def __init__(self) -> None:
            self.calls: list[int | None] = []

        async def generate(self, messages, **kwargs):
            self.calls.append(kwargs.get("max_tokens"))
            if "分析器" in messages[0]["content"] and len(self.calls) == 1:
                raise _length_error()
            if "分析器" in messages[0]["content"]:
                return _analysis_body(), [], Usage(input_tokens=4, output_tokens=6)
            return VALID, [], Usage(input_tokens=1, output_tokens=2)

    client = Client()
    transcript = TranscriptionResult(speech, [TranscriptSegment("s1", 0, 1_000, speech)])
    _note, usage, analysis, _evidence = await _organizer(client, tmp_path).organize(
        _metadata(), transcript, _progress,
    )
    assert client.calls[:2] == [8_000, 16_000]
    assert analysis.content_units[0].text == speech
    assert (usage.input_tokens, usage.output_tokens) == (10 + 4 + 1, 20 + 6 + 2)


@pytest.mark.asyncio
async def test_length_at_the_cap_is_not_retried_and_uses_the_new_message(tmp_path: Path) -> None:
    chars = 31_429  # render estimate 0.7*chars+2_000 == 24_000, already the default cap
    assert chars * 7 // 10 + 2_000 == 24_000

    class Client:
        def __init__(self) -> None:
            self.renders = 0

        async def generate(self, messages, **kwargs):
            if "分析器" in messages[0]["content"]:
                return _analysis_body(), [], Usage()
            self.renders += 1
            assert kwargs.get("max_tokens") == 24_000
            raise _length_error()

    client = Client()
    with pytest.raises(DashScopeError, match="可在 API 配置中换用输出上限更高的模型") as exc_info:
        await _organizer(client, tmp_path).organize(_metadata(), _transcript(chars), _progress)
    assert client.renders == 1
    assert exc_info.value.kind == "length"
    assert str(exc_info.value) == _NEW_LENGTH


@pytest.mark.asyncio
async def test_non_length_failure_is_not_retried(tmp_path: Path) -> None:
    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, *_args, **_kwargs):
            self.calls += 1
            exc = DashScopeError("模型服务处理失败（server_error）")
            exc.usage = Usage(input_tokens=3, output_tokens=1)
            raise exc

    client = Client()
    with pytest.raises(DashScopeError, match="server_error"):
        await _organizer(client, tmp_path).organize(_metadata(), _transcript(40), _progress)
    assert client.calls == 1


@pytest.mark.asyncio
async def test_analysis_length_and_alignment_retries_stop_at_four_calls(tmp_path: Path) -> None:
    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, _messages, **_kwargs):
            self.calls += 1
            if self.calls in {1, 3}:
                raise _length_error()
            body = json.loads(_analysis_body())
            body["content_units"][0]["source_segment_ids"] = ["missing"]
            return json.dumps(body, ensure_ascii=False), [], Usage(input_tokens=1, output_tokens=1)

    client = Client()
    with pytest.raises(AnalysisParseError, match="对齐"):
        await _organizer(client, tmp_path).organize(_metadata(), _transcript(40), _progress)
    assert client.calls == 4


def _limit_error(message: str = "Range of max_tokens should be [1, 8192]") -> DashScopeError:
    """The HTTP 400 a provider returns when max_tokens exceeds its real output limit."""
    response = httpx.Response(400, json={"code": "InvalidParameter", "message": message})
    try:
        DashScopeClient._ensure_success(response, "调用自定义模型失败")
    except DashScopeError as exc:
        return exc
    raise AssertionError("HTTP 400 must be rejected")


class _LimitedClient(_ScaleClient):
    """A provider whose real output limit is ``limit``: larger max_tokens get HTTP 400.

    ``ratio`` scales the real output against the budget estimate; below 1 the model
    writes less than the raised budget assumed.
    """

    def __init__(self, chars: int, request_format: str = "", *, limit: int = 8_192,
                 ratio: float = 1.0, message: str = "Range of max_tokens should be [1, 8192]") -> None:
        super().__init__(chars, request_format)
        self.limit = limit
        self.ratio = ratio
        self.message = message
        self.rejected: list[tuple[str, int]] = []

    async def generate(self, messages, **kwargs):
        system = messages[0]["content"]
        max_tokens = kwargs.get("max_tokens") or 0
        stage = (
            "analysis" if "分析器" in system
            else "render" if "最终编辑器" in system
            else "review"
        )
        if max_tokens > self.limit:
            self.rejected.append((stage, max_tokens))
            raise _limit_error(self.message)
        estimate = self.review_chars if stage == "review" else self.chars
        need = int(_estimate(estimate, stage) * self.ratio)
        self.calls.append((stage, max_tokens))
        self.messages.append(messages)
        if need > max_tokens:
            raise _length_error()
        body = {
            "analysis": _analysis_body(),
            "render": VALID,
            "review": '{"status":"pass","reasons":[],"corrected_markdown":"","category_path":"待归类"}',
        }[stage]
        return body, [], Usage(input_tokens=1, output_tokens=1)



@pytest.mark.asyncio
async def test_raised_budget_rejected_with_a_stated_range_retries_at_that_limit(tmp_path: Path) -> None:
    client = _LimitedClient(18_000, ratio=0.5)
    client.review_chars = len(VALID)
    _note, usage, analysis, _evidence = await _organizer(client, tmp_path).organize(
        _metadata(), _transcript(18_000), _progress,
    )
    assert client.rejected[0] == ("analysis", 10_500)
    assert client.calls[0] == ("analysis", 8_192)
    assert ("render", 14_600) in client.rejected
    assert ("render", 8_192) in client.calls
    assert analysis.content_units
    # HTTP 400 bills nothing; each accepted call is counted once.
    assert (usage.input_tokens, usage.output_tokens) == (len(client.calls), len(client.calls))


@pytest.mark.asyncio
async def test_budget_rejection_while_thinking_lowers_the_budget_and_keeps_thinking(tmp_path: Path) -> None:
    class ThinkingLimitedClient(_LimitedClient):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.render_requests: list[tuple[int, bool]] = []

        async def generate(self, messages, **kwargs):
            if "最终编辑器" in messages[0]["content"]:
                self.render_requests.append((kwargs.get("max_tokens") or 0, bool(kwargs.get("enable_thinking"))))
            return await super().generate(messages, **kwargs)

    client = ThinkingLimitedClient(18_000, ratio=0.5)
    client.review_chars = len(VALID)
    await _organizer(client, tmp_path).organize(_metadata(), _transcript(18_000), _progress)
    assert client.render_requests == [(14_600, True), (8_192, True)]


@pytest.mark.asyncio
async def test_raised_budget_rejected_without_a_readable_limit_falls_back_to_8000(tmp_path: Path) -> None:
    client = _LimitedClient(18_000, ratio=0.5, message="InvalidParameter")
    client.review_chars = len(VALID)
    await _organizer(client, tmp_path).organize(_metadata(), _transcript(18_000), _progress)
    assert client.rejected[:2] == [("analysis", 10_500), ("render", 14_600)]
    assert client.calls[:2] == [("analysis", 8_000), ("render", 8_000)]


@pytest.mark.parametrize(("message", "requested", "expected"), [
    ("Range of max_tokens should be [1, 8192]", 10_500, 8_192),
    ("max_tokens must be at most 4096", 10_500, 4_096),
    ("The maximum is 12000", 14_600, 12_000),
    ("Range of max_tokens should be [1, 8192]", 24_000, 8_192),
    # A number that is not below the request cannot be the reason: fall back.
    ("Range of max_tokens should be [1, 32768]", 10_500, 8_000),
    ("max_tokens: 10500 > 8192, which is the maximum allowed for claude-3", 10_500, 8_000),
    ("（HTTP 400）", 10_500, 8_000),
    ("Range of max_tokens should be [1, 8192]", 8_000, None),
    ("Range of max_tokens should be [1, 4096]", 6_000, None),
])
def test_lowered_output_tokens_parses_only_a_stated_limit(message, requested, expected) -> None:
    from app.config import lowered_output_tokens

    assert lowered_output_tokens(requested, message) == expected


@pytest.mark.asyncio
async def test_http_400_at_or_below_8000_is_not_retried(tmp_path: Path) -> None:
    class Client:
        def __init__(self) -> None:
            self.calls: list[int | None] = []

        async def generate(self, _messages, **kwargs):
            self.calls.append(kwargs.get("max_tokens"))
            raise _limit_error("Range of max_tokens should be [1, 4096]")

    client = Client()
    with pytest.raises(DashScopeError, match=r"\[1, 4096\]"):
        await _organizer(client, tmp_path).organize(_metadata(), _transcript(40), _progress)
    assert client.calls == [8_000]


@pytest.mark.asyncio
async def test_http_400_after_a_length_retry_lowers_once_then_length_is_final(tmp_path: Path) -> None:
    class Client:
        def __init__(self) -> None:
            self.calls: list[int | None] = []

        async def generate(self, _messages, **kwargs):
            max_tokens = kwargs.get("max_tokens")
            self.calls.append(max_tokens)
            if max_tokens > 12_000:
                raise _limit_error("Range of max_tokens should be [1, 12000]")
            raise _length_error()

    client = Client()
    with pytest.raises(DashScopeError) as exc_info:
        await _organizer(client, tmp_path).organize(_metadata(), _transcript(40), _progress)
    assert str(exc_info.value) == _NEW_LENGTH
    # Alignment retry never runs: a length failure ends the analysis.
    assert client.calls == [8_000, 16_000, 12_000]


@pytest.mark.asyncio
async def test_http_400_after_a_length_retry_without_a_higher_limit_reports_length(tmp_path: Path) -> None:
    class Client:
        def __init__(self) -> None:
            self.calls: list[int | None] = []

        async def generate(self, _messages, **kwargs):
            max_tokens = kwargs.get("max_tokens")
            self.calls.append(max_tokens)
            if max_tokens > 8_192:
                raise _limit_error()
            raise _length_error()

    client = Client()
    with pytest.raises(DashScopeError) as exc_info:
        await _organizer(client, tmp_path).organize(_metadata(), _transcript(40), _progress)
    assert exc_info.value.kind == "length"
    assert str(exc_info.value) == _NEW_LENGTH
    assert client.calls == [8_000, 16_000, 8_192]


@pytest.mark.asyncio
async def test_review_retries_a_rejected_raised_budget(tmp_path: Path) -> None:
    draft = _speech(12_600)
    client = _LimitedClient(18_000, ratio=0.5)
    client.review_chars = len(draft)
    review, usage = await _organizer(client, tmp_path)._quality_review(
        _transcript(18_000),
        Analysis("标题", "待归类", "知识型", content_units=[ContentUnit("u1", "claim", "原句")]),
        [],
        draft,
        [],
    )
    assert client.rejected == [("review", 14_100)]
    assert client.calls == [("review", 8_192)]
    assert (usage.input_tokens, usage.output_tokens) == (1, 1)
    assert review is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("request_format", [
    "",
    "anthropic_messages",
    "openai_chat_completions",
    "openai_responses",
    "gemini_generate_content",
])
async def test_sixty_minutes_under_an_8192_provider_limit_does_not_fail_on_400(tmp_path: Path, request_format) -> None:
    chars = 18_000
    draft = _speech(chars * 7 // 10)
    client = _LimitedClient(chars, request_format, ratio=0.5)
    client.review_chars = len(draft)
    await _organizer(client, tmp_path).organize(_metadata(), _transcript(chars), _progress)
    await _organizer(client, tmp_path)._quality_review(
        _transcript(chars),
        Analysis("标题", "待归类", "知识型", content_units=[ContentUnit("u1", "claim", "原句")]),
        [],
        draft,
        [],
    )
    assert {stage for stage, _ in client.rejected} == {"analysis", "render", "review"}
    assert [stage for stage, _ in client.calls] == ["analysis", "render", "review"]
    assert all(budget == 8_192 for _, budget in client.calls)


@pytest.mark.asyncio
async def test_sixty_minutes_whose_output_exceeds_8192_reports_length(tmp_path: Path) -> None:
    client = _LimitedClient(18_000, ratio=1.0)
    with pytest.raises(DashScopeError) as exc_info:
        await _organizer(client, tmp_path).organize(_metadata(), _transcript(18_000), _progress)
    assert str(exc_info.value) == _NEW_LENGTH
    assert client.rejected == [("analysis", 10_500)]
    assert client.calls == [("analysis", 8_192)]


@pytest.mark.parametrize("request_format", list(_CAPS))
def test_planner_budget_never_rises_above_8000_so_a_400_is_not_retried(request_format) -> None:
    from app.config import expanded_output_tokens, lowered_output_tokens

    longest = expanded_output_tokens(settings.search_max_tokens, request_format)
    assert (settings.search_max_tokens, longest) == (2_000, 4_000)
    assert lowered_output_tokens(longest, "Range of max_tokens should be [1, 2048]") is None
