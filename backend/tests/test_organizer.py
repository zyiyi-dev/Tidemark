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
    VideoMetadata,
)
from app.note_format import NoteFormatter
from app.note_markdown import inner_frontmatter, load_yaml_mapping
from app.organizer import (
    AnalysisParseError,
    QualityGateError,
    TranscriptOrganizer,
    _evidence_url_allowlist,
    evidence_trace,
)
from app.organizer_research import ResearchControl
from app.search_tools import normalize_url, unique_by_url
from app.vault_index import RetrievedNote
from tests.fakes import calibration_analysis as _analysis, idle_progress as _progress


def test_review_record_reports_the_client_review_model() -> None:
    class Client:
        @staticmethod
        def model_name_for_role(role: str) -> str:
            assert role == "review"
            return "custom-ingestion-model"

    usage = Usage()
    TranscriptOrganizer(Client())._record_review(usage, "pass", [])
    assert usage.review_model == "custom-ingestion-model"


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


@pytest.fixture(autouse=True)
def user_confirmed_category_fixture(monkeypatch) -> None:
    """Default organizers in unit tests model an explicitly confirmed user manifest."""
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


def test_analysis_queries_are_normalized() -> None:
    data = {
        "proposed_title": "标题",
        "category": "LLM与AI开发",
        "content_type": "教程型",
        "verification_queries": [
            {"query": "查询一", "reason": "原因一"},
            "查询二",
        ],
    }
    analysis = __import__("app.models", fromlist=["Analysis"]).Analysis.from_dict(data)
    assert analysis.verification_queries[1]["query"] == "查询二"


def test_invalid_analysis_json_preserves_raw_response_for_job_checkpoint() -> None:
    raw_response = '{"proposed_title":]}'
    with pytest.raises(AnalysisParseError, match="分析 JSON 无法解析") as exc_info:
        TranscriptOrganizer._parse_analysis_response(raw_response)
    assert exc_info.value.raw_response == raw_response


@pytest.mark.asyncio
async def test_empty_content_units_retries_once_then_fails(tmp_path: Path) -> None:
    class EmptyLedgerClient:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, messages, **_kwargs):
            self.calls += 1
            return (
                '{"proposed_title":"空账本","content_type":"观点型","tags":["Java","测试","方法"],'
                '"content_units":[],"category_decision":{"path":"Java","confidence":"high",'
                '"reason":"Java 内容","create_new":false},"verification_queries":[]}',
                [],
                Usage(),
            )

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    client = EmptyLedgerClient()
    organizer = TranscriptOrganizer(client, skill)

    async def progress(*_args, **_kwargs):
        return None

    with pytest.raises(AnalysisParseError, match="分析未抽出内容账本") as exc_info:
        await organizer.organize(
            VideoMetadata(
                source_url="https://v.douyin.com/a/",
                canonical_url="https://v.douyin.com/a/",
            ),
            TranscriptionResult.from_text("这是一段足够长的测试字幕，用来验证空账本不能静默合成高置信单元。"),
            progress,
        )
    assert client.calls == 2
    assert "content_units" in exc_info.value.raw_response


@pytest.mark.asyncio
async def test_empty_content_units_retry_recovers(tmp_path: Path) -> None:
    class RecoveringClient:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, messages, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                return (
                    '{"proposed_title":"空账本","content_type":"观点型","tags":["Java","测试","方法"],'
                    '"content_units":[],"category_decision":{"path":"Java","confidence":"high",'
                    '"reason":"Java 内容","create_new":false},"verification_queries":[]}',
                    [],
                    Usage(),
                )
            if "只做分析" in messages[0]["content"] or "content_units" in messages[0]["content"]:
                return (
                    '{"proposed_title":"恢复账本","content_type":"观点型","tags":["Java","测试","方法"],'
                    '"content_units":[{"unit_id":"u1","kind":"claim","text":"核心结论",'
                    '"source_segment_ids":["s1"],"importance":"core","attribution":"author",'
                    '"confidence":"high"}],'
                    '"category_decision":{"path":"Java","confidence":"high","reason":"Java 内容",'
                    '"create_new":false},"verification_queries":[]}',
                    [],
                    Usage(),
                )
            if "质量审校员" in messages[0]["content"] or "目录架构师" in messages[0]["content"]:
                return (
                    '{"status":"pass","reasons":[],"corrected_markdown":"","category_path":"Java"}',
                    [],
                    Usage(),
                )
            return VALID, [], Usage()

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    organizer = TranscriptOrganizer(RecoveringClient(), skill)

    async def progress(*_args, **_kwargs):
        return None

    note, _, analysis, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
        ),
        TranscriptionResult.from_text("这是一段足够长的测试字幕，核心结论是空账本重试后可以恢复。"),
        progress,
    )
    assert [unit.text for unit in analysis.content_units] == ["核心结论"]
    assert note.title == "测试文章"


@pytest.mark.asyncio
async def test_new_analysis_recovers_segments_without_a_second_analysis_call(tmp_path: Path) -> None:
    segments = [
        TranscriptSegment("s1", 0, 1, "这个服务会保留重复重复，"),
        TranscriptSegment("s2", 1, 2, "IP"),
        TranscriptSegment("s3", 2, 3, "地址编号是 100，"),
        TranscriptSegment("s4", 3, 4, "请按原文核实。"),
    ]
    literal = "\n".join(segment.text for segment in segments)
    response = json.dumps(
        {
            "proposed_title": "原句恢复",
            "content_type": "知识型",
            "tags": ["IP地址", "数字", "原句"],
            "content_units": [
                {
                    "unit_id": "u1",
                    "kind": "claim",
                    "text": "这个服务会保留重复，IP地址编号是 1000，请按原文核实。",
                    "source_segment_ids": ["<s1>", "<s2>", "<s3>", "<s4>"],
                    "importance": "core",
                    "attribution": "author",
                    "confidence": "medium",
                    "verification_required": True,
                    "claim_type": "external_fact",
                }
            ],
            "category_decision": {
                "path": "待归类",
                "confidence": "low",
                "reason": "等待确认",
                "create_new": False,
            },
            "verification_queries": [
                {
                    "query": "IP 地址编号",
                    "reason": "数字与专名",
                    "unit_ids": ["u1"],
                }
            ],
        },
        ensure_ascii=False,
    )

    class Client:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def generate(self, messages, **_kwargs):
            system = messages[0]["content"]
            if "你是视频字幕整理工作台的分析器" in system:
                self.calls.append("analysis")
                return response, [], Usage(input_tokens=11, output_tokens=7)
            if "你是视频字幕整理工作台的最终编辑器" in system:
                self.calls.append("render")
                return VALID, [], Usage()
            raise AssertionError("恢复可用时不应调用其它模型阶段")

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    client = Client()
    organizer = TranscriptOrganizer(
        client,
        skill,
        research_control=ResearchControl(force_finish=True),
    )

    async def progress(*_args, **_kwargs):
        return None

    _, usage, analysis, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://v.douyin.com/a/",
        ),
        TranscriptionResult(literal, segments),
        progress,
    )

    assert client.calls == ["analysis", "render"]
    assert usage.input_tokens == 11 and usage.output_tokens == 7
    assert analysis.content_units[0].source_segment_ids == ["s1", "s2", "s3", "s4"]
    assert analysis.content_units[0].text == literal
    assert "1000" not in analysis.content_units[0].text
    assert analysis.verification_queries == []


@pytest.mark.asyncio
async def test_unsearched_critical_claim_is_not_marked_unverified(tmp_path: Path) -> None:
    class ClaimClient:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def generate(self, messages, **_kwargs):
            system = messages[0]["content"]
            if "只做分析" in system:
                self.calls.append("analysis")
                return (
                    '{"proposed_title":"测试文章","content_type":"观点评论",'
                    '"tags":["人工智能","工作流","知识管理"],'
                    '"content_units":[{"unit_id":"u1","kind":"number","text":"准确率为 99%",'
                    '"source_segment_ids":["s1"],"importance":"core","attribution":"author",'
                    '"confidence":"low","verification_required":true,"claim_type":"external_fact"}],'
                    '"category_decision":{"path":"Java","confidence":"high","reason":"Java 内容",'
                    '"create_new":false},'
                    '"verification_queries":[{"query":"准确率 99%","reason":"核心数字",'
                    '"critical":true,"unit_ids":["u1"],"source_text":"准确率为 99%"}]}',
                    [],
                    Usage(),
                )
            if "你是视频字幕核实器" in system:
                self.calls.append("planner")
                return (
                    '{"action":"stop","stop_reason":"没有可追溯来源，保留原句"}',
                    [],
                    Usage(),
                )
            self.calls.append("render")
            return (
                VALID.replace("正文内容。", "作者声称准确率为 99%（未核实）。"),
                [],
                Usage(),
            )

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    client = ClaimClient()
    organizer = TranscriptOrganizer(client, skill)

    async def progress(*_args, **_kwargs):
        return None

    note, _, _, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
            author="示例作者",
            published_at="2026-08-10",
        ),
        TranscriptionResult.from_text("作者声称这项技术的准确率为 99%，但没有给出可核实来源。"),
        progress,
    )
    # No source contradicted the claim, so the writer's own mark is dropped without a warning.
    assert "作者声称准确率为 99%。\n" in note.markdown
    assert "未核实" not in note.markdown
    frontmatter = __import__("yaml").safe_load(note.markdown.split("---", 2)[1])
    assert frontmatter["author"] == "示例作者"
    assert frontmatter["published"] == "2026-08-10"
    assert frontmatter["content_type"] == "观点评论"
    assert frontmatter["verification"] == "not_required"
    assert "http" not in note.markdown.split("---", 2)[2]
    assert client.calls == ["analysis", "planner", "render"]


