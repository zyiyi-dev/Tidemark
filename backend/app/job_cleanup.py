from __future__ import annotations

import asyncio
import logging
import shutil
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.async_utils import to_thread_cancellation_safe
from app.checkpoints import CheckpointPathError, validate_work_dir
from app.database import (
    Database,
    is_stale_duplicate,
    local_date_bounds,
    local_today_start,
    seconds_until_next_local_midnight,
)
from app.job_processor import cleanup_to_completion
from app.messages import Message, MessageValueError, message_of, msg
from app.models import ACTIVE_STATUSES

if TYPE_CHECKING:
    from app.pipeline import EventBroker

logger = logging.getLogger("app.pipeline")


def succeeded_stage(*, has_warnings: bool) -> Message:
    return msg("stage.succeeded_with_warnings" if has_warnings else "stage.succeeded")


def raise_if_cleanup_busy(job: dict[str, Any], *, stale: bool = True) -> None:
    if job["cleanup_pending"] == 2:
        raise MessageValueError(msg("job.cleanup_busy"))
    if stale:
        raise MessageValueError(msg("job.state_changed"))


def work_dir_for_job(jobs_root: Path, job: dict[str, Any]) -> Path:
    try:
        return validate_work_dir(
            jobs_root,
            Path(job["temp_dir"]),
            expected_job_id=str(job["id"]),
        )
    except CheckpointPathError as exc:
        raise MessageValueError(exc.message) from exc


