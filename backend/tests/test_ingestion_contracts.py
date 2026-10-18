"""Draft research actions and their HTTP routes; every external service is a fake."""

import asyncio
from pathlib import Path

import httpx
import pytest

from app import main, pipeline, research_refresh
from app.messages import msg
from app.checkpoints import JobCheckpointStore
from app.database import Database
from app.job_processor import JobProcessor
from app.models import Analysis, ContentUnit, Evidence, OrganizedNote, SearchSource, TranscriptionResult, Usage
from app.note_markdown import load_yaml_mapping, split_frontmatter_block
from app.note_quality_warnings import extract_quality_warnings
from app.organizer_protocols import align_analysis_sources
from app.organizer_research import ResearchControl, ResearchPaused
from app.pipeline import JobManager
from app.runtime_credentials import RuntimeCredentialStore
from tests.fakes import DummyClient, FakeWriter, seed_job, seed_transcript


def _analysis(*queries: str) -> Analysis:
    analysis = Analysis(
        "研究回归", "待归类", "知识讲解",
        content_units=[ContentUnit("u1", "claim", "字幕中的原始事实主张", claim_type="external_fact", verification_required=True)],
        verification_queries=[{"query": query, "reason": "字幕中的外部事实", "unit_ids": ["u1"]} for query in queries],
    )
    align_analysis_sources(analysis, TranscriptionResult.from_text("字幕中的原始事实主张"))
    return analysis


@pytest.mark.asyncio
async def test_search_test_uses_only_the_stdin_injected_key(monkeypatch) -> None:
    from app import search_tools

    keys: list[str] = []

    async def fake_firecrawl_search(api_key: str, query: str, *, limit: int = 4):
        keys.append(api_key)
        return []

    monkeypatch.setattr(search_tools, "firecrawl_search", fake_firecrawl_search)
    monkeypatch.setattr(search_tools, "get_firecrawl_api_key", lambda: "fc-test-saved-0123456789")
    assert (await main.test_search_service(main.SearchTestRequest(provider="firecrawl")))["ok"] is True

    # A Key only reaches the worker through stdin; one in the request body is refused.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
        response = await client.post("/api/search/test", json={"provider": "firecrawl", "api_key": "fc-test-typed-0123456789"})
    assert response.status_code == 422
    assert keys == ["fc-test-saved-0123456789"]


@pytest.mark.asyncio
async def test_research_http_route_forwards_action_and_maps_manager_errors(monkeypatch) -> None:
    calls: list[tuple[str, str, str | None]] = []

    class StubManager:
        broker = pipeline.EventBroker()

        async def research_action(self, job_id: str, action: str, provider: str | None):
            calls.append((job_id, action, provider))
            if job_id == "missing":
                raise KeyError(job_id)
            if job_id == "busy":
                raise ValueError("任务正在处理")
            return {"id": job_id, "status": "awaiting_confirmation"}

    monkeypatch.setattr(main, "manager", StubManager())
    assert (await main.research_job("job-1", main.ResearchActionRequest(action="resume", provider="firecrawl")))["id"] == "job-1"
    assert calls == [("job-1", "resume", "firecrawl")]
    for job_id, code in (("missing", 404), ("busy", 409)):
        with pytest.raises(main.HTTPException) as error:
            await main.research_job(job_id, main.ResearchActionRequest(action="refresh"))
        assert error.value.status_code == code


@pytest.mark.asyncio
async def test_research_action_records_selected_provider_and_rejects_missing_firecrawl_key(tmp_path, monkeypatch) -> None:
    manager, _work_dir = _make_draft_manager(tmp_path, "provider-job")
    manager.db.update_job("provider-job", status="needs_action",
                          details_json={"research_state": {"status": "paused", "provider": "bailian"}})
    store = RuntimeCredentialStore()
    store.configure(api_key="sk-test-abcdefghijklmnopqrstuvwxyz", session_token="s" * 64, firecrawl_api_key="fc-test-0123456789abcdef")
    monkeypatch.setattr(pipeline, "runtime_credentials", store)

    async def fake_retry(identifier: str):
        return manager.db.get_job(identifier)

    monkeypatch.setattr(manager, "retry", fake_retry)
    await manager.research_action("provider-job", "resume", provider="firecrawl")
    assert manager.db.get_job("provider-job")["details"]["research_request"] == {"provider": "firecrawl", "force_finish": False}

    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())
    with pytest.raises(ValueError, match=r"research\.firecrawl_key_required"):
        await manager.research_action("provider-job", "resume", provider="firecrawl")


