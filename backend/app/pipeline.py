from __future__ import annotations

import asyncio
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from app.async_utils import (
    acquire_with_busy_notice,
    await_cancellation_safe,
    to_thread_cancellation_safe,
)
from app.categories import CategoryError, CategoryRegistry
from app.checkpoints import (
    CheckpointPathError,
    JobCheckpointStore,
    validate_work_dir,
)
from app.config import note_output, processing, settings
from app.dashscope_client import DashScopeClient
from app.database import Database, db
from app.downloader import VideoDownloader
from app.job_cleanup import JobCleanup, raise_if_cleanup_busy, work_dir_for_job
from app.job_processor import (
    JobProcessor,
    job_note_language,
    stamp_recorded_note,
)
from app.messages import Message, MessageRuntimeError, MessageValueError, message_of, msg
from app.models import (
    ACTIVE_STATUSES,
    Analysis,
    CategoryDecision,
    CategorySpec,
    OrganizedNote,
    Usage,
)
from app.note_format import NoteFormatter
from app.note_markdown import split_frontmatter_block
from app.organizer import TranscriptOrganizer
from app.organizer_research import ResearchControl
from app.research_refresh import ResearchRefresh, research_provider
from app.runtime_credentials import runtime_credentials
from app.service_instance_lock import ServiceInstanceLock
from app.vault import (
    FileCollisionError,
    NoteWriteClaim,
    VaultWriteError,
    VaultWriter,
    content_sha256,
    note_disambiguators,
)
from app.vault_index import VaultIndex
from app.workspace import WorkspaceCategory, append_confirmed_categories, save_author_category

# Verifying has its own stop that keeps the evidence and goes on to a draft.
STOPPABLE_STATUSES = frozenset({"downloading", "transcribing", "analyzing", "organizing"})
STOPPED_MESSAGE = msg("job.stopped")


def confirm_user_category(
    registry: CategoryRegistry,
    manifest_path: Path,
    path: str,
    *,
    reason: str,
    description: str = "",
    parent_description: str = "",
) -> CategorySpec:
    """Create a user-confirmed category and record it, with its parent, in the manifest."""
    parent = path.rpartition("/")[0]
    created = registry.create_from_decision(
        CategoryDecision(
            path=path,
            parent_path=parent,
            parent_description=parent_description or f"用户确认的顶层目录：{parent}",
            description=description or f"用户确认的新分类：{path}",
            confidence="high",
            reason=reason,
            reviewed_by="user",
            create_new=True,
        )
    )
    confirmed = [created]
    if created.parent_path:
        confirmed.insert(0, registry.require_active(created.parent_path))
    append_confirmed_categories(
        manifest_path,
        [WorkspaceCategory(spec.path, spec.parent_path, spec.description) for spec in confirmed],
    )
    return created


class StageLimiter:
    """Per-stage asyncio semaphores plus a process-wide in-flight cap."""

    def __init__(
        self,
        *,
        download: int | None = None,
        asr: int | None = None,
        local_asr: int | None = None,
        vision: int | None = None,
        organize: int | None = None,
        inflight: int | None = None,
    ) -> None:
        self.download = asyncio.Semaphore(
            settings.download_concurrency if download is None else download
        )
        self.asr = asyncio.Semaphore(
            settings.asr_concurrency if asr is None else asr
        )
        # Recognition on this Mac keeps its CPU or Neural Engine busy.
        self.local_asr = asyncio.Semaphore(
            settings.local_asr_concurrency if local_asr is None else local_asr
        )
        self.vision = asyncio.Semaphore(
            settings.vision_concurrency if vision is None else vision
        )
        self.organize = asyncio.Semaphore(
            settings.organize_concurrency if organize is None else organize
        )
        self.inflight = asyncio.Semaphore(
            settings.max_inflight_jobs if inflight is None else inflight
        )

    def _semaphore(self, stage: str) -> asyncio.Semaphore:
        try:
            return getattr(self, stage)
        except AttributeError as exc:
            raise ValueError(f"unknown pipeline stage: {stage}") from exc

    async def acquire(self, stage: str, notify: Any | None = None) -> None:
        await acquire_with_busy_notice(self._semaphore(stage), notify)

    def release(self, stage: str) -> None:
        self._semaphore(stage).release()


