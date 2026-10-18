import asyncio
import copy
import json
from dataclasses import asdict

import httpx
import pytest

from app import organizer_research
from app.checkpoints import load_research_checkpoint, save_research_checkpoint
from app.config import settings
from app.messages import msg
from app.dashscope_client import DashScopeClient, DashScopeError
from app.models import Analysis, ContentUnit, Evidence, SearchSource, TranscriptSegment, TranscriptionResult, Usage
from app.organizer_protocols import (
    EVIDENCE_PROMPT_QUOTES_PER_ITEM,
    JsonObjectError,
    align_analysis_sources,
    evidence_prompt_items,
    unverified_claim_texts,
)
from app.organizer_research import (
    _SEARCH_SUMMARY_MAX_TOKENS,
    ResearchControl,
    ResearchPaused,
    _execute_search,
    _parse_tool_decision,
    _query_source_text,
    limit_sources,
    research_evidence,
    select_sources,
)
from app.search_tools import FirecrawlError, ResearchLedger, SearchHit, excerpt_payload, is_public_https_url, normalize_url, relevant_text, unique_by_url, url_identity
from tests.fakes import NoOpFetcher, StageClient, calibration_analysis, idle_progress

READ_QUOTE = "Quantum sensor calibration requires vacuum isolation for accurate measurements."
QUOTE_A = "Quantum sensor calibration requires an evacuated chamber to suppress collisions with residual gas"
QUOTE_B = "Atomic clock drift correction uses a hydrogen maser reference every twelve hours"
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


def search(query: str = "校准条件", unit_ids=("u1",)) -> dict:
    return {"action": "search", "query": query, "unit_ids": list(unit_ids)}


def read(url: str, unit_ids=("u1",)) -> dict:
    return {"action": "read_page", "url": url, "unit_ids": list(unit_ids)}


def finding(url: str, quote: str, *, query: str = "校准条件", unit: str = "u1", status: str = "verified") -> dict:
    return {"query": query, "unit_ids": [unit], "source_urls": [url], "status": status, "quote": quote}


def update(*findings: dict) -> dict:
    return {"action": "update_evidence", "evidence": list(findings)}


def stop(reason: str = "结束", *findings: dict) -> dict:
    return {"action": "stop", "stop_reason": reason, **({"evidence": list(findings)} if findings else {})}


def planner(*plans, sources=(), summary: str = "摘要") -> StageClient:
    """Planner replies in order, then stop; every search returns ``sources``."""
    return StageClient(planner=[*plans, stop()], search=(summary, list(sources), Usage(search_rounds=1)))


class Pages:
    """Fetcher double; ``pages`` maps URL to text, ``longer`` to the text an expanded re-read finds."""

    def __init__(self, pages: dict[str, str], *, truncated=(), longer: dict[str, str] | None = None) -> None:
        self.pages, self.truncated, self.longer = pages, set(truncated), longer or {}
        self.batches: list[list[str]] = []
        self.rereads: list[str] = []

    async def fetch_many(self, sources, limit):
        urls = [source.url for source in sources[:limit] if source.url in self.pages]
        self.batches.append(urls)
        return [{"url": url, "title": url, "text": self.pages[url], **({"truncated": "1"} if url in self.truncated else {})}
                for url in urls]

    async def fetch_page(self, target, *, max_chars=None):
        self.rereads.append(target)
        return {"url": target, "title": target, "text": self.longer.get(target, self.pages[target]), "truncated": ""}


def two_unit_analysis() -> Analysis:
    units = [
        ContentUnit("u1", "claim", "Quantum sensor calibration", verification_required=True),
        ContentUnit("u2", "claim", "Atomic clock drift correction", verification_required=True),
    ]
    analysis = Analysis("校准", "待归类", "知识型", content_units=units, verification_queries=[
        {"query": "校准条件", "unit_ids": ["u1"]}, {"query": "时钟漂移", "unit_ids": ["u2"]},
    ])
    align_analysis_sources(analysis, TranscriptionResult.from_text("\n".join(unit.text for unit in units)))
    return analysis


def bilingual_analysis() -> Analysis:
    analysis = Analysis(
        "量子传感器校准", "待归类", "知识型",
        content_units=[ContentUnit("u1", "claim", "量子传感器需要真空隔离", importance="core",
                                   verification_required=True, claim_type="external_fact")],
        verification_queries=[{"query": "quantum sensor vacuum isolation", "reason": "外部事实", "unit_ids": ["u1"],
                               "source_text": "量子传感器需要真空隔离"}],
    )
    align_analysis_sources(analysis, TranscriptionResult.from_text("量子传感器需要真空隔离。"))
    return analysis


async def research(analysis, client, fetcher=None, usage=None, control=None, **kwargs):
    usage = usage if usage is not None else Usage()
    control = control or ResearchControl(provider="bailian")
    outcome = await research_evidence(
        analysis, client, fetcher or NoOpFetcher(), idle_progress, usage,
        note_policy="", control=control, note_language="zh", **kwargs,
    )
    return outcome, usage


# URLs and sources


def test_sources_are_https_deduplicated_limited_and_balanced() -> None:
    sources = [SearchSource("不安全", "http://example.com/plaintext"), SearchSource("loop", "https://127.0.0.1/secret"),
               SearchSource("A", "https://Example.com/0"), *(SearchSource(str(i), f"https://example.com/{i}") for i in range(8))]
    limited = limit_sources(sources)
    assert len(limited) == settings.max_search_sources_per_round == 4
    assert [source.url for source in limited][:2] == ["https://Example.com/0", "https://example.com/1"]

    a, b, c, d = (SearchSource(name, f"https://example.com/{name}") for name in "abcd")
    selected = select_sources([Evidence("q1", "r1", "s1", sources=[a, b, c]), Evidence("q2", "r2", "s2", sources=[b, a, d])])
    assert selected == [a, b, c, d]


@pytest.mark.parametrize("url", ["https://[", "https://example.com:bad", "https://example.com:99999"])
def test_malformed_read_urls_are_invalid_instead_of_raising(url):
    assert not is_public_https_url(url)
    assert not normalize_url(url)


def test_url_identity_is_https_safe_and_survives_restore():
    assert url_identity(" https://Example.com/a#x ") == "https://example.com/a"
    assert unique_by_url([" ", "\t", "ftp://x", " ftp://x "]) == ["ftp://x"]
    assert normalize_url("https://EXAMPLE.com:443#part") == "https://example.com/"
    assert normalize_url("https://example.com/a/") != normalize_url("https://example.com/a")
    url = "https://www.example.com:8443/report?from=2025&x=1"
    ledger = ResearchLedger({"query_cache": {"q": {"items": [{"url": url, "snippet": "搜索结果"}]}}})
    assert ledger.is_allowed(url)
    assert not ledger.is_allowed("https://example.com/report")


# Bailian search summaries


@pytest.mark.asyncio
async def test_bailian_search_returns_sources_and_a_bounded_summary() -> None:
    client = StageClient(search=(
        " 两份官方文档都提到校准条件。" * 40,
        [SearchSource("官方 A", "https://official.example/a"), SearchSource("官方 B", "https://official.example/b")],
        Usage(),
    ))
    items, _usage, summary = await _execute_search("bailian", client, "校准条件")

    ((_, messages, kwargs),) = client.requests
    assert (kwargs["max_tokens"], kwargs["allow_truncated"]) == (_SEARCH_SUMMARY_MAX_TOKENS, True)
    assert "也不判断说法对不对" in messages[0]["content"]
    assert messages[1]["content"] == "查询：校准条件"
    assert summary == ("两份官方文档都提到校准条件。 " * 40)[:400]
    assert [(item["url"], item["snippet"]) for item in items] == [("https://official.example/a", ""), ("https://official.example/b", "")]

    items, _usage, summary = await _execute_search("bailian", StageClient(search="没有来源的核实结论。" * 8), "校准条件")
    assert (items, summary) == ([], "没有可追溯来源。")