def test_research_summary_and_findings_expose_only_ui_fields() -> None:
    ui_fields = ("provider", "status", "search_count", "read_count", "elapsed_seconds", "current_query", "stop_reason")
    state = {**{key: key for key in ui_fields}, "actions": ["search"], "query_cache": {"private": {}}, "api_key": "x"}
    assert JobProcessor._research_summary(state) == {key: key for key in ui_fields}

    findings = JobProcessor._research_findings([Evidence(
        "公开查询", "事实", "官方摘要", sources=[SearchSource("官方页面", "https://official.example/page")], status="verified",
        fetched_excerpts=[{"url": "https://official.example/page", "text": "私密正文不应进入 UI 摘要"}],
    )])
    assert findings == [{"query": "公开查询", "status": "verified", "summary": "官方摘要",
                         "sources": [{"title": "官方页面", "url": "https://official.example/page"}]}]


_DRAFT_CONTENT_WARNING = "重要证据局限：关键主张尚未获得原文支持"
_DRAFT_MARKDOWN = (
    "---\n"
    "title: 原始草稿\n"
    "tags: [知识管理, 信息整理, 联网核实]\n"
    "---\n"
    "# 原始草稿\n\n"
    "> [!abstract] 核心摘要\n"
    "> 这是草稿的核心结论。\n"
    "> - 要点一\n"
    "> - 要点二\n"
    "> - 要点三\n\n"
    "## 正文\n\n"
    "原始正文。\n\n"
    "> [!warning] 质量提示\n"
    "> 以下内容仍需人工复核：\n"
    f"> - {_DRAFT_CONTENT_WARNING}\n\n"
    "## 总结\n\n"
    "原始总结。\n"
)


def _configured_runtime_store() -> RuntimeCredentialStore:
    store = RuntimeCredentialStore()
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token="s" * 64,
    )
    return store


def _make_draft_manager(tmp_path: Path, job_id: str) -> tuple[JobManager, Path]:
    vault = tmp_path / "vault"
    (vault / "待归类").mkdir(parents=True)
    jobs_root = tmp_path / "jobs"
    work_dir = jobs_root / job_id
    work_dir.mkdir(parents=True)
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    source_url = f"https://v.douyin.com/{job_id}"
    seed_job(database, job_id, source_url, str(work_dir))
    manager = JobManager(database=database, jobs_root=jobs_root, vault_path=vault)
    manager.writer = FakeWriter(vault / "待归类" / f"{job_id}.md")
    return manager, work_dir


def _seed_draft_checkpoint(
    manager: JobManager,
    work_dir: Path,
    job_id: str,
    *,
    research_state: dict[str, object] | None = None,
) -> None:
    checkpoints = JobCheckpointStore(manager.jobs_root, work_dir, expected_job_id=job_id)
    checkpoints.save_transcription(TranscriptionResult.from_text("字幕中的原始事实主张"))
    checkpoints.save_organized(
        OrganizedNote(
            title="原始草稿",
            category="待归类",
            markdown=_DRAFT_MARKDOWN,
            unresolved=[_DRAFT_CONTENT_WARNING],
        ),
        Usage(research_state=research_state or {}),
        _analysis("恢复核实"),
    )


def _rewrite_draft_checkpoint_body(
    manager: JobManager, work_dir: Path, job_id: str, markdown: str
) -> None:
    checkpoints = JobCheckpointStore(manager.jobs_root, work_dir, expected_job_id=job_id)
    restored = checkpoints.load_organized()
    assert restored is not None
    note, usage, analysis = restored
    note.markdown = markdown
    checkpoints.save_organized(note, usage, analysis)


