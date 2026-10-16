"""Creator subtitles that can stand in for speech recognition.

Only a track the uploader wrote in the language spoken in the video counts.
Machine captions (YouTube's automatic captions, Bilibili's ``ai-`` tracks),
translations and danmaku are left out: recognizing the audio does better.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Any

from app.models import TranscriptSegment, TranscriptionResult


SUBTITLE_EXTS = ("vtt", "srt")
MAX_SUBTITLE_BYTES = 4 * 1024 * 1024
# A track that times less of the video than this is a partial one, such as
# lyrics or a title card, and recognizing the audio is the better source.
MIN_SPEECH_COVERAGE = 0.3
_NON_SPEECH_TRACKS = frozenset({"danmaku", "live_chat", "rechat", "comments"})
_MACHINE_PREFIXES = ("ai-",)
_SEGMENT_MAX_MS = 12_000
_SEGMENT_GAP_MS = 1_200
_SENTENCE_END = tuple("。！？!?…") + (".", "」", "”")
_TIMING = re.compile(
    r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})\s*-->\s*(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})"
)
_TAG = re.compile(r"<[^>]*>")
_SIMPLIFIED = re.compile(r"[-_](?:hans|cn|sg)\b")
_CJK = r"　-〿぀-ヿ㐀-䶿一-鿿＀-￯"
_CJK_GAP = re.compile(rf"(?<=[{_CJK}])\s+(?=[{_CJK}])")


@dataclass(frozen=True)
class SubtitleTrack:
    language: str
    ext: str
    url: str = ""
    data: str = ""


def _primary(language: str) -> str:
    return re.split(r"[-_]", language.strip().lower(), maxsplit=1)[0]


def spoken_language(info: dict[str, Any]) -> str:
    """The language spoken in the video, or "" when the extractor does not say.

    YouTube reports it as ``language`` and marks the automatic caption that
    follows the audio with an ``-orig`` suffix.
    """
    language = str(info.get("language") or "").strip()
    if language:
        return language
    for key in info.get("automatic_captions") or {}:
        if isinstance(key, str) and key.endswith("-orig"):
            return key.removesuffix("-orig")
    return ""


def _usable_entry(entries: Any) -> dict[str, Any] | None:
    if not isinstance(entries, list):
        return None
    for ext in SUBTITLE_EXTS:
        for entry in entries:
            if (
                isinstance(entry, dict)
                and entry.get("ext") == ext
                and (isinstance(entry.get("data"), str) or isinstance(entry.get("url"), str))
            ):
                return entry
    return None


def creator_subtitle_track(info: dict[str, Any]) -> SubtitleTrack | None:
    """The uploader's track in the spoken language; an exact tag wins, then Simplified script."""
    spoken = spoken_language(info)
    if not spoken:
        return None
    subtitles = info.get("subtitles") or {}
    if not isinstance(subtitles, dict):
        return None
    candidates: list[tuple[int, str, dict[str, Any]]] = []
    for key, entries in subtitles.items():
        if not isinstance(key, str):
            continue
        lowered = key.lower()
        if lowered in _NON_SPEECH_TRACKS or lowered.startswith(_MACHINE_PREFIXES):
            continue
        if _primary(key) != _primary(spoken):
            continue
        entry = _usable_entry(entries)
        if entry is None:
            continue
        # Notes are written in Simplified Chinese, so its script wins a tie.
        rank = 0 if lowered == spoken.lower() else 1 if _SIMPLIFIED.search(lowered) else 2
        candidates.append((rank, key, entry))
    if not candidates:
        return None
    _rank, key, entry = min(candidates, key=lambda item: item[0])
    return SubtitleTrack(
        language=key,
        ext=str(entry["ext"]),
        url=str(entry.get("url") or ""),
        data=str(entry.get("data") or ""),
    )


def _timestamp_ms(hours: str | None, minutes: str, seconds: str, fraction: str) -> int:
    millis = int(fraction.ljust(3, "0")[:3])
    return ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + millis


def _clean_cue_text(lines: list[str]) -> str:
    text = " ".join(_TAG.sub("", line).strip() for line in lines)
    text = html.unescape(text).replace("​", "")
    text = re.sub(r"\s+", " ", text).strip()
    return _CJK_GAP.sub("", text)


def _cues(text: str) -> list[tuple[int, int, str]]:
    """(begin_ms, end_ms, text) for each WebVTT or SubRip cue, in file order."""
    cues: list[tuple[int, int, str]] = []
    blocks = re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿"))
    for block in blocks:
        lines = block.strip("\n").split("\n")
        timing_index = next((index for index, line in enumerate(lines) if "-->" in line), None)
        if timing_index is None:
            continue  # WEBVTT header, NOTE, STYLE and REGION blocks
        match = _TIMING.search(lines[timing_index])
        if match is None:
            continue
        begin = _timestamp_ms(*match.group(1, 2, 3, 4))
        end = _timestamp_ms(*match.group(5, 6, 7, 8))
        cue_text = _clean_cue_text(lines[timing_index + 1 :])
        if cue_text and end >= begin:
            cues.append((begin, end, cue_text))
    return cues


def _joined(left: str, right: str) -> str:
    if re.search(rf"[{_CJK}]$", left) and re.match(rf"[{_CJK}]", right):
        return left + right
    return f"{left} {right}"


def parse_subtitles(text: str, language: str) -> TranscriptionResult:
    """Cues merged into sentence-sized segments; a repeated cue is kept once."""
    merged: list[tuple[int, int, str]] = []
    previous_text = ""
    for begin, end, cue_text in _cues(text):
        if merged and cue_text == previous_text:
            first, last, joined = merged[-1]
            merged[-1] = (first, max(last, end), joined)
            continue
        previous_text = cue_text
        if merged:
            first, last, joined = merged[-1]
            if (
                begin - last <= _SEGMENT_GAP_MS
                and end - first <= _SEGMENT_MAX_MS
                and not joined.endswith(_SENTENCE_END)
            ):
                merged[-1] = (first, max(last, end), _joined(joined, cue_text))
                continue
        merged.append((begin, end, cue_text))
    segments = [
        TranscriptSegment(f"s{index}", begin, end, segment_text, language=language)
        for index, (begin, end, segment_text) in enumerate(merged, 1)
    ]
    return TranscriptionResult(
        text="\n".join(segment.text for segment in segments), segments=segments
    )


def covers_speech(result: TranscriptionResult, duration_seconds: float | None) -> bool:
    """Whether the cues time enough of the video to replace recognition."""
    if not result.segments or not result.text.strip():
        return False
    if not duration_seconds or duration_seconds <= 0:
        return True
    timed = sum(max(segment.end_ms - segment.begin_ms, 0) for segment in result.segments)
    return timed / (duration_seconds * 1000) >= MIN_SPEECH_COVERAGE
