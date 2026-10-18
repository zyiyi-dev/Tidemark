from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
import re
import sqlite3
import time
from collections.abc import Awaitable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Annotated, Any, AsyncIterator, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.config import APP_IDENTIFIER, FALLBACK_CATEGORY_PATH, note_output, processing, settings
from app.browser_downloader import CHROME_PATHS
from app.dashscope_client import aclose_generation_http_client
from app.database import db
from app.pipeline import confirm_user_category, manager
from app.messages import Message, message_of, msg
from app.runtime_credentials import runtime_credentials
from app.local_asr import local_engines_available
from app.media_tools import find_media_tool
from app.security import extract_video_urls
from app.vault_index import VaultIndex, discard_vault_index
from app.categories import CategoryError
from app.vault import FileCollisionError, VaultWriteError, VaultWriter, note_disambiguators
from app.async_utils import await_cancellation_safe
from app.workspace import reconcile_workspace_manifest


class CreateJobsRequest(BaseModel):
    text: str = ""


class CategoryConfirmationRequest(BaseModel):
    path: str
    reason: str = "用户确认模型建议"
    job_id: str | None = None
    create_new: bool = True


class DraftCommitRequest(BaseModel):
    body: str | None = Field(default=None, max_length=200_000)
    title: str | None = None
    category: str | None = None
    confirm_suggested_category: bool = False


class AsrEngineRequest(BaseModel):
    asr_engine: Literal["cloud", "qwen3", "apple"]


class VideoUnderstandingRequest(BaseModel):
    video_understanding_enabled: bool


class NoteEvidenceRequest(BaseModel):
    note_evidence_enabled: bool


class NoteLanguageRequest(BaseModel):
    note_language: Literal["zh", "en"]


class ResearchActionRequest(BaseModel):
    action: Literal["finish", "resume", "refresh"]
    provider: Literal["bailian", "firecrawl"] | None = None


class SearchTestRequest(BaseModel):
    # Keys reach the worker only through stdin; a body carrying one is refused.
    model_config = ConfigDict(extra="forbid")

    provider: Literal["bailian", "firecrawl"]


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    if not settings.vault_index_enabled:
        # Turning off related-note links in Settings relaunches the worker without the index.
        discard_vault_index(settings.vault_index_path)
    await manager.start()
    try:
        yield
    finally:
        try:
            await manager.stop()
        finally:
            await aclose_generation_http_client()


