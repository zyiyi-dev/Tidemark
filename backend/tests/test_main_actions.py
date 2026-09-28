import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.requests import Request

from app import main
from app.database import Database
from app.pipeline import EventBroker
from app.vault import FileCollisionError
from tests.fakes import make_database, seed_job, workspace_manifest


@pytest.mark.asyncio
async def test_list_jobs_forwards_current_and_history_views(monkeypatch) -> None:
    requested_views: list[str] = []

    def list_jobs(*, view: str):
        requested_views.append(view)
        return [{"id": view}]

    monkeypatch.setattr(main.db, "list_jobs", list_jobs)
    monkeypatch.setattr(main, "manager", SimpleNamespace(broker=EventBroker()))

    assert await main.list_jobs() == {"jobs": [{"id": "current"}], "revision": 0}
    assert await main.list_jobs("history") == {"jobs": [{"id": "history"}], "revision": 0}
    assert requested_views == ["current", "history"]


@pytest.mark.asyncio
async def test_list_jobs_revision_is_sampled_before_the_read(monkeypatch) -> None:
    broker = EventBroker()
    broker.revision = 7

    def list_jobs(*, view: str):
        # An event published while the rows are read is not covered by the reply.
        broker.revision += 1
        return [{"id": "job"}]

    monkeypatch.setattr(main.db, "list_jobs", list_jobs)
    monkeypatch.setattr(main, "manager", SimpleNamespace(broker=broker))

    assert await main.list_jobs() == {"jobs": [{"id": "job"}], "revision": 7}


@pytest.mark.asyncio
async def test_list_jobs_rejects_unknown_view() -> None:
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/jobs?view=unknown")

    assert response.status_code == 422


class ActionManager:
    broker = EventBroker()
    cleanup = property(lambda self: self)

    async def cancel(self, job_id: str):
        if job_id == "missing":
            raise KeyError(job_id)
        if job_id == "running":
            raise ValueError("只有排队任务可取消")
        return {"id": job_id, "status": "cancelled"}

    async def cleanup_failed(self, job_id: str):
        if job_id == "success":
            raise ValueError("成功任务不可手动清理")
        return {"id": job_id, "details": {"temp_cleaned": True}}

    async def draft(self, job_id: str):
        if job_id == "missing":
            raise KeyError(job_id)
        if job_id == "running":
            raise ValueError("任务当前没有待确认草稿")
        return {
            "title": "草稿标题",
            "category": "Java",
            "unresolved": ["待核实"],
            "markdown": "# 草稿标题\n",
            "target_path": "/vault/Java/草稿标题.md",
        }

    async def commit(self, job_id: str, title=None, category=None):
        if job_id == "missing":
            raise KeyError(job_id)
        if job_id == "collision":
            raise FileCollisionError("同名笔记已存在且内容不同")
        if job_id == "running":
            raise ValueError("只能确认待写入的草稿")
        return {"id": job_id, "status": "succeeded", "title": title, "category": category}

    async def discard(self, job_id: str):
        if job_id == "missing":
            raise KeyError(job_id)
        if job_id == "running":
            raise ValueError("只能放弃待确认草稿")
        return {"id": job_id, "status": "cancelled", "stage": "已放弃草稿"}


@pytest.mark.asyncio
async def test_cancel_and_cleanup_actions_map_expected_errors(monkeypatch) -> None:
    monkeypatch.setattr(main, "manager", ActionManager())
    assert (await main.cancel_job("queued"))["status"] == "cancelled"
    assert (await main.cleanup_job_temp("failed"))["details"]["temp_cleaned"] is True

    with pytest.raises(HTTPException) as missing:
        await main.cancel_job("missing")
    assert missing.value.status_code == 404

    with pytest.raises(HTTPException) as conflict:
        await main.cancel_job("running")
    assert conflict.value.status_code == 409


@pytest.mark.asyncio
async def test_draft_commit_discard_actions_map_expected_errors(monkeypatch) -> None:
    monkeypatch.setattr(main, "manager", ActionManager())
    draft = await main.get_job_draft("ready")
    assert draft["title"] == "草稿标题"
    assert draft["markdown"].startswith("# 草稿标题")

    committed = await main.commit_job_draft(
        "ready", main.DraftCommitRequest(title="新标题", category="Java")
    )
    assert committed["status"] == "succeeded"
    assert committed["title"] == "新标题"

    discarded = await main.discard_job_draft("ready")
    assert discarded["status"] == "cancelled"
    assert discarded["stage"] == "已放弃草稿"

    with pytest.raises(HTTPException) as missing:
        await main.get_job_draft("missing")
    assert missing.value.status_code == 404

    with pytest.raises(HTTPException) as not_draft:
        await main.commit_job_draft("running")
    assert not_draft.value.status_code == 409

    with pytest.raises(HTTPException) as collision:
        await main.commit_job_draft("collision")
    assert collision.value.status_code == 409
    assert "同名笔记" in collision.value.detail


