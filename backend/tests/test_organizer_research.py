import json
from dataclasses import asdict

import httpx
import pytest

from app import organizer_research
from app.config import settings
from app.dashscope_client import DashScopeClient, DashScopeError
from app.models import (
    Analysis,
    ContentUnit,
    Evidence,
    SearchSource,
    TranscriptSegment,
    TranscriptionResult,
    Usage,
)
from app.checkpoints import load_research_checkpoint, save_research_checkpoint
from app.organizer_protocols import (
    EVIDENCE_PROMPT_QUOTES_PER_ITEM,
    JsonObjectError,
    align_analysis_sources,
    evidence_prompt_items,
)
from app.organizer_research import (
    ResearchControl,
    ResearchPaused,
    _parse_tool_decision,
    _query_source_text,
    limit_sources,
    research_evidence,
    select_sources,
)
from app.search_tools import (
    ResearchLedger,
    is_public_https_url,
    normalize_url,
    relevant_text,
    unique_by_url,
    url_identity,
)
from tests.fakes import calibration_analysis as _analysis, idle_progress as _progress


@pytest.mark.asyncio
async def test_restored_research_evidence_is_kept_without_refetching_pages() -> None:
    source_a = SearchSource("来源 A", "https://official.example/a")
    source_b = SearchSource("来源 B", "https://official.example/b")
    evidence = [
        Evidence(
            query="查询 A",
            reason="原因 A",
            summary="已确认 A",
            sources=[source_a],
            fetched_excerpts=[{"url": source_a.url, "text": "摘录 A"}],
            status="verified",
            confidence="high",
            attempts=1,
            unit_ids=["u1"],
        ),
        Evidence(
            query="查询 B",
            reason="原因 B",
            summary="已确认 B",
            sources=[source_b],
            status="verified",
            confidence="high",
            attempts=1,
            unit_ids=["u2"],
        ),
    ]
    analysis = Analysis(
        proposed_title="部分恢复",
        category="Java",
        content_type="观点型",
        verification_queries=[
            {"query": "查询 A", "reason": "原因 A", "critical": False, "unit_ids": ["u1"]},
            {"query": "查询 B", "reason": "原因 B", "critical": False, "unit_ids": ["u2"]},
        ],
    )

    class StopPlanner:
        calls = 0

        async def generate(self, *_args, **_kwargs):
            type(self).calls += 1
            return '{"action":"stop","stop_reason":"恢复证据已保留"}', [], Usage()

    class Fetcher:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        async def fetch_many(self, sources, max_pages):
            self.calls.append([source.url for source in sources])
            raise AssertionError("已恢复的证据不应重新抓取网页")

    fetcher = Fetcher()

    async def progress(*_args, **_kwargs):
        return None

    outcome = await research_evidence(
        analysis,
        StopPlanner(),
        fetcher,
        progress,
        Usage(search_rounds=2),
        initial_search_attempts=2,
        initial_evidence=evidence,
        control=ResearchControl(provider="bailian"),
    )

    assert StopPlanner.calls <= 1
    assert fetcher.calls == []
    assert outcome.search_attempts == 2
    assert outcome.evidence[0].fetched_excerpts == [
        {"url": source_a.url, "text": "摘录 A"}
    ]
    assert outcome.evidence[1].fetched_excerpts == []

def test_sources_are_deduplicated_and_limited_per_query() -> None:
    sources = [SearchSource(title=str(i), url=f"https://example.com/{i}") for i in range(8)]
    sources.insert(0, SearchSource(title="不安全", url="http://example.com/plaintext"))
    sources.append(SearchSource(title="重复", url="https://example.com/0"))
    limited = limit_sources(sources)
    assert len(limited) == settings.max_search_sources_per_round == 4
    assert all(source.url.startswith("https://") for source in limited)

def test_total_sources_are_balanced_across_queries_even_when_results_overlap() -> None:
    a = SearchSource("A", "https://example.com/a")
    b = SearchSource("B", "https://example.com/b")
    c = SearchSource("C", "https://example.com/c")
    d = SearchSource("D", "https://example.com/d")
    evidence = [
        Evidence("q1", "r1", "s1", sources=[a, b, c]),
        Evidence("q2", "r2", "s2", sources=[b, a, d]),
    ]
    selected = select_sources(evidence)
    assert [source.url for source in selected] == [a.url, b.url, c.url, d.url]

def test_https_url_identity_dedupes_host_case_and_rejects_loopback() -> None:
    mixed = [
        SearchSource("A", "https://Example.com/path"),
        SearchSource("a-dup", "https://example.com/path"),
        SearchSource("loop", "https://127.0.0.1/secret"),
        SearchSource("plain", "http://example.com/insecure"),
        SearchSource("B", "https://example.com/other"),
    ]
    limited = limit_sources(mixed)
    assert [source.url for source in limited] == [
        "https://Example.com/path",
        "https://example.com/other",
    ]


def test_url_identity_ignores_surrounding_whitespace() -> None:
    assert url_identity(" https://Example.com/a#x ") == "https://example.com/a"
    assert url_identity(" not a url ") == "not a url"
    assert unique_by_url([" ", "\t", "ftp://x", " ftp://x "]) == ["ftp://x"]
    ledger = ResearchLedger({})
    ledger.store_page(" ftp://x ", "t", "正文")
    assert ledger.cached_page("ftp://x") is not None


@pytest.mark.asyncio
async def test_bailian_search_uses_one_summary_and_omits_empty_hits() -> None:
    from app.organizer_research import _SEARCH_SUMMARY_MAX_TOKENS, _execute_search

    captured = {}

    class Client:
        async def generate(self, messages, **kwargs):
            captured["max_tokens"] = kwargs.get("max_tokens")
            captured["system"] = messages[0]["content"]
            return (
                '{"status":"verified","summary":"两份官方文档都提到校准条件","correction":"","confidence":"high"}',
                [
                    SearchSource("官方 A", "https://official.example/a"),
                    SearchSource("官方 B", "https://official.example/b"),
                ],
                Usage(),
            )

    items, _usage, summary = await _execute_search("bailian", Client(), "校准条件")
    assert captured["max_tokens"] == _SEARCH_SUMMARY_MAX_TOKENS
    assert "不要判断核实结论" in captured["system"]
    assert summary == "两份官方文档都提到校准条件"
    assert [item["url"] for item in items] == [
        "https://official.example/a",
        "https://official.example/b",
    ]
    assert all(item["snippet"] == "" for item in items)
    assert all("status" not in item for item in items)

    class EmptyClient:
        async def generate(self, *_args, **_kwargs):
            return "模型写了一大段没有来源的核实结论。" * 8, [], Usage()

    items, _usage, summary = await _execute_search("bailian", EmptyClient(), "校准条件")
    assert items == []
    assert summary == "没有可追溯来源。"
    assert "核实结论" not in summary