@pytest.mark.asyncio
async def test_bailian_search_check_passes_when_the_searched_reply_runs_long(monkeypatch) -> None:
    from types import SimpleNamespace

    from app import search_tools

    class LongReply:
        async def generate(self, _messages, **kwargs):
            if not kwargs.get("allow_truncated"):
                raise DashScopeError(msg("model.length_limit"), kind="length")
            return "搜到了 OpenStreetMap 的官网和百科……", [], Usage()

    monkeypatch.setattr("app.runtime_credentials.runtime_credentials", SimpleNamespace(get=lambda: "sk-test-abcdefghijklmnop"))
    monkeypatch.setattr("app.dashscope_client.client_from_credentials", lambda _credentials: LongReply())

    assert await search_tools.test_search_connection("bailian") == {
        "ok": True, "provider": "bailian", "message": msg("search_test.bailian_ok").to_dict(),
    }


def test_tool_results_tell_the_planner_only_what_it_can_act_on() -> None:
    hits = [{"title": "官方", "url": "https://official.example/a", "snippet": "校准需要真空"}]
    searched = organizer_research._format_search_result("校准条件", hits, True, "官方页提到真空")
    assert searched == "搜索“校准条件”（缓存结果）：\n摘要：官方页提到真空\n- 官方 | https://official.example/a | 校准需要真空"
    assert organizer_research._format_search_result("校准条件", [], False, "没有可追溯来源。") == (
        "搜索“校准条件”：\n没有可追溯来源。"
    )
    page = {"title": "官方", "url": "https://official.example/a", "text": "正文", "truncated": "1"}
    assert organizer_research._format_read_result(page, False, True) == (
        "读页：官方 https://official.example/a（正文被截断）\n这页有新的相关原文。\n摘录：正文"
    )


@pytest.mark.asyncio
async def test_truncated_bailian_search_summary_keeps_sources_without_pausing(monkeypatch) -> None:
    from app import dashscope_client

    official = "https://official.example/calibration"
    partial = "两份官方文档都提到校准需要真空隔离，另一份"
    plans = [{"actions": [search()]}, {"actions": [stop("已取得来源")]}]
    search_payloads: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if "search_options" in payload["parameters"]:
            search_payloads.append(payload)
            return httpx.Response(200, json={
                "output": {"choices": [{"finish_reason": "length", "message": {"content": partial}}],
                           "search_info": {"search_results": [{"title": "官方", "url": official}]}},
                "usage": {"input_tokens": 50, "output_tokens": 1024, "plugins": {"search": {"count": 1}}},
            })
        return httpx.Response(200, json={
            "output": {"choices": [{"message": {"content": json.dumps(plans.pop(0), ensure_ascii=False)}}]},
            "usage": {"input_tokens": 10, "output_tokens": 5},
        })

    original_client = httpx.AsyncClient
    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient",
                        lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr(dashscope_client, "_generation_http", None)
    try:
        outcome, usage = await research(calibration_analysis(), DashScopeClient("fake-key"))
    finally:
        await dashscope_client.aclose_generation_http_client()

    assert usage.research_state["status"] == "completed"
    assert [source.url for source in outcome.evidence[0].sources] == [official]
    assert usage.research_state["query_cache"]["校准条件"]["summary"] == partial
    assert [payload["parameters"]["max_tokens"] for payload in search_payloads] == [1024]
    assert (usage.input_tokens, usage.output_tokens) == (70, 1034)


# The planner loop


@pytest.mark.asyncio
async def test_restored_evidence_is_kept_without_refetching_pages() -> None:
    a, b = SearchSource("支持", "https://official.example/a"), SearchSource("反驳", "https://official.example/b")
    evidence = [
        Evidence("查询 A", "原因 A", "已确认 A", sources=[a], fetched_excerpts=[{"url": a.url, "text": "摘录 A"}],
                 status="verified", unit_ids=["u1"]),
        Evidence("查询 B", "原因 B", "存在冲突", sources=[b], status="conflicted", unit_ids=["u2"]),
    ]
    analysis = Analysis("部分恢复", "Java", "观点型", verification_queries=[
        {"query": "查询 A", "reason": "原因 A", "unit_ids": ["u1"]}, {"query": "查询 B", "reason": "原因 B", "unit_ids": ["u2"]},
    ])
    client = planner()

    class NoFetch:
        async def fetch_many(self, *_args, **_kwargs):
            raise AssertionError("已恢复的证据不应重新抓取网页")

    outcome, _usage = await research(analysis, client, NoFetch(), Usage(search_rounds=2), initial_search_attempts=2, initial_evidence=evidence)

    assert client.calls.count("planner") <= 1
    assert outcome.search_attempts == 2
    assert outcome.evidence[0].fetched_excerpts == [{"url": a.url, "text": "摘录 A"}]
    assert (outcome.evidence[1].sources, outcome.evidence[1].status) == ([b], "conflicted")


@pytest.mark.asyncio
async def test_planner_batches_reads_and_stops_when_all_verified() -> None:
    url_a, url_b = "https://official.example/a", "https://official.example/b"
    quote_b = "Quantum sensor calibration also records residual gas pressure during the sweep."
    client = planner(
        {"actions": [search(), read(url_a), read(url_b)]},
        update({**finding(url_a, ""), "status": "unresolved", "quote": "", "summary": "仍需对照第二页"}),
        update({**finding(url_a, READ_QUOTE), "source_urls": [url_a, url_b]}),
        sources=[SearchSource("A", url_a), SearchSource("B", url_b)],
    )
    fetcher = Pages({url_a: READ_QUOTE + " Contact the lab for scheduling.", url_b: quote_b + " See the appendix."})

    outcome, usage = await research(calibration_analysis(), client, fetcher)

    assert (client.calls.count("search"), client.calls.count("planner")) == (1, 3)
    assert set(fetcher.batches[0]) == {url_a, url_b}
    assert outcome.evidence[0].status == "verified"
    assert usage.research_state["status"] == "completed"
    payloads = [messages[1]["content"] for stage, messages, _ in client.requests if stage == "planner"]
    assert len(payloads[1]) > len(payloads[0]) and len(payloads[2]) < len(payloads[1])
    assert READ_QUOTE not in payloads[2]


def test_tool_decision_parsing() -> None:
    four = {"actions": [search("甲"), search("乙"), search("丙"), stop("第四条")]}
    assert [item["action"] for item in _parse_tool_decision(json.dumps({"actions": four["actions"][:3]}))] == ["search"] * 3
    with pytest.raises(JsonObjectError, match="最多 3"):
        _parse_tool_decision(json.dumps(four))

    with pytest.raises(JsonObjectError, match="actions"):
        _parse_tool_decision(json.dumps(stop("够了")))
    # Beside a stop this evidence would be lost, so the planner is asked to move it.
    with pytest.raises(JsonObjectError, match="evidence 必须写在"):
        _parse_tool_decision(json.dumps({"actions": [stop("够了")], "evidence": []}))
    assert _parse_tool_decision(json.dumps({"actions": [{"action": "fetch"}]}))[0]["action"] == ""