@pytest.mark.asyncio
async def test_reveal_returns_a_vault_relative_locator_without_opening_apps(tmp_path: Path, monkeypatch) -> None:
    vault = tmp_path / "vault"
    note = vault / "分类" / "note.md"
    note.parent.mkdir(parents=True)
    note.write_text("# note\n", encoding="utf-8")
    monkeypatch.setattr(main, "settings", SimpleNamespace(vault_path=vault))
    monkeypatch.setattr(main.db, "get_job", lambda _job_id: {"status": "succeeded", "final_path": str(note)})

    assert await main.reveal_job_note("done") == {
        "vault_name": "vault",
        "relative_path": "分类/note.md",
        "absolute_path": str(note.resolve()),
    }


@pytest.mark.asyncio
async def test_reveal_duplicate_winner_not_succeeded_returns_409(monkeypatch) -> None:
    jobs = {
        "dup": {"status": "cancelled", "details": {"duplicate_of": "winner"}},
        "winner": {"status": "failed", "final_path": ""},
    }
    monkeypatch.setattr(main.db, "get_job", lambda job_id: jobs[job_id])

    with pytest.raises(HTTPException) as conflict:
        await main.reveal_job_note("dup")
    assert conflict.value.status_code == 409


@pytest.mark.asyncio
async def test_reveal_duplicate_winner_missing_returns_409(monkeypatch) -> None:
    def get_job(job_id: str):
        if job_id == "dup":
            return {"status": "cancelled", "details": {"duplicate_of": "winner"}}
        raise KeyError(job_id)

    monkeypatch.setattr(main.db, "get_job", get_job)

    with pytest.raises(HTTPException) as conflict:
        await main.reveal_job_note("dup")
    assert conflict.value.status_code == 409


@pytest.mark.asyncio
async def test_reveal_user_cancelled_without_duplicate_returns_409(monkeypatch) -> None:
    monkeypatch.setattr(
        main.db, "get_job", lambda _job_id: {"status": "cancelled", "details": {}}
    )

    with pytest.raises(HTTPException) as conflict:
        await main.reveal_job_note("cancelled")
    assert conflict.value.status_code == 409


@pytest.mark.asyncio
async def test_reveal_returns_409_without_scanning_when_recorded_note_is_missing(
    tmp_path: Path, monkeypatch
) -> None:
    stale = tmp_path / "gone.md"
    jobs = {
        "done": {
            "status": "succeeded",
            "final_path": str(stale),
            "canonical_url": "https://www.douyin.com/video/123",
        },
    }
    monkeypatch.setattr(main.db, "get_job", lambda job_id: jobs[job_id])
    with pytest.raises(HTTPException) as conflict:
        await main.reveal_job_note("done")
    assert conflict.value.status_code == 409


@pytest.mark.asyncio
async def test_cross_origin_post_is_rejected_but_local_origin_is_allowed() -> None:
    def request(origin: str) -> Request:
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/jobs",
                "headers": [(b"origin", origin.encode())],
            }
        )

    async def call_next(_request: Request):
        return JSONResponse({"ok": True})

    blocked = await main.reject_cross_origin_mutations(
        request("https://malicious.example"), call_next
    )
    allowed = await main.reject_cross_origin_mutations(
        request(f"http://127.0.0.1:{main.settings.port}"), call_next
    )
    assert blocked.status_code == 403
    assert allowed.status_code == 200


@pytest.mark.asyncio
async def test_category_creation_requires_explicit_confirmation_and_updates_manifest(tmp_path: Path, monkeypatch) -> None:
    from app.categories import CategoryRegistry

    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / "待归类").mkdir()
    database = make_database(tmp_path)
    registry = CategoryRegistry(database, vault)
    registry.initialize()
    manifest = tmp_path / "workspace.json"
    manifest.write_text(workspace_manifest("待归类"), encoding="utf-8")
    monkeypatch.setattr(main, "manager", SimpleNamespace(category_registry=registry))
    monkeypatch.setattr(main, "settings", SimpleNamespace(category_manifest_path=manifest))

    result = await main.confirm_category(main.CategoryConfirmationRequest(path="软件工程/交付"))

    assert result["path"] == "软件工程/交付"
    assert (vault / "软件工程/交付").is_dir()
    saved_paths = {item["path"] for item in json.loads(manifest.read_text())["categories"]}
    assert {"软件工程", "软件工程/交付"} <= saved_paths


@pytest.mark.asyncio
async def test_category_creation_allows_explicit_top_level_confirmation_and_updates_manifest(
    tmp_path: Path, monkeypatch
) -> None:
    database, vault, manifest = _confirmed_category_harness(tmp_path, monkeypatch)

    result = await main.confirm_category(
        main.CategoryConfirmationRequest(path="软件工程", reason="用户确认")
    )

    assert result["path"] == "软件工程"
    assert result["parent_path"] == ""
    assert (vault / "软件工程").is_dir()
    categories = {
        item["path"]: item
        for item in json.loads(manifest.read_text(encoding="utf-8"))["categories"]
    }
    assert categories["软件工程"]["parent_path"] == ""
    assert database.get_category("软件工程").status == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe_path", ["Clippings", ".trash", ".git", ".隐藏"])
