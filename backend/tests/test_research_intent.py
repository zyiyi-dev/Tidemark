"""Research requests survive interruption without re-authorizing external work."""

import asyncio
from pathlib import Path

import pytest

from app import main, pipeline
from app.checkpoints import JobCheckpointStore
from app.models import Analysis, ContentUnit, OrganizedNote, TranscriptionResult, Usage
from app.pipeline import JobManager
from tests.fakes import VALID_NOTE, StageClient, make_database, seed_job

TEXT = "这是一段用于验证恢复逻辑的合成字幕，太阳系中的行星数量是八颗。"


def _open(tmp_path: Path, monkeypatch) -> JobManager:
    vault = tmp_path / "vault"
    (vault / "待归类").mkdir(parents=True, exist_ok=True)
    manager = JobManager(make_database(tmp_path), tmp_path / "jobs", vault)
    monkeypatch.setattr(main, "manager", manager)
    return manager


def _seed(manager, *, provider="bailian", draft=False):
    work = manager.jobs_root / "a"
    work.mkdir(parents=True)
    seed_job(manager.db, "a", "https://v.douyin.com/a/", str(work))
    state = {"status": "paused", "provider": provider, "search_count": 2}
    details = {"note_language": "zh", "research_state": state}
    if draft:
        details["research_refresh"] = True
    manager.db.update_job(
        "a", status="awaiting_confirmation" if draft else "needs_action",
        search_count=2, details_json=details,
    )
    store = JobCheckpointStore(manager.jobs_root, work)
    analysis = Analysis(
        "测试文章", "待归类", "知识讲解",
        content_units=[ContentUnit("u1", "claim", TEXT, source_segment_ids=["s1"], verification_required=True)],
        verification_queries=[{"query": "行星数量", "reason": "事实核对", "unit_ids": ["u1"], "source_text": TEXT}],
    )
    usage = Usage(search_rounds=2, research_state=state)
    store.save_transcription(TranscriptionResult.from_text(TEXT))
    store.save_research(TEXT, analysis, [], usage)
    if draft:
        store.save_organized(OrganizedNote("测试文章", "待归类", VALID_NOTE), usage, analysis)
    return store


async def _finish(provider="bailian"):
    return await main.research_job("a", main.ResearchActionRequest(action="finish", provider=provider))


async def _reach_waiting_stage(manager, provider):
    events = manager.broker.subscribe()
    try:
        await _finish(provider)
        async with asyncio.timeout(5):
            while True:
                event = await events.get()
                if event["job"]["stage"]["code"] == "stage.waiting_organize":
                    return
    finally:
        manager.broker.unsubscribe(events)


@pytest.mark.parametrize("provider", ["bailian", "firecrawl"])
@pytest.mark.parametrize("draft", [False, True])
async def test_finish_survives_shutdown_before_organizer_and_allows_deliberate_refresh(
    tmp_path: Path, monkeypatch, provider, draft
) -> None:
    manager = _open(tmp_path, monkeypatch)
    store = _seed(manager, provider=provider, draft=draft)
    client = StageClient(render=VALID_NOTE, planner={"action": "stop", "stop_reason": "明确要求的新一轮"})
    monkeypatch.setattr(pipeline, "DashScopeClient", lambda *_args, **_kwargs: client)
    manager.stages.organize = asyncio.Semaphore(0)
    async with main.app.router.lifespan_context(main.app):
        await _reach_waiting_stage(manager, provider)
        assert not client.calls
    restarted = _open(tmp_path, monkeypatch)
    async with main.app.router.lifespan_context(main.app):
        await asyncio.wait_for(restarted.queue.join(), 5)
        row = restarted.db.get_job("a")
        assert row["status"] == "awaiting_confirmation"
        assert row["details"]["research_state"]["status"] == "stopped"
        assert row["details"]["research_state"]["provider"] == provider
        assert row["search_count"] == 2
        assert "research_request" not in row["details"]
        assert store.load_research(TEXT)[2].research_state["status"] == "stopped"
        assert "正文内容" in (await main.get_job_draft("a"))["markdown"]
        assert client.calls == ([] if draft else ["render"])

        # This new, explicit action must not inherit the stop from either checkpoint.
        await main.research_job("a", main.ResearchActionRequest(action="refresh", provider="bailian"))
        await asyncio.wait_for(restarted.research.tasks["a"], 5)
        assert client.calls.count("planner") == 1
        assert restarted.db.get_job("a")["details"]["research_state"]["provider"] == "bailian"