app = FastAPI(
    title="Tidemark",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
APP_ID = APP_IDENTIFIER
# 3: every user-visible text is a message code with parameters (see app.messages),
# and settings name the features that lack a Bailian key.
API_VERSION = 3


def _http_error(status_code: int, message: Message) -> HTTPException:
    return HTTPException(status_code=status_code, detail=message.to_dict())


def _http_detail(exc: BaseException) -> dict[str, Any]:
    return message_of(exc).to_dict()


@contextmanager
def _job_action_errors(*conflicts: type[Exception]) -> Iterator[None]:
    try:
        yield
    except KeyError as exc:
        raise _http_error(404, msg("job.not_found")) from exc
    except (ValueError, *conflicts) as exc:
        raise HTTPException(status_code=409, detail=_http_detail(exc)) from exc


def _require_job(job_id: str) -> dict[str, Any]:
    try:
        return db.get_job(job_id)
    except KeyError as exc:
        raise _http_error(404, msg("job.not_found")) from exc


_RUNTIME_PROBE_TTL_SECONDS = 60.0
_runtime_probe_cache: dict[str, Any] = {"expires_at": 0.0, "value": None}


async def _probe_runtime_tools() -> tuple[bool, bool, bool]:
    cached = _runtime_probe_cache["value"]
    if cached is not None and time.monotonic() < float(_runtime_probe_cache["expires_at"]):
        return cached
    ffmpeg, ffprobe = await asyncio.gather(
        asyncio.to_thread(find_media_tool, "ffmpeg"),
        asyncio.to_thread(find_media_tool, "ffprobe"),
    )
    browser_available = any(path.is_file() for path in CHROME_PATHS)
    value = (bool(ffmpeg), bool(ffprobe), browser_available)
    _runtime_probe_cache["value"] = value
    _runtime_probe_cache["expires_at"] = time.monotonic() + _RUNTIME_PROBE_TTL_SECONDS
    return value


_sync_lock = asyncio.Lock()
_sync_status: dict[str, Any] = {
    "state": "idle",
    "note_count": 0,
    "last_sync_at": "",
    "last_error": None,
    "changes": 0,
    "directory_sync_at": "",
    "index_sync_at": "",
}


async def _set_sync_status(**changes: Any) -> None:
    _sync_status.update(changes)
    await manager.broker.publish({"type": "workspace_sync", "vault_sync": dict(_sync_status)})


@asynccontextmanager
async def _workspace_sync(
    status_code: int, errors: tuple[type[Exception], ...]
) -> AsyncIterator[None]:
    """Hold the sync lock and publish syncing, then failed if anything escapes.

    `errors` become an HTTP `status_code`; anything else still re-raises.
    """
    async with _sync_lock:
        await _set_sync_status(state="syncing", last_error=None)
        try:
            yield
        except errors as exc:
            await _set_sync_status(state="failed", last_error=_http_detail(exc))
            raise HTTPException(status_code=status_code, detail=_http_detail(exc)) from exc
        except BaseException as exc:
            await _set_sync_status(state="failed", last_error=_http_detail(exc))
            raise


# The startup probe may skip the session token only with a well-formed challenge.
_CHALLENGE_CHARS = r"[A-Za-z0-9_-]+"
_CHALLENGE_MIN_LENGTH = 32
_CHALLENGE_MAX_LENGTH = 256


def _is_startup_probe(request: Request) -> bool:
    if request.method not in {"GET", "HEAD"} or request.url.path != "/api/settings/status":
        return False
    challenge = request.query_params.get("challenge")
    return (
        challenge is not None
        and _CHALLENGE_MIN_LENGTH <= len(challenge) <= _CHALLENGE_MAX_LENGTH
        and re.fullmatch(_CHALLENGE_CHARS, challenge) is not None
        # A challenge made only of separators never counted as a probe.
        and challenge.strip("_-") != ""
    )


def _has_session_token(request: Request) -> bool:
    scheme, _, candidate = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not candidate:
        return False
    try:
        return runtime_credentials.accepts(candidate)
    except (TypeError, ValueError):
        return False


@app.middleware("http")
async def reject_cross_origin_mutations(request: Request, call_next):
    if (
        request.url.path.startswith("/api/")
        and runtime_credentials.configured
        and not _is_startup_probe(request)
        and not _has_session_token(request)
    ):
        return JSONResponse(status_code=401, content={"detail": msg("auth.session_invalid").to_dict()})
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        allowed_origins = {
            f"http://127.0.0.1:{settings.port}",
            f"http://localhost:{settings.port}",
        }
        if origin and (
            "\r" in origin or "\n" in origin or origin not in allowed_origins
        ):
            return JSONResponse(status_code=403, content={"detail": msg("auth.cross_site").to_dict()})
    return await call_next(request)


@app.get("/api/jobs")
async def list_jobs(view: Literal["current", "history"] = "current") -> dict[str, Any]:
    # Sampled before the read, like the /api/events snapshot: the jobs cover
    # every event up to this revision, so the client can drop a stale reply.
    revision = manager.broker.revision
    return {"jobs": await asyncio.to_thread(db.list_jobs, view=view), "revision": revision}


@app.post("/api/jobs", status_code=202)
async def create_jobs(payload: CreateJobsRequest) -> dict[str, Any]:
    if len(payload.text) > 30_000:
        raise _http_error(422, msg("submission.too_long", max=30_000))
    urls = extract_video_urls(payload.text)
    if not urls:
        raise _http_error(422, msg("submission.no_links"))
    if len(urls) > settings.max_urls:
        raise _http_error(422, msg("submission.too_many_links", max=settings.max_urls))
    revision = manager.broker.revision
    try:
        jobs, skipped, failed = await manager.create_jobs(urls)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=_http_detail(exc)) from exc
    result = {"jobs": jobs, "skipped": skipped, "failed": failed}
    if failed and not jobs:
        first_reason = Message.from_dict(failed[0]["reason"])
        detail = (
            msg("submission.all_failed_after_skips", skipped=len(skipped), failed=len(failed), first=first_reason)
            if skipped
            else msg("submission.all_failed", failed=len(failed), first=first_reason)
        )
        return JSONResponse(status_code=503, content={"detail": detail.to_dict(), **result})
    return {**result, "revision": revision}