async def test_category_confirmation_rejects_dangerous_top_level_paths(
    tmp_path: Path, monkeypatch, unsafe_path: str
) -> None:
    _database, vault, manifest = _confirmed_category_harness(tmp_path, monkeypatch)
    before = manifest.read_text(encoding="utf-8")

    with pytest.raises(HTTPException) as exc_info:
        await main.confirm_category(
            main.CategoryConfirmationRequest(path=unsafe_path, reason="对抗路径")
        )

    assert exc_info.value.status_code == 409
    assert not (vault / unsafe_path).exists()
    assert manifest.read_text(encoding="utf-8") == before


@pytest.mark.asyncio
async def test_concurrent_category_confirmations_keep_database_and_manifest_in_sync(
    tmp_path: Path, monkeypatch
) -> None:
    from app.categories import CategoryRegistry

    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / "待归类").mkdir()
    database = make_database(tmp_path)
    registry = CategoryRegistry(database, vault)
    registry.initialize()
    manifest = tmp_path / "workspace.json"
    manifest.write_text(workspace_manifest("待归类"), encoding="utf-8")
    monkeypatch.setattr(main, "manager", SimpleNamespace(category_registry=registry))
    monkeypatch.setattr(main, "settings", SimpleNamespace(category_manifest_path=manifest))

    paths = {"工程/交付", "设计/交互"}
    results = await asyncio.gather(
        *(main.confirm_category(main.CategoryConfirmationRequest(path=path)) for path in paths)
    )

    assert {result["path"] for result in results} == paths
    assert paths <= {item["path"] for item in json.loads(manifest.read_text())["categories"]}
    assert all(database.get_category(path).status == "active" for path in paths)


@pytest.mark.asyncio
async def test_workspace_reconcile_returns_authoritative_categories_and_status(
    tmp_path: Path, monkeypatch
) -> None:
    vault = tmp_path / "vault"
    (vault / "待归类").mkdir(parents=True)
    (vault / "技术" / "人工智能" / "模型").mkdir(parents=True)
    manifest = tmp_path / "workspace.json"
    manifest.write_text(
        workspace_manifest("待归类"),
        encoding="utf-8",
    )
    database = make_database(tmp_path)
    broker = EventBroker()
    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(main, "manager", SimpleNamespace(broker=broker))
    monkeypatch.setattr(
        main,
        "settings",
        SimpleNamespace(
            category_manifest_path=manifest,
            vault_path=vault,
            vault_index_enabled=False,
        ),
    )

    result = await main.reconcile_workspace()
    assert result["state"] == "idle"
    assert "技术/人工智能/模型" in {item["path"] for item in result["categories"]}
    assert result["directory_sync_at"]
    assert result["index_sync_at"] == ""


def _confirmed_category_harness(tmp_path: Path, monkeypatch):
    from app.categories import CategoryRegistry
    from app.pipeline import EventBroker
    from app.vault import VaultWriter

    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / "待归类").mkdir()
    database = make_database(tmp_path)
    registry = CategoryRegistry(database, vault)
    registry.initialize()
    manifest = tmp_path / "workspace.json"
    manifest.write_text(
        workspace_manifest("待归类"),
        encoding="utf-8",
    )
    broker = EventBroker()
    monkeypatch.setattr(
        main,
        "manager",
        SimpleNamespace(
            category_registry=registry,
            broker=broker,
            writer=VaultWriter(vault, category_registry=registry),
        ),
    )
    monkeypatch.setattr(
        main,
        "settings",
        SimpleNamespace(
            category_manifest_path=manifest, vault_path=vault, vault_index_enabled=False
        ),
    )
    monkeypatch.setattr(main, "db", database)
    return database, vault, manifest


def _succeeded_job(database: Database, job_id: str, note, *, author="Alice", video_id="vid123", details=None):
    seed_job(database, job_id, "https://v.douyin.com/example", str(note.parent / job_id))
    database.update_job(
        job_id,
        status="succeeded",
        stage="已完成（含质量提示）",
        author=author,
        video_id=video_id,
        final_path=str(note),
        target_path=str(note),
        details_json=details or {"category": "待归类", "category_candidate": "软件工程/交付"},
    )
    return database.get_job(job_id)


@pytest.mark.asyncio
async def test_confirm_category_without_job_id_does_not_move_existing_note(
    tmp_path: Path, monkeypatch
) -> None:
    database, vault, _manifest = _confirmed_category_harness(tmp_path, monkeypatch)
    note = vault / "待归类" / "测试.md"
    note.write_text("# 本条\n", encoding="utf-8")
    neighbor = vault / "待归类" / "旁注.md"
    neighbor.write_text("# 旁注\n", encoding="utf-8")
    _succeeded_job(database, "job-1", note)

    result = await main.confirm_category(main.CategoryConfirmationRequest(path="软件工程/交付"))

    assert result["path"] == "软件工程/交付"
    assert "job" not in result
    assert note.read_text(encoding="utf-8") == "# 本条\n"
    assert neighbor.read_text(encoding="utf-8") == "# 旁注\n"
    assert database.get_job("job-1")["final_path"] == str(note)