@pytest.mark.asyncio
async def test_planner_batches_reads_and_stops_when_all_verified() -> None:
    import json

    from app.models import ContentUnit, TranscriptionResult
    from app.organizer_protocols import align_analysis_sources
    from app.organizer_research import _SEARCH_SUMMARY_MAX_TOKENS

    url_a = "https://official.example/a"
    url_b = "https://official.example/b"
    quote_a = "Quantum sensor calibration requires vacuum isolation for accurate measurements."
    quote_b = "Quantum sensor calibration also records residual gas pressure during the sweep."

    class Client:
        def __init__(self) -> None:
            self.planner_calls = 0
            self.search_calls = 0
            self.payloads: list[str] = []

        async def generate(self, messages, **kwargs):
            if kwargs.get("enable_search"):
                self.search_calls += 1
                assert kwargs.get("max_tokens") == _SEARCH_SUMMARY_MAX_TOKENS
                return (
                    "官方页分别讨论真空隔离与残余气体。",
                    [SearchSource("A", url_a), SearchSource("B", url_b)],
                    Usage(search_rounds=1),
                )
            self.planner_calls += 1
            self.payloads.append(messages[1]["content"])
            if self.planner_calls == 1:
                return (
                    json.dumps(
                        {
                            "actions": [
                                {
                                    "action": "search",
                                    "query": "校准条件",
                                    "unit_ids": ["u1"],
                                },
                                {"action": "read_page", "url": url_a, "unit_ids": ["u1"]},
                                {"action": "read_page", "url": url_b, "unit_ids": ["u1"]},
                            ]
                        }
                    ),
                    [],
                    Usage(),
                )
            if self.planner_calls == 2:
                return (
                    json.dumps(
                        {
                            "action": "update_evidence",
                            "evidence": [
                                {
                                    "query": "校准条件",
                                    "unit_ids": ["u1"],
                                    "source_urls": [url_a],
                                    "status": "unresolved",
                                    "summary": "仍需对照第二页",
                                }
                            ],
                        }
                    ),
                    [],
                    Usage(),
                )
            return (
                json.dumps(
                    {
                        "action": "update_evidence",
                        "evidence": [
                            {
                                "query": "校准条件",
                                "unit_ids": ["u1"],
                                "source_urls": [url_a, url_b],
                                "status": "verified",
                                "quote": quote_a,
                            }
                        ],
                    }
                ),
                [],
                Usage(),
            )

    class Fetcher:
        def __init__(self) -> None:
            self.batches: list[list[str]] = []

        async def fetch_many(self, sources, max_pages):
            urls = [source.url for source in sources[:max_pages]]
            self.batches.append(urls)
            pages = {
                url_a: quote_a + " Contact the lab for scheduling.",
                url_b: quote_b + " See the appendix for detector maps.",
            }
            return [{"url": url, "title": url, "text": pages[url]} for url in urls]

    analysis = Analysis(
        proposed_title="校准",
        category="待归类",
        content_type="知识型",
        content_units=[
            ContentUnit(
                "u1",
                "claim",
                "Quantum sensor calibration",
                verification_required=True,
                claim_type="external_fact",
            )
        ],
        verification_queries=[{"query": "校准条件", "unit_ids": ["u1"]}],
    )
    align_analysis_sources(analysis, TranscriptionResult.from_text("Quantum sensor calibration"))
    client = Client()
    fetcher = Fetcher()
    usage = Usage()

    async def progress(*_args, **_kwargs):
        return None

    outcome = await research_evidence(
        analysis,
        client,
        fetcher,
        progress,
        usage,
        control=ResearchControl(provider="bailian"),
    )
    assert client.search_calls == 1
    assert client.planner_calls == 3
    assert fetcher.batches and set(fetcher.batches[0]) == {url_a, url_b}
    assert outcome.evidence[0].status == "verified"
    assert usage.research_state["status"] == "completed"
    after_read = len(client.payloads[1])
    after_repeat = len(client.payloads[2])
    assert after_read > len(client.payloads[0])
    assert after_repeat < after_read
    assert client.payloads[2].count(quote_a) == 0


@pytest.mark.asyncio
async def test_top_level_evidence_beside_actions_array_is_recorded() -> None:
    url = "https://official.example/a"
    quote = "Quantum sensor calibration requires vacuum isolation for accurate measurements."

    class Client:
        planner_calls = 0

        async def generate(self, messages, **kwargs):
            if kwargs.get("enable_search"):
                return "官方页讨论真空隔离。", [SearchSource("A", url)], Usage(search_rounds=1)
            self.planner_calls += 1
            if self.planner_calls == 1:
                reply = {
                    "actions": [
                        {"action": "search", "query": "校准条件", "unit_ids": ["u1"]},
                        {"action": "read_page", "url": url, "unit_ids": ["u1"]},
                    ]
                }
            else:
                # Evidence beside the actions array, not inside the stop item.
                reply = {
                    "actions": [{"action": "stop", "stop_reason": "证据已够"}],
                    "evidence": [
                        {
                            "query": "校准条件",
                            "unit_ids": ["u1"],
                            "source_urls": [url],
                            "status": "verified",
                            "quote": quote,
                        }
                    ],
                }
            return json.dumps(reply), [], Usage()

    class Fetcher:
        async def fetch_many(self, sources, max_pages):
            return [{"url": source.url, "title": source.url, "text": quote} for source in sources[:max_pages]]

    analysis = Analysis(
        proposed_title="校准",
        category="待归类",
        content_type="知识型",
        content_units=[
            ContentUnit(
                "u1",
                "claim",
                "Quantum sensor calibration",
                verification_required=True,
                claim_type="external_fact",
            )
        ],
        verification_queries=[{"query": "校准条件", "unit_ids": ["u1"]}],
    )
    align_analysis_sources(analysis, TranscriptionResult.from_text("Quantum sensor calibration"))
    client = Client()

    async def progress(*_args, **_kwargs):
        return None

    outcome = await research_evidence(
        analysis, client, Fetcher(), progress, Usage(), control=ResearchControl(provider="bailian")
    )
    assert client.planner_calls == 2
    assert outcome.evidence[0].status == "verified"


def test_top_level_evidence_is_one_uncapped_update_before_stop_and_not_duplicated() -> None:
    carried = {"query": "q1", "unit_ids": ["u1"], "status": "unresolved"}
    extra = {"query": "q2", "unit_ids": ["u1"], "status": "unresolved"}
    actions = [
        {"action": "search", "query": "q3", "unit_ids": ["u1"]},
        {"action": "update_evidence", "evidence": [carried]},
        {"action": "stop", "stop_reason": "够了"},
    ]
    parsed = _parse_tool_decision(json.dumps({"actions": actions, "evidence": [carried, extra]}))
    assert [item["action"] for item in parsed] == ["search", "update_evidence", "update_evidence", "stop"]
    assert parsed[1]["evidence"] == [carried]
    assert parsed[2]["evidence"] == [extra]

    parsed = _parse_tool_decision(json.dumps({"actions": actions, "evidence": [carried]}))
    assert [item["action"] for item in parsed] == ["search", "update_evidence", "stop"]


