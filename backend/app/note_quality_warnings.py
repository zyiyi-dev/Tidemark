"""`> [!warning] 质量提示` callouts: reader-facing wording, extraction, removal and placement.

Warnings are written in the note's language (``app.note_language``); callouts and
warning prefixes of either language are recognised when reading a note back.
"""

from __future__ import annotations

import re
from typing import Any

from app.note_language import (
    ENGLISH,
    QUALITY_TITLES,
    SUMMARY_HEADING_LINE,
    UNVERIFIED_MARK,
    NoteWording,
    wording,
)
from app.note_markdown import (
    ABSTRACT_HEADER_LINE,
    CALLOUT_START,
    H1_LINE,
    ORIGINAL_TITLE_LINE,
    fence_line_mask,
    is_fence_open,
)

_PIPELINE_JARGON = re.compile(
    r"(?i)"
    r"(?:(?<![A-Za-z0-9_])content_units?\s*\[\d+\]|(?<![A-Za-z0-9_])content_units?(?![A-Za-z0-9_])|"
    r"evidence\s*编号\s*\[\d+\]|(?<![A-Za-z0-9_])evidence\s*\[\d+\]|(?<![A-Za-z0-9_])evidence(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])cu-\d+(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])unit_id(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])segment_id(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])ref_\d+(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])confidence(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])critical(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])conflicted(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])verified(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])unresolved(?![A-Za-z0-9_])|raw\s*text|"
    r"(?<![A-Za-z0-9_])category_path(?![A-Za-z0-9_])|status\s*=\s*\w+|verification_required|"
    r"(?<![A-Za-z0-9_])markdown(?![A-Za-z0-9_])|内容单元|语义复核|机械验收|复核模型)"
)
# Identifiers that only the pipeline uses; ordinary words ("Markdown", "Verified") are not here.
_INTERNAL_IDS = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:content_units?(?:\s*\[\d+\])?|evidence\s*(?:编号\s*)?\[\d+\]|"
    r"cu-\d+|unit_id|segment_id|ref_\d+|category_path|verification_required)(?![A-Za-z0-9_])|"
    r"status\s*=\s*\w+"
)
_SECTION_LABELS = frozenset(
    {"作者观点", "总结", "核心摘要", "正文", "摘要", "待核实", "参考资料", "Summary", "Key takeaways", "References"}
)
_UNRELIABLE_CORRECTION = re.compile(r"无法可靠修正|无法确定仅保留作者原话|无法产出单一可靠")
_ASSERTED_CLAIM = re.compile(r"断言(.{2,60}?)(?:，但|。)")
_SERVICE_INTERRUPTION = re.compile(r"(服务不可用|暂时不可用|没有返回有效 JSON|上游服务)")
# Internal wording that organizer errors still use.
_WARNING_REWRITES = (
    (r"未通过机械验收", "未通过检查"),
    (r"语义复核", "内容复核"),
)
_OVERALL_QUALITY_WARNING = re.compile(
    r"归档目录|待归类|新目录未安全创建|建议的归档目录|"
    r"内容复核暂时没完成|自动修订不完整|自动修订未通过|"
    r"分类还不够确定|还不够确定正式归档目录|"
    r"部分关键表述未能完成核实|"
    r"请人工核对|仍需人工复核"
)
_LOCAL_QUALITY_WARNING = re.compile(
    r"公开来源与视频说法不一致|还不能自动改成唯一结论|"
    r"部分内容与外部来源不一致|重要证据局限|证据冲突"
    + f"|{re.escape(ENGLISH.conflict_prefix)}|{re.escape(ENGLISH.blocked_prefix)}"
)
_CONTENT_UNRESOLVED_PREFIXES = (
    "公开来源与视频说法不一致",
    "部分内容与外部来源不一致",
    "视频说法与外部来源有出入",
    "还不能自动改成唯一结论",
    "重要证据局限",
    ENGLISH.conflict_prefix,
    ENGLISH.blocked_prefix,
    ENGLISH.divergence_warning,
)
_WORKFLOW_WARNING_PREFIXES = (
    "归档目录“",
    '归档目录"',
    "归档目录”",
    "归档目录仍需人工复核",
    "新目录未安全创建",
    "原计划的归档目录",
    "建议的归档目录",
    "还不够确定正式归档目录",
    "分类还不够确定",
    "内容复核认为原归档目录",
    "内容复核暂时没完成",
    "自动修订不完整",
    "自动修订未通过",
    "部分关键表述未能完成核实",
    "这条内容仍需人工核对",
    "这条结论还缺权威来源",
    "关键内容尚未完成核实",
    "本笔记已写入，但以下内容仍需人工复核",
    "以下内容仍需人工复核",
    "语义复核未完成",
    "Pro 无法高置信度",
    "Pro 未能给出高置信度",
    "Pro 语义复核否定",
    "联网核实失败",
    "本轮联网核实失败",
    "联网请求未返回可追溯来源",
    ENGLISH.service_warning,
    ENGLISH.pipeline_missing_source_prefix,
    ENGLISH.pipeline_check_prefix,
)
_COMPACT_QUALITY_PUNCT = re.compile(r"[\s\u3000。．.!！,，、;；:：?？'\"“”‘’「」（）()]+")
_QUALITY_WARNING_HEADER = re.compile(rf"^>\s*\[!warning\]\s*(?:{QUALITY_TITLES})\s*$", re.IGNORECASE)
_QUALITY_WARNING_INTRO_LINE = re.compile(
    r">\s*(?:(?:本笔记已写入，但)?以下内容仍需人工复核：|"
    + re.escape(ENGLISH.quality_intro)
    + r")\s*"
)
_QUOTE_BULLET = re.compile(r"^>\s*-\s+(.+?)\s*$")