async def _with_revision(action: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    # Sampled before the action, like list_jobs: the job's events after this
    # revision may be newer than the reply, so the client keeps those instead.
    revision = manager.broker.revision
    return {**await action, "revision": revision}


@app.post("/api/jobs/{job_id}/retry", status_code=202)
async def retry_job(job_id: str) -> dict[str, Any]:
    with _job_action_errors():
        return await _with_revision(manager.retry(job_id))


@app.post("/api/jobs/{job_id}/research", status_code=202)
async def research_job(job_id: str, payload: ResearchActionRequest) -> dict[str, Any]:
    with _job_action_errors():
        async with _sync_lock:
            return await _with_revision(manager.research_action(job_id, payload.action, payload.provider))


@app.post("/api/search/test")
async def test_search_service(payload: SearchTestRequest) -> dict[str, Any]:
    from app.search_tools import test_search_connection

    try:
        return await test_search_connection(payload.provider)
    except Exception as exc:
        return {"ok": False, "provider": payload.provider, "message": _http_detail(exc)}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str) -> dict[str, Any]:
    with _job_action_errors():
        return await _with_revision(manager.cancel(job_id))


@app.post("/api/jobs/{job_id}/stop")
async def stop_job(job_id: str) -> dict[str, Any]:
    with _job_action_errors():
        return await _with_revision(manager.stop_job(job_id))


@app.delete("/api/jobs/{job_id}/temp")
async def cleanup_job_temp(job_id: str) -> dict[str, Any]:
    with _job_action_errors():
        return await _with_revision(manager.cleanup.cleanup_failed(job_id))


@app.delete("/api/jobs/{job_id}")
async def delete_history_record(job_id: str) -> dict[str, Any]:
    with _job_action_errors():
        async with _sync_lock:
            return {"job": await manager.cleanup.delete(job_id)}


@app.get("/api/jobs/{job_id}/draft")
async def get_job_draft(job_id: str) -> dict[str, Any]:
    with _job_action_errors():
        return await manager.draft(job_id)


@app.post("/api/jobs/{job_id}/commit")
async def commit_job_draft(
    job_id: str, payload: DraftCommitRequest | None = None
) -> dict[str, Any]:
    body = payload or DraftCommitRequest()
    options: dict[str, Any] = {"title": body.title, "category": body.category}
    if body.body is not None:
        options["body"] = body.body
    with _job_action_errors(FileCollisionError, VaultWriteError, CategoryError):
        if body.confirm_suggested_category:
            options["confirm_suggested_category"] = True
            async with _sync_lock:
                return await manager.commit(job_id, **options)
        return await manager.commit(job_id, **options)


@app.post("/api/jobs/{job_id}/discard")
async def discard_job_draft(job_id: str) -> dict[str, Any]:
    with _job_action_errors():
        return await manager.discard(job_id)


@app.post("/api/jobs/{job_id}/reveal")
async def reveal_job_note(job_id: str) -> dict[str, str]:
    path = _revealable_note_path(_require_job(job_id))
    if not path:
        raise _http_error(409, msg("note.not_ready"))
    vault = settings.vault_path.resolve()
    resolved = _require_vault_markdown(path, vault)
    return {
        "vault_name": vault.name,
        "relative_path": resolved.relative_to(vault).as_posix(),
        "absolute_path": str(resolved),
    }


def _revealable_note_path(job: dict[str, Any]) -> str:
    if job["status"] == "succeeded":
        return job["final_path"]
    if job["status"] == "needs_action":
        return job["target_path"]
    duplicate_of = (job.get("details") or {}).get("duplicate_of")
    if job["status"] != "cancelled" or not duplicate_of:
        return ""
    try:
        winner = db.get_job(duplicate_of)
    except KeyError as exc:
        raise _http_error(409, msg("note.duplicate_winner_missing")) from exc
    if winner["status"] == "succeeded" and winner["final_path"]:
        return winner["final_path"]
    raise _http_error(409, msg("note.duplicate_not_ready"))