@pytest.mark.asyncio
async def test_truncated_page_reread_recovers_quote(monkeypatch) -> None:
    import json

    from app.models import ContentUnit, TranscriptionResult
    from app.organizer_protocols import align_analysis_sources

    url = "https://official.example/long"
    hidden = "Quantum sensor calibration requires an evacuated chamber to suppress collisions between trapped atoms and residual gas molecules"

    class Client:
        planner_calls = 0

        async def generate(self, _messages, **kwargs):
            if kwargs.get("enable_search"):
                return "摘要", [SearchSource("长页", url)], Usage(search_rounds=1)
            self.planner_calls += 1
            if self.planner_calls == 1:
                return (
                    json.dumps(
                        {
                            "actions": [
                                {"action": "search", "query": "校准条件", "unit_ids": ["u1"]},
                                {"action": "read_page", "url": url, "unit_ids": ["u1"]},
                            ]
                        }
                    ),
                    [],
                    Usage(),
                )
            return (
                json.dumps(
                    {
                        "action": "update_evidence",
                        "evidence": [
                            {
                                "query": "校准条件",
                                "unit_ids": ["u1"],
                                "source_urls": [url],
                                "status": "verified",
                                "quote": hidden,
                            }
                        ],
                    }
                ),
                [],
                Usage(),
            )

    class Fetcher:
        def __init__(self) -> None:
            self.page_calls = 0

        async def fetch_many(self, sources, max_pages):
            return [
                {
                    "url": sources[0].url,
                    "title": "长页",
                    "text": "前言导航页脚。" * 20,
                    "truncated": "1",
                }
            ]

        async def fetch_page(self, target, *, max_chars=None):
            self.page_calls += 1
            prefix = "前言导航页脚。" * 20
            text = prefix + hidden if max_chars and max_chars > 100 else prefix
            return {
                "url": target,
                "title": "长页",
                "text": text[: max_chars or 80],
                "truncated": "1" if len(text) > (max_chars or 80) else "",
            }

    analysis = Analysis(
        proposed_title="校准",
        category="待归类",
        content_type="知识型",
        content_units=[
            ContentUnit(
                "u1",
                "claim",
                "Quantum sensor calibration",
                verification_required=True,
                claim_type="external_fact",
            )
        ],
        verification_queries=[{"query": "校准条件", "unit_ids": ["u1"]}],
    )
    align_analysis_sources(analysis, TranscriptionResult.from_text("Quantum sensor calibration"))
    fetcher = Fetcher()
    usage = Usage()

    async def progress(*_args, **_kwargs):
        return None

    outcome = await research_evidence(
        analysis,
        Client(),
        fetcher,
        progress,
        usage,
        control=ResearchControl(provider="bailian"),
    )
    assert fetcher.page_calls >= 1
    assert outcome.evidence[0].status == "verified"
    assert usage.research_state.get("page_rereads", 0) >= 1


@pytest.mark.parametrize("url", ["https://[", "https://example.com:bad", "https://example.com:99999"])
def test_malformed_read_urls_are_invalid_instead_of_raising(url):
    assert not is_public_https_url(url)
    assert not normalize_url(url)

def test_exact_search_sources_and_https_safe_equivalence_survive_restore():
    url = "https://www.example.com:8443/report?from=2025&x=1"
    ledger = ResearchLedger({
        "query_cache": {"q": {"items": [{"url": url, "snippet": "搜索结果"}]}},
    })
    assert ledger.is_allowed(url)
    assert not ledger.is_allowed("https://example.com/report")
    assert normalize_url("https://EXAMPLE.com:443#part") == "https://example.com/"
    assert normalize_url("https://example.com/a/") != normalize_url("https://example.com/a")

def test_cross_segment_alignment_repairs_ids_and_ignores_model_source_text():
    transcript = TranscriptionResult("无关的聚合文本", [
        TranscriptSegment("s1", 0, 1, "量子传感器需要校准，"),
        TranscriptSegment("s2", 1, 2, "测量误差为 1.5%。"),
    ])
    analysis = _analysis("量子传感器需要校准 测量误差为1.5%")
    analysis.content_units[0].source_segment_ids = ["invented"]
    assert align_analysis_sources(analysis, transcript) == []
    unit = analysis.content_units[0]
    assert unit.source_segment_ids == ["s1", "s2"]
    assert unit.text == "量子传感器需要校准，\n测量误差为 1.5%"
    analysis.verification_queries[0]["source_text"] = "模型后来又覆盖原句"
    assert _query_source_text(analysis, "校准条件", ["u1"]) == unit.text
    # Restored serialized validation is untrusted until the transcript is checked again.
    restored = Analysis.from_dict(asdict(analysis))
    assert not restored.content_units[0].validated_source_text
    assert align_analysis_sources(restored, transcript) == []
    restored.content_units[0].text = "测量误差为15%"
    assert align_analysis_sources(restored, transcript) == ["u1"]
    assert not _query_source_text(restored, "校准条件", ["u1"])
    assert restored.content_units[0].text == "测量误差为15%"  # No silent deletion.

def _rewritten_segment_case() -> tuple[Analysis, TranscriptionResult, str]:
    segments = [
        TranscriptSegment("s1", 0, 1, "这个服务会保留重复重复，"),
        TranscriptSegment("s2", 1, 2, "IP"),
        TranscriptSegment("s3", 2, 3, "地址编号是 100，"),
        TranscriptSegment("s4", 3, 4, "请按原文核实。"),
    ]
    literal = "\n".join(segment.text for segment in segments)
    transcript = TranscriptionResult(literal, segments)
    analysis = Analysis(
        proposed_title="原句恢复",
        category="待归类",
        content_type="知识型",
        content_units=[
            ContentUnit(
                "u1",
                "claim",
                "这个服务会保留重复，IP地址编号是 1000，请按原文核实。",
                source_segment_ids=["<s1>", "<s2>", "<s3>", "<s4>"],
                importance="core",
                verification_required=False,
                claim_type="external_fact",
            )
        ],
        verification_queries=[
            {
                "query": "IP 地址编号",
                "reason": "数字与专名",
                "unit_ids": ["u1"],
                "source_text": "模型改写后的数字 1000",
            }
        ],
    )
    return analysis, transcript, literal

def test_new_analysis_recovers_literal_repeated_ip_break_and_digits() -> None:
    analysis, transcript, literal = _rewritten_segment_case()

    assert align_analysis_sources(analysis, transcript, recover_segments=True) == []
    unit = analysis.content_units[0]
    assert unit.source_segment_ids == ["s1", "s2", "s3", "s4"]
    assert unit.validated_source_text == literal
    assert unit.text == literal
    assert "重复重复" in unit.text and "IP\n地址" in unit.text
    assert "1000" not in unit.text and "100" in unit.text
    assert unit.verification_required
    assert analysis.verification_queries == []

@pytest.mark.parametrize("source_ids", [["<s1>", "<s3>"], ["<s1>", "<s9>"]])
def test_new_analysis_recovery_rejects_noncontiguous_or_unknown_segment_ids(source_ids) -> None:
    analysis, transcript, _literal = _rewritten_segment_case()
    analysis.content_units[0].source_segment_ids = source_ids

    assert align_analysis_sources(analysis, transcript, recover_segments=True) == ["u1"]
    assert not analysis.content_units[0].validated_source_text

def test_restored_analysis_requires_exact_literal_alignment() -> None:
    analysis, transcript, _literal = _rewritten_segment_case()

    assert align_analysis_sources(analysis, transcript) == ["u1"]
    assert not analysis.content_units[0].validated_source_text

@pytest.mark.asyncio
async def test_recovered_query_is_replanned_from_the_same_unit() -> None:
    analysis, transcript, literal = _rewritten_segment_case()
    assert align_analysis_sources(analysis, transcript, recover_segments=True) == []

    class PlannerClient:
        def __init__(self) -> None:
            self.payloads: list[dict] = []

        async def generate(self, messages, **kwargs):
            assert kwargs.get("enable_search") is False
            marker = "当前检索账本（不含分类或 Vault 索引）：\n"
            payload = json.loads(messages[1]["content"].split(marker, 1)[1].split("\n", 1)[0])
            self.payloads.append(payload)
            return '{"action":"stop","stop_reason":"恢复原句后重新规划"}', [], Usage()

    client = PlannerClient()
    usage = Usage()
    outcome = await research_evidence(
        analysis,
        client,
        object(),
        _progress,
        usage,
        control=ResearchControl(provider="bailian"),
    )

    assert outcome.evidence == []
    assert client.payloads[0]["open_items"] == ["u1"]
    assert client.payloads[0]["content_units"][0]["unit_id"] == "u1"
    assert client.payloads[0]["content_units"][0]["text"] == literal
    assert client.payloads[0]["content_units"][0]["verification_required"] is True