@pytest.mark.asyncio
async def test_finish_firecrawl_without_key_routes_to_force_finish(tmp_path, monkeypatch) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "finish-no-key")
    _seed_draft_checkpoint(
        manager,
        work_dir,
        "finish-no-key",
        research_state={"provider": "firecrawl", "status": "paused", "search_count": 4},
    )
    manager.db.update_job(
        "finish-no-key",
        status="needs_action",
        details_json={
            "note_language": "zh",
            "research_state": {
                "provider": "firecrawl",
                "status": "paused",
                "search_count": 4,
            }
        },
    )
    no_key = RuntimeCredentialStore()
    no_key.configure(api_key="sk-test-abcdefghijklmnopqrstuvwxyz", session_token="s" * 64)
    monkeypatch.setattr(pipeline, "runtime_credentials", no_key)
    captured: dict[str, object] = {}

    class FakeProcessor:
        def __init__(self, **kwargs) -> None:
            captured["control"] = kwargs["research_control"]

        async def process(self, _job_id: str) -> None:
            captured["processed"] = True

    monkeypatch.setattr(pipeline, "JobProcessor", FakeProcessor)
    queued = await manager.research_action("finish-no-key", "finish", provider="firecrawl")
    assert queued["status"] == "queued"

    await manager._process("finish-no-key")

    control = captured["control"]
    assert isinstance(control, ResearchControl)
    assert control.provider == "firecrawl"
    assert control.force_finish is True
    assert captured["processed"] is True


@pytest.mark.asyncio
async def test_cancelled_refresh_restores_paused_and_keeps_edited_body(tmp_path, monkeypatch) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "refresh-cancel")
    _seed_draft_checkpoint(
        manager,
        work_dir,
        "refresh-cancel",
        research_state={"provider": "bailian", "status": "completed", "search_count": 3},
    )
    edited_body = _DRAFT_MARKDOWN.replace("原始正文。", "取消前用户编辑的正文。")
    _rewrite_draft_checkpoint_body(manager, work_dir, "refresh-cancel", edited_body)
    manager.db.update_job(
        "refresh-cancel",
        status="awaiting_confirmation",
        details_json={
            "note_language": "zh",
            "research_state": {"provider": "bailian", "status": "completed", "search_count": 3}
        },
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())

    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def block_refresh(*_args, **_kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(research_refresh, "research_evidence", block_refresh)
    await manager.research_action("refresh-cancel", "refresh", provider="bailian")
    task = manager.research.tasks["refresh-cancel"]
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    await asyncio.wait_for(cancelled.wait(), timeout=1)

    job = manager.db.get_job("refresh-cancel")
    assert job["status"] == "awaiting_confirmation"
    assert job["stage"] == msg("stage.draft_research_paused").to_dict()
    assert job["details"]["research_state"]["status"] == "paused"
    assert "取消前用户编辑的正文。" in (await manager.draft("refresh-cancel"))["markdown"]
    assert "refresh-cancel" not in manager.research.controls
    assert "refresh-cancel" not in manager.research.tasks
    assert "refresh-cancel" not in manager._inflight


@pytest.mark.asyncio
async def test_queued_refresh_after_restart_routes_to_refresh_without_rerendering_body(
    tmp_path, monkeypatch
) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "refresh-restart")
    _seed_draft_checkpoint(
        manager,
        work_dir,
        "refresh-restart",
        research_state={"provider": "bailian", "status": "paused", "search_count": 5},
    )
    edited_body = _DRAFT_MARKDOWN.replace("原始正文。", "重启后仍保留的用户正文。")
    _rewrite_draft_checkpoint_body(manager, work_dir, "refresh-restart", edited_body)
    manager.db.update_job(
        "refresh-restart",
        status="queued",
        details_json={
            "note_language": "zh",
            "research_refresh": True,
            "research_state": {"provider": "bailian", "status": "paused", "search_count": 5},
        },
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())

    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    calls: list[ResearchControl] = []

    async def finish_refresh(*args, **kwargs):
        calls.append(kwargs["control"])
        usage = args[4]
        usage.research_state["status"] = "completed"

    monkeypatch.setattr(research_refresh, "research_evidence", finish_refresh)
    await manager._process("refresh-restart")

    job = manager.db.get_job("refresh-restart")
    assert len(calls) == 1
    assert calls[0].provider == "bailian"
    assert job["status"] == "awaiting_confirmation"
    assert job["stage"] == msg("stage.draft_reverified").to_dict()
    assert "重启后仍保留的用户正文。" in (await manager.draft("refresh-restart"))["markdown"]