@app.get("/api/settings/status")
async def settings_status(
    challenge: Annotated[
        str | None, Query(
            min_length=_CHALLENGE_MIN_LENGTH,
            max_length=_CHALLENGE_MAX_LENGTH,
            pattern=f"^{_CHALLENGE_CHARS}$",
        )
    ] = None,
) -> dict[str, Any]:
    ffmpeg_available, ffprobe_available, browser_available = await _probe_runtime_tools()
    # Read every time, so a model installed from Terminal shows up at once.
    local_asr_available = await asyncio.to_thread(local_engines_available)
    return {
        "app_id": APP_ID,
        "api_version": API_VERSION,
        # Empty when the settings can run: either a Bailian key is present or
        # nothing selected needs one.
        "bailian_key_missing_for": runtime_credentials.bailian_key_missing_for(
            asr_engine=processing.asr_engine,
            video_understanding=processing.video_understanding_enabled,
        ),
        "vault_available": settings.vault_path.is_dir(),
        "vault_writable": settings.vault_path.is_dir() and os.access(settings.vault_path, os.W_OK),
        "note_policy_available": settings.note_policy_path.is_file(),
        "ffmpeg_available": ffmpeg_available,
        "ffprobe_available": ffprobe_available,
        "browser_available": browser_available,
        "asr_engine": processing.asr_engine,
        "local_asr_available": local_asr_available,
        "video_understanding_enabled": processing.video_understanding_enabled,
        "vision_model": settings.vision_model,
        "note_evidence_enabled": note_output.evidence_enabled,
        "note_language": note_output.language,
        "endpoint": settings.dashscope_api_root,
        "runtime_available": ffmpeg_available and ffprobe_available and browser_available,
        "vault_sync": dict(_sync_status),
        "startup_proof": runtime_credentials.startup_proof(challenge) if challenge else None,
    }


@app.post("/api/settings/asr-engine")
async def update_asr_engine(payload: AsrEngineRequest) -> dict[str, str]:
    return {"asr_engine": processing.set_asr_engine(payload.asr_engine)}


@app.post("/api/settings/video-understanding")
async def update_video_understanding(payload: VideoUnderstandingRequest) -> dict[str, bool]:
    enabled = processing.set_video_understanding_enabled(payload.video_understanding_enabled)
    return {"video_understanding_enabled": enabled}


@app.post("/api/settings/note-evidence")
async def update_note_evidence(payload: NoteEvidenceRequest) -> dict[str, bool]:
    enabled = note_output.set_evidence_enabled(payload.note_evidence_enabled)
    return {"note_evidence_enabled": enabled}


@app.post("/api/settings/note-language")
async def update_note_language(payload: NoteLanguageRequest) -> dict[str, str]:
    return {"note_language": note_output.set_language(payload.note_language)}


@app.post("/api/vault-index/rebuild")
async def rebuild_vault_index() -> dict[str, Any]:
    if not settings.vault_index_enabled:
        raise _http_error(409, msg("vault_index.not_authorized"))
    async with _workspace_sync(422, (OSError, ValueError, sqlite3.Error)):
        count = await asyncio.to_thread(
            VaultIndex(settings.vault_index_path, settings.vault_path).rebuild
        )
        synced_at = datetime.now(timezone.utc).isoformat()
        await _set_sync_status(
            state="idle",
            note_count=count,
            last_sync_at=synced_at,
            index_sync_at=synced_at,
            last_error=None,
            changes=count,
        )
        return {"ok": True, "note_count": count}


@app.post("/api/workspace/reconcile")
async def reconcile_workspace() -> dict[str, Any]:
    async with _workspace_sync(409, (OSError, ValueError, CategoryError, sqlite3.Error)):
        categories = await asyncio.to_thread(
            reconcile_workspace_manifest,
            settings.category_manifest_path,
            settings.vault_path,
            FALLBACK_CATEGORY_PATH,
        )
        if not any(item.path == FALLBACK_CATEGORY_PATH for item in categories):
            raise CategoryError(msg("workspace.inbox_missing"))
        changes = await asyncio.to_thread(db.reconcile_categories, categories)
        note_count = 0
        if settings.vault_index_enabled:
            result = await asyncio.to_thread(
                VaultIndex(settings.vault_index_path, settings.vault_path).sync
            )
            changes += result["added"] + result["updated"] + result["removed"]
            note_count = result["note_count"]
        synced_at = datetime.now(timezone.utc).isoformat()
        await _set_sync_status(
            state="idle",
            note_count=note_count,
            last_sync_at=synced_at,
            directory_sync_at=synced_at,
            index_sync_at=synced_at if settings.vault_index_enabled else "",
            last_error=None,
            changes=changes,
        )
        return {
            "ok": True,
            "categories": [
                {
                    "path": item.path,
                    "parent_path": item.parent_path,
                    "description": item.description,
                }
                for item in categories
            ],
            **_sync_status,
        }


def _require_vault_markdown(path: str, vault: Path) -> Path:
    resolved = Path(path).resolve()
    if not (resolved.is_file() and resolved.suffix.lower() == ".md" and vault in resolved.parents):
        raise _http_error(409, msg("vault.note_moved"))
    return resolved


def _current_vault() -> Path:
    return manager.category_registry.vault_path.resolve()


