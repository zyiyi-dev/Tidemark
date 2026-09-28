from pathlib import Path

import pytest

from app.models import OrganizedNote
from app.vault import (
    FileCollisionError,
    NoteWriteClaim,
    VaultWriteError,
    VaultWriter,
    content_sha256,
    note_disambiguators,
    sanitize_filename,
)


def test_sanitize_filename_removes_unstable_characters() -> None:
    assert sanitize_filename("A/B: C") == "A B C"


def test_atomic_write_and_collision(tmp_path: Path) -> None:
    (tmp_path / "Java").mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Java"})
    note = OrganizedNote(title="测试", category="Java", markdown="# 测试\n")
    path = writer.write(note)
    assert path.read_text() == "# 测试\n"
    with pytest.raises(FileCollisionError, match="同名笔记已存在：Java/测试.md"):
        writer.write(note)

    changed = OrganizedNote(title="测试", category="Java", markdown="# 已改变\n")
    with pytest.raises(FileCollisionError):
        writer.write(changed)


def test_identical_existing_note_is_not_adopted_or_moved(tmp_path: Path) -> None:
    """A same-byte note already in the vault is someone else's file."""
    for name in ("A", "B"):
        (tmp_path / name).mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"A", "B"})
    markdown = "# same\n"
    existing = tmp_path / "A" / "Same.md"
    existing.write_text(markdown, encoding="utf-8")
    inode = existing.stat().st_ino
    note = OrganizedNote(title="Same", category="A", markdown=markdown)

    with pytest.raises(FileCollisionError, match="同名笔记已存在：A/Same.md") as caught:
        writer.write(note)
    assert str(tmp_path.resolve()) not in str(caught.value)
    assert existing.stat().st_ino == inode
    assert existing.read_text(encoding="utf-8") == markdown

    created = writer.write(note, disambiguators=["vid"])
    assert created != existing
    assert existing.stat().st_ino == inode

    moved = writer.relocate_note(created, "B")
    assert moved.parent == tmp_path / "B"
    assert existing.stat().st_ino == inode
    assert existing.read_text(encoding="utf-8") == markdown
    assert not created.exists()


def test_prepared_target_and_digest_make_crash_recovery_idempotent(tmp_path: Path) -> None:
    (tmp_path / "Java").mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Java"})
    note = OrganizedNote(title="恢复", category="Java", markdown="# 恢复\n")
    target = writer.target_for(note)
    digest = content_sha256(note.markdown)
    claims: list[NoteWriteClaim] = []
    writer.write(note, record_claim=claims.append)
    inode = target.stat().st_ino

    assert writer.write(
        note, expected_target=target, expected_sha256=digest, claim=claims[0]
    ) == target
    assert target.stat().st_ino == inode


def test_claim_is_recorded_before_the_link(tmp_path: Path) -> None:
    (tmp_path / "Java").mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Java"})
    note = OrganizedNote(title="身份", category="Java", markdown="# 身份\n")
    target = writer.target_for(note)
    seen: list[bool] = []

    def record(claim: NoteWriteClaim) -> None:
        seen.append(target.exists())
        assert claim.relative_path == "Java/身份.md"
        assert claim.digest == content_sha256(note.markdown)

    path = writer.write(note, record_claim=record)

    assert seen == [False]
    assert path == target


@pytest.mark.parametrize("relative_path", ["", "/etc/x.md", "../x.md", "Java/../x.md", "Java//x.md"])
def test_stored_claim_outside_the_vault_is_ignored(relative_path: str) -> None:
    raw = {"dev": 1, "ino": 2, "digest": "abc", "relative_path": relative_path}
    assert NoteWriteClaim.from_details(raw) is None


def test_relocate_collision_names_the_vault_relative_path(tmp_path: Path) -> None:
    for name in ("A", "B"):
        (tmp_path / name).mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"A", "B"})
    source = writer.write(OrganizedNote(title="移动", category="A", markdown="# 移动\n"))
    (tmp_path / "B" / "移动.md").write_text("# 别人\n", encoding="utf-8")

    with pytest.raises(FileCollisionError) as caught:
        writer.relocate_note(source, "B")
    assert str(caught.value) == "目标目录存在同名笔记：B/移动.md"


def test_claim_is_not_honoured_after_the_file_is_replaced(tmp_path: Path) -> None:
    (tmp_path / "Java").mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Java"})
    note = OrganizedNote(title="替换", category="Java", markdown="# 替换\n")
    claims: list[NoteWriteClaim] = []
    path = writer.write(note, record_claim=claims.append)
    path.unlink()
    path.write_text(note.markdown, encoding="utf-8")
    inode = path.stat().st_ino

    assert writer.find_written_note(claims[0]) is None
    created = writer.write(note, disambiguators=["vid"], claim=claims[0])
    assert created == tmp_path / "Java" / "替换 vid.md"
    assert path.stat().st_ino == inode


def test_missing_category_never_falls_back_to_clippings(tmp_path: Path) -> None:
    (tmp_path / "Clippings").mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Java"})
    note = OrganizedNote(title="回退", category="不存在", markdown="# 回退\n")
    with pytest.raises(VaultWriteError, match="目标分类未登记"):
        writer.write(note)


