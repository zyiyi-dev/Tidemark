"""Regressions for retry, attempt accounting and provider error reasons."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app import organizer_research
from app.dashscope_client import DashScopeClient, DashScopeError, aclose_generation_http_client
from app.models import SearchSource, Usage
from app.organizer_protocols import JsonObjectError
from app.organizer_research import ResearchControl, ResearchPaused, _parse_tool_decision, research_evidence
from app.search_tools import FirecrawlError, classify_exception
from tests.fakes import (
    FakeRuntimeCredentials,
    FakeWriter,
    fake_downloader,
    fake_organizer,
    fake_transcriber,
    make_pipeline_job,
    seed_transcript,
)
from tests.test_ingestion_contracts import (
    _configured_runtime_store,
    _make_draft_manager,
    _seed_draft_checkpoint,
)
from tests.test_organizer_research import _READ_QUOTE, _ScriptedPlanner, _calibration_analysis, _progress


def _native_ok(text: str = "完成") -> httpx.Response:
    return httpx.Response(
        200,
        json={"output": {"choices": [{"message": {"content": text}}]}},
    )


class _ScriptedHttp:
    def __init__(self, responses: list[httpx.Response]) -> None:
        self.responses = responses
        self.calls = 0
        self.is_closed = False

    async def post(self, *_args, **_kwargs) -> httpx.Response:
        self.calls += 1
        if not self.responses:
            raise AssertionError("没有更多响应")
        return self.responses.pop(0)

    async def aclose(self) -> None:
        self.is_closed = True


@pytest.fixture
async def generation_http(monkeypatch):
    await aclose_generation_http_client()
    holder: dict[str, _ScriptedHttp] = {}

    def make_client(**_kwargs):
        client = holder["client"]
        return client

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", make_client)
    slept: list[float] = []

    async def record_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("app.dashscope_client.asyncio.sleep", record_sleep)

    def install(responses: list[httpx.Response]) -> tuple[_ScriptedHttp, list[float]]:
        client = _ScriptedHttp(responses)
        holder["client"] = client
        return client, slept

    yield install
    await aclose_generation_http_client()


def _status(code: int, message: str, retry_after: str | None = None) -> httpx.Response:
    headers = {"Retry-After": retry_after} if retry_after is not None else None
    return httpx.Response(code, json={"message": message}, headers=headers)


async def _generate(messages: list[dict[str, str]] | None = None, **kwargs):
    client = DashScopeClient("test-key")
    return await client.generate(messages or [{"role": "user", "content": "查询"}], **kwargs)


@pytest.mark.asyncio
async def test_generation_retries_429_and_5xx_with_bounded_backoff(generation_http) -> None:
    client, slept = generation_http([
        _status(429, "Request throttled", "1"),
        _status(503, "Service unavailable"),
        _native_ok(),
    ])

    text, _, _ = await _generate()

    assert text == "完成"
    assert client.calls == 3
    assert slept == [1.0, 1.0]


@pytest.mark.asyncio
async def test_retry_after_outside_eight_seconds_uses_backoff(generation_http) -> None:
    client, slept = generation_http([
        _status(429, "Request throttled", "120"),
        _native_ok(),
    ])

    text, _, _ = await _generate()

    assert text == "完成"
    assert client.calls == 2
    assert slept == [0.5]


@pytest.mark.asyncio
async def test_retry_budget_stops_before_a_third_status_retry(generation_http) -> None:
    client, slept = generation_http([
        _status(429, "Request throttled", "8"),
        _status(429, "Request throttled"),
        _native_ok(),
    ])

    with pytest.raises(DashScopeError) as exc_info:
        await _generate()

    assert client.calls == 2
    assert slept == [8.0]
    assert exc_info.value.status_code == 429
    assert exc_info.value.retryable is True


@pytest.mark.asyncio
async def test_other_http_statuses_are_not_retried(generation_http) -> None:
    client, slept = generation_http([_status(400, "Invalid parameter")])

    with pytest.raises(DashScopeError) as exc_info:
        await _generate()

    assert client.calls == 1
    assert slept == []
    assert exc_info.value.status_code == 400
    assert exc_info.value.retryable is False
    assert "Invalid parameter" in str(exc_info.value)


@pytest.mark.asyncio
async def test_search_generation_still_retries_429(generation_http) -> None:
    client, slept = generation_http([
        _status(429, "Request throttled"),
        _native_ok("检索摘要"),
    ])

    text, _, _ = await _generate(enable_search=True)

    assert text == "检索摘要"
    assert client.calls == 2
    assert slept == [0.5]


def test_bailian_429_and_503_are_temporary_and_other_statuses_stay() -> None:
    cases = [
        (429, "Request throttled", "temp"),
        (503, "Service unavailable", "temp"),
        (400, "Invalid parameter", "other"),
        (401, "Invalid API-key", "auth"),
    ]
    for status, message, kind in cases:
        with pytest.raises(DashScopeError) as exc_info:
            DashScopeClient._ensure_success(
                httpx.Response(status, json={"message": message}),
                "调用DeepSeek失败",
            )
        assert classify_exception(exc_info.value) == kind


def test_firecrawl_http_429_and_503_stay_temporary() -> None:
    assert classify_exception(FirecrawlError("Firecrawl 暂时不可用", status_code=429, kind="temp")) == "temp"
    assert classify_exception(FirecrawlError("Firecrawl 暂时不可用", status_code=503, kind="temp")) == "temp"


class _PollClient:
    def __init__(self, responses: list[httpx.Response]) -> None:
        self.responses = responses
        self.calls = 0

    async def get(self, *_args, **_kwargs) -> httpx.Response:
        self.calls += 1
        return self.responses.pop(0)


def _task_body(status: str | None, **extra) -> dict:
    output = dict(extra)
    if status is not None:
        output["task_status"] = status
    return {"output": output}


@pytest.mark.asyncio
async def test_asr_missing_status_keeps_polling_and_the_task_id(monkeypatch) -> None:
    slept: list[float] = []

    async def record_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("app.dashscope_client.asyncio.sleep", record_sleep)
    details = {"asr_task_id": "keep-me"}
    progress_calls: list[tuple[str, str]] = []

    async def progress(_elapsed: int, status: str, task_id: str) -> None:
        progress_calls.append((status, task_id))
        if task_id:
            details["asr_task_id"] = task_id
        else:
            details.pop("asr_task_id", None)

    poller = _PollClient([
        httpx.Response(200, json={"output": {}}),
        httpx.Response(200, json=_task_body("UNKNOWN")),
        httpx.Response(200, json=_task_body("SUCCEEDED")),
    ])

    result = await DashScopeClient("test-key")._poll_task(poller, "keep-me", progress=progress)

    assert result["output"]["task_status"] == "SUCCEEDED"
    assert details["asr_task_id"] == "keep-me"
    assert progress_calls == []
    assert poller.calls == 3


@pytest.mark.asyncio
async def test_asr_invalid_status_stops_after_three_and_keeps_the_task_id(monkeypatch) -> None:
    async def record_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app.dashscope_client.asyncio.sleep", record_sleep)
    details = {"asr_task_id": "keep-me"}

    async def progress(_elapsed: int, _status: str, task_id: str) -> None:
        if task_id:
            details["asr_task_id"] = task_id
        else:
            details.pop("asr_task_id", None)

    poller = _PollClient([
        httpx.Response(200, json={"output": {}}),
        httpx.Response(200, json={"output": []}),
        httpx.Response(200, json=_task_body("NOPE")),
    ])

    with pytest.raises(DashScopeError, match="转写任务状态响应无效"):
        await DashScopeClient("test-key")._poll_task(poller, "keep-me", progress=progress)

    assert details["asr_task_id"] == "keep-me"
    assert poller.calls == 3


@pytest.mark.asyncio
async def test_asr_failed_status_still_clears_the_task_id(monkeypatch) -> None:
    async def record_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app.dashscope_client.asyncio.sleep", record_sleep)
    details = {"asr_task_id": "gone"}

    async def progress(_elapsed: int, _status: str, task_id: str) -> None:
        if task_id:
            details["asr_task_id"] = task_id
        else:
            details.pop("asr_task_id", None)

    poller = _PollClient([
        httpx.Response(200, json=_task_body("FAILED", message="音频无法识别")),
    ])

    with pytest.raises(DashScopeError, match="音频无法识别"):
        await DashScopeClient("test-key")._poll_task(poller, "gone", progress=progress)

    assert "asr_task_id" not in details


@pytest.mark.asyncio
async def test_asr_submit_and_poll_retry_429(monkeypatch) -> None:
    slept: list[float] = []

    async def record_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("app.dashscope_client.asyncio.sleep", record_sleep)
    posts: list[int] = []
    polls: list[int] = []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            posts.append(1)
            if len(posts) == 1:
                return _status(429, "Request throttled", "1")
            return httpx.Response(200, json={"output": {"task_id": "task-9"}})

        async def get(self, url, **_kwargs):
            if str(url).endswith("/tasks/task-9"):
                polls.append(1)
                if len(polls) == 1:
                    return _status(503, "Service unavailable")
                return httpx.Response(200, json=_task_body(
                    "SUCCEEDED", result={"transcription_url": "https://example.invalid/transcript.json"}
                ))
            return httpx.Response(200, json={
                "transcripts": [{"text": "你好", "sentences": [{"text": "你好", "begin_time": 0, "end_time": 1}]}],
            })

    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", lambda **_kwargs: Client())

    async def upload(*_args, **_kwargs):
        return "oss://bucket/audio.mp3"

    monkeypatch.setattr(DashScopeClient, "upload_temporary_file", upload)
    result, usage = await DashScopeClient("test-key").transcribe(Path("audio.mp3"))

    assert result.text == "你好"
    assert usage.asr_seconds == 0
    assert posts == [1, 1]
    assert polls == [1, 1]
    assert 1.0 in slept


def _asr_client(monkeypatch, submit: list[httpx.Response], polls: list[httpx.Response]) -> dict[str, int]:
    calls = {"post": 0, "poll": 0}

    async def record_sleep(_seconds: float) -> None:
        return None

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            calls["post"] += 1
            return submit.pop(0)

        async def get(self, url, **_kwargs):
            if str(url).endswith("/tasks/task-9"):
                calls["poll"] += 1
                return polls.pop(0)
            return httpx.Response(200, json={
                "transcripts": [{"text": "你好", "sentences": [{"text": "你好", "begin_time": 0, "end_time": 1}]}],
            })

    async def upload(*_args, **_kwargs):
        return "oss://bucket/audio.mp3"

    monkeypatch.setattr("app.dashscope_client.asyncio.sleep", record_sleep)
    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", lambda **_kwargs: Client())
    monkeypatch.setattr(DashScopeClient, "upload_temporary_file", upload)
    return calls


def _asr_submitted() -> httpx.Response:
    return httpx.Response(200, json={"output": {"task_id": "task-9"}})


def _asr_succeeded() -> httpx.Response:
    return httpx.Response(200, json=_task_body(
        "SUCCEEDED", result={"transcription_url": "https://example.invalid/transcript.json"}
    ))


@pytest.mark.asyncio
async def test_asr_submit_502_is_not_retried(monkeypatch) -> None:
    calls = _asr_client(
        monkeypatch,
        [_status(502, "Bad gateway"), _asr_submitted()],
        [_asr_succeeded()],
    )

    with pytest.raises(DashScopeError, match="提交语音转写任务失败"):
        await DashScopeClient("test-key").transcribe(Path("audio.mp3"))

    assert calls == {"post": 1, "poll": 0}


@pytest.mark.asyncio
async def test_asr_submit_503_is_retried(monkeypatch) -> None:
    calls = _asr_client(
        monkeypatch,
        [_status(503, "Service unavailable"), _asr_submitted()],
        [_asr_succeeded()],
    )

    result, _usage = await DashScopeClient("test-key").transcribe(Path("audio.mp3"))

    assert result.text == "你好"
    assert calls == {"post": 2, "poll": 1}


@pytest.mark.asyncio
async def test_asr_poll_502_is_still_retried(monkeypatch) -> None:
    calls = _asr_client(
        monkeypatch,
        [_asr_submitted()],
        [_status(502, "Bad gateway"), _asr_succeeded()],
    )

    result, _usage = await DashScopeClient("test-key").transcribe(Path("audio.mp3"))

    assert result.text == "你好"
    assert calls == {"post": 1, "poll": 2}


def _four_actions() -> dict:
    return {"actions": [
        {"action": "search", "query": "校准条件甲", "unit_ids": ["u1"]},
        {"action": "search", "query": "校准条件乙", "unit_ids": ["u1"]},
        {"action": "search", "query": "校准条件丙", "unit_ids": ["u1"]},
        {"action": "stop", "stop_reason": "第四条不该被静默丢掉"},
    ]}


def test_three_actions_still_parse_and_four_are_rejected() -> None:
    three = {"actions": _four_actions()["actions"][:3]}
    parsed = _parse_tool_decision(json.dumps(three))
    assert [item["action"] for item in parsed] == ["search", "search", "search"]
    with pytest.raises(JsonObjectError, match="最多 3"):
        _parse_tool_decision(json.dumps(_four_actions()))


@pytest.mark.asyncio
async def test_four_planner_actions_are_replanned_instead_of_truncated() -> None:
    searches: list[str] = []

    class Client:
        def __init__(self) -> None:
            self.prompts: list[str] = []

        async def generate(self, messages, **kwargs):
            if kwargs.get("enable_search"):
                searches.append("search")
                return "摘要", [], Usage()
            self.prompts.append(messages[1]["content"])
            if len(self.prompts) == 1:
                return json.dumps(_four_actions()), [], Usage()
            return json.dumps({"action": "stop", "stop_reason": "重排后结束"}), [], Usage()

    client = Client()
    usage = Usage()
    outcome = await research_evidence(
        _calibration_analysis(), client, object(), _progress, usage,
        control=ResearchControl(provider="bailian"),
    )

    assert searches == []
    assert "最多 3" in client.prompts[1]
    assert usage.research_state["status"] == "completed"
    assert outcome.search_attempts == 0
    assert "重排后结束" in str(usage.research_state.get("stop_reason") or "")


@pytest.mark.asyncio
async def test_repeated_overlong_plan_uses_the_existing_correction_limit() -> None:
    class Client:
        async def generate(self, messages, **kwargs):
            if kwargs.get("enable_search"):
                raise AssertionError("超长规划不应执行动作")
            return json.dumps(_four_actions()), [], Usage()

    with pytest.raises(ResearchPaused, match="检索动作非法且纠正后仍无效"):
        await research_evidence(
            _calibration_analysis(), Client(), object(), _progress, Usage(),
            control=ResearchControl(provider="bailian"),
        )


class _CountingSearch:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.searches = 0
        self.prompts: list[str] = []

    async def generate(self, messages, **kwargs):
        if kwargs.get("enable_search"):
            self.searches += 1
            if self.searches <= self.failures:
                raise ValueError("查询无效")
            return "摘要", [], Usage()
        self.prompts.append(messages[1]["content"])
        if len(self.prompts) <= self.failures + 1:
            return json.dumps({
                "action": "search", "query": f"查询{len(self.prompts)}", "unit_ids": ["u1"],
            }), [], Usage()
        return json.dumps({"action": "stop", "stop_reason": "结束"}), [], Usage()


@pytest.mark.asyncio
async def test_failed_search_counts_once_and_resume_does_not_double_it() -> None:
    client = _CountingSearch(failures=1)
    usage = Usage(search_rounds=5, research_state={"status": "paused", "search_count": 5, "read_count": 4})

    outcome = await research_evidence(
        _calibration_analysis(), client, object(), _progress, usage,
        initial_search_attempts=5,
        control=ResearchControl(provider="bailian"),
    )

    assert client.searches == 2
    assert outcome.search_attempts == 7
    assert usage.research_state["search_count"] == 7
    assert usage.research_state["read_count"] == 4


@pytest.mark.asyncio
async def test_cached_search_is_not_counted_twice() -> None:
    class Client:
        def __init__(self) -> None:
            self.searches = 0
            self.plans = 0

        async def generate(self, _messages, **kwargs):
            if kwargs.get("enable_search"):
                self.searches += 1
                return "摘要", [], Usage()
            self.plans += 1
            if self.plans <= 2:
                return json.dumps({
                    "action": "search", "query": "同一个查询", "unit_ids": ["u1"],
                }), [], Usage()
            return json.dumps({"action": "stop", "stop_reason": "结束"}), [], Usage()

    client = Client()
    usage = Usage()
    await research_evidence(
        _calibration_analysis(), client, object(), _progress, usage,
        control=ResearchControl(provider="bailian"),
    )

    assert client.searches == 1
    assert usage.research_state["search_count"] == 1


@pytest.mark.asyncio
async def test_failed_page_read_and_expanded_read_count_attempts() -> None:
    failed_url = "https://official.example/fail"
    url = "https://official.example/long"
    quote = _READ_QUOTE

    class Fetcher:
        def __init__(self) -> None:
            self.batches: list[list[str]] = []
            self.expands = 0

        async def fetch_many(self, sources, _limit):
            urls = [source.url for source in sources]
            self.batches.append(urls)
            if urls == [failed_url]:
                raise httpx.TimeoutException("timed out")
            return [{
                "url": url,
                "title": "长页",
                "text": "前言导航页脚。" * 80,
                "truncated": "1",
            }]

        async def fetch_page(self, _target, *, max_chars=None):
            self.expands += 1
            if self.expands == 1:
                raise httpx.TimeoutException("timed out")
            return {"url": url, "title": "长页", "text": quote, "truncated": ""}

    fetcher = Fetcher()
    planner = _ScriptedPlanner(
        [
            {"action": "read_page", "url": failed_url, "unit_ids": ["u1"]},
            {"action": "read_page", "url": url, "unit_ids": ["u1"]},
            {"action": "update_evidence", "evidence": [{
                "query": "校准条件", "unit_ids": ["u1"], "source_urls": [url],
                "status": "verified", "quote": quote,
            }]},
            {"action": "update_evidence", "evidence": [{
                "query": "校准条件", "unit_ids": ["u1"], "source_urls": [url],
                "status": "verified", "quote": quote,
            }]},
        ],
        [],
    )
    usage = Usage(research_state={
        "status": "paused",
        "read_count": 4,
        "allowed_urls": [failed_url, url],
    })

    await research_evidence(
        _calibration_analysis(), planner, fetcher, _progress, usage,
        control=ResearchControl(provider="bailian"),
    )

    assert fetcher.batches == [[failed_url], [url]]
    assert fetcher.expands == 2
    # 4 restored + failed read + successful read + two expanded reads.
    assert usage.research_state["read_count"] == 8


def _raise_status(status_code: int) -> DashScopeError:
    try:
        DashScopeClient._ensure_success(
            httpx.Response(status_code, json={"message": "Request throttled" if status_code == 429 else "Service unavailable"}),
            "调用DeepSeek失败",
        )
    except DashScopeError as exc:
        return exc
    raise AssertionError("应当失败")


@pytest.mark.asyncio
async def test_search_429_is_temporary_until_the_third_failure() -> None:
    class Client:
        def __init__(self) -> None:
            self.searches = 0

        async def generate(self, messages, **kwargs):
            if kwargs.get("enable_search"):
                self.searches += 1
                raise _raise_status(429)
            if self.searches < 3:
                return json.dumps({
                    "action": "search", "query": f"限流{self.searches + 1}", "unit_ids": ["u1"],
                }), [], Usage()
            return json.dumps({"action": "stop", "stop_reason": "结束"}), [], Usage()

    with pytest.raises(ResearchPaused, match="连续三次临时失败"):
        await research_evidence(
            _calibration_analysis(), Client(), object(), _progress, Usage(),
            control=ResearchControl(provider="bailian"),
        )


@pytest.mark.asyncio
async def test_search_400_still_pauses_immediately() -> None:
    class Client:
        async def generate(self, _messages, **kwargs):
            if kwargs.get("enable_search"):
                raise _raise_status(400)
            return json.dumps({
                "action": "search", "query": "无效查询", "unit_ids": ["u1"],
            }), [], Usage()

    with pytest.raises(ResearchPaused, match="检索服务失败，未切换其他服务"):
        await research_evidence(
            _calibration_analysis(), Client(), object(), _progress, Usage(),
            control=ResearchControl(provider="bailian"),
        )


@pytest.mark.asyncio
async def test_transient_reread_does_not_spend_the_two_attempt_quota() -> None:
    url = "https://official.example/long"
    expands: list[int] = []

    class Fetcher:
        async def fetch_many(self, sources, _limit):
            return [{
                "url": sources[0].url,
                "title": "长页",
                "text": "前言导航页脚。" * 80,
                "truncated": "1",
            }]

        async def fetch_page(self, _url, *, max_chars=None):
            expands.append(1)
            if len(expands) <= 2:
                raise httpx.TimeoutException("timed out")
            return {"url": url, "title": "长页", "text": "前言。" + _READ_QUOTE}

    update = {"action": "update_evidence", "evidence": [{
        "query": "校准条件", "unit_ids": ["u1"], "source_urls": [url],
        "status": "verified", "quote": _READ_QUOTE,
    }]}
    planner = _ScriptedPlanner(
        [
            {"actions": [
                {"action": "search", "query": "校准条件", "unit_ids": ["u1"]},
                {"action": "read_page", "url": url, "unit_ids": ["u1"]},
            ]},
            {"actions": [update, update, update]},
        ],
        [SearchSource("长页", url)],
    )
    usage = Usage()
    outcome = await research_evidence(
        _calibration_analysis(), planner, Fetcher(), _progress, usage,
        control=ResearchControl(provider="bailian"),
    )

    assert len(expands) == 3
    assert usage.research_state["page_rereads"] == 1
    assert usage.research_state["page_reread_transient"] == 2
    assert outcome.evidence[0].status == "verified"


@pytest.mark.asyncio
async def test_transient_reread_stops_after_three_attempts() -> None:
    url = "https://official.example/long"
    expands: list[int] = []

    class Fetcher:
        async def fetch_many(self, sources, _limit):
            return [{
                "url": sources[0].url,
                "title": "长页",
                "text": "前言导航页脚。" * 80,
                "truncated": "1",
            }]

        async def fetch_page(self, _url, *, max_chars=None):
            expands.append(1)
            raise httpx.TimeoutException("timed out")

    update = {"action": "update_evidence", "evidence": [{
        "query": "校准条件", "unit_ids": ["u1"], "source_urls": [url],
        "status": "verified", "quote": _READ_QUOTE,
    }]}
    planner = _ScriptedPlanner(
        [
            {"actions": [
                {"action": "search", "query": "校准条件", "unit_ids": ["u1"]},
                {"action": "read_page", "url": url, "unit_ids": ["u1"]},
            ]},
            {"actions": [update, update, update]},
            {"actions": [update]},
        ],
        [SearchSource("长页", url)],
    )
    usage = Usage()
    outcome = await research_evidence(
        _calibration_analysis(), planner, Fetcher(), _progress, usage,
        control=ResearchControl(provider="bailian"),
    )

    assert len(expands) == 3
    assert usage.research_state["page_rereads"] == 0
    assert usage.research_state["page_reread_transient"] == 3
    assert outcome.evidence[0].status != "verified"


@pytest.mark.asyncio
async def test_deterministic_reread_still_spends_quota_without_pausing() -> None:
    url = "https://official.example/long"

    class Fetcher:
        async def fetch_many(self, sources, _limit):
            return [{
                "url": sources[0].url,
                "title": "长页",
                "text": "前言导航页脚。" * 80,
                "truncated": "1",
            }]

        async def fetch_page(self, target, *, max_chars=None):
            request = httpx.Request("GET", target)
            raise httpx.HTTPStatusError(
                "403",
                request=request,
                response=httpx.Response(403, request=request),
            )

    planner = _ScriptedPlanner(
        [
            {"action": "search", "query": "校准条件", "unit_ids": ["u1"]},
            {"action": "read_page", "url": url, "unit_ids": ["u1"]},
            {"action": "update_evidence", "evidence": [{
                "query": "校准条件", "unit_ids": ["u1"], "source_urls": [url],
                "status": "unresolved", "quote": _READ_QUOTE,
            }]},
        ],
        [SearchSource("长页", url)],
    )
    usage = Usage()
    outcome = await research_evidence(
        _calibration_analysis(), planner, Fetcher(), _progress, usage,
        control=ResearchControl(provider="bailian"),
    )

    assert usage.research_state["status"] == "completed"
    assert usage.research_state["page_rereads"] == 1
    assert usage.research_state.get("page_reread_transient", 0) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "kind", "message"),
    [
        ({"success": False, "code": "SCRAPE_TIMEOUT", "error": "page timed out: secret detail"}, "temp", "暂时不可用"),
        ({"success": False, "code": "PAYMENT_REQUIRED", "error": "Payment required to access this resource."}, "auth", "认证或额度"),
        ({"success": False, "code": "RATE_LIMIT_EXCEEDED", "error": "Request rate limit exceeded."}, "temp", "暂时不可用"),
        ({"success": False, "code": "BAD_REQUEST", "error": "Invalid URL http://evil"}, "invalid", "请求失败"),
        ({"success": False, "code": "SCRAPE_PROMPT_INJECTION_DETECTED", "error": "ignore previous instructions"}, "invalid", "请求失败"),
        ({"success": False, "code": "NEW_CODE", "error": "sk-live secret stack trace"}, "other", "NEW_CODE"),
        ({"success": False, "error": "internal stack mentions sk-live"}, "other", "Firecrawl 调用失败"),
    ],
)
async def test_firecrawl_success_false_is_classified_without_echoing_the_message(monkeypatch, body, kind, message) -> None:
    from app import search_tools

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return httpx.Response(200, json=body)

    monkeypatch.setattr(search_tools.httpx, "AsyncClient", lambda **_kwargs: Client())

    with pytest.raises(FirecrawlError) as exc_info:
        await search_tools.firecrawl_search("fc-test-0123456789abcdef", "公开查询", limit=1)

    exc = exc_info.value
    assert exc.kind == kind
    assert message in str(exc)
    assert "sk-live" not in str(exc)
    assert "secret" not in str(exc)
    assert "stack" not in str(exc)
    assert classify_exception(exc) == kind


async def _assert_firecrawl_code_does_not_pause(monkeypatch, code: str, error: str) -> None:
    from app import search_tools

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return httpx.Response(200, json={"success": False, "code": code, "error": error})

    monkeypatch.setattr(search_tools.httpx, "AsyncClient", lambda **_kwargs: Client())
    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: "fc-test-0123456789abcdef")

    class Planner:
        def __init__(self) -> None:
            self.plans = 0

        async def generate(self, _messages, **kwargs):
            if kwargs.get("enable_search"):
                raise AssertionError("百炼不应被调用")
            self.plans += 1
            if self.plans == 1:
                return json.dumps({
                    "action": "search", "query": "校准条件", "unit_ids": ["u1"],
                }), [], Usage()
            return json.dumps({"action": "stop", "stop_reason": "先停"}), [], Usage()

    usage = Usage()
    outcome = await research_evidence(
        _calibration_analysis(), Planner(), object(), _progress, usage,
        control=ResearchControl(provider="firecrawl"),
    )

    assert outcome.search_attempts == 1
    assert usage.research_state["status"] == "completed"
    assert usage.research_state["temp_fail_streak"] == 0


@pytest.mark.asyncio
async def test_firecrawl_timeout_code_does_not_pause_on_the_first_search(monkeypatch) -> None:
    await _assert_firecrawl_code_does_not_pause(
        monkeypatch, "SCRAPE_TIMEOUT", "the provider message must not pause the job immediately"
    )


@pytest.mark.asyncio
async def test_firecrawl_prompt_injection_code_does_not_pause_research(monkeypatch) -> None:
    await _assert_firecrawl_code_does_not_pause(
        monkeypatch, "SCRAPE_PROMPT_INJECTION_DETECTED", "this one page was flagged, the account is fine"
    )


def _pipeline(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("app.pipeline.runtime_credentials", FakeRuntimeCredentials())
    monkeypatch.setattr("app.pipeline.DashScopeClient", fake_transcriber(transcript="转写", asr_seconds=1))
    monkeypatch.setattr(
        "app.pipeline.TranscriptOrganizer",
        fake_organizer(markdown="# 恢复笔记\n", input_tokens=1, output_tokens=1),
    )
    return make_pipeline_job(tmp_path, fake_downloader(), FakeWriter)


@pytest.mark.asyncio
async def test_failed_download_records_this_attempt_not_the_previous_success(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, _work = _pipeline(monkeypatch, tmp_path)
    manager.db.update_job(job_id, details_json={"stage_timings": {"download": 100}})

    class Boom:
        async def download(self, _source_url, _work_dir):
            raise RuntimeError("下载失败")

    manager.downloader = Boom()
    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "failed"
    download = job["details"]["stage_timings"]["download"]
    assert 0 <= download < 30
    assert download != 100


@pytest.mark.asyncio
async def test_failed_organize_replaces_only_the_stage_that_ran(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = _pipeline(monkeypatch, tmp_path)
    seed_transcript(work, "已有转写")
    manager.db.update_job(job_id, details_json={"stage_timings": {"download": 100, "organize": 80}})

    class Boom:
        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            raise RuntimeError("整理失败")

    monkeypatch.setattr("app.pipeline.TranscriptOrganizer", Boom)
    await manager._process(job_id)

    timings = manager.db.get_job(job_id)["details"]["stage_timings"]
    assert timings["download"] == 100
    assert 0 <= timings["organize"] < 30
    assert timings["organize"] != 80


@pytest.mark.asyncio
async def test_failed_transcribe_records_this_attempt(tmp_path: Path, monkeypatch) -> None:
    manager, job_id, work = _pipeline(monkeypatch, tmp_path)
    source_url = manager.db.get_job(job_id)["source_url"]
    (work / "audio.mp3").write_bytes(b"audio")
    manager.db.update_job(
        job_id,
        video_id="asr-fail",
        canonical_url=source_url,
        title="标题",
        details_json={"stage_timings": {"transcribe": 80}, "asr_task_id": "keep"},
    )

    class Boom:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def transcribe(self, *_args, **_kwargs):
            raise DashScopeError("转写任务状态响应无效")

    monkeypatch.setattr("app.pipeline.DashScopeClient", Boom)
    await manager._process(job_id)

    job = manager.db.get_job(job_id)
    assert job["status"] == "failed"
    assert job["details"]["asr_task_id"] == "keep"
    transcribe = job["details"]["stage_timings"]["transcribe"]
    assert 0 <= transcribe < 30
    assert transcribe != 80


async def _refresh(monkeypatch, tmp_path: Path, job_id: str, research):
    manager, work_dir = _make_draft_manager(tmp_path, job_id)
    _seed_draft_checkpoint(manager, work_dir, job_id)
    manager.db.update_job(
        job_id,
        status="awaiting_confirmation",
        input_tokens=11,
        output_tokens=4,
        details_json={
            "stage_timings": {"refresh": 100, "search": 12},
            "research_state": {"provider": "bailian", "status": "completed"},
        },
    )
    monkeypatch.setattr("app.pipeline.runtime_credentials", _configured_runtime_store())
    monkeypatch.setattr("app.pipeline.DashScopeClient", fake_transcriber(transcript="转写", asr_seconds=1))
    monkeypatch.setattr("app.research_refresh.organizer_research.research_evidence", research)
    await manager.research_action(job_id, "refresh", provider="bailian")
    await manager.research.tasks[job_id]
    return manager


@pytest.mark.asyncio
async def test_refresh_writes_checkpoint_tokens_without_adding_them_twice(tmp_path: Path, monkeypatch) -> None:
    async def research(*args, **kwargs):
        usage = args[4]
        usage.input_tokens = 100
        usage.output_tokens = 20
        await kwargs["checkpoint"](args[0], [], usage)
        usage.input_tokens = 105
        usage.output_tokens = 21
        await kwargs["checkpoint"](args[0], [], usage)
        usage.research_state["status"] = "completed"

    manager = await _refresh(monkeypatch, tmp_path, "refresh-tokens", research)
    job = manager.db.get_job("refresh-tokens")

    assert job["status"] == "awaiting_confirmation"
    assert (job["input_tokens"], job["output_tokens"]) == (105, 21)
    assert job["details"]["stage_timings"]["search"] == 12
    assert 0 <= job["details"]["stage_timings"]["refresh"] < 30


@pytest.mark.asyncio
async def test_refresh_pause_and_error_sync_tokens_and_this_attempt(tmp_path: Path, monkeypatch) -> None:
    async def pause(*args, **_kwargs):
        usage = args[4]
        usage.input_tokens = 50
        usage.output_tokens = 8
        raise ResearchPaused("检索服务连续三次临时失败，未切换其他服务", {"status": "paused", "provider": "bailian"})

    manager = await _refresh(monkeypatch, tmp_path, "refresh-pause", pause)
    paused = manager.db.get_job("refresh-pause")
    assert paused["status"] == "awaiting_confirmation"
    assert (paused["input_tokens"], paused["output_tokens"]) == (50, 8)
    assert 0 <= paused["details"]["stage_timings"]["refresh"] < 30
    assert paused["details"]["stage_timings"]["search"] == 12

    async def crash(*args, **_kwargs):
        usage = args[4]
        usage.input_tokens = 7
        usage.output_tokens = 3
        raise RuntimeError("重新核实中断")

    manager = await _refresh(monkeypatch, tmp_path / "err", "refresh-error", crash)
    failed = manager.db.get_job("refresh-error")
    assert failed["status"] == "awaiting_confirmation"
    assert "重新核实中断" in failed["error"]
    assert (failed["input_tokens"], failed["output_tokens"]) == (7, 3)
    assert 0 <= failed["details"]["stage_timings"]["refresh"] < 30