def _require_succeeded_vault_markdown(job: dict[str, Any]) -> Path:
    if job.get("status") != "succeeded":
        raise _http_error(409, msg("note.only_succeeded"))
    path = str(job.get("final_path") or "").strip()
    if not path:
        raise _http_error(409, msg("note.not_ready"))
    return _require_vault_markdown(path, _current_vault())


async def _publish_job(job: dict[str, Any]) -> None:
    await manager.broker.publish({"type": "job", "job": job})


@app.post("/api/jobs/{job_id}/acknowledge-warnings")
async def acknowledge_job_warnings(job_id: str) -> dict[str, Any]:
    async with _sync_lock:
        job = _require_job(job_id)
        _require_succeeded_vault_markdown(job)
        details = dict(job.get("details") or {})
        details["warnings_acknowledged"] = True
        updated = db.update_job(job_id, details_json=details)
        await _publish_job(updated)
        return updated


@app.post("/api/categories/confirm")
async def confirm_category(payload: CategoryConfirmationRequest) -> dict[str, Any]:
    # Keep the lock until file, database and index changes finish, even on disconnect.
    async with _sync_lock:
        return await await_cancellation_safe(_confirm_category_locked(payload))


def _confirm_category(payload: CategoryConfirmationRequest):
    if not payload.create_new:
        return manager.category_registry.require_active(payload.path)
    return confirm_user_category(
        manager.category_registry,
        settings.category_manifest_path,
        payload.path,
        reason=payload.reason,
        parent_description=f"用户确认的现有顶层目录：{payload.path.rpartition('/')[0]}",
    )


async def _confirm_category_locked(payload: CategoryConfirmationRequest) -> dict[str, Any]:
    with _job_action_errors(CategoryError, VaultWriteError, FileCollisionError, OSError):
        result = await asyncio.to_thread(_confirm_and_move, payload)
    if "job" in result:
        await _publish_job(result["job"])
    return result


def _confirm_and_move(payload: CategoryConfirmationRequest) -> dict[str, Any]:
    job = db.get_job(payload.job_id) if payload.job_id else None
    writer = VaultWriter(_current_vault(), category_registry=manager.category_registry)
    source = None
    if job is not None:
        _require_succeeded_vault_markdown(job)
        if job.get("deleted_at"):
            raise VaultWriteError(msg("job.deleted"))
        source = writer.movable_note(Path(job["final_path"]))
    # Validate the source before creating any directories.
    created = _confirm_category(payload)
    result: dict[str, Any] = {"path": created.path, "parent_path": created.parent_path}
    if job is None or source is None:
        return result

    def persist(path: Path) -> None:
        current = db.get_job(job["id"])
        details = dict(current.get("details") or {})
        details["category"] = path.parent.relative_to(writer.vault_path).as_posix()
        db.update_job(
            job["id"], final_path=str(path), target_path=str(path),
            final_relative_path=path.relative_to(writer.vault_path).as_posix(),
            details_json=details,
        )

    new_path = writer.relocate_note(
        source, created.path,
        disambiguators=note_disambiguators(job.get("author"), job.get("video_id")),
        persist=persist,
    )
    if settings.vault_index_enabled:
        try:
            index = VaultIndex(settings.vault_index_path, writer.vault_path)
            if new_path != source:
                index.remove_note(source.relative_to(writer.vault_path).as_posix())
            index.upsert_note(new_path)
        except Exception:
            # The file and job already moved; a later reconciliation repairs the index.
            result["index_sync_needed"] = True
    result["job"] = db.get_job(job["id"])
    result["final_path"] = str(new_path)
    return result


@app.get("/api/events")
async def events(request: Request) -> StreamingResponse:
    queue = manager.broker.subscribe()

    async def stream() -> AsyncIterator[str]:
        try:
            yield (
                "event: ready\ndata: "
                + json.dumps({"revision": manager.broker.revision})
                + "\n\n"
            )
            # 先丢弃订阅后已到达本队列的旧事件：其状态必被随后物化的快照包含；
            # 快照物化之后的事件留在队列中按序投递，不会与快照冲突
            while True:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            snapshot_revision = manager.broker.revision
            jobs = await asyncio.to_thread(db.list_jobs, view="current")
            yield (
                "event: snapshot\ndata: "
                + json.dumps(
                    {
                        "type": "snapshot",
                        "revision": snapshot_revision,
                        "jobs": jobs,
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                    event_name = "reset" if event.get("type") == "reset" else "job"
                    yield f"event: {event_name}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            manager.broker.unsubscribe(queue)

    return StreamingResponse(stream(), media_type="text/event-stream")
