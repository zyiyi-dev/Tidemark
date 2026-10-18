import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from app.config import settings
from app.dashscope_client import DashScopeClient, DashScopeError, aclose_generation_http_client, client_from_credentials
from app.runtime_credentials import ModelConfig, RuntimeCredentialStore
from app.messages import msg
from app.search_tools import FirecrawlError, _probe_error_message, classify_exception

LENGTH_MESSAGE = msg("model.length_limit")
NATIVE_OK = {"output": {"choices": [{"message": {"content": "完成"}}]}}


def custom_client(request_format: str, base_url: str = "https://custom.example/v1", api_key: str = "custom-secret") -> DashScopeClient:
    return DashScopeClient("native-secret", model_configs={"ingestion": ModelConfig(
        base_url=base_url, api_key=api_key, request_format=request_format, model="custom",
    )})


class GenerationHttp:
    """Stands in for the shared generation pool: replies in order, the last repeats."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.requests: list[dict] = []
        self.is_closed = False

    async def post(self, url, **kwargs):
        self.requests.append({"url": url, **kwargs})
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, BaseException):
            raise reply
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    @asynccontextmanager
    async def stream(self, _method, url, **kwargs):
        yield await self.post(url, stream=True, **kwargs)

    async def aclose(self) -> None:
        self.is_closed = True


@pytest.fixture
def generation_http(monkeypatch):
    slept: list[float] = []

    async def record_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("app.dashscope_client.asyncio.sleep", record_sleep)

    def install(*replies) -> tuple[GenerationHttp, list[float]]:
        http = GenerationHttp(*replies)
        monkeypatch.setattr("app.dashscope_client._generation_http_client", lambda: http)
        return http, slept

    return install


def status(code: int, message: str = "Service unavailable", retry_after: str | None = None) -> httpx.Response:
    return httpx.Response(code, json={"message": message}, headers={"Retry-After": retry_after} if retry_after else None)


def user(content: str = "整理") -> list[dict[str, str]]:
    return [{"role": "user", "content": content}]


def sse(*events: dict, status: int = 200) -> httpx.Response:
    """A DashScope event stream: each event repeats its HTTP status as a comment."""
    body = "".join(
        f"id:{index}\n:HTTP_STATUS/{status}\ndata:{json.dumps(event, ensure_ascii=False)}\n\n"
        for index, event in enumerate(events, 1)
    )
    return httpx.Response(200, content=body.encode(), headers={"Content-Type": "text/event-stream"})


# Routing, credentials and payloads


def test_client_from_credentials_uses_parent_key_and_one_custom_model_for_all_roles() -> None:
    store = RuntimeCredentialStore()
    store.configure(
        api_key=" sk-test-abcdefghijklmnopqrstuvwxyz ", session_token="s" * 64,
        model_configs={"ingestion": {"base_url": "https://models.example.invalid/v1", "api_key": "ingestion-key-123456",
                                     "request_format": "openai_chat_completions", "model": "custom-ingestion"}},
    )
    client = client_from_credentials(store)

    assert client.auth_headers == {"Authorization": "Bearer sk-test-abcdefghijklmnopqrstuvwxyz"}
    assert client.model_name_for_role("review") == client.model_name_for_role("ingestion") == "custom-ingestion"
    assert DashScopeClient("k").model_name_for_role("review") == settings.review_model


def test_native_payloads() -> None:
    search = DashScopeClient._build_generation_payload(user(), enable_search=True, enable_thinking=False, max_tokens=1200)
    assert (search["parameters"]["max_tokens"], search["parameters"]["enable_thinking"]) == (1200, False)
    assert search["parameters"]["search_options"]["forced_search"] is True
    review = DashScopeClient._build_generation_payload(user(), enable_search=False, enable_thinking=False,
                                                       max_tokens=None, model=settings.review_model)
    assert review["model"] == settings.review_model
    asr = DashScopeClient._build_asr_payload("oss://bucket/audio.mp3")
    assert (asr["model"], asr["parameters"]["enable_words"], asr["parameters"]["language"]) == (settings.asr_model, True, "zh")
    assert DashScopeClient._custom_endpoint("https://models.example/v1", "chat/completions") == \
        DashScopeClient._custom_endpoint("https://models.example/v1/chat/completions/", "chat/completions") == \
        "https://models.example/v1/chat/completions"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_format", "base_url", "messages", "body", "url", "headers", "payload", "tokens"),
    [
        ("openai_chat_completions", "https://models.example/v1", user(),
         {"choices": [{"message": {"content": "结果"}}], "usage": {"prompt_tokens": 12, "completion_tokens": 4}},
         "https://models.example/v1/chat/completions", {"Authorization": "Bearer custom-secret"},
         {"model": "custom", "messages": user(), "max_tokens": 321}, (12, 4)),
        ("openai_chat_completions", "https://api.openai.com/v1", user(),
         {"choices": [{"message": {"content": "结果"}}], "usage": {"prompt_tokens": 12, "completion_tokens": 4}},
         "https://api.openai.com/v1/chat/completions", {"Authorization": "Bearer custom-secret"},
         {"model": "custom", "messages": user(), "max_completion_tokens": 321}, (12, 4)),
        ("dashscope_native", "https://gateway.example/api/v1/", user(),
         sse({"output": {"choices": [{"message": {"content": "结果"}}]}}),
         "https://gateway.example/api/v1/services/aigc/text-generation/generation", {"Authorization": "Bearer custom-secret"},
         None, (0, 0)),
        ("anthropic_messages", "https://api.anthropic.com/v1", [{"role": "system", "content": "系统说明"}, *user()],
         {"content": [{"type": "text", "text": "结果"}], "usage": {"input_tokens": 11, "output_tokens": 5}},
         "https://api.anthropic.com/v1/messages", {"x-api-key": "custom-secret", "anthropic-version": "2023-06-01"},
         {"model": "custom", "max_tokens": 321, "messages": user(), "system": "系统说明"}, (11, 5)),
        ("openai_responses", "https://api.openai.com/v1/responses", user(),
         {"output": [{"type": "message", "content": [{"type": "output_text", "text": "结果"}]}],
          "usage": {"input_tokens": 13, "output_tokens": 7}},
         "https://api.openai.com/v1/responses", {"Authorization": "Bearer custom-secret"},
         {"model": "custom", "input": user(), "store": False, "max_output_tokens": 321}, (13, 7)),
        ("gemini_generate_content", "https://generativelanguage.googleapis.com/v1beta",
         [{"role": "system", "content": "系统说明"}, *user(), {"role": "assistant", "content": "草稿"}],
         {"candidates": [{"content": {"parts": [{"text": "结果"}]}}],
          "usageMetadata": {"promptTokenCount": 17, "candidatesTokenCount": 9, "thoughtsTokenCount": 4}},
         "https://generativelanguage.googleapis.com/v1beta/models/custom:generateContent", {"x-goog-api-key": "custom-secret"},
         {"contents": [{"role": "user", "parts": [{"text": "整理"}]}, {"role": "model", "parts": [{"text": "草稿"}]}],
          "systemInstruction": {"parts": [{"text": "系统说明"}]}, "generationConfig": {"maxOutputTokens": 321}}, (17, 13)),
    ],
)
async def test_custom_request_formats(generation_http, request_format, base_url, messages, body, url, headers, payload, tokens):
    http, _slept = generation_http(body)

    text, sources, usage = await custom_client(request_format, base_url).generate(messages, max_tokens=321, enable_thinking=True)

    assert (text, sources, (usage.input_tokens, usage.output_tokens)) == ("结果", [], tokens)
    (request,) = http.requests
    assert request["url"] == url
    assert headers.items() <= request["headers"].items()
    if payload is not None:
        assert request["json"] == payload
    else:
        assert request["json"]["model"] == "custom"
    # Only the DashScope format carries the thinking switch and has a stream reader.
    assert ("enable_thinking" in json.dumps(request["json"])) is (request_format == "dashscope_native")
    assert request.get("stream", False) is (request_format == "dashscope_native")


@pytest.mark.asyncio
@pytest.mark.parametrize("request_format", ["openai_chat_completions", "anthropic_messages", "gemini_generate_content"])
async def test_search_always_routes_to_native_provider_without_custom_secret(generation_http, request_format):
    http, _slept = generation_http({"output": {
        "choices": [{"message": {"content": "核实结果"}}],
        "search_info": {"search_results": [{"title": "官方", "url": "https://official.example/doc"}]},
    }})

    _, sources, usage = await custom_client(request_format).generate(user("核实"), enable_search=True)

    assert sources[0].url == "https://official.example/doc"
    assert usage.search_rounds == 1
    (request,) = http.requests
    assert "dashscope.aliyuncs.com" in request["url"]
    assert request["headers"]["Authorization"] == "Bearer native-secret"
    assert "custom-secret" not in json.dumps(request)


@pytest.mark.asyncio
async def test_native_generation_streams_except_search_and_returns_only_the_answer(generation_http) -> None:
    def event(reasoning: str, content: str, reason: str = "null", output_tokens: int = 0) -> dict:
        return {"output": {"choices": [{"finish_reason": reason, "message": {
            "reasoning_content": reasoning, "content": content}}]},
            "usage": {"input_tokens": 20, "output_tokens": output_tokens}}

    http, _slept = generation_http(
        sse(event("PRIVATE_", ""), event("REASONING", ""), event("", "# 成品"), event("", "文章", "stop", 7)),
        NATIVE_OK,
    )
    client = DashScopeClient("key")

    text, _, usage = await client.generate(user(), enable_thinking=True)
    await client.generate(user(), enable_thinking=False)
    await client.generate(user(), enable_search=True)

    thinking, plain, search = http.requests
    assert text == "# 成品文章"
    assert (usage.input_tokens, usage.output_tokens) == (20, 7)
    for streamed in (thinking, plain):
        assert streamed["stream"] is True and streamed["headers"]["X-DashScope-SSE"] == "enable"
        assert streamed["json"]["parameters"]["incremental_output"] is True
    assert (thinking["json"]["parameters"]["enable_thinking"], plain["json"]["parameters"]["enable_thinking"]) == (True, False)
    # Search sources arrive with the reply, so search stays one response.
    assert "stream" not in search and "incremental_output" not in search["json"]["parameters"]


@pytest.mark.asyncio
async def test_thinking_stream_errors_and_length_stops_report_like_single_responses(generation_http) -> None:
    generation_http(sse({"code": "InvalidParameter", "message": "Model not exist."}, status=400))
    with pytest.raises(DashScopeError) as missing:
        await DashScopeClient("key").generate(user(), enable_thinking=True)
    assert missing.value.kind == "model_unavailable"

    generation_http(sse({"output": {"choices": [{"finish_reason": "length", "message": {"content": "半篇"}}]},
                         "usage": {"input_tokens": 9, "output_tokens": 8}}))
    with pytest.raises(DashScopeError) as truncated:
        await DashScopeClient("key").generate(user(), enable_thinking=True)
    assert truncated.value.kind == "length"
    assert (truncated.value.usage.input_tokens, truncated.value.usage.output_tokens) == (9, 8)

    # A gateway that ignores the SSE header still answers with one body.
    generation_http(NATIVE_OK)
    assert (await custom_client("dashscope_native").generate(user(), enable_thinking=True))[0] == "完成"


# Retries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("replies", "calls", "slept", "error"),
    [
        ([status(429, "Request throttled", "1"), status(503), NATIVE_OK], 3, [1.0, 1.0], None),
        ([status(429, "Request throttled", "120"), NATIVE_OK], 2, [0.5], None),
        ([status(429, "Request throttled", "8"), status(429), NATIVE_OK], 2, [8.0], 429),
        ([status(400, "Invalid parameter")], 1, [], 400),
        ([httpx.ConnectTimeout("x"), httpx.ConnectError("x"), NATIVE_OK], 3, [0.5, 1.0], None),
    ],
)
async def test_generation_retries_connect_errors_and_429_5xx_within_eight_seconds(generation_http, replies, calls, slept, error):
    http, waited = generation_http(*replies)

    if error is None:
        assert (await DashScopeClient("key").generate(user()))[0] == "完成"
    else:
        with pytest.raises(DashScopeError) as exc_info:
            await DashScopeClient("key").generate(user())
        assert (exc_info.value.status_code, exc_info.value.retryable) == (error, error == 429)
    assert len(http.requests) == calls
    assert waited == slept


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("Server disconnected")])
async def test_generation_does_not_resend_a_request_that_reached_the_server(generation_http, failure) -> None:
    # The model may already be generating and billing; the user decides whether to retry.
    http, slept = generation_http(failure, NATIVE_OK)
    with pytest.raises(DashScopeError) as exc_info:
        await DashScopeClient("key").generate(user())
    assert exc_info.value.message == msg("model.network", model=msg("model.label.deepseek"), error=type(failure).__name__)
    assert (len(http.requests), slept) == (1, [])


@pytest.mark.asyncio
async def test_search_generation_does_not_retry_transport_errors_but_retries_429(generation_http) -> None:
    http, _slept = generation_http(httpx.ConnectError("offline"))
    with pytest.raises(DashScopeError, match=r"model\.network_retries .*\"attempts\": 1,"):
        await DashScopeClient("key").generate(user(), enable_search=True)
    assert len(http.requests) == 1

    http, _slept = generation_http(status(429, "Request throttled"), NATIVE_OK)
    assert (await DashScopeClient("key").generate(user(), enable_search=True))[0] == "完成"
    assert len(http.requests) == 2


@pytest.mark.parametrize(("code", "kind"), [(429, "temp"), (503, "temp"), (400, "other"), (401, "auth")])
def test_provider_statuses_classify_for_research(code, kind) -> None:
    with pytest.raises(DashScopeError) as exc_info:
        DashScopeClient._ensure_success(status(code, "Invalid API-key" if code == 401 else "x"), msg("model.action.call", model=msg("model.label.deepseek")))
    assert classify_exception(exc_info.value) == kind
    assert classify_exception(FirecrawlError(msg("firecrawl.unavailable"), status_code=code, kind="temp")) == "temp"
    length = DashScopeError(msg("model.length_limit"), kind="length", detail="额度 quota")
    assert classify_exception(length) == "other"


def test_shared_generation_pool_is_reused_on_one_loop_and_rebuilt_on_another(monkeypatch) -> None:
    created: list[GenerationHttp] = []

    def make_pool(**kwargs):
        assert kwargs["trust_env"] is False
        created.append(GenerationHttp(NATIVE_OK))
        return created[-1]

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", make_pool)

    async def twice() -> None:
        await DashScopeClient("a").generate(user())
        await DashScopeClient("b").generate(user())

    asyncio.run(twice())
    assert len(created) == 1
    asyncio.run(twice())
    assert len(created) == 2
    asyncio.run(aclose_generation_http_client())
    assert created[-1].is_closed


# Rejected and incomplete responses


@pytest.mark.asyncio
@pytest.mark.parametrize(("request_format", "body", "message", "tokens"), [
    ("openai_responses", {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                          "output": [], "usage": {"input_tokens": 900, "output_tokens": 100}}, LENGTH_MESSAGE, (900, 100)),
    ("openai_responses", {"status": "failed", "error": {"code": "server_error", "message": "boom"},
                          "output": [], "usage": {"input_tokens": 30, "output_tokens": 0}}, msg("model.service_failed_code", code="server_error"), (30, 0)),
    ("openai_chat_completions", {"choices": [{"finish_reason": "content_filter", "message": {"content": "半"}}],
                                 "usage": {"prompt_tokens": 70, "completion_tokens": 5}},
     msg("model.output_filtered", reason="content_filter"), (70, 5)),
    ("anthropic_messages", {"stop_reason": "model_context_window_exceeded", "content": [{"type": "text", "text": "半"}],
                            "usage": {"input_tokens": 199000, "output_tokens": 1000}},
     msg("model.context_limit"), (199000, 1000)),
    ("anthropic_messages", {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "半"}],
                            "usage": {"input_tokens": 50, "output_tokens": 100}}, LENGTH_MESSAGE, (50, 100)),
    ("gemini_generate_content", {"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": {"promptTokenCount": 60}},
     msg("model.request_blocked", reason="SAFETY"), (60, 0)),
    ("gemini_generate_content", {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "半"}]}}],
                                 "usageMetadata": {"promptTokenCount": 60, "candidatesTokenCount": 90, "thoughtsTokenCount": 10}},
     LENGTH_MESSAGE, (60, 100)),
    ("dashscope_native", {"output": {"choices": [{"finish_reason": "length", "message": {"content": "半"}}]},
                          "usage": {"input_tokens": 80, "output_tokens": 100}}, LENGTH_MESSAGE, (80, 100)),
])
async def test_rejected_responses_report_the_real_stop_reason_and_billed_tokens(generation_http, request_format, body, message, tokens):
    generation_http(body)

    with pytest.raises(DashScopeError) as exc_info:
        await custom_client(request_format).generate(user(), max_tokens=100)

    assert exc_info.value.message == message
    assert exc_info.value.kind == ("length" if message == LENGTH_MESSAGE else "")
    assert (exc_info.value.usage.input_tokens, exc_info.value.usage.output_tokens) == tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("request_format", ["dashscope_native", "openai_responses", "anthropic_messages", "gemini_generate_content"])
@pytest.mark.parametrize("response", [
    httpx.Response(200, text="<html>gateway</html>"),
    httpx.Response(200, json=["not", "an", "object"]),
    httpx.Response(200, json={"output": ["not an object"], "choices": "text", "content": 3, "candidates": 3}),
])
async def test_malformed_success_bodies_report_a_fixed_message(generation_http, request_format, response) -> None:
    generation_http(response)
    with pytest.raises(DashScopeError) as exc_info:
        await custom_client(request_format).generate(user())
    assert exc_info.value.message == msg("model.invalid_response")
    assert exc_info.value.usage is None


@pytest.mark.asyncio
async def test_empty_text_still_reports_missing_text_with_billed_tokens(generation_http) -> None:
    generation_http({"candidates": [{"finishReason": "STOP", "content": {"parts": []}}],
                     "usageMetadata": {"promptTokenCount": 60, "candidatesTokenCount": 0}})
    with pytest.raises(DashScopeError, match=r"^model\.(no_text|empty_text)$") as exc_info:
        await custom_client("gemini_generate_content").generate(user())
    assert exc_info.value.usage.input_tokens == 60


@pytest.mark.asyncio
async def test_allow_truncated_returns_partial_search_summary(generation_http) -> None:
    body = {"output": {"choices": [{"finish_reason": "length", "message": {"content": "两份官方文档都提到校准"}}],
                       "search_info": {"search_results": [{"title": "官方", "url": "https://official.example/doc"}]}},
            "usage": {"input_tokens": 80, "output_tokens": 1024, "plugins": {"search": {"count": 1}}}}
    generation_http(body)
    client = DashScopeClient("native-secret")

    text, sources, usage = await client.generate(user("核实"), enable_search=True, allow_truncated=True)
    assert (text, [source.url for source in sources]) == ("两份官方文档都提到校准", ["https://official.example/doc"])
    assert (usage.input_tokens, usage.output_tokens) == (80, 1024)
    with pytest.raises(DashScopeError) as exc_info:
        await client.generate(user("核实"), enable_search=True)
    assert exc_info.value.kind == "length"


@pytest.mark.parametrize(("payload", "message"), [
    ({"output": {"choices": [{"finish_reason": "length"}]}}, None),
    ({"stop_reason": "max_tokens"}, None),
    ({"candidates": [{"finishReason": "MAX_TOKENS"}]}, None),
    ({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}, None),
    ({"output": {"choices": [{"finish_reason": "content_filter"}]}}, r"model\.output_filtered"),
    ({"stop_reason": "model_context_window_exceeded"}, r"model\.context_limit"),
    ({"status": "failed"}, r"model\.service_failed"),
    ({"status": "incomplete"}, r"model\.output_incomplete"),
])
def test_only_length_stops_may_pass_as_truncated(payload, message):
    if message is None:
        with pytest.raises(DashScopeError, match=r"model\.length_limit"):
            DashScopeClient._require_complete(payload)
        DashScopeClient._require_complete(payload, allow_truncated=True)
    else:
        with pytest.raises(DashScopeError, match=message) as exc_info:
            DashScopeClient._require_complete(payload, allow_truncated=True)
        assert exc_info.value.kind == ""


@pytest.mark.parametrize("body", [
    {"error": {"message": "max_tokens is too large", "type": "invalid_request_error"}},
    {"type": "error", "error": {"type": "invalid_request_error", "message": "max_tokens is too large"}},
    [{"error": {"code": 400, "message": "max_tokens is too large", "status": "INVALID_ARGUMENT"}}],
])
def test_nested_provider_error_message_is_kept(body) -> None:
    with pytest.raises(DashScopeError) as captured:
        DashScopeClient._ensure_success(httpx.Response(400, json=body), msg("model.action.call", model=msg("model.label.custom")), secrets=("secret-key",))
    assert captured.value.message == msg(
        "model.request_failed", action=msg("model.action.call", model=msg("model.label.custom")), detail="max_tokens is too large"
    )
    assert captured.value.status_code == 400


@pytest.mark.asyncio
async def test_custom_provider_error_cannot_echo_api_key(generation_http) -> None:
    secret = "provider-secret-123"
    generation_http(status(401, f"invalid Authorization: {secret}"))

    with pytest.raises(DashScopeError) as captured:
        await custom_client("openai_chat_completions", api_key=secret).generate(user())
    assert secret not in str(captured.value)
    assert "<secret>" in str(captured.value)


MODEL_NOT_EXIST = httpx.Response(400, json={"code": "InvalidParameter", "message": "Model not exist."})


@pytest.mark.asyncio
@pytest.mark.parametrize(("enable_search", "code"), [
    (True, "model.search_model_unavailable"),
    (False, "model.organizer_model_unavailable"),
])
async def test_retired_builtin_model_names_the_model_and_the_way_out(generation_http, enable_search, code):
    http, _slept = generation_http(MODEL_NOT_EXIST)

    with pytest.raises(DashScopeError) as captured:
        await DashScopeClient("key").generate(user(), enable_search=enable_search)

    assert captured.value.message == msg(code, model=settings.organizer_model)
    assert captured.value.kind == "model_unavailable"
    # Without a 400 status the organizer does not retry with thinking off.
    assert captured.value.status_code is None
    assert len(http.requests) == 1
    assert _probe_error_message(captured.value) == captured.value.message


@pytest.mark.asyncio
async def test_custom_model_not_exist_keeps_the_provider_message(generation_http) -> None:
    generation_http(MODEL_NOT_EXIST)

    with pytest.raises(DashScopeError) as captured:
        await custom_client("dashscope_native").generate(user())
    assert captured.value.message == msg(
        "model.request_failed", action=msg("model.action.call", model=msg("model.label.custom")), detail="Model not exist."
    )
    assert captured.value.kind == ""


# Transcription


def test_transcription_result_keeps_segments_speakers_uncertain_spans_and_words() -> None:
    words = [{"begin_time": 800, "end_time": 2400, "text": "嗯"},
             {"begin_time": 2400, "end_time": 2600, "text": "阿里云", "confidence": 0.2}]
    result = DashScopeClient._parse_transcription_result({"transcripts": [{"text": "第一句。嗯 阿里云。", "sentences": [
        {"sentence_id": 7, "begin_time": 120, "end_time": 800, "text": "第一句。", "language": "zh", "speaker_id": 0},
        {"sentence_id": 8, "begin_time": 800, "end_time": 3200, "text": "嗯 阿里云。", "language": "zh", "speaker_id": 1, "words": words},
    ]}]})

    assert result.text == "第一句。嗯 阿里云。"
    assert [(s.segment_id, s.begin_ms, s.end_ms, s.language) for s in result.segments] == [("7", 120, 800, "zh"), ("8", 800, 3200, "zh")]
    assert [segment.speaker for segment in result.segments] == ["说话人1", "说话人2"]
    assert result.segments[1].uncertain_spans == ["嗯阿里云"]
    assert [word.text for word in result.segments[1].words] == ["嗯", "阿里云"]
    single = DashScopeClient._parse_transcription_result(
        {"transcripts": [{"text": "只有一个人。", "sentences": [{"sentence_id": 1, "text": "只有一个人。", "speaker_id": 0}]}]}
    )
    assert single.segments[0].speaker == ""


@pytest.mark.asyncio
async def test_upload_temporary_file_reads_audio_and_uploads(monkeypatch, tmp_path) -> None:
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"fake audio bytes")
    requests = []
    policy = {"upload_dir": "temporary", "oss_access_key_id": "id", "signature": "sig", "policy": "p",
              "x_oss_object_acl": "private", "x_oss_forbid_overwrite": "true", "upload_host": "https://uploads.example.test"}

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"data": policy}) if request.method == "GET" else httpx.Response(200)

    original_client = httpx.AsyncClient
    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient",
                        lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs))

    assert await DashScopeClient("fake-key").upload_temporary_file(audio, "fake-asr") == "oss://temporary/audio.mp3"
    policy_request, upload = requests
    assert dict(policy_request.url.params) == {"action": "getPolicy", "model": "fake-asr"}
    assert str(upload.url) == policy["upload_host"]
    assert b"fake audio bytes" in upload.content and b"temporary/audio.mp3" in upload.content
    assert DashScopeClient.upload_timeout_seconds(0) == 90.0
    assert DashScopeClient.upload_timeout_seconds(25 * 1024 * 1024) == 140.0
    assert DashScopeClient.upload_timeout_seconds(500 * 1024 * 1024) == 600.0


def asr_task(task_status: str | None, **extra) -> httpx.Response:
    output = {**extra, **({"task_status": task_status} if task_status else {})}
    return httpx.Response(200, json={"output": output})


ASR_SUBMITTED = httpx.Response(200, json={"output": {"task_id": "task-9"}})
ASR_DONE = asr_task("SUCCEEDED", result={"transcription_url": "https://example.invalid/transcript.json"})


def fake_asr(monkeypatch, submits: list, polls: list) -> dict[str, int]:
    calls = {"post": 0, "poll": 0}

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            calls["post"] += 1
            return submits.pop(0)

        async def get(self, url, **_kwargs):
            if str(url).endswith("/tasks/task-9"):
                calls["poll"] += 1
                return polls.pop(0)
            return httpx.Response(200, json={"transcripts": [{"text": "你好", "sentences": [{"text": "你好"}]}]})

    async def upload(*_args, **_kwargs):
        return "oss://bucket/audio.mp3"

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("app.dashscope_client.asyncio.sleep", no_sleep)
    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", lambda **_kwargs: Client())
    monkeypatch.setattr(DashScopeClient, "upload_temporary_file", upload)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("submits", "polls", "calls"),
    [
        ([status(429, "Request throttled", "1"), ASR_SUBMITTED], [status(503), ASR_DONE], {"post": 2, "poll": 2}),
        ([status(503), ASR_SUBMITTED], [ASR_DONE], {"post": 2, "poll": 1}),
        ([ASR_SUBMITTED], [status(502), ASR_DONE], {"post": 1, "poll": 2}),
        ([status(502, "Bad gateway"), ASR_SUBMITTED], [ASR_DONE], None),
    ],
)
async def test_asr_submit_retries_only_unaccepted_statuses_and_polling_retries_5xx(monkeypatch, submits, polls, calls) -> None:
    if calls is None:
        recorded = fake_asr(monkeypatch, submits, polls)
        with pytest.raises(DashScopeError, match=r"model\.action\.submit_transcription"):
            await DashScopeClient("test-key").transcribe(Path("audio.mp3"))
        assert recorded == {"post": 1, "poll": 0}
        return
    recorded = fake_asr(monkeypatch, submits, polls)

    result, _usage = await DashScopeClient("test-key").transcribe(Path("audio.mp3"))

    assert result.text == "你好"
    assert recorded == calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("polls", "error", "keeps_task"),
    [
        ([asr_task(None), asr_task("UNKNOWN"), asr_task("SUCCEEDED")], None, True),
        ([asr_task(None), httpx.Response(200, json={"output": []}), asr_task("NOPE")], r"model\.transcription_status_invalid", True),
        ([asr_task("FAILED", message="音频无法识别")], "音频无法识别", False),
    ],
)
async def test_asr_polling_tolerates_two_bad_statuses_and_clears_the_task_only_on_failure(monkeypatch, polls, error, keeps_task) -> None:
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("app.dashscope_client.asyncio.sleep", no_sleep)
    details = {"asr_task_id": "task"}

    async def progress(_elapsed: int, _status: str, task_id: str) -> None:
        if task_id:
            details["asr_task_id"] = task_id
        else:
            details.pop("asr_task_id", None)

    class Poller:
        async def get(self, *_args, **_kwargs):
            return polls.pop(0)

    if error is None:
        result = await DashScopeClient("test-key")._poll_task(Poller(), "task", progress=progress)
        assert result["output"]["task_status"] == "SUCCEEDED"
    else:
        with pytest.raises(DashScopeError, match=error):
            await DashScopeClient("test-key")._poll_task(Poller(), "task", progress=progress)
    assert ("asr_task_id" in details) is keeps_task


@pytest.mark.parametrize(
    ("language", "sent"),
    [("zh-Hans", "zh"), ("en", "en"), ("ja_JP", "ja"), ("", None), ("sv", None)],
)
def test_asr_hint_is_the_spoken_language_the_model_lists(language: str, sent: str | None) -> None:
    parameters = DashScopeClient._build_asr_payload("oss://bucket/audio.mp3", language)["parameters"]
    # A language the model does not list is left out, so the service detects it.
    assert parameters.get("language") == sent


@pytest.mark.asyncio
async def test_look_sends_images_to_the_vision_model_unstreamed(generation_http) -> None:
    reply = {
        "output": {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": [{"text": "{\"readings\": []}"}]}}]},
        "usage": {"input_tokens": 1200, "output_tokens": 40},
    }
    http, _slept = generation_http(httpx.Response(200, json=reply))
    messages = [{"role": "user", "content": [{"text": "镜头 1"}, {"image": "data:image/jpeg;base64,AAAA"}]}]

    text, usage = await DashScopeClient("sk-test-abcdefghijklmnopqrstuvwxyz").look(messages, max_tokens=900)

    assert text == "{\"readings\": []}"
    assert (usage.input_tokens, usage.output_tokens) == (1200, 40)
    (request,) = http.requests
    assert request["url"].endswith("/services/aigc/multimodal-generation/generation")
    assert request["json"]["model"] == settings.vision_model
    assert request["json"]["input"]["messages"] == messages
    assert request["json"]["parameters"]["enable_thinking"] is False
    assert request["json"]["parameters"]["max_tokens"] == 900
    assert "X-DashScope-SSE" not in request["headers"]


@pytest.mark.asyncio
async def test_a_retired_vision_model_says_how_to_go_on(generation_http) -> None:
    generation_http(httpx.Response(400, json={"code": "InvalidParameter", "message": "Model not exist."}))

    with pytest.raises(DashScopeError, match=r"model\.vision_model_unavailable") as caught:
        await DashScopeClient("sk-test-abcdefghijklmnopqrstuvwxyz").look([], max_tokens=10)
    assert caught.value.kind == "model_unavailable"
