from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from app.categories import (
    CategoryError,
    CategoryRegistry,
)
from app.config import (
    FALLBACK_CATEGORY_PATH,
    INITIAL_CATEGORIES,
    RESERVED_CATEGORY_NAMES,
    expanded_output_tokens,
    lowered_output_tokens,
    output_token_budget,
    request_format_of,
    settings,
)
from app.dashscope_client import DashScopeClient, DashScopeError
from app.messages import Message, MessageRuntimeError, msg
from app.page_fetcher import SafePageFetcher
from app.models import (
    Analysis,
    CategoryDecision,
    CategorySpec,
    Evidence,
    ModelReplyError,
    OrganizedNote,
    QualityReview,
    TranscriptionResult,
    Usage,
    VideoMetadata,
)
from app.note_format import NoteFormatter, repair_feedback
from app.note_language import wording
from app.note_quality_warnings import (
    content_unresolved_warnings,
    extract_quality_warnings,
    humanize_quality_warnings,
    insert_quality_warning,
    is_workflow_quality_warning,
    quality_warning_anchor_texts,
    remove_quality_warnings,
)
from app.organizer_category_policy import (
    inbox_decision,
    registered_category_path,
    safe_new_category_or_inbox,
)
from app.organizer_protocols import (
    JsonObjectError,
    analysis_system_prompt,
    has_visual_segments,
    align_analysis_sources,
    extract_json,
    normalize_analysis,
    render_system_prompt,
    render_user_prompt,
    review_system_prompt,
    review_user_prompt,
    video_material,
    unverified_claim_texts,
)
from app.organizer_research import research_evidence
from app.search_tools import ResearchLedger, normalize_url, unique_by_url, url_identity
from app.vault_index import RetrievedNote, VaultIndex, authorized_notes


ProgressCallback = Callable[[Message, int, dict[str, Any]], Awaitable[None]]
ResearchCheckpoint = Callable[[Analysis, list[Evidence], Usage], Awaitable[None]]
DraftCheckpoint = Callable[[str], Awaitable[None]]

_ANALYSIS_STAGE = msg("stage.analyzing_needs")
# One alignment retry, and each of those two requests is one `_complete` call
# of at most 3 requests. One analysis therefore calls the model at most 6 times.
_ANALYSIS_RETRY_RULE = (
    "\n\n上次的账本为空，或原句无法与字幕对齐。请重新分析：每条素材都填写连续的 source_segment_ids；"
    "整段引用时省略 text，只摘取一部分时 text 写该片段里的原句，不要概括或修顺。"
)
_REVIEW_RETRY_RULE = "\n\n上次的回复不是有效的 JSON。请重新复核，只返回一个完整的 JSON 对象，不加解释或代码围栏。"

# A 400 that names the output-token limit; any other 400 while thinking may reject thinking.
_OUTPUT_LIMIT_ERROR = re.compile(r"max_(?:completion_)?tokens|output tokens|\[\s*1\s*,\s*\d+\s*\]", re.IGNORECASE)


class OrganizerError(MessageRuntimeError):
    pass


class AnalysisParseError(OrganizerError):
    def __init__(self, message: Message, raw_response: str) -> None:
        super().__init__(message)
        self.raw_response = raw_response


class QualityGateError(OrganizerError):
    def __init__(self, message: Message, *, usage: Usage | None = None) -> None:
        super().__init__(message)
        self.usage = usage


def evidence_trace(evidence: list[Evidence]) -> list[dict[str, str]]:
    """Reader-facing evidence rows: one per (source page, status), titled without URLs."""
    items: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in evidence:
        for source in item.sources:
            identity = url_identity(source.url)
            if not identity:
                continue
            key = (identity, item.status)
            if key in seen:
                continue
            parsed = urlparse(source.url)
            site = (parsed.hostname or "").lower().removeprefix("www.")
            title = re.sub(r"https?://\S+", "", source.title).strip() or site
            if not site:
                continue
            seen.add(key)
            items.append(
                {"title": title, "site": site, "status": item.status}
            )
    return items