@pytest.mark.asyncio
async def test_confirm_category_moves_current_bytes_and_updates_paths(tmp_path, monkeypatch):
    database, vault, manifest = _confirmed_category_harness(tmp_path, monkeypatch)
    note = vault / "待归类" / "测试.md"
    content = "# 用户后来编辑的内容\n"
    note.write_text(content, encoding="utf-8")
    _succeeded_job(database, "job-1", note)
    result = await main.confirm_category(main.CategoryConfirmationRequest(path="软件工程/交付", job_id="job-1"))
    target = vault / "软件工程/交付/测试.md"
    assert not note.exists()
    assert target.read_text(encoding="utf-8") == content
    assert result["job"]["final_path"] == str(target)
    assert result["job"]["target_path"] == str(target)
    assert result["job"]["final_relative_path"] == "软件工程/交付/测试.md"
    assert result["job"]["details"]["category"] == "软件工程/交付"
    result = await main.confirm_category(main.CategoryConfirmationRequest(
        path="待归类", job_id="job-1", create_new=False))
    assert note.read_text(encoding="utf-8") == content
    assert not target.exists()
    assert result["job"]["final_path"] == str(note)


@pytest.mark.asyncio
async def test_move_cancelled_request_finishes_before_releasing_lock(tmp_path, monkeypatch):
    import asyncio
    import threading
    database, vault, _ = _confirmed_category_harness(tmp_path, monkeypatch)
    note = vault / "待归类/测试.md"
    note.write_text("current bytes")
    _succeeded_job(database, "job-1", note)
    entered, release = threading.Event(), threading.Event()
    original = main._confirm_and_move
    def delayed(payload):
        entered.set()
        assert release.wait(5)
        return original(payload)
    monkeypatch.setattr(main, "_confirm_and_move", delayed)
    task = asyncio.create_task(main.confirm_category(main.CategoryConfirmationRequest(
        path="软件工程/交付", job_id="job-1")))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert main._sync_lock.locked()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    path = Path(database.get_job("job-1")["final_path"])
    assert path.read_text() == "current bytes"
    assert path != note and not note.exists()
    assert not main._sync_lock.locked()


@pytest.mark.asyncio
async def test_move_index_failure_does_not_undo_file_or_job(tmp_path, monkeypatch):
    database, vault, _ = _confirmed_category_harness(tmp_path, monkeypatch)
    note = vault / "待归类/测试.md"
    note.write_text("keep")
    _succeeded_job(database, "job-1", note)
    main.settings.vault_index_enabled = True
    main.settings.vault_index_path = tmp_path / "index.sqlite3"
    def broken(*args):
        raise OSError("index unavailable")
    monkeypatch.setattr(main, "VaultIndex", broken)
    result = await main.confirm_category(main.CategoryConfirmationRequest(
        path="软件工程/交付", job_id="job-1"))
    assert result["index_sync_needed"]
    assert Path(result["job"]["final_path"]).read_text() == "keep"
    assert not note.exists()


@pytest.mark.asyncio
async def test_confirm_category_rejects_unusable_job_before_moving(
    tmp_path: Path, monkeypatch
) -> None:
    database, vault, _manifest = _confirmed_category_harness(tmp_path, monkeypatch)
    note = vault / "待归类" / "测试.md"
    note.write_text("# 本条\n", encoding="utf-8")

    with pytest.raises(HTTPException) as missing:
        await main.confirm_category(
            main.CategoryConfirmationRequest(path="软件工程/交付", job_id="missing")
        )
    assert missing.value.status_code == 404

    seed_job(database, "running", "https://v.douyin.com/running", str(tmp_path / "running"))
    with pytest.raises(HTTPException) as not_done:
        await main.confirm_category(
            main.CategoryConfirmationRequest(path="软件工程/交付", job_id="running")
        )
    assert not_done.value.status_code == 409
    assert not (vault / "软件工程").exists()

    _succeeded_job(database, "gone", note)
    note.unlink()
    with pytest.raises(HTTPException) as missing_note:
        await main.confirm_category(
            main.CategoryConfirmationRequest(path="软件工程/交付", job_id="gone")
        )
    assert missing_note.value.status_code == 409
    assert not (vault / "软件工程" / "交付").exists()


@pytest.mark.asyncio
async def test_acknowledge_warnings_records_review_without_touching_note(
    tmp_path: Path, monkeypatch
) -> None:
    from app.note_format import NoteFormatter

    database, vault, _manifest = _confirmed_category_harness(tmp_path, monkeypatch)
    warning = "公开来源与视频说法不一致：这项事实"
    markdown = NoteFormatter.insert_quality_warning(
        "# 标题\n\n> [!abstract] 核心摘要\n> 结论\n> - 一\n> - 二\n> - 三\n\n## 正文\n\n其余内容保持不变。\n",
        [warning],
    )
    assert "[!warning] 质量提示" in markdown
    note = vault / "待归类" / "测试.md"
    note.write_text(markdown, encoding="utf-8")
    neighbor = vault / "待归类" / "旁注.md"
    neighbor.write_text("# 旁注不得改\n", encoding="utf-8")
    _succeeded_job(
        database,
        "job-1",
        note,
        details={
            "category": "待归类",
            "unresolved": [warning],
        },
    )

    result = await main.acknowledge_job_warnings("job-1")
    updated = note.read_text(encoding="utf-8")

    assert result["details"]["warnings_acknowledged"] is True
    assert result["details"]["unresolved"] == [warning]
    assert updated == markdown
    assert "其余内容保持不变。" in updated
    assert "[!warning]" in updated
    assert neighbor.read_text(encoding="utf-8") == "# 旁注不得改\n"


