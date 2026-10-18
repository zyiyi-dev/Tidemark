"""Messages the worker shows in the App: a stable code and its parameters.

The worker never sends interface wording. ``CODES`` names every message and the
parameters it takes; the App's ``Localizable.strings`` hold its Chinese and
English text, and ``test_cross_language_contracts.py`` keeps the two sets
equal. A parameter is plain text shown as is (a title, a query, a path, a
service's own redacted error text), a whole number, a nested message, or a
list of messages.

Jobs store their ``stage``, ``error`` and ``cleanup_error`` as encoded messages
(see ``encode``/``decode``); the task database upgrade to schema 5 converted the
Chinese sentences older releases stored.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Union

from app.redaction import redact


Param = Union[str, int, "Message", list["Message"]]


@dataclass(frozen=True)
class Message:
    code: str
    params: Mapping[str, Param] = field(default_factory=dict)

    def __post_init__(self) -> None:
        expected = CODES.get(self.code)
        if expected is None:
            raise ValueError(f"unknown message code: {self.code}")
        if set(self.params) != set(expected):
            raise ValueError(f"{self.code} takes {sorted(expected)}, got {sorted(self.params)}")
        for name, value in self.params.items():
            if not _valid_param(value):
                raise ValueError(f"{self.code}.{name} has an unsupported value")

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "params": {name: _param_json(value) for name, value in self.params.items()}}

    @classmethod
    def from_dict(cls, data: object) -> "Message":
        if not isinstance(data, dict) or set(data) != {"code", "params"}:
            raise ValueError("a message is an object with code and params")
        params = data["params"]
        if not isinstance(data["code"], str) or not isinstance(params, dict):
            raise ValueError("a message is an object with code and params")
        return cls(data["code"], {name: _param_from_json(value) for name, value in params.items()})

    def __hash__(self) -> int:
        # Equal messages hash alike, so a list of them can drop repeats.
        return hash(json.dumps(self.to_dict(), sort_keys=True))

    def __str__(self) -> str:
        """Code and parameters, for tracebacks and the research planner's tool notes."""
        if not self.params:
            return self.code
        return f"{self.code} {json.dumps(self.to_dict()['params'], ensure_ascii=False)}"


def msg(code: str, /, **params: Param) -> Message:
    return Message(code, params)


def _valid_param(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (str, int, Message)):
        return True
    return isinstance(value, list) and all(isinstance(item, Message) for item in value)


def _param_json(value: Param) -> Any:
    if isinstance(value, Message):
        return value.to_dict()
    if isinstance(value, list):
        return [item.to_dict() for item in value]
    return value


def _param_from_json(value: object) -> Param:
    if isinstance(value, dict):
        return Message.from_dict(value)
    if isinstance(value, list):
        return [Message.from_dict(item) for item in value]
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        return value
    raise ValueError("unsupported message parameter")


def encode(message: Message | None) -> str:
    """A job column's text: "" for no message."""
    return "" if message is None else json.dumps(message.to_dict(), ensure_ascii=False)


def decode(text: str) -> Message | None:
    return None if text == "" else Message.from_dict(json.loads(text))


class MessageError(Exception):
    """An error the App shows by its message code."""

    def __init__(self, message: Message) -> None:
        super().__init__(message)
        self.message = message


class MessageValueError(MessageError, ValueError):
    """A request the current state rejects; HTTP handlers answer it with 409."""


class MessageRuntimeError(MessageError, RuntimeError):
    pass


def message_of(exc: BaseException) -> Message:
    """What the App shows for ``exc``; anything without a code keeps its redacted text."""
    if isinstance(exc, MessageError):
        return exc.message
    detail = redact(exc).strip()[:500] or type(exc).__name__
    return msg("error.unexpected", detail=detail)