def _bilingual_analysis() -> Analysis:
    analysis = Analysis(
        proposed_title="量子传感器校准",
        category="待归类",
        content_type="知识型",
        tags=["量子传感器", "校准", "实验"],
        content_units=[
            ContentUnit(
                "u1",
                "claim",
                "量子传感器需要真空隔离",
                importance="core",
                verification_required=True,
                claim_type="external_fact",
            )
        ],
        verification_queries=[
            {
                "query": "quantum sensor vacuum isolation",
                "reason": "外部事实",
                "unit_ids": ["u1"],
                "source_text": "量子传感器需要真空隔离",
            }
        ],
    )
    align_analysis_sources(
        analysis,
        TranscriptionResult.from_text("量子传感器需要真空隔离。"),
    )
    return analysis

@pytest.mark.asyncio
async def test_bilingual_original_allows_english_page_quote_and_progress() -> None:
    analysis = _bilingual_analysis()
    url = "https://official.example/quantum-calibration"
    quote = "Quantum sensors require vacuum isolation for accurate calibration."

    class Client:
        planner_calls = 0

        async def generate(self, _messages, **kwargs):
            if kwargs.get("enable_search"):
                return (
                    '{"status":"unresolved","summary":"官方页面待读取",'
                    '"correction":"","confidence":"low"}',
                    [SearchSource("Official calibration guide", url)],
                    Usage(search_rounds=1),
                )
            self.planner_calls += 1
            if self.planner_calls == 1:
                return (
                    '{"action":"search","query":"quantum sensor vacuum isolation",'
                    '"reason":"外部事实","unit_ids":["u1"]}',
                    [],
                    Usage(),
                )
            if self.planner_calls == 2:
                return (
                    json.dumps(
                        {
                            "action": "read_page",
                            "url": url,
                            "reason": "读取官方正文",
                            "unit_ids": ["u1"],
                        }
                    ),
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
                                    "query": "quantum sensor vacuum isolation",
                                    "reason": "外部事实",
                                    "summary": "官方正文支持该条件",
                                    "status": "verified",
                                    "confidence": "high",
                                    "unit_ids": ["u1"],
                                    "source_urls": [url],
                                    "quote": quote,
                                }
                            ],
                        }
                    ),
                    [],
                    Usage(),
                )
            return '{"action":"stop","stop_reason":"已取得官方原文"}', [], Usage()

    class Fetcher:
        async def fetch_many(self, _sources, _max_pages):
            return [
                {
                    "url": url,
                    "title": "Official calibration guide",
                    "text": (
                        "This official guide states: "
                        + quote
                        + " Contact the publisher for updates."
                    ),
                }
            ]

    usage = Usage()
    outcome = await research_evidence(
        analysis,
        Client(),
        Fetcher(),
        _progress,
        usage,
        control=ResearchControl(provider="bailian"),
    )

    assert analysis.content_units[0].validated_source_text == "量子传感器需要真空隔离"
    assert analysis.verification_queries[0]["source_text"] == "量子传感器需要真空隔离"
    assert outcome.evidence[0].unit_ids == ["u1"]
    assert outcome.evidence[0].status == "verified"
    assert [
        item["progressed"]
        for item in usage.research_state["actions"]
        if item.get("type") in {"read_page", "update_evidence"}
    ] == [True, True]

def _located_quote_case() -> tuple[Analysis, ResearchLedger, str]:
    analysis = Analysis(
        "标题", "待归类", "知识讲解",
        content_units=[
            ContentUnit("u1", "number", "这项技术准确率为 99%", verification_required=True, claim_type="external_fact")
        ],
        verification_queries=[{"query": "q", "unit_ids": ["u1"]}],
    )
    assert align_analysis_sources(analysis, TranscriptionResult.from_text("这项技术准确率为 99%")) == []
    url = "https://a.example/doc"
    ledger = ResearchLedger()
    ledger.store_query("q", [{"url": url, "title": "来源", "snippet": ""}])
    ledger.store_page(
        url,
        "来源",
        "目录和导航内容。" * 200 + "权威正文明确说这项技术准确率为 80%。" + "其它段落说明测试条件。" * 20
        + "第二份报告也写明这项技术准确率只有 80%。",
    )
    return analysis, ledger, url


def _conflict(url: str, quote: str) -> dict:
    return {"query": "q", "unit_ids": ["u1"], "source_urls": [url], "quote": quote, "status": "conflicted"}


@pytest.mark.parametrize("one_update", [False, True])
def test_located_mid_page_quotes_reach_render_and_review(tmp_path, one_update: bool) -> None:
    analysis, ledger, url = _located_quote_case()
    first, second = "权威正文明确说这项技术准确率为 80%。", "第二份报告也写明这项技术准确率只有 80%。"
    evidence: list[Evidence] = []
    # A page read for this query attaches its excerpt before any finding cites it.
    evidence.append(Evidence("q", "核实", "", sources=[SearchSource("来源", url)], unit_ids=["u1"]))
    organizer_research._attach_excerpt(evidence, ledger.cached_page(url))

    if one_update:
        update = {**_conflict(url, first), "quotes": [first, second]}
        organizer_research._apply_evidence_updates(analysis, evidence, [update], ledger)
    else:
        organizer_research._apply_evidence_updates(analysis, evidence, [_conflict(url, first)], ledger)
        organizer_research._apply_evidence_updates(analysis, evidence, [_conflict(url, second)], ledger)

    assert evidence[0].status == "conflicted"
    delivered = [row["quote"] for row in evidence_prompt_items(evidence)[0]["quotes"]]
    assert delivered == [first, second]
    assert len(delivered) == EVIDENCE_PROMPT_QUOTES_PER_ITEM

    path = tmp_path / "research.json"
    save_research_checkpoint(path, "这项技术准确率为 99%", analysis, evidence, Usage())
    restored = load_research_checkpoint(path, "这项技术准确率为 99%")
    assert restored is not None
    assert [row["quote"] for row in evidence_prompt_items(restored[1])[0]["quotes"]] == delivered


def test_unrelated_english_footer_quote_does_not_count_as_progress() -> None:
    analysis = _bilingual_analysis()
    url = "https://official.example/footer"
    query = "quantum sensor vacuum isolation"
    ledger = ResearchLedger()
    ledger.store_query(
        query,
        [{"title": "Official page", "url": url, "snippet": "Official calibration guide"}],
    )
    ledger.store_page(
        url,
        "Official page",
        "Contact the publisher for weather forecasts, newsletters, and account support.",
    )
    evidence: list[Evidence] = []

    changed = organizer_research._apply_evidence_updates(
        analysis,
        evidence,
        [
            {
                "query": query,
                "reason": "外部事实",
                "summary": "页脚文本不支持该事实",
                "status": "verified",
                "confidence": "high",
                "unit_ids": ["u1"],
                "source_urls": [url],
                "quote": "Contact the publisher for weather forecasts, newsletters, and account support.",
            }
        ],
        ledger,
    )

    assert not changed
    assert not ledger.unit_passages

