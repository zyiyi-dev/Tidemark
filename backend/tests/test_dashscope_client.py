import asyncio
import json

import httpx
import pytest

from app.dashscope_client import (
    DashScopeClient,
    DashScopeError,
    aclose_generation_http_client,
    client_from_credentials,
)
from app.config import settings
from app.runtime_credentials import ModelConfig, RuntimeCredentialStore


def test_auth_headers_carry_only_the_bearer_key() -> None:
    assert DashScopeClient("secret-key-value").auth_headers == {
        "Authorization": "Bearer secret-key-value"
    }


def test_client_from_credentials_uses_parent_key_and_model_routes() -> None:
    store = RuntimeCredentialStore()
    store.configure(
        api_key=" sk-test-abcdefghijklmnopqrstuvwxyz ",
        session_token="s" * 64,
        model_configs={"ingestion": {
            "base_url": "https://models.example.invalid/v1",
            "api_key": "ingestion-key-123456",
            "request_format": "openai_chat_completions",
            "model": "custom-ingestion",
        }},
    )

    client = client_from_credentials(store)
    assert client.api_key == "sk-test-abcdefghijklmnopqrstuvwxyz"
    assert client.model_name_for_role("ingestion") == "custom-ingestion"

    calls = []
    client_from_credentials(store, lambda *args, **kwargs: calls.append((args, kwargs)))
    assert calls == [(("sk-test-abcdefghijklmnopqrstuvwxyz",), {"model_configs": store.get_model_configs()})]


def test_search_payload_is_bounded_and_disables_thinking() -> None:
    payload = DashScopeClient._build_generation_payload(
        [{"role": "user", "content": "query"}],
        enable_search=True,
        enable_thinking=False,
        max_tokens=1200,
    )
    parameters = payload["parameters"]
    assert parameters["max_tokens"] == 1200
    assert parameters["enable_thinking"] is False
    assert parameters["search_options"]["forced_search"] is True
    assert parameters["search_options"]["search_strategy"] == "max"


def test_asr_payload_sets_chinese_language_and_keeps_words() -> None:
    payload = DashScopeClient._build_asr_payload("oss://bucket/audio.mp3")
    assert payload["model"] == settings.asr_model
    assert payload["parameters"]["enable_words"] is True
    assert payload["parameters"]["language"] == "zh"
    assert "vocabulary" not in payload["parameters"]
    assert "diarization_enabled" not in payload["parameters"]


def test_transcription_result_preserves_segments_timestamps_and_language() -> None:
    result = DashScopeClient._parse_transcription_result(
        {
            "transcripts": [
                {
                    "text": "第一句。第二句。",
                    "sentences": [
                        {
                            "sentence_id": 7,
                            "begin_time": 120,
                            "end_time": 880,
                            "text": "第一句。",
                            "language": "zh",
                        },
                        {
                            "sentence_id": 8,
                            "begin_time": 900,
                            "end_time": 1660,
                            "text": "第二句。",
                            "language": "zh",
                        },
                    ],
                }
            ]
        }
    )
    assert result.text == "第一句。第二句。"
    assert [segment.segment_id for segment in result.segments] == ["7", "8"]
    assert result.segments[0].begin_ms == 120
    assert result.segments[1].end_ms == 1660
    assert all(segment.language == "zh" for segment in result.segments)


def test_transcription_result_keeps_speakers_uncertain_spans_and_words() -> None:
    result = DashScopeClient._parse_transcription_result(
        {
            "transcripts": [
                {
                    "text": "第一句。嗯 阿里云。",
                    "sentences": [
                        {
                            "sentence_id": 1,
                            "begin_time": 0,
                            "end_time": 800,
                            "text": "第一句。",
                            "language": "zh",
                            "speaker_id": 0,
                            "words": [
                                {
                                    "begin_time": 0,
                                    "end_time": 160,
                                    "text": "第",
                                    "punctuation": "",
                                },
                                {
                                    "begin_time": 160,
                                    "end_time": 320,
                                    "text": "一",
                                    "punctuation": "",
                                },
                                {
                                    "begin_time": 320,
                                    "end_time": 480,
                                    "text": "句",
                                    "punctuation": "。",
                                },
                            ],
                        },
                        {
                            "sentence_id": 2,
                            "begin_time": 800,
                            "end_time": 3200,
                            "text": "嗯 阿里云。",
                            "language": "zh",
                            "speaker_id": 1,
                            "words": [
                                {
                                    "begin_time": 800,
                                    "end_time": 2400,
                                    "text": "嗯",
                                    "punctuation": "",
                                },
                                {
                                    "begin_time": 2400,
                                    "end_time": 2600,
                                    "text": "阿里云",
                                    "confidence": 0.2,
                                    "punctuation": "。",
                                },
                            ],
                        },
                    ],
                }
            ]
        }
    )
    assert [segment.speaker for segment in result.segments] == ["说话人1", "说话人2"]
    assert result.segments[1].uncertain_spans == ["嗯阿里云"]
    assert [word.text for word in result.segments[1].words] == ["嗯", "阿里云"]