def test_clippings_is_reserved_even_if_listed(tmp_path: Path) -> None:
    (tmp_path / "Clippings").mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Clippings"})
    note = OrganizedNote(title="禁止", category="Clippings", markdown="# 禁止\n")
    with pytest.raises(VaultWriteError, match="禁止写入"):
        writer.write(note)


@pytest.mark.parametrize("category", [".obsidian", "Clippings"])
def test_writer_never_writes_to_hidden_or_reserved_category(tmp_path: Path, category: str) -> None:
    (tmp_path / category).mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={category})
    note = OrganizedNote(title="禁止", category=category, markdown="# 禁止\n")

    with pytest.raises(VaultWriteError):
        writer.write(note)
    assert not (tmp_path / category / "禁止.md").exists()


def test_write_does_not_adopt_outside_symlink_even_when_digest_matches(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    category = vault / "Java"
    category.mkdir(parents=True)
    payload = "# 恢复笔记\n"
    outside = tmp_path / "outside.md"
    outside.write_text(payload, encoding="utf-8")
    planted = category / "恢复笔记.md"
    planted.symlink_to(outside)
    writer = VaultWriter(vault, allowed_paths={"Java"})
    note = OrganizedNote(title="恢复笔记", category="Java", markdown=payload)

    path = writer.write(note, disambiguators=["vid-escape"])

    assert path == category / "恢复笔记 vid-escape.md"
    assert path.is_file() and not path.is_symlink()
    assert path.read_text(encoding="utf-8") == payload
    assert outside.read_text(encoding="utf-8") == payload
    assert planted.is_symlink()
    with pytest.raises(VaultWriteError, match="符号链接"):
        writer.require_written_note(planted, content_sha256(payload))




def test_writer_rejects_a_symbolic_linked_category_before_writing(tmp_path: Path) -> None:
    protected = tmp_path / ".obsidian"
    protected.mkdir()
    (tmp_path / "前端").symlink_to(protected, target_is_directory=True)
    writer = VaultWriter(tmp_path, allowed_paths={"前端"})
    note = OrganizedNote(title="禁止", category="前端", markdown="# 禁止\n")

    with pytest.raises(VaultWriteError, match="符号链接"):
        writer.write(note)
    assert not (protected / "禁止.md").exists()


def test_note_disambiguators_skip_blank_and_duplicate_values() -> None:
    assert note_disambiguators("", "  ", None, "Alice", "alice", "vid") == ["Alice", "vid"]


def test_write_disambiguates_author_then_video_id_and_leaves_other_notes(
    tmp_path: Path,
) -> None:
    category = tmp_path / "Java"
    category.mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Java"})
    original = OrganizedNote(title="测试", category="Java", markdown="# 原有\n")
    original_path = writer.write(original)
    (category / "测试 Alice.md").write_text("# 别人的作者文\n", encoding="utf-8")
    other = category / "旁注.md"
    other.write_text("# 旁注\n", encoding="utf-8")

    changed = OrganizedNote(title="测试", category="Java", markdown="# 新笔记\n")
    path = writer.write(changed, disambiguators=["", "Alice", "vid123"])

    assert path == category / "测试 vid123.md"
    assert path.read_text(encoding="utf-8") == "# 新笔记\n"
    assert original_path.read_text(encoding="utf-8") == "# 原有\n"
    assert (category / "测试 Alice.md").read_text(encoding="utf-8") == "# 别人的作者文\n"
    assert other.read_text(encoding="utf-8") == "# 旁注\n"


def test_write_same_content_stays_idempotent_without_suffix(tmp_path: Path) -> None:
    (tmp_path / "Java").mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Java"})
    note = OrganizedNote(title="测试", category="Java", markdown="# 测试\n")
    claims: list[NoteWriteClaim] = []
    path = writer.write(note, record_claim=claims.append)

    assert writer.write(note, disambiguators=["Alice"], claim=claims[0]) == path
    assert not (tmp_path / "Java" / "测试 Alice.md").exists()


def test_write_raises_when_every_disambiguated_name_collides(tmp_path: Path) -> None:
    category = tmp_path / "Java"
    category.mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Java"})
    writer.write(OrganizedNote(title="测试", category="Java", markdown="# 原有\n"))
    (category / "测试 Alice.md").write_text("# 作者占用\n", encoding="utf-8")
    (category / "测试 vid123.md").write_text("# 编号占用\n", encoding="utf-8")
    changed = OrganizedNote(title="测试", category="Java", markdown="# 新笔记\n")

    with pytest.raises(FileCollisionError):
        writer.write(changed, disambiguators=["Alice", "vid123"])
    assert (category / "测试.md").read_text(encoding="utf-8") == "# 原有\n"


def test_expected_target_keeps_recovery_when_path_is_writable(tmp_path: Path) -> None:
    (tmp_path / "Java").mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Java"})
    note = OrganizedNote(title="恢复", category="Java", markdown="# 恢复\n")
    target = writer.target_for(note)
    digest = content_sha256(note.markdown)

    assert (
        writer.write(
            note,
            expected_target=target,
            expected_sha256=digest,
            disambiguators=["Alice"],
        )
        == target
    )
    assert target.read_text(encoding="utf-8") == "# 恢复\n"
    assert not (tmp_path / "Java" / "恢复 Alice.md").exists()


def test_expected_target_disambiguates_when_recorded_path_has_other_content(
    tmp_path: Path,
) -> None:
    (tmp_path / "Java").mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Java"})
    note = OrganizedNote(title="恢复", category="Java", markdown="# 新内容\n")
    target = writer.target_for(note)
    target.write_text("# 别人的笔记\n", encoding="utf-8")

    path = writer.write(
        note,
        expected_target=target,
        expected_sha256=content_sha256(note.markdown),
        disambiguators=["Alice"],
    )

    assert path == tmp_path / "Java" / "恢复 Alice.md"
    assert path.read_text(encoding="utf-8") == "# 新内容\n"
    assert target.read_text(encoding="utf-8") == "# 别人的笔记\n"


def test_remove_if_digest_matches_only_deletes_the_same_note(tmp_path: Path) -> None:
    (tmp_path / "Java").mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Java"})
    path = writer.write(OrganizedNote(title="草稿", category="Java", markdown="# 草稿\n"))
    other = tmp_path / "Java" / "旁注.md"
    other.write_text("# 旁注\n", encoding="utf-8")
    digest = content_sha256("# 草稿\n")

    assert writer.remove_if_digest_matches(path, "deadbeef") is False
    assert path.is_file()
    assert writer.remove_if_digest_matches(path, digest) is True
    assert not path.exists()
    assert other.read_text(encoding="utf-8") == "# 旁注\n"


@pytest.mark.parametrize("same_content", [False, True])
def test_move_never_overwrites_or_merges_existing_note(tmp_path, same_content):
    (tmp_path / "Source").mkdir()
    (tmp_path / "Target").mkdir()
    writer = VaultWriter(tmp_path, allowed_paths={"Source", "Target"})
    source = tmp_path / "Source/note.md"
    target = tmp_path / "Target/note.md"
    source.write_bytes(b"current edited bytes\r\n")
    target.write_bytes(source.read_bytes() if same_content else b"neighbor")
    before = target.read_bytes()
    with pytest.raises(FileCollisionError):
        writer.relocate_note(source, "Target")
    moved = writer.relocate_note(source, "Target", disambiguators=["author"])
    assert moved.name == "note author.md"
    assert moved.read_bytes() == b"current edited bytes\r\n"
    assert target.read_bytes() == before
    assert not source.exists()


@pytest.mark.parametrize("location", ["file", "parent", "hidden", "outside"])
def test_move_rejects_unsafe_source(tmp_path, location):
    root = tmp_path / "vault"
    (root / "Source").mkdir(parents=True)
    (root / "Target").mkdir()
    real = root / "Source/note.md"
    real.write_text("keep")
    source = real
    if location == "file":
        source = root / "Source/link.md"
        source.symlink_to(real)
    elif location == "parent":
        (root / "Alias").symlink_to(root / "Source", target_is_directory=True)
        source = root / "Alias/note.md"
    elif location == "hidden":
        (root / ".hidden").mkdir()
        source = root / ".hidden/note.md"
        source.write_text("keep")
    else:
        source = tmp_path / "outside.md"
        source.write_text("keep")
    writer = VaultWriter(root, allowed_paths={"Source", "Target"})
    with pytest.raises(VaultWriteError):
        writer.relocate_note(source, "Target")
    assert source.read_text() == "keep"
    assert not list((root / "Target").iterdir())


def test_move_rolls_back_location_when_source_unlink_fails(tmp_path, monkeypatch):
    (tmp_path / "Source").mkdir()
    (tmp_path / "Target").mkdir()
    source = tmp_path / "Source/note.md"
    source.write_text("keep")
    writer = VaultWriter(tmp_path, allowed_paths={"Source", "Target"})
    recorded = []
    unlink = Path.unlink
    def fail_source(path, *args, **kwargs):
        if path == source:
            raise PermissionError("source locked")
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", fail_source)
    with pytest.raises(PermissionError):
        writer.relocate_note(source, "Target", persist=recorded.append)
    assert recorded == [tmp_path / "Target/note.md", source]
    assert source.read_text() == "keep"
    assert not (tmp_path / "Target/note.md").exists()


def test_move_persist_failure_keeps_source_and_rolls_back_new_link(tmp_path):
    (tmp_path / "Source").mkdir()
    (tmp_path / "Target").mkdir()
    source = tmp_path / "Source/note.md"
    source.write_bytes(b"original")
    writer = VaultWriter(tmp_path, allowed_paths={"Source", "Target"})
    recorded = []
    def persist(path):
        recorded.append(path)
        if path != source:
            raise OSError("database unavailable")
    with pytest.raises(OSError, match="database unavailable"):
        writer.relocate_note(source, "Target", persist=persist)
    assert recorded[-1] == source
    assert source.read_bytes() == b"original"
    assert not (tmp_path / "Target/note.md").exists()
