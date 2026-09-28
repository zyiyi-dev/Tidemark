import json
from dataclasses import asdict
from pathlib import Path

from app.config import settings
from app.models import (
    Analysis,
    ContentUnit,
    Evidence,
    SearchSource,
    TranscriptSegment,
    TranscriptionResult,
    VideoMetadata,
    extract_asr_hotwords,
)
from app.organizer_protocols import (
    EVIDENCE_PROMPT_QUOTE_CHARS,
    analysis_skill_excerpt,
    analysis_system_prompt,
    evidence_prompt_items,
    render_skill_excerpt,
    render_system_prompt,
    render_user_prompt,
    staging_note,
    unverified_claim_texts,
)
from app.search_tools import normalize_url
from app.vault_index import RetrievedNote


def test_analysis_token_budget_supports_structured_long_transcripts() -> None:
    assert settings.analysis_max_tokens == 8_000

def test_staging_metadata_is_serialized_as_valid_yaml() -> None:
    staging = staging_note(
        VideoMetadata(
            source_url="https://v.douyin.com/a",
            canonical_url='https://www.douyin.com/video/123?name="quoted"',
            author="作者\n第二行",
        ),
        TranscriptionResult.from_text("足够长的字幕内容"),
    )
    frontmatter = staging.split("---", 2)[1]
    parsed = __import__("yaml").safe_load(frontmatter)
    assert parsed["author"] == "作者\n第二行"
    assert parsed["source"].endswith('name="quoted"')

def test_staging_note_omits_generic_douyin_title() -> None:
    staging = staging_note(
        VideoMetadata(
            source_url="https://v.douyin.com/a",
            canonical_url="https://www.douyin.com/video/123",
            title="抖音视频",
        ),
        TranscriptionResult.from_text("足够长的字幕内容"),
    )

    assert "视频标题：抖音视频" not in staging


def test_staging_note_omits_placeholder_video_title() -> None:
    staging = staging_note(
        VideoMetadata(
            source_url="https://v.douyin.com/a",
            canonical_url="https://www.douyin.com/video/123",
            title="等待获取视频标题",
        ),
        TranscriptionResult.from_text("足够长的字幕内容"),
    )

    assert "等待获取视频标题" not in staging
    assert "视频标题：" not in staging


def test_staging_note_includes_preferred_category_hint() -> None:
    staging = staging_note(
        VideoMetadata(
            source_url="https://v.douyin.com/a",
            canonical_url="https://www.douyin.com/video/123",
            author="示例作者",
        ),
        TranscriptionResult.from_text("足够长的字幕内容"),
        preferred_category="Java",
    )
    parsed = __import__("yaml").safe_load(staging.split("---", 2)[1])
    assert parsed["preferred_category"] == "Java"
    assert "作者常用分类：Java。优先考虑该目录，仍须高置信才选用。" in staging


def test_extract_asr_hotwords_keeps_author_and_latin_terms() -> None:
    assert extract_asr_hotwords(
        "李四",
        "用 Transformer 做中文摘要",
        "介绍 GPT-4 的边界",
    ) == ["李四", "Transformer", "做中文摘要", "介绍", "GPT-4", "的边界"]


def test_staging_note_includes_hotwords_speaker_and_uncertain_spans() -> None:
    staging = staging_note(
        VideoMetadata(
            source_url="https://v.douyin.com/a",
            canonical_url="https://www.douyin.com/video/123",
            title="用 Transformer 做中文摘要",
            author="李四",
        ),
        TranscriptionResult(
            text="第一句。第二句。",
            segments=[
                TranscriptSegment(
                    "s1",
                    0,
                    800,
                    "第一句。",
                    "zh",
                    speaker="说话人1",
                ),
                TranscriptSegment(
                    "s2",
                    900,
                    1600,
                    "准确率很高。",
                    "zh",
                    speaker="说话人2",
                    uncertain_spans=["准确率"],
                ),
            ],
        ),
    )
    assert "已知专名：李四、Transformer、做中文摘要" in staging
    assert "<s1> 说话人1：第一句。" in staging
    assert "[00:00]" not in staging
    assert "低置信：准确率" in staging

