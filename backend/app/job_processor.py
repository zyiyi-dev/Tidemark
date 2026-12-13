from __future__ import annotations

import asyncio
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.async_utils import await_cancellation_safe, to_thread_cancellation_safe
from app.categories import CategoryError, CategoryRegistry, validate_category_path
from app.checkpoints import DownloadCheckpoint, JobCheckpointStore
from app.config import processing, settings
from app.dashscope_client import client_from_credentials
from app.database import Database
from app.downloader import DownloadRequest
from app.local_asr import transcribe_locally
from app.messages import Message, MessageRuntimeError, message_of, msg
from app.models import (
    ACTIVE_STATUSES,
    RESEARCH_UI_KEYS,
    Analysis,
    Evidence,
    OrganizedNote,
    TranscriptionResult,
    Usage,
    VideoMetadata,
    VisualReading,
    extract_asr_hotwords,
)
from app.note_format import NoteFormatter
from app.organizer import AnalysisParseError, QualityGateError
from app.organizer_category_policy import registered_category_path
from app.research_control import ResearchControl
from app.security import video_platform_of
from app.vault import VaultWriteError, VaultWriter, content_sha256
from app.video_understanding import VideoUnderstanding
from app.workspace import load_author_categories


UpdateCallback = Callable[..., Awaitable[dict[str, Any]]]
FailCallback = Callable[[str, Message], Awaitable[None]]
CleanupCallback = Callable[[Path], None]


async def cleanup_to_completion(
    cleanup: CleanupCallback,
    work_dir: Path,
    *,
    on_cancelled: Callable[[Message | None], Awaitable[Any]],
) -> Message | None:
    """Run `cleanup` in a thread and return None or the message for its error.

    Cancellation still waits for the thread, records its outcome through
    `on_cancelled`, and only then propagates, so a claimed cleanup is never
    left unrecorded.
    """
    task = asyncio.create_task(asyncio.to_thread(cleanup, work_dir))
    try:
        await await_cancellation_safe(task)
    except asyncio.CancelledError:
        try:
            task.result()
        except Exception as exc:
            await on_cancelled(message_of(exc))
        else:
            await on_cancelled(None)
        raise
    except Exception as exc:
        return message_of(exc)
    return None


def token_totals(usage: Usage, details: dict[str, Any]) -> dict[str, int]:
    """The job's token columns: the organizer's totals plus what video understanding spent.

    Callers replace the columns with these; they do not add.
    """
    return {
        "input_tokens": max(int(usage.input_tokens or 0), 0) + int(details.get("visual_input_tokens") or 0),
        "output_tokens": max(int(usage.output_tokens or 0), 0) + int(details.get("visual_output_tokens") or 0),
    }


def stamp_recorded_note(
    note: OrganizedNote, metadata: VideoMetadata, completed_at: str, language: str
) -> str:
    return NoteFormatter.stamp_note_metadata(
        note.markdown,
        original_video_url=metadata.canonical_url or metadata.source_url,
        completed_at=completed_at,
        original_title=metadata.title,
        allowed_external_urls=note.source_urls,
        language=language,
    ).rstrip() + "\n"


def job_note_language(job: dict[str, Any]) -> str:
    """The language the job was submitted with; every job record carries one."""
    return str(job["details"]["note_language"])