def test_single_speaker_label_is_dropped() -> None:
    result = DashScopeClient._parse_transcription_result(
        {
            "transcripts": [
                {
                    "text": "只有一个人。",
                    "sentences": [
                        {
                            "sentence_id": 1,
                            "text": "只有一个人。",
                            "speaker_id": 0,
                        }
                    ],
                }
            ]
        }
    )
    assert result.segments[0].speaker == ""


def test_review_model_can_override_default_generation_model() -> None:
    payload = DashScopeClient._build_generation_payload(
        [{"role": "user", "content": "review"}],
        enable_search=False,
        enable_thinking=False,
        max_tokens=None,
        model=settings.review_model,
    )
    assert payload["model"] == settings.review_model


def test_custom_endpoint_accepts_base_or_complete_endpoint() -> None:
    suffix = "chat/completions"
    assert DashScopeClient._custom_endpoint("https://models.example/v1", suffix) == (
        "https://models.example/v1/chat/completions"
    )
    assert DashScopeClient._custom_endpoint(
        "https://models.example/v1/chat/completions/", suffix
    ) == "https://models.example/v1/chat/completions"


def test_effective_model_name_uses_one_custom_ingestion_model_for_all_roles() -> None:
    client = DashScopeClient(
        "dashscope-key",
        model_configs={
            "ingestion": ModelConfig(
                base_url="https://models.example/v1",
                api_key="custom-ingestion-key",
                request_format="openai_chat_completions",
                model="custom-ingestion-model",
            )
        },
    )
    assert client.model_name_for_role("review") == "custom-ingestion-model"
    assert client.model_name_for_role("ingestion") == "custom-ingestion-model"


@pytest.mark.asyncio
async def test_non_search_generation_retries_transient_transport_errors(monkeypatch) -> None:
    calls = 0

    class Client:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            pass

        async def post(self, *_args, **_kwargs):
            nonlocal calls
            calls += 1
            if calls < 3:
                raise httpx.RemoteProtocolError("Server disconnected")
            return httpx.Response(
                200,
                json={"output": {"choices": [{"message": {"content": "完成"}}]}},
            )

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", Client)
    monkeypatch.setattr("app.dashscope_client.asyncio.sleep", lambda _seconds: _done())
    text, _, _ = await DashScopeClient("key").generate([{"role": "user", "content": "x"}])
    assert text == "完成"
    assert calls == 3


@pytest.mark.asyncio
async def test_search_generation_does_not_retry_to_preserve_search_cap(monkeypatch) -> None:
    calls = 0

    class Client:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            pass

        async def post(self, *_args, **_kwargs):
            nonlocal calls
            calls += 1
            raise httpx.ConnectError("offline")

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", Client)
    with pytest.raises(DashScopeError, match="已尝试 1 次"):
        await DashScopeClient("key").generate(
            [{"role": "user", "content": "x"}], enable_search=True
        )
    assert calls == 1


@pytest.mark.asyncio
async def test_custom_openai_chat_ingestion_replaces_default_dashscope_request(monkeypatch) -> None:
    requests = []

    class Client:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            pass

        async def post(self, url, **kwargs):
            requests.append((url, kwargs))
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "自定义录入结果"}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 4},
                },
            )

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", Client)
    client = DashScopeClient(
        "dashscope-key",
        model_configs={
            "ingestion": ModelConfig(
                base_url="https://models.example/v1",
                api_key="custom-ingestion-key",
                request_format="openai_chat_completions",
                model="my-ingestion-model",
            )
        },
    )

    text, sources, usage = await client.generate(
        [{"role": "user", "content": "整理"}], max_tokens=321
    )

    assert text == "自定义录入结果"
    assert sources == []
    assert usage.input_tokens == 12
    assert requests == [
        (
            "https://models.example/v1/chat/completions",
            {
                "headers": {
                    "Authorization": "Bearer custom-ingestion-key",
                    "Content-Type": "application/json",
                },
                "json": {
                    "model": "my-ingestion-model",
                    "messages": [{"role": "user", "content": "整理"}],
                    "max_tokens": 321,
                },
            },
        )
    ]