@pytest.mark.asyncio
async def test_acknowledge_warnings_is_ok_when_note_has_no_warning_block(
    tmp_path: Path, monkeypatch
) -> None:
    database, vault, _manifest = _confirmed_category_harness(tmp_path, monkeypatch)
    note = vault / "待归类" / "测试.md"
    original = "# 标题\n\n没有质量提示。\n"
    note.write_text(original, encoding="utf-8")
    _succeeded_job(database, "job-1", note, details={"category": "待归类", "unresolved": []})

    result = await main.acknowledge_job_warnings("job-1")

    assert result["details"]["unresolved"] == []
    assert note.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_acknowledge_warnings_rejects_unusable_jobs(
    tmp_path: Path, monkeypatch
) -> None:
    database, vault, _manifest = _confirmed_category_harness(tmp_path, monkeypatch)
    note = vault / "待归类" / "测试.md"
    note.write_text("# 本条\n", encoding="utf-8")

    with pytest.raises(HTTPException) as missing:
        await main.acknowledge_job_warnings("missing")
    assert missing.value.status_code == 404

    seed_job(database, "running", "https://v.douyin.com/running", str(tmp_path / "running"))
    with pytest.raises(HTTPException) as not_done:
        await main.acknowledge_job_warnings("running")
    assert not_done.value.status_code == 409

    _succeeded_job(database, "gone", note)
    note.unlink()
    with pytest.raises(HTTPException) as missing_note:
        await main.acknowledge_job_warnings("gone")
    assert missing_note.value.status_code == 409


def _disconnected_events_request() -> Request:
    request = Request({"type": "http", "method": "GET", "path": "/api/events"})

    async def disconnected() -> bool:
        return True

    request.is_disconnected = disconnected
    return request


def _connected_events_request() -> Request:
    request = Request({"type": "http", "method": "GET", "path": "/api/events"})

    async def connected() -> bool:
        return False

    request.is_disconnected = connected
    return request


def _parse_job_event(chunk: str) -> dict:
    assert chunk.startswith("event: job\ndata: ")
    return json.loads(chunk.split("data: ", 1)[1])


def _parse_snapshot_event(chunk: str) -> dict:
    assert chunk.startswith("event: snapshot\ndata: ")
    payload = json.loads(chunk.split("data: ", 1)[1])
    assert payload["type"] == "snapshot"
    assert isinstance(payload.get("jobs"), list)
    return payload


@pytest.mark.asyncio
async def test_events_snapshot_sends_current_jobs_only_to_new_subscriber(
    tmp_path: Path, monkeypatch
) -> None:
    database = make_database(tmp_path)
    seed_job(database, "active", "https://v.douyin.com/active", str(tmp_path / "active"))
    database.update_job("active", status="queued")
    seed_job(database, "done", "https://v.douyin.com/done", str(tmp_path / "done"))
    database.update_job("done", status="succeeded")

    broker = EventBroker()
    monkeypatch.setattr(main, "manager", SimpleNamespace(broker=broker))
    monkeypatch.setattr(main, "db", database)

    other = broker.subscribe()
    response = await main.events(_disconnected_events_request())
    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks[0] == 'event: ready\ndata: {"revision": 0}\n\n'
    snapshot = _parse_snapshot_event(chunks[1])
    assert {job["id"] for job in snapshot["jobs"]} == {"active", "done"}
    # 快照只写给新订阅者，不经过 broker 广播
    with pytest.raises(asyncio.QueueEmpty):
        other.get_nowait()
    # finally 已退订：只剩测试自己的 other 队列
    assert broker.subscribers == {other}


@pytest.mark.asyncio
async def test_events_snapshot_drains_pre_snapshot_queue_events(
    tmp_path: Path, monkeypatch
) -> None:
    database = make_database(tmp_path)
    seed_job(database, "active", "https://v.douyin.com/active", str(tmp_path / "active"))
    database.update_job("active", status="queued")

    broker = EventBroker()
    monkeypatch.setattr(main, "manager", SimpleNamespace(broker=broker))
    monkeypatch.setattr(main, "db", database)

    response = await main.events(_disconnected_events_request())
    iterator = response.body_iterator.__aiter__()
    assert await iterator.__anext__() == 'event: ready\ndata: {"revision": 0}\n\n'

    database.update_job("active", status="downloading", stage="下载中")
    await broker.publish({"type": "job", "job": database.get_job("active")})

    remaining = [chunk async for chunk in iterator]
    snapshots = [
        _parse_snapshot_event(chunk)
        for chunk in remaining
        if chunk.startswith("event: snapshot")
    ]
    assert len(snapshots) == 1
    assert snapshots[0]["jobs"][0]["status"] == "downloading"
    assert not any(chunk.startswith("event: job") for chunk in remaining)
    assert broker.subscribers == set()