class EventBroker:
    def __init__(self) -> None:
        self.subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.revision = 0

    async def publish(self, event: dict[str, Any]) -> None:
        self.revision += 1
        payload = {**event, "revision": self.revision}
        for queue in tuple(self.subscribers):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait({"type": "reset", "revision": self.revision})

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self.subscribers.discard(queue)


class JobManager:
    def __init__(
        self,
        database: Database | None = None,
        jobs_root: Path | None = None,
        vault_path: Path | None = None,
    ) -> None:
        self.db = database or db
        self.jobs_root = (jobs_root or settings.jobs_dir).resolve()
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.broker = EventBroker()
        self.workers: list[asyncio.Task[None]] = []
        self._inflight: set[str] = set()
        # Each worker runs its job in a task of its own, so a stop cancels the job, not the worker.
        self._running: dict[str, asyncio.Task[None]] = {}
        self._stopping: set[str] = set()
        self._lifecycle_lock = asyncio.Lock()
        self._retention_task: asyncio.Task[None] | None = None
        self._instance_lock = ServiceInstanceLock(self.db.path.resolve().parent)
        self.downloader = VideoDownloader()
        self.category_registry = CategoryRegistry(self.db, vault_path=vault_path)
        self.writer = VaultWriter(
            vault_path=self.category_registry.vault_path,
            category_registry=self.category_registry,
        )
        self.stages = StageLimiter()
        self.cleanup = JobCleanup(self.db, self.broker, self.jobs_root, self._lifecycle_lock)
        self.research = ResearchRefresh(
            self.db,
            self.jobs_root,
            self.stages,
            self._inflight,
            update=self._update,
            load_draft=self._load_draft_note,
        )

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self.workers:
                return
            self._instance_lock.acquire()
            try:
                self.jobs_root.mkdir(parents=True, exist_ok=True)
                self.db.initialize(recover_interrupted_jobs=True)
                self.category_registry.initialize()
                await self.cleanup.cleanup_succeeded_residuals()
                await self.cleanup.cleanup_stale_duplicate_residuals()
                await self.cleanup.purge_expired_succeeded_jobs()
                for job_id in self.db.queued_job_ids():
                    job = self.db.get_job(job_id)
                    try:
                        validate_work_dir(
                            self.jobs_root,
                            Path(job["temp_dir"]),
                            expected_job_id=job_id,
                        )
                    except CheckpointPathError as exc:
                        self.db.fail_active_job(job_id, message_of(exc))
                    else:
                        await self.queue.put(job_id)
                self.workers = [
                    asyncio.create_task(self._worker(index), name=f"worker-{index}")
                    for index in range(settings.max_inflight_jobs)
                ]
                self._retention_task = asyncio.create_task(
                    self.cleanup.retention_loop(), name="history-retention"
                )
            except BaseException:
                if self._retention_task is not None:
                    self._retention_task.cancel()
                    self._retention_task = None
                self._instance_lock.release()
                raise

    async def stop(self) -> None:
        await await_cancellation_safe(self._stop_impl())

    async def _stop_impl(self) -> None:
        async with self._lifecycle_lock:
            try:
                tasks = list(self.workers)
                tasks.extend(self.research.tasks.values())
                if self._retention_task is not None:
                    tasks.append(self._retention_task)
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                self.workers.clear()
                self._retention_task = None
                self._inflight.clear()
                self.research.controls.clear()
                self.research.tasks.clear()
                self._instance_lock.release()

    async def create_jobs(
        self, urls: list[str]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        if len(set(urls)) != len(urls):
            raise MessageValueError(msg("submission.duplicate_links"))
        skipped: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        jobs = []
        # A job keeps the choices it was submitted under, through every retry.
        details = {
            "video_understanding": processing.video_understanding_enabled,
            "note_language": note_output.language,
        }
        for url in urls:
            job_id = uuid.uuid4().hex
            temp_dir = self.jobs_root / job_id
            try:
                validate_work_dir(self.jobs_root, temp_dir, expected_job_id=job_id)
                temp_dir.mkdir(parents=True, exist_ok=False)
                job, duplicate = self.db.create_job_if_available(
                    job_id, url, str(temp_dir), details
                )
            except (sqlite3.Error, OSError, CheckpointPathError) as exc:
                with suppress(OSError):
                    temp_dir.rmdir()
                failed.append({"url": url, "reason": message_of(exc).to_dict()})
                continue
            if duplicate is not None:
                with suppress(OSError):
                    temp_dir.rmdir()
                reason = (
                    msg("submission.duplicate_succeeded")
                    if duplicate["status"] == "succeeded"
                    else msg("submission.duplicate_processing")
                )
                skipped.append({"url": url, "reason": reason.to_dict()})
                continue
            jobs.append(job)
            await self.queue.put(job_id)
            await self.broker.publish({"type": "job", "job": job})
        return jobs, skipped, failed

    async def retry(self, job_id: str) -> dict[str, Any]:
        job = self.db.get_job(job_id)
        raise_if_cleanup_busy(job, stale=False)
        rejected = self._retry_rejected_message(str(job["status"]))
        if rejected is not None:
            raise MessageValueError(rejected)
        temp_dir = work_dir_for_job(self.jobs_root, job)
        existed_before = temp_dir.exists()
        try:
            temp_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise MessageValueError(msg("job.temp_dir_unavailable", reason=message_of(exc))) from exc
        details = dict(job.get("details") or {})
        details.pop("temp_cleaned", None)
        updated = self.db.queue_job_retry(job_id, details=details)
        if updated is None:
            if not existed_before:
                with suppress(OSError):
                    temp_dir.rmdir()
            raise_if_cleanup_busy(self.db.get_job(job_id))
        await self.queue.put(job_id)
        await self.broker.publish({"type": "job", "job": updated})
        return updated

    @staticmethod
    def _retry_rejected_message(status: str) -> Message | None:
        if status in ACTIVE_STATUSES:
            return msg("job.retry_active")
        if status == "awaiting_confirmation":
            return msg("job.retry_awaiting_draft")
        if status == "succeeded":
            return msg("job.retry_succeeded")
        if status == "cancelled":
            return msg("job.retry_cancelled")
        if status not in {"failed", "needs_action"}:
            return msg("job.retry_not_allowed")
        return None

    async def cancel(self, job_id: str) -> dict[str, Any]:
        job = self.db.get_job(job_id)
        if job["status"] != "queued":
            raise MessageValueError(self._cancel_rejected_message(str(job["status"])))
        updated = self.db.update_job_if_status(
            job_id,
            ("queued",),
            status="cancelled",
            stage=msg("stage.cancelled"),
            error=None,
        )
        if updated is None:
            raise MessageValueError(msg("job.cancel_started"))
        await self.broker.publish({"type": "job", "job": updated})
        return updated

    async def stop_job(self, job_id: str) -> dict[str, Any]:
        """Cancel a processing job; the worker then records it as failed and retryable."""
        job = self.db.get_job(job_id)
        status = str(job["status"])
        if status == "queued":
            raise MessageValueError(msg("job.stop_queued"))
        if status == "verifying":
            raise MessageValueError(msg("job.stop_verifying"))
        if status not in STOPPABLE_STATUSES:
            raise MessageValueError(msg("job.stop_not_processing"))
        task = self._running.get(job_id)
        if task is None or task.done():
            raise MessageValueError(msg("job.state_changed"))
        self._stopping.add(job_id)
        # A download or file write finishes first; cancellation lands after it.
        task.cancel()
        return job

    @staticmethod
    def _cancel_rejected_message(status: str) -> Message:
        if status in ACTIVE_STATUSES:
            return msg("job.cancel_started")
        if status == "awaiting_confirmation":
            return msg("job.use_discard_draft")
        if status == "succeeded":
            return msg("job.cancel_succeeded")
        if status in {"failed", "needs_action"}:
            return msg("job.cancel_finished")
        if status == "cancelled":
            return msg("job.cancel_already")
        return msg("job.cancel_not_allowed")

    async def draft(self, job_id: str) -> dict[str, Any]:
        job = self.db.get_job(job_id)
        if job["status"] != "awaiting_confirmation":
            raise MessageValueError(msg("job.no_draft"))
        note, usage, _analysis = self._load_draft_note(job)
        target_path = str(job.get("target_path") or "")
        if not target_path:
            # Parked without a target (folder gone): still open, so the user can pick another.
            with suppress(VaultWriteError, CategoryError):
                target_path = str(self.writer.target_for(note))
        return {
            "title": note.title,
            "category": note.category,
            "unresolved": list(note.unresolved),
            "research_state": JobProcessor._research_summary(usage.research_state),
            "research_findings": (job.get("details") or {}).get("research_findings", []),
            "markdown": self._apply_evidence_output(note.markdown),
            "target_path": target_path,
        }

    async def research_action(
        self, job_id: str, action: str, provider: str | None = None
    ) -> dict[str, Any]:
        updated = await self.research.research_action(
            job_id,
            action,
            provider,
            credentials=runtime_credentials,
            client_factory=DashScopeClient,
        )
        return updated if updated is not None else await self.retry(job_id)

    async def commit(
        self,
        job_id: str,
        *,
        title: str | None = None,
        category: str | None = None,
        confirm_suggested_category: bool = False,
        body: str | None = None,
    ) -> dict[str, Any]:
        with self._claim_draft(job_id, msg("job.commit_only_draft")) as job:
            note, usage, analysis = self._load_draft_note(job)
            language = job_note_language(job)
            note = self._apply_draft_edits(note, title=title, category=category, body=body, language=language)
            note = self._repair_placeholder_title(note, job)
            if confirm_suggested_category:
                note.category = await self._confirm_suggested_category(analysis, note)
            if not NoteFormatter.has_recorded_stamp(note.markdown):
                recorded_at = str(
                    job.get("completed_at") or datetime.now().astimezone().isoformat()
                )
                note.markdown = stamp_recorded_note(
                    note, JobProcessor._metadata_from_job(job), recorded_at, language
                )
            work_dir = work_dir_for_job(self.jobs_root, job)
            checkpoints = JobCheckpointStore(
                self.jobs_root, work_dir, expected_job_id=job_id
            )
            checkpoints.save_organized(note, usage, analysis)
            output_note = replace(
                note, markdown=self._apply_evidence_output(note.markdown)
            )
            try:
                target_path = self.writer.target_for(output_note)
            except (VaultWriteError, CategoryError) as exc:
                await self._park_draft_error(job, note, error=message_of(exc))
                raise
            digest = content_sha256(output_note.markdown)
            details = dict(job.get("details") or {})
            details["draft_title"] = note.title
            details["category"] = note.category
            details["unresolved"] = note.unresolved
            timings = dict(details.get("stage_timings") or {})
            final_path = await self._write_draft(
                job, note, output_note, target_path, digest, details, timings
            )
            await self._index_committed_note(final_path, details)
            details["stage_timings"] = timings
            details["temp_cleaned"] = False
            details.pop("note_write_claim", None)
            updated = self.db.update_job_if_status(
                job_id,
                ("awaiting_confirmation",),
                status="succeeded",
                stage=msg("stage.succeeded_with_warnings" if note.unresolved else "stage.succeeded"),
                progress=100,
                target_path=str(target_path),
                content_sha256=digest,
                final_path=str(final_path),
                error=None,
                cleanup_pending=1,
                cleanup_error=None,
                completed_at=str(job.get("completed_at") or ""),
                details_json=details,
            )
            if updated is None:
                raise MessageValueError(msg("job.state_changed"))
            await self.broker.publish({"type": "job", "job": updated})
            self._remember_author_category(job, note.category)
            return await self._clean_committed_work_dir(job_id, work_dir, details, timings)

    @contextmanager
    def _claim_draft(self, job_id: str, not_draft_message: Message) -> Iterator[dict[str, Any]]:
        """Hold the job's in-flight slot while acting on its awaiting draft."""
        job = self.db.get_job(job_id)
        raise_if_cleanup_busy(job, stale=False)
        if job["status"] != "awaiting_confirmation":
            raise MessageValueError(not_draft_message)
        if job_id in self._inflight:
            raise MessageValueError(msg("job.busy"))
        self._inflight.add(job_id)
        try:
            job = self.db.get_job(job_id)
            if job["status"] != "awaiting_confirmation":
                raise MessageValueError(msg("job.state_changed"))
            yield job
        finally:
            self._inflight.discard(job_id)

    async def _confirm_suggested_category(self, analysis: Analysis, note: OrganizedNote) -> str:
        decision = analysis.category_decision
        candidate = str(decision.candidate_path or "").strip().strip("/") if decision else ""
        if not decision or not candidate or candidate == note.category:
            raise MessageValueError(msg("job.no_category_suggestion"))
        created = await asyncio.to_thread(
            confirm_user_category,
            self.category_registry,
            settings.category_manifest_path,
            candidate,
            reason=decision.reason,
            description=decision.description,
            parent_description=decision.parent_description,
        )
        return created.path

    async def _write_draft(
        self,
        job: dict[str, Any],
        note: OrganizedNote,
        output_note: OrganizedNote,
        target_path: Path,
        digest: str,
        details: dict[str, Any],
        timings: dict[str, Any],
    ) -> Path:
        """Write the note and return its verified path; write errors park the draft."""
        metadata = JobProcessor._metadata_from_job(job)
        tokens = note_disambiguators(metadata.author, metadata.video_id)
        claim = NoteWriteClaim.from_details(details.get("note_write_claim"))

        def record_claim(new_claim: NoteWriteClaim) -> None:
            # Runs before the link: recovery adopts only the file this names.
            nonlocal claim
            claim = new_claim
            details["note_write_claim"] = new_claim.to_details()
            self.db.update_job(str(job["id"]), details_json=details)

        async def park(exc: Exception) -> None:
            await self._park_draft_error(
                job,
                note,
                error=message_of(exc),
                target_path=str(target_path),
                digest=digest,
                details=details,
            )

        final_path: Path | None = None
        try:
            started = time.monotonic()
            final_path = await to_thread_cancellation_safe(
                self.writer.write,
                output_note,
                expected_target=target_path,
                expected_sha256=digest,
                disambiguators=tokens,
                claim=claim,
                record_claim=record_claim,
            )
            timings["write"] = round(time.monotonic() - started, 3)
        except (FileCollisionError, VaultWriteError, CategoryError) as exc:
            await park(exc)
            raise
        except asyncio.CancelledError:
            # A note that already reached the vault is finished despite shutdown.
            if claim is not None and claim.digest == digest:
                final_path = self.writer.find_written_note(claim)
            if final_path is None:
                raise
        if final_path is None:
            raise MessageRuntimeError(msg("vault.no_path"))
        try:
            return self.writer.require_written_note(final_path, digest)
        except VaultWriteError as exc:
            await park(exc)
            raise

    async def _index_committed_note(self, final_path: Path, details: dict[str, Any]) -> None:
        if not settings.vault_index_enabled:
            return
        try:
            await to_thread_cancellation_safe(
                VaultIndex(settings.vault_index_path, settings.vault_path).upsert_note,
                final_path,
            )
        except asyncio.CancelledError:
            # The note is already durable. Finish its database record even
            # when shutdown arrives during the optional index update.
            details["index_error"] = msg("index.update_interrupted").to_dict()
        except Exception as exc:
            details["index_error"] = message_of(exc).to_dict()

    @staticmethod
    def _remember_author_category(job: dict[str, Any], category: str) -> None:
        author = str(job.get("author") or "").strip()
        if author:
            with suppress(OSError, ValueError):
                save_author_category(settings.category_manifest_path, author, category)

    async def _clean_committed_work_dir(
        self,
        job_id: str,
        work_dir: Path,
        details: dict[str, Any],
        timings: dict[str, Any],
    ) -> dict[str, Any]:
        cleanup_started = time.monotonic()
        try:
            await to_thread_cancellation_safe(self.cleanup.remove_work_dir, work_dir)
        except Exception as exc:
            return await self._update(
                job_id,
                stage=msg("stage.succeeded_cleanup_pending"),
                cleanup_pending=1,
                cleanup_error=message_of(exc),
                details_json=details,
            )
        timings["cleanup"] = round(time.monotonic() - cleanup_started, 3)
        details["temp_cleaned"] = True
        return await self._update(
            job_id,
            cleanup_pending=0,
            cleanup_error=None,
            details_json=details,
        )

    async def discard(self, job_id: str) -> dict[str, Any]:
        with self._claim_draft(job_id, msg("job.discard_only_draft")) as job:
            self._remove_uncommitted_note(job)
            work_dir = work_dir_for_job(self.jobs_root, job)
            details = dict(job.get("details") or {})
            cleanup_error: Message | None = None
            try:
                await to_thread_cancellation_safe(self.cleanup.remove_work_dir, work_dir)
            except Exception as exc:
                cleanup_error = message_of(exc)
            details["temp_cleaned"] = cleanup_error is None
            updated = self.db.update_job_if_status(
                job_id,
                ("awaiting_confirmation",),
                status="cancelled",
                stage=msg("stage.draft_discarded"),
                error=None,
                cleanup_pending=int(cleanup_error is not None),
                cleanup_error=cleanup_error,
                details_json=details,
            )
            if updated is None:
                raise MessageValueError(msg("job.state_changed"))
            await self.broker.publish({"type": "job", "job": updated})
            return updated

    def _remove_uncommitted_note(self, job: dict[str, Any]) -> None:
        """Remove a note a crashed commit linked, only while it is still that same file."""
        claim = NoteWriteClaim.from_details((job.get("details") or {}).get("note_write_claim"))
        existing = self.writer.find_written_note(claim) if claim is not None else None
        if existing is not None:
            with suppress(OSError):
                self.writer.remove_if_digest_matches(existing, claim.digest)

    def _load_draft_note(
        self, job: dict[str, Any]
    ) -> tuple[OrganizedNote, Usage, Analysis]:
        work_dir = work_dir_for_job(self.jobs_root, job)
        checkpoints = JobCheckpointStore(
            self.jobs_root, work_dir, expected_job_id=str(job["id"])
        )
        restored = checkpoints.load_organized()
        if restored is None:
            raise MessageValueError(msg("job.draft_checkpoint_missing"))
        return restored

    @staticmethod
    def _apply_draft_edits(
        note: OrganizedNote,
        *,
        title: str | None,
        category: str | None,
        body: str | None = None,
        language: str,
    ) -> OrganizedNote:
        if body is not None:
            JobManager._replace_draft_body(note, body, title, language)
        if title is not None:
            cleaned = NoteFormatter.usable_note_title(title)
            if cleaned and cleaned != note.title:
                note.title = cleaned
                note.markdown = NoteFormatter.apply_title(note.markdown, cleaned)
        if category is not None:
            cleaned = str(category).strip().strip("/")
            if cleaned:
                note.category = cleaned
        return note

    @staticmethod
    def _replace_draft_body(note: OrganizedNote, body: str, title: str | None, language: str) -> None:
        if not body.strip() or len(body) > 200_000:
            raise MessageValueError(msg("draft.body_invalid", max=200_000))
        frontmatter, original_body = split_frontmatter_block(note.markdown)
        allowed = {
            NoteFormatter.wiki_target_key(value)
            for value in re.findall(r"\[\[([^\]]+)\]\]", original_body)
        }
        edited = frontmatter.rstrip() + "\n" + body.strip() + "\n"
        edited = NoteFormatter.apply_title(edited, title or note.title)
        # Source/evidence metadata is system-owned and never editable here.
        errors = NoteFormatter.validate_markdown(
            edited, allowed_wiki_targets=allowed,
            allowed_external_urls=note.source_urls, language=language,
        )
        if errors:
            raise MessageValueError(msg("draft.check_failed", issues=errors))
        note.markdown = edited
        edited_text = re.sub(r"\s+", " ", edited)
        note.unresolved = [
            warning for warning in note.unresolved
            if re.sub(r"\s+", " ", warning).strip() in edited_text
        ]

    @staticmethod
    def _apply_evidence_output(
        markdown: str, *, enabled: bool | None = None
    ) -> str:
        if enabled is None:
            enabled = note_output.evidence_enabled
        if enabled:
            return markdown
        return NoteFormatter.omit_evidence(markdown)

    @staticmethod
    def _repair_placeholder_title(note: OrganizedNote, job: dict[str, Any]) -> OrganizedNote:
        language = job_note_language(job)
        note.markdown = NoteFormatter.refresh_evidence_field(note.markdown, language=language)
        if NoteFormatter.usable_note_title(note.title):
            return note
        metadata = JobProcessor._metadata_from_job(job)
        resolved = (
            NoteFormatter.usable_note_title(metadata.title)
            or NoteFormatter.original_video_title_from_markdown(note.markdown)
            or NoteFormatter.fallback_note_title(language=language)
        )
        note.title = resolved
        note.markdown = NoteFormatter.apply_title(note.markdown, resolved)
        return note

    async def _park_draft_error(
        self,
        job: dict[str, Any],
        note: OrganizedNote,
        *,
        error: Message,
        target_path: str | None = None,
        digest: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        payload = dict(details if details is not None else job.get("details") or {})
        payload["draft_title"] = note.title
        payload["category"] = note.category
        payload["unresolved"] = note.unresolved
        fields: dict[str, Any] = {
            "status": "awaiting_confirmation",
            "stage": msg("stage.awaiting_confirmation"),
            "progress": 96,
            "error": error,
            "details_json": payload,
        }
        if target_path is not None:
            fields["target_path"] = target_path
        if digest is not None:
            fields["content_sha256"] = digest
        updated = self.db.update_job_if_status(
            str(job["id"]), ("awaiting_confirmation",), **fields
        )
        if updated is not None:
            await self.broker.publish({"type": "job", "job": updated})

    async def _worker(self, _: int) -> None:
        while True:
            job_id = await self.queue.get()
            inflight_held = False
            try:
                await self.stages.acquire("inflight")
                inflight_held = True
                if job_id not in self._inflight:
                    self._inflight.add(job_id)
                    try:
                        await self._run_stoppable(job_id)
                    finally:
                        self._inflight.discard(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                with suppress(Exception):
                    await self._fail(job_id, message_of(exc))
            finally:
                if inflight_held:
                    self.stages.release("inflight")
                self.queue.task_done()

    async def _run_stoppable(self, job_id: str) -> None:
        task = asyncio.create_task(self._process(job_id), name=f"job-{job_id}")
        self._running[job_id] = task
        try:
            await task
        except asyncio.CancelledError:
            # A shutdown cancels the worker too and leaves the job for startup recovery.
            if job_id not in self._stopping or asyncio.current_task().cancelling():
                raise
            await self._fail(job_id, STOPPED_MESSAGE)
        finally:
            self._running.pop(job_id, None)
            self._stopping.discard(job_id)

    async def _process(self, job_id: str) -> None:
        details = dict(self.db.get_job(job_id).get("details") or {})
        request = details.pop("research_request", {})
        control = ResearchControl(
            provider=research_provider(
                request.get("provider"),
                details.get("research_state") or {},
                runtime_credentials,
            ),
            force_finish=bool(request.get("force_finish")),
        )
        self.db.update_job(job_id, details_json=details)
        self.research.controls[job_id] = control
        if details.get("research_refresh"):
            details["research_state"] = {**(details.get("research_state") or {}), "status": "idle"}
            # Cancelled (or deleted) while queued: never pull it back to a draft.
            job = self.db.update_job_if_status(
                job_id, ("queued",), status="verifying", stage=msg("stage.draft_reverify_recovering"),
                details_json=details,
            )
            if job is None:
                self.research.controls.pop(job_id, None)
                return
            await self.broker.publish({"type": "job", "job": job})
            await self.research.refresh(
                job_id,
                control,
                credentials=runtime_credentials,
                client_factory=DashScopeClient,
                hold_inflight=False,
            )
            return
        processor = JobProcessor(
            database=self.db,
            jobs_root=self.jobs_root,
            downloader=self.downloader,
            writer=self.writer,
            category_registry=self.category_registry,
            credential_store=runtime_credentials,
            client_factory=DashScopeClient,
            organizer_factory=TranscriptOrganizer,
            update=self._update,
            fail=self._fail,
            cleanup=self.cleanup.remove_work_dir,
            research_control=control,
            stage_limiter=self.stages,
        )
        try:
            await processor.process(job_id)
        finally:
            self.research.controls.pop(job_id, None)

    async def _update(self, job_id: str, **fields: Any) -> dict[str, Any]:
        job = self.db.update_job(job_id, **fields)
        await self.broker.publish({"type": "job", "job": job})
        return job

    async def _fail(self, job_id: str, message: Message) -> None:
        job = self.db.fail_active_job(job_id, message)
        if job is not None:
            await self.broker.publish({"type": "job", "job": job})


manager = JobManager()