@pytest.mark.asyncio
async def test_custom_openai_search_never_fabricates_verified_sources(monkeypatch) -> None:
    class Client:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            pass

        async def post(self, *_args, **_kwargs):
            return httpx.Response(
                200,
                json={"output": {"choices": [{"message": {"content": "没有来源的回答"}}]}},
            )

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", Client)
    client = DashScopeClient(
        "dashscope-key",
        model_configs={
            "ingestion": ModelConfig(
                base_url="https://models.example/v1",
                api_key="custom-ingestion-key",
                request_format="openai_chat_completions",
                model="my-ingestion-model",
            )
        },
    )

    _, sources, usage = await client.generate(
        [{"role": "user", "content": "搜索"}], enable_search=True
    )

    assert sources == []
    assert usage.search_rounds == 0


@pytest.mark.asyncio
async def test_custom_native_review_uses_ingestion_config_and_dashscope_payload(monkeypatch) -> None:
    requests = []

    class Client:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            pass

        async def post(self, url, **kwargs):
            requests.append((url, kwargs))
            return httpx.Response(
                200,
                json={"output": {"choices": [{"message": {"content": "复核完成"}}]}},
            )

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", Client)
    client = DashScopeClient(
        "dashscope-key",
        model_configs={
            "ingestion": ModelConfig(
                base_url="https://gateway.example/api/v1/",
                api_key="custom-ingestion-key",
                request_format="dashscope_native",
                model="my-ingestion-model",
            )
        },
    )

    text, _, _ = await client.generate(
        [{"role": "user", "content": "复核"}], model=settings.review_model
    )

    assert text == "复核完成"
    url, kwargs = requests[0]
    assert url == "https://gateway.example/api/v1/services/aigc/text-generation/generation"
    assert kwargs["headers"]["Authorization"] == "Bearer custom-ingestion-key"
    assert kwargs["json"]["model"] == "my-ingestion-model"
    assert kwargs["json"]["input"]["messages"] == [{"role": "user", "content": "复核"}]


@pytest.mark.asyncio
async def test_custom_provider_error_cannot_echo_api_key(monkeypatch) -> None:
    secret = "provider-secret-123"

    class Client:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            pass

        async def post(self, *_args, **_kwargs):
            return httpx.Response(401, json={"message": f"invalid Authorization: {secret}"})

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", Client)
    client = DashScopeClient(
        "dashscope-key",
        model_configs={
            "ingestion": ModelConfig(
                base_url="https://models.example/v1",
                api_key=secret,
                request_format="openai_chat_completions",
                model="custom-ingestion-model",
            )
        },
    )

    with pytest.raises(DashScopeError) as captured:
        await client.generate(
            [{"role": "user", "content": "复核"}], model=settings.review_model
        )
    assert secret not in str(captured.value)
    assert "<secret>" in str(captured.value)


