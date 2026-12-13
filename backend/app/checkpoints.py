from __future__ import annotations

import json
import hashlib
import os
import re
import stat
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

from app.fs_utils import fsync_directory, replace_synced_temp, write_synced_temp
from app.messages import MessageRuntimeError, MessageValueError, msg
from app.models import (
    Analysis,
    CategoryDecision,
    ContentUnit,
    Evidence,
    OrganizedNote,
    SearchSource,
    TranscriptSegment,
    TranscriptWord,
    TranscriptionResult,
    Usage,
    VideoMetadata,
    VisualFinding,
    VisualReading,
)
from app.vault import content_sha256


CHECKPOINT_VERSION = 1
# 2: the research state's stop_reason is an encoded message, not Chinese text.
RESEARCH_CHECKPOINT_VERSION = 2
DOWNLOAD_CHECKPOINT_VERSION = 2
VISUAL_CHECKPOINT_VERSION = 1
# The picture kept for video understanding, as video.<ext>.
KEPT_VIDEO_EXTS = ("mp4", "mkv", "webm", "mov")
_KEPT_VIDEO_NAME = re.compile(rf"video\.(?:{'|'.join(KEPT_VIDEO_EXTS)})")
# Anything a corrupt or hand-edited transcript checkpoint can raise while decoding.
_CORRUPT_TRANSCRIPT_ERRORS = (OSError, ValueError, TypeError, OverflowError, RecursionError)


class CheckpointPathError(MessageRuntimeError):
    pass


@dataclass(frozen=True)
class DownloadCheckpoint:
    metadata: VideoMetadata
    has_audio: bool
    video_path: Path | None

    def covers(self, *, transcript: bool, video: bool) -> bool:
        """Whether what was kept still serves the stages that need the source."""
        return (not transcript or self.has_audio) and (not video or self.video_path is not None)


def _require_fields(value: object, fields: Iterable[str]) -> dict[str, object]:
    """A mapping with every field its writer always writes.

    Checkpoints are not upgraded: a missing field raises KeyError, which voids
    the checkpoint so its stage reruns, instead of being filled with a default.
    """
    if not isinstance(value, dict) or any(name not in value for name in fields):
        raise KeyError("checkpoint field missing")
    return value


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise CheckpointPathError(msg("checkpoint.symlink"))


def validate_work_dir(
    jobs_root: Path, work_dir: Path, *, expected_job_id: str | None = None
) -> Path:
    root = jobs_root.resolve()
    if work_dir.is_symlink():
        raise CheckpointPathError(msg("checkpoint.work_dir_symlink"))
    resolved = work_dir.resolve()
    if resolved.parent != root:
        raise CheckpointPathError(msg("checkpoint.work_dir_outside"))
    if expected_job_id is not None and resolved.name != expected_job_id:
        raise CheckpointPathError(msg("checkpoint.work_dir_mismatch"))
    return resolved


def valid_file(path: Path) -> bool:
    _reject_symlink(path)
    return path.is_file() and path.stat().st_size > 0