@pytest.mark.parametrize("action,bad", [
    ("search", {"unit_ids": 1}),
    ("read_page", {"url": {"url": "https://example.com"}}),
    ("search", {"unit_ids": [1]}),
    ("update_evidence", {"evidence": "bad"}),
    ("stop", {"evidence": [{"unit_ids": 1}]}),
    ("update_evidence", {"evidence": [{"source_urls": "https://example.com"}]}),
    ("stop", {"evidence": [{"quote": {"text": "bad"}}]}),
    ("update_evidence", {"evidence": [{"critical": "true"}]}),
])
def test_nested_tool_fields_reject_wrong_types(action, bad):
    with pytest.raises(JsonObjectError):
        _parse_tool_decision(json.dumps({"actions": [{"action": action, **bad}]}))


@pytest.mark.asyncio
async def test_too_many_planner_actions_are_replanned_instead_of_truncated() -> None:
    client = planner({"actions": [search("甲"), search("乙"), search("丙"), stop("第四条")]}, stop("改用合法计划"))

    outcome, usage = await research(calibration_analysis(), client)

    assert client.calls == ["planner", "planner"]
    assert "最多 3" in client.requests[1][1][1]["content"]
    assert usage.research_state["status"] == "completed"
    assert outcome.evidence == []


@pytest.mark.asyncio
@pytest.mark.parametrize("corrected", [True, False])
async def test_bad_stop_evidence_corrects_or_pauses_without_losing_existing_evidence(corrected):
    original = Evidence("已有疑点", "保留", "既有证据", unit_ids=["u1"])
    bad = {"action": "stop", "stop_reason": "结束", "evidence": [{"unit_ids": 1}]}
    client = StageClient(planner=[bad, stop("保留现有证据")] if corrected else bad)
    snapshots = []

    async def checkpoint(_analysis, evidence, _usage):
        snapshots.append(list(evidence))

    call = research(calibration_analysis(), client, initial_evidence=[original], checkpoint=checkpoint)
    if corrected:
        outcome, _usage = await call
        assert outcome.evidence == [original]
    else:
        with pytest.raises(ResearchPaused, match=r"research\.illegal_actions"):
            await call
    assert client.calls == ["planner", "planner"]
    assert snapshots[-1] == [original]


@pytest.mark.asyncio
async def test_a_unit_without_a_query_closes_once_its_evidence_has_a_verdict() -> None:
    url = "https://official.example/a"
    analysis = calibration_analysis()
    analysis.verification_queries = []
    client = planner(
        search("真空校准"), read(url), update(finding(url, READ_QUOTE, query="真空校准")),
        sources=[SearchSource("A", url)],
    )

    outcome, usage = await research(analysis, client, Pages({url: READ_QUOTE}))

    assert outcome.evidence[0].status == "verified"
    assert client.calls.count("planner") == 3
    assert usage.research_state["status"] == "completed"


@pytest.mark.asyncio
async def test_recovered_query_is_replanned_from_the_same_unit() -> None:
    segments = [TranscriptSegment("s1", 0, 1, "这个服务会保留重复重复，"), TranscriptSegment("s2", 1, 2, "IP"),
                TranscriptSegment("s3", 2, 3, "地址编号是 100，"), TranscriptSegment("s4", 3, 4, "请按原文核实。")]
    literal = "\n".join(segment.text for segment in segments)
    analysis = Analysis("原句恢复", "待归类", "知识型", content_units=[ContentUnit(
        "u1", "claim", "这个服务会保留重复，IP地址编号是 1000，请按原文核实。",
        source_segment_ids=["<s1>", "<s2>", "<s3>", "<s4>"], importance="core", claim_type="external_fact",
    )], verification_queries=[{"query": "IP 地址编号", "reason": "数字", "unit_ids": ["u1"], "source_text": "1000"}])
    assert align_analysis_sources(analysis, TranscriptionResult(literal, segments), recover_segments=True) == []
    client = planner()

    outcome, _usage = await research(analysis, client, object())

    marker = "检索账本 JSON："
    payload = json.loads(client.requests[0][1][1]["content"].split(marker, 1)[1].split("\n", 1)[0])
    assert outcome.evidence == []
    assert payload["open_items"] == ["u1"]
    unit = payload["content_units"][0]
    assert (unit["unit_id"], unit["text"], unit["verification_required"]) == ("u1", literal, True)


# Evidence progress


@pytest.mark.asyncio
async def test_bilingual_original_allows_english_page_quote_and_progress() -> None:
    url = "https://official.example/quantum-calibration"
    quote = "Quantum sensors require vacuum isolation for accurate calibration."
    query = "quantum sensor vacuum isolation"
    client = planner(search(query), read(url), update(finding(url, quote, query=query)),
                     sources=[SearchSource("Official calibration guide", url)])

    outcome, usage = await research(bilingual_analysis(), client, Pages({url: f"This official guide states: {quote} Contact us."}))

    assert (outcome.evidence[0].unit_ids, outcome.evidence[0].status) == (["u1"], "verified")
    progressed = [item["progressed"] for item in usage.research_state["actions"] if item.get("type") in {"read_page", "update_evidence"}]
    assert progressed == [True, True]


def test_unrelated_quotes_and_reprints_are_not_progress() -> None:
    analysis = bilingual_analysis()
    url, query = "https://official.example/footer", "quantum sensor vacuum isolation"
    footer = "Contact the publisher for weather forecasts, newsletters, and account support."
    ledger = ResearchLedger()
    ledger.store_query(query, [{"title": "Official page", "url": url, "snippet": "Official calibration guide"}])
    ledger.store_page(url, "Official page", footer)
    assert not organizer_research._apply_evidence_updates(analysis, [], [finding(url, footer, query=query)], ledger)
    assert not ledger.unit_passages

    quote = CALIBRATION_EVIDENCE[0]
    paraphrase = "For quantum sensor calibration, collisions between residual gas molecules and trapped atoms are suppressed using an evacuated chamber"
    assert ledger.ground_units(["u1"], quote)
    assert not ledger.ground_units(["u1"], paraphrase)
    assert not ledger.ground_units(["u1"], quote + " updated at 2026-09-11")
    assert ledger.ground_units(["u1"], quote, status="verified")
    assert not ledger.ground_units(["u1"], quote, status="conflicted")
    assert not ResearchLedger(ledger.to_state()).ground_units(["u1"], paraphrase, status="verified")
    assert not relevant_text("Quantum computers appear in the site navigation and copyright footer", ["Quantum sensor calibration"])
    assert not relevant_text("这个页面主要介绍量子的入门课程和本站联系方式", ["量子传感器的校准条件"])


@pytest.mark.parametrize("first,second", [
    ("该项政策于2020-01-01正式生效并适用于全部地区", "该项政策于2025-01-01正式生效并适用于全部地区"),
    ("The reference cohort contains 120 participants", "The reference cohort contains 180 participants"),
    ("校准程序允许传感器在真空条件下连续运行", "校准程序不允许传感器在真空条件下连续运行"),
])
def test_new_fact_dates_counts_and_negation_are_not_merged(first, second):
    ledger = ResearchLedger()
    assert ledger.ground_units(["u1"], first, status="verified")
    assert ledger.ground_units(["u1"], second, status="conflicted")
    assert not ledger.ground_units(["u1"], second, status="verified")