@pytest.mark.asyncio
async def test_custom_anthropic_messages_contract(monkeypatch) -> None:
    requests = []

    class Client:
        def __init__(self, **kwargs) -> None:
            assert kwargs["trust_env"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            pass

        async def post(self, url, **kwargs):
            requests.append((url, kwargs))
            return httpx.Response(
                200,
                json={
                    "content": [{"type": "text", "text": "Anthropic 结果"}],
                    "usage": {"input_tokens": 11, "output_tokens": 5},
                },
            )

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", Client)
    client = DashScopeClient(
        "dashscope-key",
        model_configs={
            "ingestion": ModelConfig(
                base_url="https://api.anthropic.com/v1",
                api_key="anthropic-secret",
                request_format="anthropic_messages",
                model="claude-example",
            )
        },
    )
    text, sources, usage = await client.generate(
        [
            {"role": "system", "content": "系统说明"},
            {"role": "user", "content": "整理"},
        ],
        max_tokens=432,
        enable_search=False,
    )

    assert text == "Anthropic 结果" and sources == []
    assert usage.input_tokens == 11 and usage.output_tokens == 5
    url, kwargs = requests[0]
    assert url == "https://api.anthropic.com/v1/messages"
    assert kwargs["headers"]["x-api-key"] == "anthropic-secret"
    assert kwargs["headers"]["anthropic-version"] == "2023-06-01"
    assert kwargs["json"] == {
        "model": "claude-example",
        "max_tokens": 432,
        "messages": [{"role": "user", "content": "整理"}],
        "system": "系统说明",
    }


@pytest.mark.asyncio
async def test_custom_openai_responses_contract_accepts_complete_endpoint(monkeypatch) -> None:
    requests = []

    class Client:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            pass

        async def post(self, url, **kwargs):
            requests.append((url, kwargs))
            return httpx.Response(
                200,
                json={
                    "output": [{
                        "type": "message",
                        "content": [{"type": "output_text", "text": "Responses 结果"}],
                    }],
                    "usage": {"input_tokens": 13, "output_tokens": 7},
                },
            )

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", Client)
    client = DashScopeClient(
        "dashscope-key",
        model_configs={
            "ingestion": ModelConfig(
                base_url="https://api.openai.com/v1/responses",
                api_key="openai-secret",
                request_format="openai_responses",
                model="gpt-example",
            )
        },
    )
    messages = [{"role": "user", "content": "复核"}]
    text, sources, usage = await client.generate(
        messages, model=settings.review_model, max_tokens=654, enable_search=False
    )

    assert text == "Responses 结果" and sources == []
    assert usage.input_tokens == 13 and usage.output_tokens == 7
    url, kwargs = requests[0]
    assert url == "https://api.openai.com/v1/responses"
    assert kwargs["headers"]["Authorization"] == "Bearer openai-secret"
    assert kwargs["json"] == {
        "model": "gpt-example",
        "input": messages,
        "store": False,
        "max_output_tokens": 654,
    }


@pytest.mark.asyncio
async def test_custom_gemini_generate_content_contract(monkeypatch) -> None:
    requests = []

    class Client:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            pass

        async def post(self, url, **kwargs):
            requests.append((url, kwargs))
            return httpx.Response(
                200,
                json={
                    "candidates": [{"content": {"parts": [{"text": "Gemini 结果"}]}}],
                    "usageMetadata": {
                        "promptTokenCount": 17,
                        "candidatesTokenCount": 9,
                        "thoughtsTokenCount": 4,
                    },
                },
            )

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", Client)
    client = DashScopeClient(
        "dashscope-key",
        model_configs={
            "ingestion": ModelConfig(
                base_url="https://generativelanguage.googleapis.com/v1beta",
                api_key="gemini-secret",
                request_format="gemini_generate_content",
                model="gemini/example",
            )
        },
    )
    text, sources, usage = await client.generate(
        [
            {"role": "system", "content": "系统说明"},
            {"role": "user", "content": "整理"},
            {"role": "assistant", "content": "草稿"},
        ],
        max_tokens=765,
        enable_search=False,
    )

    assert text == "Gemini 结果" and sources == []
    assert usage.input_tokens == 17 and usage.output_tokens == 13
    url, kwargs = requests[0]
    assert url == (
        "https://generativelanguage.googleapis.com/v1beta/"
        "models/gemini%2Fexample:generateContent"
    )
    assert kwargs["headers"]["x-goog-api-key"] == "gemini-secret"
    assert kwargs["json"] == {
        "contents": [
            {"role": "user", "parts": [{"text": "整理"}]},
            {"role": "model", "parts": [{"text": "草稿"}]},
        ],
        "systemInstruction": {"parts": [{"text": "系统说明"}]},
        "generationConfig": {"maxOutputTokens": 765},
    }


@pytest.mark.asyncio
async def test_upload_temporary_file_reads_audio_and_uploads(monkeypatch, tmp_path) -> None:
    audio = tmp_path / "audio.mp3"
    content = b"fake audio bytes"
    audio.write_bytes(content)
    requests = []
    policy = {
        "upload_dir": "temporary",
        "oss_access_key_id": "fake-access-id",
        "signature": "fake-signature",
        "policy": "fake-policy",
        "x_oss_object_acl": "private",
        "x_oss_forbid_overwrite": "true",
        "upload_host": "https://uploads.example.test",
    }

    def respond(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"data": policy})
        return httpx.Response(200)

    original_client = httpx.AsyncClient
    options = {}

    def make_client(**kwargs):
        options.update(kwargs)
        return original_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", make_client)
    result = await DashScopeClient("fake-key").upload_temporary_file(audio, "fake-asr")

    assert result == "oss://temporary/audio.mp3"
    assert options == {
        "timeout": DashScopeClient.upload_timeout_seconds(len(content)),
        "trust_env": False,
    }
    assert len(requests) == 2
    assert requests[0].method == "GET"
    assert requests[0].url.path.endswith("/uploads")
    assert dict(requests[0].url.params) == {"action": "getPolicy", "model": "fake-asr"}
    assert requests[1].method == "POST"
    assert str(requests[1].url) == policy["upload_host"]
    assert b'filename="audio.mp3"' in requests[1].content
    assert content in requests[1].content
    assert b"temporary/audio.mp3" in requests[1].content


