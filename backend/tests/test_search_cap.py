"""隔离联网核实回归：搜索由证据增量和停滞条件控制。"""

import asyncio
import json

import pytest

from app.models import Analysis, ContentUnit, Evidence, SearchSource, TranscriptionResult, Usage
from app.organizer_protocols import align_analysis_sources, unverified_claim_texts
from app.organizer_research import ResearchControl, research_evidence
from tests.fakes import NoOpFetcher, idle_progress as _progress


CALIBRATION_EVIDENCE = [
    "Quantum sensor calibration requires an evacuated chamber to suppress collisions between trapped atoms and residual gas molecules",
    "Quantum sensor calibration uses a reference oscillator with independently measured phase stability before frequency comparisons",
    "Quantum sensor calibration excludes saturated detector pixels because nonlinear electronic gain distorts the recorded intensity",
    "Quantum sensor calibration corrects magnetic field gradients by mapping spatial variation across the entire sample volume",
    "Quantum sensor calibration measures thermal expansion of the mounting structure during temperature sweeps under steady illumination",
    "Quantum sensor calibration estimates shot noise from repeated photon counts using a Poisson likelihood model",
    "Quantum sensor calibration isolates mechanical vibration through suspension damping and simultaneous accelerometer measurements",
    "Quantum sensor calibration reports systematic uncertainty separately from statistical error when presenting the final sensitivity",
]


class ProgressingSearchClient:
    """返回每轮独立官方原文的 fake，绝不触网。"""

    def __init__(self) -> None:
        self.queries: list[str] = []
        self.query_by_url: dict[str, str] = {}
        self.planner_calls = 0

    async def generate(self, messages, **kwargs):
        user_message = next(message["content"] for message in messages if message["role"] == "user")
        if not kwargs.get("enable_search"):
            self.planner_calls += 1
            index = (self.planner_calls - 1) // 2
            if index < 8 and self.planner_calls % 2 == 1:
                return (
                    json.dumps(
                        {
                            "action": "search",
                            "query": f"独立核实方向 {index}",
                            "reason": "字幕中的具体事实",
                            "unit_ids": ["u1"],
                        },
                        ensure_ascii=False,
                    ),
                    [],
                    Usage(),
                )
            if index < 8:
                return (
                    json.dumps(
                        {
                            "action": "read_page",
                            "url": f"https://official.example/{index}",
                            "reason": "读取搜索结果的官方正文",
                            "unit_ids": ["u1"],
                        },
                        ensure_ascii=False,
                    ),
                    [],
                    Usage(),
                )
            return '{"action":"stop","stop_reason":"已收集八条独立证据"}', [], Usage()
        query = user_message.split("精确查询：", 1)[-1].split("\n", 1)[0].strip()
        self.queries.append(query)
        index = len(self.queries)
        self.query_by_url[f"https://official.example/{index - 1}"] = query
        return (
            json.dumps(
                {
                    "status": "verified",
                    "summary": f"字幕中的待核实主张得到第 {index} 条独立官方原文支持。",
                    "correction": "",
                    "confidence": "high",
                },
                ensure_ascii=False,
            ),
            [SearchSource(f"官方来源 {index}", f"https://official.example/{index - 1}")],
            Usage(search_rounds=1),
        )


class ProgressingFetcher:
    def __init__(self, client: ProgressingSearchClient) -> None:
        self.client = client

    async def fetch_many(self, sources, max_pages):
        return [
            {
                "url": source.url,
                "title": source.title,
                "text": CALIBRATION_EVIDENCE[int(source.url.rsplit("/", 1)[-1])],
            }
            for source in sources[:max_pages]
            if source.url in self.client.query_by_url
        ]


class RepeatingEvidenceClient:
    """每次都返回同一篇转载原文，用于触发停滞收尾。"""

    def __init__(self) -> None:
        self.queries: list[str] = []
        self.planner_calls = 0

    async def generate(self, messages, **kwargs):
        user_message = next(message["content"] for message in messages if message["role"] == "user")
        if not kwargs.get("enable_search"):
            self.planner_calls += 1
            index = len(self.queries)
            if index < 8:
                return (
                    json.dumps(
                        {
                            "action": "search",
                            "query": [
                                "某技术的官方定义",
                                "某技术的权威解释",
                                "某技术的标准定义",
                                "某技术的准确含义",
                                "某技术的来源说明",
                                "某技术的官方出处",
                                "某技术的百科介绍",
                                "某技术的学术释义",
                            ][index],
                            "reason": "字幕中的具体事实",
                            "unit_ids": ["u1"],
                        },
                        ensure_ascii=False,
                    ),
                    [],
                    Usage(),
                )
            return '{"action":"stop","stop_reason":"同一转载原文没有新增证据"}', [], Usage()
        self.queries.append(user_message.split("精确查询：", 1)[-1].split("\n", 1)[0].strip())
        return (
            '{"status":"verified","summary":"字幕中的待核实主张：同一转载原文","correction":"",'
            '"confidence":"high"}',
            [SearchSource("转载来源", "https://reprint.example/same")],
            Usage(search_rounds=1),
        )