class JobProcessor:
    """Runs one queued job into a draft: the source, its words, optionally its
    picture, then organizing."""

    def __init__(
        self,
        *,
        database: Database,
        jobs_root: Path,
        downloader: Any,
        writer: VaultWriter,
        category_registry: CategoryRegistry,
        credential_store: Any,
        client_factory: Callable[..., Any],
        organizer_factory: Callable[..., Any],
        update: UpdateCallback,
        fail: FailCallback,
        cleanup: CleanupCallback,
        stage_limiter: Any,
        research_control: ResearchControl | None = None,
    ) -> None:
        self.db = database
        self.jobs_root = jobs_root
        self.downloader = downloader
        self.writer = writer
        self.category_registry = category_registry
        self.credential_store = credential_store
        self.client_factory = client_factory
        self.organizer_factory = organizer_factory
        self.update = update
        self.fail = fail
        self.cleanup = cleanup
        self.research_control = research_control
        self.stage_limiter = stage_limiter
        # Stages run one after another, so a job holds at most one stage slot.
        self._held_stage: str | None = None
        # details_json being built for this job; stage_timings aliases _timings.
        self._details: dict[str, Any] = {}
        self._timings: dict[str, Any] = {}
        self._search_high_water = 0

    async def _enter_stage(self, stage: str, job_id: str, *, waiting_stage: Message) -> None:
        async def notify() -> None:
            await self.update(job_id, stage=waiting_stage)

        await self.stage_limiter.acquire(stage, notify=notify)
        self._held_stage = stage

    def _leave_stage(self) -> None:
        if self._held_stage is not None:
            self.stage_limiter.release(self._held_stage)
            self._held_stage = None

    def _load_job_state(self, job: dict[str, Any]) -> None:
        self._details = dict(job.get("details") or {})
        self._timings = dict(self._details.get("stage_timings") or {})
        self._details["stage_timings"] = self._timings
        self._search_high_water = int(job.get("search_count") or 0)

    def _details_json(self, *, draft_ready: bool = False, **changes: Any) -> dict[str, Any]:
        self._details.update(changes)
        if self.research_control is not None:
            return self.research_control.snapshot(self._details, draft_ready=draft_ready)
        return dict(self._details)

    async def _write_stage_elapsed(self, job_id: str, key: str, started: float) -> None:
        """Replace this stage with the attempt that just ran. A skipped stage is left as it was."""
        self._timings[key] = round(time.monotonic() - started, 3)
        try:
            await self.update(job_id, details_json=self._details_json())
        except Exception:
            return

    async def _cancel_duplicate(self, job_id: str, work_dir: Path) -> None:
        def finish_claim(error: Message | None) -> dict[str, Any] | None:
            self._details["temp_cleaned"] = error is None
            return self.db.finish_job_cleanup_claim(
                job_id,
                "cancelled",
                cleanup_pending=int(error is not None),
                cleanup_error=error,
                stage=msg("stage.duplicate_skipped"),
                details=self._details_json(),
            )

        async def finish_claim_after_cancel(error: Message | None) -> None:
            finish_claim(error)

        error = await cleanup_to_completion(
            self.cleanup, work_dir, on_cancelled=finish_claim_after_cancel
        )
        if finish_claim(error) is not None:
            await self.update(job_id, details_json=self._details_json())

    async def _register_or_cancel_duplicate(
        self,
        job_id: str,
        work_dir: Path,
        metadata: VideoMetadata,
    ) -> bool:
        _, duplicate = self.db.register_video_metadata(job_id, metadata)
        changes = {"duplicate_of": duplicate["id"]} if duplicate else {}
        await self.update(job_id, details_json=self._details_json(**changes))
        if duplicate:
            await self._cancel_duplicate(job_id, work_dir)
            return True
        return False

    def _category_detail_fields(
        self, analysis: Analysis, *, note: Any = None
    ) -> dict[str, Any]:
        category_decision = analysis.category_decision
        return {
            "category_candidate": (
                self._confirmable_candidate(category_decision.candidate_path)
                if category_decision
                else analysis.category
            ),
            "category": note.category if note is not None else analysis.category,
            "category_confidence": (
                category_decision.confidence if category_decision else ""
            ),
            "new_category_reason": (
                category_decision.reason
                if category_decision and category_decision.create_new
                else ""
            ),
        }

    async def _ensure_source(
        self,
        job_id: str,
        work_dir: Path,
        checkpoints: JobCheckpointStore,
        source_url: str,
        metadata: VideoMetadata,
        downloaded: DownloadCheckpoint | None,
        request: DownloadRequest,
    ) -> tuple[VideoMetadata, TranscriptionResult | None, Path | None] | None:
        """What later stages need from the source: its metadata, creator subtitles
        when they replace recognition, and the kept picture."""
        subtitles = None
        if downloaded is not None and downloaded.covers(transcript=request.transcript, video=request.video):
            if metadata.video_id and metadata.video_id != downloaded.metadata.video_id:
                raise MessageRuntimeError(msg("checkpoint.download_video_id_conflict"))
            metadata, video_path = downloaded.metadata, downloaded.video_path
        else:
            self._details.pop("asr_task_id", None)
            platform = video_platform_of(source_url)
            if platform is None:
                raise RuntimeError("a queued job's link names no supported platform")
            await self.update(
                job_id,
                status="downloading",
                stage=msg("stage.fetching_video", platform=msg(f"platform.{platform.value}")),
                progress=8,
                details_json=self._details_json(),
            )
            started = time.monotonic()
            try:
                result = await self.downloader.download(source_url, work_dir, request)
                if result.audio_path is not None and result.audio_path.resolve() != checkpoints.audio_path.resolve():
                    raise MessageRuntimeError(msg("download.unexpected_audio_path"))
                metadata, subtitles, video_path = result.metadata, result.subtitles, result.video_path
                changes: dict[str, Any] = {"spoken_language": result.language}
                if subtitles is not None:
                    # Saved before the download record, so a restart never
                    # finds a download that promises words it does not hold.
                    await to_thread_cancellation_safe(checkpoints.save_transcription, subtitles)
                    changes["transcript_source"] = "subtitles"
                await to_thread_cancellation_safe(
                    checkpoints.save_download,
                    source_url,
                    metadata,
                    audio=result.audio_path is not None,
                    video_path=video_path,
                )
                self._details_json(**changes)
            finally:
                await self._write_stage_elapsed(job_id, "download", started)
        if await self._register_or_cancel_duplicate(job_id, work_dir, metadata):
            return None
        return metadata, subtitles, video_path

    async def _transcribe(
        self,
        job_id: str,
        checkpoints: JobCheckpointStore,
        metadata: VideoMetadata,
    ) -> tuple[TranscriptionResult, Any]:
        """Recognize the audio with the engine chosen in Settings when this stage starts."""
        engine = processing.asr_engine
        language = str(self._details.get("spoken_language") or "")
        if engine == "cloud":
            await self._enter_stage("asr", job_id, waiting_stage=msg("stage.waiting_transcription"))
            return await self._transcribe_in_cloud(job_id, checkpoints, language)
        await self._enter_stage("local_asr", job_id, waiting_stage=msg("stage.waiting_local_transcription"))
        label = msg(f"engine.{engine}")
        self._details.pop("asr_task_id", None)
        await self.update(
            job_id,
            status="transcribing",
            stage=msg("stage.transcribing_local", engine=label),
            progress=32,
            details_json=self._details_json(transcript_source=engine),
        )
        started = time.monotonic()

        async def local_progress(percent: int) -> None:
            await self.update(job_id, stage=msg("stage.transcribing_local_progress", engine=label, percent=percent))

        try:
            transcription = await transcribe_locally(
                engine,
                checkpoints.audio_path,
                language=language,
                hotwords=extract_asr_hotwords(metadata.author, metadata.title, metadata.description),
                progress=local_progress,
            )
            checkpoints.save_transcription(transcription)
            return transcription, None
        finally:
            await self._write_stage_elapsed(job_id, "transcribe", started)

    async def _transcribe_in_cloud(
        self,
        job_id: str,
        checkpoints: JobCheckpointStore,
        language: str,
    ) -> tuple[TranscriptionResult, Any]:
        client = self._client()
        await self.update(
            job_id,
            status="transcribing",
            stage=msg("stage.uploading_audio"),
            progress=32,
            details_json=self._details_json(transcript_source="cloud"),
        )
        started = time.monotonic()

        async def asr_progress(elapsed: int, _status: str, task_id: str) -> None:
            minutes, seconds = divmod(elapsed, 60)
            if task_id:
                self._details["asr_task_id"] = task_id
            else:
                self._details.pop("asr_task_id", None)
            await self.update(
                job_id,
                stage=msg("stage.transcribing_cloud", waited=f"{minutes}:{seconds:02d}"),
                details_json=self._details_json(asr_wait_seconds=elapsed),
            )

        try:
            transcription, asr_usage = await client.transcribe(
                checkpoints.audio_path,
                progress=asr_progress,
                existing_task_id=str(self._details.get("asr_task_id") or "") or None,
                language=language,
            )
            checkpoints.save_transcription(transcription)
            self._details.pop("asr_task_id", None)
            self._timings["transcribe"] = round(time.monotonic() - started, 3)
            await self.update(
                job_id,
                asr_seconds=asr_usage.asr_seconds,
                details_json=self._details_json(
                    asr_wait_seconds=int(self._timings["transcribe"])
                ),
            )
            return transcription, client
        finally:
            await self._write_stage_elapsed(job_id, "transcribe", started)

    async def _understand_video(
        self,
        job_id: str,
        checkpoints: JobCheckpointStore,
        metadata: VideoMetadata,
        transcription: TranscriptionResult,
        video_path: Path | None,
        client: Any | None,
    ) -> tuple[VisualReading, Any]:
        """Read the picture where it carries content. A failure here costs the
        note its picture, not the job."""
        started = time.monotonic()
        error: Message | None = None
        if video_path is None:
            reading, error = VisualReading(), msg("vision.no_picture")
        else:
            if client is None:
                client = self._client()
            await self._enter_stage("vision", job_id, waiting_stage=msg("stage.waiting_vision"))
            await self.update(job_id, status="analyzing", stage=msg("stage.vision_index"), progress=46)
            started = time.monotonic()

            async def progress(stage: Message) -> None:
                value = {"stage.vision_index": 46, "stage.vision_glance": 48}.get(stage.code, 51)
                await self.update(job_id, stage=stage, progress=value)

            try:
                reading = await VideoUnderstanding(client).read(video_path, metadata, transcription, progress)
            except Exception as exc:
                reading, error = VisualReading(), message_of(exc)
        try:
            await to_thread_cancellation_safe(checkpoints.save_visual, transcription.text, reading)
            await to_thread_cancellation_safe(checkpoints.discard_kept_video)
            self._record_visual(reading, error)
        finally:
            await self._write_stage_elapsed(job_id, "vision", started)
        return reading, client

    def _record_visual(self, reading: VisualReading, error: Message | None) -> None:
        self._details_json(
            visual_findings=len(reading.findings),
            visual_looks=reading.looks,
            visual_error=error.to_dict() if error is not None else None,
            visual_input_tokens=reading.input_tokens,
            visual_output_tokens=reading.output_tokens,
        )

    async def _organize_note(
        self,
        job_id: str,
        checkpoints: JobCheckpointStore,
        metadata: VideoMetadata,
        transcription: TranscriptionResult,
        client: Any | None,
    ) -> tuple[OrganizedNote, Usage, Analysis, str]:
        timings = self._timings
        await self.update(
            job_id,
            status="analyzing",
            stage=msg("stage.analyzing"),
            progress=54,
            details_json=self._details_json(
                transcript_chars=len(transcription.text),
                transcript_segments=len(transcription.segments),
            ),
        )

        phase_state: dict[str, Any] = {
            "name": "",
            "started": time.monotonic(),
        }

        async def progress(stage: Message, value: int, extra: dict[str, Any]) -> None:
            now = time.monotonic()
            previous = phase_state["name"]
            if previous:
                timings[previous] = round(
                    float(timings.get(previous) or 0)
                    + now
                    - phase_state["started"],
                    3,
                )
            searching = stage.code.startswith("stage.verifying")
            analyzing = stage.code.startswith("stage.analyzing")
            phase_state["name"] = "search" if searching else "analysis" if analyzing else "render"
            phase_state["started"] = now
            research_state = extra.get("research_state")
            if searching or isinstance(research_state, dict):
                status = "verifying"
            elif analyzing:
                status = "analyzing"
            else:
                status = "organizing"
            fields: dict[str, Any] = {
                "status": status,
                "stage": stage,
                "progress": value,
            }
            if "search_count" in extra:
                fields["search_count"] = extra["search_count"]
            if "input_tokens" in extra or "output_tokens" in extra:
                fields.update(
                    token_totals(
                        Usage(
                            input_tokens=int(extra.get("input_tokens") or 0),
                            output_tokens=int(extra.get("output_tokens") or 0),
                        ),
                        self._details,
                    )
                )
            if isinstance(research_state, dict):
                fields["details_json"] = self._details_json(
                    research_state=self._research_summary(research_state)
                )
            if "search_count" in fields:
                self._search_high_water = max(
                    self._search_high_water,
                    int(fields["search_count"] or 0),
                )
                fields["search_count"] = self._search_high_water
            await self.update(job_id, **fields)

        if client is None:
            client = self._client()
        organizer_options: dict[str, Any] = {
            "category_registry": self.category_registry,
            "note_language": self._details["note_language"],
        }
        if self.research_control is not None:
            organizer_options["research_control"] = self.research_control
        organizer = self.organizer_factory(client, **organizer_options)
        started = time.monotonic()
        restored_research = checkpoints.load_research(transcription.text)
        if restored_research:
            research_analysis, research_evidence, research_usage = restored_research
            self._search_high_water = max(
                self._search_high_water,
                research_usage.search_rounds,
            )
        else:
            research_analysis, research_evidence, research_usage = None, [], None
        restored_draft = checkpoints.load_draft()

        async def save_research(
            saved_analysis: Analysis,
            saved_evidence: list[Evidence],
            saved_usage: Usage,
        ) -> None:
            checkpoints.save_research(
                transcription.text,
                saved_analysis,
                saved_evidence,
                saved_usage,
            )
            self._details_json(
                research_checkpoint=True,
                **self._category_detail_fields(saved_analysis),
                review_status=saved_usage.review_status,
                review_reasons=saved_usage.review_reasons,
                research_state=self._research_summary(saved_usage.research_state),
                research_findings=self._research_findings(saved_evidence),
            )
            self._search_high_water = max(
                self._search_high_water,
                saved_usage.search_rounds,
            )
            await self.update(
                job_id,
                search_count=self._search_high_water,
                details_json=self._details_json(),
                **token_totals(saved_usage, self._details),
            )

        async def save_draft(markdown: str) -> None:
            checkpoints.save_draft(markdown)

        preferred_category = self._preferred_category(metadata.author)
        try:
            note, usage, analysis, _evidence = await organizer.organize(
                metadata,
                transcription,
                progress,
                initial_search_attempts=self._search_high_water,
                initial_analysis=research_analysis,
                initial_evidence=research_evidence,
                initial_usage=research_usage,
                checkpoint=save_research,
                initial_markdown=restored_draft,
                draft_checkpoint=save_draft,
                preferred_category=preferred_category,
            )
        finally:
            if phase_state["name"]:
                timings[phase_state["name"]] = round(
                    float(timings.get(phase_state["name"]) or 0)
                    + time.monotonic()
                    - phase_state["started"],
                    3,
                )
            timings["organize"] = round(time.monotonic() - started, 3)
            await self.update(job_id, details_json=self._details_json())
        checkpoints.save_organized(note, usage, analysis)
        return note, usage, analysis, preferred_category

    async def process(self, job_id: str) -> None:
        peek = self.db.get_job(job_id)
        if str(peek.get("status") or "") != "queued":
            return
        work_dir = Path(peek["temp_dir"])
        self._load_job_state(peek)
        process_started = time.monotonic()
        checkpoints: JobCheckpointStore | None = None
        try:
            checkpoints = JobCheckpointStore(
                self.jobs_root,
                work_dir,
                expected_job_id=job_id,
            )
            restored = checkpoints.load_organized()
            transcription = (
                checkpoints.load_transcription() if restored is None else None
            )
            visual = None
            if transcription is not None and self._details.get("video_understanding"):
                visual = checkpoints.load_visual(transcription)
            request = DownloadRequest(
                transcript=transcription is None,
                video=bool(self._details.get("video_understanding")) and visual is None,
            )
            downloaded = None
            if restored is None and (request.transcript or request.video):
                downloaded = await to_thread_cancellation_safe(
                    checkpoints.load_download, peek["source_url"]
                )
                if downloaded is None or not downloaded.covers(
                    transcript=request.transcript, video=request.video
                ):
                    # Claim the job only once it can actually start downloading.
                    await self._enter_stage("download", job_id, waiting_stage=msg("stage.waiting_download"))
            job = self.db.claim_queued_job(job_id)
            if job is None:
                return
            self._load_job_state(job)
            metadata = self._metadata_from_job(job)
            # Restored downstream work checks for a duplicate video before any paid stage.
            if (
                (restored is not None or transcription is not None)
                and metadata.video_id
                and await self._register_or_cancel_duplicate(job_id, work_dir, metadata)
            ):
                return
            if restored is None:
                produced = await self._run_stages(
                    job_id, work_dir, checkpoints, job["source_url"], metadata,
                    transcription, visual, downloaded, request,
                )
                if produced is None:
                    return
                metadata, note, usage, analysis, preferred_category = produced
                author_preference_provided = bool(preferred_category)
            else:
                note, usage, analysis = restored
                author_preference_provided = bool(
                    self._details.get("author_preference_provided")
                )
            await self._park_organized_draft(
                job_id,
                job,
                checkpoints,
                metadata,
                note,
                usage,
                analysis,
                author_preference_provided=author_preference_provided,
                process_started=process_started,
            )
        except Exception as exc:
            await self._record_failure(job_id, exc, checkpoints)
        finally:
            self._leave_stage()

    async def _run_stages(
        self,
        job_id: str,
        work_dir: Path,
        checkpoints: JobCheckpointStore,
        source_url: str,
        metadata: VideoMetadata,
        transcription: TranscriptionResult | None,
        visual: VisualReading | None,
        downloaded: DownloadCheckpoint | None,
        request: DownloadRequest,
    ) -> tuple[VideoMetadata, OrganizedNote, Usage, Analysis, str] | None:
        """Source, words, picture and organizing, each from its latest checkpoint.

        Each stage slot is released as soon as its stage finishes.
        """
        client: Any | None = None
        video_path: Path | None = None
        if request.transcript or request.video:
            source = await self._ensure_source(
                job_id, work_dir, checkpoints, source_url, metadata, downloaded, request
            )
            self._leave_stage()
            if source is None:
                return None
            metadata, subtitles, video_path = source
            if subtitles is not None:
                transcription = subtitles
        if transcription is None:
            transcription, client = await self._transcribe(job_id, checkpoints, metadata)
            self._leave_stage()
        if request.video:
            visual, client = await self._understand_video(
                job_id, checkpoints, metadata, transcription, video_path, client
            )
            self._leave_stage()
        material = visual.merged_into(transcription) if visual is not None else transcription
        await self._enter_stage("organize", job_id, waiting_stage=msg("stage.waiting_organize"))
        note, usage, analysis, preferred_category = await self._organize_note(
            job_id, checkpoints, metadata, material, client
        )
        self._leave_stage()
        return metadata, note, usage, analysis, preferred_category

    async def _park_organized_draft(
        self,
        job_id: str,
        job: dict[str, Any],
        checkpoints: JobCheckpointStore,
        metadata: VideoMetadata,
        note: OrganizedNote,
        usage: Usage,
        analysis: Analysis,
        *,
        author_preference_provided: bool,
        process_started: float,
    ) -> None:
        transcription = checkpoints.load_material()
        transcript_chars = (
            len(transcription.text)
            if transcription is not None
            else int(self._details.get("transcript_chars") or 0)
        )
        category_decision = analysis.category_decision
        self._details_json(
            transcript_chars=transcript_chars,
            content_type=analysis.content_type,
            **self._category_detail_fields(analysis, note=note),
            category_reason=category_decision.reason if category_decision else "",
            category_reviewed_by=(
                category_decision.reviewed_by if category_decision else ""
            ),
            category_created=bool(category_decision and category_decision.create_new),
            verification_queries=len(analysis.verification_queries),
            sources=len(note.sources),
            unresolved=note.unresolved,
            search_attempts=max(self._search_high_water, usage.search_rounds),
            repair_used=usage.repair_used,
            repair_reasons=usage.repair_reasons,
            review_used=usage.review_used,
            review_model=usage.review_model,
            review_status=usage.review_status,
            review_reasons=usage.review_reasons,
            research_state=self._research_summary(usage.research_state),
            vault_metadata_matches=usage.vault_metadata_matches,
            vault_excerpt_matches=usage.vault_excerpt_matches,
            vault_excerpt_chars=usage.vault_excerpt_chars,
            author_preference_provided=author_preference_provided,
            temp_cleaned=False,
        )
        recorded_at = str(
            job.get("completed_at") or datetime.now().astimezone().isoformat()
        )
        note.markdown = stamp_recorded_note(note, metadata, recorded_at, self._details["note_language"])
        repaired_title = NoteFormatter.usable_note_title(
            NoteFormatter.extract_title(note.markdown)
        )
        if repaired_title:
            note.title = repaired_title
        checkpoints.save_organized(note, usage, analysis)
        digest = content_sha256(note.markdown)
        try:
            target_value = str(self.writer.target_for(note))
            park_error: Message | None = None
        except (VaultWriteError, CategoryError) as exc:
            target_value = ""
            park_error = exc.message
        self._timings["total"] = round(time.monotonic() - process_started, 3)
        await self.update(
            job_id,
            status="awaiting_confirmation",
            stage=msg("stage.awaiting_confirmation"),
            progress=96,
            search_count=max(self._search_high_water, usage.search_rounds),
            **token_totals(usage, self._details),
            target_path=target_value,
            content_sha256=digest,
            completed_at=recorded_at,
            error=park_error,
            details_json=self._details_json(draft_title=note.title, draft_ready=True),
        )

    async def _record_failure(
        self,
        job_id: str,
        exc: Exception,
        checkpoints: JobCheckpointStore | None,
    ) -> None:
        from app.organizer_research import ResearchPaused

        if isinstance(exc, QualityGateError):
            updated = self.db.update_job_if_status(
                job_id,
                tuple(sorted(ACTIVE_STATUSES)),
                status="needs_action",
                stage=msg("stage.quality_blocked"),
                error=exc.message,
            )
            if updated is not None:
                await self.update(job_id)
        elif isinstance(exc, AnalysisParseError):
            if checkpoints is not None:
                checkpoints.save_analysis_response(exc.raw_response)
            await self.fail(job_id, message_of(exc))
        elif isinstance(exc, ResearchPaused):
            await self.update(
                job_id,
                status="needs_action",
                stage=msg("stage.research_paused"),
                error=exc.message,
                details_json=self._details_json(
                    research_state=self._research_summary(exc.state)
                ),
            )
        else:
            await self.fail(job_id, message_of(exc))

    def _confirmable_candidate(self, candidate: str) -> str:
        """Offer only a suggestion confirming could accept: an existing category,
        or a new path within the creation rules; otherwise offer none."""
        try:
            validate_category_path(candidate)
        except CategoryError:
            active = self.category_registry.list_active() if candidate else []
            if not registered_category_path(candidate, active):
                return ""
        return candidate

    @staticmethod
    def _research_summary(state: dict[str, Any]) -> dict[str, Any]:
        return {key: state[key] for key in RESEARCH_UI_KEYS if key in state}

    @staticmethod
    def _research_findings(evidence: list[Evidence]) -> list[dict[str, Any]]:
        return [
            {
                "query": item.query, "status": item.status, "summary": item.summary,
                "sources": [{"title": source.title, "url": source.url} for source in item.sources],
            }
            for item in evidence
        ]

    def _client(self) -> Any:
        # A stage that needs Bailian without a key fails in the client's auth_headers.
        return client_from_credentials(self.credential_store, self.client_factory)

    @staticmethod
    def _preferred_category(author: str) -> str:
        name = unicodedata.normalize("NFKC", str(author or "")).strip()
        if not name:
            return ""
        mapping = load_author_categories(settings.category_manifest_path)
        return str(mapping.get(name) or "").strip().strip("/")

    @staticmethod
    def _metadata_from_job(job: dict[str, Any]) -> VideoMetadata:
        return VideoMetadata(
            source_url=job["source_url"],
            canonical_url=job.get("canonical_url") or job["source_url"],
            title=job.get("title") or "",
            description=job.get("description") or "",
            author=job.get("author") or "",
            published_at=job.get("published_at") or "",
            video_id=job.get("video_id") or "",
        )