def test_upload_timeout_scales_with_file_size_and_stays_bounded() -> None:
    assert DashScopeClient.upload_timeout_seconds(0) == 90.0
    assert DashScopeClient.upload_timeout_seconds(25 * 1024 * 1024) == 140.0
    assert DashScopeClient.upload_timeout_seconds(500 * 1024 * 1024) == 600.0
    assert DashScopeClient.upload_timeout_seconds(0, base=30) == 90.0


def _fake_generation_http(monkeypatch):
    inits = {"count": 0}

    class Client:
        def __init__(self, **kwargs) -> None:
            inits["count"] += 1
            assert kwargs["trust_env"] is False
            self.is_closed = False

        async def post(self, *_args, **_kwargs):
            return httpx.Response(
                200,
                json={"output": {"choices": [{"message": {"content": "完成"}}]}},
            )

        async def aclose(self) -> None:
            self.is_closed = True

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", Client)
    return inits


@pytest.mark.asyncio
async def test_two_dashscope_clients_share_generation_http_on_one_loop(monkeypatch) -> None:
    inits = _fake_generation_http(monkeypatch)
    first = DashScopeClient("key-a")
    second = DashScopeClient("key-b")
    assert (await first.generate([{"role": "user", "content": "a"}]))[0] == "完成"
    assert (await second.generate([{"role": "user", "content": "b"}]))[0] == "完成"
    assert inits["count"] == 1
    assert (await second.generate([{"role": "user", "content": "c"}]))[0] == "完成"
    assert inits["count"] == 1
    await aclose_generation_http_client()
    assert (await first.generate([{"role": "user", "content": "d"}]))[0] == "完成"
    assert inits["count"] == 2


def test_generation_http_is_recreated_when_event_loop_changes(monkeypatch) -> None:
    inits = _fake_generation_http(monkeypatch)

    async def once() -> str:
        text, _, _ = await DashScopeClient("key").generate(
            [{"role": "user", "content": "x"}]
        )
        return text

    assert asyncio.run(once()) == "完成"
    assert inits["count"] == 1
    assert asyncio.run(once()) == "完成"
    assert inits["count"] == 2


async def _done() -> None:
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("request_format", ["openai_chat_completions", "openai_responses", "anthropic_messages", "gemini_generate_content"])
async def test_search_routes_to_native_provider_without_custom_secret(monkeypatch, request_format):
    calls = []

    async def post(self, url, headers, payload, **kwargs):
        calls.append((url, headers, payload, kwargs))
        return httpx.Response(200, json={"output": {
            "choices": [{"message": {"content": "核实结果"}}],
            "search_info": {"search_results": [{"title": "官方", "url": "https://official.example/doc"}]},
        }})

    monkeypatch.setattr(DashScopeClient, "_post_generation", post)
    client = DashScopeClient("native-secret", model_configs={"ingestion": ModelConfig(
        base_url="https://custom.example/v1", api_key="custom-secret", request_format=request_format, model="custom",
    )})
    _, sources, _ = await client.generate([{"role": "user", "content": "核实"}], enable_search=True)
    assert sources[0].url == "https://official.example/doc"
    url, headers, payload, options = calls[0]
    assert "dashscope.aliyuncs.com" in url
    assert headers["Authorization"] == "Bearer native-secret"
    assert "custom-secret" not in json.dumps(calls)
    assert payload["parameters"]["search_options"]["forced_search"] is True
    assert options["attempts"] == 1