def test_analysis_prompt_uses_only_relevant_skill_sections() -> None:
    skill = """# 视频字幕深度整理
## 分类规则
只能选择已有目录。
## 不相关的长篇排版示例
PRIVATE_IRRELEVANT_MARKER
## 联网核实
必要时才搜索。
"""
    prompt = analysis_system_prompt(skill)
    assert "分类规则" in prompt
    assert "联网核实" in prompt
    assert "PRIVATE_IRRELEVANT_MARKER" not in prompt
    assert "现有目录都只是弱匹配时，设置 create_new=true" in prompt
    assert "分类由本次分析一次给出，不要假设还有第二次目录裁决" in prompt
    assert "必须同时符合完整路径" in prompt
    assert "模型不得主动选择" in prompt
    assert "- 待归类：" not in prompt
    assert "已知专名" in prompt
    assert "低置信" in prompt
    assert "相关笔记摘录" not in prompt


def test_default_note_policy_covers_analysis_and_render_excerpts() -> None:
    skill = Path(settings.skill_path).read_text(encoding="utf-8")
    analysis = analysis_skill_excerpt(skill)
    render = render_skill_excerpt(skill)
    assert "分类" in analysis
    assert "联网核实" in analysis
    assert "不得写成确定事实" in analysis
    assert "只有搜过且找到的来源不支持或说法相反的外部事实才算未核实" in analysis
    assert "没搜、没搜到或证据不足都不标" in analysis
    assert "“我每天吃 5 个鸡蛋”" in analysis
    assert "不得因不确定或质量提示而删除" in render
    assert "清洗字幕" in render
    assert "提取信息" in render
    assert "概念辨析" in render
    assert "成品规范" in render
    assert "不得标注口播时间" in render
    assert "可在句末标注口播时间" not in render


def test_default_note_policy_lets_the_ledger_cite_segment_ids() -> None:
    from app.config import ROOT

    skill = (ROOT / "app" / "resources" / "default_note_policy.md").read_text(encoding="utf-8")
    # The analysis prompt lets a whole-segment unit omit text; the Skill must not demand copying.
    assert "text 保留字幕原句" not in skill
    assert "整段引用时 text 可以省略" in skill
    assert "标明 claim_type（个人自述/观点/外部事实/普遍性结论）" in skill
    assert "PRIVATE_IRRELEVANT_MARKER" not in skill


def test_render_system_prompt_forbids_body_timecodes() -> None:
    prompt = render_system_prompt("# 视频字幕深度整理\n## 成品规范\n正文。")
    assert "正文不得标注口播时间" in prompt
    assert "可在句末标注口播时间" not in prompt
    assert "等待获取视频标题" in prompt
    assert "视频中已出现的细节不得因未核实或流程提示而省略" in prompt
    assert "质量提示 Callout" in prompt


def test_analysis_prompt_forbids_placeholder_title() -> None:
    prompt = analysis_system_prompt("# 视频字幕深度整理\n## 分类\n只能选择已有目录。")
    assert "proposed_title 必须根据字幕提炼" in prompt
    assert "等待获取视频标题" in prompt


def test_render_prompt_forbids_asserting_unverified_critical_claims() -> None:
    analysis = Analysis(
        proposed_title="标题",
        category="Java",
        content_type="观点型",
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="number",
                text="准确率为 99%",
                verification_required=True,
            )
        ],
    )
    evidence = [
        Evidence(
            query="准确率 99%",
            reason="核心数字",
            summary="官方数据只有 80%",
            status="conflicted",
            critical=True,
            unit_ids=["u1"],
        )
    ]
    prompt = render_user_prompt("暂存", analysis, evidence)
    assert "准确率为 99%" in prompt
    assert "不得写成确定事实" in prompt
    assert "不得省略" in prompt
    assert "应省略" not in prompt
    assert unverified_claim_texts(analysis, evidence) == ["准确率为 99%"]
    verified = Evidence(
        query="准确率 99%",
        reason="核心数字",
        summary="官方确认",
        sources=[SearchSource("官方", "https://official.example/doc")],
        status="verified",
        critical=True,
        unit_ids=["u1"],
    )
    assert unverified_claim_texts(analysis, [verified]) == []