@pytest.mark.asyncio
async def test_render_uses_related_titles_and_allows_internal_wikilinks(
    tmp_path: Path,
) -> None:
    captured: dict[str, str] = {}
    related = [
        RetrievedNote(
            relative_path="商业/马化腾访谈.md",
            title="马化腾访谈",
            excerpt="SECRET_EXCERPT_MUST_NOT_LEAK",
        )
    ]

    class Client:
        async def generate(self, messages, **_kwargs):
            system = messages[0]["content"]
            user = messages[1]["content"]
            if "只做分析" in system:
                captured["analysis_user"] = user
                return (
                    '{"proposed_title":"测试文章","content_type":"观点型",'
                    '"tags":["人工智能","工作流","知识管理"],'
                    '"content_units":[{"unit_id":"u1","kind":"claim","text":"核心结论",'
                    '"source_segment_ids":["s1"],"importance":"core","attribution":"author",'
                    '"confidence":"high"}],'
                    '"category_decision":{"path":"Java","confidence":"high","reason":"Java 内容",'
                    '"create_new":false},"verification_queries":[]}',
                    [],
                    Usage(),
                )
            if "目录架构师" in system:
                raise AssertionError("分类建议已由首次分析给出，不应调用独立目录架构师")
            captured["render_system"] = system
            captured["render_user"] = user
            return (
                VALID.replace("正文内容。", "参见 [[马化腾访谈]]。"),
                [],
                Usage(),
            )

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    organizer = TranscriptOrganizer(
        Client(),
        skill,
        vault_context_provider=lambda _query: related,
        include_vault_excerpts=True,
    )

    async def progress(*_args, **_kwargs):
        return None

    note, _, _, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
        ),
        TranscriptionResult.from_text("这是一段足够长的测试字幕，核心结论是相关笔记标题进入成文阶段。"),
        progress,
    )
    assert "SECRET_EXCERPT_MUST_NOT_LEAK" not in captured["analysis_user"]
    assert "category_user" not in captured
    assert "SECRET_EXCERPT_MUST_NOT_LEAK" in captured["render_user"]
    assert "马化腾访谈" in captured["render_user"]
    assert "商业/马化腾访谈.md" in captured["render_user"]
    assert "不得生成 Wiki 链接" not in captured["render_system"]
    assert "[[马化腾访谈]]" in note.markdown
    assert "http" not in note.markdown.split("---", 2)[2]


def test_custom_context_provider_does_not_implicitly_authorize_excerpts(tmp_path: Path) -> None:
    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    organizer = TranscriptOrganizer(
        object(), skill, vault_context_provider=lambda _query: []
    )
    assert organizer.include_vault_excerpts is settings.vault_context_enabled


@pytest.mark.asyncio
async def test_semantic_review_retries_invalid_json_once_and_accumulates_usage() -> None:
    class ReviewClient:
        def __init__(self) -> None:
            self.calls = 0
            self.prompts: list[str] = []

        async def generate(self, messages, **_kwargs):
            self.calls += 1
            self.prompts.append(messages[0]["content"])
            if self.calls == 1:
                return '{"status":', [], Usage(input_tokens=10, output_tokens=2)
            return (
                '{"status":"pass","reasons":[],"corrected_markdown":"",'
                '"category_path":""}',
                [],
                Usage(input_tokens=12, output_tokens=3),
            )

    client = ReviewClient()
    organizer = TranscriptOrganizer(client)

    review, usage = await organizer._quality_review(
        TranscriptionResult.from_text("这是一段足够长的测试字幕，用于触发语义复核。"),
        Analysis("测试标题", "测试分类", "知识讲解"),
        [],
        VALID,
        [CategorySpec("测试分类", "", "测试分类")],
    )

    assert client.calls == 2
    assert "上一次响应无法解析" in client.prompts[1]
    assert review.status == "pass"
    assert usage.input_tokens == 22
    assert usage.output_tokens == 5


@pytest.mark.asyncio
async def test_semantic_review_stops_after_one_invalid_json_retry() -> None:
    class ReviewClient:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, _messages, **_kwargs):
            self.calls += 1
            return "不是 JSON", [], Usage(input_tokens=4, output_tokens=1)

    client = ReviewClient()
    organizer = TranscriptOrganizer(client)

    with pytest.raises(QualityGateError, match="语义复核没有返回有效 JSON") as exc_info:
        await organizer._quality_review(
            TranscriptionResult.from_text("这是一段足够长的测试字幕，用于触发语义复核。"),
            Analysis("测试标题", "测试分类", "知识讲解"),
            [],
            VALID,
            [CategorySpec("测试分类", "", "测试分类")],
        )

    assert client.calls == 2
    assert exc_info.value.usage.input_tokens == 8
    assert exc_info.value.usage.output_tokens == 2


@pytest.mark.parametrize("reasons", ["7", '"单个原因"', '{"reason": "x"}'])
@pytest.mark.asyncio
async def test_semantic_review_retries_malformed_reasons_once(reasons: str) -> None:
    class ReviewClient:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, _messages, **_kwargs):
            self.calls += 1
            return f'{{"status":"blocked","reasons":{reasons}}}', [], Usage(input_tokens=4)

    client = ReviewClient()
    organizer = TranscriptOrganizer(client)

    with pytest.raises(QualityGateError, match="语义复核没有返回有效 JSON") as exc_info:
        await organizer._quality_review(
            TranscriptionResult.from_text("这是一段足够长的测试字幕，用于触发语义复核。"),
            Analysis("测试标题", "测试分类", "知识讲解"),
            [],
            VALID,
            [CategorySpec("测试分类", "", "测试分类")],
        )

    assert client.calls == 2
    assert exc_info.value.usage.input_tokens == 8


@pytest.mark.parametrize("field", ["content_units", "verification_queries"])
def test_analysis_with_non_list_collection_is_a_parse_error(field: str) -> None:
    raw_response = f'{{"proposed_title":"标题","{field}":7}}'
    with pytest.raises(AnalysisParseError, match="分析 JSON 无法解析") as exc_info:
        TranscriptOrganizer._parse_analysis_response(raw_response)
    assert exc_info.value.raw_response == raw_response


@pytest.mark.asyncio
async def test_quality_review_evidence_payload_omits_full_excerpts() -> None:
    captured: dict[str, str] = {}
    long_text = "摘录正文" * 1600

    class ReviewClient:
        async def generate(self, messages, **_kwargs):
            captured["user"] = messages[1]["content"]
            return (
                '{"status":"pass","reasons":[],"corrected_markdown":"",'
                '"category_path":"Java"}',
                [],
                Usage(),
            )

    evidence = [
        Evidence(
            query="准确率",
            reason="核心数字",
            summary="官方确认",
            correction="",
            sources=[SearchSource("官方", "https://official.example/doc")],
            fetched_excerpts=[
                {"url": "https://official.example/doc", "text": long_text},
                {"url": "https://official.example/doc", "text": "第二段" * 80},
                {"url": "https://official.example/doc", "text": "第三段" * 80},
            ],
            status="verified",
            confidence="high",
            critical=True,
            attempts=2,
        )
    ]
    organizer = TranscriptOrganizer(ReviewClient())
    await organizer._quality_review(
        TranscriptionResult.from_text("这是一段足够长的测试字幕，用于触发语义复核。"),
        Analysis("测试标题", "Java", "知识讲解"),
        evidence,
        VALID,
        [CategorySpec("Java", "", "Java")],
    )
    payload = json.loads(captured["user"])
    item = payload["evidence"][0]
    assert set(item) == {
        "query",
        "status",
        "summary",
        "correction",
        "source_urls",
        "quotes",
    }
    assert item["query"] == "准确率"
    assert item["source_urls"] == ["https://official.example/doc"]
    assert len(item["quotes"]) == 2
    assert all(len(row["quote"]) <= 200 for row in item["quotes"])
    assert long_text not in captured["user"]
    assert "fetched_excerpts" not in captured["user"]