@pytest.mark.parametrize("payload", [
    {"output": {"choices": [{"finish_reason": "length"}]}},
    {"choices": [{"finish_reason": "length"}]},
    {"stop_reason": "max_tokens"},
    {"status": "incomplete"},
    {"candidates": [{"finishReason": "MAX_TOKENS"}]},
])
def test_truncated_model_responses_never_pass_as_complete(payload):
    with pytest.raises(DashScopeError, match="内容不完整"):
        DashScopeClient._require_complete(payload)


_LENGTH_MESSAGE = "模型输出达到长度上限，内容不完整；可在 API 配置中换用输出上限更高的模型，或改用较短视频"


def _custom_client(request_format: str) -> DashScopeClient:
    return DashScopeClient("native-secret", model_configs={"ingestion": ModelConfig(
        base_url="https://custom.example/v1", api_key="custom-secret", request_format=request_format, model="custom",
    )})


async def _generate_with_body(monkeypatch, request_format: str, response: httpx.Response):
    async def post(self, *_args, **_kwargs):
        return response

    monkeypatch.setattr(DashScopeClient, "_post_generation", post)
    return await _custom_client(request_format).generate([{"role": "user", "content": "整理"}], max_tokens=100)


@pytest.mark.asyncio
@pytest.mark.parametrize(("request_format", "body", "message", "tokens"), [
    # Only a real output limit uses the length message.
    ("openai_responses", {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                          "output": [], "usage": {"input_tokens": 900, "output_tokens": 100}},
     _LENGTH_MESSAGE, (900, 100)),
    ("openai_responses", {"status": "incomplete", "incomplete_details": {"reason": "content_filter"},
                          "output": [], "usage": {"input_tokens": 900, "output_tokens": 40}},
     "模型服务按内容安全策略中止了输出（content_filter），内容不完整", (900, 40)),
    ("openai_responses", {"status": "failed", "error": {"code": "server_error", "message": "boom"},
                          "output": [], "usage": {"input_tokens": 30, "output_tokens": 0}},
     "模型服务处理失败（server_error）", (30, 0)),
    ("openai_chat_completions", {"choices": [{"finish_reason": "content_filter", "message": {"content": "半"}}],
                                 "usage": {"prompt_tokens": 70, "completion_tokens": 5}},
     "模型服务按内容安全策略中止了输出（content_filter），内容不完整", (70, 5)),
    ("openai_chat_completions", {"choices": [{"finish_reason": "length", "message": {"content": "半"}}],
                                 "usage": {"prompt_tokens": 70, "completion_tokens": 100}},
     _LENGTH_MESSAGE, (70, 100)),
    ("anthropic_messages", {"stop_reason": "refusal", "content": [],
                            "usage": {"input_tokens": 50, "output_tokens": 2}},
     "模型服务按内容安全策略中止了输出（refusal），内容不完整", (50, 2)),
    ("anthropic_messages", {"stop_reason": "model_context_window_exceeded", "content": [{"type": "text", "text": "半"}],
                            "usage": {"input_tokens": 199000, "output_tokens": 1000}},
     "输入与输出超出模型上下文窗口，内容不完整；请使用较短视频后重试", (199000, 1000)),
    ("anthropic_messages", {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "半"}],
                            "usage": {"input_tokens": 50, "output_tokens": 100}},
     _LENGTH_MESSAGE, (50, 100)),
    ("gemini_generate_content", {"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}],
                                 "usageMetadata": {"promptTokenCount": 60, "candidatesTokenCount": 3}},
     "模型服务按内容安全策略中止了输出（SAFETY），内容不完整", (60, 3)),
    ("gemini_generate_content", {"candidates": [{"finishReason": "RECITATION", "content": {"parts": [{"text": "半"}]}}],
                                 "usageMetadata": {"promptTokenCount": 60, "candidatesTokenCount": 9}},
     "模型服务按内容安全策略中止了输出（RECITATION），内容不完整", (60, 9)),
    ("gemini_generate_content", {"promptFeedback": {"blockReason": "SAFETY"},
                                 "usageMetadata": {"promptTokenCount": 60}},
     "模型服务按内容安全策略拒绝了本次请求（SAFETY）", (60, 0)),
    ("gemini_generate_content", {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "半"}]}}],
                                 "usageMetadata": {"promptTokenCount": 60, "candidatesTokenCount": 90,
                                                   "thoughtsTokenCount": 10}},
     _LENGTH_MESSAGE, (60, 100)),
    ("dashscope_native", {"output": {"choices": [{"finish_reason": "length", "message": {"content": "半"}}]},
                          "usage": {"input_tokens": 80, "output_tokens": 100}},
     _LENGTH_MESSAGE, (80, 100)),
])
async def test_rejected_responses_report_the_real_stop_reason_and_billed_tokens(
    monkeypatch, request_format, body, message, tokens
) -> None:
    with pytest.raises(DashScopeError) as exc_info:
        await _generate_with_body(monkeypatch, request_format, httpx.Response(200, json=body))
    assert str(exc_info.value) == message
    assert exc_info.value.kind == ("length" if message == _LENGTH_MESSAGE else "")
    usage = exc_info.value.usage
    assert (usage.input_tokens, usage.output_tokens) == tokens
    assert usage.search_rounds == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("request_format", [
    "dashscope_native", "openai_chat_completions", "openai_responses", "anthropic_messages", "gemini_generate_content",
])
@pytest.mark.parametrize("response", [
    httpx.Response(200, text="<html>gateway</html>"),
    httpx.Response(200, json=["not", "an", "object"]),
    httpx.Response(200, json={"output": ["not an object"], "choices": "text", "content": 3, "candidates": 3}),
])
async def test_malformed_success_bodies_report_a_fixed_message(monkeypatch, request_format, response) -> None:
    with pytest.raises(DashScopeError) as exc_info:
        await _generate_with_body(monkeypatch, request_format, response)
    assert str(exc_info.value) == "模型响应格式无效"
    assert exc_info.value.usage is None