@pytest.mark.asyncio
async def test_events_snapshot_delivers_events_published_after_materialization(
    tmp_path: Path, monkeypatch
) -> None:
    database = make_database(tmp_path)
    seed_job(database, "active", "https://v.douyin.com/active", str(tmp_path / "active"))
    database.update_job("active", status="queued")

    broker = EventBroker()
    monkeypatch.setattr(main, "manager", SimpleNamespace(broker=broker))
    monkeypatch.setattr(main, "db", database)

    response = await main.events(_connected_events_request())
    iterator = response.body_iterator.__aiter__()
    assert await iterator.__anext__() == 'event: ready\ndata: {"revision": 0}\n\n'
    # 第二个 chunk 是快照事件，此时快照已物化完毕
    assert _parse_snapshot_event(await iterator.__anext__())["jobs"][0]["status"] == "queued"

    # 快照物化之后发布的终态事件必须按序投递，不能被 drain 丢弃
    database.update_job("active", status="succeeded", stage="已完成", progress=100)
    await broker.publish({"type": "job", "job": database.get_job("active")})

    event = _parse_job_event(await iterator.__anext__())
    assert event["job"]["status"] == "succeeded"

    await iterator.aclose()
    assert broker.subscribers == set()


@pytest.mark.asyncio
async def test_events_published_during_snapshot_query_keep_newer_revision(
    tmp_path: Path, monkeypatch
) -> None:
    database = make_database(tmp_path)
    seed_job(database, "active", "https://v.douyin.com/active", str(tmp_path / "active"))
    database.update_job("active", status="queued")

    broker = EventBroker()
    monkeypatch.setattr(main, "manager", SimpleNamespace(broker=broker))
    monkeypatch.setattr(main, "db", database)

    listing_started = threading.Event()
    listing_release = threading.Event()
    original_list_jobs = database.list_jobs

    def blocked_list_jobs(*, view: str = "current", **kwargs):
        listing_started.set()
        assert listing_release.wait(timeout=2)
        return original_list_jobs(view=view, **kwargs)

    monkeypatch.setattr(database, "list_jobs", blocked_list_jobs)

    response = await main.events(_connected_events_request())
    iterator = response.body_iterator.__aiter__()
    assert await iterator.__anext__() == 'event: ready\ndata: {"revision": 0}\n\n'

    async def publish_while_listing() -> None:
        assert await asyncio.to_thread(listing_started.wait, 2)
        database.update_job("active", status="downloading", stage="下载中")
        await broker.publish({"type": "job", "job": database.get_job("active")})
        listing_release.set()

    publisher = asyncio.create_task(publish_while_listing())
    snapshot = _parse_snapshot_event(
        await asyncio.wait_for(iterator.__anext__(), timeout=3)
    )
    await publisher
    event = _parse_job_event(await iterator.__anext__())
    assert event["revision"] > snapshot["revision"]
    assert event["job"]["status"] == "downloading"

    await iterator.aclose()
    assert broker.subscribers == set()


@pytest.mark.asyncio
async def test_create_jobs_overlong_text_returns_chinese_422(monkeypatch) -> None:
    async def create_jobs(_urls):
        raise AssertionError("超长文本应在校验阶段被拒绝")

    monkeypatch.setattr(main, "manager", SimpleNamespace(create_jobs=create_jobs, broker=EventBroker()))
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/jobs", json={"text": "x" * 30001})

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    assert detail == "提交内容过长，最多 30000 个字符"


@pytest.mark.asyncio
async def test_create_jobs_missing_or_blank_text_returns_chinese_422(monkeypatch) -> None:
    async def create_jobs(_urls):
        raise AssertionError("无有效链接时不应调用 manager")

    monkeypatch.setattr(main, "manager", SimpleNamespace(create_jobs=create_jobs, broker=EventBroker()))
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for body in ({}, {"text": "   "}):
            response = await client.post("/api/jobs", json=body)
            assert response.status_code == 422
            assert response.json()["detail"] == "没有找到有效的抖音公开链接"


@pytest.mark.asyncio
async def test_create_jobs_skips_unparseable_urls(monkeypatch) -> None:
    created: list[list[str]] = []

    async def create_jobs(urls):
        created.append(urls)
        return [{"id": "a"}], [], []

    monkeypatch.setattr(main, "manager", SimpleNamespace(create_jobs=create_jobs, broker=EventBroker()))
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        rejected = await client.post("/api/jobs", json={"text": "https://[douyin.com"})
        mixed = await client.post(
            "/api/jobs", json={"text": "https://[douyin.com https://v.douyin.com/abc"}
        )

    assert rejected.status_code == 422
    assert rejected.json()["detail"] == "没有找到有效的抖音公开链接"
    assert mixed.status_code == 202
    assert created == [["https://v.douyin.com/abc"]]


@pytest.mark.asyncio
async def test_create_jobs_accepts_30000_chars_and_returns_failed_key(monkeypatch) -> None:
    async def create_jobs(_urls):
        return [], [], []

    monkeypatch.setattr(main, "manager", SimpleNamespace(create_jobs=create_jobs, broker=EventBroker()))
    monkeypatch.setattr(main, "extract_douyin_urls", lambda text: ["https://v.douyin.com/abc"])
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/jobs", json={"text": "x" * 30000})

    assert response.status_code == 202
    assert "failed" in response.json()