@pytest.mark.asyncio
async def test_cancelled_and_deleted_queued_refresh_is_not_resurrected(tmp_path, monkeypatch) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "refresh-cancelled")
    _seed_draft_checkpoint(
        manager, work_dir, "refresh-cancelled", research_state={"provider": "bailian", "status": "paused"}
    )
    manager.db.update_job(
        "refresh-cancelled",
        status="queued",
        stage=msg("stage.recovering"),
        details_json={
            "note_language": "zh",
            "research_refresh": True,
            "research_state": {"provider": "bailian", "status": "paused"},
        },
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())
    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    calls: list[object] = []

    async def finish_refresh(*args, **_kwargs):
        calls.append(args)
        args[4].research_state["status"] = "completed"

    monkeypatch.setattr(research_refresh, "research_evidence", finish_refresh)
    assert (await manager.cancel("refresh-cancelled"))["status"] == "cancelled"
    await manager.cleanup.delete("refresh-cancelled")
    await manager._process("refresh-cancelled")  # the worker dequeues the id afterwards

    job = manager.db.get_job("refresh-cancelled")
    assert calls == []
    assert job["status"] == "cancelled"
    assert job["deleted_at"]
    _, duplicate = manager.db.create_job_if_available(
        "resubmitted", job["source_url"], str(manager.jobs_root / "resubmitted")
    )
    assert duplicate is None


_PREVIOUS_ROUND = {
    "note_language": "zh",
    "research_state": {
        "provider": "bailian",
        "status": "completed",
        "stop_reason": None,
        "search_count": 3,
        "evidence_count": 2,
    },
    "research_findings": [{"summary": "上一轮证据", "sources": ["https://official.example/old"]}],
}


def _assert_new_round_state(job: dict) -> None:
    assert job["status"] == "verifying"
    details = job["details"]
    assert details["research_state"] == {**_PREVIOUS_ROUND["research_state"], "status": "idle"}
    assert details["research_findings"] == _PREVIOUS_ROUND["research_findings"]


@pytest.mark.asyncio
async def test_refresh_start_persists_active_research_state(tmp_path, monkeypatch) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "refresh-start")
    _seed_draft_checkpoint(manager, work_dir, "refresh-start")
    manager.db.update_job(
        "refresh-start", status="awaiting_confirmation", details_json=_PREVIOUS_ROUND
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())
    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    seen: list[dict] = []

    async def capture(*_args, **_kwargs):
        seen.append(manager.db.get_job("refresh-start"))

    monkeypatch.setattr(research_refresh, "research_evidence", capture)
    started = await manager.research_action("refresh-start", "refresh", provider="bailian")
    await asyncio.wait_for(manager.research.tasks["refresh-start"], timeout=2)

    _assert_new_round_state(started)
    _assert_new_round_state(seen[0])


@pytest.mark.asyncio
async def test_queued_refresh_start_persists_active_research_state(tmp_path, monkeypatch) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "refresh-queued-start")
    _seed_draft_checkpoint(manager, work_dir, "refresh-queued-start")
    manager.db.update_job(
        "refresh-queued-start",
        status="queued",
        details_json={**_PREVIOUS_ROUND, "research_refresh": True},
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())
    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    seen: list[dict] = []

    async def capture(*_args, **_kwargs):
        seen.append(manager.db.get_job("refresh-queued-start"))

    monkeypatch.setattr(research_refresh, "research_evidence", capture)
    await manager._process("refresh-queued-start")

    _assert_new_round_state(seen[0])
    assert seen[0]["stage"] == msg("stage.draft_reverify_recovering").to_dict()