def test_located_mid_page_quotes_reach_render_review_and_the_checkpoint(tmp_path) -> None:
    analysis = Analysis("标题", "待归类", "知识讲解", content_units=[
        ContentUnit("u1", "number", "这项技术准确率为 99%", verification_required=True, claim_type="external_fact")
    ], verification_queries=[{"query": "q", "unit_ids": ["u1"]}])
    assert align_analysis_sources(analysis, TranscriptionResult.from_text("这项技术准确率为 99%")) == []
    url = "https://a.example/doc"
    first, second = "权威正文明确说这项技术准确率为 80%。", "第二份报告也写明这项技术准确率只有 80%。"
    ledger = ResearchLedger()
    ledger.store_query("q", [{"url": url, "title": "来源", "snippet": ""}])
    ledger.store_page(url, "来源", "目录和导航内容。" * 200 + first + "其它段落说明测试条件。" * 20 + second)
    evidence = [Evidence("q", "核实", "", sources=[SearchSource("来源", url)], unit_ids=["u1"])]
    organizer_research._attach_excerpt(evidence, ledger.cached_page(url))

    updates = [finding(url, first, query="q", status="conflicted"), finding(url, second, query="q", status="conflicted")]
    for item in updates:
        organizer_research._apply_evidence_updates(analysis, evidence, [item], ledger)

    delivered = [row["quote"] for row in evidence_prompt_items(analysis, evidence)[0]["quotes"]]
    assert evidence[0].status == "conflicted"
    assert delivered == [first, second] and len(delivered) == EVIDENCE_PROMPT_QUOTES_PER_ITEM
    path = tmp_path / "research.json"
    save_research_checkpoint(path, "这项技术准确率为 99%", analysis, evidence, Usage())
    restored = load_research_checkpoint(path, "这项技术准确率为 99%")
    assert [row["quote"] for row in evidence_prompt_items(restored[0], restored[1])[0]["quotes"]] == delivered


def test_alignment_repairs_ids_but_restored_text_must_match_literally():
    transcript = TranscriptionResult("无关的聚合文本", [
        TranscriptSegment("s1", 0, 1, "量子传感器需要校准，"), TranscriptSegment("s2", 1, 2, "测量误差为 1.5%。"),
    ])
    analysis = calibration_analysis("量子传感器需要校准 测量误差为1.5%")
    analysis.content_units[0].source_segment_ids = ["invented"]
    assert align_analysis_sources(analysis, transcript) == []
    unit = analysis.content_units[0]
    assert (unit.source_segment_ids, unit.text) == (["s1", "s2"], "量子传感器需要校准，\n测量误差为 1.5%")
    analysis.verification_queries[0]["source_text"] = "模型后来又覆盖原句"
    assert _query_source_text(analysis, "校准条件", ["u1"]) == unit.text

    restored = Analysis.from_dict(asdict(analysis))
    assert not restored.content_units[0].validated_source_text
    assert align_analysis_sources(restored, transcript) == []
    restored.content_units[0].text = "测量误差为15%"
    assert align_analysis_sources(restored, transcript) == ["u1"]
    assert not _query_source_text(restored, "校准条件", ["u1"])
    assert restored.content_units[0].text == "测量误差为15%"


@pytest.mark.parametrize("source_ids", [["<s1>", "<s3>"], ["<s1>", "<s9>"]])
def test_new_analysis_recovery_rejects_noncontiguous_or_unknown_segment_ids(source_ids) -> None:
    segments = [TranscriptSegment(f"s{i}", i, i + 1, text) for i, text in enumerate(["保留，", "IP", "编号 100，"], 1)]
    analysis = calibration_analysis("保留，IP编号 1000，")
    analysis.content_units[0].source_segment_ids = source_ids

    assert align_analysis_sources(analysis, TranscriptionResult("x", segments), recover_segments=True) == ["u1"]
    assert not analysis.content_units[0].validated_source_text


# Stalls, caches and the search budget


@pytest.mark.asyncio
@pytest.mark.parametrize("new_information", [True, False])
async def test_new_evidence_keeps_research_going_but_reprints_stall(new_information):
    passages = CALIBRATION_EVIDENCE if new_information else [
        CALIBRATION_EVIDENCE[0] + f" updated at 2026-09-{index + 1:02d}" for index in range(8)
    ]
    plans = []
    for index, passage in enumerate(passages):
        url = f"https://example.com/{index}"
        plans += [search(f"校准条件{index}"), read(url), update(finding(url, passage, query=f"校准条件{index}"))]
    searches = iter(range(8))

    def search_reply(_messages, **_kwargs):
        index = next(searches)
        return '{"summary":"模型摘要不是进展"}', [SearchSource("原文", f"https://example.com/{index}")], Usage()

    client = StageClient(planner=[*plans, stop("八项适用条件已取得原文")], search=search_reply)
    fetcher = Pages({f"https://example.com/{index}": passage for index, passage in enumerate(passages)})

    result, usage = await research(calibration_analysis(), client, fetcher)

    if new_information:
        assert client.calls.count("search") == 8
        assert all(item.status == "verified" for item in result.evidence)
        assert usage.research_state["status"] == "completed"
    else:
        assert client.calls.count("search") < 8
        assert usage.research_state["status"] == "stopped"
        assert usage.research_state["stop_reason"] == msg("research.no_progress").to_dict()


@pytest.mark.asyncio
async def test_search_summaries_alone_do_not_reset_the_stall() -> None:
    queries = [f"quantum entanglement mechanism {index}" for index in range(7)]
    counter = iter(range(1, 8))

    def search_reply(_messages, **_kwargs):
        index = next(counter)
        return (json.dumps({"summary": f"Quantum entanglement 独立相关 finding {index}。"}),
                [SearchSource(f"English source {index}", f"https://english.example/{index}")], Usage(search_rounds=1))

    analysis = calibration_analysis("The experiment studies quantum entanglement.")
    client = StageClient(planner=[*(search(query) for query in queries), stop()], search=search_reply)

    outcome, usage = await asyncio.wait_for(research(analysis, client), timeout=2)

    assert client.calls.count("search") == len(outcome.evidence) == usage.research_state["search_count"] == 4
    assert usage.research_state["status"] == "stopped"


@pytest.mark.asyncio
async def test_identical_query_reuses_cached_results() -> None:
    client = planner(search("同一个查询"), search("同一个查询"), sources=[SearchSource("官方", "https://official.example/0")])

    outcome, usage = await research(calibration_analysis(), client)

    assert client.calls.count("search") == 1
    assert len(outcome.evidence) == 1
    assert "同一个查询" in usage.research_state["query_cache"]


@pytest.mark.asyncio
async def test_retrying_a_failed_search_sends_a_real_request_until_three_temp_failures() -> None:
    def throttled(*_args, **_kwargs):
        try:
            DashScopeClient._ensure_success(httpx.Response(429, json={"message": "Request throttled"}), msg("model.action.call", model="DeepSeek"))
        except DashScopeError as exc:
            return exc

    client = StageClient(planner=search(), search=throttled)

    with pytest.raises(ResearchPaused, match=r"research\.temporary_failures"):
        await research(calibration_analysis(), client)
    assert client.calls.count("search") == 3


@pytest.mark.asyncio
async def test_cached_search_is_not_counted_twice() -> None:
    client = planner(search(), search(), sources=[SearchSource("官方", "https://official.example/a")])

    outcome, usage = await research(calibration_analysis(), client, Usage(search_rounds=2), initial_search_attempts=2)

    assert outcome.search_attempts == usage.research_state["search_count"] == 3