async def test_live_finish_survives_a_failed_stop_checkpoint_and_progress_from_an_old_snapshot(
    tmp_path: Path, monkeypatch
) -> None:
    manager = _open(tmp_path, monkeypatch)
    _seed(manager)
    started = asyncio.Event()

    class BlockingPlanner(StageClient):
        async def generate(self, messages, **kwargs):
            if self.stage_of(messages, kwargs) == "planner":
                self.calls.append("planner")
                started.set()
                await asyncio.Event().wait()
            return await super().generate(messages, **kwargs)

    client = BlockingPlanner(render=VALID_NOTE)
    monkeypatch.setattr(pipeline, "DashScopeClient", lambda *_args, **_kwargs: client)
    save = JobCheckpointStore.save_research

    def interrupt(self, transcript, analysis, evidence, usage):
        if usage.research_state.get("status") == "stopped":
            raise OSError("simulated stop checkpoint failure")
        return save(self, transcript, analysis, evidence, usage)

    with monkeypatch.context() as crash:
        crash.setattr(JobCheckpointStore, "save_research", interrupt)
        async with main.app.router.lifespan_context(main.app):
            await main.retry_job("a")
            await asyncio.wait_for(started.wait(), 5)
            await _finish()
            await asyncio.wait_for(manager.queue.join(), 5)
            failed = manager.db.get_job("a")
            assert failed["status"] == "failed"
            assert failed["details"]["research_request"] == {"provider": "bailian", "force_finish": True}
    assert client.calls == ["planner"]
    restarted = _open(tmp_path, monkeypatch)
    async with main.app.router.lifespan_context(main.app):
        await main.retry_job("a")
        await asyncio.wait_for(restarted.queue.join(), 5)
        row = restarted.db.get_job("a")
        assert row["status"] == "awaiting_confirmation"
        assert row["details"]["research_state"]["status"] == "stopped"
        assert "research_request" not in row["details"]
        assert client.calls == ["planner", "render"]


async def test_finish_losing_the_database_claim_never_wakes_the_wrong_planner(
    tmp_path: Path, monkeypatch
) -> None:
    from app.organizer_research import ResearchControl

    manager = _open(tmp_path, monkeypatch)
    _seed(manager)
    manager.db.update_job("a", status="verifying")
    control = manager.research.controls["a"] = ResearchControl(provider="bailian")
    monkeypatch.setattr(manager.db, "update_job_if_status", lambda *_args, **_kwargs: None)
    with pytest.raises(main.HTTPException) as conflict:
        await _finish()
    assert conflict.value.status_code == 409
    assert not control.finish_requested.is_set()
    assert "research_request" not in manager.db.get_job("a")["details"]


async def test_retry_after_saved_draft_before_database_ack_reuses_the_paid_render(
    tmp_path: Path, monkeypatch
) -> None:
    manager = _open(tmp_path, monkeypatch)
    store = _seed(manager)
    client = StageClient(render=VALID_NOTE)
    monkeypatch.setattr(pipeline, "DashScopeClient", lambda *_args, **_kwargs: client)
    save = JobCheckpointStore.save_organized

    def interrupt(self, *args):
        save(self, *args)
        raise OSError("interrupted after durable draft")

    with monkeypatch.context() as crash:
        crash.setattr(JobCheckpointStore, "save_organized", interrupt)
        async with main.app.router.lifespan_context(main.app):
            await _finish()
            await asyncio.wait_for(manager.queue.join(), 5)
            failed = manager.db.get_job("a")
            assert failed["status"] == "failed"
            assert failed["details"]["research_request"]["force_finish"] is True
            assert store.load_organized()[1].research_state["status"] == "stopped"
            assert client.calls == ["render"]
    restarted = _open(tmp_path, monkeypatch)
    async with main.app.router.lifespan_context(main.app):
        await main.retry_job("a")
        await asyncio.wait_for(restarted.queue.join(), 5)
        ready = restarted.db.get_job("a")
        assert ready["status"] == "awaiting_confirmation"
        assert "research_request" not in ready["details"]
        assert client.calls == ["render"]
