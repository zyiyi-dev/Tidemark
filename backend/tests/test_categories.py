from pathlib import Path

import pytest

from app.categories import CategoryError, CategoryRegistry, normalize_category_path, validate_category_path
from app.config import FALLBACK_CATEGORY_PATH
from app.database import Database
from app.models import CategoryDecision, CategorySpec
from tests.fakes import make_database, workspace_manifest


def registry(tmp_path: Path, *, create_fallback: bool = True) -> tuple[CategoryRegistry, Database, Path]:
    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    if create_fallback:
        (vault / FALLBACK_CATEGORY_PATH).mkdir()
    database = make_database(tmp_path)
    result = CategoryRegistry(database, vault)
    return result, database, vault


def test_initialize_requires_confirmed_fallback_and_never_creates_it(tmp_path: Path) -> None:
    categories, _, vault = registry(tmp_path, create_fallback=False)
    with pytest.raises(CategoryError, match="App 引导"):
        categories.initialize()
    assert not (vault / FALLBACK_CATEGORY_PATH).exists()


def test_initialize_accepts_existing_fallback_without_writing(tmp_path: Path) -> None:
    categories, _, vault = registry(tmp_path)
    before = {path.relative_to(vault) for path in vault.rglob("*")}
    categories.initialize()
    assert {path.relative_to(vault) for path in vault.rglob("*")} == before


@pytest.mark.parametrize("unsafe", ["Clippings", "../越界", ".隐藏", "一/二/三", "一\\二"])
def test_category_path_rejects_reserved_or_unsafe_paths(unsafe: str) -> None:
    with pytest.raises(CategoryError):
        validate_category_path(unsafe)


def test_explicit_high_confidence_decision_can_create_one_parent_and_child(tmp_path: Path) -> None:
    categories, database, vault = registry(tmp_path)
    categories.initialize()
    decision = CategoryDecision(
        path="软件工程/交付",
        parent_path="软件工程",
        parent_description="软件工程方法",
        description="交付实践",
        confidence="high",
        reason="稳定主题",
        reviewed_by="flash",
        create_new=True,
    )
    created = categories.create_from_decision(decision)
    assert created.path == "软件工程/交付"
    assert (vault / created.path).is_dir()
    assert database.get_category(created.path).status == "active"


def test_explicit_user_confirmation_can_create_a_safe_top_level_category(
    tmp_path: Path,
) -> None:
    categories, database, vault = registry(tmp_path)
    categories.initialize()
    decision = CategoryDecision(
        path="软件工程",
        description="软件工程方法与实践",
        confidence="high",
        reason="用户确认的新领域",
        reviewed_by="user",
        create_new=True,
    )

    created = categories.create_from_decision(decision)

    assert created.path == "软件工程"
    assert created.parent_path == ""
    assert created.source == "user"
    assert (vault / created.path).is_dir()
    assert database.get_category(created.path).status == "active"


def test_non_user_top_level_suggestion_still_requires_a_parent(tmp_path: Path) -> None:
    categories, database, vault = registry(tmp_path)
    categories.initialize()
    decision = CategoryDecision(
        path="软件工程",
        description="软件工程方法与实践",
        confidence="high",
        reason="模型建议",
        reviewed_by="flash",
        create_new=True,
    )

    with pytest.raises(CategoryError, match="新领域必须明确一个顶层父目录"):
        categories.create_from_decision(decision)

    assert not (vault / "软件工程").exists()
    assert database.get_category("软件工程") is None


def test_explicit_user_confirmation_reuses_an_existing_registered_deep_category(
    tmp_path: Path,
) -> None:
    categories, database, vault = registry(tmp_path)
    categories.initialize()
    path = "技术/人工智能/模型"
    (vault / path).mkdir(parents=True)
    spec = CategorySpec(path, "技术/人工智能", "既有模型目录", source="user")
    database.reserve_category(spec, normalize_category_path(path))
    database.set_category_status(path, "active")

    created = categories.create_from_decision(
        CategoryDecision(
            path=path,
            description="用户确认的既有目录",
            confidence="high",
            reason="复用既有安全目录",
            reviewed_by="user",
            create_new=True,
        )
    )

    assert created == spec
    assert created.status == "active"
    assert (vault / path).is_dir()


@pytest.mark.parametrize("unsafe_path", ["Clippings", ".trash", ".git", "../越界"])
def test_explicit_user_confirmation_rejects_dangerous_top_level_paths(
    tmp_path: Path, unsafe_path: str
) -> None:
    categories, database, vault = registry(tmp_path)
    categories.initialize()
    decision = CategoryDecision(
        path=unsafe_path,
        description="不应创建",
        confidence="high",
        reason="对抗路径",
        reviewed_by="user",
        create_new=True,
    )

    with pytest.raises(CategoryError):
        categories.create_from_decision(decision)

    assert database.get_category(unsafe_path) is None
    assert not (vault / unsafe_path).exists()


def test_unicode_equivalent_category_cannot_claim_a_second_definition(tmp_path: Path) -> None:
    categories, database, vault = registry(tmp_path)
    (vault / "MLOps").mkdir()
    spec = CategorySpec("MLOps", "", "已确认目录", source="user", status="active")
    database.reserve_category(spec, normalize_category_path(spec.path))
    database.set_category_status(spec.path, "active")
    assert normalize_category_path("ＭＬＯＰＳ") == normalize_category_path("MLOps")
    assert categories.require_active("MLOps").path == "MLOps"