# Code → parameter names. Wording lives in the App's Localizable.strings.
CODES: dict[str, tuple[str, ...]] = {
    "stage.queued": (),
    "stage.preparing": (),
    "stage.recovering": (),
    "stage.retry_queued": (),
    "stage.duplicate_skipped": (),
    "stage.waiting_download": (),
    "stage.fetching_video": ("platform",),
    "stage.waiting_transcription": (),
    "stage.waiting_local_transcription": (),
    "stage.transcribing_local": ("engine",),
    "stage.transcribing_local_progress": ("engine", "percent"),
    "stage.uploading_audio": (),
    "stage.transcribing_cloud": ("waited",),
    "stage.waiting_vision": (),
    "stage.vision_index": (),
    "stage.vision_glance": (),
    "stage.vision_look": ("done", "total"),
    "stage.vision_zoom": (),
    "stage.analyzing": (),
    "stage.analyzing_needs": (),
    "stage.waiting_organize": (),
    "stage.verifying": (),
    "stage.verifying_resumed": (),
    "stage.verifying_done": (),
    "stage.verifying_stopped": (),
    "stage.verifying_query": ("query",),
    "stage.research_paused": (),
    "stage.writing": (),
    "stage.reviewing": (),
    "stage.awaiting_confirmation": (),
    "stage.quality_blocked": (),
    "stage.succeeded": (),
    "stage.succeeded_with_warnings": (),
    "stage.succeeded_cleanup_pending": (),
    "stage.draft_discarded": (),
    "stage.cancelled": (),
    "stage.draft_reverify_recovering": (),
    "stage.draft_reverifying": (),
    "stage.draft_reverified": (),
    "stage.draft_research_paused": (),
    "stage.draft_reverify_failed": (),
    "stage.temp_cleaned": ("stage",),
    "platform.douyin": (),
    "platform.youtube": (),
    "platform.bilibili": (),
    "engine.qwen3": (),
    "engine.apple": (),
    "error.unexpected": ("detail",),
    "legacy.text": ("text",),
    "cleanup.interrupted": (),
    "job.delete_only_succeeded": (),
    "submission.duplicate_links": (),
    "submission.duplicate_succeeded": (),
    "submission.duplicate_processing": (),
    "job.stopped": (),
    "job.retry_active": (),
    "job.retry_awaiting_draft": (),
    "job.retry_succeeded": (),
    "job.retry_cancelled": (),
    "job.retry_not_allowed": (),
    "job.temp_dir_unavailable": ("reason",),
    "job.cancel_started": (),
    "job.use_discard_draft": (),
    "job.cancel_succeeded": (),
    "job.cancel_finished": (),
    "job.cancel_already": (),
    "job.cancel_not_allowed": (),
    "job.stop_queued": (),
    "job.stop_verifying": (),
    "job.stop_not_processing": (),
    "job.state_changed": (),
    "job.no_draft": (),
    "job.commit_only_draft": (),
    "job.discard_only_draft": (),
    "job.busy": (),
    "job.no_category_suggestion": (),
    "job.draft_checkpoint_missing": (),
    "draft.body_invalid": ("max",),
    "index.update_interrupted": (),
    "job.cleanup_busy": (),
    "job.cleanup_only_finished": (),
    "job.cleanup_failed": ("reason",),
    "job.delete_queued": (),
    "job.delete_processing": (),
    "job.delete_needs_action": (),
    "job.delete_not_allowed": (),
    "cleanup.expired_interrupted": (),
    "checkpoint.symlink": (),
    "checkpoint.work_dir_symlink": (),
    "checkpoint.work_dir_outside": (),
    "checkpoint.work_dir_mismatch": (),
    "model.bailian_key_missing": (),
    "vision.no_picture": (),
    "vision.no_frames": (),
    "vision.unreadable": (),
    "vision.frame_failed": (),
    "vision.invalid_reply": (),
    "asr.qwen3_missing": (),
    "asr.no_speech": (),
    "asr.unreadable_audio": (),
    "asr.apple_helper_missing": (),
    "asr.apple_unsupported_locale": ("locale",),
    "asr.apple_assets_unavailable": (),
    "asr.apple_unreadable_audio": (),
    "asr.apple_not_authorized": (),
    "asr.apple_failed": (),
    "asr.apple_no_speech": (),
    "media.tool_missing": ("tool",),
    "download.platform_failed": ("platform", "reason"),
    "download.unsupported_link": (),
    "download.ytdlp_missing": (),
    "download.age_restricted": (),
    "download.sign_in_required": (),
    "download.members_only": (),
    "download.private": (),
    "download.not_single_video": (),
    "download.unavailable": (),
    "download.live_not_started": (),
    "download.live": (),
    "download.info_unreadable": (),
    "download.bilibili_short_link_elsewhere": (),
    "download.bilibili_short_link_invalid": (),
    "download.bilibili_short_link_hops": (),
    "download.media_missing": (),
    "download.no_audio_track": (),
    "download.probe_timeout": ("seconds",),
    "download.media_unreadable": (),
    "download.duration_unreadable": (),
    "download.extract_timeout": ("seconds",),
    "download.extract_failed": (),
    "download.too_large": ("megabytes",),
    "download.too_long": ("minutes",),
    "browser.chrome_start_failed": (),
    "browser.failed": (),
    "browser.command_timeout": ("method",),
    "browser.reply_timeout": (),
    "browser.chrome_missing": (),
    "douyin.blocked": (),
    "douyin.short_link_elsewhere": (),
    "douyin.media_not_returned": ("diagnostics",),
    "douyin.no_video_element": ("diagnostics",),
    "douyin.media_network_error": ("error",),
    "douyin.media_unwritable": (),
    "douyin.media_untrusted_redirect": (),
    "douyin.media_redirect_hops": (),
    "douyin.media_http_error": ("status",),
    "douyin.media_invalid": (),
    "model.label.deepseek": (),
    "model.label.vision": (),
    "model.label.custom": (),
    "model.action.upload_policy": (),
    "model.action.upload_audio": (),
    "model.action.submit_transcription": (),
    "model.action.download_transcript": (),
    "model.action.poll_transcription": (),
    "model.action.call": ("model",),
    "model.request_failed": ("action", "detail"),
    "model.request_status": ("action", "status"),
    "model.network_retries": ("model", "attempts", "error"),
    "model.network": ("model", "error"),
    "model.upload_policy_incomplete": (),
    "model.transcription_no_task_id": (),
    "model.transcription_no_url": (),
    "model.transcription_empty": (),
    "model.transcription_failed": ("detail",),
    "model.transcription_status_invalid": (),
    "model.transcription_timeout": ("minutes",),
    "model.search_model_unavailable": ("model",),
    "model.organizer_model_unavailable": ("model",),
    "model.vision_model_unavailable": ("model",),
    "model.custom_format_unsupported": (),
    "model.service_failed": (),
    "model.service_failed_code": ("code",),
    "model.request_blocked": ("reason",),
    "model.output_filtered": ("reason",),
    "model.output_incomplete": (),
    "model.output_incomplete_reason": ("reason",),
    "model.length_limit": (),
    "model.context_limit": (),
    "model.invalid_response": (),
    "model.no_text": (),
    "model.empty_text": (),
    "firecrawl.invalid_page": (),
    "firecrawl.invalid_results": (),
    "firecrawl.timeout": (),
    "firecrawl.network": (),
    "firecrawl.auth": (),
    "firecrawl.unavailable": (),
    "firecrawl.request_failed": (),
    "firecrawl.invalid_response": (),
    "firecrawl.failed": (),
    "firecrawl.failed_code": ("code",),
    "search_test.unsupported": (),
    "search_test.firecrawl_key_missing": (),
    "search_test.firecrawl_ok": (),
    "search_test.bailian_ok": (),
    "search_test.auth": (),
    "search_test.temporary": (),
    "search_test.invalid": (),
    "search_test.failed": (),
    "category.name_unsafe": (),
    "category.depth": (),
    "category.child_outside_parent": (),
    "category.symlink": (),
    "category.outside_vault": (),
    "category.vault_missing": (),
    "category.inbox_not_registered": (),
    "category.inbox_missing": (),
    "category.inbox_symlink": (),
    "category.clippings_reserved": (),
    "category.new_needs_confirmation": (),
    "category.scope_missing": (),
    "category.parent_required": (),
    "category.child_depth": (),
    "category.parent_scope_missing": (),
    "category.child_only_under_top": (),
    "category.parent_unusable": (),
    "category.same_name_unusable": (),
    "category.unregistered_exists": (),
    "category.path_taken": (),
    "category.create_conflict": (),
    "category.parent_differs": (),
    "category.scope_differs": (),
    "category.path_is_file": (),
    "category.check_failed": ("path", "error"),
    "category.not_active": ("path",),
    "category.folder_missing": ("path",),
    "vault.no_title": (),
    "vault.no_registry": (),
    "vault.note_symlink": (),
    "vault.note_moved": (),
    "vault.no_digest": (),
    "vault.result_symlink": (),
    "vault.no_file": (),
    "vault.content_mismatch": (),
    "vault.result_outside": (),
    "vault.note_dir_symlink": (),
    "vault.note_outside_movable": (),
    "vault.recovery_target_mismatch": (),
    "vault.recovery_digest_mismatch": (),
    "vault.category_not_writable": ("path",),
    "vault.name_taken": ("path",),
    "vault.note_exists": ("path",),
    "vault.note_exists_different": ("path",),
    "workspace.manifest_too_large": (),
    "workspace.manifest_version": (),
    "workspace.manifest_invalid": (),
    "settings.note_language_invalid": (),
    "workspace.category_invalid": (),
    "workspace.category_path_invalid": (),
    "workspace.category_duplicate": (),
    "workspace.normalized_collision": ("path",),
    "workspace.fallback_missing": ("path",),
    "organize.transcript_too_short": (),
    "organize.no_ledger": (),
    "organize.unaligned": (),
    "organize.analysis_unparsable": (),
    "organize.review_invalid_json": (),
    "organize.validation_failed": ("issues",),
    "organize.final_validation_failed": ("issues",),
    "draft.check_failed": ("issues",),
    "research.skipped_by_user": (),
    "research.stopped_by_user": (),
    "research.stopped_in_flight": (),
    "research.nothing_to_verify": (),
    "research.all_concluded": (),
    "research.illegal_actions": (),
    "research.no_progress": (),
    "research.repeated_action": (),
    "research.temporary_failures": (),
    "research.auth_failed": (),
    "research.failed": (),
    "research.firecrawl_key_missing": (),
    "research.firecrawl_key_unavailable": (),
    "research.planner_stopped": ("reason",),
    "research.service_exited": (),
    "research.service_error": (),
    "research.unknown_provider": (),
    "research.firecrawl_key_required": (),
    "research.refresh_only_draft": (),
    "research.not_paused": (),
    "research.unknown_action": (),
    "research.transcript_checkpoint_missing": (),
    "research.unaligned": (),
    "job.not_found": (),
    "job.deleted": (),
    "auth.session_invalid": (),
    "auth.cross_site": (),
    "submission.too_long": ("max",),
    "submission.no_links": (),
    "submission.too_many_links": ("max",),
    "submission.all_failed": ("failed", "first"),
    "submission.all_failed_after_skips": ("skipped", "failed", "first"),
    "note.not_ready": (),
    "note.duplicate_winner_missing": (),
    "note.duplicate_not_ready": (),
    "note.only_succeeded": (),
    "vault_index.not_authorized": (),
    "workspace.inbox_missing": (),
    "note.tags_count": (),
    "note.tags_empty": (),
    "note.tags_duplicate": (),
    "note.tags_source": (),
    "note.wiki_link": (),
    "note.title_missing": (),
    "note.title_not_text": (),
    "note.yaml_external_link": (),
    "note.source_mismatch": (),
    "note.frontmatter_missing": (),
    "note.frontmatter_duplicate_key": (),
    "note.frontmatter_unparsable": (),
    "note.h1_count": (),
    "note.h1_title_mismatch": (),
    "note.callout_marker": (),
    "note.abstract_count": (),
    "note.abstract_shape": (),
    "note.summary_section": ("heading",),
    "note.structure_order": (),
    "note.footnotes": (),
    "note.original_title_repeated": (),
    "note.unverified_block": (),
    "note.raw_transcript": (),
    "note.tip_callouts": (),
    "note.other_callouts": (),
    "note.highlights": (),
    "note.references_section": (),
    "note.unlinked_source": (),
    "note.timecodes": (),
    "note.mermaid_count": (),
    "note.mermaid_unclosed": (),
    "note.mermaid_empty": (),
    "note.mermaid_type": (),
    "note.mermaid_no_nodes": (),
    "note.mermaid_parentheses": (),
    "checkpoint.download_audio_missing": (),
    "checkpoint.download_video_outside": (),
    "checkpoint.download_video_missing": (),
    "checkpoint.download_video_id_conflict": (),
    "download.unexpected_audio_path": (),
    "vault.no_path": (),
}
