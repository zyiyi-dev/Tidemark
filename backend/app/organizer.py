from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, dataclass, replace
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
from app.note_format import NoteFormatter
from app.note_quality_warnings import is_workflow_quality_warning
from app.organizer_category_policy import (
    inbox_decision,
    registered_category_path,
    safe_new_category_or_inbox,
)
from app.organizer_protocols import (
    JsonObjectError,
    analysis_from_response,
    analysis_system_prompt,
    align_analysis_sources,
    evidence_prompt_items,
    extract_json,
    normalize_analysis,
    render_system_prompt,
    render_user_prompt,
    staging_note,
    unverified_claim_texts,
)
from app.organizer_research import research_evidence
from app.search_tools import ResearchLedger, normalize_url, unique_by_url, url_identity
from app.vault_index import RetrievedNote, VaultIndex


ProgressCallback = Callable[[str, int, dict[str, Any]], Awaitable[None]]
ResearchCheckpoint = Callable[[Analysis, list[Evidence], Usage], Awaitable[None]]
DraftCheckpoint = Callable[[str], Awaitable[None]]

_ANALYSIS_STAGE = "分析字幕与核实需求"
_LISTED_CONFLICT_SUMMARY = "公开来源与视频说法不一致：部分说法与查到的来源不符，见正文“未核实”提示"
# One alignment retry, and each of those two requests may repeat once after a
# length truncation. One analysis therefore calls the model at most 4 times.
_ANALYSIS_RETRY_RULE = (
    "上次账本为空或原句无法与字幕对齐。这是唯一一次重试；"
    "每条内容必须填写连续的 source_segment_ids（只写编号）。"
    "整段引用时省略 text，只摘取片段中的一部分时才写原句片段。"
    "核心观点、步骤、数字、专名、限制和因果不得遗漏。"
)

# A 400 that names the output-token limit; any other 400 while thinking may reject thinking.
_OUTPUT_LIMIT_ERROR = re.compile(r"max_(?:completion_)?tokens|output tokens|\[\s*1\s*,\s*\d+\s*\]", re.IGNORECASE)


class OrganizerError(RuntimeError):
    pass


class AnalysisParseError(OrganizerError):
    def __init__(self, message: str, raw_response: str) -> None:
        super().__init__(message)
        self.raw_response = raw_response


class QualityGateError(OrganizerError):
    def __init__(self, message: str, *, usage: Usage | None = None) -> None:
        super().__init__(message)
        self.usage = usage


def _extract_json(text: str) -> dict[str, Any]:
    try:
        return extract_json(text)
    except JsonObjectError as exc:
        raise OrganizerError(str(exc)) from exc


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


def _unit_ids(values: Any) -> set[str]:
    return {str(value).strip() for value in values or [] if str(value).strip()}


def _first_unit_text(analysis: Analysis, unit_ids: set[str]) -> str:
    return next(
        (
            unit.text.strip()
            for unit in analysis.content_units
            if unit.unit_id in unit_ids and unit.text.strip()
        ),
        "",
    )


@dataclass
class _OrganizeRun:
    """Inputs and running totals shared by the stages of one organize() call."""

    metadata: VideoMetadata
    transcription: TranscriptionResult
    skill: str
    categories: list[CategorySpec]
    staging: str
    related_notes: list[RetrievedNote]
    usage: Usage
    progress: ProgressCallback
    checkpoint: ResearchCheckpoint | None
    draft_checkpoint: DraftCheckpoint | None
    analysis: Analysis | None = None
    evidence: list[Evidence] | None = None

    async def save_research(self) -> None:
        if self.checkpoint:
            await self.checkpoint(self.analysis, self.evidence, self.usage)

    async def save_draft(self, markdown: str) -> None:
        if self.draft_checkpoint:
            await self.draft_checkpoint(markdown)

    def finalize(self, markdown: str) -> str:
        return TranscriptOrganizer._finalize_markdown(markdown, self.analysis, self.metadata, self.evidence)

    def validate(self, markdown: str) -> list[str]:
        return TranscriptOrganizer._validate_markdown(
            markdown, self.metadata, self.related_notes, self.evidence
        )


