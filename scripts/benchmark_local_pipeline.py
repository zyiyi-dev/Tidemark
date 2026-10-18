"""Bounded synthetic performance probe, invoked only by test_backend.zsh in test mode."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.test_guard import require_isolated_path
from app.vault_index import VaultIndex, SCHEMA
from app.database import Database, utc_now
from app.messages import encode, msg


def median_ms(action):
    samples = []
    for _ in range(3):
        started = time.perf_counter()
        action()
        samples.append((time.perf_counter() - started) * 1000)
    return round(statistics.median(samples), 2)


def main():
    if os.environ.get("TIDEMARK_TEST_MODE") != "1":
        raise RuntimeError("性能探针只允许通过 scripts/test_backend.zsh 在隔离测试中执行")
    with tempfile.TemporaryDirectory(dir=os.environ["TIDEMARK_TEST_ROOT"], prefix="benchmark-") as name:
        root = Path(name)
        require_isolated_path(root)
        vault = root / "vault"
        vault.mkdir()
        index = VaultIndex(root / "index.sqlite3", vault)
        terms = [f"missingterm{i}" for i in range(24)]
        database = Database(root / "jobs.sqlite3")
        database.initialize()
        now = utc_now()
        for size in (1000, 5000):
            with closing(sqlite3.connect(index.path)) as conn, conn:
                conn.executescript(SCHEMA)
                conn.execute("DELETE FROM notes")
                conn.executemany("INSERT INTO notes VALUES (?,0,0,'',?,'','{}',?)", (
                    (f"note-{i}.md", f"标题 {i}", "知识库性能测试内容。" * 100) for i in range(size)
                ))
                search_ms = median_ms(lambda: index._substring_rows(conn, terms))
            with closing(sqlite3.connect(database.path)) as conn, conn:
                conn.execute("DELETE FROM jobs")
                stage = encode(msg("stage.analyzing"))
                conn.executemany("INSERT INTO jobs(id, source_url, status, stage, created_at, updated_at) VALUES (?,?,'failed',?,?,?)", ((str(i), f"https://v.douyin.com/fixture{i}", stage, now, now) for i in range(size)))
            listing = median_ms(database.list_jobs)
            print(f"合成性能 {size} 条：检索 {search_ms} ms；任务列表 {listing} ms")


if __name__ == "__main__":
    main()
