from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from app.checkpoints import JobCheckpointStore
from app.config import note_output, settings
from app.dashscope_client import client_from_credentials
from app.database import Database
from app.job_cleanup import raise_if_cleanup_busy, work_dir_for_job
from app.job_processor import JobProcessor, job_note_language, token_totals
from app.messages import Message, MessageValueError, message_of, msg
from app.models import Analysis, OrganizedNote, Usage
from app.note_format import NoteFormatter
from app.organizer import evidence_trace, verification_label
from app.organizer_protocols import align_analysis_sources
from app.organizer_research import ResearchPaused, research_evidence, select_sources
from app.page_fetcher import SafePageFetcher
from app.research_control import ResearchControl, research_provider
from app.runtime_credentials import RuntimeCredentialStore

if TYPE_CHECKING:
    from app.pipeline import StageLimiter


def _record_refresh_attempt(details: dict[str, Any], started: float) -> None:
    """Store this re-verification only. The key is not one of the original stage names."""
    timings = dict(details.get("stage_timings") or {})
    timings["refresh"] = round(time.monotonic() - started, 3)
    details["stage_timings"] = timings


class ResearchRefresh:
    """Research pause/resume/finish actions and evidence refresh of awaiting drafts."""

    def __init__(
        self,
        database: Database,
        jobs_root: Path,
        stages: StageLimiter,
        inflight: set[str],
        *,
        update: Callable[..., Awaitable[dict[str, Any]]],
        load_draft: Callable[[dict[str, Any]], tuple[OrganizedNote, Usage, Analysis]],
    ) -> None:
        self.db = database
        self.jobs_root = jobs_root
        self.stages = stages
        self._inflight = inflight
        self._update = update
        self._load_draft = load_draft
        # Controls of running research, including the one JobManager registers
        # while a job is processed; refresh tasks are the draft re-verifications.
        self.controls: dict[str, ResearchControl] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}

    async def research_action(
        self,
        job_id: str,
        action: str,
        provider: str | None,
        *,
        credentials: RuntimeCredentialStore,
        client_factory: Callable[..., Any],
    ) -> dict[str, Any] | None:
        """Apply a research action; None means the job must be retried to resume research."""
        job = self.db.get_job(job_id)
        raise_if_cleanup_busy(job, stale=False)
        if provider not in {None, "bailian", "firecrawl"}:
            raise MessageValueError(msg("research.unknown_provider"))
        if action != "finish" and provider == "firecrawl" and not credentials.get_firecrawl_api_key():
            raise MessageValueError(msg("research.firecrawl_key_required"))
        details = dict(job.get("details") or {})
        control = self.controls.get(job_id)
        if action == "finish" and control is not None and job["status"] in {"analyzing", "verifying"}:
            # Persist before waking the in-flight tool or accepting the command.
            details["research_request"] = control.request(finish=True)
            updated = self.db.update_job_if_status(job_id, (job["status"],), details_json=details)
            if updated is None:
                raise MessageValueError(msg("job.state_changed"))
            control.finish_requested.set()
            return updated
        if job_id in self._inflight or control is not None:
            raise MessageValueError(msg("job.busy"))
        state = dict(details.get("research_state") or {})
        self._require_research_action(action, str(job["status"]), state)
        selected = research_provider(provider, state, credentials)
        control = ResearchControl(provider=selected, force_finish=action == "finish")
        details["research_request"] = control.request()
        if job["status"] == "awaiting_confirmation" or details.get("research_refresh"):
            return await self._start_refresh(
                job, control, details, credentials=credentials, client_factory=client_factory
            )
        updated = self.db.update_job_if_status(job_id, ("needs_action",), details_json=details)
        if updated is None:
            raise MessageValueError(msg("job.state_changed"))
        return None

    @staticmethod
    def _require_research_action(action: str, status: str, state: dict[str, Any]) -> None:
        if action == "refresh":
            if status != "awaiting_confirmation":
                raise MessageValueError(msg("research.refresh_only_draft"))
        elif action in {"resume", "finish"}:
            if state.get("status") != "paused" or status not in {"needs_action", "awaiting_confirmation"}:
                raise MessageValueError(msg("research.not_paused"))
        else:
            raise MessageValueError(msg("research.unknown_action"))

    async def _start_refresh(
        self,
        job: dict[str, Any],
        control: ResearchControl,
        details: dict[str, Any],
        *,
        credentials: RuntimeCredentialStore,
        client_factory: Callable[..., Any],
    ) -> dict[str, Any]:
        job_id = str(job["id"])
        # Refresh only the evidence ledger. The original draft remains the commit source.
        self._load_draft(job)
        self.controls[job_id] = control
        self._inflight.add(job_id)
        details["research_refresh"] = True
        details["research_state"] = {**(details.get("research_state") or {}), "status": "idle"}
        try:
            updated = await self._update(
                job_id, status="verifying", stage=msg("stage.draft_reverifying"), error=None, details_json=details
            )
            self.tasks[job_id] = asyncio.create_task(
                self.refresh(
                    job_id,
                    control,
                    credentials=credentials,
                    client_factory=client_factory,
                    hold_inflight=True,
                ),
                name=f"research-refresh-{job_id}",
            )
        except BaseException:
            self.controls.pop(job_id, None)
            self._inflight.discard(job_id)
            raise
        return updated

    async def refresh(
        self,
        job_id: str,
        control: ResearchControl,
        *,
        credentials: RuntimeCredentialStore,
        client_factory: Callable[..., Any],
        hold_inflight: bool = False,
    ) -> None:
        job = self.db.get_job(job_id)
        details = dict(job.get("details") or {})
        language = job_note_language(job)
        usage: Usage | None = None
        started = time.monotonic()
        inflight_held = False
        organize_held = False

        async def park(stage: Message, *, error: Message | None = None, ready: bool = False) -> None:
            # Timing and final state belong to one write: a trailing progress
            # update must not reinstall an acknowledged request.
            _record_refresh_attempt(details, started)
            await self._update(
                job_id, status="awaiting_confirmation", stage=stage, error=error,
                details_json=control.snapshot(details, draft_ready=ready),
                **(token_totals(usage, details) if usage is not None else {}),
            )

        try:
            if hold_inflight:
                await self.stages.acquire("inflight")
                inflight_held = True

            async def mark_waiting_organize() -> None:
                await self._update(job_id, stage=msg("stage.waiting_organize"))

            await self.stages.acquire("organize", notify=mark_waiting_organize)
            organize_held = True
            note, usage, analysis = self._load_draft(job)
            checkpoints = JobCheckpointStore(self.jobs_root, work_dir_for_job(self.jobs_root, job), expected_job_id=job_id)
            transcription = checkpoints.load_material()
            if transcription is None:
                raise MessageValueError(msg("research.transcript_checkpoint_missing"))
            restored = checkpoints.load_research(transcription.text)
            evidence = []
            if restored:
                analysis, evidence, usage = restored
            if align_analysis_sources(analysis, transcription):
                raise MessageValueError(msg("research.unaligned"))
            state = dict(usage.research_state)
            state.update(status="idle", stop_reason=None)
            usage.research_state = state

            async def save(saved_analysis, saved_evidence, saved_usage):
                known_urls = note.source_urls
                note.sources.extend(
                    source for source in select_sources(saved_evidence)
                    if source.url not in known_urls
                )
                note.markdown = NoteFormatter.refresh_research_metadata(
                    note.markdown,
                    verification=verification_label(saved_evidence),
                    evidence=evidence_trace(saved_evidence),
                    evidence_enabled=note_output.evidence_enabled,
                    language=language,
                )
                checkpoints.save_research(transcription.text, saved_analysis, saved_evidence, saved_usage)
                checkpoints.save_organized(note, saved_usage, saved_analysis)
                details["research_state"] = JobProcessor._research_summary(saved_usage.research_state)
                details["research_findings"] = JobProcessor._research_findings(saved_evidence)
                await self._update(job_id, details_json=control.snapshot(details), **token_totals(saved_usage, details))

            async def progress(stage, value, extra):
                if isinstance(extra.get("research_state"), dict):
                    details["research_state"] = JobProcessor._research_summary(extra["research_state"])
                await self._update(
                    job_id,
                    stage=stage,
                    search_count=int(extra.get("search_count", usage.search_rounds)),
                    details_json=control.snapshot(details),
                    **token_totals(usage, details),
                )

            client = client_from_credentials(credentials, client_factory)
            await research_evidence(
                analysis, client, SafePageFetcher(), progress, usage,
                note_policy=settings.note_policy_path.read_text(encoding="utf-8"),
                initial_search_attempts=usage.search_rounds, initial_evidence=evidence,
                checkpoint=save, control=control, note_language=language,
            )
            details["research_state"] = JobProcessor._research_summary(usage.research_state)
            await park(msg("stage.draft_reverified"), ready=True)
        except ResearchPaused as exc:
            details["research_state"] = JobProcessor._research_summary(exc.state)
            await park(msg("stage.draft_research_paused"), error=exc.message)
        except asyncio.CancelledError:
            if control.finishing:
                # Keep verifying for startup recovery: finish is an offline action,
                # not a fresh pause that needs another user command.
                raise
            details["research_state"] = {
                **details.get("research_state", {}),
                "status": "paused",
                "stop_reason": msg("research.service_exited").to_dict(),
            }
            await park(msg("stage.draft_research_paused"))
            raise
        except Exception as exc:
            details["research_state"] = {
                **details.get("research_state", {}),
                "status": "paused",
                "stop_reason": msg("research.service_error").to_dict(),
            }
            await park(msg("stage.draft_reverify_failed"), error=message_of(exc))
        finally:
            if organize_held:
                self.stages.release("organize")
            if inflight_held:
                self.stages.release("inflight")
            self.controls.pop(job_id, None)
            self.tasks.pop(job_id, None)
            self._inflight.discard(job_id)
