from __future__ import annotations

import html
import itertools
import json
import re
from datetime import datetime
from typing import Any

import yaml

from app import note_unverified
from app.messages import Message, msg
from app.models import is_source_tag
from app.note_language import (
    ABSTRACT_TITLES,
    ORIGINAL_TITLE_LABEL,
    SYSTEM_CALLOUT_TITLES,
    TIP_TITLES,
    content_type_label,
    wording,
)
from app.note_links import (
    body_contains_external_link,
    contains_external_link,
    is_external_target,
    remove_body_external_links,
    yaml_value_contains_external_link,
)
from app.note_markdown import (
    ABSTRACT_HEADER_LINE,
    CALLOUT_START,
    H1_LINE,
    ORIGINAL_TITLE_LINE,
    DuplicateYamlKeyError,
    fence_line_mask,
    inner_frontmatter,
    load_yaml_mapping,
    INLINE_CODE,
    mask_fenced_code,
    mask_inline_code,
    mermaid_errors,
    previous_nonempty_line,
    remove_frontmatter_field,
    replace_frontmatter_field,
    split_frontmatter_block,
)


class NoteFormatter:
    """Namespace for note repair, finalization and validation (`NoteFormatter.<name>`)."""

    _TRACE_YAML_KEYS = frozenset({"source", "evidence"})
    _UNUSABLE_NOTE_TITLES = frozenset(
        {
            "等待获取视频标题",
            "Waiting for video title",
            "抖音",
            "抖音视频",
            "抖音 - 记录美好生活",
        }
    )
    _GENERIC_DOUYIN_TITLE = re.compile(
        r"在抖音记录美好生活(?:\d{8})?[-–—]抖音"
    )
    _ANY_ABSTRACT_LINE = re.compile(r"^>\s*\[!abstract\]", re.IGNORECASE | re.MULTILINE)
    _WIKI_LINK_PATTERN = re.compile(r"\[\[([^\[\]]+)\]\]")
    _H1_TEXT = re.compile(r"(?m)^#\s+(.+?)\s*$")
    _TIMECODE = r"(?:\d{1,2}:)?\d{1,2}:[0-5]\d"
    _TIMECODE_RANGE = rf"{_TIMECODE}(?:\s*[-–—~～至到]\s*{_TIMECODE})?"
    # Without 处 or square brackets only `00:23` and `1:02:03` count as video positions;
    # `09:00`, `9:00` and `20:00` read as clock times.
    _POSITION = r"(?:\d{1,2}:[0-5]\d:[0-5]\d|00:[0-5]\d)"
    _POSITION_RANGE = rf"{_POSITION}(?:\s*[-–—~～至到]\s*{_TIMECODE})?"
    _WRAPPED_TIMECODE = re.compile(
        rf"[\[【]\s*{_TIMECODE_RANGE}\s*[\]】]|[(（]\s*{_POSITION_RANGE}\s*[)）]"
    )
    _TRAILING_TIMECODE = re.compile(
        rf"(?<!\d{{4}}-\d{{2}}-\d{{2}}[ T])(?<=\S)[\s\u3000]+{_POSITION_RANGE}"
        r"(?=[\s\u3000]*[。．.!！,，;；:：]|$)"
    )
    _LEADING_TIMECODE = re.compile(
        rf"(?m)^[ \t]*{_POSITION_RANGE}(?=[\s\u3000]|[。．.!！,，;；:：]|$)"
    )
    _SPOKEN_TIME_PHRASE = re.compile(
        rf"口播时间\s*[：:]?\s*{_TIMECODE_RANGE}\s*处?|(?<![现正])在\s*"
        rf"(?:{_TIMECODE_RANGE}\s*处|{_POSITION_RANGE}\s*处?)|"
        rf"(?i:\b(?:at|around)\s+(?:the\s+)?{_POSITION_RANGE}(?:\s+mark)?)"
    )
    _SPOKEN_TIME_LABEL = re.compile(r"口播时间")
    _EMPTY_WRAPPER = re.compile(r"[（(]\s*[)）]")

    @staticmethod
    def strip_markdown_fence(text: str) -> str:
        stripped = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff").strip()
        fenced = re.fullmatch(
            r"```(?:markdown|md|yaml)?[ \t]*\n(?P<body>.*)\n```[ \t]*",
            stripped,
            re.IGNORECASE | re.DOTALL,
        )
        if fenced:
            stripped = fenced.group("body")
        return stripped.strip()

    @staticmethod
    def _frontmatter_mapping(markdown: str) -> dict[str, Any] | None:
        parsed = inner_frontmatter(markdown)
        if parsed is None:
            return None
        try:
            return load_yaml_mapping(parsed[0])
        except (yaml.YAMLError, ValueError, AttributeError):
            return None

    @classmethod
    def omit_evidence(cls, markdown: str) -> str:
        """Drop YAML evidence only. Keep source and quality warnings."""
        stripped = cls._drop_frontmatter_key(markdown, "evidence")
        return stripped if stripped.endswith("\n") else f"{stripped}\n"

    # --- Local repair of model output --------------------------------------------------------

    @classmethod
    def local_repair_markdown(
        cls,
        markdown: str,
        *,
        fallback_title: str = "",
        fallback_tags: list[str] | None = None,
        language: str,
    ) -> str:
        repaired = cls.strip_markdown_fence(markdown)
        repaired = cls._close_frontmatter_before_h1(repaired)
        parsed = inner_frontmatter(repaired)
        if parsed is None:
            return repaired
        frontmatter, body = parsed
        frontmatter = cls._repair_title_and_tags(frontmatter, body, fallback_title, fallback_tags)
        body = cls._normalize_abstract_headers(body, language=language)
        body = cls._promote_leading_summary_quote(body, language=language)
        body = cls.normalize_abstract(body, language=language)
        body = cls.place_title_before_abstract(body)
        body = cls.limit_non_abstract_callouts(body)
        return f"---\n{frontmatter}---\n{body}".strip()

    @classmethod
    def _repair_title_and_tags(
        cls,
        frontmatter: str,
        body: str,
        fallback_title: str,
        fallback_tags: list[str] | None,
    ) -> str:
        """Add a missing title/tags, or replace invalid tags, when usable fallbacks exist."""
        additions: list[str] = []
        if not re.search(r"(?m)^title:\s*.+$", frontmatter):
            title_match = re.search(r"(?m)^#\s+(.+?)\s*$", body)
            title = title_match.group(1).strip() if title_match else fallback_title.strip()
            if title:
                additions.append("title: " + json.dumps(title, ensure_ascii=False))
        safe_tags = [
            tag.strip().lstrip("#")
            for tag in (fallback_tags or [])
            if tag.strip() and not is_source_tag(tag)
        ][:5]
        tags_line = "tags: " + json.dumps(safe_tags, ensure_ascii=False)
        if not re.search(r"(?m)^tags:\s*", frontmatter):
            if len(safe_tags) >= 3:
                additions.append(tags_line)
        else:
            try:
                existing_tags = load_yaml_mapping(frontmatter).get("tags") or []
            except (yaml.YAMLError, ValueError, AttributeError):
                existing_tags = []
            if cls._invalid_tags(existing_tags) and len(safe_tags) >= 3:
                frontmatter, _ = replace_frontmatter_field(frontmatter, "tags", tags_line)
        if additions:
            frontmatter = frontmatter.rstrip() + "\n" + "\n".join(additions) + "\n"
        return frontmatter

    @classmethod
    def _close_frontmatter_before_h1(cls, markdown: str) -> str:
        if not markdown.startswith("---\n") or re.search(r"(?m)^---\s*$", markdown[4:]):
            return markdown
        heading = re.search(r"(?m)^#\s+.+$", markdown[4:])
        if heading is None:
            return markdown
        boundary = 4 + heading.start()
        frontmatter = markdown[4:boundary].rstrip()
        try:
            fields = load_yaml_mapping(frontmatter)
        except (yaml.YAMLError, ValueError, AttributeError):
            return markdown
        if not any(key in fields for key in ("title", "tags", "source")):
            return markdown
        body = markdown[boundary:].lstrip()
        return f"---\n{frontmatter}\n---\n{body}"

    @staticmethod
    def _promote_leading_summary_quote(body: str, *, language: str) -> str:
        """Without any abstract, turn the first standalone quote after the H1 into one."""
        lines = body.splitlines()
        if not lines:
            return body
        structural_lines = mask_fenced_code(body).splitlines()
        if any(NoteFormatter._ANY_ABSTRACT_LINE.match(line) for line in structural_lines):
            return body
        fenced = fence_line_mask(lines)
        heading_index = next(
            (
                index
                for index, line in enumerate(structural_lines)
                if re.match(r"^#\s+.+$", line)
            ),
            -1,
        )
        if heading_index < 0:
            return body
        for index in range(heading_index + 1, len(lines)):
            line = lines[index]
            structural = (
                structural_lines[index] if index < len(structural_lines) else line
            )
            if re.match(r"^##\s+", structural):
                return body
            if fenced[index] or not re.match(r"^>\s+(?!\[!).+", line):
                continue
            if previous_nonempty_line(lines, index).lstrip().startswith(">"):
                continue
            lines.insert(index, f"> [!abstract] {wording(language).abstract_title}")
            return "\n".join(lines)
        return body

    @classmethod
    def _normalize_abstract_headers(cls, body: str, *, language: str) -> str:
        """Merge adjacent independent summary headers; ignore `> [!abstract] 其他标题`."""
        structural = mask_fenced_code(body)
        header = (
            rf">[ \t]*\[!(?:abstract\](?:[ \t]+(?:{ABSTRACT_TITLES}))?|"
            rf"[\w-]+\][ \t]+(?:{ABSTRACT_TITLES}))[ \t]*$"
        )
        repeated = re.compile(rf"(?mi)^{header}(?:\n(?:>[ \t]*\n)*{header})+")
        for match in reversed(list(repeated.finditer(structural))):
            if not re.search(r"\[!abstract\]", match.group(), re.IGNORECASE):
                continue
            preceding = structural[: match.start()].splitlines()
            if preceding and preceding[-1].lstrip().startswith(">"):
                continue
            body = body[: match.start()] + f"> [!abstract] {wording(language).abstract_title}" + body[match.end() :]
        return body

    @staticmethod
    def _sentences(text: str) -> list[str]:
        # An English sentence ends at . ! ? or ; followed by a space and the next sentence.
        parts = re.split(r"(?<=[。！？；])|(?<=[.!?;])\s+(?=[A-Z0-9\"“‘(])", text)
        return [part.strip() for part in parts if part.strip()]

    @classmethod
    def normalize_abstract(cls, body: str, *, language: str) -> str:
        """Reshape the first independent abstract into one conclusion line plus 1–5 bullets."""
        lines = body.splitlines()
        structural_lines = mask_fenced_code(body).splitlines()
        header_index = next(
            (
                index
                for index, line in enumerate(structural_lines)
                if ABSTRACT_HEADER_LINE.match(line)
                and not previous_nonempty_line(structural_lines, index).lstrip().startswith(">")
            ),
            -1,
        )
        if header_index < 0:
            return body
        end = header_index + 1
        abstract_lines: list[str] = []
        while end < len(lines) and lines[end].startswith(">") and not CALLOUT_START.match(lines[end]):
            abstract_lines.append(re.sub(r"^>\s?", "", lines[end]).strip())
            end += 1
        conclusion, bullets = cls._abstract_conclusion_and_bullets(
            abstract_lines, structural_lines[end:]
        )
        if not conclusion or not bullets:
            return body
        if len(bullets) > 5:
            separator = wording(language).clause_separator
            bullets = bullets[:4] + [separator.join(item.rstrip(separator.strip()) for item in bullets[4:])]
        lines[header_index:end] = [
            lines[header_index],
            f"> {conclusion}",
            *[f"> - {item}" for item in bullets],
        ]
        return "\n".join(lines)

    @classmethod
    def _abstract_conclusion_and_bullets(
        cls,
        abstract_lines: list[str],
        following_lines: list[str],
    ) -> tuple[str, list[str]]:
        """First sentence is the conclusion; the rest become bullets, borrowing from the body if needed."""
        conclusions: list[str] = []
        bullets: list[str] = []
        for line in abstract_lines:
            if not line:
                continue
            bullet = re.match(r"^[-*]\s+(.+)$", line)
            if bullet:
                bullets.append(bullet.group(1).strip())
            else:
                conclusions.extend(cls._sentences(line))
        conclusion = conclusions[0] if conclusions else ""
        bullets = conclusions[1:] + bullets
        if not conclusion and bullets:
            conclusion = bullets.pop(0)
        if conclusion and bullets:
            return conclusion, bullets
        candidates: list[str] = []
        for line in following_lines:
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", ">", "```", "---")):
                continue
            stripped = re.sub(r"^(?:[-*]|\d+[.)])\s+", "", stripped).strip()
            candidates.extend(cls._sentences(stripped))
        if not conclusion and candidates:
            conclusion = candidates.pop(0)
        if not bullets:
            bullets = next(([item] for item in candidates if item != conclusion), [])
        return conclusion, bullets

    @staticmethod
    def place_title_before_abstract(body: str) -> str:
        structural = mask_fenced_code(body)
        title = re.search(r"(?m)^#\s+.+?$", structural)
        abstract = ABSTRACT_HEADER_LINE.search(structural)
        if title is None or abstract is None or title.start() < abstract.start():
            return body
        title_end = body.find("\n", title.end())
        title_end = len(body) if title_end < 0 else title_end + 1
        title_line = body[title.start() : title_end].rstrip()
        without_title = body[: title.start()] + body[title_end:]
        abstract = ABSTRACT_HEADER_LINE.search(without_title)
        if abstract is None:
            return body
        return (
            without_title[: abstract.start()]
            + title_line
            + "\n\n"
            + without_title[abstract.start() :]
        ).strip()

    _CALLOUT_HEADER = re.compile(r"^>\s*\[!(?P<kind>[\w-]+)\](?P<title>.*)$", re.IGNORECASE)
    _CALLOUT_LIMITS = {"tip": 4, "other": 2}

    @staticmethod
    def _callout_limit_group(kind: str, title: str) -> str | None:
        """Which count a callout falls under; None for abstract, 质量提示 and 未核实."""
        title = title.strip()
        if kind.lower() == "abstract" or title in SYSTEM_CALLOUT_TITLES:
            return None
        return "tip" if kind.lower() == "tip" and title in TIP_TITLES else "other"

    @classmethod
    def limit_non_abstract_callouts(cls, body: str) -> str:
        lines = body.splitlines()
        counts = dict.fromkeys(cls._CALLOUT_LIMITS, 0)
        for index, line in enumerate(lines):
            match = cls._CALLOUT_HEADER.match(line)
            if not match:
                continue
            group = cls._callout_limit_group(match.group("kind"), match.group("title"))
            if group is None:
                continue
            counts[group] += 1
            if counts[group] <= cls._CALLOUT_LIMITS[group]:
                continue
            title = match.group("title").strip() or match.group("kind")
            lines[index] = f"> **{title}**"
        return "\n".join(lines)

    # --- Finalization ------------------------------------------------------------------------

    @classmethod
    def finalize_markdown(
        cls,
        markdown: str,
        *,
        fallback_title: str,
        fallback_tags: list[str],
        original_title: str,
        original_video_url: str,
        author: str = "",
        published: str = "",
        content_type: str = "",
        verification: str = "",
        evidence: list[dict[str, str]] | None = None,
        unverified_claims: list[str] | None = None,
        allowed_external_urls: set[str] | None = None,
        language: str,
    ) -> str:
        repaired = cls.local_repair_markdown(
            markdown,
            fallback_title=fallback_title,
            fallback_tags=fallback_tags,
            language=language,
        )
        repaired = cls.remove_reference_section(repaired)
        repaired = cls.remove_original_video_info_callout(repaired)
        repaired = cls.replace_pending_warning(repaired, language=language)
        repaired = cls._clean_body_and_title(
            repaired,
            original_title=original_title,
            fallback_title=fallback_title,
            allowed_urls=allowed_external_urls,
            language=language,
        )
        fields: dict[str, Any] = {"source": original_video_url}
        for key, value in (
            ("author", author),
            ("published", published),
            ("content_type", content_type_label(content_type.strip(), language)),
            ("verification", verification),
        ):
            if value.strip():
                fields[key] = value.strip()
        formatted_evidence = cls.format_evidence_lines(evidence, language=language)
        if formatted_evidence:
            fields["evidence"] = formatted_evidence
        else:
            # evidence lists research sources only; one the model wrote itself is dropped.
            repaired = cls._drop_frontmatter_key(repaired, "evidence")
        repaired = cls.upsert_frontmatter_fields(repaired, fields)
        return note_unverified.apply_unverified_callouts(repaired, unverified_claims or [], language=language)

    @classmethod
    def stamp_note_metadata(
        cls,
        markdown: str,
        *,
        original_video_url: str,
        completed_at: str,
        original_title: str = "",
        allowed_external_urls: set[str] | None = None,
        language: str,
    ) -> str:
        cleaned = cls._clean_body_and_title(
            markdown,
            original_title=original_title,
            fallback_title="",
            allowed_urls=allowed_external_urls,
            language=language,
        )
        cleaned = cls.refresh_evidence_field(cleaned, language=language)
        return cls.upsert_frontmatter_fields(
            cleaned,
            {
                "source": original_video_url,
                "录入时间": cls.format_recorded_at(completed_at),
            },
        )

    @classmethod
    def _clean_body_and_title(
        cls,
        markdown: str,
        *,
        original_title: str,
        fallback_title: str,
        allowed_urls: set[str] | None,
        language: str,
    ) -> str:
        """Shared finalize/stamp pass: transcript traces, titles, unobserved links."""
        cleaned = cls.remove_transcript_footnotes(markdown)
        cleaned = cls.strip_body_timecodes(cleaned)
        effective_original = cls.effective_original_title(original_title, cleaned)
        cleaned = cls.resolve_article_title(
            cleaned,
            original_title=effective_original,
            fallback_title=fallback_title,
            language=language,
        )
        cleaned = cls.insert_original_video_title(cleaned, effective_original, language=language)
        return cls.remove_body_urls(cleaned, allowed_external_urls=allowed_urls)

    @classmethod
    def has_recorded_stamp(cls, markdown: str) -> bool:
        loaded = cls._frontmatter_mapping(markdown)
        return bool(loaded is not None and str(loaded.get("录入时间") or "").strip())

    @staticmethod
    def format_recorded_at(completed_at: str) -> str:
        try:
            return datetime.fromisoformat(completed_at).astimezone().strftime("%Y-%m-%d %H:%M")
        except ValueError:
            return completed_at

    # --- Titles ------------------------------------------------------------------------------

    @classmethod
    def usable_note_title(cls, value: object) -> str:
        title = re.sub(r"https?://\S+", "", str(value or ""))
        title = html.unescape(re.sub(r"\s+", " ", title)).strip()
        if not title or title in cls._UNUSABLE_NOTE_TITLES:
            return ""
        compact = re.sub(r"\s+", "", title)
        if cls._GENERIC_DOUYIN_TITLE.fullmatch(compact):
            return ""
        return title

    @staticmethod
    def fallback_note_title(*, language: str) -> str:
        return wording(language).fallback_note_title

    @classmethod
    def _original_title_from_line(cls, line: str) -> str:
        return cls.usable_note_title(re.sub(rf"^\s*{ORIGINAL_TITLE_LABEL}\s*", "", line))

    @classmethod
    def original_video_title_from_markdown(cls, markdown: str) -> str:
        _, body = split_frontmatter_block(markdown)
        for line in body.splitlines():
            match = re.match(rf"^\s*{ORIGINAL_TITLE_LABEL}\s*(.+?)\s*$", line)
            if not match:
                continue
            extracted = cls.usable_note_title(match.group(1))
            if extracted:
                return extracted
        return ""

    @classmethod
    def effective_original_title(cls, original_title: str, markdown: str) -> str:
        return cls.usable_note_title(original_title) or cls.original_video_title_from_markdown(
            markdown
        )

    @classmethod
    def resolve_article_title(
        cls,
        markdown: str,
        *,
        original_title: str = "",
        fallback_title: str = "",
        language: str,
    ) -> str:
        current = cls.extract_title(markdown)
        if cls.usable_note_title(current):
            return markdown
        resolved = (
            cls.usable_note_title(original_title)
            or cls.original_video_title_from_markdown(markdown)
            or cls.usable_note_title(fallback_title)
            or cls.fallback_note_title(language=language)
        )
        return cls.apply_title(markdown, resolved)

    @classmethod
    def apply_title(cls, markdown: str, title: str) -> str:
        cleaned = cls.usable_note_title(title)
        if not cleaned:
            return markdown
        updated = cls.upsert_frontmatter_fields(markdown, {"title": cleaned})
        # upsert always emits a closed frontmatter block, so this parse cannot fail.
        frontmatter, body = inner_frontmatter(updated)
        replaced, count = re.subn(
            r"(?m)^#\s+.+\s*$", lambda _match: f"# {cleaned}", body, count=1
        )
        if count:
            body = replaced
        return f"---\n{frontmatter.rstrip()}\n---\n{body}".rstrip() + "\n"

    @classmethod
    def insert_original_video_title(cls, markdown: str, title: str, *, language: str) -> str:
        """Keep exactly one `原视频标题：` line, directly below the H1."""
        original_title = cls.usable_note_title(title)
        lines = markdown.splitlines()
        fenced = fence_line_mask(lines)
        original_lines = [
            line
            for line, masked in zip(lines, fenced, strict=True)
            if not masked and ORIGINAL_TITLE_LINE.match(line)
        ]
        kept = [
            (line, masked)
            for line, masked in zip(lines, fenced, strict=True)
            if masked or not ORIGINAL_TITLE_LINE.match(line)
        ]
        lines = [line for line, _ in kept]
        if not original_title:
            original_title = next(
                (
                    extracted
                    for extracted in map(cls._original_title_from_line, original_lines)
                    if extracted
                ),
                "",
            )
        if not original_title:
            return "\n".join(lines).strip() if original_lines else markdown
        title_index = next(
            (
                index
                for index, (line, masked) in enumerate(kept)
                if not masked and H1_LINE.match(line)
            ),
            -1,
        )
        if title_index < 0:
            return markdown
        rest = lines[title_index + 1 :]
        while rest and not rest[0].strip():
            rest = rest[1:]
        prefix = wording(language).original_title_prefix
        lines = lines[: title_index + 1] + ["", f"{prefix}{original_title}", ""] + rest
        return "\n".join(lines).strip()

    @staticmethod
    def extract_title(markdown: str) -> str:
        parsed = inner_frontmatter(markdown)
        if parsed is not None:
            try:
                loaded = load_yaml_mapping(parsed[0])
            except (yaml.YAMLError, ValueError):
                loaded = {}
            if isinstance(loaded.get("title"), str):
                title = re.sub(r"\s+", " ", loaded["title"]).strip()
                if title:
                    return title
        h1 = NoteFormatter._H1_TEXT.search(mask_fenced_code(markdown))
        return h1.group(1).strip() if h1 else ""

    # --- Evidence and frontmatter fields -----------------------------------------------------

    @classmethod
    def format_evidence_lines(cls, evidence: Any, *, language: str) -> list[str]:
        lines = (cls._format_evidence_line(item, language) for item in cls._coerce_evidence_items(evidence))
        return list(dict.fromkeys(line for line in lines if line))

    @classmethod
    def _coerce_evidence_items(cls, evidence: Any) -> list[Any]:
        if evidence is None or evidence == "" or evidence == []:
            return []
        if isinstance(evidence, str):
            text = evidence.strip()
            if not text:
                return []
            if text[0] in "[{":
                try:
                    loaded = json.loads(text)
                except json.JSONDecodeError:
                    return [text]
                return cls._coerce_evidence_items(loaded)
            return [text]
        if isinstance(evidence, dict):
            return [evidence]
        if isinstance(evidence, list):
            return list(evidence)
        return []

    @classmethod
    def _format_evidence_line(cls, item: Any, language: str) -> str:
        if isinstance(item, str):
            return re.sub(r"\s+", " ", item).strip()
        if not isinstance(item, dict):
            return ""
        title = re.sub(r"https?://\S+", "", str(item.get("title") or ""))
        title = html.unescape(re.sub(r"\s+", " ", title)).strip()
        site = re.sub(r"\s+", " ", str(item.get("site") or "")).strip()
        site = site.removeprefix("www.")
        status = str(item.get("status") or "").strip().lower()
        words = wording(language)
        label = words.evidence_status_labels.get(status, "")
        title = title or site
        if not title:
            return ""
        extras = [part for part in (site if site and site not in title else "", label) if part]
        if extras:
            return words.evidence_line.format(title=title, extras=words.evidence_separator.join(extras))
        return title

    @classmethod
    def refresh_research_metadata(
        cls, markdown: str, *, verification: str,
        evidence: list[dict[str, str]], evidence_enabled: bool, language: str,
    ) -> str:
        """Refresh managed properties without running body/title repair on an edited draft."""
        _, body = split_frontmatter_block(markdown)
        fields: dict[str, Any] = {"verification": verification}
        formatted = cls.format_evidence_lines(evidence, language=language) if evidence_enabled else []
        if formatted:
            fields["evidence"] = formatted
        else:
            markdown = cls._drop_frontmatter_key(markdown, "evidence")
        updated = cls.upsert_frontmatter_fields(markdown, fields)
        frontmatter, _ = split_frontmatter_block(updated)
        return frontmatter + body

    @classmethod
    def refresh_evidence_field(cls, markdown: str, *, language: str) -> str:
        loaded = cls._frontmatter_mapping(markdown)
        if loaded is None:
            return markdown
        formatted = cls.format_evidence_lines(loaded.get("evidence"), language=language)
        if not formatted or formatted == loaded.get("evidence"):
            return markdown
        return cls.upsert_frontmatter_fields(markdown, {"evidence": formatted})

    @staticmethod
    def _format_frontmatter_field(key: str, value: Any) -> str:
        # Evidence arrives already normalized by format_evidence_lines.
        if key == "evidence" and isinstance(value, list) and value:
            return "evidence:\n" + "\n".join(
                "  - " + json.dumps(item, ensure_ascii=False) for item in value
            )
        return f"{key}: " + json.dumps(value, ensure_ascii=False)

    @staticmethod
    def upsert_frontmatter_fields(markdown: str, fields: dict[str, Any]) -> str:
        parsed = inner_frontmatter(markdown)
        if parsed is None:
            frontmatter, body = "", markdown.lstrip("\n")
        else:
            frontmatter, body = parsed
        # Callers pass evidence already formatted in the note's language.
        for key, value in fields.items():
            if value is None or value == "" or value == []:
                continue
            line = NoteFormatter._format_frontmatter_field(key, value)
            frontmatter, replaced = replace_frontmatter_field(frontmatter, key, line)
            if not replaced:
                if frontmatter.strip():
                    frontmatter = frontmatter.rstrip() + "\n" + line + "\n"
                else:
                    frontmatter = line + "\n"
        return f"---\n{frontmatter.rstrip()}\n---\n{body}".strip()

    @staticmethod
    def _drop_frontmatter_key(markdown: str, key: str) -> str:
        parsed = inner_frontmatter(markdown)
        if parsed is None:
            return markdown
        frontmatter, body = parsed
        frontmatter, removed = remove_frontmatter_field(frontmatter, key)
        if not removed:
            return markdown
        return f"---\n{frontmatter.rstrip()}\n---\n{body}".strip()

    # --- Body cleanup ------------------------------------------------------------------------

    _REFERENCE_HEADING = r"## (?:参考资料|References)"

    @classmethod
    def remove_reference_section(cls, markdown: str) -> str:
        structural = mask_fenced_code(markdown)
        matches = list(re.finditer(rf"(?ms)^{cls._REFERENCE_HEADING}\s*$.*?(?=^##\s|\Z)", structural))
        for match in reversed(matches):
            markdown = markdown[: match.start()] + markdown[match.end() :]
        return markdown.rstrip()

    @staticmethod
    def replace_pending_warning(markdown: str, *, language: str) -> str:
        return re.sub(
            r"(?mi)^>\s*\[!warning\]\s*待核实\s*$",
            f"> [!warning] {wording(language).quality_title}",
            markdown,
        )

    @classmethod
    def remove_body_urls(
        cls,
        markdown: str,
        allowed_external_urls: set[str] | None = None,
    ) -> str:
        frontmatter, body = split_frontmatter_block(markdown)
        return frontmatter + remove_body_external_links(body, allowed_external_urls)

    @classmethod
    def strip_body_timecodes(cls, markdown: str) -> str:
        frontmatter, body = split_frontmatter_block(markdown)
        lines = body.splitlines()
        fenced = fence_line_mask(lines)
        cleaned_lines: list[str] = []
        for index, line in enumerate(lines):
            if fenced[index] or ORIGINAL_TITLE_LINE.match(line):
                cleaned_lines.append(line)
                continue
            stripped = cls._WRAPPED_TIMECODE.sub("", line)
            stripped = cls._SPOKEN_TIME_PHRASE.sub("", stripped)
            stripped = cls._SPOKEN_TIME_LABEL.sub("", stripped)
            stripped = cls._EMPTY_WRAPPER.sub("", stripped)
            stripped = cls._LEADING_TIMECODE.sub("", stripped)
            stripped = cls._TRAILING_TIMECODE.sub("", stripped)
            stripped = re.sub(r"(?<=\S)[ \t]{2,}", " ", stripped).rstrip()
            if not re.match(r"^[ \t]", line):
                stripped = stripped.lstrip(" \t")
            if stripped.strip() or not line.strip():
                cleaned_lines.append(stripped)
        cleaned_body = "\n".join(cleaned_lines)
        if body.endswith("\n") and not cleaned_body.endswith("\n"):
            cleaned_body += "\n"
        return frontmatter + cleaned_body

    @classmethod
    def body_has_timecode(cls, markdown: str) -> bool:
        _, body = split_frontmatter_block(markdown)
        structural = mask_fenced_code(body)
        structural = re.sub(rf"(?m)^\s*{ORIGINAL_TITLE_LABEL}.*$", "", structural)
        return any(
            pattern.search(structural)
            for pattern in (
                cls._WRAPPED_TIMECODE,
                cls._SPOKEN_TIME_PHRASE,
                cls._SPOKEN_TIME_LABEL,
                cls._LEADING_TIMECODE,
                cls._TRAILING_TIMECODE,
            )
        )

    @staticmethod
    def remove_transcript_footnotes(markdown: str) -> str:
        lines = markdown.splitlines()
        fenced = fence_line_mask(lines)
        result: list[str] = []
        index = 0
        while index < len(lines):
            if fenced[index]:
                result.append(lines[index])
                index += 1
                continue
            if re.match(r"^\[\^[^\]]+\]:", lines[index]):
                index += 1
                while index < len(lines) and not fenced[index] and (
                    not lines[index].strip() or lines[index].startswith((" ", "\t"))
                ):
                    index += 1
                continue
            # Inline code is matched first so `[^0-9]` inside it survives.
            result.append(
                re.sub(
                    rf"{INLINE_CODE.pattern}|\[\^[^\]]+\]",
                    lambda match: match.group(0) if match.group(1) else "",
                    lines[index],
                )
            )
            index += 1
        return "\n".join(result).rstrip()

    @staticmethod
    def remove_original_video_info_callout(markdown: str) -> str:
        lines = markdown.splitlines()
        fenced = fence_line_mask(lines)
        result: list[str] = []
        index = 0
        while index < len(lines):
            line = lines[index]
            if not fenced[index] and re.match(
                r"^>\s*\[!quote\]\s*(?:原视频信息|Original video info(?:rmation)?)\s*$", line, re.IGNORECASE
            ):
                index += 1
                while index < len(lines) and (
                    not lines[index].strip()
                    or (lines[index].startswith(">") and not CALLOUT_START.match(lines[index]))
                ):
                    index += 1
                continue
            result.append(line)
            index += 1
        return "\n".join(result).strip()

    # --- Validation --------------------------------------------------------------------------

    @staticmethod
    def _invalid_tags(tags: Any) -> Message | None:
        if not isinstance(tags, list) or not 3 <= len(tags) <= 5:
            return msg("note.tags_count")
        if any(not isinstance(tag, str) or not tag.strip() for tag in tags):
            return msg("note.tags_empty")
        if len({tag.strip() for tag in tags}) != len(tags):
            return msg("note.tags_duplicate")
        if any(is_source_tag(tag) for tag in tags):
            return msg("note.tags_source")
        return None

    @classmethod
    def wiki_target_key(cls, inner: str) -> str:
        target = inner.split("|", 1)[0].strip().replace("\\", "/")
        target = target.split("#", 1)[0].split("^", 1)[0].strip()
        if target.lower().endswith(".md"):
            target = target[:-3]
        return target.strip("/")

    @classmethod
    def _wiki_link_error(
        cls,
        structural: str,
        allowed_wiki_targets: set[str] | None,
    ) -> Message | None:
        """Wiki links are allowed only to known vault notes, and never carry external links."""
        matches = list(cls._WIKI_LINK_PATTERN.finditer(structural))
        leftover = cls._WIKI_LINK_PATTERN.sub(" ", structural)
        has_stray = "[[" in leftover or "]]" in leftover
        if not matches and not has_stray:
            return None
        allowed = {item.strip().strip("/") for item in (allowed_wiki_targets or set()) if item.strip()}
        if not allowed or has_stray:
            return msg("note.wiki_link")

        def links_out(text: str) -> bool:
            return is_external_target(text) or contains_external_link(text)

        for match in matches:
            inner = match.group(1)
            target = cls.wiki_target_key(inner)
            alias = inner.split("|", 1)[1].strip() if "|" in inner else ""
            if not target or links_out(target) or (alias and links_out(alias)) or target not in allowed:
                return msg("note.wiki_link")
        return None

    @classmethod
    def validate_markdown(
        cls,
        markdown: str,
        expected_original_video_url: str = "",
        allowed_wiki_targets: set[str] | None = None,
        allowed_external_urls: set[str] | None = None,
        *,
        language: str,
    ) -> list[Message]:
        """Why the finished note breaks the note policy; empty when valid.

        The App shows each issue by its code; ``repair_feedback`` words them for the model.
        The summary heading must be the note language's; other structures are
        recognised in either language.
        """
        structural = mask_fenced_code(markdown)
        errors, title = cls._frontmatter_errors(markdown, expected_original_video_url)
        errors += cls._structure_errors(structural, title, language)
        errors += cls._content_rule_errors(
            markdown, structural, allowed_wiki_targets, allowed_external_urls, language
        )
        return errors

    @classmethod
    def _frontmatter_errors(
        cls,
        markdown: str,
        expected_original_video_url: str,
    ) -> tuple[list[Message], str]:
        """Errors from the YAML block, plus the valid YAML title ("" when unusable)."""
        yaml_data, errors = cls._parse_frontmatter_for_validation(markdown)
        raw_title = yaml_data.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) else ""
        if raw_title is None or (isinstance(raw_title, str) and not title):
            errors.append(msg("note.title_missing"))
        elif not isinstance(raw_title, str):
            errors.append(msg("note.title_not_text"))
        tag_error = cls._invalid_tags(yaml_data.get("tags") or [])
        if tag_error:
            errors.append(tag_error)
        if any(
            key not in cls._TRACE_YAML_KEYS and yaml_value_contains_external_link(value)
            for key, value in yaml_data.items()
        ):
            errors.append(msg("note.yaml_external_link"))
        if (
            expected_original_video_url
            and str(yaml_data.get("source") or "").strip() != expected_original_video_url
        ):
            errors.append(msg("note.source_mismatch"))
        return errors, title

    @staticmethod
    def _parse_frontmatter_for_validation(markdown: str) -> tuple[dict[str, Any], list[Message]]:
        parsed = inner_frontmatter(markdown)
        if parsed is None:
            if not markdown.startswith("---\n"):
                return {}, [msg("note.frontmatter_missing")]
            return {}, []
        if not parsed[0]:
            return {}, []
        try:
            return load_yaml_mapping(parsed[0]), []
        except DuplicateYamlKeyError:
            return {}, [msg("note.frontmatter_duplicate_key")]
        except (yaml.YAMLError, ValueError):
            return {}, [msg("note.frontmatter_unparsable")]

    @classmethod
    def _structure_errors(cls, structural: str, title: str, language: str) -> list[Message]:
        """H1, abstract and summary: each exactly once, in that order."""
        errors: list[Message] = []
        h1s = cls._H1_TEXT.findall(structural)
        if len(h1s) != 1:
            errors.append(msg("note.h1_count"))
        elif title and h1s[0].strip() != title:
            errors.append(msg("note.h1_title_mismatch"))
        if any(
            previous.lstrip().startswith(">")
            and re.match(r"^[ \t]{0,3}>[ \t]*\[![\w-]+\]", line)
            for previous, line in itertools.pairwise(structural.splitlines())
        ):
            errors.append(msg("note.callout_marker"))
        abstract_headers = list(ABSTRACT_HEADER_LINE.finditer(structural))
        if len(abstract_headers) != 1:
            errors.append(msg("note.abstract_count"))
        elif not cls._abstract_is_well_formed(structural[abstract_headers[0].end() :]):
            errors.append(msg("note.abstract_shape"))
        summary_heading = wording(language).summary_heading
        summary_headers = list(re.finditer(rf"(?m)^{re.escape(summary_heading)}\s*$", structural))
        if len(summary_headers) != 1:
            errors.append(msg("note.summary_section", heading=summary_heading))
        if (
            len(h1s) == 1
            and len(abstract_headers) == 1
            and len(summary_headers) == 1
            and not (
                structural.find(f"# {h1s[0]}") < abstract_headers[0].start()
                < summary_headers[0].start()
            )
        ):
            errors.append(msg("note.structure_order"))
        return errors

    @staticmethod
    def _abstract_is_well_formed(after_header: str) -> bool:
        abstract_lines: list[str] = []
        for line in after_header.splitlines():
            if CALLOUT_START.match(line):
                break
            if not line.startswith(">"):
                if line.strip():
                    break
                continue
            abstract_lines.append(re.sub(r"^>\s?", "", line).strip())
        bullet_count = sum(bool(re.match(r"^[-*]\s+\S", line)) for line in abstract_lines)
        conclusions = [
            line for line in abstract_lines if line and not re.match(r"^[-*]\s+\S", line)
        ]
        return len(conclusions) == 1 and 1 <= bullet_count <= 5

    @classmethod
    def _content_rule_errors(
        cls,
        markdown: str,
        structural: str,
        allowed_wiki_targets: set[str] | None,
        allowed_external_urls: set[str] | None,
        language: str,
    ) -> list[Message]:
        errors: list[Message] = []
        prose = mask_inline_code(structural)
        wiki_error = cls._wiki_link_error(prose, allowed_wiki_targets)
        if wiki_error:
            errors.append(wiki_error)
        if re.search(r"\[\^[^\]]+\](?::)?", prose):
            errors.append(msg("note.footnotes"))
        if len(re.findall(rf"(?m)^\s*{ORIGINAL_TITLE_LABEL}", markdown)) > 1:
            errors.append(msg("note.original_title_repeated"))
        if "[!warning] 待核实" in markdown:
            errors.append(msg("note.unverified_block"))
        if re.search(
            r"(?m)^##\s*(?:(?:原始)?(?:字幕(?:全文)?|转录(?:文本)?|逐字稿)|"
            r"(?i:(?:full\s+|raw\s+)?(?:transcript|subtitles|captions)))\s*$",
            structural,
        ):
            errors.append(msg("note.raw_transcript"))
        groups = [
            cls._callout_limit_group(match.group("kind"), match.group("title"))
            for match in map(cls._CALLOUT_HEADER.match, structural.splitlines())
            if match
        ]
        if groups.count("tip") > cls._CALLOUT_LIMITS["tip"]:
            errors.append(msg("note.tip_callouts"))
        if groups.count("other") > cls._CALLOUT_LIMITS["other"]:
            errors.append(msg("note.other_callouts"))
        if len(re.findall(r"==.+?==", structural)) > 2:
            errors.append(msg("note.highlights"))
        errors += mermaid_errors(markdown)
        if re.search(rf"(?m)^{cls._REFERENCE_HEADING}\s*$", structural):
            errors.append(msg("note.references_section"))
        _, body = split_frontmatter_block(markdown)
        if body_contains_external_link(body, allowed_external_urls):
            errors.append(msg("note.unlinked_source"))
        if cls.body_has_timecode(markdown):
            errors.append(msg("note.timecodes"))
        return errors


# The model's wording for each validation issue, sent back in the repair prompt.
# The App's wording for the same codes lives in Localizable.strings.
_REPAIR_FEEDBACK = {
    "note.tags_count": "YAML tags 必须包含 3–5 个主题标签",
    "note.tags_empty": "YAML tags 必须是非空字符串",
    "note.tags_duplicate": "YAML tags 不得重复",
    "note.tags_source": "YAML tags 不得使用抖音、YouTube、B站、视频或字幕等来源标签",
    "note.wiki_link": "不得包含 Wiki 链接",
    "note.title_missing": "YAML 必须包含 title",
    "note.title_not_text": "YAML title 必须是非空字符串",
    "note.yaml_external_link": "YAML 仅允许 source 和 evidence 包含外部链接或域名",
    "note.source_mismatch": "YAML 必须包含正确的 source 链接",
    "note.frontmatter_missing": "必须以 YAML frontmatter 开头",
    "note.frontmatter_duplicate_key": "YAML frontmatter 不得包含重复键",
    "note.frontmatter_unparsable": "YAML frontmatter 必须可以被正确解析",
    "note.h1_count": "必须且只能包含一个 H1",
    "note.h1_title_mismatch": "YAML title 必须与 H1 完全一致",
    "note.callout_marker": "Callout 标记必须位于引用块首行，不能在同一引用块内重复",
    "note.abstract_count": "必须且只能包含一个核心摘要 Callout",
    "note.abstract_shape": "核心摘要必须包含一句结论和 1–5 个要点",
    "note.summary_section": "必须且只能包含一个总结章节，标题固定为 `{heading}`",
    "note.structure_order": "成品结构必须依次为 H1、核心摘要、正文和总结",
    "note.footnotes": "最终笔记不得包含字幕脚注",
    "note.original_title_repeated": "原视频标题不得重复",
    "note.unverified_block": "成功笔记不得包含待核实项",
    "note.raw_transcript": "最终笔记不得附带原始字幕",
    "note.tip_callouts": "补充 Callout 最多四个",
    "note.other_callouts": "非摘要 Callout 最多两个",
    "note.highlights": "高亮最多两处",
    "note.references_section": "不得包含参考资料章节",
    "note.unlinked_source": "正文不得包含未关联证据来源的链接",
    "note.timecodes": "正文不得标注口播时间或字幕时间码",
    "note.mermaid_count": "Mermaid 最多三张",
    "note.mermaid_unclosed": "Mermaid 图的代码块没有闭合，请在图的末尾单独一行补上 ```",
    "note.mermaid_empty": "Mermaid 图是空的，请写出图的内容或删掉这个代码块",
    "note.mermaid_type": "Mermaid 图第一行必须是图类型，例如 flowchart TD、sequenceDiagram、mindmap",
    "note.mermaid_no_nodes": "Mermaid 图只有图类型，没有节点，请补上内容或删掉这个代码块",
    "note.mermaid_parentheses": 'Mermaid 图的节点文字含半角括号，必须用双引号包住，例如 A["文字(说明)"]',
}


def repair_feedback(issues: list[Message]) -> list[str]:
    # Only text parameters reach this wording (the summary heading).
    return [_REPAIR_FEEDBACK[issue.code].format_map(issue.params) for issue in issues]
