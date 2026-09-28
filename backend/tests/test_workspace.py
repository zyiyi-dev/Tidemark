from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
from pathlib import Path
import threading

import pytest

from app.database import Database
from app.workspace import (
    WorkspaceCategory,
    append_confirmed_categories,
    discover_workspace_categories,
    load_workspace_categories,
    reconcile_workspace_manifest,
)
import app.workspace as workspace_module
from tests.fakes import workspace_manifest


def _append_category_process(manifest_path: str, category_path: str, start_event) -> None:
    start_event.wait(timeout=5)
    append_confirmed_categories(
        Path(manifest_path),
        [WorkspaceCategory(category_path, "", f"并发分类 {category_path}")],
    )


@pytest.mark.parametrize("category", [".hidden", ".git", "Clippings"])
def test_workspace_manifest_rejects_unsafe_categories(tmp_path: Path, category: str) -> None:
    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    manifest = tmp_path / "workspace.json"
    manifest.write_text(workspace_manifest(category), encoding="utf-8")
    with pytest.raises(ValueError):
        load_workspace_categories(manifest, vault)


def test_workspace_manifest_skips_unavailable_categories(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / "occupied").write_text("file placeholder", encoding="utf-8")
    manifest = tmp_path / "workspace.json"
    manifest.write_text(
        workspace_manifest("missing", "one/two/three", "occupied"),
        encoding="utf-8",
    )
    assert load_workspace_categories(manifest, vault) == []