def _read_checkpoint_text(path: Path) -> str | None:
    try:
        if not valid_file(path):
            return None
        text = path.read_text(encoding="utf-8")
    except CheckpointPathError:
        raise
    except (OSError, UnicodeError):
        return None
    return text if text.strip() else None


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _mapping_list(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _sources_from_payload(value: object) -> list[SearchSource]:
    sources = (_require_fields(source, _SOURCE_FIELDS) for source in _mapping_list(value))
    return [
        SearchSource(title=str(source["title"]), url=str(source["url"]))
        for source in sources
        if source["url"]
    ]


def _evidence_from_payload(item: dict[str, object]) -> Evidence:
    item = _require_fields(item, _EVIDENCE_FIELDS)
    return Evidence(
        query=str(item["query"]),
        reason=str(item["reason"]),
        summary=str(item["summary"]),
        sources=_sources_from_payload(item["sources"]),
        fetched_excerpts=_mapping_list(item["fetched_excerpts"]),
        status=str(item["status"]),
        correction=str(item["correction"]),
        confidence=str(item["confidence"]),
        critical=bool(item["critical"]),
        attempts=int(item["attempts"]),
        unit_ids=_string_list(item["unit_ids"]),
    )


def _load_versioned_payload(text: str, version: int) -> dict[str, object] | None:
    payload = json.loads(text)
    if not isinstance(payload, dict) or payload.get("schema_version") != version:
        return None
    return payload


def _analysis_from_checkpoint(value: object) -> Analysis | None:
    if not isinstance(value, dict):
        return None
    data = dict(_require_fields(value, _ANALYSIS_FIELDS))
    queries = data["verification_queries"]
    data["verification_queries"] = queries if isinstance(queries, list) else []
    data["tags"] = _string_list(data["tags"])
    units = []
    for raw_unit in _mapping_list(data["content_units"]):
        unit = dict(_require_fields(raw_unit, _CONTENT_UNIT_FIELDS))
        unit["source_segment_ids"] = _string_list(unit["source_segment_ids"])
        units.append(unit)
    data["content_units"] = units
    # Optional by design: an analysis without a category decision saves null.
    if data["category_decision"] is not None:
        _require_fields(data["category_decision"], _CATEGORY_DECISION_FIELDS)
    return Analysis.from_dict(data)


def atomic_write_text(path: Path, text: str) -> None:
    _reject_symlink(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = write_synced_temp(path.parent, text, prefix=f".{path.name}-")
    replace_synced_temp(temp_name, path)


def _research_state_payload(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, dict) else {}


def _usage_payload(usage: Usage) -> dict[str, object]:
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "search_rounds": usage.search_rounds,
        "repair_used": usage.repair_used,
        "repair_reasons": usage.repair_reasons,
        "review_used": usage.review_used,
        "review_model": usage.review_model,
        "review_status": usage.review_status,
        "review_reasons": usage.review_reasons,
        "vault_metadata_matches": usage.vault_metadata_matches,
        "vault_excerpt_matches": usage.vault_excerpt_matches,
        "vault_excerpt_chars": usage.vault_excerpt_chars,
        "research_state": _research_state_payload(usage.research_state),
    }


def _usage_from_payload(payload: object) -> Usage:
    data = _require_fields(payload, _USAGE_FIELDS)
    return Usage(
        input_tokens=int(data["input_tokens"]),
        output_tokens=int(data["output_tokens"]),
        search_rounds=int(data["search_rounds"]),
        repair_used=bool(data["repair_used"]),
        repair_reasons=_string_list(data["repair_reasons"]),
        review_used=bool(data["review_used"]),
        review_model=str(data["review_model"]),
        review_status=str(data["review_status"]),
        review_reasons=_string_list(data["review_reasons"]),
        vault_metadata_matches=int(data["vault_metadata_matches"]),
        vault_excerpt_matches=int(data["vault_excerpt_matches"]),
        vault_excerpt_chars=int(data["vault_excerpt_chars"]),
        research_state=_research_state_payload(data["research_state"]),
    )


# Field sets are taken from the writers, so a field added there is required here.
_SOURCE_FIELDS = tuple(asdict(SearchSource("", "")))
_EVIDENCE_FIELDS = tuple(asdict(Evidence("", "", "")))
_CONTENT_UNIT_FIELDS = tuple(asdict(ContentUnit("", "", "")))
_CATEGORY_DECISION_FIELDS = tuple(asdict(CategoryDecision("", "", "")))
_ANALYSIS_FIELDS = tuple(asdict(Analysis("", "", "")))
_USAGE_FIELDS = tuple(_usage_payload(Usage()))
_NOTE_FIELDS = tuple(OrganizedNote("", "", "").to_dict())
_VIDEO_METADATA_FIELDS = tuple(asdict(VideoMetadata("", "")))
_TRANSCRIPT_FIELDS = tuple(TranscriptionResult("").to_dict())
_TRANSCRIPT_SEGMENT_FIELDS = tuple(asdict(TranscriptSegment("", 0, 0, "")))
_TRANSCRIPT_WORD_FIELDS = tuple(asdict(TranscriptWord("")))
_VISUAL_READING_FIELDS = tuple(VisualReading().to_dict())
_VISUAL_FINDING_FIELDS = tuple(asdict(VisualFinding("", 0, 0, "", "")))


def _check_draft_path(path: Path) -> None:
    """Allow absent files, but never open or replace pipes and other special nodes."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode):
        _reject_symlink(path)
        raise OSError("Draft checkpoint is not a regular file")


def _draft_text(path: Path) -> str | None:
    """Distinguish a missing mirror from an unreadable one, preserving line endings."""
    _check_draft_path(path)
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None


def _pending_mirror(path: Path, previous: str | None, result: str) -> Path:
    # Bind a staged mirror to both sides of this particular replacement. A second
    # failed save can't overwrite the witness for an earlier committed generation.
    before = "missing" if previous is None else content_sha256(previous)
    generation = content_sha256(f"{before}:{content_sha256(result)}")
    return path.with_name(f".{path.name}.{generation}.pending")


def _publish_mirror(staged: Path, path: Path) -> None:
    _check_draft_path(staged)
    _check_draft_path(path)
    # Unlike a disposable temp file, the staged copy must survive a failed rename.
    os.replace(staged, path)
    fsync_directory(path.parent)


def save_organized_checkpoint(
    markdown_path: Path,
    result_path: Path,
    note: OrganizedNote,
    usage: Usage,
    analysis: Analysis,
) -> None:
    _check_draft_path(result_path)
    previous = _draft_text(markdown_path)
    payload = {
        "schema_version": RESEARCH_CHECKPOINT_VERSION,
        "note": note.to_dict(),
        "usage": _usage_payload(usage),
        "analysis": asdict(analysis),
        "markdown_sha256": content_sha256(note.markdown),
    }
    result = json.dumps(payload, ensure_ascii=False)
    if previous == note.markdown:
        atomic_write_text(result_path, result)
        return
    # Commit at the JSON replacement: it already holds the entire draft. Keep the
    # v2 Markdown mirror for old readers, but never replace it before committing.
    staged = _pending_mirror(markdown_path, previous, result)
    _check_draft_path(staged)
    atomic_write_text(staged, note.markdown)
    atomic_write_text(result_path, result)
    _publish_mirror(staged, markdown_path)


def load_organized_checkpoint(
    markdown_path: Path, result_path: Path
) -> tuple[OrganizedNote, Usage, Analysis] | None:
    try:
        previous = _draft_text(markdown_path)
        result_text = _draft_text(result_path)
        if result_text is None:
            return None
        payload = _load_versioned_payload(result_text, RESEARCH_CHECKPOINT_VERSION)
        if payload is None:
            return None
        _require_fields(payload, ("note", "usage", "analysis", "markdown_sha256"))
        note_data = _require_fields(payload["note"], _NOTE_FIELDS)
        markdown = note_data["markdown"]
        if not isinstance(markdown, str) or not markdown.strip():
            return None
        if payload["markdown_sha256"] != content_sha256(markdown):
            return None
        note = OrganizedNote(
            title=str(note_data["title"]),
            category=str(note_data["category"]),
            markdown=markdown,
            unresolved=_string_list(note_data["unresolved"]),
            sources=_sources_from_payload(note_data["sources"]),
        )
        usage = _usage_from_payload(payload["usage"])
        analysis = _analysis_from_checkpoint(payload["analysis"])
        if analysis is None:
            return None
        if previous != markdown:
            staged = _pending_mirror(markdown_path, previous, result_text)
            if _draft_text(staged) != markdown:
                return None
            try:
                _publish_mirror(staged, markdown_path)
            except OSError:
                # A read-only volume can still preview the verified snapshot.
                # Do not consume the witness when publication failed.
                pass
        return note, usage, analysis
    except (KeyError, TypeError, ValueError, OSError, OverflowError, RecursionError):
        return None


def save_research_checkpoint(
    path: Path,
    transcript: str,
    analysis: Analysis,
    evidence: list[Evidence],
    usage: Usage,
) -> None:
    payload = {
        "schema_version": RESEARCH_CHECKPOINT_VERSION,
        "transcript_sha256": content_sha256(transcript),
        "analysis": asdict(analysis),
        "evidence": [asdict(item) for item in evidence],
        "usage": _usage_payload(usage),
    }
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False))


def load_research_checkpoint(
    path: Path, transcript: str
) -> tuple[Analysis, list[Evidence], Usage] | None:
    checkpoint_text = _read_checkpoint_text(path)
    if checkpoint_text is None:
        return None
    try:
        payload = _load_versioned_payload(checkpoint_text, RESEARCH_CHECKPOINT_VERSION)
        if payload is None:
            return None
        _require_fields(payload, ("transcript_sha256", "analysis", "evidence", "usage"))
        if payload["transcript_sha256"] != content_sha256(transcript):
            return None
        analysis = _analysis_from_checkpoint(payload["analysis"])
        if analysis is None:
            return None
        evidence = [
            _evidence_from_payload(item)
            for item in _mapping_list(payload["evidence"])
            if _require_fields(item, _EVIDENCE_FIELDS)["query"]
        ]
        return analysis, evidence, _usage_from_payload(payload["usage"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


class JobCheckpointStore:
    def __init__(
        self, jobs_root: Path, work_dir: Path, *, expected_job_id: str | None = None
    ) -> None:
        self.jobs_root = jobs_root.resolve()
        self.work_dir = validate_work_dir(
            self.jobs_root,
            work_dir,
            expected_job_id=expected_job_id,
        )

        self.audio_path = self.work_dir / "audio.mp3"
        self.download_result_path = self.work_dir / "download.result.json"
        self.transcript_json_path = self.work_dir / "transcript.json"
        self.visual_path = self.work_dir / "visual.result.json"
        self.research_path = self.work_dir / "research.result.json"
        self.organized_path = self.work_dir / "organized.md"
        self.organized_result_path = self.work_dir / "organized.result.json"
        self.draft_path = self.work_dir / "organized.draft.md"
        self.analysis_response_path = self.work_dir / "analysis.response.txt"
        for path in self._checkpoint_paths():
            _reject_symlink(path)

    def _checkpoint_paths(self) -> tuple[Path, ...]:
        return (
            self.audio_path,
            self.download_result_path,
            self.transcript_json_path,
            self.visual_path,
            self.research_path,
            self.organized_path,
            self.organized_result_path,
            self.draft_path,
            self.analysis_response_path,
            *self.kept_video_candidates(),
        )

    def kept_video_candidates(self) -> tuple[Path, ...]:
        return tuple(self.work_dir / f"video.{ext}" for ext in KEPT_VIDEO_EXTS)

    def has_audio(self) -> bool:
        return valid_file(self.audio_path)

    @staticmethod
    def _file_sha256(path: Path) -> str:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    def save_download(
        self,
        source_url: str,
        metadata: VideoMetadata,
        *,
        audio: bool,
        video_path: Path | None = None,
    ) -> None:
        """Record what the download kept: the audio to recognize, the picture, or neither."""
        if audio and not self.has_audio():
            raise MessageValueError(msg("checkpoint.download_audio_missing"))
        video_name = ""
        if video_path is not None:
            if video_path.parent.resolve() != self.work_dir or not _KEPT_VIDEO_NAME.fullmatch(video_path.name):
                raise MessageValueError(msg("checkpoint.download_video_outside"))
            if not valid_file(video_path):
                raise MessageValueError(msg("checkpoint.download_video_missing"))
            video_name = video_path.name
        payload = {
            "schema_version": DOWNLOAD_CHECKPOINT_VERSION,
            "source_url": source_url,
            "metadata": asdict(metadata),
            "audio_sha256": self._file_sha256(self.audio_path) if audio else "",
            "video_file": video_name,
            "video_sha256": self._file_sha256(self.work_dir / video_name) if video_name else "",
        }
        atomic_write_text(self.download_result_path, json.dumps(payload, ensure_ascii=False))

    def load_download(self, source_url: str) -> DownloadCheckpoint | None:
        """The download checkpoint; files that changed since are left out of it."""
        try:
            checkpoint_text = _read_checkpoint_text(self.download_result_path)
            if checkpoint_text is None:
                return None
            payload = _load_versioned_payload(checkpoint_text, DOWNLOAD_CHECKPOINT_VERSION)
            if payload is None:
                return None
            _require_fields(
                payload, ("source_url", "metadata", "audio_sha256", "video_file", "video_sha256")
            )
            if payload["source_url"] != source_url:
                return None
            metadata = _require_fields(payload["metadata"], _VIDEO_METADATA_FIELDS)
            if not str(metadata["video_id"] or ""):
                return None
            audio_sha = str(payload["audio_sha256"] or "")
            has_audio = bool(audio_sha) and self.has_audio() and audio_sha == self._file_sha256(self.audio_path)
            video_path = None
            video_name = str(payload["video_file"] or "")
            if _KEPT_VIDEO_NAME.fullmatch(video_name):
                candidate = self.work_dir / video_name
                if valid_file(candidate) and payload["video_sha256"] == self._file_sha256(candidate):
                    video_path = candidate
            return DownloadCheckpoint(
                VideoMetadata(**{name: str(metadata[name] or "") for name in _VIDEO_METADATA_FIELDS}),
                has_audio,
                video_path,
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError, OSError, UnicodeError):
            return None

    def discard_kept_video(self) -> None:
        """Free the picture once video understanding has read it."""
        for path in self.kept_video_candidates():
            if path.is_symlink() or path.is_file():
                path.unlink(missing_ok=True)

    def load_transcription(self) -> TranscriptionResult | None:
        """The transcription checkpoint; anything invalid returns None and the stage reruns."""
        try:
            checkpoint_text = _read_checkpoint_text(self.transcript_json_path)
            if checkpoint_text is None:
                return None
            payload = _load_versioned_payload(checkpoint_text, CHECKPOINT_VERSION)
            if payload is None or not self._complete_transcript(payload):
                return None
            result = TranscriptionResult.from_dict(payload)
        except _CORRUPT_TRANSCRIPT_ERRORS:
            return None
        return result if result.text.strip() or result.segments else None

    @staticmethod
    def _complete_transcript(payload: object) -> bool:
        """Whether transcript.json has every field save_transcription writes."""
        try:
            segments = _require_fields(payload, _TRANSCRIPT_FIELDS)["segments"]
            for segment in segments if isinstance(segments, list) else []:
                words = _require_fields(segment, _TRANSCRIPT_SEGMENT_FIELDS)["words"]
                for word in words if isinstance(words, list) else []:
                    _require_fields(word, _TRANSCRIPT_WORD_FIELDS)
        except KeyError:
            return False
        return True

    def save_transcription(self, transcription: TranscriptionResult) -> None:
        payload = {"schema_version": CHECKPOINT_VERSION, **transcription.to_dict()}
        atomic_write_text(self.transcript_json_path, json.dumps(payload, ensure_ascii=False))

    def save_visual(self, transcript: str, reading: VisualReading) -> None:
        payload = {
            "schema_version": VISUAL_CHECKPOINT_VERSION,
            "transcript_sha256": content_sha256(transcript),
            **reading.to_dict(),
        }
        atomic_write_text(self.visual_path, json.dumps(payload, ensure_ascii=False))

    def load_visual(self, transcription: TranscriptionResult) -> VisualReading | None:
        """What video understanding saw, for this transcript only."""
        checkpoint_text = _read_checkpoint_text(self.visual_path)
        if checkpoint_text is None:
            return None
        try:
            payload = _load_versioned_payload(checkpoint_text, VISUAL_CHECKPOINT_VERSION)
            if payload is None:
                return None
            _require_fields(payload, ("transcript_sha256", *_VISUAL_READING_FIELDS))
            if payload["transcript_sha256"] != content_sha256(transcription.text):
                return None
            findings = [
                VisualFinding(
                    finding_id=str(item["finding_id"]),
                    begin_ms=int(item["begin_ms"]),
                    end_ms=int(item["end_ms"]),
                    kind=str(item["kind"]),
                    text=str(item["text"]),
                )
                for item in (
                    _require_fields(raw, _VISUAL_FINDING_FIELDS) for raw in _mapping_list(payload["findings"])
                )
            ]
            return VisualReading(
                findings=findings,
                overview=str(payload["overview"]),
                shots=int(payload["shots"]),
                looks=int(payload["looks"]),
                input_tokens=int(payload["input_tokens"]),
                output_tokens=int(payload["output_tokens"]),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None

    def load_material(self) -> TranscriptionResult | None:
        """What the organizer reads: the transcript, with what video understanding saw."""
        transcription = self.load_transcription()
        if transcription is None:
            return None
        reading = self.load_visual(transcription)
        return reading.merged_into(transcription) if reading is not None else transcription

    def load_research(
        self, transcript: str
    ) -> tuple[Analysis, list[Evidence], Usage] | None:
        return load_research_checkpoint(self.research_path, transcript)

    def save_research(
        self,
        transcript: str,
        analysis: Analysis,
        evidence: list[Evidence],
        usage: Usage,
    ) -> None:
        save_research_checkpoint(self.research_path, transcript, analysis, evidence, usage)

    def load_draft(self) -> str | None:
        return _read_checkpoint_text(self.draft_path)

    def save_draft(self, markdown: str) -> None:
        atomic_write_text(self.draft_path, markdown)

    def load_organized(self) -> tuple[OrganizedNote, Usage, Analysis] | None:
        return load_organized_checkpoint(self.organized_path, self.organized_result_path)

    def save_organized(
        self, note: OrganizedNote, usage: Usage, analysis: Analysis
    ) -> None:
        save_organized_checkpoint(
            self.organized_path,
            self.organized_result_path,
            note,
            usage,
            analysis,
        )

    def save_analysis_response(self, response: str) -> None:
        atomic_write_text(self.analysis_response_path, response)