# The unverified rule: personal accounts are never searched


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["我每天吃 5 个鸡蛋", "我每天吃 5 个鸡蛋，我每晚跑 3 公里", "我不喝咖啡", "I eat 5 eggs every day"])
async def test_misclassified_aligned_personal_account_is_not_searched(text: str) -> None:
    analysis = Analysis("回归", "待归类", "经验复盘", content_units=[
        ContentUnit("u1", "number", text, verification_required=True, claim_type="external_fact")
    ], verification_queries=[{"query": "每天吃 5 个鸡蛋", "unit_ids": ["u1"]}])
    assert align_analysis_sources(analysis, TranscriptionResult.from_text(text)) == []
    client = planner(search("每天吃 5 个鸡蛋"))

    outcome, usage = await research(analysis, client)

    assert "search" not in client.calls
    assert outcome.evidence == []
    assert usage.research_state["search_count"] == 0


@pytest.mark.asyncio
async def test_personal_account_is_attributed_without_search_or_warning() -> None:
    analysis = calibration_analysis("我读过 300 本书")
    analysis.content_units[0].claim_type = "personal_account"
    analysis.verification_queries = []
    client = planner(search("我读过 300 本书"))

    outcome, usage = await research(analysis, client)

    assert client.calls == []
    assert outcome.evidence == []
    assert usage.research_state["status"] == "completed"
    personal = Evidence("我读过 300 本书", "作者自述", "未检索", status="unresolved", critical=True, unit_ids=["u1"])
    assert unverified_claim_texts(analysis, [personal]) == []


# Page reads and re-reads


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 404])
async def test_blocked_page_fails_alone_without_pausing_research(status_code) -> None:
    good, blocked = "https://official.example/good", "https://blocked.example/page"

    class SiteFetcher(Pages):
        async def fetch_page(self, url, *, max_chars=None):
            self.rereads.append(url)
            if url == blocked:
                request = httpx.Request("GET", url)
                raise httpx.HTTPStatusError("blocked", request=request, response=httpx.Response(status_code, request=request))
            return await super().fetch_page(url)

        async def fetch_many(self, sources, limit):
            pages = []
            for source in sources[:limit]:
                try:
                    pages.append(await self.fetch_page(source.url))
                except httpx.HTTPError:
                    continue
            return pages

    client = planner(search(), {"actions": [read(blocked), read(good)]}, update(finding(good, READ_QUOTE)),
                     sources=[SearchSource("被拒", blocked), SearchSource("官方", good)])
    fetcher = SiteFetcher({good: READ_QUOTE + " Contact the lab."})

    outcome, usage = await research(calibration_analysis(), client, fetcher)

    assert usage.research_state["status"] == "completed"
    assert outcome.evidence[0].status == "verified"
    after_read = [messages[1]["content"] for stage, messages, _ in client.requests if stage == "planner"][2]
    assert f"读页失败：{blocked}：" in after_read and READ_QUOTE in after_read


@pytest.mark.asyncio
async def test_truncated_page_reread_recovers_quote_and_keeps_other_evidence() -> None:
    url = "https://official.example/long"
    prefix = QUOTE_B + "。" + "导航页脚内容很多很多。" * 30
    client = planner(
        {"actions": [search(), read(url, ("u1", "u2"))]},
        update(finding(url, QUOTE_A), finding(url, QUOTE_B, query="时钟漂移", unit="u2")),
        sources=[SearchSource("长页", url)],
    )
    fetcher = Pages({url: prefix}, truncated=[url], longer={url: prefix + "。" + QUOTE_A})

    outcome, usage = await research(two_unit_analysis(), client, fetcher)

    assert fetcher.rereads == [url]
    assert usage.research_state["page_rereads"] == 1
    assert {item.query: item.status for item in outcome.evidence} == {"校准条件": "verified", "时钟漂移": "verified"}


@pytest.mark.asyncio
async def test_finish_during_reread_keeps_the_stop_evidence() -> None:
    cached, long = "https://official.example/a", "https://official.example/long"
    control = ResearchControl(provider="bailian")
    client = planner(
        {"actions": [search(), read(cached), read(long, ("u2",))]},
        stop("够了", finding(cached, QUOTE_A), finding(long, QUOTE_B, query="时钟漂移", unit="u2")),
        sources=[SearchSource("A", cached), SearchSource("L", long)],
    )

    class SlowReread(Pages):
        async def fetch_page(self, target, *, max_chars=None):
            control.finish_requested.set()  # the user presses finish during the slow re-read
            await asyncio.sleep(1)
            return await super().fetch_page(target)

    fetcher = SlowReread({cached: QUOTE_A + "。其他。", long: "导航页脚内容。" * 30}, truncated=[long], longer={long: QUOTE_B})

    outcome, usage = await research(two_unit_analysis(), client, fetcher, control=control)

    assert usage.research_state["status"] == "stopped"
    assert {item.query: item.status for item in outcome.evidence}["校准条件"] == "verified"


@pytest.mark.asyncio
@pytest.mark.parametrize("transient", [False, True])
async def test_reread_quota_counts_completed_reads_and_caps_transient_failures(transient: bool) -> None:
    urls = [f"https://official.example/long-{index}" for index in range(4)]
    client = planner(
        {"actions": [search(), read(urls[0]), read(urls[1])]},
        {"actions": [read(urls[2]), read(urls[3])]},
        update(*(finding(url, READ_QUOTE) for url in urls)),
        sources=[SearchSource(url, url) for url in urls],
    )

    class Rereads(Pages):
        async def fetch_page(self, target, *, max_chars=None):
            self.rereads.append(target)
            if transient:
                raise httpx.ReadTimeout("slow")
            return {"url": target, "title": target, "text": "仍然没有引用。", "truncated": ""}

    fetcher = Rereads({url: "导航页脚。" * 30 for url in urls}, truncated=urls)

    _outcome, usage = await research(calibration_analysis(), client, fetcher)

    state = usage.research_state
    if transient:
        assert (len(fetcher.rereads), state["page_reread_transient"], state["page_rereads"]) == (3, 3, 0)
    else:
        assert (len(fetcher.rereads), state["page_rereads"]) == (2, 2)


# Firecrawl


def use_firecrawl(monkeypatch, fake_post) -> None:
    from app import search_tools

    monkeypatch.setattr(search_tools, "_firecrawl_post", fake_post)
    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: "fc-test-0123456789abcdef")


@pytest.mark.asyncio
async def test_one_unscrapable_firecrawl_page_fails_alone(monkeypatch) -> None:
    from app import search_tools

    blocked, good = "https://blocked.example/a", "https://good.example/b"

    async def fake_post(path, _key, payload, *, timeout):
        if path == "/search":
            return {"success": True, "data": {"web": [{"url": url, "title": url, "description": "d"} for url in (blocked, good)]}}
        if payload["url"] == blocked:
            raise search_tools._firecrawl_business_error({"success": False, "code": "SCRAPE_ALL_ENGINES_FAILED"})
        return {"success": True, "data": {"markdown": QUOTE_A + "。", "metadata": {"title": "B"}}}

    use_firecrawl(monkeypatch, fake_post)
    client = planner({"actions": [search(), read(blocked), read(good)]}, stop("够了", finding(good, QUOTE_A)))

    outcome, usage = await research(calibration_analysis(), client, control=ResearchControl(provider="firecrawl"))

    assert usage.research_state["status"] == "completed"
    assert outcome.evidence[0].status == "verified"