@pytest.mark.parametrize("category", ["前端", "前端/框架"])
def test_active_category_rejects_a_symbolic_link_in_its_path(
    tmp_path: Path, category: str
) -> None:
    categories, database, vault = registry(tmp_path)
    target = vault / "实际目录"
    target.mkdir()
    if "/" in category:
        (target / "框架").mkdir()
        linked = vault / "前端"
    else:
        linked = vault / category
    linked.symlink_to(target, target_is_directory=True)
    spec = CategorySpec(category, category.rpartition("/")[0], "已确认目录", source="user")
    database.reserve_category(spec, normalize_category_path(spec.path))
    database.set_category_status(spec.path, "active")

    with pytest.raises(CategoryError, match="符号链接"):
        categories.require_active(category)


def _fullwidth_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[CategoryRegistry, Path, Path]:
    """A temp Vault whose manifest registers the fullwidth directory "Ａ" and ASCII "B"."""
    import json
    from dataclasses import replace

    from app.config import settings
    import app.database as database_module

    vault = tmp_path / "vault"
    for name in (FALLBACK_CATEGORY_PATH, "Ａ", "B"):
        (vault / name).mkdir(parents=True)
    manifest = tmp_path / "workspace.json"
    manifest.write_text(
        workspace_manifest(FALLBACK_CATEGORY_PATH, "Ａ", "B"),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        database_module,
        "settings",
        replace(settings, category_manifest_path=manifest, vault_path=vault),
    )
    database = make_database(tmp_path)
    categories = CategoryRegistry(database, vault)
    categories.initialize()
    return categories, vault, manifest


def _top_level_names(vault: Path) -> set[str]:
    return {path.name for path in vault.iterdir()}


def test_fullwidth_registered_category_writes_and_moves_into_its_own_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.models import OrganizedNote
    from app.vault import VaultWriter
    from app.vault_index import VaultIndex

    categories, vault, _manifest = _fullwidth_workspace(tmp_path, monkeypatch)
    assert categories.require_active("Ａ").path == "Ａ"
    writer = VaultWriter(vault, category_registry=categories)

    written = writer.write(OrganizedNote(title="全角笔记", category="Ａ", markdown="# 全角笔记\nfullwidth-note-marker\n"))
    assert written.parent == (vault / "Ａ").resolve()

    source = vault / FALLBACK_CATEGORY_PATH / "待移动.md"
    source.write_text("# 待移动\n", encoding="utf-8")
    moved = writer.relocate_note(source, "Ａ")
    assert moved.parent == (vault / "Ａ").resolve()
    assert not source.exists()

    ascii_note = writer.write(OrganizedNote(title="半角笔记", category="B", markdown="# 半角笔记\n"))
    assert ascii_note.parent == (vault / "B").resolve()

    index = VaultIndex(tmp_path / "index.sqlite3", vault)
    index.rebuild()
    indexed = {item.relative_path for item in index.search("fullwidth-note-marker")}
    assert indexed == {"Ａ/全角笔记.md"}
    assert _top_level_names(vault) == {FALLBACK_CATEGORY_PATH, "Ａ", "B"}


def test_user_choosing_ascii_name_reuses_registered_fullwidth_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.pipeline import confirm_user_category
    from app.workspace import load_workspace_categories

    categories, vault, manifest = _fullwidth_workspace(tmp_path, monkeypatch)

    chosen = confirm_user_category(categories, manifest, "A", reason="用户选择")
    assert chosen.path == "Ａ"
    child = confirm_user_category(categories, manifest, "A/子目录", reason="用户新建")
    assert (child.path, child.parent_path) == ("Ａ/子目录", "Ａ")
    assert (vault / "Ａ" / "子目录").is_dir()
    assert categories.require_active("Ａ/子目录").path == "Ａ/子目录"

    ascii_chosen = confirm_user_category(categories, manifest, "b", reason="用户选择")
    assert ascii_chosen.path == "B"
    assert _top_level_names(vault) == {FALLBACK_CATEGORY_PATH, "Ａ", "B"}
    assert {item.path for item in load_workspace_categories(manifest, vault)} == {
        FALLBACK_CATEGORY_PATH, "Ａ", "B", "Ａ/子目录",
    }


def test_deleted_category_can_be_created_again(tmp_path: Path) -> None:
    from app.workspace import discover_workspace_categories

    categories, database, vault = registry(tmp_path)
    (vault / "健身").mkdir()
    (vault / "学习").mkdir()
    database.reconcile_categories(discover_workspace_categories(vault))
    categories.initialize()
    (vault / "健身").rmdir()
    (vault / "学习").rmdir()
    database.reconcile_categories(discover_workspace_categories(vault))
    assert database.get_category("健身").status == "retired"

    recreated = categories.create_from_decision(
        CategoryDecision(
            path="健身", parent_path="", confidence="high", reason="用户确认",
            reviewed_by="user", create_new=True, description="用户确认的新分类：健身",
        )
    )
    assert recreated.status == "active"
    assert recreated.description == "用户确认的新分类：健身"
    assert (vault / "健身").is_dir()

    child = categories.create_from_decision(
        CategoryDecision(
            path="学习/英语", parent_path="学习", parent_description="用户确认的顶层目录：学习",
            description="英语学习", confidence="high", reason="用户确认",
            reviewed_by="user", create_new=True,
        )
    )
    assert child.status == "active"
    assert database.get_category("学习").status == "active"
    assert (vault / "学习" / "英语").is_dir()