class SameQueryFetcher:
    async def fetch_many(self, sources, max_pages):
        return [
            {"url": source.url, "text": "完全相同的转载正文，没有新增相关证据。"}
            for source in sources[:max_pages]
        ]


def _analysis(queries: list[str], *, claim_type: str = "external_fact") -> Analysis:
    analysis = Analysis(
        proposed_title="联网核实回归",
        category="待归类",
        content_type="知识讲解",
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="claim",
                text="Quantum sensor calibration",
                claim_type=claim_type,
                verification_required=claim_type in {"external_fact", "general_claim"},
            )
        ],
        verification_queries=[
            {"query": query, "reason": "字幕中的具体事实", "unit_ids": ["u1"]}
            for query in queries
        ],
    )

    align_analysis_sources(analysis, TranscriptionResult.from_text(analysis.content_units[0].text))
    return analysis


@pytest.mark.asyncio
async def test_research_can_continue_past_six_rounds_when_each_round_adds_evidence() -> None:
    queries = [f"独立核实方向 {index}" for index in range(8)]
    client = ProgressingSearchClient()
    usage = Usage()

    outcome = await research_evidence(
        _analysis(queries),
        client,
        ProgressingFetcher(client),
        _progress,
        usage,
        control=ResearchControl(provider="bailian"),
    )

    assert len(client.queries) == 8
    assert len(outcome.evidence) == 8
    # 搜索摘要和 URL 不是已读正文；verified 只能由后续正文 quote 证成。
    assert all(item.status == "unresolved" for item in outcome.evidence)
    assert len({source.url for item in outcome.evidence for source in item.sources}) == 8
    assert usage.search_rounds == 8
    assert usage.research_state["search_count"] == 8
    assert usage.research_state["status"] == "completed"


@pytest.mark.asyncio
async def test_english_keyword_summaries_do_not_reset_stall() -> None:
    queries = [f"quantum entanglement mechanism {index}" for index in range(7)]

    class EnglishKeywordClient:
        def __init__(self) -> None:
            self.planner_calls = 0
            self.search_queries: list[str] = []

        async def generate(self, messages, **kwargs):
            if kwargs.get("enable_search"):
                user_message = next(
                    message["content"] for message in messages if message["role"] == "user"
                )
                query = user_message.split("精确查询：", 1)[-1].split("\n", 1)[0].strip()
                self.search_queries.append(query)
                index = len(self.search_queries)
                return (
                    json.dumps(
                        {
                            "status": "unresolved",
                            "summary": (
                                "Quantum entanglement 的公开来源在本轮提供一条"
                                f"独立相关 finding {index}。"
                            ),
                            "correction": "",
                            "confidence": "low",
                        },
                        ensure_ascii=False,
                    ),
                    [SearchSource(f"English source {index}", f"https://english.example/{index}")],
                    Usage(search_rounds=1),
                )
            self.planner_calls += 1
            if self.planner_calls <= len(queries):
                return (
                    json.dumps(
                        {
                            "action": "search",
                            "query": queries[self.planner_calls - 1],
                            "reason": "verify the external mechanism",
                            "unit_ids": ["u1"],
                        },
                        ensure_ascii=False,
                    ),
                    [],
                    Usage(),
                )
            return '{"action":"stop","stop_reason":"七轮均有新的相关英文摘要"}', [], Usage()

    analysis = Analysis(
        proposed_title="英文关键词研究",
        category="待归类",
        content_type="知识讲解",
        content_units=[
            ContentUnit(
                "u1",
                "claim",
                "The experiment studies quantum entanglement.",
                claim_type="external_fact",
                verification_required=True,
            )
        ],
        verification_queries=[
            {"query": query, "reason": "verify the external mechanism", "unit_ids": ["u1"]}
            for query in queries
        ],
    )
    align_analysis_sources(analysis, TranscriptionResult.from_text(analysis.content_units[0].text))
    client = EnglishKeywordClient()
    usage = Usage()

    outcome = await asyncio.wait_for(
        research_evidence(
            analysis,
            client,
            NoOpFetcher(),
            _progress,
            usage,
            control=ResearchControl(provider="bailian"),
        ),
        timeout=2,
    )

    assert len(outcome.evidence) == 4
    assert client.search_queries == queries[:4]
    assert usage.research_state["search_count"] == 4
    assert usage.research_state["status"] == "stopped"
    assert all(
        not item["progressed"]
        for item in usage.research_state["actions"]
        if item.get("type") == "search"
    )


