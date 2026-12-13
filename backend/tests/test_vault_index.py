from pathlib import Path
import sqlite3

import pytest

from app.vault_index import MAX_MATCH_TERMS, MAX_SHORT_CJK_CHARS, RetrievedNote, VaultIndex, authorized_notes, query_terms
import app.vault_index as vault_index_module


@pytest.mark.parametrize("excluded", [".obsidian", ".trash", ".git", "Clippings", ".hidden"])
def test_vault_index_never_follows_excluded_directories(tmp_path: Path, excluded: str) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    safe = vault / "safe"
    safe.mkdir()
    (safe / "kept.md").write_text("# Kept\nsearchable phrase", encoding="utf-8")
    hidden = vault / excluded
    hidden.mkdir()
    (hidden / "secret.md").write_text("# Secret\nsearchable phrase", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    assert index.rebuild() == 1
    assert [item.relative_path for item in index.search("searchable")] == ["safe/kept.md"]


@pytest.mark.parametrize("unsafe", ["bad\\name", "bad\nname", "bad\x1fname"])
def test_vault_index_skips_unsafe_directory_names(tmp_path: Path, unsafe: str) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    unsafe_dir = vault / unsafe
    unsafe_dir.mkdir()
    (unsafe_dir / "secret.md").write_text("# Secret\nunsafe-index-marker", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    assert index.rebuild() == 0
    assert index.search("unsafe-index-marker") == []
    index.upsert_note(unsafe_dir / "secret.md")
    assert index.search("unsafe-index-marker") == []


def test_custom_note_provider_cannot_expand_the_disclosure_budget(monkeypatch) -> None:
    notes = [RetrievedNote(f"{i}.md", f"note{i}", "私" * 2_000) for i in range(7)]
    metadata = authorized_notes(iter(notes), include_excerpts=False)
    assert metadata == [RetrievedNote(f"{i}.md", f"note{i}", "") for i in range(5)]
    enhanced = authorized_notes(notes, include_excerpts=True)
    assert [len(note.excerpt) for note in enhanced] == [1_200] * 5
    monkeypatch.setattr(vault_index_module, "MAX_TOTAL_CHARS", 1_205)
    reduced = authorized_notes(notes, include_excerpts=True)
    assert [len(note.excerpt) for note in reduced] == [1_200, 5, 0, 0, 0]
    assert all(len(note.excerpt) == 2_000 for note in notes)


def test_vault_index_recalls_chinese_proper_name(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "商业").mkdir(parents=True)
    (vault / "商业" / "马化腾访谈.md").write_text(
        "# 马化腾访谈\n\n讨论腾讯的产品观与组织方法。",
        encoding="utf-8",
    )
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    assert index.rebuild() == 1
    hits = index.search("马化腾")
    assert [item.relative_path for item in hits] == ["商业/马化腾访谈.md"]
    sentence_hits = index.search("今天我们来回顾马化腾在产品会上的讲话")
    assert [item.relative_path for item in sentence_hits] == ["商业/马化腾访谈.md"]


def test_vault_index_upsert_is_searchable_without_rebuild(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    assert index.rebuild() == 0
    assert index.search("深度学习") == []
    note = vault / "深度学习.md"
    note.write_text("# 深度学习\n\n神经网络基础。", encoding="utf-8")
    index.upsert_note(note)
    assert [item.relative_path for item in index.search("深度学习")] == ["深度学习.md"]
    index.upsert_note("missing.md")
    assert [item.relative_path for item in index.search("深度学习")] == ["深度学习.md"]
    note.unlink()
    index.upsert_note("深度学习.md")
    assert index.search("深度学习") == []


def test_vault_index_sync_reconciles_external_add_edit_move_and_delete(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "待归类").mkdir(parents=True)
    index = VaultIndex(tmp_path / "index.sqlite3", vault)

    note = vault / "待归类" / "外部.md"
    note.write_text("# 外部新增\n\n#### 深层标题\n\n第一版内容", encoding="utf-8")
    assert index.sync() == {"added": 1, "updated": 0, "removed": 0, "note_count": 1}
    assert [item.relative_path for item in index.search("深层标题")] == ["待归类/外部.md"]
    with sqlite3.connect(index.path) as conn:
        assert conn.execute("SELECT headings FROM notes").fetchone() == ("# 外部新增\n#### 深层标题",)
    assert index.sync() == {"added": 0, "updated": 0, "removed": 0, "note_count": 1}

    note.write_text("# 外部新增\n\n第二版内容更长", encoding="utf-8")
    assert index.sync()["updated"] == 1
    moved = vault / "待归类" / "已移动.md"
    note.rename(moved)
    result = index.sync()
    assert result["added"] == 1 and result["removed"] == 1
    moved.unlink()
    assert index.sync()["removed"] == 1


def test_vault_index_enforces_note_and_excerpt_limits(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    for number in range(6):
        (vault / f"笔记-{number}.md").write_text(
            f"# 共同关键词 {number}\n\n" + ("正文内容" * 600),
            encoding="utf-8",
        )
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    index.rebuild()
    notes = index.search("共同关键词")
    assert len(notes) == 5
    assert all(len(note.excerpt) <= 1_200 for note in notes)
    assert sum(len(note.excerpt) for note in notes) <= 6_000


def test_index_scan_failure_rolls_back_without_deleting_existing_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "保留.md"
    note.write_text("# 保留\n\n已有内容", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    assert index.rebuild() == 1

    def failing_files(_vault):
        raise PermissionError("Markdown 扫描失败")
        yield  # pragma: no cover

    monkeypatch.setattr(vault_index_module, "_safe_markdown_files", failing_files)
    with pytest.raises(PermissionError, match="Markdown 扫描失败"):
        index.sync()
    assert index.note_count() == 1


def test_unusual_frontmatter_values_do_not_break_the_index(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "量子.md").write_text("# 量子\n\n量子计算入门", encoding="utf-8")
    (vault / "日期别名.md").write_text("---\naliases: [2024-01-05]\n---\n# 日期别名\n", encoding="utf-8")
    (vault / "无效日期.md").write_text("---\ntags: [2024-02-30]\n---\n# 无效日期\n", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)

    assert index.sync()["note_count"] == 3
    assert index.rebuild() == 3
    assert [item.relative_path for item in index.search("量子计算")] == ["量子.md"]
    assert [item.relative_path for item in index.search("日期别名")] == ["日期别名.md"]


def test_failed_rebuild_keeps_the_previous_search_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "先.md").write_text("# 先\n\n经典力学", encoding="utf-8")
    (vault / "保留.md").write_text("# 保留\n\n量子计算入门", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    assert index.rebuild() == 2

    def failing_files(vault_root):
        yield vault_root / "先.md"
        raise PermissionError("Markdown 扫描失败")

    monkeypatch.setattr(vault_index_module, "_safe_markdown_files", failing_files)
    with pytest.raises(PermissionError, match="Markdown 扫描失败"):
        index.rebuild()
    (vault / "新.md").write_text("# 新\n\n新写入的量子计算笔记", encoding="utf-8")
    index.upsert_note("新.md")
    assert {item.relative_path for item in index.search("量子计算")} == {"保留.md", "新.md"}


def test_vault_index_upsert_skips_clippings_and_outside_paths(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "Clippings").mkdir(parents=True)
    (vault / "Clippings" / "secret.md").write_text("# Secret\n马化腾", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside\n马化腾", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    index.rebuild()
    index.upsert_note(vault / "Clippings" / "secret.md")
    index.upsert_note(outside)
    assert index.search("马化腾") == []


def test_chinese_query_terms_are_bounded() -> None:
    terms = query_terms("字" * 360)
    assert 0 < len(terms) <= MAX_MATCH_TERMS
    assert all(len(term) <= MAX_SHORT_CJK_CHARS for term in terms)
    assert "字字" in terms


def test_vault_index_keeps_fullwidth_lookalikes_of_reserved_directories(tmp_path: Path) -> None:
    """Only the literal reserved names are skipped; a fullwidth lookalike is an ordinary folder."""
    vault = tmp_path / "vault"
    for name in ("Ｃｌｉｐｐｉｎｇｓ", "．git"):
        (vault / name).mkdir(parents=True)
        (vault / name / "note.md").write_text("# Note\nfullwidth-index-marker", encoding="utf-8")
    (vault / "Clippings").mkdir()
    (vault / "Clippings" / "clip.md").write_text("# Clip\nfullwidth-index-marker", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    assert index.rebuild() == 2
    assert {item.relative_path for item in index.search("fullwidth-index-marker")} == {
        "Ｃｌｉｐｐｉｎｇｓ/note.md",
        "．git/note.md",
    }


@pytest.mark.parametrize("link", ["file", "parent"])
def test_vault_index_never_reads_through_a_symlinked_note_or_parent(tmp_path: Path, link: str) -> None:
    vault = tmp_path / "vault"
    (vault / "safe").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("# Secret\noutside-index-marker", encoding="utf-8")
    if link == "file":
        planted = vault / "safe" / "secret.md"
        planted.symlink_to(outside / "secret.md")
    else:
        (vault / "linked").symlink_to(outside, target_is_directory=True)
        planted = vault / "linked" / "secret.md"
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    assert index.rebuild() == 0
    assert index.sync()["note_count"] == 0
    index.upsert_note(planted)
    index.upsert_note(planted.relative_to(vault).as_posix())
    assert index.search("outside-index-marker") == []
    assert index.note_count() == 0


def test_bulk_indexing_never_runs_a_path_scan_per_file(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    files = [vault / f"{i}.md" for i in range(12)]
    for path in files:
        path.write_text("# Title\nold-version", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    statements = []
    connect = sqlite3.connect

    def trace(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", trace)
    assert index.sync()["added"] == 12
    assert index.rebuild() == 12
    assert not any(sql.startswith("DELETE FROM note_search WHERE relative_path") for sql in statements)
    statements.clear()
    assert index.sync()["updated"] == 0
    assert not any("FROM note_search" in sql for sql in statements)
    for path in files[:6]:
        path.write_text("# Changed title\nnew-version", encoding="utf-8")
    for path in files[6:]:
        path.unlink()
    assert index.sync() == {"added": 0, "updated": 6, "removed": 6, "note_count": 6}
    assert statements.count("SELECT relative_path, rowid FROM note_search") == 1
    assert not any(sql.startswith("DELETE FROM note_search WHERE relative_path") for sql in statements)
    assert index.search("old-version") == []
    assert len(index.search("new-version")) == 5


def test_sync_handles_independent_rowids_and_duplicate_legacy_entries(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    changed, gone, kept = [vault / name for name in ("改.md", "删.md", "留.md")]
    for path in (changed, gone, kept):
        path.write_text(f"# {path.stem}\nold-version", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    index.rebuild()
    with index._connect() as conn:
        conn.execute("UPDATE notes SET rowid=rowid+100")
        conn.execute(
            "INSERT INTO note_search SELECT * FROM note_search WHERE relative_path IN (?, ?)",
            (changed.name, gone.name),
        )
    changed.write_text("# 新标题\nnew-version", encoding="utf-8")
    gone.unlink()
    assert index.sync() == {"added": 0, "updated": 1, "removed": 1, "note_count": 2}
    assert [n.relative_path for n in index.search("old-version")] == [kept.name]
    assert [n.relative_path for n in index.search("new-version")] == [changed.name]
    kept.unlink()
    assert index.sync()["removed"] == 1
    with index._connect() as conn:
        assert conn.execute("SELECT relative_path FROM note_search").fetchall() == [(changed.name,)]


def test_sync_after_partial_failure_does_not_reuse_an_aborted_batch(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "甲.md"
    note.write_text("# Alpha\nold-version", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    index.sync()
    note.write_text("# Beta\nupdated-version", encoding="utf-8")

    def interrupted(_vault):
        yield note
        raise PermissionError("read failed")

    with monkeypatch.context() as patch:
        patch.setattr(vault_index_module, "_safe_markdown_files", interrupted)
        with pytest.raises(PermissionError):
            index.sync()
    assert index.search("old-version")[0].title == "Alpha"
    assert index.search("updated-version") == []
    assert index.sync()["updated"] == 1
    assert index.search("updated-version")[0].title == "Beta"


@pytest.mark.parametrize("mode", ["partial", "other_tokenizer", "query_error"])
def test_long_substrings_still_match_when_fts_cannot_rule_them_out(tmp_path, monkeypatch, mode):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "A.md").write_text("# Title\npreFixNeedleSuffix", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    index.rebuild()
    if mode == "query_error":
        monkeypatch.setattr(vault_index_module, "_match_expression", lambda _terms: "(")
    else:
        with index._connect() as conn:
            if mode == "partial":
                conn.execute("DELETE FROM note_search")
            else:
                conn.execute("DROP TABLE note_search")
                conn.execute(vault_index_module.SEARCH_SCHEMA.replace("trigram", "unicode61"))
                conn.execute("INSERT INTO note_search SELECT relative_path, title, headings, body FROM notes")
    assert [n.relative_path for n in index.search("needle")] == ["A.md"]


def test_trigram_miss_keeps_literal_bigrams_and_avoids_rescanning_long_terms(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    for name, body in [("A", "AB"), ("B", "a_"), ("C", "算法"), ("D", "算法和索引")]:
        (vault / f"{name}.md").write_text(f"# {name}\n{body}", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    index.rebuild()
    scanned = []
    original = index._substring_rows

    def record(conn, terms):
        scanned.extend(terms)
        return original(conn, terms)

    monkeypatch.setattr(index, "_substring_rows", record)
    assert index.search("unrelated-topic") == []
    assert scanned == []
    assert [n.title for n in index.search("unrelated-topic A_")] == ["B"]
    assert [n.title for n in index.search("unrelated-topic 算法")] == ["C", "D"]
    assert scanned == ["A_", "算法"]


@pytest.mark.parametrize("operation", ["sync", "rebuild"])
def test_index_segments_do_not_commit_before_the_walk_finishes(tmp_path, monkeypatch, operation):
    vault = tmp_path / "vault"
    vault.mkdir()
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    saved = vault / "saved.md"
    saved.write_text("saved-marker", encoding="utf-8")
    index.rebuild()
    new = [vault / f"{i}.md" for i in range(vault_index_module._FTS_BATCH_SIZE + 1)]
    for path in new:
        path.write_text("not-committed", encoding="utf-8")

    def interrupted(_vault):
        yield from new
        raise PermissionError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(vault_index_module, "_safe_markdown_files", interrupted)
        with pytest.raises(PermissionError):
            getattr(index, operation)()
    assert index.note_count() == 1
    assert index.search("saved-marker")[0].relative_path == saved.name
    assert index.search("not-committed") == []


def test_repeated_path_in_one_walk_never_leaves_multiple_results(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    first, second = vault / "a.md", vault / "b.md"
    first.write_text("# first\nshared", encoding="utf-8")
    second.write_text("# second\nshared", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    monkeypatch.setattr(vault_index_module, "_safe_markdown_files", lambda _: [first, second, first])
    for write in (index.sync, index.rebuild):
        write()
        assert index.note_count() == 2
        assert sorted(n.title for n in index.search("shared")) == ["first", "second"]