@pytest.mark.asyncio
async def test_empty_text_still_reports_missing_text_with_billed_tokens(monkeypatch) -> None:
    body = {"candidates": [{"finishReason": "STOP", "content": {"parts": []}}],
            "usageMetadata": {"promptTokenCount": 60, "candidatesTokenCount": 0}}
    with pytest.raises(DashScopeError, match="自定义模型未返回文本") as exc_info:
        await _generate_with_body(monkeypatch, "gemini_generate_content", httpx.Response(200, json=body))
    assert exc_info.value.usage.input_tokens == 60


_TRUNCATED_SEARCH_BODY = {
    "output": {
        "choices": [{"finish_reason": "length", "message": {"content": "两份官方文档都提到校准"}}],
        "search_info": {"search_results": [{"title": "官方", "url": "https://official.example/doc"}]},
    },
    "usage": {"input_tokens": 80, "output_tokens": 1024, "plugins": {"search": {"count": 1}}},
}


async def _native_generate(monkeypatch, body, **kwargs):
    async def post(self, *_args, **_kwargs):
        return httpx.Response(200, json=body)

    monkeypatch.setattr(DashScopeClient, "_post_generation", post)
    return await DashScopeClient("native-secret").generate(
        [{"role": "user", "content": "核实"}], enable_search=True, max_tokens=1024, **kwargs
    )


@pytest.mark.asyncio
async def test_allow_truncated_returns_partial_text_sources_and_usage(monkeypatch) -> None:
    text, sources, usage = await _native_generate(monkeypatch, _TRUNCATED_SEARCH_BODY, allow_truncated=True)
    assert text == "两份官方文档都提到校准"
    assert [source.url for source in sources] == ["https://official.example/doc"]
    assert (usage.input_tokens, usage.output_tokens) == (80, 1024)


@pytest.mark.asyncio
async def test_length_truncation_still_raises_without_allow_truncated(monkeypatch) -> None:
    with pytest.raises(DashScopeError) as exc_info:
        await _native_generate(monkeypatch, _TRUNCATED_SEARCH_BODY)
    assert exc_info.value.kind == "length"
    assert exc_info.value.usage.output_tokens == 1024