def verification_label(evidence: list[Evidence]) -> str:
    if not evidence:
        return "not_required"
    statuses = {item.status for item in evidence}
    if "conflicted" in statuses:
        return "conflicted"
    if statuses <= {"verified"}:
        return "verified"
    if "verified" in statuses:
        return "mixed"
    return "unresolved"


def _evidence_url_allowlist(evidence: list[Evidence] | None) -> set[str]:
    # note_format already treats host case, default ports and trailing slashes
    # as equal. Adding the normalize_url identity also admits the trimmed,
    # fragment-free form of the same page, the identity research dedupes on.
    urls: set[str] = set()
    for item in evidence or []:
        raw_urls = [source.url for source in item.sources] + [
            str(excerpt.get("url") or "")
            for excerpt in item.fetched_excerpts or []
            if isinstance(excerpt, dict)
        ]
        for url in raw_urls:
            raw = str(url or "").strip()
            if not raw:
                continue
            urls.add(raw)
            identity = normalize_url(raw)
            if identity:
                urls.add(identity)
    return urls


@dataclass
class _OrganizeRun:
    """Inputs and running totals shared by the stages of one organize() call."""

    metadata: VideoMetadata
    transcription: TranscriptionResult
    note_policy: str
    categories: list[CategorySpec]
    preferred_category: str
    material: str
    related_notes: list[RetrievedNote]
    usage: Usage
    progress: ProgressCallback
    checkpoint: ResearchCheckpoint | None
    draft_checkpoint: DraftCheckpoint | None
    language: str
    analysis: Analysis | None = None
    evidence: list[Evidence] | None = None

    async def save_research(self) -> None:
        if self.checkpoint:
            await self.checkpoint(self.analysis, self.evidence, self.usage)

    async def save_draft(self, markdown: str) -> None:
        if self.draft_checkpoint:
            await self.draft_checkpoint(markdown)

    def finalize(self, markdown: str) -> str:
        return TranscriptOrganizer._finalize_markdown(
            markdown, self.analysis, self.metadata, self.evidence, language=self.language
        )

    def validate(self, markdown: str) -> list[Message]:
        return TranscriptOrganizer._validate_markdown(
            markdown, self.metadata, self.related_notes, self.evidence, language=self.language
        )