@pytest.mark.parametrize("action,bad", [
    ("search", {"unit_ids": 1}),
    ("read_page", {"url": {"url": "https://example.com"}}),
    ("search", {"unit_ids": [1]}),
    ("update_evidence", {"evidence": "bad"}),
    ("stop", {"evidence": ["bad"]}),
    ("stop", {"evidence": [{"unit_ids": 1}]}),
    ("update_evidence", {"evidence": [{"source_urls": "https://example.com"}]}),
    ("update_evidence", {"evidence": [{"source_urls": [{}]}]}),
    ("stop", {"evidence": [{"quote": {"text": "bad"}}]}),
    ("stop", {"evidence": [{"quotes": [1]}]}),
    ("update_evidence", {"evidence": [{"critical": "true"}]}),
])
def test_nested_tool_fields_reject_wrong_types(action, bad):
    with pytest.raises(JsonObjectError):
        _parse_tool_decision(json.dumps({"action": action, **bad}))

@pytest.mark.parametrize("corrected", [True, False])
@pytest.mark.asyncio
async def test_bad_stop_evidence_corrects_or_pauses_without_losing_existing_evidence(corrected):
    original = Evidence("已有疑点", "保留", "既有证据", unit_ids=["u1"])
    snapshots = []

    class Client:
        calls = 0

        async def generate(self, *_args, **_kwargs):
            self.calls += 1
            if corrected and self.calls == 2:
                return '{"action":"stop","stop_reason":"保留现有证据"}', [], Usage()
            return '{"action":"stop","stop_reason":"结束","evidence":[{"unit_ids":1}]}', [], Usage()

    async def progress(*_args):
        pass

    async def checkpoint(_analysis, evidence, _usage):
        snapshots.append(list(evidence))

    client = Client()
    call = research_evidence(
        _analysis(), client, object(), progress, Usage(), initial_evidence=[original],
        checkpoint=checkpoint, control=ResearchControl(provider="bailian"),
    )
    if corrected:
        outcome = await call
        assert outcome.evidence == [original]
    else:
        with pytest.raises(ResearchPaused, match="非法"):
            await call
    assert client.calls == 2
    assert snapshots[-1] == [original]

def test_progress_deduplicates_reprints_status_churn_and_footer_noise():
    ledger = ResearchLedger()
    quote = "Quantum sensor calibration requires an evacuated chamber to suppress collisions between trapped atoms and residual gas molecules"
    paraphrase = "For quantum sensor calibration, collisions between residual gas molecules and trapped atoms are suppressed using an evacuated chamber"
    assert ledger.ground_units(["u1"], quote)
    assert not ledger.ground_units(["u1"], paraphrase)
    assert not ledger.ground_units(["u1"], quote + " updated at 2026-09-11")
    assert ledger.ground_units(["u1"], quote, status="verified")
    assert not ledger.ground_units(["u1"], quote, status="conflicted")
    restored = ResearchLedger(ledger.to_state())
    assert not restored.ground_units(["u1"], paraphrase, status="verified")
    assert not relevant_text("Quantum computers appear in the site navigation and copyright footer", ["Quantum sensor calibration"])
    assert not relevant_text("这个页面主要介绍量子的入门课程和本站联系方式", ["量子传感器的校准条件"])

@pytest.mark.parametrize("first,second", [
    ("该项政策于2020-01-01正式生效并适用于全部地区", "该项政策于2025-01-01正式生效并适用于全部地区"),
    ("样本记录包含120个独立实验结果", "样本记录包含180个独立实验结果"),
    ("The reference cohort contains 120 participants", "The reference cohort contains 180 participants"),
    ("校准程序允许传感器在真空条件下连续运行", "校准程序不允许传感器在真空条件下连续运行"),
    ("Quantum sensor calibration requires vacuum isolation", "Quantum sensor calibration does not require vacuum isolation"),
])
def test_new_fact_dates_counts_and_negation_are_not_merged(first, second):
    ledger = ResearchLedger()
    assert ledger.ground_units(["u1"], first, status="verified")
    assert ledger.ground_units(["u1"], second, status="conflicted")
    assert not ledger.ground_units(["u1"], second, status="verified")

@pytest.mark.parametrize("new_information", [True, False])
@pytest.mark.asyncio
async def test_single_unit_new_conditions_continue_but_reprints_finish(new_information):
    from test_search_cap import CALIBRATION_EVIDENCE
    passages = CALIBRATION_EVIDENCE if new_information else [
        CALIBRATION_EVIDENCE[0] + f" updated at 2026-09-{index + 1:02d}" for index in range(8)
    ]

    class Client:
        planner_calls = 0
        searches = 0

        async def generate(self, _messages, **kwargs):
            if kwargs.get("enable_search"):
                from app.models import SearchSource
                index = self.searches
                self.searches += 1
                return '{"summary":"模型摘要不是进展"}', [SearchSource("原文", f"https://example.com/{index}")], Usage()
            index, phase = divmod(self.planner_calls, 3)
            self.planner_calls += 1
            if index == len(passages):
                data = {"action": "stop", "stop_reason": "八项适用条件已取得原文"}
            elif phase == 0:
                data = {"action": "search", "query": f"校准条件{index}", "unit_ids": ["u1"]}
            elif phase == 1:
                data = {"action": "read_page", "url": f"https://example.com/{index}", "unit_ids": ["u1"]}
            else:
                data = {"action": "update_evidence", "evidence": [{
                    "query": f"校准条件{index}", "unit_ids": ["u1"], "source_urls": [f"https://example.com/{index}"],
                    "status": "verified", "quote": passages[index],
                }]}
            return json.dumps(data), [], Usage()

    class Fetcher:
        async def fetch_many(self, sources, _max_pages):
            return [{"url": sources[0].url, "text": passages[int(sources[0].url.rsplit("/", 1)[1])]}]

    async def progress(*_args):
        pass

    client, usage = Client(), Usage()
    result = await research_evidence(_analysis(), client, Fetcher(), progress, usage, control=ResearchControl(provider="bailian"))
    if new_information:
        assert client.searches == 8
        assert client.planner_calls == 25
        assert all(item.status == "verified" for item in result.evidence)
        assert usage.research_state["status"] == "completed"
    else:
        assert client.searches < 8
        assert usage.research_state["status"] == "stopped"
        assert "纠偏" in usage.research_state["stop_reason"]


async def noop(*_args, **_kwargs):
    pass


@pytest.mark.asyncio
async def test_conflicting_sources_survive_research_checkpoint():
    a = SearchSource("支持", "https://official.example/support")
    b = SearchSource("反驳", "https://official.example/correction")
    analysis = Analysis("标题", "待归类", "观点", verification_queries=[
        {"query": "a", "reason": "a"}, {"query": "b", "reason": "b"},
    ])
    evidence = [Evidence("a", "a", "支持", sources=[a], status="verified"),
                Evidence("b", "b", "存在冲突", sources=[b], status="conflicted")]
    class StopPlanner:
        async def generate(self, *_args, **_kwargs):
            return '{"action":"stop","stop_reason":"保留冲突证据"}', [], Usage()

    class NoOpFetcher:
        async def fetch_many(self, *_args, **_kwargs):
            raise AssertionError("已保存证据不得重新读页")

    result = await research_evidence(
        analysis,
        StopPlanner(),
        NoOpFetcher(),
        noop,
        Usage(),
        initial_evidence=evidence,
        control=ResearchControl(provider="bailian"),
    )
    assert result.evidence[1].sources == [b]
    assert result.evidence[1].fetched_excerpts == []
    assert result.evidence[1].status == "conflicted"