@pytest.mark.asyncio
async def test_refresh_merges_new_sources_preserves_draft_and_rejects_forged_same_host_url(
    tmp_path, monkeypatch
) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "refresh-sources")
    old_url = "https://official.example/old"
    new_url = "https://official.example/new"
    forged_url = "https://official.example/forged"
    _seed_draft_checkpoint(manager, work_dir, "refresh-sources")

    checkpoints = JobCheckpointStore(
        manager.jobs_root, work_dir, expected_job_id="refresh-sources"
    )
    restored = checkpoints.load_organized()
    assert restored is not None
    note, usage, analysis = restored
    note.sources = [SearchSource("旧来源", old_url)]
    note.markdown = note.markdown.replace(
        "原始正文。", f"旧来源支持：[旧来源]({old_url})。原始正文。"
    )
    checkpoints.save_organized(note, usage, analysis)
    manager.db.update_job(
        "refresh-sources",
        status="awaiting_confirmation",
        details_json={
            "note_language": "zh",
            "research_state": {
                "provider": "bailian",
                "status": "completed",
                "search_count": 1,
            }
        },
    )
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())

    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)

    async def refresh_with_new_source(*args, **kwargs):
        saved_usage = args[4]
        saved_usage.research_state["status"] = "completed"
        saved_evidence = [
            Evidence(
                query="恢复核实",
                reason="恢复后的外部事实",
                summary="公开来源支持字幕原句",
                status="verified",
                unit_ids=["u1"],
                sources=[
                    SearchSource("旧来源", old_url),
                    SearchSource("新来源", new_url),
                ],
            )
        ]
        await kwargs["checkpoint"](args[0], saved_evidence, saved_usage)

    monkeypatch.setattr(research_refresh, "research_evidence", refresh_with_new_source)
    await manager.research_action("refresh-sources", "refresh", provider="bailian")
    await asyncio.wait_for(manager.research.tasks["refresh-sources"], timeout=2)

    refreshed = await manager.draft("refresh-sources")
    assert "旧来源支持：[旧来源](https://official.example/old)。原始正文。" in refreshed[
        "markdown"
    ]
    restored_after = checkpoints.load_organized()
    assert restored_after is not None
    refreshed_note, _refreshed_usage, _refreshed_analysis = restored_after
    assert [source.url for source in refreshed_note.sources] == [old_url, new_url]
    assert new_url not in refreshed["markdown"]
    fields = load_yaml_mapping(refreshed["markdown"].split("---", 2)[1])
    assert fields["verification"] == "verified"
    assert any("新来源" in item and "已核实" in item for item in fields["evidence"])

    body = split_frontmatter_block(refreshed["markdown"])[1].strip()
    forged_body = body + f"\n\n伪造引用：[伪造]({forged_url})。"
    with pytest.raises(ValueError, match=r"note\.unlinked_source"):
        await manager.commit("refresh-sources", body=forged_body)

    valid_body = body + f"\n\n新来源补充：[新来源]({new_url})。"
    await manager.commit("refresh-sources", body=valid_body)
    saved = manager.writer.target.read_text(encoding="utf-8")
    saved_fields = load_yaml_mapping(saved.split("---", 2)[1])
    assert saved_fields["verification"] == "verified"
    assert saved_fields["evidence"] == fields["evidence"]
    assert old_url in saved
    assert new_url in saved
    assert forged_url not in saved


@pytest.mark.asyncio
async def test_initial_pause_and_refresh_pause_have_different_job_states(tmp_path, monkeypatch) -> None:
    initial_manager, initial_work = _make_draft_manager(tmp_path / "initial", "initial-pause")
    seed_transcript(initial_work, "字幕中的原始事实主张")

    class InitialPausingOrganizer:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def organize(self, *_args, **_kwargs):
            raise ResearchPaused(
                msg("research.no_progress"),
                {"provider": "bailian", "status": "paused", "stop_reason": msg("research.no_progress").to_dict()},
            )

    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())
    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    monkeypatch.setattr(pipeline, "TranscriptOrganizer", InitialPausingOrganizer)
    await initial_manager._process("initial-pause")

    initial_job = initial_manager.db.get_job("initial-pause")
    assert initial_job["status"] == "needs_action"
    assert initial_job["stage"] == msg("stage.research_paused").to_dict()
    assert initial_job["details"]["research_state"]["status"] == "paused"

    refresh_manager, refresh_work = _make_draft_manager(tmp_path / "refresh", "refresh-pause")
    _seed_draft_checkpoint(
        refresh_manager,
        refresh_work,
        "refresh-pause",
        research_state={"provider": "bailian", "status": "completed", "search_count": 3},
    )
    refresh_manager.db.update_job(
        "refresh-pause",
        status="awaiting_confirmation",
        details_json={
            "note_language": "zh",
            "research_state": {"provider": "bailian", "status": "completed", "search_count": 3}
        },
    )

    async def pause_refresh(*_args, **_kwargs):
        raise ResearchPaused(
            msg("research.repeated_action"),
            {
                "provider": "bailian",
                "status": "paused",
                "stop_reason": msg("research.repeated_action").to_dict(),
                "actions": ["换检索方向"],
            },
        )

    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())
    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    monkeypatch.setattr(research_refresh, "research_evidence", pause_refresh)
    await refresh_manager.research_action("refresh-pause", "refresh", provider="bailian")
    refresh_task = refresh_manager.research.tasks["refresh-pause"]
    await asyncio.wait_for(refresh_task, timeout=2)

    refresh_job = refresh_manager.db.get_job("refresh-pause")
    assert refresh_job["status"] == "awaiting_confirmation"
    assert refresh_job["stage"] == msg("stage.draft_research_paused").to_dict()
    assert refresh_job["details"]["research_state"]["status"] == "paused"


