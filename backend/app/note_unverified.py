"""`> [!warning] 未核实` callouts for the system's claim list (claims sources contradicted).

The model marks listed sentences with a trailing （未核实）. Finalization removes each mark
and puts a warning callout after the block (paragraph, list, table) that holds the sentence.
A mark on a sentence no listed claim covers is dropped without a warning, and so is an
item of an existing callout (one the model wrote itself); a callout left empty is removed.
Claims the note never marked are matched verbatim or listed in one callout before `## 总结`.
Running it again on its own output changes nothing.
"""

from __future__ import annotations

import itertools
import re
from bisect import bisect_right

from app.note_markdown import (
    ABSTRACT_HEADER_LINE,
    CALLOUT_START,
    H1_LINE,
    ORIGINAL_TITLE_LINE,
    fence_line_mask,
    is_fence_open,
    previous_nonempty_line,
    split_frontmatter_block,
)
from app.note_quality_warnings import UNVERIFIED_MARK, compact_quality_text

UNVERIFIED_HEADER = "> [!warning] 未核实"
_UNVERIFIED_HEADER_LINE = re.compile(r"^>\s*\[!warning\]\s*未核实\s*$", re.IGNORECASE)
_QUALITY_HEADER_LINE = re.compile(r"^>\s*\[!warning\]\s*(?:质量提示|待核实)\s*$", re.IGNORECASE)
_SINGLE_SUFFIX = "与查到的来源不符，引用或照做前请自行核对。"
_LIST_INTRO = "以下说法与查到的来源不符，引用或照做前请自行核对："
_LEFTOVER_INTRO = "视频中还有以下说法与查到的来源不符，引用或照做前请自行核对："
_SINGLE_ITEM = re.compile(r"^>\s*“(.+)”" + re.escape(_SINGLE_SUFFIX) + r"\s*$")
_LIST_ITEM = re.compile(r"^>\s*-\s+(.+?)\s*$")

_INLINE_MARK = re.compile(r"[ \t　]*(?:（未核实）|\(未核实\))")
_SENTENCE_BOUNDARY = "。！？!?；;\n|"
_TRAILING_NOISE = " \t　。！？!?；;，,、：:"
_LINE_PREFIX = re.compile(r"^\s*(?:>\s*)*(?:#{1,6}\s+|[-*+]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+)?")
_PAIRED = (("“", "”"), ("「", "」"), ("『", "』"), ("（", "）"), ("(", ")"))
_MAX_SENTENCE = 80

# A claim counts as covered when the smaller of its and a warned sentence's character-bigram
# sets overlaps the other by at least this share (overlap coefficient). Min-normalization
# tolerates truncated sentences and a model adding or dropping framing words; paraphrases keep
# the key terms, so their overlap stays above 0.6 while unrelated sentences share few bigrams.
# Numbers must match exactly, since "99%" and "80%" claims share most bigrams.
COVERAGE_THRESHOLD = 0.6

_MARK_AFTER_CLAIM = re.compile(r"""[\s。．.!！?？;；，,、）)」』\]】"”'’]*(?:（未核实）|\(未核实\))""")
_CLAIM_RIGHT_CHARS = frozenset("\n\r。．.!！?？;；，,、）)」]】\"”'")
_CLAIM_LEFT_ALNUM = re.compile(r"[A-Za-z0-9_]")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
# Coverage also keeps who says it and which way: a sentence in the speaker's own voice
# (我, not 我们/我国) or with the opposite negation is a different statement.
_FIRST_PERSON = re.compile(r"我(?![们国])")
_NEGATION = re.compile(r"不|没|未|无(?!论|线|人机|数|限)|并非|绝非|\b(?:not|never)\b|n't\b", re.IGNORECASE)
_NOT_NEGATION = re.compile(r"不(?:仅|但|过|少|错|断|同|久|管|论)|未来")


# --- Sentences ---------------------------------------------------------------------------------


def _strip_inline_markdown(text: str) -> str:
    text = re.sub(r"\[\[([^\[\]|]+)\|([^\[\]]+)\]\]", r"\2", text)
    text = re.sub(r"\[\[([^\[\]]+)\]\]", r"\1", text)
    text = re.sub(r"!?\[([^\[\]]*)\]\([^()]*\)", r"\1", text)
    text = re.sub(r"(\*\*|__|==|~~)(.+?)\1", r"\2", text)
    return text.replace("`", "")