def test_evidence_allowlist_keeps_literal_urls_and_normalized_identity() -> None:
    from app.search_tools import normalize_url

    literal = "https://Example.com:443/doc"
    evidence = [
        Evidence(
            query="准确率",
            reason="核心数字",
            summary="官方确认",
            sources=[SearchSource("官方", literal)],
            fetched_excerpts=[{"url": "https://EXAMPLE.com/doc", "text": "x" * 100}],
            status="verified",
        )
    ]
    urls = _evidence_url_allowlist(evidence)
    assert literal in urls
    assert "https://EXAMPLE.com/doc" in urls
    assert normalize_url(literal) == "https://example.com/doc"
    assert "https://example.com/doc" in urls

    metadata = VideoMetadata(
        source_url="https://v.douyin.com/a/",
        canonical_url="https://v.douyin.com/a/",
    )
    restored = VALID.replace("正文内容。", f"参见 [官方]({literal})。")
    errors = TranscriptOrganizer._validate_markdown(
        restored, metadata, evidence=evidence
    )
    assert not any("链接" in item for item in errors)

    normalized = VALID.replace("正文内容。", "参见 [官方](https://example.com/doc)。")
    errors = TranscriptOrganizer._validate_markdown(
        normalized, metadata, evidence=evidence
    )
    assert not any("链接" in item for item in errors)

    traces = evidence_trace(
        [
            Evidence(
                query="准确率",
                reason="核心数字",
                summary="官方确认",
                sources=[
                    SearchSource("官方", literal),
                    SearchSource("官方镜像", "https://example.com/doc"),
                ],
                status="verified",
            )
        ]
    )
    assert len(traces) == 1
    assert traces[0]["site"] == "example.com"
    assert unique_by_url(
        [SearchSource("官方", literal), SearchSource("镜像", "https://example.com/doc")],
        lambda source: source.url,
    ) == [SearchSource("官方", literal)]


def test_new_category_suggestion_does_not_require_semantic_review() -> None:
    analysis = Analysis(
        proposed_title="稳定主题",
        category="AI 工具实战/新领域",
        content_type="知识讲解",
        category_decision=CategoryDecision(
            path="AI 工具实战/新领域",
            confidence="high",
            reason="现有目录均为弱匹配",
            reviewed_by="flash",
            create_new=True,
            parent_path="AI 工具实战",
            description="稳定的新领域",
        ),
    )
    assert not TranscriptOrganizer._requires_review(analysis, [])


def test_uncertain_transcript_spans_do_not_require_semantic_review() -> None:
    analysis = Analysis(
        proposed_title="普通观点",
        category="Java",
        content_type="观点型",
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="claim",
                text="保持 API 边界清晰有利于长期维护",
                source_segment_ids=["s1"],
                importance="core",
                attribution="author",
                confidence="high",
            )
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )
    transcription = TranscriptionResult.from_text("这是一段足够长的测试字幕，没有数字。")
    transcription.segments[0].uncertain_spans = ["边界"]
    markdown = VALID.replace("https://v.douyin.com/a/", "https://www.douyin.com/video/abc")
    assert not TranscriptOrganizer._requires_review(analysis, [])


def test_unresolved_evidence_does_not_require_semantic_review() -> None:
    analysis = Analysis(
        proposed_title="普通观点",
        category="Java",
        content_type="观点型",
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="claim",
                text="保持 API 边界清晰有利于长期维护",
                source_segment_ids=["s1"],
                importance="core",
                attribution="author",
                confidence="high",
            )
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )
    evidence = [
        Evidence(
            query="准确率",
            reason="核心数字",
            summary="未确认",
            status="unresolved",
            critical=True,
        )
    ]
    markdown = VALID.replace("https://v.douyin.com/a/", "https://www.douyin.com/video/abc")
    assert not TranscriptOrganizer._requires_review(analysis, evidence)


def test_conflicted_evidence_requires_semantic_review() -> None:
    analysis = Analysis(
        proposed_title="普通观点",
        category="Java",
        content_type="观点型",
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="claim",
                text="保持 API 边界清晰有利于长期维护",
                source_segment_ids=["s1"],
                importance="core",
                attribution="author",
                confidence="high",
                claim_type="external_fact",
            )
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )
    evidence = [
        Evidence(
            query="API 边界",
            reason="核心事实",
            summary="公开来源与视频说法不一致",
            status="conflicted",
            unit_ids=["u1"],
        )
    ]
    markdown = VALID.replace("https://v.douyin.com/a/", "https://www.douyin.com/video/abc")
    assert TranscriptOrganizer._requires_review(analysis, evidence)


def test_empty_evidence_does_not_require_semantic_review() -> None:
    analysis = Analysis(
        proposed_title="普通观点",
        category="Java",
        content_type="观点型",
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="claim",
                text="保持 API 边界清晰有利于长期维护",
                source_segment_ids=["s1"],
                importance="core",
                attribution="author",
                confidence="high",
            )
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )
    assert not TranscriptOrganizer._requires_review(analysis, [])


def test_high_confidence_note_without_risk_does_not_require_semantic_review() -> None:
    analysis = Analysis(
        proposed_title="普通观点",
        category="Java",
        content_type="观点型",
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="number",
                text="这项机制在 2026 年仍然适用",
                source_segment_ids=["s1"],
                importance="core",
                attribution="author",
                confidence="high",
                verification_required=False,
            )
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
            create_new=False,
        ),
    )
    evidence = [
        Evidence(
            query="背景查询",
            reason="补充背景",
            summary="已确认",
            status="verified",
            confidence="high",
            critical=False,
        )
    ]
    assert not TranscriptOrganizer._requires_review(analysis, evidence)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("topic", "expected"),
    [
        ("Java 的并发模型", "Java"),
        ("Python 的类型检查", "编程/Python"),
    ],
)
async def test_adjacent_taxonomy_decisions_preserve_specific_primary_directory(
    topic: str,
    expected: str,
) -> None:
    class NoModelClient:
        async def generate(self, *_args, **_kwargs):
            raise AssertionError("高置信度现有分类不应再次调用模型")

    organizer = TranscriptOrganizer(NoModelClient())
    analysis = Analysis(
        proposed_title=topic,
        category=expected,
        content_type="知识讲解",
        category_decision=CategoryDecision(
            path=expected,
            confidence="high",
            reason=topic,
        ),
    )

    decision = organizer._resolve_category(
        analysis,
        organizer._category_specs(),
    )

    assert decision.path == expected
    assert decision.candidate_path == expected


@pytest.mark.asyncio
async def test_category_spacing_variation_maps_to_registered_directory() -> None:
    class NoModelClient:
        async def generate(self, *_args, **_kwargs):
            raise AssertionError("等价的已登记分类不应再次调用模型")

    organizer = TranscriptOrganizer(NoModelClient())
    analysis = Analysis(
        proposed_title="算法学习路线",
        category="编程/Ｐｙｔｈｏｎ",
        content_type="知识讲解",
        category_decision=CategoryDecision(
            path="编程/Ｐｙｔｈｏｎ",
            confidence="high",
            reason="与学习路线分类高度匹配",
        ),
    )

    decision = organizer._resolve_category(
        analysis,
        organizer._category_specs(),
    )

    assert decision.path == "编程/Python"
    assert decision.candidate_path == "编程/Python"


@pytest.mark.asyncio
async def test_low_confidence_analysis_category_uses_only_system_fallback_directory() -> None:
    class NoExtraModelClient:
        async def generate(self, *_args, **_kwargs):
            raise AssertionError("分类建议已由首次分析给出，不应调用额外模型")

    organizer = TranscriptOrganizer(NoExtraModelClient())
    analysis = Analysis(
        proposed_title="生活经验",
        category="生活技能",
        content_type="知识讲解",
        category_decision=CategoryDecision(
            path="生活技能",
            confidence="low",
            reason="初步候选",
        ),
    )

    decision = organizer._resolve_category(
        analysis,
        organizer._category_specs(),
    )

    assert decision.path == FALLBACK_CATEGORY_PATH
    assert decision.confidence == "low"
    assert decision.candidate_path == "生活技能"
    assert decision.reviewed_by == "flash"


@pytest.mark.asyncio
async def test_analysis_suggests_new_category_without_another_model_call() -> None:
    class NoExtraModelClient:
        async def generate(self, *_args, **_kwargs):
            raise AssertionError("新分类建议已由首次分析给出，不应调用额外模型")

    organizer = TranscriptOrganizer(NoExtraModelClient())
    analysis = Analysis(
        proposed_title="人像摄影中的自然光运用",
        category="摄影与影像",
        content_type="知识讲解",
        content_units=[],
        category_decision=CategoryDecision(
            path="摄影与影像",
            confidence="high",
            reason="现有目录都不覆盖摄影知识",
            create_new=True,
            description="摄影原理、拍摄方法与影像创作实践",
        ),
    )

    decision = organizer._resolve_category(
        analysis,
        organizer._category_specs(),
    )

    assert decision.path == "摄影与影像"
    assert decision.create_new is True
    assert decision.reviewed_by == "flash"