@pytest.mark.asyncio
async def test_deleted_quality_warning_does_not_return_when_old_draft_is_committed(tmp_path) -> None:
    manager, work_dir = _make_draft_manager(tmp_path, "deleted-warning")
    _seed_draft_checkpoint(manager, work_dir, "deleted-warning")
    manager.db.update_job("deleted-warning", status="awaiting_confirmation")

    edited_body = (
        "# 原始草稿\n\n"
        "> [!abstract] 核心摘要\n"
        "> 这是草稿的核心结论。\n"
        "> - 要点一\n"
        "> - 要点二\n"
        "> - 要点三\n\n"
        "## 正文\n\n"
        "用户已经删除质量提示后的正文。\n\n"
        "## 总结\n\n"
        "原始总结。"
    )

    committed = await manager.commit("deleted-warning", body=edited_body)

    saved = manager.writer.target.read_text(encoding="utf-8")
    assert _DRAFT_CONTENT_WARNING not in saved
    assert extract_quality_warnings(saved, language="zh") == []
    assert committed["details"]["unresolved"] == []


async def _refresh(monkeypatch, tmp_path: Path, job_id: str, research):
    manager, work_dir = _make_draft_manager(tmp_path, job_id)
    _seed_draft_checkpoint(manager, work_dir, job_id)
    manager.db.update_job(job_id, status="awaiting_confirmation", input_tokens=11, output_tokens=4, details_json={
        "note_language": "zh",
        "stage_timings": {"refresh": 100, "search": 12},
        "research_state": {"provider": "bailian", "status": "completed"},
    })
    monkeypatch.setattr(pipeline, "runtime_credentials", _configured_runtime_store())
    monkeypatch.setattr(pipeline, "DashScopeClient", DummyClient)
    monkeypatch.setattr(research_refresh, "research_evidence", research)
    await manager.research_action(job_id, "refresh", provider="bailian")
    await manager.research.tasks[job_id]
    return manager.db.get_job(job_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "paused", "error"])
async def test_refresh_replaces_token_totals_and_records_only_this_attempt(tmp_path: Path, monkeypatch, outcome: str) -> None:
    async def research(*args, **kwargs):
        usage = args[4]
        usage.input_tokens, usage.output_tokens = 100, 20
        await kwargs["checkpoint"](args[0], [], usage)
        usage.input_tokens, usage.output_tokens = 105, 21
        if outcome == "paused":
            raise ResearchPaused(msg("research.temporary_failures"), {"status": "paused", "provider": "bailian"})
        if outcome == "error":
            raise RuntimeError("重新核实中断")
        usage.research_state["status"] = "completed"

    job = await _refresh(monkeypatch, tmp_path, "refresh-tokens", research)

    assert job["status"] == "awaiting_confirmation"
    assert (job["input_tokens"], job["output_tokens"]) == (105, 21)
    assert job["details"]["stage_timings"]["search"] == 12
    assert 0 <= job["details"]["stage_timings"]["refresh"] < 30
    assert (job["error"] == msg("error.unexpected", detail="重新核实中断").to_dict()) is (outcome == "error")