def test_render_prompt_lists_related_notes_without_excerpts() -> None:
    analysis = Analysis(
        proposed_title="标题",
        category="Java",
        content_type="观点型",
        content_units=[
            ContentUnit(unit_id="u1", kind="claim", text="核心结论"),
        ],
    )
    notes = [
        RetrievedNote(
            "商业/马化腾访谈.md",
            "马化腾访谈",
            "SECRET_EXCERPT_MUST_NOT_LEAK",
        )
    ]
    prompt = render_user_prompt("暂存", analysis, [], related_notes=notes)
    assert "马化腾访谈" in prompt
    assert "商业/马化腾访谈.md" in prompt
    assert "SECRET_EXCERPT_MUST_NOT_LEAK" not in prompt
    assert "[[标题]]" in prompt
    system = render_system_prompt("# 视频字幕深度整理\n", related_notes=notes)
    assert "不得生成 Wiki 链接" not in system
    assert "[[标题]]" in system
    assert "SECRET_EXCERPT_MUST_NOT_LEAK" not in system
    forbidden = render_system_prompt("# 视频字幕深度整理\n")
    assert "不得生成 Wiki 链接" in forbidden

    enhanced = render_user_prompt(
        "暂存",
        analysis,
        [],
        related_notes=notes,
        include_related_excerpts=True,
    )
    assert "SECRET_EXCERPT_MUST_NOT_LEAK" in enhanced


def test_render_skill_excerpt_skips_sections_absent_from_skill() -> None:
    skill = """# 视频字幕深度整理
## 建立纠错线索
PRIVATE_CORRECTION_SECTION
## 选择视觉表达
PRIVATE_VISUAL_SECTION
## 选择结构
结构说明
"""
    render = render_skill_excerpt(skill)
    assert "PRIVATE_CORRECTION_SECTION" not in render
    assert "PRIVATE_VISUAL_SECTION" not in render
    assert "选择结构" in render
    assert "结构说明" in render


def test_render_evidence_payload_caps_quotes_and_omits_full_excerpts() -> None:
    long_text = "摘录" * 4000
    evidence = [
        Evidence(
            query="准确率 99%",
            reason="核心数字",
            summary="官方确认准确率为 99%",
            correction="应为 90%",
            sources=[
                SearchSource("官方", "https://Example.com:443/doc"),
                SearchSource("官方小写", "https://example.com/doc"),
            ],
            fetched_excerpts=[
                {"url": "https://example.com/doc", "text": long_text},
                {"url": "https://example.com/doc", "text": "第二段补充" * 80},
                {"url": "https://example.com/doc", "text": "第三段不应进入" * 80},
            ],
            status="conflicted",
            confidence="high",
            critical=True,
        )
    ]
    analysis = Analysis(
        proposed_title="标题",
        category="Java",
        content_type="观点型",
        content_units=[ContentUnit(unit_id="u1", kind="claim", text="核心结论")],
    )
    prompt = render_user_prompt("暂存", analysis, evidence)
    items = evidence_prompt_items(evidence)
    full = json.dumps([asdict(item) for item in evidence], ensure_ascii=False)
    slim = json.dumps(items, ensure_ascii=False)

    assert long_text not in prompt
    assert "fetched_excerpts" not in prompt
    assert "https://Example.com:443/doc" in prompt
    assert items[0]["query"] == "准确率 99%"
    assert items[0]["status"] == "conflicted"
    assert items[0]["summary"] == "官方确认准确率为 99%"
    assert items[0]["correction"] == "应为 90%"
    assert items[0]["source_urls"] == ["https://Example.com:443/doc"]
    assert normalize_url(items[0]["source_urls"][0]) == "https://example.com/doc"
    assert len(items[0]["quotes"]) == 2
    assert items[0]["quotes"][0]["quote"] == long_text[:EVIDENCE_PROMPT_QUOTE_CHARS]
    assert "第三段不应进入" not in slim
    assert "fetched_excerpts" not in slim
    assert len(full) > 8_000
    assert len(slim) < len(full) // 4


def test_only_associated_unverified_claims_are_hedged():
    analysis = Analysis("标题", "待归类", "知识", content_units=[
        ContentUnit("u1", "number", "上限为 10", verification_required=True),
        ContentUnit("u2", "number", "下限为 2", verification_required=True),
    ], verification_queries=[
        {"query": "upper", "unit_ids": ["u1"]},
        {"query": "lower", "unit_ids": ["u2"]},
    ])
    evidence = [Evidence("upper", "", "", status="verified", unit_ids=["u1"]),
                Evidence("lower", "", "", status="conflicted", critical=True, unit_ids=["u2"])]
    assert unverified_claim_texts(analysis, evidence) == ["下限为 2"]
    restored = Analysis.from_dict({"proposed_title": "标题", "verification_queries": analysis.verification_queries})
    assert restored.verification_queries[0]["unit_ids"] == ["u1"]
    # Contradicting evidence without a unit association marks nothing.
    evidence[1].unit_ids = []
    assert unverified_claim_texts(analysis, evidence) == []