@pytest.mark.parametrize("firecrawl_key", ["", "fc-test-0123456789abcdef"])
def test_tool_errors_for_the_planner_are_redacted_then_bounded(monkeypatch, firecrawl_key) -> None:
    # Regression: with a Firecrawl Key the error text reached the planner prompt
    # unbounded; without one it was cut to 240 chars but never redacted.
    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: firecrawl_key)
    dash_key = "sk-abcdefghijklmnop"
    long_error = RuntimeError(f"upstream {dash_key} {firecrawl_key} " + "细节" * 300)
    straddling = RuntimeError("x" * 230 + (firecrawl_key or dash_key) + " tail")

    for exc in (long_error, straddling):
        text = organizer_research._safe_error(exc)
        assert len(text) <= 240
        assert "sk-abcdefgh" not in text
        if firecrawl_key:
            assert "fc-test-0123" not in text


_READ_QUOTE = "Quantum sensor calibration requires vacuum isolation for accurate measurements."


def _calibration_analysis() -> Analysis:
    analysis = Analysis(
        proposed_title="校准",
        category="待归类",
        content_type="知识型",
        content_units=[
            ContentUnit(
                "u1",
                "claim",
                "Quantum sensor calibration",
                verification_required=True,
                claim_type="external_fact",
            )
        ],
        verification_queries=[{"query": "校准条件", "unit_ids": ["u1"]}],
    )
    align_analysis_sources(analysis, TranscriptionResult.from_text("Quantum sensor calibration"))
    return analysis


class _ScriptedPlanner:
    def __init__(self, plans: list[dict], sources: list[SearchSource]) -> None:
        self.plans = plans
        self.sources = sources
        self.payloads: list[str] = []

    async def generate(self, messages, **kwargs):
        if kwargs.get("enable_search"):
            return "摘要", self.sources, Usage(search_rounds=1)
        self.payloads.append(messages[1]["content"])
        plan = self.plans.pop(0) if self.plans else {"action": "stop", "stop_reason": "结束"}
        return json.dumps(plan, ensure_ascii=False), [], Usage()


@pytest.mark.parametrize("status_code", [403, 404])
@pytest.mark.asyncio
async def test_blocked_page_fails_alone_without_pausing_research(status_code) -> None:
    good = "https://official.example/good"
    blocked = "https://blocked.example/page"

    class SiteFetcher:
        """Mirrors SafePageFetcher: fetch_many skips failed pages, fetch_page raises."""

        def __init__(self) -> None:
            self.requests: list[str] = []

        async def fetch_page(self, url, *, max_chars=None):
            self.requests.append(url)
            if url == blocked:
                request = httpx.Request("GET", url)
                raise httpx.HTTPStatusError(
                    f"Client error '{status_code}' for url '{url}'",
                    request=request,
                    response=httpx.Response(status_code, request=request),
                )
            return {"url": url, "title": "官方", "text": _READ_QUOTE + " Contact the lab."}

        async def fetch_many(self, sources, limit):
            pages = []
            for source in sources[:limit]:
                try:
                    pages.append(await self.fetch_page(source.url))
                except httpx.HTTPError:
                    continue
            return pages

    planner = _ScriptedPlanner(
        [
            {"action": "search", "query": "校准条件", "unit_ids": ["u1"]},
            {"actions": [
                {"action": "read_page", "url": blocked, "unit_ids": ["u1"]},
                {"action": "read_page", "url": good, "unit_ids": ["u1"]},
            ]},
            {"action": "update_evidence", "evidence": [{
                "query": "校准条件", "unit_ids": ["u1"], "source_urls": [good],
                "status": "verified", "quote": _READ_QUOTE,
            }]},
            {"action": "stop", "stop_reason": "已取得原文"},
        ],
        [SearchSource("被拒", blocked), SearchSource("官方", good)],
    )
    fetcher = SiteFetcher()
    usage = Usage()

    outcome = await research_evidence(
        _calibration_analysis(), planner, fetcher, _progress, usage,
        control=ResearchControl(provider="bailian"),
    )

    assert usage.research_state["status"] == "completed"
    assert usage.research_state["temp_fail_streak"] == 0
    assert outcome.evidence[0].status == "verified"
    assert fetcher.requests.count(blocked) <= 2
    after_read = planner.payloads[2]
    assert f"读页失败：{blocked}：" in after_read
    assert _READ_QUOTE in after_read


@pytest.mark.parametrize("kind", ["invalid", "auth"])
@pytest.mark.asyncio
async def test_firecrawl_reread_failure_goes_through_tool_error_rules(monkeypatch, kind) -> None:
    from app.search_tools import FirecrawlError, SearchHit, excerpt_payload

    url = "https://official.example/long"
    scrapes: list[str] = []

    async def search(_key, _query, *, limit=4):
        return [SearchHit("长页", url, "")]

    async def scrape(_key, target, **_kwargs):
        scrapes.append(target)
        if len(scrapes) > 1:
            raise FirecrawlError("Firecrawl 请求失败", kind=kind)
        return excerpt_payload(target, "长页", "前言导航页脚。" * 2000 + _READ_QUOTE)

    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: "fc-test-0123456789abcdef")
    monkeypatch.setattr(organizer_research, "firecrawl_search", search)
    monkeypatch.setattr(organizer_research, "firecrawl_scrape", scrape)
    planner = _ScriptedPlanner(
        [
            {"action": "search", "query": "校准条件", "unit_ids": ["u1"]},
            {"action": "read_page", "url": url, "unit_ids": ["u1"]},
            {"action": "update_evidence", "evidence": [{
                "query": "校准条件", "unit_ids": ["u1"], "source_urls": [url],
                "status": "verified", "quote": _READ_QUOTE,
            }]},
            {"action": "stop", "stop_reason": "长页无法扩展，按现有材料结束"},
        ],
        [],
    )
    usage = Usage()
    call = research_evidence(
        _calibration_analysis(), planner, object(), _progress, usage,
        control=ResearchControl(provider="firecrawl"),
    )

    if kind == "auth":
        with pytest.raises(ResearchPaused, match="认证"):
            await call
    else:
        outcome = await call
        assert usage.research_state["status"] == "completed"
        assert outcome.evidence[0].status == "unresolved"
    assert len(scrapes) == 2
    assert usage.research_state["page_rereads"] == 1


@pytest.mark.asyncio
async def test_rejected_planner_response_tokens_are_counted() -> None:
    class Planner:
        async def generate(self, *_args, **_kwargs):
            exc = DashScopeError("模型服务处理失败（server_error）")
            exc.usage = Usage(input_tokens=1200, output_tokens=300)
            raise exc

    usage = Usage()
    with pytest.raises(ResearchPaused):
        await research_evidence(
            _calibration_analysis(), Planner(), object(), _progress, usage,
            control=ResearchControl(provider="bailian"),
        )
    assert (usage.input_tokens, usage.output_tokens) == (1200, 300)


@pytest.mark.asyncio
async def test_planner_length_truncation_retries_once_and_does_not_pause_as_auth() -> None:
    class Planner:
        def __init__(self) -> None:
            self.calls: list[int | None] = []

        async def generate(self, *_args, **kwargs):
            self.calls.append(kwargs.get("max_tokens"))
            try:
                DashScopeClient._require_complete({"choices": [{"finish_reason": "length"}]})
            except DashScopeError as exc:
                exc.usage = Usage(input_tokens=10, output_tokens=len(self.calls))
                raise exc

    planner = Planner()
    usage = Usage()
    with pytest.raises(ResearchPaused, match="检索服务失败") as exc_info:
        await research_evidence(
            _calibration_analysis(), planner, object(), _progress, usage,
            control=ResearchControl(provider="bailian"),
        )
    assert "认证或额度" not in str(exc_info.value)
    assert planner.calls == [2_000, 4_000]
    assert (usage.input_tokens, usage.output_tokens) == (20, 3)