@pytest.mark.asyncio
async def test_create_jobs_response_includes_jobs_skipped_failed(monkeypatch) -> None:
    async def create_jobs(_urls):
        return (
            [{"id": "a"}],
            [{"url": "u", "reason": "r"}],
            [{"url": "bad", "reason": "x"}],
        )

    monkeypatch.setattr(main, "manager", SimpleNamespace(create_jobs=create_jobs, broker=EventBroker()))
    monkeypatch.setattr(main, "extract_douyin_urls", lambda text: ["https://v.douyin.com/abc"])
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/jobs", json={"text": "https://v.douyin.com/abc"})

    assert response.status_code == 202
    body = response.json()
    assert body["jobs"] == [{"id": "a"}]
    assert body["skipped"] == [{"url": "u", "reason": "r"}]
    assert body["failed"] == [{"url": "bad", "reason": "x"}]


@pytest.mark.asyncio
async def test_create_jobs_all_failed_is_visible_to_unchanged_frontend(monkeypatch) -> None:
    async def create_jobs(_urls):
        return [], [], [{"url": "bad", "reason": "database is locked"}]

    monkeypatch.setattr(main, "manager", SimpleNamespace(create_jobs=create_jobs, broker=EventBroker()))
    monkeypatch.setattr(main, "extract_douyin_urls", lambda text: ["https://v.douyin.com/bad"])
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/jobs", json={"text": "https://v.douyin.com/bad"})

    assert response.status_code == 503
    assert response.json() == {
        "detail": (
            "1 条链接提交失败，未创建新任务；首个错误：database is locked。"
            "输入内容已保留，可再次提交。"
        ),
        "jobs": [],
        "skipped": [],
        "failed": [{"url": "bad", "reason": "database is locked"}],
    }


def _lifespan_manager(events: list[str]):
    class LifespanManager:
        async def start(self) -> None:
            events.append("start")

        async def stop(self) -> None:
            events.append("stop")

    return LifespanManager()


@pytest.mark.asyncio
async def test_lifespan_stops_manager_after_application_yields(monkeypatch) -> None:
    events: list[str] = []

    monkeypatch.setattr(main, "manager", _lifespan_manager(events))
    async with main.lifespan(main.app):
        assert events == ["start"]
    assert events == ["start", "stop"]


@pytest.mark.asyncio
async def test_lifespan_stops_manager_when_application_body_raises(monkeypatch) -> None:
    events: list[str] = []

    monkeypatch.setattr(main, "manager", _lifespan_manager(events))
    with pytest.raises(RuntimeError, match="application failed"):
        async with main.lifespan(main.app):
            raise RuntimeError("application failed")
    assert events == ["start", "stop"]


class DeleteManager:
    cleanup = property(lambda self: self)

    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def delete(self, job_id: str):
        if job_id == "missing":
            raise KeyError(job_id)
        if job_id == "active":
            raise ValueError("任务正在处理，无法删除")
        if job_id == "needs_action":
            raise ValueError("需处理的任务请清理临时文件，不能从工作台删除")
        self.deleted.append(job_id)
        if job_id == "cancelled":
            return {
                "id": job_id,
                "status": "cancelled",
                "deleted_at": "2026-08-15T00:00:00+00:00",
            }
        return {"id": job_id, "status": "succeeded", "deleted_at": "2026-08-15T00:00:00+00:00"}


@pytest.mark.asyncio
async def test_delete_history_record_maps_expected_errors(monkeypatch) -> None:
    manager = DeleteManager()
    monkeypatch.setattr(main, "manager", manager)

    assert (await main.delete_history_record("done"))["job"]["id"] == "done"
    cancelled = await main.delete_history_record("cancelled")
    assert cancelled["job"]["status"] == "cancelled"
    assert manager.deleted == ["done", "cancelled"]

    with pytest.raises(HTTPException) as missing:
        await main.delete_history_record("missing")
    assert missing.value.status_code == 404
    assert missing.value.detail == "任务不存在"

    with pytest.raises(HTTPException) as conflict:
        await main.delete_history_record("active")
    assert conflict.value.status_code == 409
    assert conflict.value.detail == "任务正在处理，无法删除"

    with pytest.raises(HTTPException) as failed:
        await main.delete_history_record("needs_action")
    assert failed.value.status_code == 409
    assert failed.value.detail == "需处理的任务请清理临时文件，不能从工作台删除"


@pytest.mark.asyncio
async def test_move_updates_real_index_without_touching_neighbor(tmp_path, monkeypatch):
    import sqlite3
    from app.vault_index import VaultIndex
    database, vault, _ = _confirmed_category_harness(tmp_path, monkeypatch)
    note = vault / "待归类/测试.md"
    neighbor = vault / "待归类/旁注.md"
    note.write_text("# 当前正文\n\n保持内容")
    neighbor.write_text("# 旁注\n\n不能改动")
    _succeeded_job(database, "job-1", note)
    main.settings.vault_index_enabled = True
    main.settings.vault_index_path = tmp_path / "index.sqlite3"
    index = VaultIndex(main.settings.vault_index_path, vault)
    index.sync()
    result = await main.confirm_category(main.CategoryConfirmationRequest(
        path="软件工程/交付", job_id="job-1"))
    with sqlite3.connect(main.settings.vault_index_path) as conn:
        paths = {row[0] for row in conn.execute("SELECT relative_path FROM notes")}
    assert paths == {"软件工程/交付/测试.md", "待归类/旁注.md"}
    assert neighbor.read_text() == "# 旁注\n\n不能改动"
    assert Path(result["job"]["final_path"]).read_text() == "# 当前正文\n\n保持内容"