class JobCleanup:
    """Temporary-file cleanup, record deletion and history retention."""

    def __init__(
        self,
        database: Database,
        broker: EventBroker,
        jobs_root: Path,
        lifecycle_lock: asyncio.Lock,
    ) -> None:
        self.db = database
        self.broker = broker
        self.jobs_root = jobs_root
        self._lifecycle_lock = lifecycle_lock

    def remove_work_dir(self, work_dir: Path) -> None:
        resolved = validate_work_dir(self.jobs_root, work_dir)
        if not resolved.exists():
            return
        shutil.rmtree(resolved)

    async def cleanup_failed(self, job_id: str) -> dict[str, Any]:
        async with self._lifecycle_lock:
            job = self.db.get_job(job_id)
            raise_if_cleanup_busy(job, stale=False)
            if job["status"] not in {"failed", "needs_action", "cancelled"}:
                raise MessageValueError(msg("job.cleanup_only_finished"))
            work_dir = work_dir_for_job(self.jobs_root, job)
            claimed = self.db.claim_job_cleanup(job_id)
            if claimed is None:
                raise_if_cleanup_busy(self.db.get_job(job_id))
            error = await cleanup_to_completion(
                self.remove_work_dir,
                work_dir,
                on_cancelled=lambda error: self._finish_cleanup_claim(claimed, error=error),
            )
            updated = await self._finish_cleanup_claim(claimed, error=error)
            return self._manual_cleanup_result(updated, error)

    @staticmethod
    def _manual_cleanup_result(updated: dict[str, Any] | None, error: Message | None) -> dict[str, Any]:
        if updated is None:
            raise MessageValueError(msg("job.state_changed"))
        if error is not None:
            raise MessageValueError(msg("job.cleanup_failed", reason=error))
        return updated

    async def delete(self, job_id: str) -> dict[str, Any]:
        async with self._lifecycle_lock:
            return await self._delete_locked(job_id)

    async def _delete_locked(self, job_id: str) -> dict[str, Any]:
        job = self.db.get_job(job_id)
        if str(job.get("deleted_at") or ""):
            if job["status"] in {"succeeded", "cancelled", "failed"}:
                return job
            raise MessageValueError(self._delete_rejected_message(str(job["status"])))
        if job["status"] == "succeeded":
            return self.db.mark_job_deleted(job_id)
        if job["status"] not in {"cancelled", "failed"}:
            raise MessageValueError(self._delete_rejected_message(str(job["status"])))
        raise_if_cleanup_busy(job, stale=False)
        work_dir = work_dir_for_job(self.jobs_root, job)
        claimed = self.db.claim_job_cleanup(job_id)
        if claimed is None:
            latest = self.db.get_job(job_id)
            if self._is_deleted_record(latest):
                return latest
            raise_if_cleanup_busy(latest)

        async def record_cancelled_cleanup(error: Message | None) -> None:
            if error is not None:
                await self._finish_cleanup_claim(claimed, error=error)
            else:
                with suppress(ValueError):
                    await self._hide_cleaned_job(claimed)

        error = await cleanup_to_completion(
            self.remove_work_dir, work_dir, on_cancelled=record_cancelled_cleanup
        )
        if error is not None:
            updated = await self._finish_cleanup_claim(claimed, error=error)
            self._manual_cleanup_result(updated, error)
        return await self._hide_cleaned_job(claimed)

    async def _hide_cleaned_job(self, claimed: dict[str, Any]) -> dict[str, Any]:
        job_id = str(claimed["id"])
        details = dict(claimed.get("details") or {})
        details["temp_cleaned"] = True
        hidden = self.db.finish_cancelled_job_delete(job_id, details=details)
        if hidden is not None:
            await self.broker.publish({"type": "reset"})
            return hidden
        released = await self._finish_cleanup_claim(claimed, error=None)
        latest = released or self.db.get_job(job_id)
        if self._is_deleted_record(latest):
            await self.broker.publish({"type": "reset"})
            return latest
        raise MessageValueError(msg("job.state_changed"))

    @staticmethod
    def _is_deleted_record(job: dict[str, Any]) -> bool:
        return job["status"] in {"cancelled", "failed"} and bool(str(job.get("deleted_at") or ""))

    @staticmethod
    def _delete_rejected_message(status: str) -> Message:
        if status == "queued":
            return msg("job.delete_queued")
        if status in ACTIVE_STATUSES:
            return msg("job.delete_processing")
        if status == "awaiting_confirmation":
            return msg("job.use_discard_draft")
        if status == "needs_action":
            return msg("job.delete_needs_action")
        return msg("job.delete_not_allowed")

    async def _finish_cleanup_claim(
        self,
        claimed: dict[str, Any],
        *,
        error: Message | None,
        startup: bool = False,
    ) -> dict[str, Any] | None:
        details = dict(claimed.get("details") or {})
        details["temp_cleaned"] = error is None
        stage = Message.from_dict(claimed["stage"])
        if error is None:
            if startup and claimed["status"] == "succeeded" and stage.code == "stage.succeeded_cleanup_pending":
                stage = succeeded_stage(has_warnings=bool(details.get("unresolved")))
            elif not startup and stage.code != "stage.temp_cleaned":
                stage = msg("stage.temp_cleaned", stage=stage)
        updated = self.db.finish_job_cleanup_claim(
            str(claimed["id"]),
            str(claimed["status"]),
            cleanup_pending=int(error is not None),
            cleanup_error=error,
            stage=stage,
            details=details,
        )
        if updated is not None and not startup:
            await self.broker.publish({"type": "job", "job": updated})
        return updated

    def _record_cleanup_error(self, job_id: str, exc: Exception) -> None:
        self.db.update_job(job_id, cleanup_pending=1, cleanup_error=message_of(exc))

    async def _remove_job_work_dir(self, job: dict[str, Any], temp_dir: str) -> bool:
        """Remove the job's work dir; on failure record the cleanup error and return False."""
        try:
            work_dir = validate_work_dir(
                self.jobs_root,
                Path(temp_dir),
                expected_job_id=str(job["id"]),
            )
        except CheckpointPathError as exc:
            self._record_cleanup_error(job["id"], exc)
            return False
        if work_dir.exists():
            try:
                await to_thread_cancellation_safe(self.remove_work_dir, work_dir)
            except Exception as exc:
                self._record_cleanup_error(job["id"], exc)
                return False
        return True

    async def _cleanup_one_residual(self, job: dict[str, Any]) -> None:
        claimed = self.db.claim_residual_cleanup(job)
        if claimed is None:
            return

        async def finish(error: Message | None) -> None:
            await self._finish_cleanup_claim(claimed, error=error, startup=True)

        try:
            work_dir = work_dir_for_job(self.jobs_root, claimed)
        except MessageValueError as exc:
            await finish(exc.message)
            return
        error = await cleanup_to_completion(self.remove_work_dir, work_dir, on_cancelled=finish)
        await finish(error)

    async def cleanup_succeeded_residuals(self) -> None:
        for job in self.db.succeeded_jobs_with_residuals():
            await self._cleanup_one_residual(job)

    async def cleanup_stale_duplicate_residuals(self) -> None:
        boundary = local_today_start()
        for job in self.db.cancelled_duplicate_jobs_with_residuals():
            if not is_stale_duplicate(job, boundary):
                continue
            await self._cleanup_one_residual(job)

    async def retention_loop(self) -> None:
        while True:
            delay = seconds_until_next_local_midnight()
            await asyncio.sleep(delay if delay > 0 else 1)
            await self.purge_expired_succeeded_jobs()
            await self.broker.publish({"type": "reset"})

    async def purge_expired_succeeded_jobs(self, now=None) -> None:
        try:
            _today, history_start, _tomorrow = local_date_bounds(now)
            for job in self.db.expired_succeeded_jobs(history_start=history_start):
                try:
                    await self._purge_one_expired_job(job, history_start)
                except Exception as exc:
                    with suppress(Exception):
                        if job["status"] == "failed":
                            self.db.release_expired_failed_job_cleanup(
                                job["id"], error=message_of(exc)
                            )
                        else:
                            self._record_cleanup_error(job["id"], exc)
        except Exception as exc:
            logger.warning("过期任务记录清理失败：%s", message_of(exc))
            return

    async def _purge_one_expired_job(self, job: dict[str, Any], history_start: str) -> None:
        if job["status"] == "failed":
            claimed = self.db.claim_expired_failed_job_cleanup(
                job["id"], history_start=history_start
            )
            if claimed is None:
                return
            error: Message | None = msg("cleanup.expired_interrupted")
            try:
                work_dir = work_dir_for_job(self.jobs_root, claimed)
                await to_thread_cancellation_safe(self.remove_work_dir, work_dir)
                self.db.permanently_delete_expired_job(
                    job["id"], history_start=history_start
                )
                error = None
            except Exception as exc:
                error = message_of(exc)
            finally:
                self.db.release_expired_failed_job_cleanup(job["id"], error=error)
            return
        await self._purge_expired_job_files(job, history_start)

    async def _purge_expired_job_files(self, job: dict[str, Any], history_start: str) -> None:
        temp = str(job.get("temp_dir") or "").strip()
        if temp and not await self._remove_job_work_dir(job, temp):
            return
        self.db.permanently_delete_expired_job(job["id"], history_start=history_start)