def _collapse_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def compact_quality_text(text: str) -> str:
    """Punctuation/whitespace-free form used to match warnings and claims against the body."""
    return _COMPACT_QUALITY_PUNCT.sub("", UNVERIFIED_MARK.sub("", str(text)))


# --- Reader-facing wording -------------------------------------------------------------------


def _jargon(language: str) -> re.Pattern[str]:
    # In English prose "evidence", "verified" or "critical" are ordinary words; only
    # the pipeline's own identifiers count as jargon there.
    return _PIPELINE_JARGON if language == "zh" else _INTERNAL_IDS


def _has_pipeline_talk(text: str, *, language: str) -> bool:
    return bool(_jargon(language).search(text) or "复核模型" in text)


def _clean_extracted_claim(text: str, *, language: str) -> str:
    quote_chars = r"[‘'「\"“”’」]" if language == "zh" else r"[\"“”]"
    cleaned = re.sub(quote_chars + "{2,}", "、" if language == "zh" else ", ", str(text))
    cleaned = re.sub(quote_chars, "", cleaned)
    cleaned = _jargon(language).sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ：:，,。.;；")
    if len(cleaned) < 2 or cleaned in _SECTION_LABELS or _has_pipeline_talk(cleaned, language=language):
        return ""
    return cleaned


def _extract_reader_claim(text: str, *, language: str) -> str:
    asserted = _ASSERTED_CLAIM.search(text)
    if asserted:
        claim = _clean_extracted_claim(asserted.group(1), language=language)
        if claim:
            return claim
    quoted = (
        r"[‘'「\"“]([^'’」\"”]{2,160})[’'」\"”]" if language == "zh" else r"[\"“]([^\"”]{2,160})[\"”]"
    )
    quotes = [_clean_extracted_claim(item, language=language) for item in re.findall(quoted, text)]
    quotes = [item for item in quotes if item]
    if quotes:
        return max(quotes, key=len)
    parenthetical = re.search(
        r"(?:cu-\d+|u\d+|s\d+|evidence[^\s]*)[（(]([^）)]{4,80})[）)]",
        text,
        re.IGNORECASE,
    )
    if parenthetical:
        claim = _clean_extracted_claim(parenthetical.group(1), language=language)
        if claim:
            return claim
    cleaned = _jargon(language).sub(" ", text)
    cleaned = re.sub(r"[（(][^）)]{0,24}[）)]", " ", cleaned)
    return _clean_extracted_claim(cleaned, language=language) if len(cleaned) >= 8 else ""


def _rewrite_pipeline_talk(text: str, words: NoteWording) -> str:
    fallback = words.pipeline_fallback_warning
    claim = _extract_reader_claim(text, language=words.language)
    if not claim:
        return fallback
    separator = "：" if words.language == "zh" else ": "
    if re.search(r"conflicted|不一致|证伪|事实性错误|contradict|conflict", text, re.IGNORECASE):
        rewritten = f"{words.pipeline_conflict_prefix}{separator}{claim}"
    elif re.search(r"缺[乏少].*来源|未核实|无法.*修正|lacks?\b.*source|unverified", text, re.IGNORECASE):
        rewritten = f"{words.pipeline_missing_source_prefix}{separator}{claim}"
    else:
        rewritten = f"{words.pipeline_check_prefix}{separator}{claim}"
    return fallback if _has_pipeline_talk(rewritten, language=words.language) else rewritten


