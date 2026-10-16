from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


class JobStatus(StrEnum):
    queued = "queued"
    downloading = "downloading"
    transcribing = "transcribing"
    analyzing = "analyzing"
    verifying = "verifying"
    organizing = "organizing"
    awaiting_confirmation = "awaiting_confirmation"
    succeeded = "succeeded"
    needs_action = "needs_action"
    failed = "failed"
    cancelled = "cancelled"


ACTIVE_STATUSES = {status.value for status in JobStatus if status not in {
    JobStatus.awaiting_confirmation,
    JobStatus.succeeded,
    JobStatus.needs_action,
    JobStatus.failed,
    JobStatus.cancelled,
}}
DUPLICATE_BLOCKING_STATUSES = tuple(
    sorted(
        ACTIVE_STATUSES
        | {
            JobStatus.awaiting_confirmation.value,
            JobStatus.needs_action.value,
            JobStatus.succeeded.value,
        }
    )
)


@dataclass
class VideoMetadata:
    source_url: str
    canonical_url: str
    title: str = ""
    description: str = ""
    author: str = ""
    published_at: str = ""
    video_id: str = ""


CLAIM_TYPES = frozenset(
    {"personal_account", "opinion", "external_fact", "general_claim"}
)
SKIP_SEARCH_CLAIM_TYPES = frozenset({"personal_account", "opinion"})
# Ordered: the analysis prompt lists them as given. Anything else becomes 混合型.
CONTENT_TYPES = ("教程操作", "知识讲解", "观点评论", "经验复盘", "清单测评", "资讯事件", "混合型")
RESEARCH_UI_KEYS = (
    "provider",
    "status",
    "search_count",
    "read_count",
    "elapsed_seconds",
    "current_query",
    "stop_reason",
)


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    search_rounds: int = 0
    asr_seconds: int = 0
    repair_used: bool = False
    repair_reasons: list[str] = field(default_factory=list)
    review_used: bool = False
    review_model: str = ""
    review_status: str = ""
    review_reasons: list[str] = field(default_factory=list)
    vault_metadata_matches: int = 0
    vault_excerpt_matches: int = 0
    vault_excerpt_chars: int = 0
    research_state: dict[str, Any] = field(default_factory=dict)

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.search_rounds += other.search_rounds
        self.asr_seconds += other.asr_seconds
        self.repair_used = self.repair_used or other.repair_used
        self.repair_reasons.extend(
            reason for reason in other.repair_reasons if reason not in self.repair_reasons
        )
        self.review_used = self.review_used or other.review_used
        self.review_model = other.review_model or self.review_model
        self.review_status = other.review_status or self.review_status
        self.review_reasons.extend(
            reason for reason in other.review_reasons if reason not in self.review_reasons
        )
        self.vault_metadata_matches = max(
            self.vault_metadata_matches, other.vault_metadata_matches
        )
        self.vault_excerpt_matches = max(
            self.vault_excerpt_matches, other.vault_excerpt_matches
        )
        self.vault_excerpt_chars = max(
            self.vault_excerpt_chars, other.vault_excerpt_chars
        )


_HOTWORD_SPLIT = re.compile(r"[\s,，。！？、；：:|/—·【】\[\]()（）《》\"“”‘’]+")
_LATIN_TERM = re.compile(r"^[A-Za-z][A-Za-z0-9+.#_-]{1,31}$")
_CLAUSE_CHARS = re.compile(r"^[\u4e00-\u9fff0-9A-Za-z+.#_-]+$")
_HOTWORD_STOP = frozenset(
    {
        "的",
        "了",
        "是",
        "在",
        "我",
        "你",
        "他",
        "她",
        "这",
        "那",
        "和",
        "与",
        "或",
        "一个",
        "什么",
        "怎么",
        "如果",
        "因为",
        "所以",
        "以及",
        "还有",
        "抖音",
        "视频",
        "字幕",
        "分享",
        "点赞",
        "关注",
        "评论",
        "抖音视频",
        "YouTube",
        "B站",
        "哔哩哔哩",
    }
)
_MIN_MS_PER_CHAR = 40
_MAX_MS_PER_CHAR = 900
_WORD_CONFIDENCE_FLOOR = 0.65


def extract_asr_hotwords(*parts: str, limit: int = 24) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add(token: str) -> None:
        value = re.sub(r"\s+", " ", token).strip(" .")
        key = value.casefold()
        if not value or key in seen or value in _HOTWORD_STOP:
            return
        seen.add(key)
        found.append(value)

    for part in parts:
        text = str(part or "").strip()
        if not text:
            continue
        compact_all = re.sub(r"\s+", "", text)
        if 2 <= len(compact_all) <= 12 and not _HOTWORD_SPLIT.search(text):
            add(text)
        for token in _HOTWORD_SPLIT.split(text):
            if not token:
                continue
            if _LATIN_TERM.fullmatch(token):
                add(token)
                continue
            compact = re.sub(r"\s+", "", token)
            if 2 <= len(compact) <= 12 and _CLAUSE_CHARS.fullmatch(compact):
                add(compact)
    return found[:limit]