class TranscriptOrganizer:
    """Turns one job's material into a finished note in the job's note language."""

    def __init__(
        self,
        client: DashScopeClient,
        note_policy_path: Path | None = None,
        category_registry: CategoryRegistry | None = None,
        vault_context_provider: Callable[[str], list[RetrievedNote]] | None = None,
        include_vault_excerpts: bool | None = None,
        research_control: Any = None,
        *,
        note_language: str,
    ) -> None:
        wording(note_language)
        self.note_language = note_language
        self.client = client
        self.note_policy_path = note_policy_path or settings.note_policy_path
        self.fetcher = SafePageFetcher()
        self.category_registry = category_registry
        self.vault_context_provider = vault_context_provider or self._default_vault_context
        self.include_vault_excerpts = (
            settings.vault_context_enabled
            if include_vault_excerpts is None
            else include_vault_excerpts
        )
        self.research_control = research_control

    @staticmethod
    def _default_vault_context(query: str) -> list[RetrievedNote]:
        if not settings.vault_metadata_context_enabled or not settings.vault_index_path.is_file():
            return []
        return VaultIndex(settings.vault_index_path, settings.vault_path).search(query)

    @staticmethod
    def _related_vault_notes(
        provider: Callable[[str], list[RetrievedNote]],
        metadata: VideoMetadata,
        transcription: TranscriptionResult,
        *,
        include_excerpts: bool,
    ) -> list[RetrievedNote]:
        context_query = " ".join(
            part.strip()
            for part in (
                metadata.title,
                metadata.description[:240],
                transcription.text[:360],
            )
            if part.strip()
        )
        if not context_query:
            return []
        return authorized_notes(provider(context_query), include_excerpts=include_excerpts)

    @staticmethod
    def _wiki_targets(notes: list[RetrievedNote]) -> set[str]:
        targets: set[str] = set()
        for note in notes:
            title = note.title.strip()
            if title:
                targets.add(title)
            relative = note.relative_path.replace("\\", "/").strip("/")
            if relative.lower().endswith(".md"):
                relative = relative[:-3]
            if relative:
                targets.add(relative)
                base = relative.rsplit("/", 1)[-1]
                if base:
                    targets.add(base)
        return targets

    @staticmethod
    def _copy_usage(initial_usage: Usage | None) -> Usage:
        if initial_usage is None:
            return Usage()
        copied = replace(initial_usage)
        copied.repair_reasons = list(initial_usage.repair_reasons)
        copied.review_reasons = list(initial_usage.review_reasons)
        copied.research_state = dict(initial_usage.research_state)
        return copied

    @classmethod
    def _finalize_markdown(
        cls,
        markdown: str,
        analysis: Analysis,
        metadata: VideoMetadata,
        evidence: list[Evidence] | None = None,
        *,
        language: str,
    ) -> str:
        traced = list(evidence or [])
        return NoteFormatter.finalize_markdown(
            markdown,
            fallback_title=analysis.proposed_title,
            fallback_tags=analysis.tags,
            original_title=metadata.title,
            original_video_url=metadata.canonical_url or metadata.source_url,
            author=metadata.author,
            published=metadata.published_at,
            content_type=analysis.content_type,
            verification=verification_label(traced),
            evidence=evidence_trace(traced),
            unverified_claims=unverified_claim_texts(analysis, traced),
            allowed_external_urls=_evidence_url_allowlist(traced),
            language=language,
        )

    @staticmethod
    def _validate_markdown(
        markdown: str,
        metadata: VideoMetadata,
        related_notes: list[RetrievedNote] | None = None,
        evidence: list[Evidence] | None = None,
        *,
        language: str,
    ) -> list[Message]:
        return NoteFormatter.validate_markdown(
            markdown,
            expected_original_video_url=metadata.canonical_url or metadata.source_url,
            allowed_wiki_targets=TranscriptOrganizer._wiki_targets(related_notes or []),
            allowed_external_urls=_evidence_url_allowlist(evidence),
            language=language,
        )

    async def organize(
        self,
        metadata: VideoMetadata,
        transcript: TranscriptionResult,
        progress: ProgressCallback,
        *,
        initial_search_attempts: int = 0,
        initial_analysis: Analysis | None = None,
        initial_evidence: list[Evidence] | None = None,
        initial_usage: Usage | None = None,
        checkpoint: ResearchCheckpoint | None = None,
        initial_markdown: str | None = None,
        draft_checkpoint: DraftCheckpoint | None = None,
        preferred_category: str = "",
    ) -> tuple[OrganizedNote, Usage, Analysis, list[Evidence]]:
        run = await self._start_run(
            metadata,
            transcript,
            progress,
            initial_usage=initial_usage,
            checkpoint=checkpoint,
            draft_checkpoint=draft_checkpoint,
            preferred_category=preferred_category,
        )
        analysis, rebuilt_analysis = await self._analyze(run, initial_analysis)
        run.analysis = analysis
        run.evidence = list(initial_evidence or [])
        if rebuilt_analysis:
            self._forget_research_conclusions(run)
            initial_markdown = None
        decision = self._resolve_category(analysis, run.categories)
        analysis.category_decision = decision
        analysis.category = decision.path
        await run.save_research()

        research = await research_evidence(
            analysis,
            self.client,
            self.fetcher,
            progress,
            run.usage,
            note_policy=run.note_policy,
            initial_search_attempts=initial_search_attempts,
            initial_evidence=run.evidence,
            checkpoint=checkpoint,
            control=self.research_control,
            note_language=run.language,
        )
        run.evidence = research.evidence
        search_attempts = research.search_attempts

        quality_warnings = self._content_unresolved_from_evidence(analysis, run.evidence, language=run.language)
        if initial_markdown is None:
            markdown = await self._render(run, search_attempts)
        else:
            markdown = initial_markdown
        quality_warnings.extend(extract_quality_warnings(markdown, language=run.language))
        if (
            initial_usage is not None
            and initial_markdown is not None
            and initial_usage.review_status in {"blocked", "unavailable"}
        ):
            reasons = initial_usage.review_reasons
            if initial_usage.review_status == "blocked":
                reasons = self._blocked_reasons(reasons, language=run.language)
            quality_warnings.extend(self._reader_review_warnings(reasons, analysis, run.evidence, run.language))
        quality_warnings = content_unresolved_warnings(quality_warnings, language=run.language)
        markdown = await self._finalize_or_repair(run, remove_quality_warnings(markdown))

        restored_review = (
            initial_usage is not None
            and initial_usage.review_used
            and initial_usage.review_status
            in {"pass", "corrected", "blocked", "unavailable"}
            and initial_markdown is not None
        )
        if not restored_review:
            if self._requires_review(analysis, run.evidence):
                markdown, review_warnings = await self._review(run, markdown, search_attempts)
                quality_warnings.extend(review_warnings)
            await run.save_draft(markdown)
            await run.save_research()

        markdown = await self._finalize_with_quality_warnings(run, markdown, quality_warnings)
        decision = self._confirm_category(analysis, decision)
        note = OrganizedNote(
            title=self._note_title(markdown, metadata, analysis, run.language),
            category=decision.path,
            markdown=markdown.rstrip() + "\n",
            unresolved=content_unresolved_warnings(
                extract_quality_warnings(markdown, language=run.language), language=run.language
            ),
            sources=unique_by_url(research.sources, lambda source: source.url),
        )
        run.usage.search_rounds = search_attempts
        return note, run.usage, analysis, run.evidence

    async def _start_run(
        self,
        metadata: VideoMetadata,
        transcription: TranscriptionResult,
        progress: ProgressCallback,
        *,
        initial_usage: Usage | None,
        checkpoint: ResearchCheckpoint | None,
        draft_checkpoint: DraftCheckpoint | None,
        preferred_category: str,
    ) -> _OrganizeRun:
        if len(transcription.text.strip()) < 20:
            raise OrganizerError(msg("organize.transcript_too_short"))
        note_policy = self.note_policy_path.read_text(encoding="utf-8")
        categories = self._category_specs()
        material = video_material(metadata, transcription)
        usage = self._copy_usage(initial_usage)
        related_notes = await asyncio.to_thread(
            self._related_vault_notes,
            self.vault_context_provider,
            metadata,
            transcription,
            include_excerpts=self.include_vault_excerpts,
        )
        usage.vault_metadata_matches = len(related_notes)
        if self.include_vault_excerpts:
            usage.vault_excerpt_matches = sum(
                1 for note in related_notes if note.excerpt
            )
            usage.vault_excerpt_chars = sum(
                len(note.excerpt) for note in related_notes
            )
        return _OrganizeRun(
            metadata=metadata,
            transcription=transcription,
            note_policy=note_policy,
            categories=categories,
            preferred_category=preferred_category.strip().strip("/"),
            material=material,
            related_notes=related_notes,
            usage=usage,
            progress=progress,
            checkpoint=checkpoint,
            draft_checkpoint=draft_checkpoint,
            language=self.note_language,
        )

    async def _analyze(
        self,
        run: _OrganizeRun,
        initial_analysis: Analysis | None,
    ) -> tuple[Analysis, bool]:
        """Analyze (or restore) and align the ledger, with one retry for an empty/unaligned ledger.

        Returns the analysis and whether a restored analysis had to be rebuilt.
        """
        fresh = initial_analysis is None
        system_prompt = analysis_system_prompt(
            run.note_policy,
            run.categories,
            run.preferred_category,
            with_visuals=has_visual_segments(run.transcription),
            language=run.language,
        )
        if initial_analysis is None:
            await run.progress(_ANALYSIS_STAGE, 58, {})
            analysis = self._parse_analysis_response(await self._request_analysis(run, system_prompt))
        else:
            analysis = normalize_analysis(initial_analysis)
        invalid_sources = align_analysis_sources(analysis, run.transcription, recover_segments=fresh)
        if not invalid_sources and (analysis.content_units or not fresh):
            return analysis, False
        retry_text = await self._request_analysis(run, system_prompt + _ANALYSIS_RETRY_RULE)
        analysis = self._parse_analysis_response(retry_text)
        invalid_sources = align_analysis_sources(analysis, run.transcription, recover_segments=True)
        if not analysis.content_units or invalid_sources:
            code = "organize.no_ledger" if not analysis.content_units else "organize.unaligned"
            raise AnalysisParseError(msg(code), retry_text)
        return analysis, not fresh

    async def _request_analysis(self, run: _OrganizeRun, system_prompt: str) -> str:
        try:
            text = await self._complete(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": run.material},
                ],
                max_tokens=self._output_budget(run, "analysis"),
                usage=run.usage,
            )
        except DashScopeError as exc:
            if exc.usage:
                await self._report_analysis_tokens(run)
            raise
        await self._report_analysis_tokens(run)
        return text

    @staticmethod
    async def _report_analysis_tokens(run: _OrganizeRun) -> None:
        await run.progress(_ANALYSIS_STAGE, 58, {
            "input_tokens": run.usage.input_tokens, "output_tokens": run.usage.output_tokens,
        })

    @staticmethod
    def _forget_research_conclusions(run: _OrganizeRun) -> None:
        # Unit IDs may have been reassigned. Preserve fetched material, never
        # attach conclusions or old per-unit progress to the rebuilt claims.
        ledger = ResearchLedger(run.usage.research_state)
        ledger.seed_from_evidence(run.evidence)
        ledger.unit_passages.clear()
        run.usage.research_state.update(ledger.to_state())
        run.evidence = []

    def _render_messages(self, run: _OrganizeRun) -> list[dict[str, str]]:
        return [
            {
                "role": "system",
                "content": render_system_prompt(
                    run.note_policy,
                    run.related_notes,
                    with_visuals=has_visual_segments(run.transcription),
                    language=run.language,
                ),
            },
            {
                "role": "user",
                "content": render_user_prompt(
                    run.material,
                    run.analysis,
                    run.evidence,
                    related_notes=run.related_notes,
                    include_related_excerpts=self.include_vault_excerpts,
                ),
            },
        ]

    async def _render(self, run: _OrganizeRun, search_attempts: int) -> str:
        await run.progress(msg("stage.writing"), 84, {"search_count": search_attempts})
        markdown = await self._complete_saving_usage(
            run,
            self._render_messages(run),
            max_tokens=self._output_budget(run, "render"),
            enable_thinking=True,
        )
        await run.save_research()
        return markdown

    async def _finalize_or_repair(self, run: _OrganizeRun, markdown: str) -> str:
        """Finalize the draft; if mechanical checks fail, ask for one repair.

        The repair continues the writing conversation, so the writer still has the
        ledger, the evidence and the links it may use.
        """
        markdown = run.finalize(markdown)
        await run.save_draft(markdown)
        errors = run.validate(markdown)
        if not errors:
            return markdown
        markdown = await self._complete_saving_usage(
            run,
            [
                *self._render_messages(run),
                {"role": "assistant", "content": markdown},
                {
                    "role": "user",
                    "content": (
                        "系统检查发现这篇文章有以下问题：\n- "
                        + "\n- ".join(repair_feedback(errors))
                        + "\n\n只改这些问题，事实、内容和其它结构都不变。"
                        "直接从第一行 `---` 开始输出改好后的完整文章，前面不加任何说明。"
                    ),
                },
            ],
            max_tokens=self._output_budget(run, "render"),
        )
        run.usage.repair_used = True
        run.usage.repair_reasons = repair_feedback(errors)
        await run.save_research()
        markdown = run.finalize(markdown)
        await run.save_draft(markdown)
        remaining = run.validate(markdown)
        if remaining:
            raise QualityGateError(msg("organize.validation_failed", issues=remaining))
        return markdown

    async def _review(
        self,
        run: _OrganizeRun,
        markdown: str,
        search_attempts: int,
    ) -> tuple[str, list[str]]:
        """Semantic review; returns the (possibly corrected) markdown and reader warnings."""
        await run.progress(msg("stage.reviewing"), 91, {"search_count": search_attempts})
        analysis, evidence = run.analysis, run.evidence
        try:
            review, review_usage = await self._quality_review(
                run.transcription,
                analysis,
                evidence,
                markdown,
                run.note_policy,
            )
        except (QualityGateError, DashScopeError) as exc:
            if exc.usage:
                run.usage.add(exc.usage)
            self._record_review(run.usage, "unavailable", [str(exc)])
            return markdown, self._reader_review_warnings([str(exc)], analysis, evidence, run.language)
        run.usage.add(review_usage)
        self._record_review(run.usage, review.status, list(review.reasons))
        warnings: list[str] = []
        reviewed = markdown
        if review.status == "corrected":
            corrected = review.corrected_markdown.strip()
            reviewed = run.finalize(review.corrected_markdown) if corrected else markdown
            if not corrected or run.validate(reviewed):
                # The correction did not arrive intact: keep the draft and report it as blocked.
                reviewed = markdown
                self._record_review(run.usage, "blocked", list(review.reasons))
        if run.usage.review_status == "blocked":
            warnings = self._reader_review_warnings(
                self._blocked_reasons(review.reasons, language=run.language), analysis, evidence, run.language
            )
        return reviewed, warnings

    @staticmethod
    def _blocked_reasons(reasons: list[str], *, language: str) -> list[str]:
        """Blocked-review reasons in reader wording; a reason without a content prefix gets one."""
        prefix = wording(language).blocked_prefix + ("：" if language == "zh" else ": ")
        return [
            text
            if content_unresolved_warnings([text], language=language)
            or is_workflow_quality_warning(text, language=language)
            else prefix + text
            for text in humanize_quality_warnings(list(reasons or []), language=language)
        ]

    def _record_review(self, usage: Usage, status: str, reasons: list[str]) -> None:
        usage.review_used = True
        usage.review_model = self.client.model_name_for_role("review")
        usage.review_status = status
        usage.review_reasons = reasons

    async def _finalize_with_quality_warnings(
        self,
        run: _OrganizeRun,
        markdown: str,
        quality_warnings: list[str],
    ) -> str:
        markdown = self._insert_quality_warnings(
            remove_quality_warnings(markdown),
            content_unresolved_warnings(quality_warnings, language=run.language),
            run.analysis,
            run.language,
        )
        markdown = run.finalize(markdown)
        await run.save_draft(markdown)
        await run.save_research()
        final_errors = run.validate(markdown)
        if final_errors:
            raise QualityGateError(msg("organize.final_validation_failed", issues=final_errors))
        return markdown

    def _confirm_category(self, analysis: Analysis, decision: CategoryDecision) -> CategoryDecision:
        """New directories wait for the user; existing ones must still be active."""
        if decision.create_new:
            if decision.path != FALLBACK_CATEGORY_PATH:
                reason = f"建议目录“{decision.path}”需用户确认后创建"
                decision = inbox_decision(decision, reason, preserve_suggestion=True)
                analysis.category_decision = decision
                analysis.category = decision.path
        elif self.category_registry is not None:
            try:
                self.category_registry.require_active(decision.path)
            except CategoryError as exc:
                raise QualityGateError(exc.message) from exc
        return decision

    @staticmethod
    def _note_title(markdown: str, metadata: VideoMetadata, analysis: Analysis, language: str) -> str:
        return (
            NoteFormatter.usable_note_title(NoteFormatter.extract_title(markdown))
            or NoteFormatter.usable_note_title(metadata.title)
            or NoteFormatter.usable_note_title(analysis.proposed_title)
            or NoteFormatter.fallback_note_title(language=language)
        )

    def _category_specs(self) -> list[CategorySpec]:
        if self.category_registry is not None:
            return self.category_registry.list_active()
        return [
            CategorySpec(path=path, parent_path=parent, description=description)
            for path, parent, description in INITIAL_CATEGORIES
        ]

    @staticmethod
    def _resolve_category(
        analysis: Analysis,
        categories: list[CategorySpec],
    ) -> CategoryDecision:
        allowed = {
            item.path for item in categories if item.path != FALLBACK_CATEGORY_PATH
        }
        decision = analysis.category_decision or CategoryDecision(
            path=analysis.category,
            confidence="low",
            reason="分析阶段未返回分类理由",
        )
        decision.reviewed_by = "flash"
        decision.candidate_path = decision.candidate_path or decision.path
        registered_path = registered_category_path(decision.path, categories)
        if registered_path:
            decision.path = registered_path
            decision.create_new = False
        registered_candidate = registered_category_path(
            decision.candidate_path, categories
        )
        if registered_candidate:
            decision.candidate_path = registered_candidate
        if decision.create_new and decision.confidence == "high":
            return safe_new_category_or_inbox(decision, categories)
        if (
            decision.path in allowed
            and decision.path not in RESERVED_CATEGORY_NAMES
            and decision.confidence == "high"
            and not decision.create_new
        ):
            return decision
        return inbox_decision(decision, "还不够确定正式归档目录，已放到待归类。")

    @staticmethod
    def _claim_text_for_evidence(analysis: Analysis, item: Evidence) -> str:
        """The transcript sentence an evidence item is about. Research only keeps
        evidence linked to aligned units, so its unit_ids always name one."""
        unit_ids = {value.strip() for value in item.unit_ids}
        return next(
            (
                unit.text.strip()
                for unit in analysis.content_units
                if unit.unit_id in unit_ids and unit.text.strip()
            ),
            "",
        )

    @staticmethod
    def _insert_quality_warnings(
        markdown: str,
        warnings: list[str],
        analysis: Analysis,
        language: str,
    ) -> str:
        return insert_quality_warning(
            markdown,
            warnings,
            anchors=quality_warning_anchor_texts(analysis.content_units),
            language=language,
        )

    @staticmethod
    def _reader_review_warnings(
        reasons: list[str],
        analysis: Analysis,
        evidence: list[Evidence],
        language: str,
    ) -> list[str]:
        synthesized = TranscriptOrganizer._content_unresolved_from_evidence(
            analysis, evidence, language=language
        )
        return content_unresolved_warnings([*(reasons or []), *synthesized], language=language)

    @staticmethod
    def _content_unresolved_from_evidence(
        analysis: Analysis,
        evidence: list[Evidence],
        *,
        language: str,
    ) -> list[str]:
        # Claims in the 未核实 list already have a callout in the body; one summary
        # line keeps the note flagged without repeating them.
        words = wording(language)
        separator = "：" if language == "zh" else ": "
        listed = set(unverified_claim_texts(analysis, evidence))
        items: list[str] = []
        for item in evidence:
            status = (item.status or "").strip().lower()
            claim = (
                TranscriptOrganizer._claim_text_for_evidence(analysis, item)
                or (item.reason or item.query or "").strip()
            )
            # Only sources that contradict the video warn; inconclusive evidence stays silent.
            if status != "conflicted" or not claim:
                continue
            items.append(
                words.listed_conflict_summary if claim in listed else f"{words.conflict_prefix}{separator}{claim}"
            )
        return content_unresolved_warnings(items, language=language)

    @staticmethod
    def _evidence_targets_key_sentence(analysis: Analysis, item: Evidence) -> bool:
        claim = TranscriptOrganizer._claim_text_for_evidence(analysis, item)
        return bool(claim) and any(
            unit.text.strip() == claim
            and (
                unit.importance == "core"
                or str(unit.claim_type or "").strip() in {"external_fact", "general_claim"}
            )
            for unit in analysis.content_units
        )

    @staticmethod
    def _requires_review(analysis: Analysis, evidence: list[Evidence]) -> bool:
        """Conflicts, and verified corrections to a critical or key sentence, need review."""
        for item in evidence:
            status = (item.status or "").strip().lower()
            if status == "conflicted":
                return True
            if status == "verified" and (item.correction or "").strip() and (
                item.critical or TranscriptOrganizer._evidence_targets_key_sentence(analysis, item)
            ):
                return True
        return False

    async def _quality_review(
        self,
        transcription: TranscriptionResult,
        analysis: Analysis,
        evidence: list[Evidence],
        markdown: str,
        note_policy: str,
    ) -> tuple[QualityReview, Usage]:
        system_prompt = review_system_prompt(
            note_policy, with_visuals=has_visual_segments(transcription), language=self.note_language
        )
        user_prompt = review_user_prompt(transcription, analysis, evidence, markdown)
        usage = Usage()
        try:
            return await self._parse_review_or_retry(
                system_prompt,
                user_prompt,
                usage,
                max_tokens=output_token_budget(len(markdown), "review", request_format_of(self.client)),
            ), usage
        except DashScopeError as exc:
            # Carry what both review calls consumed, the rejected one included.
            exc.usage = usage
            raise

    async def _parse_review_or_retry(
        self,
        system_prompt: str,
        user_prompt: str,
        usage: Usage,
        *,
        max_tokens: int,
    ) -> QualityReview:
        raw = await self._complete(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=max_tokens,
            usage=usage,
        )
        try:
            return QualityReview.from_dict(extract_json(raw))
        except (JsonObjectError, ModelReplyError):
            retry_raw = await self._complete(
                [
                    {
                        "role": "system",
                        "content": system_prompt + _REVIEW_RETRY_RULE,
                    },
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=max_tokens,
                usage=usage,
            )
            try:
                return QualityReview.from_dict(extract_json(retry_raw))
            except (JsonObjectError, ModelReplyError) as exc:
                raise QualityGateError(msg("organize.review_invalid_json"), usage=usage) from exc

    async def _complete(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int | None,
        usage: Usage,
        enable_thinking: bool = False,
    ) -> str:
        """Model call with at most one retry of each kind.

        An HTTP 400 while thinking is on repeats once with thinking off, since
        some models reject the parameter. Only the DashScope format sends it, so
        for the others thinking counts as off. When the 400 names the output-token limit,
        the budget is lowered first and thinking stays on. A length stop below the format cap
        repeats at a larger budget. An HTTP 400 on a budget above the 8_000 floor
        repeats at the provider's stated limit or 8_000, since the estimated
        caps may exceed the model's real one; after that call a length stop is
        final. So one call is at most 3 requests, 4 with thinking on.
        Every billed response, including a rejected one, joins ``usage`` once.
        """
        request_format = request_format_of(self.client)
        # Otherwise a 400 would be resent unchanged, as if thinking had caused it.
        enable_thinking = enable_thinking and request_format == "dashscope_native"
        length_retry = limit_retry = True
        truncated: tuple[DashScopeError, int] | None = None
        while True:
            try:
                text, _, call_usage = await self.client.generate(
                    messages,
                    enable_thinking=enable_thinking,
                    max_tokens=max_tokens,
                )
            except DashScopeError as exc:
                if exc.usage:
                    usage.add(exc.usage)
                budget_rejected = bool(
                    limit_retry and max_tokens and _OUTPUT_LIMIT_ERROR.search(exc.detail)
                )
                if enable_thinking and exc.status_code == 400 and not budget_rejected:
                    enable_thinking = False
                    continue
                retry_at = None
                if length_retry and exc.kind == "length" and max_tokens:
                    length_retry = False
                    truncated = (exc, max_tokens)
                    retry_at = expanded_output_tokens(max_tokens, request_format)
                elif limit_retry and max_tokens and exc.status_code == 400:
                    retry_at = lowered_output_tokens(max_tokens, exc.detail)
                    if retry_at is not None:
                        length_retry = limit_retry = False
                        if truncated is not None and retry_at <= truncated[1]:
                            # That budget already stopped on length; report the length.
                            raise truncated[0] from exc
                if retry_at is None:
                    if enable_thinking and exc.status_code == 400:
                        enable_thinking = False
                        continue
                    raise
                max_tokens = retry_at
                continue
            usage.add(call_usage)
            return text

    def _output_budget(self, run: _OrganizeRun, stage: str) -> int:
        return output_token_budget(len(run.transcription.text), stage, request_format_of(self.client))

    async def _complete_saving_usage(
        self,
        run: _OrganizeRun,
        messages: list[dict[str, str]],
        *,
        max_tokens: int | None,
        enable_thinking: bool = False,
    ) -> str:
        """Render/repair call; a rejected response's tokens reach the job record."""
        try:
            return await self._complete(
                messages, max_tokens=max_tokens, usage=run.usage, enable_thinking=enable_thinking
            )
        except DashScopeError as exc:
            if exc.usage:
                await run.save_research()
            raise

    @classmethod
    def _parse_analysis_response(cls, text: str) -> Analysis:
        try:
            return normalize_analysis(Analysis.from_dict(extract_json(text)))
        except (JsonObjectError, ModelReplyError) as exc:
            raise AnalysisParseError(msg("organize.analysis_unparsable"), text) from exc