def humanize_quality_warning(warning: str, *, language: str) -> str:
    words = wording(language)
    text = _collapse_whitespace(str(warning))
    if not text:
        return ""
    for pattern, replacement in _WARNING_REWRITES:
        text = re.sub(pattern, replacement, text)
    text = re.sub(r"\s+", " ", text).strip(" ：:")
    if not text:
        return ""
    if _SERVICE_INTERRUPTION.search(text):
        return words.service_warning
    if _UNRELIABLE_CORRECTION.search(text):
        return words.divergence_warning
    if _is_content_unresolved_text(text):
        # Already reader-facing: keep the claim's words, drop only internal identifiers.
        text = re.sub(r"[（(]\s*[)）]", "", _INTERNAL_IDS.sub("", text))
        return re.sub(r"(?<=[：:])\s+" if language == "zh" else r"(?<=：)\s+", "", _collapse_whitespace(text))
    if _has_pipeline_talk(text, language=language):
        return _rewrite_pipeline_talk(text, words)
    return text


def humanize_quality_warnings(warnings: list[str], *, language: str) -> list[str]:
    humanized = (humanize_quality_warning(warning, language=language) for warning in warnings)
    return list(dict.fromkeys(value for value in humanized if value))


def _is_content_unresolved_text(humanized: str) -> bool:
    return humanized.startswith(_CONTENT_UNRESOLVED_PREFIXES)


def content_unresolved_warnings(warnings: list[str] | None, *, language: str) -> list[str]:
    """Humanized, de-duplicated warnings about the note content itself (not the workflow)."""
    humanized = (humanize_quality_warning(warning, language=language) for warning in warnings or [])
    return list(dict.fromkeys(value for value in humanized if _is_content_unresolved_text(value)))


def is_workflow_quality_warning(warning: str, *, language: str) -> bool:
    raw = _collapse_whitespace(str(warning))
    if not raw:
        return False
    humanized = humanize_quality_warning(raw, language=language)
    if _is_content_unresolved_text(humanized):
        return False
    text = humanized or raw
    return (
        raw.startswith(_WORKFLOW_WARNING_PREFIXES)
        or text.startswith(_WORKFLOW_WARNING_PREFIXES)
        or bool(_SERVICE_INTERRUPTION.search(text))
    )


# --- Existing callout blocks -----------------------------------------------------------------


def _quality_warning_blocks(lines: list[str]) -> list[tuple[int, int]]:
    """(header index, end) of each unfenced 质量提示/待核实 callout.

    The block body is the run of non-blank `>` lines after the header, up to the next
    callout marker.
    """
    fenced = fence_line_mask(lines)
    blocks: list[tuple[int, int]] = []
    index = 0
    while index < len(lines):
        if fenced[index] or not _QUALITY_WARNING_HEADER.match(lines[index]):
            index += 1
            continue
        end = index + 1
        while (
            end < len(lines)
            and lines[end].strip()
            and lines[end].startswith(">")
            and not CALLOUT_START.match(lines[end])
        ):
            end += 1
        blocks.append((index, end))
        index = end
    return blocks


def _quote_warning_text(line: str) -> str:
    bullet = _QUOTE_BULLET.match(line)
    if bullet:
        return _collapse_whitespace(bullet.group(1))
    return _collapse_whitespace(re.sub(r"^>\s?", "", line))


def extract_quality_warnings(markdown: str, *, language: str) -> list[str]:
    lines = markdown.splitlines()
    return content_unresolved_warnings(
        [
            _quote_warning_text(lines[index])
            for start, end in _quality_warning_blocks(lines)
            for index in range(start + 1, end)
        ],
        language=language,
    )


def remove_quality_warnings(markdown: str) -> str:
    """Drop each 质量提示 header with its leading intro/bullet lines; never strip body text by keywords."""
    lines = markdown.splitlines()
    dropped: set[int] = set()
    for start, end in _quality_warning_blocks(lines):
        stop = start + 1
        while stop < end and (
            re.match(r"^>\s*-\s+", lines[stop]) or _QUALITY_WARNING_INTRO_LINE.fullmatch(lines[stop])
        ):
            stop += 1
        dropped.update(range(start, stop))
        if stop < len(lines) and not lines[stop].strip():
            dropped.add(stop)
    result = [line for index, line in enumerate(lines) if index not in dropped]
    return "\n".join(result).rstrip() + ("\n" if markdown.endswith("\n") else "")


