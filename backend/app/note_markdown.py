"""Markdown primitives shared by the note modules: fences, callouts and frontmatter."""

from __future__ import annotations

import re
from typing import Any

import yaml

from app.note_language import ABSTRACT_TITLES, ORIGINAL_TITLE_LABEL


class DuplicateYamlKeyError(yaml.YAMLError):
    pass


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(
    loader: _UniqueKeyLoader,
    node: yaml.nodes.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as exc:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found an unhashable key",
                key_node.start_mark,
            ) from exc
        if duplicate:
            raise DuplicateYamlKeyError(f"YAML 键重复：{key}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)

CALLOUT_START = re.compile(r"^>\s*\[!")
ABSTRACT_HEADER_LINE = re.compile(
    rf"^>\s*\[!abstract\](?:\s+(?:{ABSTRACT_TITLES}))?\s*$",
    re.IGNORECASE | re.MULTILINE,
)
H1_LINE = re.compile(r"^#\s+\S")
ORIGINAL_TITLE_LINE = re.compile(rf"^\s*{ORIGINAL_TITLE_LABEL}")
_FENCE_OPEN = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_FRONTMATTER_CLOSE = re.compile(r"(?m)^---\s*$")


def fence_line_mask(lines: list[str]) -> list[bool]:
    masked = [False] * len(lines)
    fence_character = ""
    fence_length = 0
    for index, line in enumerate(lines):
        content = line.rstrip("\r\n")
        if not fence_character:
            marker = _FENCE_OPEN.match(content)
            if marker:
                token = marker.group(1)
                fence_character = token[0]
                fence_length = len(token)
                masked[index] = True
            continue
        masked[index] = True
        if re.match(
            rf"^[ \t]{{0,3}}{re.escape(fence_character)}{{{fence_length},}}[ \t]*$",
            content,
        ):
            fence_character = ""
            fence_length = 0
    return masked


def is_fence_open(line: str) -> bool:
    return bool(_FENCE_OPEN.match(line))


def mask_fenced_code(markdown: str) -> str:
    """Blank fenced code while preserving character offsets and newlines."""
    lines = markdown.splitlines(keepends=True)
    result: list[str] = []
    for line, masked in zip(lines, fence_line_mask(lines), strict=True):
        if masked:
            newline = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            result.append(" " * (len(line) - len(newline)) + newline)
        else:
            result.append(line)
    return "".join(result)


INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)")


def mask_inline_code(text: str) -> str:
    """Blank single-line inline code spans while preserving character offsets."""
    return INLINE_CODE.sub(lambda match: " " * len(match.group(0)), text)


def previous_nonempty_line(lines: list[str], index: int) -> str:
    return next(
        (lines[cursor] for cursor in range(index - 1, -1, -1) if lines[cursor].strip()),
        "",
    )


def load_yaml_mapping(frontmatter: str) -> dict[str, Any]:
    loaded = yaml.load(frontmatter, Loader=_UniqueKeyLoader) or {}
    if not isinstance(loaded, dict):
        raise ValueError
    return loaded


def _frontmatter_close(markdown: str) -> re.Match[str] | None:
    if not markdown.startswith("---\n"):
        return None
    return _FRONTMATTER_CLOSE.search(markdown[4:])


def inner_frontmatter(markdown: str) -> tuple[str, str] | None:
    """Return (frontmatter text without fences, body without leading newlines)."""
    closing = _frontmatter_close(markdown)
    if closing is None:
        return None
    frontmatter = markdown[4 : 4 + closing.start()]
    body = markdown[4 + closing.end() :].lstrip("\n")
    return frontmatter, body


def split_frontmatter_block(markdown: str) -> tuple[str, str]:
    """Split into (fenced frontmatter block, untouched body); ("", markdown) if absent."""
    closing = _frontmatter_close(markdown)
    if closing is None:
        return "", markdown
    closing_end = 4 + closing.end()
    return markdown[:closing_end], markdown[closing_end:]


