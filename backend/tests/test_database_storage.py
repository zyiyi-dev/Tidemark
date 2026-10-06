from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest

from app import database as database_module
from app import vault_index as vault_index_module
from app.database import SCHEMA_VERSION, SQLITE_BUSY_TIMEOUT_MS, Database, apply_sqlite_performance_pragmas, utc_now
from app.vault_index import VaultIndex
from tests.fakes import make_database, seed_job


def make_index(tmp_path: Path) -> VaultIndex:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Hello\nbody\n", encoding="utf-8")
    return VaultIndex(tmp_path / "index.sqlite3", vault)


def test_job_database_and_index_use_wal_busy_timeout_and_normal_sync(tmp_path: Path) -> None:
    index = make_index(tmp_path)
    assert index.rebuild() == 1
    for connect in (make_database(tmp_path)._connect, index._connect):
        with connect() as conn:
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
            assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == SQLITE_BUSY_TIMEOUT_MS
            assert int(conn.execute("PRAGMA synchronous").fetchone()[0]) == 1


@pytest.mark.parametrize("version", [SCHEMA_VERSION + 1, 99])
def test_initialize_rejects_database_from_other_schema_version(tmp_path: Path, version: int) -> None:
    path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO jobs VALUES ('job-1')")
        conn.execute(f"PRAGMA user_version={version}")
    with pytest.raises(RuntimeError, match="拒绝打开"):
        Database(path).initialize()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT id FROM jobs").fetchall() == [("job-1",)]


def test_update_job_returns_stored_row(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    seed_job(database, "job-1", "https://v.douyin.com/a", str(tmp_path / "t"))

    updated = database.update_job("job-1", status="downloading", progress=40, details_json={"note": "keep"})

    assert updated == database.get_job("job-1")
    assert (updated["status"], updated["progress"], updated["details"]) == ("downloading", 40, {"note": "keep"})
    assert database.update_job_if_status("job-1", ("queued",), progress=1) is None
    with pytest.raises(ValueError, match="Unsupported job field"):
        database.update_job("job-1", id="other")


def test_concurrent_read_write_does_not_raise_locked(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    seed_job(database, "job-1", "https://v.douyin.com/a", str(tmp_path / "t"))
    started, release = threading.Event(), threading.Event()
    errors: list[BaseException] = []
    elapsed: list[float] = []

    def writer() -> None:
        conn = apply_sqlite_performance_pragmas(sqlite3.connect(database.path, timeout=30))
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE jobs SET progress=50, updated_at=? WHERE id=?", (utc_now(), "job-1"))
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
        except Exception as exc:  # noqa: BLE001 - captured for the assertion
            errors.append(exc)
        elapsed.append(time.monotonic() - began)
        release.set()

    threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert errors == []
    assert elapsed and elapsed[0] < 1.0


def test_database_and_index_close_every_connection_they_open(tmp_path: Path, monkeypatch) -> None:
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        opened.append(real_connect(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(database_module.sqlite3, "connect", connect)
    monkeypatch.setattr(vault_index_module.sqlite3, "connect", connect)
    database = make_database(tmp_path)
    seed_job(database, "job-1", "https://v.douyin.com/a/", str(tmp_path / "job-1"))
    database.get_job("job-1")
    with pytest.raises(sqlite3.OperationalError):
        with database._connect() as conn:
            conn.execute("SELECT * FROM missing_table")
    index = make_index(tmp_path)
    index.rebuild()
    index.sync()
    index.search("Hello")
    index.remove_note("note.md")

    def is_closed(conn: sqlite3.Connection) -> bool:
        try:
            conn.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            return True
        return False

    assert len(opened) >= 8
    assert all(is_closed(conn) for conn in opened)