# --- Placement -------------------------------------------------------------------------------


def quality_warning_anchor_texts(units: list[Any] | None) -> list[str]:
    texts = (_collapse_whitespace(str(getattr(unit, "text", "") or "")) for unit in units or [])
    return [text for text in texts if text]


def _quality_warning_locator(warning: str) -> str:
    min_len = 4 if _LOCAL_QUALITY_WARNING.search(warning) else 6
    parts = [part.strip() for part in re.split(r"[：:]", warning) if part.strip()]
    if len(parts) < 2:
        return ""
    for candidate in (parts[-1], "：".join(parts[1:])):
        if len(compact_quality_text(candidate)) >= min_len and candidate not in _SECTION_LABELS:
            return candidate
    return ""


def _quality_warning_block_lines(warnings: list[str], words: NoteWording) -> list[str]:
    return [
        f"> [!warning] {words.quality_title}",
        f"> {words.quality_intro}",
        *["> - " + warning for warning in warnings],
        "",
    ]


def _quality_warning_match_plan(warning: str, anchors: list[str]) -> tuple[list[str], int]:
    """Body substrings that locate `warning`, plus the index of the first matching anchor."""
    needles: list[str] = []
    anchor_index = 10**9
    locator = _quality_warning_locator(warning)
    warning_compact = compact_quality_text(warning)
    locator_compact = compact_quality_text(locator) if locator else ""
    if len(locator_compact) >= 6:
        needles.append(locator_compact)
    for index, anchor in enumerate(anchors):
        compact = compact_quality_text(anchor)
        if len(compact) < 4:
            continue
        if compact in warning_compact or (
            locator_compact and (compact in locator_compact or locator_compact in compact)
        ):
            needles.append(compact)
            anchor_index = min(anchor_index, index)
    return list(dict.fromkeys(needles)), anchor_index


def _skip_callout_body(lines: list[str], index: int, end: int) -> int:
    """First index at/after `index` that is not a quote/blank continuation line."""
    while index < end and (lines[index].startswith(">") or not lines[index].strip()):
        if CALLOUT_START.match(lines[index]):
            break
        index += 1
    return index


def _iter_placeable_spans(lines: list[str], start: int, end: int) -> list[tuple[int, int]]:
    """Paragraph/heading spans in [start, end) that a local warning may follow."""
    spans: list[tuple[int, int]] = []
    fenced = fence_line_mask(lines)
    index = start
    while index < end:
        line = lines[index]
        if fenced[index] or not line.strip():
            index += 1
            continue
        if CALLOUT_START.match(line):
            index = _skip_callout_body(lines, index + 1, end)
            continue
        if H1_LINE.match(line) or ORIGINAL_TITLE_LINE.match(line):
            index += 1
            continue
        if re.match(r"^#{2,6}\s+", line):
            spans.append((index, index + 1))
            index += 1
            continue
        block_start = index
        index += 1
        while index < end:
            nxt = lines[index]
            if (
                not nxt.strip()
                or re.match(r"^#{1,6}\s+", nxt)
                or CALLOUT_START.match(nxt)
                or is_fence_open(nxt)
            ):
                break
            index += 1
        spans.append((block_start, index))
    return spans


def _frontmatter_end_index(lines: list[str]) -> int:
    if not lines or lines[0].strip() != "---":
        return 0
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return index + 1
    return 0


def _fallback_head_index(lines: list[str]) -> int:
    """Line after frontmatter, H1 and 原视频标题: where head warnings go without an abstract."""
    index = _frontmatter_end_index(lines)
    while index < len(lines) and not lines[index].strip():
        index += 1
    if index < len(lines) and H1_LINE.match(lines[index]):
        index += 1
    if index < len(lines) and not lines[index].strip():
        index += 1
    if index < len(lines) and ORIGINAL_TITLE_LINE.match(lines[index]):
        index += 1
    return index


def _body_search_regions(lines: list[str], abstract_index: int) -> list[tuple[int, int]]:
    """Body before `## 总结`, then the summary section, searched in that order."""
    if abstract_index >= 0:
        body_start = _skip_callout_body(lines, abstract_index + 1, len(lines))
    else:
        body_start = _fallback_head_index(lines)
    summary_index = next(
        (index for index, line in enumerate(lines) if SUMMARY_HEADING_LINE.match(line)),
        len(lines),
    )
    return [(body_start, summary_index), (summary_index, len(lines))]