class TranscriptOrganizer:

    def __init__(
        self,
        client: DashScopeClient,
        skill_path: Path | None = None,
        category_registry: CategoryRegistry | None = None,
        vault_context_provider: Callable[[str], list[RetrievedNote]] | None = None,
        include_vault_excerpts: bool | None = None,
        research_control: Any = None,
    ) -> None:
        self.client = client
        self.skill_path = skill_path or settings.skill_path
        self.fetcher = SafePageFetcher()
        self.category_registry = category_registry
        self.vault_context_provider = vault_context_provider or self._default_vault_context
        self.include_vault_excerpts = (
            settings.vault_context_enabled
            if include_vault_excerpts is None
            else include_vault_excerpts
        )
        self.research_control = research_control

    def load_skill(self) -> str:
        skill = self.skill_path.read_text(encoding="utf-8").strip()
        if "# 视频字幕深度整理" not in skill:
            raise OrganizerError("organize-video-transcript Skill 内容无效")
        return skill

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
        return list(provider(context_query)[:5])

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
        )

    @staticmethod
    def _validate_markdown(
        markdown: str,
        metadata: VideoMetadata,
        related_notes: list[RetrievedNote] | None = None,
        evidence: list[Evidence] | None = None,
    ) -> list[str]:
        return NoteFormatter.validate_markdown(
            markdown,
            expected_original_video_url=metadata.canonical_url or metadata.source_url,
            allowed_wiki_targets=TranscriptOrganizer._wiki_targets(related_notes or []),
            allowed_external_urls=_evidence_url_allowlist(evidence),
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
            initial_search_attempts=initial_search_attempts,
            initial_evidence=run.evidence,
            checkpoint=checkpoint,
            control=self.research_control,
        )
        run.evidence = research.evidence
        search_attempts = research.search_attempts

        quality_warnings = self._content_unresolved_from_evidence(analysis, run.evidence)
        if initial_markdown is None:
            markdown = await self._render(run, search_attempts)
        else:
            markdown = initial_markdown
        quality_warnings.extend(NoteFormatter.extract_quality_warnings(markdown))
        if (
            initial_usage is not None
            and initial_markdown is not None
            and initial_usage.review_status in {"blocked", "unavailable"}
        ):
            reasons = initial_usage.review_reasons
            if initial_usage.review_status == "blocked":
                reasons = self._blocked_reasons(reasons)
            quality_warnings.extend(self._reader_review_warnings(reasons, analysis, run.evidence))
        quality_warnings = NoteFormatter.content_unresolved_warnings(quality_warnings)
        markdown = await self._finalize_or_repair(run, NoteFormatter.remove_quality_warnings(markdown))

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
            title=self._note_title(markdown, metadata, analysis),
            category=decision.path,
            markdown=markdown.rstrip() + "\n",
            unresolved=NoteFormatter.content_unresolved_warnings(
                NoteFormatter.extract_quality_warnings(markdown)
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
            raise OrganizerError("字幕内容过短，无法可靠整理")
        skill = self.load_skill()
        categories = self._category_specs()
        staging = staging_note(metadata, transcription, preferred_category=preferred_category)
        usage = self._copy_usage(initial_usage)
        related_notes = await asyncio.to_thread(
            self._related_vault_notes,
            self.vault_context_provider,
            metadata,
            transcription,
        )
        usage.vault_metadata_matches = len(related_notes)
        if self.include_vault_excerpts:
            usage.vault_excerpt_matches = sum(
                1 for note in related_notes if note.excerpt
            )
            usage.vault_excerpt_chars = sum(
                len(note.excerpt[:1_200]) for note in related_notes
            )
        return _OrganizeRun(
            metadata=metadata,
            transcription=transcription,
            skill=skill,
            categories=categories,
            staging=staging,
            related_notes=related_notes,
            usage=usage,
            progress=progress,
            checkpoint=checkpoint,
            draft_checkpoint=draft_checkpoint,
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
        system_prompt = analysis_system_prompt(run.skill, run.categories)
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
            message = "分析未抽出内容账本" if not analysis.content_units else "字幕原句无法对齐"
            raise AnalysisParseError(message, retry_text)
        return analysis, not fresh

    async def _request_analysis(self, run: _OrganizeRun, system_prompt: str) -> str:
        try:
            text = await self._complete(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": run.staging},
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
        ledger.reset_pause_streaks()
        run.usage.research_state.update(ledger.to_state())
        run.evidence = []

    async def _render(self, run: _OrganizeRun, search_attempts: int) -> str:
        await run.progress("按 Skill 生成知识文章", 84, {"search_count": search_attempts})
        final_prompt = render_user_prompt(
            run.staging,
            run.analysis,
            run.evidence,
            related_notes=run.related_notes,
            include_related_excerpts=self.include_vault_excerpts,
        )
        markdown = await self._complete_saving_usage(
            run,
            [
                {
                    "role": "system",
                    "content": render_system_prompt(run.skill, run.related_notes),
                },
                {"role": "user", "content": final_prompt},
            ],
            max_tokens=self._output_budget(run, "render"),
            enable_thinking=True,
        )
        await run.save_research()
        return markdown

    async def _finalize_or_repair(self, run: _OrganizeRun, markdown: str) -> str:
        """Finalize the draft; if mechanical checks fail, ask for one repair."""
        markdown = run.finalize(markdown)
        await run.save_draft(markdown)
        errors = run.validate(markdown)
        if not errors:
            return markdown
        markdown = await self._complete_saving_usage(
            run,
            [
                {
                    "role": "system",
                    "content": render_system_prompt(run.skill, run.related_notes),
                },
                {
                    "role": "user",
                    "content": (
                        "下面的成品未通过机械验收。只修复列出的问题，保持事实不变，除列出的问题外不改动结构，"
                        "输出完整 Markdown。输出的第一个字符必须是 -，第一行必须严格等于 ---；"
                        "不得在 frontmatter 前添加解释、空行、BOM 或代码围栏。\n\n问题：\n- "
                        + "\n- ".join(errors)
                        + "\n不得增加证据来源以外的 URL 或虚构链接。"
                        + "\n\n待修复成品：\n"
                        + markdown
                    ),
                },
            ],
            max_tokens=self._output_budget(run, "render"),
        )
        run.usage.repair_used = True
        run.usage.repair_reasons = list(errors)
        await run.save_research()
        markdown = run.finalize(markdown)
        await run.save_draft(markdown)
        remaining = run.validate(markdown)
        if remaining:
            raise QualityGateError("整理结果未通过验收：" + "；".join(remaining))
        return markdown

    async def _review(
        self,
        run: _OrganizeRun,
        markdown: str,
        search_attempts: int,
    ) -> tuple[str, list[str]]:
        """Semantic review; returns the (possibly corrected) markdown and reader warnings."""
        await run.progress("复核争议表述", 91, {"search_count": search_attempts})
        analysis, evidence = run.analysis, run.evidence
        try:
            review, review_usage = await self._quality_review(
                run.transcription,
                analysis,
                evidence,
                markdown,
                run.categories,
            )
        except (QualityGateError, DashScopeError) as exc:
            if exc.usage:
                run.usage.add(exc.usage)
            self._record_review(run.usage, "unavailable", [str(exc)])
            return markdown, self._reader_review_warnings([str(exc)], analysis, evidence)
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
                self._blocked_reasons(review.reasons), analysis, evidence
            )
        return reviewed, warnings

    @staticmethod
    def _blocked_reasons(reasons: list[str]) -> list[str]:
        """Blocked-review reasons in reader wording; a reason without a content prefix gets one."""
        return [
            text
            if NoteFormatter.content_unresolved_warnings([text]) or is_workflow_quality_warning(text)
            else f"部分内容与外部来源不一致：{text}"
            for text in NoteFormatter.humanize_quality_warnings(list(reasons or []))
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
            NoteFormatter.remove_quality_warnings(markdown),
            NoteFormatter.content_unresolved_warnings(quality_warnings),
            run.analysis,
        )
        markdown = run.finalize(markdown)
        await run.save_draft(markdown)
        await run.save_research()
        final_errors = run.validate(markdown)
        if final_errors:
            raise QualityGateError("带质量提示的成品未通过机械验收：" + "；".join(final_errors))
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
                raise QualityGateError(str(exc)) from exc
        return decision

    @staticmethod
    def _note_title(markdown: str, metadata: VideoMetadata, analysis: Analysis) -> str:
        return (
            NoteFormatter.usable_note_title(NoteFormatter.extract_title(markdown))
            or NoteFormatter.usable_note_title(metadata.title)
            or NoteFormatter.usable_note_title(analysis.proposed_title)
            or NoteFormatter.FALLBACK_NOTE_TITLE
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
        """The transcript sentence an evidence item is about, or "" when unknown."""
        claim = _first_unit_text(analysis, _unit_ids(item.unit_ids))
        if claim:
            return claim
        for query in analysis.verification_queries:
            if not isinstance(query, dict) or str(query.get("query") or "") != item.query:
                continue
            claim = str(query.get("source_text") or "").strip() or _first_unit_text(
                analysis, _unit_ids(query.get("unit_ids"))
            )
            if claim:
                return claim
        reason = str(item.reason or "").strip()
        blob = " ".join(
            part
            for part in (reason, str(item.query or "").strip(), str(item.summary or "").strip())
            if part
        )
        return next(
            (
                text
                for unit in analysis.content_units
                if (text := unit.text.strip()) and (text in blob or (reason and reason in text))
            ),
            "",
        )

    @staticmethod
    def _insert_quality_warnings(
        markdown: str,
        warnings: list[str],
        analysis: Analysis,
    ) -> str:
        return NoteFormatter.insert_quality_warning(
            markdown,
            warnings,
            anchors=NoteFormatter.quality_warning_anchor_texts(analysis.content_units),
        )

    @staticmethod
    def _reader_review_warnings(
        reasons: list[str],
        analysis: Analysis,
        evidence: list[Evidence],
    ) -> list[str]:
        synthesized = TranscriptOrganizer._content_unresolved_from_evidence(
            analysis, evidence
        )
        return NoteFormatter.content_unresolved_warnings([*(reasons or []), *synthesized])

    @staticmethod
    def _content_unresolved_from_evidence(
        analysis: Analysis,
        evidence: list[Evidence],
    ) -> list[str]:
        # Claims in the 未核实 list already have a callout in the body; one summary
        # line keeps the note flagged without repeating them.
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
            items.append(_LISTED_CONFLICT_SUMMARY if claim in listed else f"公开来源与视频说法不一致：{claim}")
        return NoteFormatter.content_unresolved_warnings(items)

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
        categories: list[CategorySpec],
    ) -> tuple[QualityReview, Usage]:
        payload = {
            "transcript_segments": [
                {key: value for key, value in asdict(item).items() if key != "words"}
                for item in transcription.segments
            ],
            "content_units": [asdict(item) for item in analysis.content_units],
            "evidence": evidence_prompt_items(evidence),
            "selected_category": analysis.category,
            "categories": [asdict(item) for item in categories],
            "markdown": markdown,
        }
        system_prompt = (
            "你是知识笔记审校员，只处理有争议的表述，或必须纠正的关键原句。"
            "核对原始句段、内容账本、证据和成品；不要裁决目录，不要输出人工待办。"
            "个人自述、经验和观点保持作者归属，不得改写成普遍事实。"
            "低置信跨度中的数字和专名不得当作已确认事实；说话人标签仅用于归属。"
            "可以保留成品中已经对应证据来源的局部链接，严禁新增或虚构 URL。"
            "若无需改写返回 pass；能确定纠正关键原句时返回 corrected 和完整 corrected_markdown；"
            "证据冲突且不能改成唯一结论时返回 blocked。"
            "只返回 JSON，字段为 status、reasons、corrected_markdown、category_path。"
            "category_path 原样返回 selected_category，不要改目录。"
            "reasons 只记录明确冲突或重要证据局限，写成读者能看懂的短句；"
            "不得出现 unit_id、cu-、evidence、ref_、confidence、critical、raw text、"
            "conflicted、verified、unresolved 或其它内部标识。"
            "不得保留或新增脚注、口播时间、字幕时间码或时间戳索引；`原视频标题：` 行由系统维护，原样保留。"
            "corrected_markdown 必须保留成品中的 `> [!tip] 补充` 块、表格、Mermaid 图和 `> [!warning] 未核实` 块，"
            "只改需要纠正的句子。"
        )
        user_prompt = json.dumps(payload, ensure_ascii=False)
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
            return QualityReview.from_dict(_extract_json(raw))
        except (OrganizerError, ModelReplyError):
            retry_raw = await self._complete(
                [
                    {
                        "role": "system",
                        "content": (
                            system_prompt
                            + "上一次响应无法解析。这是唯一一次格式重试；请重新完成复核，"
                            "并且只返回一个语法完整的 JSON 对象，不要添加解释或代码围栏。"
                        ),
                    },
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=max_tokens,
                usage=usage,
            )
            try:
                return QualityReview.from_dict(_extract_json(retry_raw))
            except (OrganizerError, ModelReplyError) as exc:
                raise QualityGateError("语义复核没有返回有效 JSON", usage=usage) from exc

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
        some models reject the parameter; when the 400 names the output-token limit,
        the budget is lowered first and thinking stays on. A length stop below the format cap
        repeats at a larger budget. An HTTP 400 on a budget above the 8_000 floor
        repeats at the provider's stated limit or 8_000, since the estimated
        caps may exceed the model's real one; after that call a length stop is
        final. So one call is at most 3 requests, 4 with thinking on.
        Every billed response, including a rejected one, joins ``usage`` once.
        """
        request_format = request_format_of(self.client)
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
                    limit_retry and max_tokens and _OUTPUT_LIMIT_ERROR.search(str(exc))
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
                    retry_at = lowered_output_tokens(max_tokens, str(exc))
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
            return analysis_from_response(_extract_json(text))
        except OrganizerError as exc:
            raise AnalysisParseError(str(exc), text) from exc
        except ModelReplyError as exc:
            raise AnalysisParseError("分析 JSON 无法解析", text) from exc