def _frontmatter_field_span(lines: list[str], key: str) -> tuple[int, int] | None:
    header = re.compile(rf"^{re.escape(key)}:\s*")
    start = next((index for index, line in enumerate(lines) if header.match(line)), -1)
    if start < 0:
        return None
    end = start + 1
    while end < len(lines):
        line = lines[end].rstrip("\r\n")
        if not line.strip() or line.startswith((" ", "\t")) or line.lstrip().startswith("- "):
            end += 1
            continue
        break
    return start, end


def replace_frontmatter_field(frontmatter: str, key: str, replacement: str) -> tuple[str, bool]:
    lines = frontmatter.splitlines(keepends=True)
    span = _frontmatter_field_span(lines, key)
    if span is None:
        return frontmatter, False
    start, end = span
    newline = "\n" if lines[start].endswith(("\n", "\r")) or end < len(lines) else ""
    lines[start:end] = [replacement.rstrip("\r\n") + newline]
    return "".join(lines), True


def remove_frontmatter_field(frontmatter: str, key: str) -> tuple[str, bool]:
    lines = frontmatter.splitlines(keepends=True)
    span = _frontmatter_field_span(lines, key)
    if span is None:
        return frontmatter, False
    start, end = span
    del lines[start:end]
    return "".join(lines), True


MERMAID_LIMIT = 3
MERMAID_DIAGRAM_TYPES = (
    "flowchart",
    "graph",
    "sequenceDiagram",
    "mindmap",
    "timeline",
    "stateDiagram-v2",
    "stateDiagram",
    "classDiagram",
    "erDiagram",
    "journey",
    "quadrantChart",
    "pie",
)
_MERMAID_OPEN = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})[ \t]*mermaid[ \t]*$", re.IGNORECASE)
_MERMAID_TYPE = re.compile(rf"^(?:{'|'.join(map(re.escape, MERMAID_DIAGRAM_TYPES))})(?=\s|$)")
_MERMAID_NODE_TEXT = re.compile(r"\[([^\[\]]*)\]")


def _mermaid_blocks(lines: list[str]) -> list[tuple[list[str], bool]]:
    """(content lines, closed) of each mermaid fence, in order; other fences are skipped."""
    blocks: list[tuple[list[str], bool]] = []
    index = 0
    while index < len(lines):
        opening = _FENCE_OPEN.match(lines[index])
        if not opening:
            index += 1
            continue
        token = opening.group(1)
        closing = re.compile(rf"^[ \t]{{0,3}}{re.escape(token[0])}{{{len(token)},}}[ \t]*$")
        end = index + 1
        while end < len(lines) and not closing.match(lines[end]):
            end += 1
        if _MERMAID_OPEN.match(lines[index]):
            blocks.append((lines[index + 1 : end], end < len(lines)))
        index = end + 1
    return blocks


def _unquoted_parenthesis(line: str) -> bool:
    for match in _MERMAID_NODE_TEXT.finditer(line):
        text = match.group(1).strip()
        if text.startswith("(") and text.endswith(")"):
            text = text[1:-1].strip()
        if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
            continue
        if "(" in text or ")" in text:
            return True
    return False


def mermaid_errors(markdown: str) -> list[str]:
    """Reader-facing fixes for mermaid fences Obsidian would fail to render."""
    blocks = _mermaid_blocks(markdown.splitlines())
    errors: list[str] = []
    if len(blocks) > MERMAID_LIMIT:
        errors.append("Mermaid 最多三张")
    for content, closed in blocks:
        if not closed:
            errors.append("Mermaid 图的代码块没有闭合，请在图的末尾单独一行补上 ```")
        body = [line.strip() for line in content if line.strip()]
        if not body:
            errors.append("Mermaid 图是空的，请写出图的内容或删掉这个代码块")
            continue
        if not _MERMAID_TYPE.match(body[0]):
            errors.append("Mermaid 图第一行必须是图类型，例如 flowchart TD、sequenceDiagram、mindmap")
            continue
        if len(body) == 1:
            errors.append("Mermaid 图只有图类型，没有节点，请补上内容或删掉这个代码块")
            continue
        if re.match(r"^(?:flowchart|graph)(?=\s|$)", body[0]) and any(
            _unquoted_parenthesis(line) for line in body[1:]
        ):
            errors.append('Mermaid 图的节点文字含半角括号，必须用双引号包住，例如 A["文字(说明)"]')
    return list(dict.fromkeys(errors))