class ModelReplyError(ValueError):
    """A model reply is valid JSON, but a collection field has the wrong type."""


def _reply_list(data: dict[str, Any], key: str) -> list[Any]:
    """``data[key]`` or []; a present value must be a JSON array."""
    value = data.get(key)
    if not value:
        return []
    if not isinstance(value, list):
        raise ModelReplyError(f"模型回复字段 {key} 必须是数组")
    return value


def _cites_segments(item: dict[str, Any]) -> bool:
    ids = item.get("source_segment_ids") or []
    return isinstance(ids, list) and any(str(value).strip() for value in ids)


def _choice(value: Any, allowed: set[str] | frozenset[str], default: str) -> str:
    text = str(value or "").strip()
    return text if text in allowed else default


def _non_negative_ms(data: dict[str, Any], key: str) -> int:
    """Read `<key>_ms`, falling back to DashScope's `<key>_time`."""
    return max(int(data.get(f"{key}_ms") or data.get(f"{key}_time") or 0), 0)


def _word_confidence(raw: Any) -> float | None:
    """Accept 0–1 or percentage confidence; anything else is unknown."""
    if raw is None or raw == "":
        return None
    try:
        confidence = float(raw)
    except (TypeError, ValueError):
        return None
    if 1.0 < confidence <= 100.0:
        return confidence / 100.0
    return confidence if 0.0 <= confidence <= 1.0 else None


def speaker_label(value: Any) -> str:
    if value is None or value == "":
        return ""
    try:
        return f"说话人{int(value) + 1}"
    except (TypeError, ValueError):
        return str(value).strip()


def collapse_single_speaker(segments: list["TranscriptSegment"]) -> None:
    labels = {item.speaker for item in segments if item.speaker}
    if len(labels) <= 1:
        for item in segments:
            item.speaker = ""


@dataclass
class TranscriptWord:
    text: str
    begin_ms: int = 0
    end_ms: int = 0
    confidence: float | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TranscriptWord | None":
        if not isinstance(data, dict):
            return None
        text = str(data.get("text") or "").strip()
        if not text:
            return None
        return cls(
            text=text,
            begin_ms=_non_negative_ms(data, "begin"),
            end_ms=_non_negative_ms(data, "end"),
            confidence=_word_confidence(data.get("confidence")),
        )


def word_is_uncertain(word: TranscriptWord) -> bool:
    if word.confidence is not None:
        return word.confidence < _WORD_CONFIDENCE_FLOOR
    text = re.sub(r"\s+", "", word.text)
    if not text or re.fullmatch(r"[\W_]+", text, re.UNICODE):
        return False
    duration = max(word.end_ms - word.begin_ms, 0)
    if duration <= 0:
        return False
    per_char = duration / max(len(text), 1)
    return per_char < _MIN_MS_PER_CHAR or per_char > _MAX_MS_PER_CHAR


def uncertain_spans_from_words(
    words: list[TranscriptWord], *, limit: int = 12
) -> list[str]:
    spans: list[str] = []
    current: list[str] = []
    current_latin = False

    def flush() -> None:
        nonlocal current, current_latin
        if not current:
            return
        joined = " ".join(current) if current_latin else "".join(current)
        if joined and joined not in spans:
            spans.append(joined)
        current = []
        current_latin = False

    for word in words:
        if not word_is_uncertain(word):
            flush()
            continue
        token = word.text.strip()
        if not token:
            continue
        latin = bool(_LATIN_TERM.fullmatch(token) or re.search(r"[A-Za-z]", token))
        if current and latin != current_latin:
            flush()
        current.append(token)
        current_latin = latin
        if len(spans) >= limit:
            current = []
            break
    flush()
    return spans[:limit]


@dataclass
class TranscriptSegment:
    segment_id: str
    begin_ms: int
    end_ms: int
    text: str
    language: str = ""
    speaker: str = ""
    uncertain_spans: list[str] = field(default_factory=list)
    words: list[TranscriptWord] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any], index: int = 0) -> "TranscriptSegment":
        words = [
            word
            for item in data.get("words") or []
            if (word := TranscriptWord.from_dict(item)) is not None
        ]
        raw_spans = data.get("uncertain_spans")
        spans = [str(item).strip() for item in raw_spans if str(item).strip()] if isinstance(raw_spans, list) else []
        speaker = str(data.get("speaker") or "").strip()
        if not speaker and "speaker_id" in data:
            speaker = speaker_label(data.get("speaker_id"))
        return cls(
            segment_id=str(data.get("segment_id") or data.get("sentence_id") or f"s{index + 1}"),
            begin_ms=_non_negative_ms(data, "begin"),
            end_ms=_non_negative_ms(data, "end"),
            text=str(data.get("text") or "").strip(),
            language=str(data.get("language") or "").strip(),
            speaker=speaker,
            uncertain_spans=spans or uncertain_spans_from_words(words),
            words=words,
        )