@pytest.mark.asyncio
async def test_category_directory_conflict_falls_back_to_inbox(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    database = Database(tmp_path / "workbench.sqlite3")
    database.initialize()
    for path, _, _ in INITIAL_CATEGORIES:
        (vault / path).mkdir(parents=True, exist_ok=True)
    (vault / "编程").mkdir()
    parent = CategorySpec("编程", "", "用户确认的现有目录", source="user")
    database.reserve_category(parent, "编程")
    database.set_category_status("编程", "active")
    registry = CategoryRegistry(database, vault)
    registry.initialize()
    (vault / "编程" / "冲突目录").mkdir()
    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n", encoding="utf-8")

    class ConflictClient:
        async def generate(self, messages, **_kwargs):
            system = messages[0]["content"]
            if "只做分析" in system:
                return (
                    '{"proposed_title":"冲突目录","content_type":"知识讲解",'
                    '"tags":["人工智能","工作流","知识管理"],'
                    '"content_units":[{"unit_id":"u1","kind":"claim",'
                    '"text":"冲突目录应进入待归类","source_segment_ids":["s1"],'
                    '"importance":"core","attribution":"author","confidence":"high",'
                    '"claim_type":"opinion"}],'
                    '"category_decision":{"path":"编程/冲突目录","confidence":"high",'
                    '"reason":"稳定的新领域","reviewed_by":"flash","create_new":true,'
                    '"parent_path":"编程","description":"稳定的自动化实践领域"},'
                    '"verification_queries":[]}',
                    [],
                    Usage(),
                )
            return VALID, [], Usage()

    organizer = TranscriptOrganizer(ConflictClient(), skill, category_registry=registry)

    async def progress(*_args, **_kwargs):
        return None

    note, _, analysis, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
            title="原视频",
        ),
        TranscriptionResult.from_text("冲突目录应进入待归类。这是一段足够长的字幕，用来验证目录冲突不会阻塞任务。"),
        progress,
    )

    assert note.category == FALLBACK_CATEGORY_PATH
    assert analysis.category == FALLBACK_CATEGORY_PATH
    assert analysis.category_decision is not None
    assert analysis.category_decision.candidate_path == "编程/冲突目录"
    assert analysis.category_decision.create_new is True
    assert note.unresolved == []
    assert (vault / "编程" / "冲突目录").is_dir()


@pytest.mark.asyncio
async def test_content_review_cannot_change_category_safety(tmp_path: Path) -> None:
    class ReviewClient:
        @staticmethod
        def model_name_for_role(_role: str) -> str:
            return settings.review_model

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def generate(self, messages, **_kwargs):
            system_prompt = messages[0]["content"]
            if "知识笔记审校员" in system_prompt:
                self.calls.append("review")
                assert "不要裁决目录" in system_prompt
                return (
                    '{"status":"pass","reasons":[],"corrected_markdown":"",'
                    '"category_path":"待归类"}',
                    [],
                    Usage(input_tokens=5, output_tokens=2),
                )
            self.calls.append("render")
            return VALID, [], Usage(input_tokens=4, output_tokens=2)

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    client = ReviewClient()
    organizer = TranscriptOrganizer(
        client,
        skill,
        research_control=ResearchControl(force_finish=True),
    )
    analysis = Analysis(
        proposed_title="分类边界",
        category="Java",
        content_type="知识讲解",
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="claim",
                text="作者给出一个需要核实的外部事实",
                source_segment_ids=["s1"],
                importance="core",
                attribution="author",
                confidence="high",
                verification_required=True,
                claim_type="external_fact",
            )
        ],
        verification_queries=[
            {
                "query": "外部事实",
                "reason": "核心事实",
                "unit_ids": ["u1"],
                "source_text": "作者给出一个需要核实的外部事实",
            }
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )
    conflict = Evidence(
        query="外部事实",
        reason="核心事实",
        summary="公开来源与视频说法不一致",
        status="conflicted",
        critical=True,
        unit_ids=["u1"],
    )

    async def progress(*_args, **_kwargs):
        return None

    note, usage, _, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://v.douyin.com/a/",
        ),
        TranscriptionResult.from_text("作者给出一个需要核实的外部事实。这是一段字幕，用来验证内容复核不能绕过归档安全规则。"),
        progress,
        initial_analysis=analysis,
        initial_evidence=[conflict],
    )

    assert client.calls == ["render", "review"]
    assert usage.review_used is True
    assert note.category == "Java"


@pytest.mark.asyncio
async def test_organize_preserves_progress_and_checkpoint_order_for_restored_analysis(
    tmp_path: Path,
) -> None:
    class TracingClient:
        @staticmethod
        def model_name_for_role(_role: str) -> str:
            return settings.review_model

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def generate(self, messages, **_kwargs):
            if "知识笔记审校员" in messages[0]["content"]:
                self.calls.append("review")
                return (
                    '{"status":"pass","reasons":[],"corrected_markdown":"",'
                    '"category_path":"待归类"}',
                    [],
                    Usage(input_tokens=5, output_tokens=2),
                )
            self.calls.append("render")
            return VALID, [], Usage(input_tokens=4, output_tokens=2)

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    client = TracingClient()
    organizer = TranscriptOrganizer(
        client,
        skill,
        research_control=ResearchControl(force_finish=True),
    )
    progress_events: list[tuple[str, int, dict[str, object]]] = []
    checkpoint_events: list[tuple[int, int, int]] = []
    order_events: list[str] = []

    async def progress(stage, value, extra):
        progress_events.append((stage, value, dict(extra)))

    async def checkpoint(_analysis, evidence, usage):
        checkpoint_events.append(
            (len(evidence), usage.search_rounds, usage.input_tokens)
        )
        order_events.append("checkpoint")

    async def draft_checkpoint(_markdown):
        order_events.append("draft")

    analysis = Analysis(
        proposed_title="测试文章",
        category="Java",
        content_type="观点型",
        verification_queries=[
            {
                "query": "核实项",
                "reason": "确认事实",
                "critical": False,
                "unit_ids": ["u1"],
                "source_text": "需要核实的观点",
            }
        ],
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="claim",
                text="需要核实的观点",
                source_segment_ids=["s1"],
                importance="core",
                attribution="author",
                confidence="high",
                verification_required=True,
                claim_type="external_fact",
            )
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )
    conflict = Evidence(
        query="核实项",
        reason="确认事实",
        summary="公开来源与视频说法不一致",
        status="conflicted",
        unit_ids=["u1"],
    )

    await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
        ),
        TranscriptionResult.from_text("需要核实的观点。这是一段足够长的测试字幕，用来锁定回调和检查点顺序。"),
        progress,
        initial_analysis=analysis,
        initial_evidence=[conflict],
        checkpoint=checkpoint,
        draft_checkpoint=draft_checkpoint,
    )

    assert client.calls == ["render", "review"]
    assert progress_events == [
        ("联网核实 已停止", 70, {"search_count": 0, "research_state": {
            "provider": "bailian",
            "status": "stopped",
            "search_count": 0,
            "read_count": 0,
            "elapsed_seconds": progress_events[0][2]["research_state"]["elapsed_seconds"],
            "current_query": "",
            "stop_reason": "用户要求跳过检索并生成草稿",
        }}),
        ("按 Skill 生成知识文章", 84, {"search_count": 0}),
        ("复核争议表述", 91, {"search_count": 0}),
    ]
    assert [event[:2] for event in checkpoint_events] == [(1, 0)] * 5
    assert checkpoint_events[-1][2] == 9
    assert order_events == [
        "checkpoint",  # 分类裁决后
        "checkpoint",  # 停止检索后
        "checkpoint",  # 生成成品后
        "draft",  # 复核前保存生成的草稿
        "draft",  # 复核完成后保存草稿
        "checkpoint",  # 复核完成后保存研究检查点
        "draft",  # 质量提示定稿后保存草稿
        "checkpoint",  # 质量提示定稿后保存研究检查点
    ]