@pytest.mark.asyncio
async def test_synonym_searches_stop_after_repeated_no_progress() -> None:
    queries = [
        "某技术的官方定义",
        "某技术的权威解释",
        "某技术的标准定义",
        "某技术的准确含义",
        "某技术的来源说明",
        "某技术的官方出处",
        "某技术的百科介绍",
        "某技术的学术释义",
    ]
    client = RepeatingEvidenceClient()
    usage = Usage()

    outcome = await research_evidence(
        _analysis(queries),
        client,
        SameQueryFetcher(),
        _progress,
        usage,
        control=ResearchControl(provider="bailian"),
    )

    state = usage.research_state
    assert len(client.queries) < len(queries), "同一转载原文不得把同义查询跑完"
    assert outcome.evidence
    assert state["status"] in {"completed", "stopped"}
    assert state.get("stop_reason"), "停滞收尾必须留下可解释原因"
    actions = json.dumps(
        {"actions": state.get("actions", []), "stop_reason": state.get("stop_reason", "")},
        ensure_ascii=False,
    )
    assert any(word in actions for word in ("无进展", "停滞", "缺口", "换", "结束"))


@pytest.mark.asyncio
async def test_identical_query_reuses_cached_evidence() -> None:
    client = ProgressingSearchClient()
    usage = Usage()

    class IdenticalPlanner(ProgressingSearchClient):
        async def generate(self, messages, **kwargs):
            if not kwargs.get("enable_search"):
                self.planner_calls += 1
                if self.planner_calls <= 2:
                    return '{"action":"search","query":"同一个查询","reason":"具体事实","unit_ids":["u1"]}', [], Usage()
                return '{"action":"stop","stop_reason":"已有缓存证据"}', [], Usage()
            return await super().generate(messages, **kwargs)

    client = IdenticalPlanner()
    outcome = await research_evidence(
        _analysis(["同一个查询", "同一个查询"]),
        client,
        NoOpFetcher(),
        _progress,
        usage,
        control=ResearchControl(provider="bailian"),
    )

    assert client.queries == ["同一个查询"]
    assert len(outcome.evidence) == 1
    assert "同一个查询" in usage.research_state.get("query_cache", {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text", ["我每天吃 5 个鸡蛋", "我每天吃 5 个鸡蛋，我每晚跑 3 公里", "我不喝咖啡", "I eat 5 eggs every day"]
)
async def test_misclassified_aligned_personal_account_is_not_searched(text: str) -> None:
    client = ProgressingSearchClient()
    usage = Usage()
    analysis = Analysis(
        "联网核实回归", "待归类", "经验复盘",
        content_units=[ContentUnit("u1", "number", text, verification_required=True, claim_type="external_fact")],
        verification_queries=[{"query": "每天吃 5 个鸡蛋", "unit_ids": ["u1"]}],
    )
    assert align_analysis_sources(analysis, TranscriptionResult.from_text(text)) == []

    outcome = await research_evidence(
        analysis, client, NoOpFetcher(), _progress, usage, control=ResearchControl(provider="bailian")
    )

    assert client.queries == []
    assert outcome.evidence == []
    assert usage.research_state["search_count"] == 0


@pytest.mark.asyncio
async def test_personal_account_is_attributed_without_search_or_warning() -> None:
    client = ProgressingSearchClient()
    usage = Usage()
    analysis = _analysis([], claim_type="personal_account")
    analysis.content_units[0].text = "我读过 300 本书"
    analysis.content_units[0].verification_required = True

    outcome = await research_evidence(
        analysis,
        client,
        NoOpFetcher(),
        _progress,
        usage,
        control=ResearchControl(provider="bailian"),
    )

    assert client.queries == []
    assert outcome.evidence == []
    assert usage.research_state["search_count"] == 0
    assert usage.research_state["status"] == "completed"

    personal_evidence = Evidence(
        query="我读过 300 本书",
        reason="作者自述",
        summary="未检索",
        status="unresolved",
        critical=True,
        unit_ids=["u1"],
    )
    assert unverified_claim_texts(analysis, [personal_evidence]) == []
