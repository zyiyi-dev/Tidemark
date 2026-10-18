"""The words the system itself writes into a note, in each note language.

A job snapshots its note language (``zh`` or ``en``) in ``details.note_language``
when it is created, and every stage that writes into the note takes its fixed
words from ``wording(language)``: callout titles and their sentences, the summary
heading, the original-title line, quality warnings and YAML values. YAML keys are
the same in both languages, so Obsidian queries work across notes.

Reading is lenient where emitting is strict: the patterns at the end accept either
language's words, so a structure is recognised whichever language wrote it and a
second finalization pass changes nothing. Validation asks for the job's own words.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.messages import MessageValueError, msg

NOTE_LANGUAGES = ("zh", "en")


@dataclass(frozen=True)
class NoteWording:
    language: str
    # How the (Chinese) stage prompts name this language.
    prompt_name: str
    summary_heading: str
    abstract_title: str
    tip_title: str
    unverified_title: str
    # The mark the writer puts after a listed claim; N is the claim's number.
    unverified_mark_example: str
    unverified_mark_bare: str
    unverified_single_suffix: str
    unverified_list_intro: str
    unverified_leftover_intro: str
    # Appended to a warned sentence written in another language than the claim.
    unverified_original: str
    quality_title: str
    quality_intro: str
    original_title_prefix: str
    fallback_note_title: str
    evidence_line: str
    evidence_separator: str
    clause_separator: str
    # Prompt fragment on source labels that tags must not use.
    tag_rule: str
    evidence_status_labels: dict[str, str] = field(default_factory=dict)
    content_type_labels: dict[str, str] = field(default_factory=dict)
    # Quality warnings about the note content; the prefixes mark them as such.
    conflict_prefix: str = ""
    blocked_prefix: str = ""
    listed_conflict_summary: str = ""
    divergence_warning: str = ""
    service_warning: str = ""
    pipeline_fallback_warning: str = ""
    pipeline_conflict_prefix: str = ""
    pipeline_missing_source_prefix: str = ""
    pipeline_check_prefix: str = ""


CHINESE = NoteWording(
    language="zh",
    prompt_name="中文",
    summary_heading="## 总结",
    abstract_title="核心摘要",
    tip_title="补充",
    unverified_title="未核实",
    unverified_mark_example="（未核实 N）",
    unverified_mark_bare="（未核实）",
    unverified_single_suffix="与查到的来源不符，引用或照做前请自行核对。",
    unverified_list_intro="以下说法与查到的来源不符，引用或照做前请自行核对：",
    unverified_leftover_intro="视频中还有以下说法与查到的来源不符，引用或照做前请自行核对：",
    unverified_original="（视频原话：“{claim}”）",
    quality_title="质量提示",
    quality_intro="以下内容仍需人工复核：",
    original_title_prefix="原视频标题：",
    fallback_note_title="未命名视频笔记",
    evidence_line="{title}（{extras}）",
    evidence_separator="，",
    clause_separator="；",
    tag_rule="不用抖音、YouTube、B站、视频、字幕等来源本身，含这些字的主题词可以用（如“视频剪辑”）",
    evidence_status_labels={
        "verified": "已核实",
        "unresolved": "未找到依据",
        "conflicted": "来源不符",
    },
    content_type_labels={},
    conflict_prefix="公开来源与视频说法不一致",
    blocked_prefix="部分内容与外部来源不一致",
    listed_conflict_summary="公开来源与视频说法不一致：部分说法与查到的来源不符，见正文“未核实”提示",
    divergence_warning="视频说法与外部来源有出入，还不能自动改成唯一结论，请人工判断。",
    service_warning="内容复核暂时没完成，相关结论请人工核对。",
    pipeline_fallback_warning="部分内容与外部来源不一致，请人工核对后再采信。",
    pipeline_conflict_prefix="公开来源与视频说法不一致，请谨慎看待",
    pipeline_missing_source_prefix="这条结论还缺权威来源",
    pipeline_check_prefix="这条内容仍需人工核对",
)

ENGLISH = NoteWording(
    language="en",
    prompt_name="英文",
    summary_heading="## Summary",
    abstract_title="Key takeaways",
    tip_title="Added context",
    unverified_title="Unverified",
    unverified_mark_example="(unverified N)",
    unverified_mark_bare="(unverified)",
    unverified_single_suffix=" conflicts with the sources found. Check it yourself before citing or acting on it.",
    unverified_list_intro=(
        "These statements conflict with the sources found. Check them yourself before citing or acting on them:"
    ),
    unverified_leftover_intro=(
        "The video also makes these statements that conflict with the sources found. "
        "Check them yourself before citing or acting on them:"
    ),
    unverified_original=" (in the video: “{claim}”)",
    quality_title="Quality warning",
    quality_intro="These points still need a human check:",
    original_title_prefix="Original video title: ",
    fallback_note_title="Untitled video note",
    evidence_line="{title} ({extras})",
    evidence_separator=", ",
    clause_separator="; ",
    tag_rule="不用 Douyin、YouTube、Bilibili、video、subtitles 等来源本身，含这些词的主题词可以用（如 “video editing”）",
    evidence_status_labels={
        "verified": "verified",
        "unresolved": "no supporting source found",
        "conflicted": "conflicts with sources",
    },
    content_type_labels={
        "教程操作": "tutorial",
        "知识讲解": "explainer",
        "观点评论": "commentary",
        "经验复盘": "retrospective",
        "清单测评": "roundup",
        "资讯事件": "news",
        "混合型": "mixed",
    },
    conflict_prefix="Public sources contradict the video",
    blocked_prefix="Some content conflicts with external sources",
    listed_conflict_summary=(
        "Public sources contradict the video: some statements conflict with the sources found; "
        "see the “Unverified” notes in the text"
    ),
    divergence_warning=(
        "The video and external sources disagree, and no single conclusion can be settled automatically; "
        "judge it yourself."
    ),
    service_warning="The content review did not finish; check the related conclusions yourself.",
    pipeline_fallback_warning="Some content conflicts with external sources; check it before relying on it.",
    pipeline_conflict_prefix="Public sources contradict the video; read with care",
    pipeline_missing_source_prefix="This conclusion still lacks an authoritative source",
    pipeline_check_prefix="This still needs a human check",
)

_WORDINGS = {wording.language: wording for wording in (CHINESE, ENGLISH)}
ALL_WORDINGS = tuple(_WORDINGS.values())


def wording(language: str) -> NoteWording:
    try:
        return _WORDINGS[language]
    except KeyError:
        raise MessageValueError(msg("settings.note_language_invalid")) from None


def content_type_label(content_type: str, language: str) -> str:
    """The YAML value for an analysis content type; the analysis names types in Chinese."""
    return wording(language).content_type_labels.get(content_type, content_type)


# --- Recognition: either language's words ----------------------------------------------------


def _alternatives(values: object) -> str:
    return "|".join(re.escape(value) for value in dict.fromkeys(values))


ABSTRACT_TITLES = _alternatives(item.abstract_title for item in ALL_WORDINGS)
TIP_TITLES = frozenset(item.tip_title for item in ALL_WORDINGS)
UNVERIFIED_TITLES = _alternatives(item.unverified_title for item in ALL_WORDINGS)
# 待核实 is what earlier writers produced for a quality warning.
QUALITY_TITLES = _alternatives([*(item.quality_title for item in ALL_WORDINGS), "待核实"])
SYSTEM_CALLOUT_TITLES = frozenset(
    title for item in ALL_WORDINGS for title in (item.quality_title, item.unverified_title)
)
SUMMARY_HEADING_LINE = re.compile(
    rf"^(?:{_alternatives(item.summary_heading for item in ALL_WORDINGS)})\s*$"
)
ORIGINAL_TITLE_LABEL = r"(?:原视频标题\s*[：:]|Original video title\s*:)"
# （未核实）, （未核实 2）, (unverified 2) …: the number is the claim's place in the writer's list.
UNVERIFIED_MARK = re.compile(r"[（(](?:未核实|unverified)(?:[ \t]*#?(?P<number>\d{1,3}))?[）)]", re.IGNORECASE)