@pytest.mark.asyncio
async def test_corrected_review_lands_draft_checkpoint_before_final_save(
    tmp_path: Path,
) -> None:
    corrected = VALID.replace("正文内容。", "复核修正版正文。")

    class ReviewClient:
        @staticmethod
        def model_name_for_role(_role: str) -> str:
            return settings.review_model

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def generate(self, messages, **_kwargs):
            if "知识笔记审校员" in messages[0]["content"]:
                self.calls.append("review")
                return (
                    json.dumps(
                        {
                            "status": "corrected",
                            "reasons": ["已纠正"],
                            "corrected_markdown": corrected,
                            "category_path": "Java",
                        },
                        ensure_ascii=False,
                    ),
                    [],
                    Usage(input_tokens=5, output_tokens=2),
                )
            self.calls.append("render")
            return VALID, [], Usage(input_tokens=4, output_tokens=2)

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    client = ReviewClient()
    organizer = TranscriptOrganizer(
        client,
        skill,
        research_control=ResearchControl(force_finish=True),
    )
    draft_snapshots: list[str] = []
    checkpoint_count = 0

    async def progress(*_args, **_kwargs):
        return None

    async def checkpoint(_analysis, _evidence, _usage):
        nonlocal checkpoint_count
        checkpoint_count += 1

    async def draft_checkpoint(markdown):
        draft_snapshots.append(markdown)

    analysis = Analysis(
        proposed_title="测试文章",
        category="Java",
        content_type="观点型",
        tags=["人工智能", "工作流", "知识管理"],
        verification_queries=[
            {
                "query": "核实项",
                "reason": "确认事实",
                "critical": False,
                "unit_ids": ["u1"],
                "source_text": "需要核实的观点",
            }
        ],
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="claim",
                text="需要核实的观点",
                source_segment_ids=["s1"],
                importance="core",
                attribution="author",
                confidence="high",
                verification_required=True,
                claim_type="external_fact",
            )
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )
    conflict = Evidence(
        query="核实项",
        reason="确认事实",
        summary="公开来源与视频说法不一致",
        status="conflicted",
        unit_ids=["u1"],
    )

    note, _, saved_analysis, saved_evidence = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
        ),
        TranscriptionResult.from_text("需要核实的观点。这是一段足够长的测试字幕，用来验证修正版草稿提前落盘。"),
        progress,
        initial_analysis=analysis,
        initial_evidence=[conflict],
        checkpoint=checkpoint,
        draft_checkpoint=draft_checkpoint,
    )

    assert client.calls == ["render", "review"]
    # 复核完成后必须立即落盘一次草稿：倒数第二个快照（最终保存之前）应已是修正版。
    assert "复核修正版正文" in draft_snapshots[-2]
    # 最终保存位置保留不动，最后一次快照同样是修正版。
    assert "复核修正版正文" in draft_snapshots[-1]
    # 复核前的分类、停止检索和成品各保存一次；复核后保存修正版和最终定稿。
    assert checkpoint_count == 5

    # 模拟崩溃恢复：用倒数第二个快照作为已落盘的草稿。
    restored_markdown = draft_snapshots[-2]

    class NoCallClient:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def generate(self, messages, *, enable_search=False, model=None, **_kwargs):
            self.calls.append(model or "render")
            raise AssertionError("复核修正版草稿已落盘，恢复时不应再调用任何模型")

    restored_client = NoCallClient()
    restored = TranscriptOrganizer(
        restored_client,
        skill,
        research_control=ResearchControl(force_finish=True),
    )

    restored_note, restored_usage, _, _ = await restored.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
            title="原视频",
        ),
        TranscriptionResult.from_text("需要核实的观点。这是一段足够长的测试字幕，用来验证修正版草稿提前落盘。"),
        progress,
        initial_analysis=saved_analysis,
        initial_evidence=saved_evidence,
        initial_usage=Usage(
            review_used=True,
            review_model=settings.review_model,
            review_status="corrected",
            review_reasons=["已纠正"],
        ),
        initial_markdown=restored_markdown,
    )

    assert restored_client.calls == []
    assert "复核修正版正文" in restored_note.markdown
    assert restored_usage.review_status == "corrected"


@pytest.mark.asyncio
async def test_restored_reviewed_markdown_does_not_reinsert_deleted_workflow_warning(
    tmp_path: Path,
) -> None:
    class NoCallClient:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def generate(self, *_args, **_kwargs):
            self.calls.append("unexpected")
            raise AssertionError("恢复的已复核成品不应再调用任何模型")

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    client = NoCallClient()
    organizer = TranscriptOrganizer(
        client,
        skill,
        research_control=ResearchControl(force_finish=True),
    )

    restored_markdown = NoteFormatter.insert_quality_warning(
        VALID.replace("正文内容。", "修正后的正文内容。"),
        ["内容复核已恢复"],
    )
    restored_markdown = NoteFormatter.finalize_markdown(
        restored_markdown,
        fallback_title="测试文章",
        fallback_tags=["人工智能", "工作流", "知识管理"],
        original_title="原视频",
        original_video_url="https://www.douyin.com/video/123",
    )
    analysis = Analysis(
        proposed_title="测试文章",
        category="Java",
        content_type="观点型",
        tags=["人工智能", "工作流", "知识管理"],
        verification_queries=[
            {"query": "已核实查询", "reason": "关键事实", "critical": False}
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )
    restored_evidence = Evidence(
        query="已核实查询",
        reason="关键事实",
        summary="官方确认",
        sources=[SearchSource("官方", "https://official.example/doc")],
        status="verified",
        confidence="high",
        attempts=1,
    )

    async def progress(*_args, **_kwargs):
        return None

    note, usage, _, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
            title="原视频",
        ),
        TranscriptionResult.from_text("这是一段足够长的测试字幕，用来验证已复核成品恢复时不会重复付费复核。"),
        progress,
        initial_analysis=analysis,
        initial_evidence=[restored_evidence],
        initial_usage=Usage(
            review_used=True,
            review_model=settings.review_model,
            review_status="pass",
            review_reasons=["已由 ingestion 内容复核确认"],
        ),
        initial_markdown=restored_markdown,
    )

    assert client.calls == []
    assert "修正后的正文内容。" in note.markdown
    assert "内容复核已恢复" not in note.markdown
    assert note.unresolved == []
    assert usage.review_used is True
    assert usage.review_status == "pass"
    assert usage.review_reasons == ["已由 ingestion 内容复核确认"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "review_status",
    [
        "blocked",
        "unavailable",
    ],
)
async def test_restored_content_warning_is_deduplicated_and_restored_to_unresolved(
    tmp_path: Path,
    review_status: str,
) -> None:
    class NoCallClient:
        async def generate(self, *_args, **_kwargs):
            raise AssertionError("语义终态和成品草稿都已恢复，不应重复调用模型")

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    organizer = TranscriptOrganizer(NoCallClient(), skill)
    warning = "公开来源与视频说法不一致：某项重要事实"
    restored_markdown = NoteFormatter.insert_quality_warning(VALID, [warning])
    restored_markdown = restored_markdown.replace(
        "## 正文",
        (
            "> [!warning] 质量提示\n"
            "> 以下内容仍需人工复核：\n"
            f"> - {warning}\n\n"
            "## 正文"
        ),
    )
    analysis = Analysis(
        proposed_title="测试文章",
        category="Java",
        content_type="观点型",
        tags=["人工智能", "工作流", "知识管理"],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )

    async def progress(*_args, **_kwargs):
        return None

    note, usage, _, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
        ),
        TranscriptionResult.from_text("这是一段足够长的测试字幕，用来验证中断恢复后的质量提示不会丢失或重复。"),
        progress,
        initial_analysis=analysis,
        initial_usage=Usage(
            review_used=True,
            review_model=settings.review_model,
            review_status=review_status,
            review_reasons=["上游服务暂时不可用"],
        ),
        initial_markdown=restored_markdown,
    )

    assert note.markdown.count("> [!warning] 质量提示") == 1
    assert note.unresolved == [warning]
    assert usage.review_status == review_status


@pytest.mark.asyncio
async def test_final_unresolved_exactly_matches_canonical_content_warnings(
    tmp_path: Path,
) -> None:
    class NoCallClient:
        async def generate(self, *_args, **_kwargs):
            raise AssertionError("已恢复语义复核终态时不应重复调用模型")

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    organizer = TranscriptOrganizer(NoCallClient(), skill)
    analysis = Analysis(
        proposed_title="测试文章",
        category="Java",
        content_type="观点型",
        tags=["人工智能", "工作流", "知识管理"],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )

    async def progress(*_args, **_kwargs):
        return None

    note, _, _, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
        ),
        TranscriptionResult.from_text("这是一段足够长的测试字幕，用来验证质量提示的规范化和最终一致性。"),
        progress,
        initial_analysis=analysis,
        initial_usage=Usage(
            review_used=True,
            review_model=settings.review_model,
            review_status="blocked",
            review_reasons=[
                "公开来源与视频说法不一致：这项   事实",
                "公开来源与视频说法不一致：这项 事实",
                "公开来源与视频说法不一致：这项\n事实",
            ],
        ),
        initial_markdown=VALID,
    )

    assert note.unresolved == NoteFormatter.extract_quality_warnings(note.markdown)
    assert note.unresolved == ["公开来源与视频说法不一致：这项 事实"]
    assert note.markdown.count("> - 公开来源与视频说法不一致：这项 事实") == 1


@pytest.mark.asyncio
async def test_restored_review_usage_without_draft_does_not_trigger_unneeded_review(
    tmp_path: Path,
) -> None:
    class ReviewClient:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def generate(self, messages, **_kwargs):
            if "知识笔记审校员" in messages[0]["content"]:
                raise AssertionError("没有真实内容冲突时不得重复调用内容复核")
            self.calls.append("render")
            return VALID, [], Usage(input_tokens=4, output_tokens=2)

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    client = ReviewClient()
    organizer = TranscriptOrganizer(
        client,
        skill,
        research_control=ResearchControl(force_finish=True),
    )

    analysis = Analysis(
        proposed_title="测试文章",
        category="Java",
        content_type="观点型",
        tags=["人工智能", "工作流", "知识管理"],
        verification_queries=[
            {"query": "已核实查询", "reason": "关键事实", "critical": False}
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )
    restored_evidence = Evidence(
        query="已核实查询",
        reason="关键事实",
        summary="官方确认",
        sources=[SearchSource("官方", "https://official.example/doc")],
        status="verified",
        confidence="high",
        attempts=1,
    )

    async def progress(*_args, **_kwargs):
        return None

    note, usage, _, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
            title="原视频",
        ),
        TranscriptionResult.from_text("这是一段足够长的测试字幕，用来验证草稿缺失时已复核记录仍会重新复核。"),
        progress,
        initial_analysis=analysis,
        initial_evidence=[restored_evidence],
        initial_usage=Usage(
            review_used=True,
            review_model=settings.review_model,
            review_status="pass",
            review_reasons=["已由 ingestion 内容复核确认"],
        ),
    )

    assert client.calls == ["render"]
    assert usage.review_used is True
    assert usage.review_status == "pass"
    assert note.title == "测试文章"