_PARTIAL_SUMMARY = "两份官方文档都提到校准需要真空隔离，另一份"


@pytest.mark.asyncio
async def test_truncated_bailian_search_summary_keeps_sources_without_pausing(monkeypatch) -> None:
    # Regression: a search summary that hit max_tokens raised DashScopeError(kind="length"),
    # dropped the search_info sources and paused research as「检索服务失败」.
    from app import dashscope_client

    official = "https://official.example/calibration"
    plans = [
        {"action": "search", "query": "校准条件", "unit_ids": ["u1"]},
        {"action": "stop", "stop_reason": "已取得来源"},
    ]
    search_payloads: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if "search_options" in payload["parameters"]:
            search_payloads.append(payload)
            return httpx.Response(200, json={
                "output": {
                    "choices": [{"finish_reason": "length", "message": {"content": _PARTIAL_SUMMARY}}],
                    "search_info": {"search_results": [{"title": "官方", "url": official}]},
                },
                "usage": {"input_tokens": 50, "output_tokens": 1024, "plugins": {"search": {"count": 1}}},
            })
        return httpx.Response(200, json={
            "output": {"choices": [{"message": {"content": json.dumps(plans.pop(0), ensure_ascii=False)}}]},
            "usage": {"input_tokens": 10, "output_tokens": 5},
        })

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.dashscope_client.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    monkeypatch.setattr(dashscope_client, "_generation_http", None)
    usage = Usage()

    outcome = await research_evidence(
        _calibration_analysis(), DashScopeClient("fake-key"), object(), _progress, usage,
        control=ResearchControl(provider="bailian"),
    )

    await dashscope_client.aclose_generation_http_client()
    assert usage.research_state["status"] == "completed"
    assert [source.url for source in outcome.evidence[0].sources] == [official]
    assert usage.research_state["query_cache"]["校准条件"]["summary"] == _PARTIAL_SUMMARY
    assert [payload["parameters"]["max_tokens"] for payload in search_payloads] == [1024]
    # Two planner calls plus the truncated search, each counted once.
    assert (usage.input_tokens, usage.output_tokens) == (70, 1034)


@pytest.mark.asyncio
async def test_bailian_search_allows_a_truncated_summary() -> None:
    from app.organizer_research import _execute_search

    captured = {}

    class Client:
        async def generate(self, _messages, **kwargs):
            captured.update(kwargs)
            return "摘要", [SearchSource("官方", "https://official.example/a")], Usage()

    await _execute_search("bailian", Client(), "校准条件")
    assert captured["max_tokens"] == 1024
    assert captured["allow_truncated"] is True


@pytest.mark.parametrize(("error", "kind", "paused"), [
    (DashScopeError("网关 502 校准条件 upstream detail"), "temp", False),
    (RuntimeError("意外 校准条件 upstream detail"), "other", True),
])
@pytest.mark.asyncio
async def test_tool_error_logs_one_warning_without_content(caplog, error, kind, paused) -> None:
    if isinstance(error, DashScopeError):
        error.status_code = 502

    class Planner(_ScriptedPlanner):
        async def generate(self, messages, **kwargs):
            if kwargs.get("enable_search"):
                raise error
            return await super().generate(messages, **kwargs)

    planner = Planner([{"action": "search", "query": "校准条件", "unit_ids": ["u1"]}], [])
    caplog.set_level("WARNING", logger="app.organizer_research")
    call = research_evidence(
        _calibration_analysis(), planner, object(), _progress, Usage(),
        control=ResearchControl(provider="bailian"),
    )
    if paused:
        with pytest.raises(ResearchPaused):
            await call
    else:
        await call

    records = [record for record in caplog.records if record.name == "app.organizer_research"]
    assert len(records) == 1
    line = records[0].getMessage()
    assert records[0].levelname == "WARNING"
    assert kind in line
    assert type(error).__name__ in line
    assert f"paused={paused}" in line
    if isinstance(error, DashScopeError):
        assert "status_code=502" in line
    assert "校准条件" not in line
    assert "upstream detail" not in line


_QUOTE_A = "Quantum sensor calibration requires an evacuated chamber to suppress collisions with residual gas"
_QUOTE_B = "Atomic clock drift correction uses a hydrogen maser reference every twelve hours"


def _two_unit_analysis() -> Analysis:
    units = [
        ContentUnit("u1", "claim", "Quantum sensor calibration", verification_required=True),
        ContentUnit("u2", "claim", "Atomic clock drift correction", verification_required=True),
    ]
    analysis = Analysis(
        "校准", "待归类", "知识型",
        content_units=units,
        verification_queries=[
            {"query": "校准条件", "unit_ids": ["u1"]},
            {"query": "时钟漂移", "unit_ids": ["u2"]},
        ],
    )
    align_analysis_sources(analysis, TranscriptionResult.from_text("\n".join(unit.text for unit in units)))
    return analysis


def _firecrawl(monkeypatch, fake_post) -> None:
    from app import search_tools

    monkeypatch.setattr(search_tools, "_firecrawl_post", fake_post)
    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: "fc-test-0123456789abcdef")


@pytest.mark.asyncio
async def test_retrying_a_failed_search_sends_a_real_request_until_three_temp_failures() -> None:
    def throttled() -> DashScopeError:
        try:
            DashScopeClient._ensure_success(httpx.Response(429, json={"message": "Request throttled"}), "调用失败")
        except DashScopeError as exc:
            return exc
        raise AssertionError

    class Client:
        searches = 0

        async def generate(self, _messages, **kwargs):
            if kwargs.get("enable_search"):
                self.searches += 1
                raise throttled()
            return json.dumps({"action": "search", "query": "校准条件", "unit_ids": ["u1"]}), [], Usage()

    client = Client()
    usage = Usage()
    with pytest.raises(ResearchPaused, match="连续三次临时失败"):
        await research_evidence(
            _analysis(), client, object(), _progress, usage, control=ResearchControl(provider="bailian")
        )
    assert client.searches == 3
    assert usage.research_state["search_count"] == 3