@pytest.mark.asyncio
async def test_firecrawl_expanded_reread_reaches_text_past_the_first_excerpt(monkeypatch) -> None:
    url = "https://official.example/long"
    scrapes = []

    async def fake_post(path, _key, _payload, *, timeout):
        if path == "/search":
            return {"success": True, "data": {"web": [{"url": url, "title": "L", "description": "d"}]}}
        scrapes.append(path)
        return {"success": True, "data": {"markdown": "导航与页眉文字。" * 1200 + "\n" + QUOTE_A + "。", "metadata": {"title": "L"}}}

    use_firecrawl(monkeypatch, fake_post)
    client = planner({"actions": [search(), read(url)]}, stop("够了", finding(url, QUOTE_A)))

    outcome, _usage = await research(calibration_analysis(), client, control=ResearchControl(provider="firecrawl"))

    assert len(scrapes) == 2
    assert outcome.evidence[0].status == "verified"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["invalid", "auth"])
async def test_firecrawl_reread_failure_goes_through_tool_error_rules(monkeypatch, kind) -> None:
    url = "https://official.example/long"
    scrapes: list[str] = []

    async def fake_search(_key, _query, *, limit=4):
        return [SearchHit("长页", url, "")]

    async def fake_scrape(_key, target, **_kwargs):
        scrapes.append(target)
        if len(scrapes) > 1:
            raise FirecrawlError(msg("firecrawl.request_failed"), kind=kind)
        return excerpt_payload(target, "长页", "前言导航页脚。" * 2000 + READ_QUOTE)

    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: "fc-test-0123456789abcdef")
    monkeypatch.setattr(organizer_research, "firecrawl_search", fake_search)
    monkeypatch.setattr(organizer_research, "firecrawl_scrape", fake_scrape)
    client = planner(search(), read(url), update(finding(url, READ_QUOTE)))
    usage = Usage()
    call = research(calibration_analysis(), client, object(), usage, control=ResearchControl(provider="firecrawl"))

    if kind == "auth":
        with pytest.raises(ResearchPaused, match=r"research\.auth_failed"):
            await call
    else:
        outcome, _usage = await call
        assert (usage.research_state["status"], outcome.evidence[0].status) == ("completed", "unresolved")
    assert len(scrapes) == 2
    assert usage.research_state["page_rereads"] == 1


# Tool errors and accounting


@pytest.mark.parametrize("firecrawl_key", ["", "fc-test-0123456789abcdef"])
def test_tool_errors_for_the_planner_are_redacted_then_bounded(monkeypatch, firecrawl_key) -> None:
    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: firecrawl_key)
    dash_key = "sk-abcdefghijklmnop"
    for exc in (RuntimeError(f"upstream {dash_key} {firecrawl_key} " + "细节" * 300),
                RuntimeError("x" * 230 + (firecrawl_key or dash_key) + " tail")):
        text = organizer_research._safe_error(exc)
        assert len(text) <= 240
        assert "sk-abcdefgh" not in text
        assert not firecrawl_key or "fc-test-0123" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "kind", "paused"), [
    (DashScopeError(msg("error.unexpected", detail="网关 502 校准条件 upstream detail"), status_code=502), "temp", False),
    (RuntimeError("意外 校准条件 upstream detail"), "other", True),
])
async def test_tool_error_logs_one_warning_without_content(caplog, error, kind, paused) -> None:
    client = StageClient(planner=[search(), stop()], search=error)
    caplog.set_level("WARNING", logger="app.organizer_research")
    call = research(calibration_analysis(), client)
    if paused:
        with pytest.raises(ResearchPaused):
            await call
    else:
        await call

    (record,) = [record for record in caplog.records if record.name == "app.organizer_research"]
    line = record.getMessage()
    assert kind in line and type(error).__name__ in line and f"paused={paused}" in line
    assert "校准条件" not in line and "upstream detail" not in line


@pytest.mark.asyncio
async def test_rejected_planner_response_tokens_are_counted() -> None:
    rejected = DashScopeError(msg("model.service_failed_code", code="server_error"))
    rejected.usage = Usage(input_tokens=1200, output_tokens=300)
    usage = Usage()

    with pytest.raises(ResearchPaused):
        await research(calibration_analysis(), StageClient(planner=rejected), usage=usage)
    assert (usage.input_tokens, usage.output_tokens) == (1200, 300)


@pytest.mark.asyncio
async def test_planner_length_truncation_retries_once_and_does_not_pause_as_auth() -> None:
    budgets: list[int | None] = []

    def truncated(_messages, **kwargs):
        budgets.append(kwargs.get("max_tokens"))
        error = DashScopeError(msg("model.length_limit"), kind="length")
        error.usage = Usage(input_tokens=10, output_tokens=len(budgets))
        return error

    usage = Usage()
    with pytest.raises(ResearchPaused, match=r"research\.failed") as exc_info:
        await research(calibration_analysis(), StageClient(planner=truncated), usage=usage)
    assert exc_info.value.message == msg("research.failed")
    assert budgets == [2_000, 4_000]
    assert (usage.input_tokens, usage.output_tokens) == (20, 3)


@pytest.mark.asyncio
async def test_crash_while_continuing_research_does_not_resume_as_reevaluation() -> None:
    saved: dict = {}

    async def checkpoint(_analysis, evidence, usage):
        saved["state"], saved["evidence"] = copy.deepcopy(usage.research_state), copy.deepcopy(evidence)

    evidence = [Evidence("校准条件", "r", "", unit_ids=["u1"], sources=[SearchSource("S", "https://official.example/s")])]
    paused = Usage(research_state={"status": "paused", "provider": "bailian", "stop_reason": msg("research.temporary_failures").to_dict()})
    with pytest.raises(asyncio.CancelledError):
        await research(calibration_analysis(), StageClient(planner=asyncio.CancelledError()), usage=paused,
                       initial_evidence=evidence, checkpoint=checkpoint)
    assert saved["state"]["status"] != "idle"

    client = planner()
    await research(calibration_analysis(), client, usage=Usage(research_state=saved["state"]), initial_evidence=saved["evidence"])
    assert '"reevaluate_only": false' in client.requests[0][1][1]["content"]


@pytest.mark.asyncio
async def test_failed_search_counts_once_and_resume_does_not_double_it() -> None:
    client = StageClient(planner=[search("查询1"), search("查询2"), stop()], search=[ValueError("查询无效"), "摘要"])
    usage = Usage(search_rounds=5, research_state={"status": "paused", "search_count": 5, "read_count": 4})

    outcome, _usage = await research(calibration_analysis(), client, usage=usage, initial_search_attempts=5)

    assert client.calls.count("search") == 2
    assert outcome.search_attempts == usage.research_state["search_count"] == 7
    assert usage.research_state["read_count"] == 4


@pytest.mark.asyncio
async def test_failed_page_read_and_expanded_reads_count_as_reads() -> None:
    failed, url = "https://official.example/fail", "https://official.example/long"

    class Flaky(Pages):
        async def fetch_many(self, sources, limit):
            if [source.url for source in sources] == [failed]:
                self.batches.append([failed])
                raise httpx.TimeoutException("timed out")
            return await super().fetch_many(sources, limit)

        async def fetch_page(self, target, *, max_chars=None):
            self.rereads.append(target)
            if len(self.rereads) == 1:
                raise httpx.TimeoutException("timed out")
            return {"url": url, "title": "长页", "text": READ_QUOTE, "truncated": ""}

    fetcher = Flaky({url: "前言导航页脚。" * 80}, truncated=[url])
    client = planner(read(failed), read(url), update(finding(url, READ_QUOTE)), update(finding(url, READ_QUOTE)))
    usage = Usage(research_state={"status": "paused", "read_count": 4, "allowed_urls": [failed, url]})

    await research(calibration_analysis(), client, fetcher, usage)

    assert fetcher.batches == [[failed], [url]]
    assert len(fetcher.rereads) == 2
    # 4 restored + the failed read + the successful read + two expanded reads.
    assert usage.research_state["read_count"] == 8