@pytest.mark.parametrize("payload", [
    {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
    {"stop_reason": "max_tokens"},
    {"candidates": [{"finishReason": "MAX_TOKENS"}]},
])
def test_allow_truncated_accepts_every_length_stop(payload):
    DashScopeClient._require_complete(payload, allow_truncated=True)


@pytest.mark.parametrize(("payload", "message"), [
    ({"output": {"choices": [{"finish_reason": "content_filter"}]}}, "内容安全策略中止"),
    ({"stop_reason": "model_context_window_exceeded"}, "上下文窗口"),
    ({"status": "failed"}, "模型服务处理失败"),
    ({"status": "incomplete"}, "提前结束"),
    ({"status": "incomplete", "incomplete_details": {"reason": "content_filter"}}, "内容安全策略中止"),
    ({"promptFeedback": {"blockReason": "SAFETY"}}, "内容安全策略拒绝"),
])
def test_allow_truncated_keeps_other_incomplete_stops_as_errors(payload, message):
    with pytest.raises(DashScopeError, match=message) as exc_info:
        DashScopeClient._require_complete(payload, allow_truncated=True)
    assert exc_info.value.kind == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "message"), [
    ({"output": {"choices": [{"finish_reason": "length", "message": {"content": " "}}]},
      "usage": {"input_tokens": 80, "output_tokens": 1024}}, "空文本"),
    ({"output": {"choices": [{"finish_reason": "length", "message": {"content": "半"}}]},
      "promptFeedback": {"blockReason": "SAFETY"}}, "内容安全策略"),
    ({"output": ["not an object"]}, "模型响应格式无效"),
])
async def test_allow_truncated_still_rejects_empty_or_invalid_bodies(monkeypatch, body, message) -> None:
    with pytest.raises(DashScopeError, match=message):
        await _native_generate(monkeypatch, body, allow_truncated=True)


class _RecordingGenerationHttp:
    def __init__(self, body: dict) -> None:
        self.body = body
        self.requests: list[dict] = []

    async def post(self, url, **kwargs):
        self.requests.append({"url": url, **kwargs})
        return httpx.Response(200, json=self.body)


@pytest.mark.asyncio
async def test_thinking_generation_returns_only_the_answer_and_waits_longer(monkeypatch) -> None:
    http = _RecordingGenerationHttp(
        {
            "output": {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "reasoning_content": "PRIVATE_REASONING 先规划结构",
                            "content": "# 成品文章",
                        },
                    }
                ]
            },
            "usage": {"input_tokens": 10, "output_tokens": 30},
        }
    )
    monkeypatch.setattr("app.dashscope_client._generation_http_client", lambda: http)
    client = DashScopeClient("key")

    text, _, _ = await client.generate([{"role": "user", "content": "写"}], enable_thinking=True)
    await client.generate([{"role": "user", "content": "写"}], enable_thinking=False)

    assert text == "# 成品文章"
    thinking, plain = http.requests
    assert thinking["json"]["parameters"]["enable_thinking"] is True
    assert thinking["timeout"] > 180
    assert plain["json"]["parameters"]["enable_thinking"] is False
    assert "timeout" not in plain


@pytest.mark.asyncio
async def test_custom_non_dashscope_format_ignores_thinking(monkeypatch) -> None:
    http = _RecordingGenerationHttp(
        {
            "choices": [{"message": {"content": "自定义结果"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
    )
    monkeypatch.setattr("app.dashscope_client._generation_http_client", lambda: http)
    client = DashScopeClient(
        "key",
        model_configs={
            "ingestion": ModelConfig(
                base_url="https://models.example/v1",
                api_key="custom-key",
                request_format="openai_chat_completions",
                model="m",
            )
        },
    )

    text, _, _ = await client.generate([{"role": "user", "content": "写"}], enable_thinking=True)

    assert text == "自定义结果"
    (request,) = http.requests
    assert "enable_thinking" not in json.dumps(request["json"])
    assert "timeout" not in request


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"message": "max_tokens is too large", "type": "invalid_request_error"}},
        {"type": "error", "error": {"type": "invalid_request_error", "message": "max_tokens is too large"}},
        [{"error": {"code": 400, "message": "max_tokens is too large", "status": "INVALID_ARGUMENT"}}],
    ],
)
def test_nested_provider_error_message_is_kept(body) -> None:
    with pytest.raises(DashScopeError) as captured:
        DashScopeClient._ensure_success(
            httpx.Response(400, json=body), "调用模型失败", secrets=("secret-key",)
        )
    assert str(captured.value) == "调用模型失败：max_tokens is too large"
    assert captured.value.status_code == 400