def _balance_pairs(text: str) -> str:
    for opener, closer in _PAIRED:
        if text.count(opener) != text.count(closer):
            text = text.replace(opener, "").replace(closer, "")
    return text


def clean_sentence(text: str) -> str:
    """Reader-facing sentence: no Markdown, balanced quotes, at most 80 characters."""
    text = _LINE_PREFIX.sub("", text)
    text = _strip_inline_markdown(text)
    text = _balance_pairs(re.sub(r"\s+", " ", text)).strip(_TRAILING_NOISE)
    if len(text) > _MAX_SENTENCE:
        text = text[:_MAX_SENTENCE].rstrip() + "…"
    return text


def _sentence_before(text: str, end: int) -> str:
    line_start = text.rfind("\n", 0, end) + 1
    if text[line_start:end].lstrip().startswith("|"):
        cells = (clean_sentence(cell) for cell in text[line_start:end].split("|"))
        return clean_sentence("，".join(cell for cell in cells if cell))
    core = text[:end].rstrip(_TRAILING_NOISE + "”’」』）)\"'")
    start = max(core.rfind(char) for char in _SENTENCE_BOUNDARY) + 1
    return clean_sentence(text[start:end])


# --- Coverage ----------------------------------------------------------------------------------


def _bigrams(text: str) -> set[str]:
    compact = compact_quality_text(text).lower()
    if len(compact) < 2:
        return {compact} if compact else set()
    return {compact[index : index + 2] for index in range(len(compact) - 1)}


def _overlaps(claim: str, sentence: str) -> bool:
    claim_grams, sentence_grams = _bigrams(claim), _bigrams(sentence)
    if not claim_grams or not sentence_grams:
        return False
    shared = len(claim_grams & sentence_grams)
    return shared / min(len(claim_grams), len(sentence_grams)) >= COVERAGE_THRESHOLD


def _negated(text: str) -> bool:
    return len(_NEGATION.findall(_NOT_NEGATION.sub("", text))) % 2 == 1


def _same_stance(claim: str, sentence: str) -> bool:
    if _FIRST_PERSON.search(sentence) and not _FIRST_PERSON.search(claim):
        return False
    return _negated(claim) == _negated(sentence)


def is_covered(claim: str, sentence: str) -> bool:
    if not set(_NUMBER.findall(claim)) <= set(_NUMBER.findall(sentence)):
        return False
    return _same_stance(claim, sentence) and _overlaps(claim, sentence)


def _is_listed(item: str, claims: list[str]) -> bool:
    """Whether a callout item is one of the listed claims; a truncated item may have lost its numbers."""
    if item.endswith("…"):
        return any(_truncated_covered(claim, item[:-1]) for claim in claims)
    return any(is_covered(claim, item) for claim in claims)


def _truncated_covered(claim: str, visible: str) -> bool:
    """Coverage on the visible part only: the cut may split the last number or drop a later negation."""
    numbers = _NUMBER.findall(visible)
    if visible and visible[-1].isdigit():
        numbers = numbers[:-1]
    if not set(numbers) <= set(_NUMBER.findall(claim)):
        return False
    prefix = clean_sentence(claim).removesuffix("…")[: len(visible)]
    return _same_stance(prefix, visible) and _overlaps(visible, claim)


# --- Blocks ------------------------------------------------------------------------------------