def test_content_type_keeps_the_seven_types_and_folds_the_rest_into_mixed() -> None:
    from app.models import CONTENT_TYPES

    assert CONTENT_TYPES == ("教程操作", "知识讲解", "观点评论", "经验复盘", "清单测评", "资讯事件", "混合型")
    for value in CONTENT_TYPES:
        assert Analysis.from_dict({"content_type": f" {value} "}).content_type == value
    for value in ("观点型", "教程", "", None, 3):
        assert Analysis.from_dict({"content_type": value}).content_type == "混合型"
    assert Analysis.from_dict({}).content_type == "混合型"


def test_analysis_prompt_lists_content_types_by_main_purpose() -> None:
    skill = Path(settings.skill_path).read_text(encoding="utf-8")
    prompt = analysis_system_prompt(skill)
    assert "教程操作、知识讲解、观点评论、经验复盘、清单测评、资讯事件、混合型" in prompt
    assert "按视频的主要目的判断，不按话题判断" in prompt
    # The policy section on judging types reaches analysis, not the writer.
    assert "## 内容类型判断" in analysis_skill_excerpt(skill)
    assert "## 内容类型判断" not in render_skill_excerpt(skill)
    assert "## 选择结构" not in analysis_skill_excerpt(skill)


def test_default_note_policy_gives_the_writer_type_skeletons_and_writing_rules() -> None:
    render = render_skill_excerpt(Path(settings.skill_path).read_text(encoding="utf-8"))
    for skeleton in (
        "教程操作：适用场景和前提",
        "知识讲解：从一个问题切入",
        "观点评论：核心主张",
        "经验复盘：背景",
        "清单测评：对比表",
        "资讯事件：发生了什么",
        "混合型：按内容段落分别套用",
    ):
        assert skeleton in render
    assert "## 写作方式" in render
    assert "内容账本是素材清单，不是文章大纲" in render
    assert "`> [!tip] 补充`" in render
    assert "Mermaid 最多 3 张" in render
    assert "`[!tip] 补充` 最多 4 个" in render
    assert "`（未核实）`" in render
    assert "外部事实仅用于纠错或必要补充" not in render
    assert "无法确认的非关键外部细节直接省略" not in render
    assert "不为凑数补充信息" not in render


def test_render_prompts_teach_writing_and_drop_the_old_transcription_rules() -> None:
    system = render_system_prompt("# 视频字幕深度整理\n")
    for rule in (
        "内容账本是素材清单，不是文章大纲",
        "不按视频口播顺序逐句改写",
        "每个 `##` 回答一个问题",
        "术语第一次出现时解释",
        "Markdown 表格",
        'A["文字"]',
        "首行严格为 `> [!tip] 补充`",
        "除非它们出自联网证据 JSON",
        "不得冒充作者原话",
        "Mermaid 最多 3 张，`[!tip] 补充` 最多 4 个，其它非摘要 Callout 最多 2 个，高亮最多 2 处",
        "“来源不支持”清单中的说法才在句末紧跟写 `（未核实）`",
        "不要自己写 `[!warning] 未核实`",
        "其它句子一律不写 `（未核实）`",
        "核心摘要里不要写清单中的说法",
    ):
        assert rule in system
    for removed in ("Mermaid 最多一张", "外部事实仅用于纠错或必要补充", "无法确认的非关键外部细节直接省略"):
        assert removed not in system

    analysis = Analysis(
        proposed_title="标题",
        category="Java",
        content_type="教程操作",
        content_units=[ContentUnit(unit_id="u1", kind="number", text="准确率为 99%", verification_required=True)],
    )
    evidence = [Evidence(
        query="准确率 99%", reason="核心数字", summary="来源称 80%", status="conflicted", critical=True, unit_ids=["u1"],
    )]
    user = render_user_prompt("暂存", analysis, evidence)
    assert "内容类型：教程操作（按 Skill 中该类型的骨架组织正文）" in user
    assert "内容账本是素材清单，不是文章大纲" in user
    assert "不要自己写警示块" in user
    for removed in ("不得为了凑数重复或补充事实", "外部证据只能用于纠错或必要补充", "建议内容类型"):
        assert removed not in user