@dataclass
class TranscriptionResult:
    text: str
    segments: list[TranscriptSegment] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TranscriptionResult":
        segments = [
            TranscriptSegment.from_dict(item, index)
            for index, item in enumerate(data.get("segments") or [])
            if isinstance(item, dict) and str(item.get("text") or "").strip()
        ]
        collapse_single_speaker(segments)
        text = str(data.get("text") or "").strip()
        if not text:
            text = "\n".join(segment.text for segment in segments)
        return cls(text=text, segments=segments)

    @classmethod
    def from_text(cls, text: str) -> "TranscriptionResult":
        stripped = text.strip()
        segment = TranscriptSegment("s1", 0, 0, stripped) if stripped else None
        return cls(text=stripped, segments=[segment] if segment else [])


# The speaker label of segments that video understanding read off the picture.
VISUAL_SPEAKER = "画面"


@dataclass
class VisualFinding:
    """One thing read off the picture, cited like a subtitle line as ``finding_id`` (v1, v2, …)."""

    finding_id: str
    begin_ms: int
    end_ms: int
    kind: str
    text: str


@dataclass
class VisualReading:
    """What video understanding saw, and what it cost."""

    findings: list[VisualFinding] = field(default_factory=list)
    overview: str = ""
    shots: int = 0
    looks: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    # Why the reading stopped short; the job goes on with the words alone.
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def merged_into(self, transcription: TranscriptionResult) -> TranscriptionResult:
        """The transcript with each finding as a 画面 segment at its time.

        A finding sorts after the subtitle that starts at the same moment, so a
        line keeps the picture it talks about right after it.
        """
        if not self.findings:
            return transcription
        visual = [
            TranscriptSegment(
                finding.finding_id,
                finding.begin_ms,
                finding.end_ms,
                f"{finding.kind}：{finding.text}" if finding.kind else finding.text,
                speaker=VISUAL_SPEAKER,
            )
            for finding in self.findings
        ]
        merged = sorted(
            [*transcription.segments, *visual],
            key=lambda segment: (segment.begin_ms, segment.speaker == VISUAL_SPEAKER),
        )
        return TranscriptionResult(
            text="\n".join(segment.text for segment in merged), segments=merged
        )


@dataclass
class SearchSource:
    title: str
    url: str


@dataclass
class Evidence:
    query: str
    reason: str
    summary: str
    sources: list[SearchSource] = field(default_factory=list)
    fetched_excerpts: list[dict[str, str]] = field(default_factory=list)
    status: str = "unresolved"
    correction: str = ""
    confidence: str = "low"
    critical: bool = False
    attempts: int = 0
    unit_ids: list[str] = field(default_factory=list)


@dataclass
class ContentUnit:
    unit_id: str
    kind: str
    text: str
    source_segment_ids: list[str] = field(default_factory=list)
    importance: str = "supporting"
    attribution: str = "author"
    confidence: str = "medium"
    verification_required: bool = False
    claim_type: str = "external_fact"
    validated_source_text: str = field(default="", init=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any], index: int = 0) -> "ContentUnit":
        return cls(
            unit_id=str(data.get("unit_id") or f"u{index + 1}").strip(),
            kind=str(data.get("kind") or "claim").strip(),
            text=str(data.get("text") or "").strip(),
            source_segment_ids=[
                str(item).strip()
                for item in _reply_list(data, "source_segment_ids")
                if str(item).strip()
            ],
            importance=_choice(data.get("importance"), {"core", "supporting"}, "supporting"),
            attribution=_choice(
                data.get("attribution"), {"author", "external"}, "author"
            ),
            confidence=_choice(data.get("confidence"), {"high", "medium", "low"}, "medium"),
            verification_required=bool(data.get("verification_required")),
            claim_type=_choice(data.get("claim_type"), CLAIM_TYPES, ""),
        )


@dataclass(frozen=True)
class CategorySpec:
    path: str
    parent_path: str
    description: str
    source: str = "seed"
    status: str = "active"
    creation_reason: str = ""