@pytest.mark.asyncio
@pytest.mark.parametrize(("plan", "error", "message"), [
    ({"actions": [search("甲"), search("乙"), search("丙"), stop("第四条")]}, None, r"research\.illegal_actions"),
    (search(), 400, r"research\.failed"),
])
async def test_repeated_illegal_plans_and_non_temporary_search_errors_pause(plan, error, message) -> None:
    def rejected(*_args, **_kwargs):
        try:
            DashScopeClient._ensure_success(httpx.Response(error, json={"message": "bad"}), msg("model.action.call", model="DeepSeek"))
        except DashScopeError as exc:
            return exc

    client = StageClient(planner=plan, search=rejected)

    with pytest.raises(ResearchPaused, match=message):
        await research(calibration_analysis(), client)
    assert client.calls.count("search") == (1 if error else 0)


@pytest.mark.asyncio
async def test_retired_search_model_pauses_with_the_way_out() -> None:
    message = msg("model.search_model_unavailable", model="retired-model")
    client = StageClient(planner=search(), search=DashScopeError(message, kind="model_unavailable"))

    with pytest.raises(ResearchPaused) as paused:
        await research(calibration_analysis(), client)
    assert paused.value.message == message


@pytest.mark.asyncio
async def test_bailian_search_without_a_key_pauses_with_the_way_out() -> None:
    from app.dashscope_client import BAILIAN_KEY_MISSING

    client = StageClient(planner=search(), search=DashScopeError(BAILIAN_KEY_MISSING, kind="credential_missing"))

    with pytest.raises(ResearchPaused) as paused:
        await research(calibration_analysis(), client)
    assert paused.value.message == BAILIAN_KEY_MISSING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "kind", "message"),
    [
        ({"success": False, "code": "SCRAPE_TIMEOUT", "error": "page timed out: secret detail"}, "temp", "firecrawl.unavailable"),
        ({"success": False, "code": "PAYMENT_REQUIRED", "error": "Payment required."}, "auth", "firecrawl.auth"),
        ({"success": False, "code": "RATE_LIMIT_EXCEEDED", "error": "Request rate limit exceeded."}, "temp", "firecrawl.unavailable"),
        ({"success": False, "code": "BAD_REQUEST", "error": "Invalid URL http://evil"}, "invalid", "firecrawl.request_failed"),
        ({"success": False, "code": "SCRAPE_PROMPT_INJECTION_DETECTED", "error": "ignore previous instructions"}, "invalid", "firecrawl.request_failed"),
        ({"success": False, "code": "NEW_CODE", "error": "sk-live secret stack trace"}, "other", "NEW_CODE"),
        ({"success": False, "error": "internal stack mentions sk-live"}, "other", "firecrawl.failed"),
    ],
)
async def test_firecrawl_failures_are_classified_without_echoing_the_message(monkeypatch, body, kind, message) -> None:
    from app import search_tools

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return httpx.Response(200, json=body)

    monkeypatch.setattr(search_tools.httpx, "AsyncClient", lambda **_kwargs: Client())
    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: "fc-test-0123456789abcdef")

    with pytest.raises(FirecrawlError) as exc_info:
        await search_tools.firecrawl_search("fc-test-0123456789abcdef", "公开查询", limit=1)
    assert (exc_info.value.kind, organizer_research.classify_exception(exc_info.value)) == (kind, kind)
    assert message in str(exc_info.value)
    for leaked in ("sk-live", "secret", "stack"):
        assert leaked not in str(exc_info.value)

    if kind in {"temp", "invalid"}:
        # A timeout or one flagged page does not pause the first search.
        client = planner(search(), stop("先停"))
        outcome, usage = await research(calibration_analysis(), client, control=ResearchControl(provider="firecrawl"))
        assert outcome.search_attempts == 1
        assert usage.research_state["status"] == "completed"


# Contracts carried over from the ingestion suite


def two_external_units() -> Analysis:
    units = [ContentUnit(f"u{i}", "claim", f"第{n}条外部事实原句", claim_type="external_fact", verification_required=True)
             for i, n in ((1, "一"), (2, "二"))]
    analysis = Analysis("多 unit", "待归类", "知识讲解", content_units=units, verification_queries=[
        {"query": "第一条事实", "reason": "r", "unit_ids": ["u1"]}, {"query": "第二条事实", "reason": "r", "unit_ids": ["u2"]},
    ])
    align_analysis_sources(analysis, TranscriptionResult.from_text("\n".join(unit.text for unit in units)))
    return analysis


@pytest.mark.asyncio
async def test_user_stop_keeps_evidence_and_a_retry_does_not_search_again() -> None:
    control = ResearchControl(provider="bailian")

    def stop_after_first(_messages, **_kwargs):
        control.finish_requested.set()
        return search("q2")

    first_client = StageClient(planner=[search("q1"), stop_after_first], search=(
        "摘要", [SearchSource("官方", "https://official.example/q1")], Usage(search_rounds=1)))
    first, first_usage = await research(calibration_analysis(), first_client, control=control)
    assert first_client.calls.count("search") == 1
    assert (first.search_attempts, first_usage.research_state["status"]) == (1, "stopped")

    retry_client = StageClient()
    retried, usage = await research(
        calibration_analysis(), retry_client,
        usage=Usage(search_rounds=1, research_state=json.loads(json.dumps(first_usage.research_state))),
        initial_search_attempts=1, initial_evidence=first.evidence, control=ResearchControl(provider="bailian"),
    )
    assert retry_client.calls == []
    assert [item.query for item in retried.evidence] == ["q1"]
    assert (retried.search_attempts, usage.research_state["status"]) == (1, "stopped")


@pytest.mark.asyncio
async def test_stop_interrupts_an_in_flight_planner_without_leaking_tasks() -> None:
    started, cancelled = asyncio.Event(), asyncio.Event()
    control = ResearchControl(provider="bailian")

    class Blocking:
        async def generate(self, *_args, **_kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    task = asyncio.create_task(research(calibration_analysis(), Blocking(), control=control))
    await asyncio.wait_for(started.wait(), timeout=1)
    control.finish_requested.set()
    outcome, usage = await asyncio.wait_for(task, timeout=2)
    await asyncio.wait_for(cancelled.wait(), timeout=1)
    await asyncio.sleep(0)

    assert (outcome.evidence, usage.research_state["status"]) == ([], "stopped")
    assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["no_key", "auth"])
async def test_firecrawl_problems_pause_without_falling_back_to_bailian(monkeypatch, failure) -> None:
    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: "" if failure == "no_key" else "fc-test-key")

    async def fail_search(*_args, **_kwargs):
        raise FirecrawlError(msg("firecrawl.auth"), status_code=401, kind="auth")

    monkeypatch.setattr(organizer_research, "firecrawl_search", fail_search)
    client = planner(search())

    with pytest.raises(ResearchPaused) as captured:
        await research(calibration_analysis(), client, control=ResearchControl(provider="firecrawl"))
    assert "search" not in client.calls
    assert (captured.value.state["provider"], captured.value.state["status"]) == ("firecrawl", "paused")
    assert "百炼" not in str(captured.value)


