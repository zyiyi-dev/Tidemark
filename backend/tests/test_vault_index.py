import os
from pathlib import Path
import sqlite3

import pytest

from app.vault_index import MAX_MATCH_TERMS, MAX_SHORT_CJK_CHARS, VaultIndex, query_terms
import app.vault_index as vault_index_module


@pytest.mark.parametrize("excluded", [".obsidian", ".trash", ".git", "Clippings", ".hidden", "linked"])
def test_vault_index_never_follows_excluded_directories(tmp_path: Path, excluded: str) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    safe = vault / "safe"
    safe.mkdir()
    (safe / "kept.md").write_text("# Kept\nsearchable phrase", encoding="utf-8")
    if excluded == "linked":
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("# Secret\nsearchable phrase", encoding="utf-8")
        os.symlink(outside, vault / excluded)
    else:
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


def test_vault_index_unicode61_fallback_recalls_chinese_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def create_unicode61(conn) -> str:
        conn.execute(
            "CREATE VIRTUAL TABLE note_search USING fts5("
            "relative_path UNINDEXED, title, headings, body, tokenize='unicode61')"
        )
        return "unicode61"

    monkeypatch.setattr(VaultIndex, "_create_search_table", staticmethod(create_unicode61))
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# 马化腾访谈\n\n产品观。", encoding="utf-8")
    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    index.rebuild()
    assert [item.relative_path for item in index.search("马化腾")] == ["note.md"]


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
