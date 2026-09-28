"""录入跨层契约回归；所有外部服务均由 fake 替代。"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app import main, pipeline, organizer_research
from app.checkpoints import JobCheckpointStore
from app.config import settings
from app.database import Database
from app.dashscope_client import DashScopeClient
from app.models import (
    Analysis,
    ContentUnit,
    Evidence,
    OrganizedNote,
    SearchSource,
    TranscriptionResult,
    Usage,
)
from app.note_format import NoteFormatter
from app.note_markdown import load_yaml_mapping, split_frontmatter_block
from app.organizer_protocols import align_analysis_sources
from app.organizer_research import ResearchControl, ResearchPaused, research_evidence
from app.pipeline import JobManager
from app.runtime_credentials import RuntimeCredentialStore
from app.search_tools import ResearchLedger
from tests.fakes import (
    DummyClient,
    FakeWriter,
    NoOpFetcher as _NoOpFetcher,
    idle_progress as _progress,
    seed_job,
    seed_transcript,
)


def _analysis(*queries: str) -> Analysis:
    analysis = Analysis(
        proposed_title="研究回归",
        category="待归类",
        content_type="知识讲解",
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="claim",
                text="字幕中的原始事实主张",
                claim_type="external_fact",
                verification_required=True,
            )
        ],
        verification_queries=[
            {"query": query, "reason": "字幕中的外部事实", "unit_ids": ["u1"]}
            for query in queries
        ],
    )

    align_analysis_sources(analysis, TranscriptionResult.from_text("\n".join(unit.text for unit in analysis.content_units)))
    return analysis


def _two_external_unit_analysis() -> Analysis:
    analysis = Analysis(
        proposed_title="多 unit 研究回归",
        category="待归类",
        content_type="知识讲解",
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="claim",
                text="第一条外部事实原句",
                claim_type="external_fact",
                verification_required=True,
            ),
            ContentUnit(
                unit_id="u2",
                kind="claim",
                text="第二条外部事实原句",
                claim_type="external_fact",
                verification_required=True,
            ),
        ],
        verification_queries=[
            {"query": "第一条事实", "reason": "第一条外部事实", "unit_ids": ["u1"]},
            {"query": "第二条事实", "reason": "第二条外部事实", "unit_ids": ["u2"]},
        ],
    )

    align_analysis_sources(analysis, TranscriptionResult.from_text("\n".join(unit.text for unit in analysis.content_units)))
    return analysis


class _StopAfterFirstClient:
    def __init__(self, control: ResearchControl) -> None:
        self.control = control
        self.planner_calls = 0
        self.search_queries: list[str] = []

    async def generate(self, messages, **kwargs):
        if kwargs.get("enable_search"):
            content = next(item["content"] for item in messages if item["role"] == "user")
            query = content.split("精确查询：", 1)[-1].split("\n", 1)[0].strip()
            self.search_queries.append(query)
            return (
                '{"status":"verified","summary":"官方原文支持该主张","correction":"",'
                '"confidence":"high"}',
                [SearchSource("官方", f"https://official.example/{query}")],
                Usage(search_rounds=1),
            )
        self.planner_calls += 1
        if self.planner_calls == 1:
            return (
                '{"action":"search","query":"q1","reason":"外部事实",'
                '"unit_ids":["u1"]}',
                [],
                Usage(),
            )
        self.control.finish_requested.set()
        return (
            '{"action":"search","query":"q2","reason":"外部事实",'
            '"unit_ids":["u1"]}',
            [],
            Usage(),
        )


class _ResumeClient:
    def __init__(self) -> None:
        self.planner_calls = 0
        self.search_queries: list[str] = []

    async def generate(self, messages, **kwargs):
        if kwargs.get("enable_search"):
            content = next(item["content"] for item in messages if item["role"] == "user")
            query = content.split("精确查询：", 1)[-1].split("\n", 1)[0].strip()
            self.search_queries.append(query)
            return (
                '{"status":"verified","summary":"恢复后新增官方原文","correction":"",'
                '"confidence":"high"}',
                [SearchSource("恢复后的官方来源", "https://official.example/q2")],
                Usage(search_rounds=1),
            )
        self.planner_calls += 1
        if self.planner_calls == 1:
            return (
                '{"action":"search","query":"q2","reason":"外部事实",'
                '"unit_ids":["u1"]}',
                [],
                Usage(),
            )
        return '{"action":"stop","stop_reason":"恢复后已完成核实"}', [], Usage()


@pytest.mark.asyncio
async def test_user_stop_stops_research_and_resume_uses_saved_evidence() -> None:
    control = ResearchControl(provider="bailian")
    first_client = _StopAfterFirstClient(control)
    first_usage = Usage()
    first = await research_evidence(
        _analysis("q1", "q2"),
        first_client,
        _NoOpFetcher(),
        _progress,
        first_usage,
        control=control,
    )

    assert first_client.search_queries == ["q1"]
    assert first.search_attempts == 1
    assert first_usage.research_state["status"] == "stopped"
    assert first_usage.research_state["stop_reason"]

    resumed_usage = Usage(
        search_rounds=first.search_attempts,
        research_state=json.loads(json.dumps(first_usage.research_state)),
    )
    resumed_client = _ResumeClient()
    resumed = await research_evidence(
        _analysis("q1", "q2"),
        resumed_client,
        _NoOpFetcher(),
        _progress,
        resumed_usage,
        initial_search_attempts=first.search_attempts,
        initial_evidence=first.evidence,
        control=ResearchControl(provider="bailian"),
    )

    assert resumed_client.search_queries == ["q2"]
    assert [item.query for item in resumed.evidence] == ["q1", "q2"]
    assert "q1" in resumed_usage.research_state["query_cache"]
    assert resumed_usage.research_state["status"] == "completed"


@pytest.mark.asyncio
async def test_explicit_firecrawl_without_key_pauses_instead_of_using_bailian(monkeypatch) -> None:
    calls = 0

    class UnexpectedClient:
        async def generate(self, *_args, **_kwargs):
            nonlocal calls
            calls += 1
            raise AssertionError("没有 Firecrawl Key 时不得回退到百炼")

    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: "")
    with pytest.raises(ResearchPaused) as captured:
        await research_evidence(
            _analysis("需要 Firecrawl 的查询"),
            UnexpectedClient(),
            _NoOpFetcher(),
            _progress,
            Usage(),
            control=ResearchControl(provider="firecrawl"),
        )

    assert calls == 0
    assert captured.value.state["provider"] == "firecrawl"
    assert captured.value.state["status"] == "paused"


@pytest.mark.asyncio
async def test_firecrawl_auth_failure_pauses_without_silent_bailian_fallback(monkeypatch) -> None:
    from app.search_tools import FirecrawlError

    native_calls = 0

    class UnexpectedClient:
        async def generate(self, *_args, **kwargs):
            nonlocal native_calls
            if kwargs.get("enable_search"):
                native_calls += 1
            raise AssertionError("Firecrawl 认证失败后不得切换百炼")

    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: "fc-test-key")

    async def fail_search(*_args, **_kwargs):
        raise FirecrawlError("认证失败", status_code=401, kind="auth")

    monkeypatch.setattr(organizer_research, "firecrawl_search", fail_search)
    with pytest.raises(ResearchPaused) as captured:
        await research_evidence(
            _analysis("需要认证的查询"),
            UnexpectedClient(),
            _NoOpFetcher(),
            _progress,
            Usage(),
            control=ResearchControl(provider="firecrawl"),
        )

    assert native_calls == 0
    assert captured.value.state["provider"] == "firecrawl"
    assert "百炼" not in str(captured.value)


@pytest.mark.asyncio
async def test_firecrawl_v2_search_and_scrape_use_expected_data_shapes(monkeypatch) -> None:
    from app import search_tools

    key = "fc-test-0123456789abcdef"
    requests: list[tuple[str, dict[str, str], dict[str, object]]] = []
    responses = [
        httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "web": [
                        {
                            "title": "官方页面",
                            "url": "https://official.example/page",
                            "description": "这是与字幕原句直接相关的公开说明。",
                        },
                        {
                            "title": "重复页面",
                            "url": "https://OFFICIAL.example:443/page#section",
                            "description": "不应返回",
                        },
                        {
                            "title": "不安全页面",
                            "url": "http://169.254.169.254/latest",
                            "description": "不应返回",
                        },
                        {
                            "title": "回环页面",
                            "url": "https://127.0.0.1/private",
                            "description": "不应返回",
                        },
                    ]
                },
            },
        ),
        httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "markdown": "这是足够长的官方正文，用于验证 Firecrawl scrape 的 markdown 字段会被保留。" * 2,
                    "metadata": {"title": "官方页面"},
                },
            },
        ),
    ]

    class Client:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, *, headers, json):
            requests.append((url, headers, json))
            return responses.pop(0)

    monkeypatch.setattr(search_tools.httpx, "AsyncClient", Client)
    results = await search_tools.firecrawl_search(key, "公开固定查询", limit=2)
    page = await search_tools.firecrawl_scrape(key, "https://official.example/page")

    assert [(item.title, item.url) for item in results] == [("官方页面", "https://official.example/page")]
    assert page["title"] == "官方页面"
    assert "官方正文" in page["text"]
    assert [url for url, _headers, _body in requests] == [
        "https://api.firecrawl.dev/v2/search",
        "https://api.firecrawl.dev/v2/scrape",
    ]
    assert requests[0][2]["query"] == "公开固定查询"
    assert requests[1][2]["formats"] == ["markdown"]
    assert requests[0][1]["Authorization"] == f"Bearer {key}"


@pytest.mark.asyncio
async def test_search_test_uses_only_the_stdin_injected_key(monkeypatch) -> None:
    from app import search_tools

    keys: list[str] = []

    async def fake_firecrawl_search(api_key: str, query: str, *, limit: int = 4):
        keys.append(api_key)
        return []

    monkeypatch.setattr(search_tools, "firecrawl_search", fake_firecrawl_search)
    monkeypatch.setattr(search_tools, "get_firecrawl_api_key", lambda: "fc-test-saved-0123456789")
    result = await main.test_search_service(main.SearchTestRequest(provider="firecrawl"))
    assert result["ok"] is True
    assert keys == ["fc-test-saved-0123456789"]

    # A Key only reaches the worker through stdin; one in the request body is refused.
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/search/test",
            json={"provider": "firecrawl", "api_key": "fc-test-typed-0123456789"},
        )
    assert response.status_code == 422
    assert keys == ["fc-test-saved-0123456789"]


@pytest.mark.asyncio
async def test_research_http_route_forwards_action_and_maps_manager_errors(monkeypatch) -> None:
    calls: list[tuple[str, str, str | None]] = []

    class StubManager:
        broker = pipeline.EventBroker()

        async def research_action(self, job_id: str, action: str, provider: str | None):
            calls.append((job_id, action, provider))
            if job_id == "missing":
                raise KeyError(job_id)
            if job_id == "busy":
                raise ValueError("任务正在处理")
            return {"id": job_id, "status": "awaiting_confirmation"}

    monkeypatch.setattr(main, "manager", StubManager())
    result = await main.research_job(
        "job-1",
        main.ResearchActionRequest(action="resume", provider="firecrawl"),
    )
    assert result["id"] == "job-1"
    assert calls == [("job-1", "resume", "firecrawl")]

    with pytest.raises(main.HTTPException) as missing:
        await main.research_job("missing", main.ResearchActionRequest(action="finish"))
    assert missing.value.status_code == 404
    with pytest.raises(main.HTTPException) as busy:
        await main.research_job("busy", main.ResearchActionRequest(action="refresh"))
    assert busy.value.status_code == 409


@pytest.mark.asyncio
async def test_research_action_records_selected_provider_and_rejects_missing_firecrawl_key(
    tmp_path, monkeypatch
) -> None:
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    jobs_root = tmp_path / "jobs"
    job_id = "provider-job"
    work_dir = jobs_root / job_id
    work_dir.mkdir(parents=True)
    seed_job(database, job_id, "https://v.douyin.com/provider/", str(work_dir))
    database.update_job(
        job_id,
        status="needs_action",
        details_json={"research_state": {"status": "paused", "provider": "bailian"}},
    )
    manager = JobManager(database=database, jobs_root=jobs_root, vault_path=tmp_path / "vault")
    store = RuntimeCredentialStore()
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token="s" * 64,
        firecrawl_api_key="fc-test-0123456789abcdef",
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", store)

    async def fake_retry(identifier: str):
        return database.get_job(identifier)

    monkeypatch.setattr(manager, "retry", fake_retry)
    await manager.research_action(job_id, "resume", provider="firecrawl")
    details = database.get_job(job_id)["details"]
    assert details["research_request"] == {"provider": "firecrawl", "force_finish": False}

    no_key = RuntimeCredentialStore()
    no_key.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token="s" * 64,
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", no_key)
    with pytest.raises(ValueError, match="Firecrawl API Key"):
        await manager.research_action(job_id, "resume", provider="firecrawl")


def test_research_summary_exposes_only_the_seven_ui_fields() -> None:
    from app.job_processor import JobProcessor

    state = {
        "provider": "bailian",
        "status": "searching",
        "search_count": 8,
        "read_count": 2,
        "elapsed_seconds": 3.2,
        "current_query": "公开查询",
        "stop_reason": "",
        "actions": ["search"],
        "query_cache": {"private": {"text": "internal"}},
        "api_key": "must-not-leak",
    }
    summary = JobProcessor._research_summary(state)

    assert summary == {key: state[key] for key in (
        "provider",
        "status",
        "search_count",
        "read_count",
        "elapsed_seconds",
        "current_query",
        "stop_reason",
    )}
    assert "actions" not in summary
    assert "query_cache" not in summary
    assert "api_key" not in summary

    findings = JobProcessor._research_findings(
        [
            Evidence(
                "公开查询",
                "事实",
                "官方摘要",
                sources=[SearchSource("官方页面", "https://official.example/page")],
                status="verified",
                fetched_excerpts=[{"url": "https://official.example/page", "text": "私密正文不应进入 UI 摘要"}],
            )
        ]
    )
    assert findings == [
        {
            "query": "公开查询",
            "status": "verified",
            "summary": "官方摘要",
            "sources": [{"title": "官方页面", "url": "https://official.example/page"}],
        }
    ]


@pytest.mark.parametrize(
    ("action", "unit_ids"),
    [
        ("search", ["u1", "unknown"]),
        ("update_evidence", ["u1", "unknown"]),
        ("search", ["u1", "u2"]),
        ("update_evidence", ["u1", "u2"]),
    ],
)
@pytest.mark.asyncio
async def test_search_and_update_reject_unknown_or_mixed_personal_units(
    action: str, unit_ids: list[str]
) -> None:
    analysis = Analysis(
        proposed_title="unit 边界",
        category="待归类",
        content_type="知识讲解",
        content_units=[
            ContentUnit(
                "u1",
                "claim",
                "字幕中的外部事实原句",
                claim_type="external_fact",
                verification_required=True,
            ),
            ContentUnit(
                "u2",
                "claim",
                "我读过 300 本书",
                claim_type="personal_account",
                verification_required=True,
            ),
        ],
        verification_queries=[
            {"query": "外部事实", "reason": "需要核实", "unit_ids": ["u1"]}
        ],
    )
    if action == "search":
        payload = {
            "action": action,
            "query": "外部事实",
            "reason": "需要核实",
            "unit_ids": unit_ids,
        }
    else:
        payload = {
            "action": action,
            "evidence": [
                {
                    "query": "外部事实",
                    "reason": "需要核实",
                    "summary": "不应被接受的混合 unit 更新",
                    "status": "verified",
                    "confidence": "high",
                    "unit_ids": unit_ids,
                    "source_urls": ["https://official.example/page"],
                    "quote": "字幕中的外部事实原句",
                }
            ],
        }

    class InvalidUnitClient:
        def __init__(self) -> None:
            self.planner_calls = 0
            self.search_calls = 0

        async def generate(self, _messages, **kwargs):
            if kwargs.get("enable_search"):
                self.search_calls += 1
            else:
                self.planner_calls += 1
            return json.dumps(payload, ensure_ascii=False), [], Usage()

    client = InvalidUnitClient()
    usage = Usage()
    with pytest.raises(ResearchPaused, match="非法") as captured:
        await asyncio.wait_for(
            research_evidence(
                analysis,
                client,
                _NoOpFetcher(),
                _progress,
                usage,
                control=ResearchControl(provider="bailian"),
            ),
            timeout=2,
        )

    assert client.planner_calls == 2
    assert client.search_calls == 0
    assert captured.value.state["status"] == "paused"
    assert usage.research_state["status"] == "paused"


@pytest.mark.asyncio
async def test_two_missing_queries_pause_research() -> None:
    class MissingQueryClient:
        def __init__(self) -> None:
            self.planner_calls = 0

        async def generate(self, _messages, **kwargs):
            assert not kwargs.get("enable_search")
            self.planner_calls += 1
            return (
                '{"action":"search","reason":"缺少 query","unit_ids":["u1"]}',
                [],
                Usage(),
            )

    client = MissingQueryClient()
    usage = Usage()
    with pytest.raises(ResearchPaused, match="非法"):
        await asyncio.wait_for(
            research_evidence(
                _analysis("需要核实"),
                client,
                _NoOpFetcher(),
                _progress,
                usage,
                control=ResearchControl(provider="bailian"),
            ),
            timeout=2,
        )

    assert client.planner_calls == 2
    assert usage.research_state["status"] == "paused"


def test_all_generation_roles_use_ingestion_config_and_default_to_flash() -> None:
    ingestion = {
        "base_url": "https://models.example.invalid/v1",
        "api_key": "ingestion-key-123456",
        "request_format": "openai_chat_completions",
        "model": "custom-ingestion",
    }
    unused_role = {
        "base_url": "https://models.example.invalid/v1",
        "api_key": "unused-role-key-123456",
        "request_format": "openai_chat_completions",
        "model": "custom-unused-role",
    }
    store = RuntimeCredentialStore()
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token="s" * 64,
        model_configs={"ingestion": ingestion, "unused_role": unused_role},
    )
    configs = store.get_model_configs()
    assert set(configs) == {"ingestion"}

    client = DashScopeClient(
        "dashscope-key",
        model_configs=configs,
    )
    assert client.model_name_for_role("ingestion") == "custom-ingestion"
    assert client.model_name_for_role("review") == "custom-ingestion"

    default = DashScopeClient(
        "dashscope-key",
        model_configs=RuntimeCredentialStore().get_model_configs(),
    )
    assert default.model_name_for_role("ingestion") == settings.organizer_model
    assert default.model_name_for_role("review") == settings.review_model
    assert default.model_name_for_role("ingestion") == "deepseek-v4-flash"
    assert default.model_name_for_role("review") == "deepseek-v4-flash"


class _CacheRotationClient:
    def __init__(self) -> None:
        self.planner_calls = 0
        self.search_calls = 0
        self.planner_queries: list[str] = []

    async def generate(self, messages, **kwargs):
        if kwargs.get("enable_search"):
            self.search_calls += 1
            raise AssertionError("缓存 A/B 轮换不得再次调用搜索服务")
        self.planner_calls += 1
        query = ["缓存A", "缓存B", "缓存A", "缓存B"][self.planner_calls - 1]
        self.planner_queries.append(query)
        return (
            json.dumps(
                {
                    "action": "search",
                    "query": query,
                    "reason": "已有缓存中的公开方向",
                    "unit_ids": ["u1"],
                },
                ensure_ascii=False,
            ),
            [],
            Usage(),
        )


@pytest.mark.asyncio
async def test_cached_ab_rotation_after_old_budget_finishes_without_network() -> None:
    cached = {
        "缓存a": {
            "query": "缓存A",
            "items": [
                {
                    "title": "缓存来源 A",
                    "url": "https://official.example/cache-a",
                    "snippet": "缓存 A 的公开摘要",
                }
            ],
        },
        "缓存b": {
            "query": "缓存B",
            "items": [
                {
                    "title": "缓存来源 B",
                    "url": "https://official.example/cache-b",
                    "snippet": "缓存 B 的公开摘要",
                }
            ],
        },
    }
    usage = Usage(
        search_rounds=8,
        research_state={
            "status": "paused",
            "provider": "bailian",
            "search_count": 8,
            "query_cache": cached,
        },
    )
    client = _CacheRotationClient()

    outcome = await asyncio.wait_for(
        research_evidence(
            _analysis("缓存A", "缓存B"),
            client,
            _NoOpFetcher(),
            _progress,
            usage,
            initial_search_attempts=8,
            control=ResearchControl(provider="bailian"),
        ),
        timeout=2,
    )

    assert client.search_calls == 0
    assert client.planner_queries == ["缓存A", "缓存B", "缓存A", "缓存B"]
    assert usage.research_state["search_count"] == 8
    assert usage.research_state["status"] == "stopped"
    assert set(usage.research_state["query_cache"]) == {"缓存a", "缓存b"}
    assert outcome.evidence


class _EmptyUpdateClient:
    def __init__(self) -> None:
        self.planner_calls = 0

    async def generate(self, _messages, **kwargs):
        assert not kwargs.get("enable_search")
        self.planner_calls += 1
        if self.planner_calls > 4:
            raise AssertionError("空 update_evidence 没有按停滞条件自动收尾")
        return (
            json.dumps(
                {
                    "action": "update_evidence",
                    "query": f"空更新方向{self.planner_calls}",
                    "reason": "没有新增证据",
                    "unit_ids": ["u1"],
                    "evidence": [],
                },
                ensure_ascii=False,
            ),
            [],
            Usage(),
        )


@pytest.mark.asyncio
async def test_empty_update_evidence_counts_as_no_progress_and_auto_finishes() -> None:
    client = _EmptyUpdateClient()
    usage = Usage()

    outcome = await asyncio.wait_for(
        research_evidence(
            _analysis("需要原文支持"),
            client,
            _NoOpFetcher(),
            _progress,
            usage,
            control=ResearchControl(provider="bailian"),
        ),
        timeout=2,
    )

    assert outcome.evidence == []
    assert client.planner_calls == 4
    assert usage.research_state["status"] == "stopped"
    assert usage.research_state["stop_reason"]


@pytest.mark.asyncio
async def test_same_page_update_can_ground_multiple_different_units() -> None:
    url = "https://official.example/shared"

    class SamePageClient:
        def __init__(self) -> None:
            self.planner_calls = 0
            self.search_calls = 0

        async def generate(self, messages, **kwargs):
            if kwargs.get("enable_search"):
                self.search_calls += 1
                return (
                    '{"status":"unresolved","summary":"第一条事实原句的公开检索摘要",'
                    '"correction":"","confidence":"low"}',
                    [SearchSource("同一官方页", url)],
                    Usage(search_rounds=1),
                )
            self.planner_calls += 1
            if self.planner_calls == 1:
                return (
                    '{"action":"search","query":"第一条事实","reason":"第一条外部事实",'
                    '"unit_ids":["u1"]}',
                    [],
                    Usage(),
                )
            if self.planner_calls == 2:
                return (
                    '{"action":"read_page","url":"%s","reason":"读取同一官方页",'
                    '"unit_ids":["u1"]}' % url,
                    [],
                    Usage(),
                )
            if self.planner_calls == 3:
                return (
                    json.dumps(
                        {
                            "action": "update_evidence",
                            "evidence": [
                                {
                                    "query": "第一条事实",
                                    "reason": "第一条外部事实",
                                    "summary": "同页支持第一条",
                                    "status": "verified",
                                    "confidence": "high",
                                    "unit_ids": ["u1"],
                                    "source_urls": [url],
                                    "quote": "逐字支持第一条外部事实原句",
                                },
                                {
                                    "query": "第二条事实",
                                    "reason": "第二条外部事实",
                                    "summary": "同页支持第二条",
                                    "status": "verified",
                                    "confidence": "high",
                                    "unit_ids": ["u2"],
                                    "source_urls": [url],
                                    "quote": "逐字支持第二条外部事实原句",
                                },
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    [],
                    Usage(),
                )
            return '{"action":"stop","stop_reason":"同页已支持两个不同 unit"}', [], Usage()

    class SamePageFetcher:
        async def fetch_many(self, sources, _max_pages):
            return [
                {
                    "url": sources[0].url,
                    "title": "同一官方页",
                    "text": (
                        "页面逐字支持第一条外部事实原句；同时逐字支持第二条外部事实原句。"
                    ),
                }
            ]

    client = SamePageClient()
    usage = Usage()
    outcome = await asyncio.wait_for(
        research_evidence(
            _two_external_unit_analysis(),
            client,
            SamePageFetcher(),
            _progress,
            usage,
            control=ResearchControl(provider="bailian"),
        ),
        timeout=2,
    )

    assert client.search_calls == 1
    assert client.planner_calls == 3
    assert usage.research_state["status"] == "completed"
    assert {item.query: item.status for item in outcome.evidence} == {
        "第一条事实": "verified",
        "第二条事实": "verified",
    }


@pytest.mark.asyncio
async def test_same_unit_status_flip_does_not_count_as_progress() -> None:
    url = "https://official.example/status-flip"

    class StatusFlipClient:
        def __init__(self) -> None:
            self.planner_calls = 0

        async def generate(self, _messages, **kwargs):
            if kwargs.get("enable_search"):
                return (
                    '{"status":"unresolved","summary":"第一条事实原句的公开摘要",'
                    '"correction":"","confidence":"low"}',
                    [SearchSource("官方页", url)],
                    Usage(search_rounds=1),
                )
            self.planner_calls += 1
            if self.planner_calls == 1:
                return '{"action":"search","query":"第一条事实","reason":"核实","unit_ids":["u1"]}', [], Usage()
            if self.planner_calls == 2:
                return '{"action":"read_page","url":"%s","reason":"读取","unit_ids":["u1"]}' % url, [], Usage()
            if self.planner_calls in {3, 4, 5}:
                statuses = {3: "verified", 4: "conflicted", 5: "verified"}
                return (
                    json.dumps(
                        {
                            "action": "update_evidence",
                            "evidence": [
                                {
                                    "query": "第一条事实",
                                    "reason": "核实",
                                    "summary": "同一原文的状态变化",
                                    "status": statuses[self.planner_calls],
                                    "confidence": "high",
                                    "unit_ids": ["u1"],
                                    "source_urls": [url],
                                    "quote": "逐字支持第一条外部事实原句",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    [],
                    Usage(),
                )
            return '{"action":"stop","stop_reason":"状态变化没有新原文"}', [], Usage()

    class StatusFlipFetcher:
        async def fetch_many(self, sources, _max_pages):
            return [{"url": sources[0].url, "title": "官方页", "text": "页面逐字支持第一条外部事实原句。"}]

    usage = Usage()
    outcome = await asyncio.wait_for(
        research_evidence(
            _two_external_unit_analysis(),
            StatusFlipClient(),
            StatusFlipFetcher(),
            _progress,
            usage,
            control=ResearchControl(provider="bailian"),
        ),
        timeout=2,
    )

    updates = [
        item["progressed"]
        for item in usage.research_state["actions"]
        if item.get("type") == "update_evidence"
    ]
    assert updates == [True, False, False]
    assert outcome.evidence[0].status == "verified"
    assert usage.research_state["stall_phase"] == "redirected"


class _PseudoProgressClient:
    def __init__(self) -> None:
        self.planner_calls = 0

    async def generate(self, _messages, **kwargs):
        assert not kwargs.get("enable_search")
        self.planner_calls += 1
        if self.planner_calls > 4:
            raise AssertionError("仅改写摘要的伪进度没有自动收尾")
        return (
            json.dumps(
                {
                    "action": "update_evidence",
                    "query": f"伪方向{self.planner_calls}",
                    "reason": "继续描述同一主张",
                    "unit_ids": ["u1"],
                    "evidence": [
                        {
                            "query": "原始查询",
                            "reason": "同一主张",
                            "summary": f"换一种说法 {self.planner_calls}",
                            "status": "unresolved",
                            "confidence": "low",
                            "unit_ids": ["u1"],
                            "source_urls": [],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            [],
            Usage(),
        )


@pytest.mark.asyncio
async def test_pseudo_progress_from_summary_rewrites_auto_finishes() -> None:
    client = _PseudoProgressClient()
    usage = Usage()

    outcome = await asyncio.wait_for(
        research_evidence(
            _analysis("原始查询"),
            client,
            _NoOpFetcher(),
            _progress,
            usage,
            control=ResearchControl(provider="bailian"),
        ),
        timeout=2,
    )

    assert len(outcome.evidence) == 1
    assert outcome.evidence[0].status == "unresolved"
    assert client.planner_calls == 4
    assert usage.research_state["status"] == "stopped"


class _InvalidActionClient:
    def __init__(self) -> None:
        self.planner_calls = 0

    async def generate(self, _messages, **kwargs):
        assert not kwargs.get("enable_search")
        self.planner_calls += 1
        if self.planner_calls > 2:
            raise AssertionError("无效动作第二次后仍继续运行")
        return (
            json.dumps(
                {"action": "not_a_research_action", "query": f"非法方向{self.planner_calls}"},
                ensure_ascii=False,
            ),
            [],
            Usage(),
        )


@pytest.mark.asyncio
async def test_two_invalid_actions_pause_research() -> None:
    client = _InvalidActionClient()
    usage = Usage()

    with pytest.raises(ResearchPaused, match="非法") as captured:
        await asyncio.wait_for(
            research_evidence(
                _analysis("需要核实"),
                client,
                _NoOpFetcher(),
                _progress,
                usage,
                control=ResearchControl(provider="bailian"),
            ),
            timeout=2,
        )

    assert client.planner_calls == 2
    assert captured.value.state["status"] == "paused"


@pytest.mark.asyncio
async def test_stop_interrupts_in_flight_planner_without_leaking_coroutines() -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()
    blocked = asyncio.Event()

    class BlockingClient:
        async def generate(self, _messages, **kwargs):
            assert not kwargs.get("enable_search")
            started.set()
            try:
                await blocked.wait()
            finally:
                cancelled.set()
            return "{}", [], Usage()

    control = ResearchControl(provider="bailian")
    usage = Usage()
    task = asyncio.create_task(
        research_evidence(
            _analysis("进行中的规划"),
            BlockingClient(),
            _NoOpFetcher(),
            _progress,
            usage,
            control=control,
        ),
        name="ingestion-in-flight-stop",
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    control.finish_requested.set()
    outcome = await asyncio.wait_for(task, timeout=2)
    await asyncio.wait_for(cancelled.wait(), timeout=1)
    await asyncio.sleep(0)

    assert outcome.evidence == []
    assert usage.research_state["status"] == "stopped"
    assert not [
        pending
        for pending in asyncio.all_tasks()
        if pending is not asyncio.current_task() and not pending.done()
    ]


@pytest.mark.asyncio
async def test_force_finish_without_provider_key_returns_existing_evidence(monkeypatch) -> None:
    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: "")
    source = SearchSource("已读官方页", "https://official.example/existing")
    existing = Evidence(
        query="已有证据",
        reason="已保存的外部事实",
        summary="正文原句支持",
        sources=[source],
        fetched_excerpts=[
            {
                "url": source.url,
                "title": source.title,
                "text": "正文原句支持已有证据。",
            }
        ],
        status="verified",
        confidence="high",
        unit_ids=["u1"],
    )
    usage = Usage(
        search_rounds=7,
        research_state={
            "status": "paused",
            "provider": "firecrawl",
            "search_count": 7,
            "query_cache": {
                "已有证据": {
                    "query": "已有证据",
                    "items": [{"title": source.title, "url": source.url, "snippet": "正文原句支持"}],
                }
            },
        },
    )

    class UnexpectedClient:
        async def generate(self, *_args, **_kwargs):
            raise AssertionError("force_finish 不应在没有 Key 时触发联网调用")

    outcome = await asyncio.wait_for(
        research_evidence(
            _analysis("已有证据"),
            UnexpectedClient(),
            _NoOpFetcher(),
            _progress,
            usage,
            initial_search_attempts=7,
            initial_evidence=[existing],
            control=ResearchControl(provider="firecrawl", force_finish=True),
        ),
        timeout=2,
    )

    assert outcome.evidence[0].status == "verified"
    assert outcome.evidence[0].sources[0].url == source.url
    assert usage.research_state["status"] == "stopped"
    assert usage.research_state["search_count"] == 7


@pytest.mark.parametrize("case", ["unobserved", "search_only", "read_without_quote", "quote_not_in_body"])
def test_verified_requires_observed_url_and_body_quote(case: str) -> None:
    query = "原始查询"
    url = "https://official.example/observed"
    ledger = ResearchLedger()
    if case == "search_only":
        ledger.store_query(
            query,
            [{"title": "官方页", "url": url, "snippet": "搜索摘要"}],
        )
    elif case in {"read_without_quote", "quote_not_in_body"}:
        ledger.store_page(
            url,
            "官方页",
            "页面正文包含字幕中的原始事实主张，但没有模型摘要或伪造引用。",
        )

    raw = {
        "query": query,
        "reason": "外部事实",
        "summary": "模型摘要不等于正文引用",
        "status": "verified",
        "confidence": "high",
        "unit_ids": ["u1"],
        "source_urls": [url],
    }
    if case == "quote_not_in_body":
        raw["quote"] = "正文中不存在的伪造引用"
    evidence: list[Evidence] = []

    changed = organizer_research._apply_evidence_updates(
        _analysis(query), evidence, [raw], ledger
    )

    assert not changed
    assert len(evidence) == 1
    assert evidence[0].status == "unresolved"


def test_same_host_fabricated_url_is_not_allowed_by_markdown_validation() -> None:
    markdown = (
        "---\n"
        "title: 链接安全\n"
        "tags: [安全]\n"
        "---\n"
        "# 链接安全\n\n"
        "> [!abstract] 核心摘要\n"
        "> 只允许已观察的精确来源。\n"
        "> - 不信任同 host 的虚构路径\n\n"
        "## 正文\n\n"
        "[同 host 虚构页](https://official.example/fabricated)\n\n"
        "## 总结\n\n"
        "只保留实际观察到的来源。\n"
    )

    errors = NoteFormatter.validate_markdown(
        markdown,
        allowed_external_urls={"https://official.example/observed"},
    )

    assert "正文不得包含未关联证据来源的链接" in errors


_DRAFT_CONTENT_WARNING = "重要证据局限：关键主张尚未获得原文支持"
_DRAFT_MARKDOWN = (
    "---\n"
    "title: 原始草稿\n"
    "tags: [知识管理, 信息整理, 联网核实]\n"
    "---\n"
    "# 原始草稿\n\n"
    "> [!abstract] 核心摘要\n"
    "> 这是草稿的核心结论。\n"
    "> - 要点一\n"
    "> - 要点二\n"
    "> - 要点三\n\n"
    "## 正文\n\n"
    "原始正文。\n\n"
    "> [!warning] 质量提示\n"
    "> 以下内容仍需人工复核：\n"
    f"> - {_DRAFT_CONTENT_WARNING}\n\n"
    "## 总结\n\n"
    "原始总结。\n"
)


def _configured_runtime_store() -> RuntimeCredentialStore:
    store = RuntimeCredentialStore()
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token="s" * 64,
    )
    return store


def _make_draft_manager(tmp_path: Path, job_id: str) -> tuple[JobManager, Path]:
    vault = tmp_path / "vault"
    (vault / "待归类").mkdir(parents=True)
    jobs_root = tmp_path / "jobs"
    work_dir = jobs_root / job_id
    work_dir.mkdir(parents=True)
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    source_url = f"https://v.douyin.com/{job_id}"
    seed_job(database, job_id, source_url, str(work_dir))
    manager = JobManager(database=database, jobs_root=jobs_root, vault_path=vault)
    manager.writer = FakeWriter(vault / "待归类" / f"{job_id}.md")
    return manager, work_dir


def _seed_draft_checkpoint(
    manager: JobManager,
    work_dir: Path,
    job_id: str,
    *,
    research_state: dict[str, object] | None = None,
) -> None:
    checkpoints = JobCheckpointStore(manager.jobs_root, work_dir, expected_job_id=job_id)
    checkpoints.save_transcription(TranscriptionResult.from_text("字幕中的原始事实主张"))
    checkpoints.save_organized(
        OrganizedNote(
            title="原始草稿",
            category="待归类",
            markdown=_DRAFT_MARKDOWN,
            unresolved=[_DRAFT_CONTENT_WARNING],
        ),
        Usage(research_state=research_state or {}),
        _analysis("恢复核实"),
    )


def _rewrite_draft_checkpoint_body(
    manager: JobManager, work_dir: Path, job_id: str, markdown: str
) -> None:
    checkpoints = JobCheckpointStore(manager.jobs_root, work_dir, expected_job_id=job_id)
    restored = checkpoints.load_organized()
    assert restored is not None
    note, usage, analysis = restored
    note.markdown = markdown
    checkpoints.save_organized(note, usage, analysis)


@pytest.mark.asyncio
async def test_finish_firecrawl_without_key_routes_to_force_finish(tmp_path, monkeypatch) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "finish-no-key")
    _seed_draft_checkpoint(
        manager,
        work_dir,
        "finish-no-key",
        research_state={"provider": "firecrawl", "status": "paused", "search_count": 4},
    )
    manager.db.update_job(
        "finish-no-key",
        status="needs_action",
        details_json={
            "research_state": {
                "provider": "firecrawl",
                "status": "paused",
                "search_count": 4,
            }
        },
    )
    no_key = RuntimeCredentialStore()
    no_key.configure(api_key="sk-test-abcdefghijklmnopqrstuvwxyz", session_token="s" * 64)
    monkeypatch.setattr(pipeline, "runtime_credentials", no_key)
    captured: dict[str, object] = {}

    class FakeProcessor:
        def __init__(self, **kwargs) -> None:
            captured["control"] = kwargs["research_control"]

        async def process(self, _job_id: str) -> None:
            captured["processed"] = True

    monkeypatch.setattr(pipeline, "JobProcessor", FakeProcessor)
    queued = await manager.research_action("finish-no-key", "finish", provider="firecrawl")
    assert queued["status"] == "queued"

    await manager._process("finish-no-key")

    control = captured["control"]
    assert isinstance(control, ResearchControl)
    assert control.provider == "firecrawl"
    assert control.force_finish is True
    assert captured["processed"] is True


@pytest.mark.asyncio
async def test_cancelled_refresh_restores_paused_and_keeps_edited_body(tmp_path, monkeypatch) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "refresh-cancel")
    _seed_draft_checkpoint(
        manager,
        work_dir,
        "refresh-cancel",
        research_state={"provider": "bailian", "status": "completed", "search_count": 3},
    )
    edited_body = _DRAFT_MARKDOWN.replace("原始正文。", "取消前用户编辑的正文。")
    _rewrite_draft_checkpoint_body(manager, work_dir, "refresh-cancel", edited_body)
    manager.db.update_job(
        "refresh-cancel",
        status="awaiting_confirmation",
        details_json={
            "research_state": {"provider": "bailian", "status": "completed", "search_count": 3}
        },
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())

    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def block_refresh(*_args, **_kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(organizer_research, "research_evidence", block_refresh)
    await manager.research_action("refresh-cancel", "refresh", provider="bailian")
    task = manager.research.tasks["refresh-cancel"]
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    await asyncio.wait_for(cancelled.wait(), timeout=1)

    job = manager.db.get_job("refresh-cancel")
    assert job["status"] == "awaiting_confirmation"
    assert job["stage"] == "检索已暂停，草稿已保留"
    assert job["details"]["research_state"]["status"] == "paused"
    assert "取消前用户编辑的正文。" in (await manager.draft("refresh-cancel"))["markdown"]
    assert "refresh-cancel" not in manager.research.controls
    assert "refresh-cancel" not in manager.research.tasks
    assert "refresh-cancel" not in manager._inflight


@pytest.mark.asyncio
async def test_queued_refresh_after_restart_routes_to_refresh_without_rerendering_body(
    tmp_path, monkeypatch
) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "refresh-restart")
    _seed_draft_checkpoint(
        manager,
        work_dir,
        "refresh-restart",
        research_state={"provider": "bailian", "status": "paused", "search_count": 5},
    )
    edited_body = _DRAFT_MARKDOWN.replace("原始正文。", "重启后仍保留的用户正文。")
    _rewrite_draft_checkpoint_body(manager, work_dir, "refresh-restart", edited_body)
    manager.db.update_job(
        "refresh-restart",
        status="queued",
        details_json={
            "research_refresh": True,
            "research_state": {"provider": "bailian", "status": "paused", "search_count": 5},
        },
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())

    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    calls: list[ResearchControl] = []

    async def finish_refresh(*args, **kwargs):
        calls.append(kwargs["control"])
        usage = args[4]
        usage.research_state["status"] = "completed"

    monkeypatch.setattr(organizer_research, "research_evidence", finish_refresh)
    await manager._process("refresh-restart")

    job = manager.db.get_job("refresh-restart")
    assert len(calls) == 1
    assert calls[0].provider == "bailian"
    assert job["status"] == "awaiting_confirmation"
    assert job["stage"] == "核实完成，正文编辑已保留"
    assert "重启后仍保留的用户正文。" in (await manager.draft("refresh-restart"))["markdown"]


@pytest.mark.asyncio
async def test_cancelled_and_deleted_queued_refresh_is_not_resurrected(tmp_path, monkeypatch) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "refresh-cancelled")
    _seed_draft_checkpoint(
        manager, work_dir, "refresh-cancelled", research_state={"provider": "bailian", "status": "paused"}
    )
    manager.db.update_job(
        "refresh-cancelled",
        status="queued",
        stage="等待恢复",
        details_json={
            "research_refresh": True,
            "research_state": {"provider": "bailian", "status": "paused"},
        },
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())
    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    calls: list[object] = []

    async def finish_refresh(*args, **_kwargs):
        calls.append(args)
        args[4].research_state["status"] = "completed"

    monkeypatch.setattr(organizer_research, "research_evidence", finish_refresh)
    assert (await manager.cancel("refresh-cancelled"))["status"] == "cancelled"
    await manager.cleanup.delete("refresh-cancelled")
    await manager._process("refresh-cancelled")  # the worker dequeues the id afterwards

    job = manager.db.get_job("refresh-cancelled")
    assert calls == []
    assert job["status"] == "cancelled"
    assert job["deleted_at"]
    _, duplicate = manager.db.create_job_if_available(
        "resubmitted", job["source_url"], str(manager.jobs_root / "resubmitted")
    )
    assert duplicate is None


_PREVIOUS_ROUND = {
    "research_state": {
        "provider": "bailian",
        "status": "completed",
        "stop_reason": "",
        "search_count": 3,
        "evidence_count": 2,
    },
    "research_findings": [{"summary": "上一轮证据", "sources": ["https://official.example/old"]}],
}


def _assert_new_round_state(job: dict) -> None:
    assert job["status"] == "verifying"
    details = job["details"]
    assert details["research_state"] == {**_PREVIOUS_ROUND["research_state"], "status": "idle"}
    assert details["research_findings"] == _PREVIOUS_ROUND["research_findings"]


@pytest.mark.asyncio
async def test_refresh_start_persists_active_research_state(tmp_path, monkeypatch) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "refresh-start")
    _seed_draft_checkpoint(manager, work_dir, "refresh-start")
    manager.db.update_job(
        "refresh-start", status="awaiting_confirmation", details_json=_PREVIOUS_ROUND
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())
    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    seen: list[dict] = []

    async def capture(*_args, **_kwargs):
        seen.append(manager.db.get_job("refresh-start"))

    monkeypatch.setattr(organizer_research, "research_evidence", capture)
    started = await manager.research_action("refresh-start", "refresh", provider="bailian")
    await asyncio.wait_for(manager.research.tasks["refresh-start"], timeout=2)

    _assert_new_round_state(started)
    _assert_new_round_state(seen[0])


@pytest.mark.asyncio
async def test_queued_refresh_start_persists_active_research_state(tmp_path, monkeypatch) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "refresh-queued-start")
    _seed_draft_checkpoint(manager, work_dir, "refresh-queued-start")
    manager.db.update_job(
        "refresh-queued-start",
        status="queued",
        details_json={**_PREVIOUS_ROUND, "research_refresh": True},
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())
    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    seen: list[dict] = []

    async def capture(*_args, **_kwargs):
        seen.append(manager.db.get_job("refresh-queued-start"))

    monkeypatch.setattr(organizer_research, "research_evidence", capture)
    await manager._process("refresh-queued-start")

    _assert_new_round_state(seen[0])
    assert seen[0]["stage"] == "恢复草稿核实"


@pytest.mark.asyncio
async def test_refresh_merges_new_sources_preserves_draft_and_rejects_forged_same_host_url(
    tmp_path, monkeypatch
) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "refresh-sources")
    old_url = "https://official.example/old"
    new_url = "https://official.example/new"
    forged_url = "https://official.example/forged"
    _seed_draft_checkpoint(manager, work_dir, "refresh-sources")

    checkpoints = JobCheckpointStore(
        manager.jobs_root, work_dir, expected_job_id="refresh-sources"
    )
    restored = checkpoints.load_organized()
    assert restored is not None
    note, usage, analysis = restored
    note.sources = [SearchSource("旧来源", old_url)]
    note.markdown = note.markdown.replace(
        "原始正文。", f"旧来源支持：[旧来源]({old_url})。原始正文。"
    )
    checkpoints.save_organized(note, usage, analysis)
    manager.db.update_job(
        "refresh-sources",
        status="awaiting_confirmation",
        details_json={
            "research_state": {
                "provider": "bailian",
                "status": "completed",
                "search_count": 1,
            }
        },
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())

    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)

    async def refresh_with_new_source(*args, **kwargs):
        saved_usage = args[4]
        saved_usage.research_state["status"] = "completed"
        saved_evidence = [
            Evidence(
                query="恢复核实",
                reason="恢复后的外部事实",
                summary="公开来源支持字幕原句",
                status="verified",
                unit_ids=["u1"],
                sources=[
                    SearchSource("旧来源", old_url),
                    SearchSource("新来源", new_url),
                ],
            )
        ]
        await kwargs["checkpoint"](args[0], saved_evidence, saved_usage)

    monkeypatch.setattr(organizer_research, "research_evidence", refresh_with_new_source)
    await manager.research_action("refresh-sources", "refresh", provider="bailian")
    await asyncio.wait_for(manager.research.tasks["refresh-sources"], timeout=2)

    refreshed = await manager.draft("refresh-sources")
    assert "旧来源支持：[旧来源](https://official.example/old)。原始正文。" in refreshed[
        "markdown"
    ]
    restored_after = checkpoints.load_organized()
    assert restored_after is not None
    refreshed_note, _refreshed_usage, _refreshed_analysis = restored_after
    assert [source.url for source in refreshed_note.sources] == [old_url, new_url]
    assert new_url not in refreshed["markdown"]
    fields = load_yaml_mapping(refreshed["markdown"].split("---", 2)[1])
    assert fields["verification"] == "verified"
    assert any("新来源" in item and "已核实" in item for item in fields["evidence"])

    body = split_frontmatter_block(refreshed["markdown"])[1].strip()
    forged_body = body + f"\n\n伪造引用：[伪造]({forged_url})。"
    with pytest.raises(ValueError, match="未关联证据来源"):
        await manager.commit("refresh-sources", body=forged_body)

    valid_body = body + f"\n\n新来源补充：[新来源]({new_url})。"
    await manager.commit("refresh-sources", body=valid_body)
    saved = manager.writer.target.read_text(encoding="utf-8")
    saved_fields = load_yaml_mapping(saved.split("---", 2)[1])
    assert saved_fields["verification"] == "verified"
    assert saved_fields["evidence"] == fields["evidence"]
    assert old_url in saved
    assert new_url in saved
    assert forged_url not in saved


@pytest.mark.asyncio
async def test_initial_pause_and_refresh_pause_have_different_job_states(tmp_path, monkeypatch) -> None:
    initial_manager, initial_work = _make_draft_manager(tmp_path / "initial", "initial-pause")
    seed_transcript(initial_work, "字幕中的原始事实主张")

    class InitialPausingOrganizer:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            raise ResearchPaused(
                "初次检索停滞",
                {"provider": "bailian", "status": "paused", "stop_reason": "需要人工换方向"},
            )

    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())
    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    monkeypatch.setattr(pipeline, "TranscriptOrganizer", InitialPausingOrganizer)
    await initial_manager._process("initial-pause")

    initial_job = initial_manager.db.get_job("initial-pause")
    assert initial_job["status"] == "needs_action"
    assert initial_job["stage"] == "联网检索已暂停"
    assert initial_job["details"]["research_state"]["status"] == "paused"

    refresh_manager, refresh_work = _make_draft_manager(tmp_path / "refresh", "refresh-pause")
    _seed_draft_checkpoint(
        refresh_manager,
        refresh_work,
        "refresh-pause",
        research_state={"provider": "bailian", "status": "completed", "search_count": 3},
    )
    refresh_manager.db.update_job(
        "refresh-pause",
        status="awaiting_confirmation",
        details_json={
            "research_state": {"provider": "bailian", "status": "completed", "search_count": 3}
        },
    )

    async def pause_refresh(*_args, **_kwargs):
        raise ResearchPaused(
            "刷新检索停滞",
            {
                "provider": "bailian",
                "status": "paused",
                "stop_reason": "草稿已保留",
                "actions": ["换检索方向"],
            },
        )

    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())
    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    monkeypatch.setattr(organizer_research, "research_evidence", pause_refresh)
    await refresh_manager.research_action("refresh-pause", "refresh", provider="bailian")
    refresh_task = refresh_manager.research.tasks["refresh-pause"]
    await asyncio.wait_for(refresh_task, timeout=2)

    refresh_job = refresh_manager.db.get_job("refresh-pause")
    assert refresh_job["status"] == "awaiting_confirmation"
    assert refresh_job["stage"] == "检索已暂停，草稿已保留"
    assert refresh_job["details"]["research_state"]["status"] == "paused"


@pytest.mark.asyncio
async def test_deleted_quality_warning_does_not_return_when_old_draft_is_committed(tmp_path) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "deleted-warning")
    _seed_draft_checkpoint(manager, work_dir, "deleted-warning")
    manager.db.update_job("deleted-warning", status="awaiting_confirmation")

    edited_body = (
        "# 原始草稿\n\n"
        "> [!abstract] 核心摘要\n"
        "> 这是草稿的核心结论。\n"
        "> - 要点一\n"
        "> - 要点二\n"
        "> - 要点三\n\n"
        "## 正文\n\n"
        "用户已经删除质量提示后的正文。\n\n"
        "## 总结\n\n"
        "原始总结。"
    )

    committed = await manager.commit("deleted-warning", body=edited_body)

    saved = manager.writer.target.read_text(encoding="utf-8")
    assert _DRAFT_CONTENT_WARNING not in saved
    assert NoteFormatter.extract_quality_warnings(saved) == []
    assert committed["details"]["unresolved"] == []