@dataclass
class CategoryDecision:
    path: str
    confidence: str
    reason: str
    candidate_path: str = ""
    reviewed_by: str = "flash"
    create_new: bool = False
    parent_path: str = ""
    parent_description: str = ""
    description: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CategoryDecision":
        path = str(data.get("path") or "").strip().strip("/")
        return cls(
            path=path,
            confidence=_choice(str(data.get("confidence") or "").lower(), {"high", "medium", "low"}, "low"),
            reason=str(data.get("reason") or "").strip(),
            candidate_path=str(data.get("candidate_path") or path).strip().strip("/"),
            reviewed_by=str(data.get("reviewed_by") or "flash").strip().lower(),
            create_new=bool(data.get("create_new")),
            parent_path=str(data.get("parent_path") or "").strip().strip("/"),
            parent_description=str(data.get("parent_description") or "").strip(),
            description=str(data.get("description") or "").strip(),
        )


@dataclass
class QualityReview:
    status: str
    reasons: list[str] = field(default_factory=list)
    corrected_markdown: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "QualityReview":
        status = _choice(str(data.get("status") or "").lower(), {"pass", "corrected", "blocked"}, "blocked")
        raw_reasons = _reply_list(data, "reasons")
        if any(not isinstance(item, str) for item in raw_reasons):
            raise ModelReplyError("模型回复字段 reasons 必须是字符串数组")
        reasons = [item.strip() for item in raw_reasons if item.strip()]
        return cls(
            status=status,
            reasons=reasons,
            corrected_markdown=str(data.get("corrected_markdown") or ""),
        )


def _normalize_verification_query(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    query = str(item.get("query") or "").strip()
    if not query:
        return None
    normalized: dict[str, Any] = {
        "query": query,
        "reason": str(item.get("reason") or "需要核实").strip(),
        "critical": bool(item.get("critical")),
    }
    if isinstance(item.get("unit_ids"), list):
        unit_ids = [str(value).strip() for value in item["unit_ids"] if str(value).strip()]
        if unit_ids:
            normalized["unit_ids"] = unit_ids
    source_text = str(item.get("source_text") or "").strip()
    if source_text:
        normalized["source_text"] = source_text
    return normalized


@dataclass
class Analysis:
    proposed_title: str
    category: str
    content_type: str
    verification_queries: list[dict[str, Any]] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    content_units: list[ContentUnit] = field(default_factory=list)
    category_decision: CategoryDecision | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Analysis":
        normalized = [
            parsed
            for item in _reply_list(data, "verification_queries")
            if (parsed := _normalize_verification_query(item)) is not None
        ]
        # A unit may omit text when it cites source_segment_ids;
        # align_analysis_sources(recover_segments=True) copies the subtitle back.
        units = [
            ContentUnit.from_dict(item, index)
            for index, item in enumerate(_reply_list(data, "content_units"))
            if isinstance(item, dict) and (str(item.get("text") or "").strip() or _cites_segments(item))
        ]
        category = str(data.get("category") or "").strip()
        decision_data = data.get("category_decision")
        decision = CategoryDecision.from_dict(decision_data) if isinstance(decision_data, dict) else None
        return cls(
            proposed_title=str(data.get("proposed_title") or "未命名视频笔记").strip(),
            category=decision.path if decision else category,
            content_type=_choice(data.get("content_type"), set(CONTENT_TYPES), "混合型"),
            verification_queries=normalized,
            tags=_analysis_tags(data.get("tags") or []),
            content_units=units,
            category_decision=decision,
        )


# Tags that only name where a note came from. A topic tag that merely contains
# one of these words (短视频运营, 视频剪辑, 字幕翻译) is still a topic tag.
SOURCE_TAGS = frozenset(
    {"抖音", "douyin", "抖音视频", "视频", "短视频", "字幕", "tiktok", "youtube", "油管", "bilibili", "b站", "哔哩哔哩"}
)


def is_source_tag(tag: str) -> bool:
    return re.sub(r"\s+", "", tag).lstrip("#").lower() in SOURCE_TAGS


def _analysis_tags(raw_tags: Any) -> list[str]:
    """Up to five unique topic tags; source labels (抖音/YouTube/B站/视频/字幕) are dropped."""
    tags: list[str] = []
    if isinstance(raw_tags, list):
        for item in raw_tags:
            tag = str(item).strip().lstrip("#")
            if tag and tag not in tags and not is_source_tag(tag):
                tags.append(tag)
    return tags[:5]


@dataclass
class OrganizedNote:
    title: str
    category: str
    markdown: str
    unresolved: list[str] = field(default_factory=list)
    sources: list[SearchSource] = field(default_factory=list)

    @property
    def source_urls(self) -> set[str]:
        """The only external URLs the note body may link to."""
        return {source.url for source in self.sources}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
