from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from app import database as database_module
from app.config import settings
from app.database import (
    SCHEMA_VERSION,
    SQLITE_BUSY_TIMEOUT_MS,
    Database,
    apply_sqlite_performance_pragmas,
    utc_now,
)
from app.vault_index import VaultIndex
from tests.fakes import make_database, seed_job


def test_new_database_uses_wal_busy_timeout_and_normal_sync(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    with database._connect() as conn:
        journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]
    assert journal == "wal"
    assert timeout == SQLITE_BUSY_TIMEOUT_MS
    assert int(synchronous) == 1


@pytest.mark.parametrize("version", [SCHEMA_VERSION + 1, 99])
def test_initialize_rejects_database_from_other_schema_version(
    tmp_path: Path, version: int
) -> None:
    path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO jobs VALUES ('job-1')")
        conn.execute(f"PRAGMA user_version={version}")
    with pytest.raises(RuntimeError, match="拒绝打开"):
        Database(path).initialize()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT id FROM jobs").fetchall() == [("job-1",)]


def test_database_opens_after_first_start_failed_on_invalid_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "workspace.json"
    monkeypatch.setattr(database_module, "settings", replace(settings, category_manifest_path=manifest))
    manifest.write_text("{", encoding="utf-8")
    path = tmp_path / "jobs.sqlite3"
    with pytest.raises(ValueError):
        Database(path).initialize()
    manifest.unlink()
    Database(path).initialize()


def test_update_job_matches_get_job(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    created = seed_job(database, "job-1", "https://v.douyin.com/a", str(tmp_path / "t"))
    assert created["status"] == "queued"
    updated = database.update_job(
        "job-1",
        status="downloading",
        stage="下载中",
        progress=40,
        details_json={"note": "keep"},
    )
    fetched = database.get_job("job-1")
    assert updated["id"] == "job-1"
    assert updated["status"] == "downloading"
    assert updated["stage"] == "下载中"
    assert updated["progress"] == 40
    assert updated["details"] == {"note": "keep"}
    assert fetched["status"] == updated["status"]
    assert fetched["stage"] == updated["stage"]
    assert fetched["progress"] == updated["progress"]
    assert fetched["details"] == updated["details"]
    assert fetched["source_url"] == created["source_url"]
    assert database.update_job_if_status("job-1", ("queued",), progress=1) is None
    claimed = database.update_job_if_status(
        "job-1", ("downloading",), status="transcribing", progress=50
    )
    assert claimed is not None
    assert claimed["status"] == "transcribing"
    assert claimed["progress"] == 50
    assert database.get_job("job-1")["status"] == "transcribing"


def test_concurrent_read_write_does_not_raise_locked(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    seed_job(database, "job-1", "https://v.douyin.com/a", str(tmp_path / "t"))
    started = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []
    elapsed = {"seconds": None}

    def writer() -> None:
        conn = sqlite3.connect(database.path, timeout=30)
        conn.row_factory = sqlite3.Row
        apply_sqlite_performance_pragmas(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE jobs SET progress=50, updated_at=? WHERE id=?",
            (utc_now(), "job-1"),
        )
        started.set()
        assert release.wait(timeout=3)
        conn.commit()
        conn.close()

    def reader() -> None:
        assert started.wait(timeout=3)
        began = time.monotonic()
        try:
            database.get_job("job-1")
            database.list_jobs()
        except Exception as exc:  # noqa: BLE001 - capture locked errors for the assertion
            errors.append(exc)
        elapsed["seconds"] = time.monotonic() - began
        release.set()

    threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert errors == []
    assert elapsed["seconds"] is not None
    assert elapsed["seconds"] < 1.0


def test_vault_index_uses_wal(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Hello\nbody\n", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    assert index.rebuild() == 1
    with index._connect() as conn:
        journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        synchronous = int(conn.execute("PRAGMA synchronous").fetchone()[0])
    assert journal == "wal"
    assert timeout == SQLITE_BUSY_TIMEOUT_MS
    assert synchronous == 1
    results = index.search("Hello")
    assert len(results) == 1
    assert results[0].title == "Hello"


def _track_sqlite_connections(monkeypatch: pytest.MonkeyPatch, module) -> list[sqlite3.Connection]:
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(module.sqlite3, "connect", connect)
    return opened


def _is_closed(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("SELECT 1")
    except sqlite3.ProgrammingError:
        return True
    return False


def test_database_closes_every_connection_it_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _track_sqlite_connections(monkeypatch, database_module)
    database = make_database(tmp_path)
    seed_job(database, "job-1", "https://v.douyin.com/a/", str(tmp_path / "job-1"))
    database.get_job("job-1")
    database.list_categories()
    with pytest.raises(sqlite3.OperationalError):
        with database._connect() as conn:
            conn.execute("SELECT * FROM missing_table")

    assert len(opened) >= 4
    assert all(_is_closed(conn) for conn in opened)


def test_vault_index_closes_every_connection_it_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import vault_index as vault_index_module

    opened = _track_sqlite_connections(monkeypatch, vault_index_module)
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Hello\nbody\n", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    index.rebuild()
    index.sync()
    index.upsert_note("note.md")
    index.search("Hello")
    index.note_count()
    index.remove_note("note.md")

    assert len(opened) == 6
    assert all(_is_closed(conn) for conn in opened)


def test_benchmark_probe_closes_every_connection_it_opens(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    script = Path(__file__).resolve().parents[2] / "scripts" / "benchmark_local_pipeline.py"
    spec = importlib.util.spec_from_file_location("benchmark_local_pipeline", script)
    benchmark = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(benchmark)
    opened = _track_sqlite_connections(monkeypatch, benchmark)
    benchmark.main()

    assert opened
    assert all(_is_closed(conn) for conn in opened)