@pytest.mark.parametrize("version", [None, 0, 2])
def test_workspace_manifest_rejects_other_schema_versions(tmp_path: Path, version: int | None) -> None:
    vault = tmp_path / "vault"
    (vault / "待归类").mkdir(parents=True)
    manifest = tmp_path / "workspace.json"
    manifest.write_text(json.dumps({"schema_version": version, "categories": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="工作区配置版本无效"):
        load_workspace_categories(manifest, vault)
    with pytest.raises(ValueError, match="工作区配置版本无效"):
        reconcile_workspace_manifest(manifest, vault)


def test_manifest_replace_keeps_complete_json_and_drops_temp_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "workspace.json"
    manifest.write_text(workspace_manifest(), encoding="utf-8")
    append_confirmed_categories(
        manifest,
        [WorkspaceCategory("技术", "", "已有目录")],
    )
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    assert saved["categories"] == [
        {"path": "技术", "parent_path": "", "description": "已有目录"}
    ]
    assert manifest.read_text(encoding="utf-8").endswith("\n")
    assert list(tmp_path.glob(".workspace.json*.tmp")) == []

    def fail_replace(source: str, destination: str) -> None:
        assert source.startswith(str(tmp_path / ".workspace.json."))
        assert source.endswith(".tmp")
        assert Path(source).is_file()
        raise OSError("replace failed")

    monkeypatch.setattr("app.fs_utils.os.replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        append_confirmed_categories(
            manifest,
            [WorkspaceCategory("设计", "", "未写入")],
        )
    assert json.loads(manifest.read_text(encoding="utf-8")) == saved
    assert list(tmp_path.glob(".workspace.json*.tmp")) == []


def test_concurrent_category_confirmations_preserve_both_manifest_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "workspace.json"
    manifest.write_text(workspace_manifest(), encoding="utf-8")
    barrier = threading.Barrier(2)
    original_read_text = Path.read_text
    reads = 0
    reads_lock = threading.Lock()

    def synchronized_manifest_read(path: Path, *args, **kwargs):
        nonlocal reads
        if path == manifest:
            with reads_lock:
                reads += 1
                synchronize = reads <= 2
            if synchronize:
                try:
                    barrier.wait(timeout=0.1)
                except threading.BrokenBarrierError:
                    pass
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", synchronized_manifest_read)
    categories = [
        WorkspaceCategory("工程/交付", "工程", "交付实践"),
        WorkspaceCategory("设计/交互", "设计", "交互设计"),
    ]
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(append_confirmed_categories, manifest, [category]) for category in categories]
        for future in futures:
            future.result()

    payload = json.loads(original_read_text(manifest, encoding="utf-8"))
    assert {item["path"] for item in payload["categories"]} == {category.path for category in categories}
    assert not list(tmp_path.glob(".workspace.json*.tmp"))


def test_category_confirmations_are_serialized_across_processes(tmp_path: Path) -> None:
    manifest = tmp_path / "workspace.json"
    seeds = [
        {"path": f"seed-{index}", "parent_path": "", "description": "seed"}
        for index in range(2_000)
    ]
    manifest.write_text(
        workspace_manifest(*seeds),
        encoding="utf-8",
    )
    context = multiprocessing.get_context("spawn")
    start_event = context.Event()
    new_paths = [f"process-{index}" for index in range(8)]
    processes = [
        context.Process(
            target=_append_category_process,
            args=(str(manifest), category_path, start_event),
        )
        for category_path in new_paths
    ]
    for process in processes:
        process.start()
    start_event.set()
    for process in processes:
        process.join(timeout=10)
        assert process.exitcode == 0

    payload = json.loads(manifest.read_text(encoding="utf-8"))
    saved_paths = {item["path"] for item in payload["categories"]}
    assert set(new_paths) <= saved_paths


def test_workspace_discovery_reuses_deep_directories_and_prunes_manifest(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    deep = vault / "技术" / "人工智能" / "模型" / "推理"
    deep.mkdir(parents=True)
    (vault / "待归类").mkdir()
    paths = {item.path for item in discover_workspace_categories(vault)}
    assert "技术/人工智能/模型/推理" in paths

    manifest = tmp_path / "workspace.json"
    manifest.write_text(
        '{"schema_version":1,"categories":[{"path":"已删除","parent_path":"",'
        '"description":"旧目录"}],"author_categories":{"作者":"已删除"},'
        '"excluded_category_paths":[]}',
        encoding="utf-8",
    )
    reconciled = reconcile_workspace_manifest(manifest, vault)
    assert "已删除" not in {item.path for item in reconciled}
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["author_categories"] == {}


def test_reconcile_skips_directories_the_user_excluded(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    for name in ("待归类", "学习", "私人资料", "新目录"):
        (vault / name).mkdir(parents=True)
    manifest = tmp_path / "workspace.json"
    manifest.write_text(
        # The fallback can never be excluded, even if a manifest says so.
        workspace_manifest("学习", excluded_category_paths=["私人资料", "待归类"]),
        encoding="utf-8",
    )

    reconciled = {item.path for item in reconcile_workspace_manifest(manifest, vault)}

    assert reconciled == {"待归类", "学习", "新目录"}
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert "私人资料" not in {item["path"] for item in payload["categories"]}
    assert payload["excluded_category_paths"] == ["私人资料", "待归类"]

    # Confirming the directory as an output category later lifts the exclusion.
    append_confirmed_categories(manifest, [WorkspaceCategory("私人资料", "", "用户确认")])
    assert "私人资料" in {item.path for item in reconcile_workspace_manifest(manifest, vault)}
    assert json.loads(manifest.read_text(encoding="utf-8"))["excluded_category_paths"] == ["待归类"]


def test_unchanged_category_reconciliation_does_not_update_sqlite_rows(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "待归类").mkdir(parents=True)
    (vault / "技术" / "人工智能").mkdir(parents=True)
    categories = discover_workspace_categories(vault)
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()

    assert database.reconcile_categories(categories) > 0
    with database._connect() as conn:
        before = {
            row["path"]: row["updated_at"]
            for row in conn.execute("SELECT path, updated_at FROM categories")
        }
    assert database.reconcile_categories(categories) == 0
    with database._connect() as conn:
        after = {
            row["path"]: row["updated_at"]
            for row in conn.execute("SELECT path, updated_at FROM categories")
        }
    assert after == before


def test_fullwidth_directory_loads_by_original_bytes_and_worker_seed_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全角普通目录按原字节加载；全角保留名排除后，worker 分类种子仍能启动。"""
    import unicodedata
    from dataclasses import replace

    from app.config import settings
    import app.database as database_module

    vault = tmp_path / "vault"
    (vault / "Ａ").mkdir(parents=True)
    (vault / "Ｃｌｉｐｐｉｎｇｓ").mkdir()
    (vault / "待归类").mkdir()
    discovered = {item.path for item in discover_workspace_categories(vault)}
    assert "Ａ" in discovered
    assert "Ｃｌｉｐｐｉｎｇｓ" not in discovered

    manifest = tmp_path / "workspace.json"
    manifest.write_text(
        workspace_manifest("Ａ", "Ｃｌｉｐｐｉｎｇｓ", "待归类"),
        encoding="utf-8",
    )
    loaded = load_workspace_categories(manifest, vault)
    paths = [item.path for item in loaded]
    assert "Ａ" in paths
    assert "Ｃｌｉｐｐｉｎｇｓ" not in paths
    assert all(unicodedata.normalize("NFKC", path) != "Clippings" for path in paths)

    isolated = replace(settings, category_manifest_path=manifest, vault_path=vault)
    monkeypatch.setattr(database_module, "settings", isolated)
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    stored = {item.path for item in database.list_categories()}
    assert "Ａ" in stored
    assert "Ｃｌｉｐｐｉｎｇｓ" not in stored


@pytest.mark.parametrize("reconcile_first", [True, False])
@pytest.mark.parametrize(("before", "after"), [("Tech", "tech"), ("AI 工具", "AI  工具")])
def test_respelled_category_directory_is_renamed_in_place_and_worker_still_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str, after: str, reconcile_first: bool
) -> None:
    from dataclasses import replace

    from app.config import settings
    import app.database as database_module

    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / "待归类").mkdir()
    (vault / before).mkdir()
    manifest = tmp_path / "workspace.json"
    manifest.write_text(workspace_manifest(), encoding="utf-8")
    monkeypatch.setattr(
        database_module, "settings", replace(settings, category_manifest_path=manifest, vault_path=vault)
    )
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    database.reconcile_categories(reconcile_workspace_manifest(manifest, vault))

    (vault / before).rename(vault / "renaming")
    (vault / "renaming").rename(vault / after)
    discovered = reconcile_workspace_manifest(manifest, vault)
    if reconcile_first:
        database.reconcile_categories(discovered)
    database.initialize()  # next worker launch seeds from the manifest
    database.reconcile_categories(discovered)

    statuses = {item.path: item.status for item in database.list_categories(("active", "retired"))}
    assert statuses[after] == "active"
    assert before not in statuses


def test_whitespace_variant_directories_are_a_configuration_error(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    for name in ("待归类", "AI 工具", "AI  工具"):
        (vault / name).mkdir()

    with pytest.raises(ValueError, match="规范化后重名的目录"):
        discover_workspace_categories(vault)

    manifest = tmp_path / "workspace.json"
    manifest.write_text(
        workspace_manifest("AI 工具", "AI  工具"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="工作区分类重复"):
        load_workspace_categories(manifest, vault)
    assert (vault / "AI 工具").is_dir() and (vault / "AI  工具").is_dir()


def test_directory_scan_failure_is_not_treated_as_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()

    def failing_walk(_root, *, followlinks, onerror):
        assert followlinks is False
        onerror(PermissionError("目录不可读"))
        return iter(())

    monkeypatch.setattr(workspace_module.os, "walk", failing_walk)
    with pytest.raises(PermissionError, match="目录不可读"):
        discover_workspace_categories(vault)