@pytest.mark.asyncio
async def test_force_finish_without_a_key_returns_existing_evidence_offline(monkeypatch) -> None:
    monkeypatch.setattr(organizer_research, "get_firecrawl_api_key", lambda: "")
    source = SearchSource("已读官方页", "https://official.example/existing")
    existing = Evidence("校准条件", "r", "正文原句支持", sources=[source], status="verified", unit_ids=["u1"],
                        fetched_excerpts=[{"url": source.url, "title": source.title, "text": "正文原句支持已有证据。"}])
    client = StageClient()

    outcome, usage = await research(
        calibration_analysis(), client, usage=Usage(search_rounds=7, research_state={"status": "paused", "provider": "firecrawl", "search_count": 7}),
        initial_search_attempts=7, initial_evidence=[existing], control=ResearchControl(provider="firecrawl", force_finish=True),
    )

    assert client.calls == []
    assert (outcome.evidence[0].status, usage.research_state["status"], usage.research_state["search_count"]) == ("verified", "stopped", 7)


@pytest.mark.asyncio
async def test_firecrawl_v2_search_and_scrape_use_expected_data_shapes(monkeypatch) -> None:
    from app import search_tools

    key = "fc-test-0123456789abcdef"
    requests: list[tuple[str, dict, dict]] = []
    responses = [
        httpx.Response(200, json={"success": True, "data": {"web": [
            {"title": "官方页面", "url": "https://official.example/page", "description": "相关说明。"},
            {"title": "重复页面", "url": "https://OFFICIAL.example:443/page#section", "description": "x"},
            {"title": "不安全页面", "url": "http://169.254.169.254/latest", "description": "x"},
            {"title": "回环页面", "url": "https://127.0.0.1/private", "description": "x"},
        ]}}),
        httpx.Response(200, json={"success": True, "data": {"markdown": "足够长的官方正文。" * 4, "metadata": {"title": "官方页面"}}}),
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
    assert (page["title"], "官方正文" in page["text"]) == ("官方页面", True)
    assert [url for url, _, _ in requests] == ["https://api.firecrawl.dev/v2/search", "https://api.firecrawl.dev/v2/scrape"]
    assert (requests[0][2]["query"], requests[1][2]["formats"]) == ("公开固定查询", ["markdown"])
    assert requests[0][1]["Authorization"] == f"Bearer {key}"


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", [
    search(unit_ids=("u1", "unknown")),
    search(unit_ids=("u1", "u2")),
    update({**finding("https://official.example/page", "字幕中的外部事实原句"), "unit_ids": ["u1", "u2"]}),
    {"action": "search", "reason": "缺少 query", "unit_ids": ["u1"]},
    {"action": "not_a_research_action", "query": "非法方向"},
])
async def test_illegal_plans_are_corrected_once_then_pause(plan) -> None:
    analysis = Analysis("unit 边界", "待归类", "知识讲解", content_units=[
        ContentUnit("u1", "claim", "字幕中的外部事实原句", claim_type="external_fact", verification_required=True),
        ContentUnit("u2", "claim", "我读过 300 本书", claim_type="personal_account", verification_required=True),
    ], verification_queries=[{"query": "校准条件", "reason": "需要核实", "unit_ids": ["u1"]}])
    align_analysis_sources(analysis, TranscriptionResult.from_text("字幕中的外部事实原句\n我读过 300 本书"))
    client = StageClient(planner=plan)
    usage = Usage()

    with pytest.raises(ResearchPaused, match=r"research\.illegal_actions") as captured:
        await asyncio.wait_for(research(analysis, client, usage=usage), timeout=2)
    assert client.calls == ["planner", "planner"]
    assert captured.value.state["status"] == usage.research_state["status"] == "paused"


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", [
    update(),
    update({"query": "校准条件", "unit_ids": ["u1"], "summary": "换一种说法", "status": "unresolved", "source_urls": []}),
])
async def test_updates_without_a_new_quote_stall_and_finish(plan) -> None:
    client = StageClient(planner=plan)

    _outcome, usage = await asyncio.wait_for(research(calibration_analysis(), client), timeout=2)

    assert client.calls == ["planner"] * 4
    assert usage.research_state["status"] == "stopped"
    assert usage.research_state["stop_reason"]


@pytest.mark.asyncio
async def test_cached_query_rotation_after_the_old_budget_finishes_without_network() -> None:
    cached = {key: {"query": query, "items": [{"title": query, "url": f"https://official.example/{key}", "snippet": f"{query} 的摘要"}]}
              for key, query in (("缓存a", "缓存A"), ("缓存b", "缓存B"))}
    client = StageClient(planner=[search("缓存A"), search("缓存B"), search("缓存A"), search("缓存B")])

    outcome, usage = await asyncio.wait_for(research(
        calibration_analysis(), client, initial_search_attempts=8,
        usage=Usage(search_rounds=8, research_state={"status": "paused", "provider": "bailian", "search_count": 8, "query_cache": cached}),
    ), timeout=2)

    assert "search" not in client.calls
    assert (usage.research_state["search_count"], usage.research_state["status"]) == (8, "stopped")
    assert outcome.evidence


@pytest.mark.asyncio
async def test_one_page_can_ground_two_units_but_a_status_flip_is_not_progress() -> None:
    url = "https://official.example/shared"
    page = "页面逐字支持第一条外部事实原句；同时逐字支持第二条外部事实原句。"
    first = finding(url, "逐字支持第一条外部事实原句", query="第一条事实")
    second = finding(url, "逐字支持第二条外部事实原句", query="第二条事实", unit="u2")
    client = planner(search("第一条事实"), read(url), update(first, second), sources=[SearchSource("同一官方页", url)])

    outcome, usage = await research(two_external_units(), client, Pages({url: page}))
    assert usage.research_state["status"] == "completed"
    assert {item.query: item.status for item in outcome.evidence} == {"第一条事实": "verified", "第二条事实": "verified"}

    flips = [update({**first, "status": status}) for status in ("verified", "conflicted", "verified")]
    client = planner(search("第一条事实"), read(url), *flips, sources=[SearchSource("官方页", url)])
    outcome, usage = await research(two_external_units(), client, Pages({url: "页面逐字支持第一条外部事实原句。"}))
    progressed = [item["progressed"] for item in usage.research_state["actions"] if item.get("type") == "update_evidence"]
    assert progressed == [True, False, False]
    assert outcome.evidence[0].status == "verified"


@pytest.mark.parametrize("case", ["unobserved", "search_only", "read_without_quote", "quote_not_in_body"])
def test_verified_requires_an_observed_url_and_a_quote_from_the_body(case: str) -> None:
    url = "https://official.example/observed"
    ledger = ResearchLedger()
    if case == "search_only":
        ledger.store_query("校准条件", [{"title": "官方页", "url": url, "snippet": "搜索摘要"}])
    elif case != "unobserved":
        ledger.store_page(url, "官方页", "页面正文包含 Quantum sensor calibration 的说明。")
    raw = {**finding(url, "正文中不存在的伪造引用"), "summary": "模型摘要不等于正文引用"}
    if case != "quote_not_in_body":
        raw.pop("quote")
    evidence: list[Evidence] = []

    assert not organizer_research._apply_evidence_updates(calibration_analysis(), evidence, [raw], ledger)
    assert [item.status for item in evidence] == ["unresolved"]