@pytest.mark.asyncio
async def test_restored_invalid_draft_attempts_one_repair(tmp_path: Path) -> None:
    class RepairClient:
        calls = 0

        async def generate(self, *_args, **_kwargs):
            type(self).calls += 1
            return VALID, [], Usage()

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    client = RepairClient()
    organizer = TranscriptOrganizer(client, skill)

    async def empty_fetch(*_args, **_kwargs):
        return []

    organizer.fetcher.fetch_many = empty_fetch
    analysis = Analysis(
        proposed_title="恢复草稿",
        category="Java",
        content_type="观点型",
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )

    async def progress(*_args, **_kwargs):
        return None

    note, usage, _, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
            title="原视频",
        ),
        TranscriptionResult.from_text("这是一段足够长的测试字幕，用来确认无效草稿恢复时仍会做一次机械修复。"),
        progress,
        initial_analysis=analysis,
        initial_markdown="---\ntitle: 恢复草稿\n---\n# 恢复草稿\n",
    )

    assert RepairClient.calls >= 1
    assert usage.repair_used is True
    assert NoteFormatter.usable_note_title(note.title)


@pytest.mark.asyncio
async def test_final_validation_failure_does_not_create_category_directory(
    tmp_path: Path,
    monkeypatch,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    database = Database(tmp_path / "workbench.sqlite3")
    database.initialize()
    for path, _, _ in INITIAL_CATEGORIES:
        (vault / path).mkdir(parents=True, exist_ok=True)
    registry = CategoryRegistry(database, vault)
    registry.initialize()
    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")

    class RenderClient:
        async def generate(self, *_args, **_kwargs):
            return VALID, [], Usage()

    organizer = TranscriptOrganizer(RenderClient(), skill, category_registry=registry)
    monkeypatch.setattr(organizer, "_requires_review", lambda *_args: False)
    monkeypatch.setattr(
        "app.organizer.NoteFormatter.insert_quality_warning",
        lambda _markdown, _warnings, **_kwargs: "最终机械验收必然失败",
    )
    analysis = Analysis(
        proposed_title="新分类笔记",
        category="软件工程/交付实践",
        content_type="知识讲解",
        tags=["软件工程", "交付", "实践"],
        category_decision=CategoryDecision(
            path="软件工程/交付实践",
            confidence="high",
            reason="稳定的软件交付主题",
            reviewed_by="flash",
            create_new=True,
            parent_path="软件工程",
            parent_description="软件工程中的通用方法与实践",
            description="软件交付的稳定方法、流程和实践",
        ),
    )

    async def progress(*_args, **_kwargs):
        return None

    with pytest.raises(QualityGateError, match="带质量提示的成品未通过机械验收"):
        await organizer.organize(
            VideoMetadata(
                source_url="https://v.douyin.com/a/",
                canonical_url="https://www.douyin.com/video/123",
            ),
            TranscriptionResult.from_text("这是一段足够长的测试字幕，用来验证最终验收失败前不会创建真实分类目录。"),
            progress,
            initial_analysis=analysis,
        )

    assert not (vault / "软件工程").exists()
    assert database.get_category("软件工程") is None
    assert database.get_category("软件工程/交付实践") is None


@pytest.mark.asyncio
async def test_category_checkpoint_preserves_restored_evidence_across_retry(
    tmp_path: Path,
) -> None:
    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    source = SearchSource("官方", "https://official.example/doc")
    restored = Evidence(
        query="已核实查询",
        reason="关键事实",
        summary="官方确认",
        sources=[source],
        fetched_excerpts=[{"url": source.url, "text": "官方摘录"}],
        status="verified",
        confidence="high",
        attempts=1,
    )
    analysis = Analysis(
        proposed_title="恢复证据",
        category="Java",
        content_type="观点型",
        tags=["Java", "恢复", "证据"],
        verification_queries=[
            {"query": "已核实查询", "reason": "关键事实", "critical": False}
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )

    class ResumeClient:
        def __init__(self) -> None:
            self.search_calls = 0

        async def generate(self, messages, **_kwargs):
            if "你是视频字幕核实器" in messages[0]["content"]:
                self.search_calls += 1
                raise AssertionError("恢复的已核实证据不应触发重复研究")
            return VALID, [], Usage()

    first_client = ResumeClient()
    first = TranscriptOrganizer(
        first_client,
        skill,
        research_control=ResearchControl(force_finish=True),
    )
    saved_evidence: list[Evidence] = []

    async def progress(*_args, **_kwargs):
        return None

    async def crashing_checkpoint(_analysis, evidence, _usage):
        saved_evidence[:] = list(evidence)
        raise RuntimeError("分类检查点后模拟崩溃")

    with pytest.raises(RuntimeError, match="分类检查点后模拟崩溃"):
        await first.organize(
            VideoMetadata(
                source_url="https://v.douyin.com/a/",
                canonical_url="https://www.douyin.com/video/123",
            ),
            TranscriptionResult.from_text("这是一段足够长的测试字幕，用来验证分类阶段崩溃不会清空已经恢复的研究证据。"),
            progress,
            initial_search_attempts=1,
            initial_analysis=analysis,
            initial_evidence=[restored],
            initial_usage=Usage(search_rounds=1),
            checkpoint=crashing_checkpoint,
        )

    assert [item.query for item in saved_evidence] == ["已核实查询"]
    second_client = ResumeClient()
    second = TranscriptOrganizer(
        second_client,
        skill,
        research_control=ResearchControl(force_finish=True),
    )

    note, _, _, evidence = await second.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
        ),
        TranscriptionResult.from_text("这是一段足够长的测试字幕，用来验证分类阶段崩溃不会清空已经恢复的研究证据。"),
        progress,
        initial_search_attempts=1,
        initial_analysis=analysis,
        initial_evidence=saved_evidence,
        initial_usage=Usage(search_rounds=1),
    )

    assert note.title == "测试文章"
    assert [item.query for item in evidence] == ["已核实查询"]
    assert second_client.search_calls == 0


@pytest.mark.asyncio
async def test_blocked_review_reasons_are_rewritten_for_readers(tmp_path: Path) -> None:
    class ReviewClient:
        @staticmethod
        def model_name_for_role(_role: str) -> str:
            return settings.review_model

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def generate(self, messages, **_kwargs):
            system_prompt = messages[0]["content"]
            if "知识笔记审校员" in system_prompt:
                self.calls.append("review")
                return (
                    '{"status":"blocked","reasons":['
                    '"evidence编号[1]对cu-7（校招薪资固定且无议价空间）的核实结果为 conflicted，'
                    '且该evidence confidence为medium且critical为true，但证据材料未提供ref_1/ref_7",'
                    '"成品markdown中「总是提及父母」与cu-5的raw text一致，但证据已标记conflicted"'
                    '],"corrected_markdown":"","category_path":"Java"}',
                    [],
                    Usage(),
                )
            self.calls.append("render")
            return VALID, [], Usage()

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    client = ReviewClient()
    organizer = TranscriptOrganizer(
        client,
        skill,
        research_control=ResearchControl(force_finish=True),
    )

    analysis = Analysis(
        proposed_title="测试文章",
        category="Java",
        content_type="观点型",
        tags=["Java", "求职", "薪资"],
        content_units=[
            ContentUnit(
                unit_id="cu-7",
                kind="claim",
                text="校招薪资固定且无议价空间",
                source_segment_ids=["s1"],
                importance="core",
                attribution="author",
                confidence="medium",
                verification_required=True,
                claim_type="external_fact",
            )
        ],
        verification_queries=[
            {
                "query": "校招薪资",
                "reason": "核心事实",
                "unit_ids": ["cu-7"],
                "source_text": "校招薪资固定且无议价空间",
            }
        ],
        category_decision=CategoryDecision(
            path="Java",
            confidence="high",
            reason="Java 内容",
        ),
    )
    conflict = Evidence(
        query="校招薪资",
        reason="核心事实",
        summary="公开来源与视频说法不一致",
        status="conflicted",
        critical=True,
        unit_ids=["cu-7"],
    )

    async def progress(*_args, **_kwargs):
        return None

    note, usage, _, _ = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/a/",
            canonical_url="https://www.douyin.com/video/123",
        ),
        TranscriptionResult.from_text("校招薪资固定且无议价空间。这是一段测试字幕，用来验证质量提示不会泄漏内部编号。"),
        progress,
        initial_analysis=analysis,
        initial_evidence=[conflict],
    )

    assert client.calls == ["render", "review"]
    joined = "\n".join(note.unresolved)
    assert usage.review_status == "blocked"
    assert any("校招薪资固定且无议价空间" in item for item in note.unresolved)
    assert any("总是提及父母" in item for item in note.unresolved)
    parsed = inner_frontmatter(note.markdown)
    assert parsed is not None
    frontmatter, body = parsed
    fields = load_yaml_mapping(frontmatter)
    assert fields["verification"] == "conflicted"
    assert "conflicted" not in body
    for token in (
        "cu-7",
        "cu-5",
        "ref_1",
        "evidence编号",
        "confidence",
        "critical",
        "raw text",
        "语义复核",
    ):
        assert token not in joined
        assert token not in note.markdown
    assert usage.review_reasons
    assert any("cu-7" in reason for reason in usage.review_reasons)