def _locate_quality_warning(
    lines: list[str],
    warning: str,
    anchors: list[str],
    abstract_index: int,
) -> tuple[int, int] | None:
    """(line to insert after, anchor order) for a warning whose claim is found in the body."""
    needles, anchor_index = _quality_warning_match_plan(warning, anchors)
    if not needles:
        return None

    def block_priority(block_start: int, block_end: int) -> int:
        block = [line for line in lines[block_start:block_end] if line.strip()]
        if block and all(line.startswith(">") for line in block):
            return 2
        if re.match(r"^#{2,6}\s+", lines[block_start]):
            return 1
        return 0

    for start, end in _body_search_regions(lines, abstract_index):
        hits: list[tuple[int, int]] = []
        for block_start, block_end in _iter_placeable_spans(lines, start, end):
            compact = compact_quality_text("".join(lines[block_start:block_end]))
            if any(needle in compact for needle in needles):
                hits.append((block_priority(block_start, block_end), block_end - 1))
        if hits:
            return min(hits)[1], anchor_index
    return None


def _insert_head_quality_warnings(
    lines: list[str], abstract_index: int, warnings: list[str], words: NoteWording
) -> None:
    if abstract_index < 0:
        _insert_local_quality_warnings(lines, _fallback_head_index(lines) - 1, warnings, words)
        return
    insert_at = abstract_index + 1
    while insert_at < len(lines) and (lines[insert_at].startswith(">") or not lines[insert_at].strip()):
        insert_at += 1
    blank_start = insert_at
    while blank_start > abstract_index + 1 and not lines[blank_start - 1].strip():
        blank_start -= 1
    del lines[blank_start:insert_at]
    insert_at = blank_start
    if insert_at > 0 and lines[insert_at - 1].startswith(">"):
        lines.insert(insert_at, "")
        insert_at += 1
    lines[insert_at:insert_at] = _quality_warning_block_lines(warnings, words)


def _insert_local_quality_warnings(
    lines: list[str], insert_after: int, warnings: list[str], words: NoteWording
) -> None:
    insert_at = insert_after + 1
    blank_end = insert_at
    while blank_end < len(lines) and not lines[blank_end].strip():
        blank_end += 1
    del lines[insert_at:blank_end]
    chunk = _quality_warning_block_lines(warnings, words)
    if insert_at > 0 and lines[insert_at - 1].strip():
        chunk = ["", *chunk]
    lines[insert_at:insert_at] = chunk


def insert_quality_warning(
    markdown: str,
    warnings: list[str],
    *,
    anchors: list[str] | None = None,
    language: str,
) -> str:
    """Rebuild all 质量提示 callouts: local ones after the paragraph they concern, the rest at the head."""
    words = wording(language)
    merged_warnings = content_unresolved_warnings(
        [*extract_quality_warnings(markdown, language=language), *warnings], language=language
    )
    markdown = remove_quality_warnings(markdown)
    if not merged_warnings:
        return markdown
    lines = markdown.rstrip().splitlines()
    fenced = fence_line_mask(lines)
    abstract_index = next(
        (
            index
            for index, line in enumerate(lines)
            if not fenced[index] and ABSTRACT_HEADER_LINE.match(line)
        ),
        -1,
    )
    anchor_list = [_collapse_whitespace(str(item)) for item in anchors or [] if str(item).strip()]
    head: list[str] = []
    placed: list[tuple[int, int, int, str]] = []
    for original_index, warning in enumerate(merged_warnings):
        located = None
        if not _OVERALL_QUALITY_WARNING.search(warning):
            located = _locate_quality_warning(lines, warning, anchor_list, abstract_index)
        if located is None:
            head.append(warning)
        else:
            placed.append((located[0], located[1], original_index, warning))
    groups: dict[int, list[str]] = {}
    for line_index, _anchor, _order, warning in sorted(placed):
        groups.setdefault(line_index, []).append(warning)
    for line_index in sorted(groups, reverse=True):
        _insert_local_quality_warnings(lines, line_index, groups[line_index], words)
    if head:
        _insert_head_quality_warnings(lines, abstract_index, head, words)
    return "\n".join(lines).rstrip() + "\n"