@pytest.mark.asyncio
@pytest.mark.parametrize("already_clean", [False, True])
async def test_delete_failed_record_cleans_temp_preserves_note_and_hides_record(tmp_path, monkeypatch, already_clean):
    from app.pipeline import JobManager
    work = tmp_path / "jobs" / "failed"
    work.mkdir(parents=True)
    (work / "checkpoint.json").write_text("{}")
    note = tmp_path / "keep.md"
    note.write_bytes(b"existing note\n")
    database = make_database(tmp_path)
    seed_job(database, "failed", "https://v.douyin.com/failed", str(work))
    database.update_job("failed", status="failed", final_path=str(note))
    manager = JobManager(database, jobs_root=tmp_path / "jobs")
    monkeypatch.setattr(main, "manager", manager)
    if already_clean:
        await manager.cleanup.cleanup_failed("failed")
    queue = manager.broker.subscribe()
    try:
        response = await main.delete_history_record("failed")
        assert response["job"]["status"] == "failed"
        assert response["job"]["deleted_at"]
        assert response["job"]["details"]["temp_cleaned"] is True
        assert (await queue.get())["type"] == "reset"
        assert (await main.delete_history_record("failed"))["job"]["deleted_at"] == response["job"]["deleted_at"]
    finally:
        manager.broker.unsubscribe(queue)
    assert not work.exists()
    assert note.read_bytes() == b"existing note\n"
    assert database.list_jobs() == []
    assert database.list_jobs(view="history") == []
    for action in [manager.retry, manager.cleanup.cleanup_failed]:
        with pytest.raises(ValueError):
            await action("failed")
    assert manager.queue.empty()
    assert not work.exists()
    assert database.get_job("failed")["status"] == "failed"
    seed_job(database, "needs-action", "https://v.douyin.com/needs", str(tmp_path / "jobs" / "needs-action"))
    database.update_job("needs-action", status="needs_action")
    with pytest.raises(HTTPException) as rejected:
        await main.delete_history_record("needs-action")
    assert rejected.value.status_code == 409
    assert "需处理" in rejected.value.detail
    assert not database.get_job("needs-action")["deleted_at"]


@pytest.mark.asyncio
async def test_unexpected_index_failure_does_not_leave_sync_status_syncing(
    tmp_path: Path, monkeypatch
) -> None:
    class ExplodingIndex:
        def __init__(self, *_args) -> None:
            pass

        def rebuild(self) -> int:
            raise TypeError("unexpected")

    monkeypatch.setattr(main, "VaultIndex", ExplodingIndex)
    monkeypatch.setattr(main, "manager", SimpleNamespace(broker=EventBroker()))
    monkeypatch.setattr(
        main,
        "settings",
        SimpleNamespace(
            vault_index_enabled=True, vault_index_path=tmp_path / "index.sqlite3", vault_path=tmp_path
        ),
    )
    monkeypatch.setattr(main, "_sync_status", dict(main._sync_status))

    with pytest.raises(TypeError):
        await main.rebuild_vault_index()
    assert main._sync_status["state"] == "failed"
    assert main._sync_status["last_error"] == "unexpected"


@pytest.mark.asyncio
async def test_job_action_replies_carry_revision_sampled_before_the_action(monkeypatch) -> None:
    broker = EventBroker()
    broker.revision = 7

    class PublishingManager:
        # Each action publishes its own event, which the reply does not cover.
        cleanup = property(lambda self: self)

        def __init__(self) -> None:
            self.broker = broker

        async def _publish(self, job: dict) -> dict:
            await broker.publish({"type": "job", "job": job})
            return job

        async def retry(self, job_id: str):
            return await self._publish({"id": job_id, "status": "queued"})

        async def cancel(self, job_id: str):
            return await self._publish({"id": job_id, "status": "cancelled"})

        async def cleanup_failed(self, job_id: str):
            return await self._publish({"id": job_id, "status": "failed"})

        async def research_action(self, job_id: str, action: str, provider: str | None):
            return await self._publish({"id": job_id, "status": "verifying"})

        async def create_jobs(self, urls):
            return [await self._publish({"id": "new", "status": "queued"})], [], []

    monkeypatch.setattr(main, "manager", PublishingManager())
    assert await main.retry_job("job") == {"id": "job", "status": "queued", "revision": 7}
    assert (await main.cancel_job("job"))["revision"] == 8
    assert (await main.cleanup_job_temp("job"))["revision"] == 9
    research = await main.research_job("job", main.ResearchActionRequest(action="refresh"))
    assert research == {"id": "job", "status": "verifying", "revision": 10}
    created = await main.create_jobs(main.CreateJobsRequest(text="https://v.douyin.com/abc/"))
    assert created["revision"] == 11 and created["jobs"] == [{"id": "new", "status": "queued"}]
    assert broker.revision == 12