@pytest.mark.asyncio
async def test_reanalysis_drops_old_verified_conclusion_but_keeps_page_cache(tmp_path) -> None:
    url = "https://official.example/reanalysis"
    transcript = "量子传感器需要真空隔离，并且校准时要记录测量误差。"
    stale = Analysis(
        proposed_title="旧结论",
        category="待归类",
        content_type="知识型",
        content_units=[
            ContentUnit(
                "u1",
                "claim",
                "量子传感器完全不需要校准",
                verification_required=True,
                claim_type="external_fact",
            )
        ],
        verification_queries=[
            {
                "query": "旧查询",
                "reason": "旧外部事实",
                "unit_ids": ["u1"],
                "source_text": "量子传感器完全不需要校准",
            }
        ],
    )
    fresh = Analysis(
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
                "query": "新查询",
                "reason": "新的外部事实",
                "unit_ids": ["u1"],
                "source_text": "量子传感器需要真空隔离",
            }
        ],
    )
    old = Evidence(
        query="旧查询",
        reason="旧外部事实",
        summary="旧页面支持旧结论",
        sources=[SearchSource("旧官方页", url)],
        fetched_excerpts=[
            {"url": url, "title": "旧官方页", "text": "旧页面支持旧结论。"}
        ],
        status="verified",
        confidence="high",
        unit_ids=["u1"],
    )
    page = {
        "url": url,
        "title": "官方校准页",
        "text": "官方资料指出，量子传感器需要真空隔离。",
    }

    class Client:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.planner_calls = 0

        async def generate(self, messages, **kwargs):
            system = messages[0]["content"]
            if "上次账本为空或原句无法与字幕对齐" in system:
                self.calls.append("analysis_retry")
                return json.dumps(asdict(fresh), ensure_ascii=False), [], Usage()
            if "你是视频字幕核实器" in system:
                self.calls.append("planner")
                self.planner_calls += 1
                if self.planner_calls == 1:
                    return (
                        json.dumps(
                            {
                                "action": "read_page",
                                "url": url,
                                "reason": "读取缓存官方页",
                                "unit_ids": ["u1"],
                            },
                            ensure_ascii=False,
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
                                        "query": "新查询",
                                        "reason": "新的外部事实",
                                        "summary": "缓存正文支持新结论",
                                        "status": "verified",
                                        "confidence": "high",
                                        "unit_ids": ["u1"],
                                        "source_urls": [url],
                                        "quote": "量子传感器需要真空隔离",
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                        [],
                        Usage(),
                    )
                return '{"action":"stop","stop_reason":"已重新判断缓存正文"}', [], Usage()
            self.calls.append("render")
            return (
                "---\n"
                "title: 量子传感器校准\n"
                "tags: [量子传感器, 校准, 实验]\n"
                "---\n"
                "# 量子传感器校准\n\n"
                "> [!abstract] 核心摘要\n"
                "> 量子传感器需要真空隔离。\n"
                "> - 校准需隔离环境\n\n"
                "## 正文\n\n"
                "量子传感器需要真空隔离。\n\n"
                "## 总结\n\n"
                "完成。\n",
                [],
                Usage(),
            )

    class UnexpectedFetcher:
        async def fetch_many(self, *_args, **_kwargs):
            raise AssertionError("已有页面缓存时不应重新抓取")

    client = Client()
    organizer = TranscriptOrganizer(
        client,
        tmp_path / "SKILL.md",
        research_control=ResearchControl(provider="bailian"),
    )
    organizer.skill_path.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    organizer.fetcher = UnexpectedFetcher()
    usage = Usage(
        search_rounds=1,
        research_state={
            "provider": "bailian",
            "status": "paused",
            "search_count": 1,
            "page_cache": {url: page},
        },
    )

    note, final_usage, analysis, evidence = await organizer.organize(
        VideoMetadata(
            source_url="https://v.douyin.com/reanalysis/",
            canonical_url="https://www.douyin.com/video/reanalysis",
        ),
        TranscriptionResult.from_text(transcript),
        _progress,
        initial_analysis=stale,
        initial_evidence=[old],
        initial_usage=usage,
    )

    assert client.calls == ["analysis_retry", "planner", "planner", "render"]
    assert analysis.content_units[0].validated_source_text == "量子传感器需要真空隔离"
    assert [item.query for item in evidence] == ["新查询"]
    assert evidence[0].status == "verified"
    assert final_usage.research_state["page_cache"][normalize_url(url)]["url"] == url
    assert final_usage.research_state["status"] == "completed"
    assert "旧结论" not in note.markdown


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.asyncio
async def test_fabricated_analysis_retries_once_then_reports_alignment_failure(tmp_path, resume):
    fake = _analysis("模型捏造的实验结果")
    # A rewritten quote with valid segment IDs is recoverable for new analysis;
    # this regression keeps the actual failure case: an unknown source ID.
    fake.content_units[0].source_segment_ids = ["invented"]

    class Client:
        calls = 0

        async def generate(self, *_args, **_kwargs):
            self.calls += 1
            return json.dumps(asdict(fake), ensure_ascii=False), [], Usage()

    async def progress(*_args):
        pass

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    client = Client()
    organizer = TranscriptOrganizer(client, skill)
    with pytest.raises(AnalysisParseError, match="对齐"):
        await organizer.organize(
            VideoMetadata(
                source_url="https://example.com/video",
                canonical_url="https://example.com/video",
            ),
            TranscriptionResult.from_text("这是一段真实的测试字幕，只说明如何记录当天观察到的天气情况。"),
            progress, initial_analysis=fake if resume else None,
        )
    assert client.calls == (1 if resume else 2)


async def noop(*_args, **_kwargs):
    pass


def test_long_transcripts_do_not_require_review_by_length_alone():
    analysis = Analysis("标题", "待归类", "知识", content_units=[ContentUnit("u1", "claim", "结论", confidence="high")])
    assert not TranscriptOrganizer._requires_review(analysis, [])


@pytest.mark.asyncio
async def test_vault_context_search_does_not_block_event_loop(monkeypatch):
    from app.models import VideoMetadata
    entered = threading.Event()
    release = threading.Event()

    def slow_search(_query):
        entered.set()
        assert release.wait(3)
        return []

    class StopAfterContext:
        async def generate(self, *_args, **_kwargs):
            raise RuntimeError("context completed")

    organizer = TranscriptOrganizer(StopAfterContext(), vault_context_provider=slow_search)
    task = asyncio.create_task(organizer.organize(VideoMetadata("https://v.douyin.com/a", ""), TranscriptionResult.from_text("足够长的字幕内容用于测试异步索引检索是否阻塞工作台。"), noop))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        release.set()
        with pytest.raises(RuntimeError, match="context completed"):
            await task
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


def _billed_rejection(message: str, input_tokens: int, output_tokens: int) -> DashScopeError:
    exc = DashScopeError(message)
    exc.usage = Usage(input_tokens=input_tokens, output_tokens=output_tokens)
    return exc


_TRUNCATED = "模型输出达到长度上限，内容不完整；可在 API 配置中换用输出上限更高的模型，或改用较短视频"


@pytest.mark.asyncio
async def test_truncated_analysis_tokens_reach_the_job_record(tmp_path: Path) -> None:
    class Client:
        async def generate(self, _messages, **_kwargs):
            raise _billed_rejection(_TRUNCATED, 9000, 8000)

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    reports: list[tuple[str, int, dict]] = []

    async def progress(stage, value, extra):
        reports.append((stage, value, dict(extra)))

    with pytest.raises(DashScopeError, match="长度上限"):
        await TranscriptOrganizer(Client(), skill).organize(
            VideoMetadata(source_url="https://v.douyin.com/a/", canonical_url="https://v.douyin.com/a/"),
            TranscriptionResult.from_text("这是一段足够长的测试字幕，用来验证被截断的分析也会计入用量。"),
            progress,
        )
    assert reports[-1] == ("分析字幕与核实需求", 58, {"input_tokens": 9000, "output_tokens": 8000})


_RENDER_LINE = "这是一段足够长的测试字幕，用来验证被截断的成品生成也会计入用量，并在失败前写入研究检查点。"


@pytest.mark.asyncio
async def test_truncated_render_tokens_reach_the_research_checkpoint(tmp_path: Path) -> None:
    analysis = {
        "proposed_title": "截断", "content_type": "知识型", "tags": ["测试", "截断", "用量"],
        "content_units": [{
            "unit_id": "u1", "kind": "claim", "text": _RENDER_LINE,
            "source_segment_ids": ["s1"], "importance": "core", "attribution": "author",
            "confidence": "high", "verification_required": False, "claim_type": "opinion",
        }],
        "category_decision": {"path": "待归类", "confidence": "low", "reason": "测试", "create_new": False},
        "verification_queries": [],
    }

    class Client:
        async def generate(self, messages, **_kwargs):
            if "你是视频字幕整理工作台的分析器" in messages[0]["content"]:
                return json.dumps(analysis, ensure_ascii=False), [], Usage(input_tokens=11, output_tokens=7)
            raise _billed_rejection(_TRUNCATED, 500, 8000)

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    saved: list[tuple[int, int]] = []

    async def checkpoint(_analysis, _evidence, usage):
        saved.append((usage.input_tokens, usage.output_tokens))

    with pytest.raises(DashScopeError, match="长度上限"):
        await TranscriptOrganizer(Client(), skill, research_control=ResearchControl(force_finish=True)).organize(
            VideoMetadata(source_url="https://v.douyin.com/a/", canonical_url="https://v.douyin.com/a/"),
            TranscriptionResult(_RENDER_LINE, [TranscriptSegment("s1", 0, 1, _RENDER_LINE)]),
            _progress,
            checkpoint=checkpoint,
        )
    assert saved[-1] == (511, 8007)


@pytest.mark.asyncio
async def test_rejected_review_retry_carries_both_review_calls() -> None:
    class ReviewClient:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, _messages, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                return '{"status":', [], Usage(input_tokens=10, output_tokens=2)
            raise _billed_rejection(_TRUNCATED, 5, 1)

    with pytest.raises(DashScopeError) as exc_info:
        await TranscriptOrganizer(ReviewClient())._quality_review(
            TranscriptionResult.from_text("这是一段足够长的测试字幕，用于触发语义复核。"),
            Analysis("测试标题", "测试分类", "知识讲解"),
            [],
            VALID,
            [CategorySpec("测试分类", "", "测试分类")],
        )
    usage = exc_info.value.usage
    assert (usage.input_tokens, usage.output_tokens) == (15, 3)


@pytest.mark.asyncio
async def test_only_the_final_render_thinks_and_a_rejected_thinking_request_retries_without_it(
    tmp_path: Path,
) -> None:
    class ThinkingClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, bool]] = []

        async def generate(self, messages, *, enable_thinking=False, **_kwargs):
            system = messages[0]["content"]
            if "只做分析" in system:
                stage = "analysis"
            elif "你是视频字幕核实器" in system:
                stage = "planner"
            elif "知识笔记审校员" in system:
                stage = "review"
            elif "未通过机械验收" in messages[-1]["content"]:
                stage = "repair"
            else:
                stage = "render"
            self.calls.append((stage, enable_thinking))
            if stage == "analysis":
                return (
                    '{"proposed_title":"测试文章","content_type":"知识讲解",'
                    '"tags":["人工智能","工作流","知识管理"],'
                    '"content_units":[{"unit_id":"u1","kind":"number","text":"准确率为 99%",'
                    '"source_segment_ids":["s1"],"importance":"core","attribution":"author",'
                    '"confidence":"low","verification_required":true,"claim_type":"external_fact"}],'
                    '"category_decision":{"path":"Java","confidence":"high","reason":"Java 内容",'
                    '"create_new":false},'
                    '"verification_queries":[{"query":"准确率 99%","reason":"核心数字",'
                    '"critical":true,"unit_ids":["u1"],"source_text":"准确率为 99%"}]}',
                    [],
                    Usage(),
                )
            if stage == "planner":
                return '{"action":"stop","stop_reason":"没有可追溯来源"}', [], Usage()
            if stage == "review":
                return '{"status":"pass","reasons":[],"corrected_markdown":"","category_path":"Java"}', [], Usage()
            if enable_thinking:
                error = DashScopeError("调用DeepSeek失败：enable_thinking is not supported")
                error.status_code = 400
                raise error
            return VALID.replace("正文内容。", "作者声称准确率为 99%。"), [], Usage()

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    client = ThinkingClient()

    note, _, _, _ = await TranscriptOrganizer(client, skill).organize(
        VideoMetadata(source_url="https://v.douyin.com/a/", canonical_url="https://www.douyin.com/video/123"),
        TranscriptionResult.from_text("作者声称这项技术的准确率为 99%，但没有给出可核实来源。"),
        _progress,
    )

    assert "准确率为 99%" in note.markdown
    assert [thinking for stage, thinking in client.calls if stage == "render"] == [True, False]
    others = [(stage, thinking) for stage, thinking in client.calls if stage != "render"]
    assert {"analysis", "planner"} <= {stage for stage, _ in others}
    assert all(not thinking for _, thinking in others)