@pytest.mark.asyncio
async def test_one_unscrapable_firecrawl_page_fails_alone(monkeypatch) -> None:
    from app import search_tools

    blocked, good = "https://blocked.example/a", "https://good.example/b"

    async def fake_post(path, _key, payload, *, timeout):
        if path == "/search":
            return {"success": True, "data": {"web": [
                {"url": blocked, "title": "A", "description": "a"},
                {"url": good, "title": "B", "description": "b"},
            ]}}
        if payload["url"] == blocked:
            raise search_tools._firecrawl_business_error({"success": False, "code": "SCRAPE_ALL_ENGINES_FAILED"})
        return {"success": True, "data": {"markdown": _QUOTE_A + "。", "metadata": {"title": "B"}}}

    _firecrawl(monkeypatch, fake_post)

    class Planner:
        calls = 0

        async def generate(self, _messages, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                return json.dumps({"actions": [
                    {"action": "search", "query": "校准条件", "unit_ids": ["u1"]},
                    {"action": "read_page", "url": blocked, "unit_ids": ["u1"]},
                    {"action": "read_page", "url": good, "unit_ids": ["u1"]},
                ]}), [], Usage()
            return json.dumps({"action": "stop", "stop_reason": "够了", "evidence": [
                {"query": "校准条件", "unit_ids": ["u1"], "source_urls": [good],
                 "status": "verified", "quote": _QUOTE_A},
            ]}), [], Usage()

    usage = Usage()
    outcome = await research_evidence(
        _analysis(), Planner(), object(), _progress, usage, control=ResearchControl(provider="firecrawl")
    )
    assert usage.research_state["status"] == "completed"
    assert outcome.evidence[0].status == "verified"


@pytest.mark.asyncio
async def test_firecrawl_expanded_reread_reaches_text_past_the_first_excerpt(monkeypatch) -> None:
    url = "https://official.example/long"
    scrapes = 0

    async def fake_post(path, _key, _payload, *, timeout):
        nonlocal scrapes
        if path == "/search":
            return {"success": True, "data": {"web": [{"url": url, "title": "L", "description": "d"}]}}
        scrapes += 1
        markdown = ("导航与页眉文字。" * 1200) + "\n" + _QUOTE_A + "。"
        return {"success": True, "data": {"markdown": markdown, "metadata": {"title": "L"}}}

    _firecrawl(monkeypatch, fake_post)

    class Planner:
        calls = 0

        async def generate(self, _messages, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                return json.dumps({"actions": [
                    {"action": "search", "query": "校准条件", "unit_ids": ["u1"]},
                    {"action": "read_page", "url": url, "unit_ids": ["u1"]},
                ]}), [], Usage()
            return json.dumps({"action": "stop", "stop_reason": "够了", "evidence": [
                {"query": "校准条件", "unit_ids": ["u1"], "source_urls": [url],
                 "status": "verified", "quote": _QUOTE_A},
            ]}), [], Usage()

    usage = Usage()
    outcome = await research_evidence(
        _analysis(), Planner(), object(), _progress, usage, control=ResearchControl(provider="firecrawl")
    )
    assert scrapes == 2
    assert outcome.evidence[0].status == "verified"


@pytest.mark.asyncio
async def test_expanded_reread_keeps_evidence_already_on_the_cached_page() -> None:
    url = "https://official.example/long"
    prefix = _QUOTE_B + "。" + "导航页脚内容很多很多。" * 30

    class Client:
        calls = 0

        async def generate(self, _messages, **kwargs):
            if kwargs.get("enable_search"):
                return "摘要", [SearchSource("长页", url)], Usage()
            self.calls += 1
            if self.calls == 1:
                return json.dumps({"actions": [
                    {"action": "search", "query": "校准条件", "unit_ids": ["u1"]},
                    {"action": "read_page", "url": url, "unit_ids": ["u1", "u2"]},
                ]}), [], Usage()
            if self.calls == 2:
                return json.dumps({"action": "update_evidence", "evidence": [
                    {"query": "校准条件", "unit_ids": ["u1"], "source_urls": [url], "status": "verified", "quote": _QUOTE_A},
                    {"query": "时钟漂移", "unit_ids": ["u2"], "source_urls": [url], "status": "verified", "quote": _QUOTE_B},
                ]}), [], Usage()
            return json.dumps({"action": "stop", "stop_reason": "够了"}), [], Usage()

    class Fetcher:
        async def fetch_many(self, sources, _limit):
            return [{"url": sources[0].url, "title": "长页", "text": prefix, "truncated": "1"}]

        async def fetch_page(self, target, *, max_chars=None):
            return {"url": target, "title": "长页", "text": prefix + "。" + _QUOTE_A, "truncated": ""}

    outcome = await research_evidence(
        _two_unit_analysis(), Client(), Fetcher(), _progress, Usage(), control=ResearchControl(provider="bailian")
    )
    assert {item.query: item.status for item in outcome.evidence} == {"校准条件": "verified", "时钟漂移": "verified"}


@pytest.mark.asyncio
async def test_finish_during_reread_keeps_the_stop_evidence() -> None:
    import asyncio

    cached, long = "https://official.example/a", "https://official.example/long"
    control = ResearchControl(provider="bailian")

    class Client:
        calls = 0

        async def generate(self, _messages, **kwargs):
            if kwargs.get("enable_search"):
                return "摘要", [SearchSource("A", cached), SearchSource("L", long)], Usage()
            self.calls += 1
            if self.calls == 1:
                return json.dumps({"actions": [
                    {"action": "search", "query": "校准条件", "unit_ids": ["u1"]},
                    {"action": "read_page", "url": cached, "unit_ids": ["u1"]},
                    {"action": "read_page", "url": long, "unit_ids": ["u2"]},
                ]}), [], Usage()
            return json.dumps({"action": "stop", "stop_reason": "够了", "evidence": [
                {"query": "校准条件", "unit_ids": ["u1"], "source_urls": [cached], "status": "verified", "quote": _QUOTE_A},
                {"query": "时钟漂移", "unit_ids": ["u2"], "source_urls": [long], "status": "verified", "quote": _QUOTE_B},
            ]}), [], Usage()

    class Fetcher:
        async def fetch_many(self, sources, _limit):
            return [
                {"url": cached, "title": "A", "text": _QUOTE_A + "。其他。"}
                if source.url == cached
                else {"url": long, "title": "L", "text": "导航页脚内容。" * 30, "truncated": "1"}
                for source in sources
            ]

        async def fetch_page(self, target, *, max_chars=None):
            control.finish_requested.set()  # the user presses finish during the slow re-read
            await asyncio.sleep(1)
            return {"url": target, "title": "L", "text": _QUOTE_B, "truncated": ""}

    usage = Usage()
    outcome = await research_evidence(_two_unit_analysis(), Client(), Fetcher(), _progress, usage, control=control)
    assert usage.research_state["status"] == "stopped"
    assert {item.query: item.status for item in outcome.evidence}["校准条件"] == "verified"


@pytest.mark.asyncio
async def test_crash_while_continuing_research_does_not_resume_as_reevaluation() -> None:
    import asyncio
    import copy

    saved: dict = {}

    async def checkpoint(_analysis_value, evidence, usage):
        saved["state"] = copy.deepcopy(usage.research_state)
        saved["evidence"] = copy.deepcopy(evidence)

    class Crash:
        async def generate(self, _messages, **_kwargs):
            raise asyncio.CancelledError()  # the App quits during the first planner call

    evidence = [Evidence(query="校准条件", reason="r", summary="", unit_ids=["u1"],
                         sources=[SearchSource("S", "https://official.example/s")])]
    usage = Usage(research_state={"status": "paused", "provider": "bailian", "stop_reason": "检索服务连续三次临时失败"})
    with pytest.raises(asyncio.CancelledError):
        await research_evidence(
            _analysis(), Crash(), object(), _progress, usage, initial_evidence=evidence,
            checkpoint=checkpoint, control=ResearchControl(provider="bailian"),
        )
    assert saved["state"]["status"] != "idle"

    prompts: list[str] = []

    class Planner:
        async def generate(self, messages, **_kwargs):
            prompts.append(messages[1]["content"])
            return json.dumps({"action": "stop", "stop_reason": "够了"}), [], Usage()

    await research_evidence(
        _analysis(), Planner(), object(), _progress, Usage(research_state=saved["state"]),
        initial_evidence=saved["evidence"], control=ResearchControl(provider="bailian"),
    )
    assert '"reevaluate_only": false' in prompts[0]