def _blocks(lines: list[str]) -> list[tuple[int, int, str]]:
    """(start, end, kind) of each unfenced block; kind is plain/abstract/quality/unverified/callout."""
    fenced = fence_line_mask(lines)
    blocks: list[tuple[int, int, str]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if fenced[index] or not line.strip():
            index += 1
            continue
        start = index
        index += 1
        if CALLOUT_START.match(line):
            while (
                index < len(lines)
                and lines[index].startswith(">")
                and not CALLOUT_START.match(lines[index])
            ):
                index += 1
            if ABSTRACT_HEADER_LINE.match(line):
                kind = "abstract"
            elif _QUALITY_HEADER_LINE.match(line):
                kind = "quality"
            elif _UNVERIFIED_HEADER_LINE.match(line):
                kind = "unverified"
            else:
                kind = "callout"
        elif re.match(r"^#{1,6}\s+", line):
            kind = "plain"
        else:
            while index < len(lines):
                nxt = lines[index]
                if (
                    fenced[index]
                    or not nxt.strip()
                    or re.match(r"^#{1,6}\s+", nxt)
                    or CALLOUT_START.match(nxt)
                    or is_fence_open(nxt)
                ):
                    break
                index += 1
            kind = "plain"
        blocks.append((start, index, kind))
    return blocks


def _callout_items(block: list[str]) -> tuple[str, list[str]]:
    """(intro line text, items) of an existing 未核实 callout."""
    intro = ""
    items: list[str] = []
    for line in block[1:]:
        single = _SINGLE_ITEM.match(line)
        bullet = _LIST_ITEM.match(line)
        if single:
            items.append(single.group(1))
        elif bullet:
            items.append(bullet.group(1))
        elif line.strip(" >"):
            intro = re.sub(r"^>\s?", "", line).strip()
    return intro, items


def _callout_lines(items: list[str], intro: str = "") -> list[str]:
    if len(items) == 1 and not intro:
        return [UNVERIFIED_HEADER, f"> “{items[0]}”{_SINGLE_SUFFIX}"]
    return [UNVERIFIED_HEADER, f"> {intro or _LIST_INTRO}", *[f"> - {item}" for item in items]]


def _block_marks(block_lines: list[str]) -> tuple[list[str], list[str]]:
    """(lines without inline marks, sentences the marks referred to)."""
    text = "\n".join(block_lines)
    sentences = [_sentence_before(text, match.start()) for match in _INLINE_MARK.finditer(text)]
    if not sentences:
        return block_lines, []
    stripped = _INLINE_MARK.sub("", text).split("\n")
    return stripped, list(dict.fromkeys(sentence for sentence in sentences if sentence))


def _warned_sentences(lines: list[str]) -> list[str]:
    """Sentences already warned about, or about to be, anywhere in the body."""
    warned: list[str] = []
    for start, end, kind in _blocks(lines):
        if kind == "unverified":
            warned.extend(_callout_items(lines[start:end])[1])
        elif kind in {"plain", "callout"}:
            warned.extend(_block_marks(lines[start:end])[1])
    return warned


def _drop_unlisted_marks(lines: list[str], claims: list[str]) -> list[str]:
    """Remove inline marks on sentences that no listed claim covers."""
    result = list(lines)
    for start, end, kind in _blocks(lines):
        if kind in {"quality", "unverified"}:
            continue
        text = "\n".join(lines[start:end])
        kept = _INLINE_MARK.sub(
            lambda match: match.group(0)
            if any(is_covered(claim, _sentence_before(text, match.start())) for claim in claims)
            else "",
            text,
        )
        result[start:end] = kept.split("\n")
    return result


def _drop_unlisted_callout_items(lines: list[str], claims: list[str]) -> list[str]:
    """Keep only listed items in existing 未核实 callouts; remove a callout left without items."""
    result = list(lines)
    for start, end, kind in reversed(_blocks(lines)):
        if kind != "unverified":
            continue
        intro, items = _callout_items(lines[start:end])
        kept = [item for item in items if _is_listed(item, claims)]
        if kept and kept == items:
            continue
        if kept:
            result[start:end] = _callout_lines(kept, intro if intro in {_LIST_INTRO, _LEFTOVER_INTRO} else "")
            continue
        del result[start:end]
        if 0 < start <= len(result) and not result[start - 1].strip() and (
            start == len(result) or not result[start].strip()
        ):
            del result[start - 1]
    return result


# --- Verbatim claim marking --------------------------------------------------------------------


def _protected_line_indexes(lines: list[str]) -> set[int]:
    """Fences, the H1 and `原视频标题：` lines, and independent callout blocks (abstract, 补充, 质量提示, etc.)."""
    indexes: set[int] = set()
    fenced = fence_line_mask(lines)
    index = 0
    while index < len(lines):
        if fenced[index] or H1_LINE.match(lines[index]) or ORIGINAL_TITLE_LINE.match(lines[index]):
            indexes.add(index)
            index += 1
            continue
        if CALLOUT_START.match(lines[index]) and not previous_nonempty_line(
            lines, index
        ).lstrip().startswith(">"):
            indexes.add(index)
            index += 1
            while index < len(lines) and lines[index].startswith(">"):
                indexes.add(index)
                index += 1
            continue
        index += 1
    return indexes


def _is_sentence_occurrence(body: str, start: int, end: int) -> bool:
    if start > 0 and _CLAIM_LEFT_ALNUM.match(body[start - 1]):
        return False
    if end >= len(body) or body.startswith(UNVERIFIED_MARK, end):
        return True
    return body[end] in _CLAIM_RIGHT_CHARS


def _mark_verbatim_claim(body: str, claim: str) -> str | None:
    """`body` with the first plain-body sentence occurrence of `claim` marked, or None."""
    if len(claim) < 8 or len(compact_quality_text(claim)) < 6:
        return None
    lines = body.splitlines(keepends=True)
    protected = _protected_line_indexes([line.rstrip("\r\n") for line in lines])
    line_starts = list(itertools.accumulate((len(line) for line in lines[:-1]), initial=0))
    for match in re.finditer(re.escape(claim), body):
        start, end = match.span()
        if max(bisect_right(line_starts, start) - 1, 0) in protected:
            continue
        if _MARK_AFTER_CLAIM.match(body, end):
            return None
        sentence_start = max(body.rfind(char, 0, start) for char in _SENTENCE_BOUNDARY) + 1
        if _is_sentence_occurrence(body, start, end) and _same_stance(
            claim, body[sentence_start:end]
        ):
            return body[:end] + UNVERIFIED_MARK + body[end:]
    return None


# --- Assembly ----------------------------------------------------------------------------------


def _convert_marks(lines: list[str]) -> list[str]:
    """Remove inline marks; add or extend a 未核实 callout after each marked block."""
    blocks = _blocks(lines)
    result: list[str] = []
    cursor = 0
    pending: list[str] = []
    for position, (start, end, kind) in enumerate(blocks):
        result.extend(lines[cursor:start])
        cursor = end
        block = lines[start:end]
        if kind == "unverified" and pending:
            intro, items = _callout_items(block)
            merged = list(dict.fromkeys([*items, *pending]))
            pending = []
            result.extend(_callout_lines(merged, intro))
            continue
        if kind in {"quality", "unverified"}:
            result.extend(block)
            continue
        stripped, sentences = _block_marks(block)
        result.extend(stripped)
        if kind == "abstract" or not sentences:
            continue
        following = blocks[position + 1] if position + 1 < len(blocks) else None
        if following and following[2] == "unverified":
            pending = sentences
            continue
        result.extend(["", *_callout_lines(sentences)])
        if end < len(lines) and lines[end].strip():
            result.append("")
    result.extend(lines[cursor:])
    return result


def _add_leftover_callout(lines: list[str], leftovers: list[str]) -> list[str]:
    for start, end, kind in _blocks(lines):
        if kind != "unverified":
            continue
        intro, items = _callout_items(lines[start:end])
        if intro == _LEFTOVER_INTRO:
            merged = list(dict.fromkeys([*items, *leftovers]))
            return [*lines[:start], *_callout_lines(merged, intro), *lines[end:]]
    fenced = fence_line_mask(lines)
    summary = next(
        (
            index
            for index, line in enumerate(lines)
            if not fenced[index] and re.match(r"^## 总结\s*$", line)
        ),
        len(lines),
    )
    before = summary
    while before > 0 and not lines[before - 1].strip():
        before -= 1
    chunk = _callout_lines(leftovers, _LEFTOVER_INTRO)
    tail = ["", *lines[summary:]] if summary < len(lines) else []
    return [*lines[:before], "", *chunk, *tail]


def apply_unverified_callouts(markdown: str, claims: list[str]) -> str:
    """Warn about every listed claim once; inline marks on unlisted sentences are dropped."""
    frontmatter, body = split_frontmatter_block(markdown)
    ordered = list(
        dict.fromkeys(text for text in (re.sub(r"\s+", " ", str(claim)).strip() for claim in claims) if text)
    )
    body = "\n".join(_drop_unlisted_callout_items(_drop_unlisted_marks(body.split("\n"), ordered), ordered))
    warned = _warned_sentences(body.splitlines())
    unmatched: set[str] = set()
    # Longest first, so a claim that contains a shorter one is marked before the shorter one.
    for text in sorted(ordered, key=len, reverse=True):
        if any(is_covered(text, sentence) for sentence in warned):
            continue
        marked = _mark_verbatim_claim(body, text)
        if marked is None:
            unmatched.add(text)
        else:
            body = marked
        warned.append(text)
    leftovers = [item for item in dict.fromkeys(clean_sentence(t) for t in ordered if t in unmatched) if item]
    if not leftovers and not _INLINE_MARK.search(body):
        return frontmatter + body
    trailing_newline = body.endswith("\n")
    lines = _convert_marks(body.splitlines())
    if leftovers:
        lines = _add_leftover_callout(lines, leftovers)
    return frontmatter + "\n".join(lines) + ("\n" if trailing_newline else "")