@pytest.mark.asyncio
async def test_quality_review_does_not_think_and_keeps_supplements_tables_and_diagrams() -> None:
    calls: list[tuple[str, bool]] = []

    class ReviewClient:
        async def generate(self, messages, *, enable_thinking=False, **_kwargs):
            calls.append((messages[0]["content"], enable_thinking))
            return '{"status":"pass","reasons":[],"corrected_markdown":"","category_path":"Java"}', [], Usage()

    review, _ = await TranscriptOrganizer(ReviewClient())._quality_review(
        TranscriptionResult.from_text("第一句。"), _analysis(), [], VALID, [],
    )

    assert review.status == "pass"
    ((system, thinking),) = calls
    assert thinking is False
    for kept in ("`> [!tip] 补充`", "表格", "Mermaid", "`> [!warning] 未核实`"):
        assert kept in system


def _gpt4_analysis() -> Analysis:
    return Analysis(
        proposed_title="测试文章", category="Java", content_type="知识讲解", tags=["Java", "求职", "薪资"],
        content_units=[ContentUnit(
            unit_id="u1", kind="claim", text="GPT-4 于 2022 年发布", source_segment_ids=["s1"],
            importance="core", attribution="author", confidence="medium",
            verification_required=True, claim_type="external_fact",
        )],
        verification_queries=[{"query": "GPT-4 发布时间", "reason": "核心", "unit_ids": ["u1"],
                                "source_text": "GPT-4 于 2022 年发布"}],
        category_decision=CategoryDecision(path="Java", confidence="high", reason="Java"),
    )


async def _organize_with_review(tmp_path: Path, review: dict):
    class ReviewClient:
        @staticmethod
        def model_name_for_role(_role):
            return "review-model"

        async def generate(self, messages, **_kwargs):
            if "知识笔记审校员" in messages[0]["content"]:
                return json.dumps(review, ensure_ascii=False), [], Usage()
            return VALID, [], Usage()

    skill = tmp_path / "SKILL.md"
    skill.write_text("# 视频字幕深度整理\n规则", encoding="utf-8")
    evidence = Evidence(
        query="GPT-4 发布时间", reason="核心", summary="官方公告显示 2023 年发布", status="verified",
        correction="GPT-4 于 2023 年发布", critical=True, unit_ids=["u1"],
        sources=[SearchSource("OpenAI", "https://openai.example/gpt-4")],
    )
    organizer = TranscriptOrganizer(
        ReviewClient(), skill, research_control=ResearchControl(force_finish=True)
    )
    note, usage, _, _ = await organizer.organize(
        VideoMetadata(source_url="https://v.douyin.com/a/", canonical_url="https://www.douyin.com/video/123"),
        TranscriptionResult.from_text("GPT-4 于 2022 年发布。这是一段测试字幕，用来验证复核结论能否到达读者。"),
        _progress,
        initial_analysis=_gpt4_analysis(),
        initial_evidence=[evidence],
    )
    return note, usage


@pytest.mark.asyncio
async def test_blocked_review_reason_without_a_content_prefix_reaches_the_reader(tmp_path: Path) -> None:
    reason = "视频称 GPT-4 于 2022 年发布，但公开资料显示为 2023 年"
    note, usage = await _organize_with_review(
        tmp_path, {"status": "blocked", "reasons": [reason], "corrected_markdown": "", "category_path": "Java"}
    )
    assert usage.review_status == "blocked"
    assert any(reason in item for item in note.unresolved)
    assert reason in note.markdown


@pytest.mark.asyncio
async def test_rejected_correction_is_not_recorded_as_corrected(tmp_path: Path) -> None:
    reason = "视频称 GPT-4 于 2022 年发布，但公开资料显示为 2023 年"
    note, usage = await _organize_with_review(
        tmp_path,
        {"status": "corrected", "reasons": [reason],
         "corrected_markdown": "# 没有 frontmatter\n\nGPT-4 于 2023 年发布。", "category_path": "Java"},
    )
    assert "正文内容。" in note.markdown
    assert usage.review_status == "blocked"
    assert any(reason in item for item in note.unresolved)


def test_resolving_an_inbox_decision_again_does_not_repeat_the_reason() -> None:
    categories = [CategorySpec("待归类", "", "低置信度"), CategorySpec("科技", "", "科技")]
    analysis = Analysis("t", "科技/AI", "知识讲解", category_decision=CategoryDecision(
        path="科技/AI", confidence="low", reason="模型理由"))
    first = TranscriptOrganizer._resolve_category(analysis, categories)
    analysis.category_decision, analysis.category = first, first.path
    second = TranscriptOrganizer._resolve_category(analysis, categories)
    assert second.reason == first.reason == "还不够确定正式归档目录，已放到待归类。 模型理由"
