from __future__ import annotations

import re
import stat
import unicodedata
from pathlib import Path

from app.config import FALLBACK_CATEGORY_PATH, RESERVED_CATEGORY_NAMES, settings
from app.database import Database, db, normalize_category_path
from app.models import CategoryDecision, CategorySpec


class CategoryError(RuntimeError):
    pass


INVALID_COMPONENT = re.compile(r"[/\\\x00-\x1f]")
_RESERVED_NORMALIZED = frozenset(normalize_category_path(name) for name in RESERVED_CATEGORY_NAMES)
_CATEGORY_REVIEWERS = frozenset({"flash", "user"})


def validate_category_path(path: str, parent_path: str = "") -> str:
    return _validate_category_path(path, parent_path, max_depth=2)


def validate_registered_category_path(path: str) -> str:
    return _validate_category_path(path, "", max_depth=None)


def _validate_category_path(
    path: str,
    parent_path: str = "",
    *,
    max_depth: int | None,
) -> str:
    if "\\" in path or "\\" in parent_path:
        raise CategoryError("分类目录名称不安全")
    cleaned = "/".join(_clean_component(part) for part in path.split("/"))
    parts = cleaned.split("/") if cleaned else []
    if not parts or (max_depth is not None and len(parts) > max_depth):
        raise CategoryError("分类目录只能是一层或两层")
    normalized_parent = _clean_component(parent_path)
    if normalized_parent and (len(parts) != 2 or parts[0] != normalized_parent):
        raise CategoryError("新子目录必须位于指定顶层分类下")
    max_length = 40 if max_depth is not None else None
    if any(_is_unsafe_component(part, max_length) for part in parts):
        raise CategoryError("分类目录名称不安全")
    return cleaned


def _clean_component(value: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value)).strip()


def _is_unsafe_component(part: str, max_length: int | None) -> bool:
    return (
        not part
        or part in {".", ".."}
        or part.startswith(".")
        or INVALID_COMPONENT.search(part) is not None
        or normalize_category_path(part) in _RESERVED_NORMALIZED
        or (max_length is not None and len(part) > max_length)
    )


def _spelled_category_path(path: str, parent_path: str) -> str:
    """Validate a new category; a child keeps its registered parent's spelling on disk."""
    cleaned = validate_category_path(path, parent_path)
    if not parent_path:
        return cleaned
    return f"{parent_path}/{cleaned.rpartition('/')[2]}"


def category_directory(vault_path: Path, relative_path: str) -> Path:
    """Return a registered category directory without following category symlinks.

    NFKC is only for the safety checks; the lookup uses the registered spelling.
    """
    validate_registered_category_path(relative_path)
    root = vault_path.resolve()
    current = root
    for component in relative_path.split("/"):
        current /= component
        if current.is_symlink():
            raise CategoryError("分类目录不得是符号链接")
    target = current.resolve()
    if root not in target.parents:
        raise CategoryError("分类目录越出 Vault")
    return target


class CategoryRegistry:
    def __init__(
        self,
        database: Database | None = None,
        vault_path: Path | None = None,
    ) -> None:
        self.db = database or db
        self.vault_path = (vault_path or settings.vault_path).resolve()

    def initialize(self) -> None:
        if not self.vault_path.is_dir():
            raise CategoryError("Obsidian Vault 不存在")
        fallback = self.db.get_category(FALLBACK_CATEGORY_PATH)
        if fallback is None or fallback.status != "active":
            raise CategoryError("待归类目录未登记或未启用")
        fallback_dir = self._target_dir(FALLBACK_CATEGORY_PATH)
        if not fallback_dir.is_dir():
            raise CategoryError("待归类目录不存在；请先在 App 引导中确认创建或映射")
        if fallback_dir.is_symlink():
            raise CategoryError("待归类目录不得是符号链接")
        for spec in self.db.list_categories(("active",)):
            if spec.path != FALLBACK_CATEGORY_PATH and not self._is_real_directory(spec.path):
                self.db.set_category_status(spec.path, "retired")
        for spec in self.db.list_categories(("pending",)):
            self._recover_pending(spec)

    def _is_real_directory(self, path: str) -> bool:
        """Whether a registered category is still a real directory; transient errors raise."""
        try:
            mode = self._target_dir(path).lstat().st_mode
        except (FileNotFoundError, CategoryError):
            return False
        except OSError as exc:
            raise CategoryError(f"分类目录暂时无法检查：{path}：{exc}") from exc
        return stat.S_ISDIR(mode) and not stat.S_ISLNK(mode)

    def list_active(self) -> list[CategorySpec]:
        return self.db.list_categories(("active",))

    def require_active(self, path: str) -> CategorySpec:
        if normalize_category_path(path) in _RESERVED_NORMALIZED:
            raise CategoryError("Clippings 保留给网页剪藏插件，工作台不得写入")
        spec = self.db.get_category(path)
        if spec is None or spec.status != "active":
            raise CategoryError(f"目标分类未登记或未启用：{path}")
        target = self._target_dir(spec.path)
        if not target.is_dir():
            raise CategoryError(f"目标分类目录不存在：{spec.path}")
        return spec

    def create_from_decision(self, decision: CategoryDecision) -> CategorySpec:
        if (
            not decision.create_new
            or decision.confidence != "high"
            or decision.reviewed_by not in _CATEGORY_REVIEWERS
        ):
            raise CategoryError("新目录必须经过高置信度建议和用户确认")
        if decision.reviewed_by == "user":
            chosen = self._user_chosen_category(decision)
            if chosen is not None:
                return chosen
        parent_path, path = self._validated_child_request(decision)
        parent, parent_created = self._ensure_parent(parent_path, decision)
        decision.parent_path = parent.path
        decision.path = _spelled_category_path(path, parent.path)
        try:
            return self._create_category(
                CategorySpec(
                    path=decision.path,
                    parent_path=parent.path,
                    description=decision.description,
                    source="auto",
                    status="pending",
                    creation_reason=decision.reason,
                )
            )
        except Exception:
            if parent_created:
                self._rollback_empty_category(parent)
            raise

    def _user_chosen_category(self, decision: CategoryDecision) -> CategorySpec | None:
        """Reuse an active category or create a new top level; None means a child request."""
        path = validate_registered_category_path(decision.path)
        existing = self.db.get_category_by_normalized_path(normalize_category_path(path))
        if existing is not None and existing.status == "active":
            return self.require_active(existing.path)
        if decision.parent_path.strip() or "/" in path:
            return None
        path = validate_category_path(path)
        if not decision.description:
            raise CategoryError("新分类缺少稳定的范围说明")
        return self._create_category(
            CategorySpec(
                path=path,
                parent_path="",
                description=decision.description,
                source="user",
                status="pending",
                creation_reason=decision.reason,
            )
        )

    @staticmethod
    def _validated_child_request(decision: CategoryDecision) -> tuple[str, str]:
        if not decision.parent_path.strip():
            raise CategoryError("新领域必须明确一个顶层父目录")
        parent_path = validate_category_path(decision.parent_path)
        if (
            not parent_path
            or "/" in parent_path
            or normalize_category_path(parent_path) == normalize_category_path(FALLBACK_CATEGORY_PATH)
        ):
            raise CategoryError("新领域必须明确一个顶层父目录")
        path = validate_category_path(decision.path, parent_path)
        if "/" not in path:
            raise CategoryError("新领域必须创建为父目录下的一层子目录")
        if not decision.description:
            raise CategoryError("新分类缺少稳定的范围说明")
        return parent_path, path

    def _ensure_parent(
        self, parent_path: str, decision: CategoryDecision
    ) -> tuple[CategorySpec, bool]:
        """Return an active top-level parent and whether this call created it."""
        parent = self.db.get_category_by_normalized_path(normalize_category_path(parent_path))
        if parent is None or parent.status == "retired":
            if not decision.parent_description:
                raise CategoryError("新父目录缺少稳定的范围说明")
            created = self._create_category(
                CategorySpec(
                    path=parent_path,
                    parent_path="",
                    description=decision.parent_description,
                    source="auto",
                    status="pending",
                    creation_reason=decision.reason,
                )
            )
            return created, True
        if "/" in parent.path:
            raise CategoryError("只允许在顶层分类下创建一层子目录")
        if parent.status == "active":
            return self.require_active(parent.path), False
        if parent.status == "pending":
            return self._recover_pending(parent), False
        raise CategoryError("父分类已停用或创建失败")

    def _create_category(self, spec: CategorySpec) -> CategorySpec:
        path = _spelled_category_path(spec.path, spec.parent_path)
        normalized = normalize_category_path(path)
        existing = self.db.get_category_by_normalized_path(normalized)
        if existing is not None and existing.status != "retired":
            return self._reuse_registered(existing, spec, "同名分类已停用或创建失败")

        target = self._target_dir(path)
        if target.exists():
            raise CategoryError("目标目录已存在但未登记，拒绝自动接管")
        reserved, created = self.db.reserve_category(spec, normalized)
        if not created:
            return self._reuse_registered(reserved, spec, "分类路径已被其他定义占用")

        try:
            target.mkdir()
        except FileExistsError:
            current = self.db.get_category(path)
            if current is not None and current.status in {"pending", "active"} and target.is_dir():
                return self.db.set_category_status(path, "active")
            self.db.set_category_status(path, "failed")
            raise CategoryError("分类目录创建发生冲突")
        except Exception:
            self.db.set_category_status(path, "failed")
            raise
        return self.db.set_category_status(path, "active")

    def _reuse_registered(
        self, registered: CategorySpec, requested: CategorySpec, unusable_message: str
    ) -> CategorySpec:
        self._require_compatible_definition(registered, requested)
        if registered.status == "active":
            return self.require_active(registered.path)
        if registered.status == "pending":
            return self._recover_pending(registered)
        raise CategoryError(unusable_message)

    @staticmethod
    def _normalized_description(description: str) -> str:
        return re.sub(r"\s+", " ", description).strip().casefold()

    @classmethod
    def _require_compatible_definition(
        cls,
        existing: CategorySpec,
        requested: CategorySpec,
    ) -> None:
        if normalize_category_path(existing.parent_path) != normalize_category_path(
            requested.parent_path
        ):
            raise CategoryError("同名分类已存在但父目录不同")
        if (
            existing.source == "auto"
            and cls._normalized_description(existing.description)
            != cls._normalized_description(requested.description)
        ):
            raise CategoryError("同名分类已存在但范围定义不同")

    def _rollback_empty_category(self, spec: CategorySpec) -> None:
        target = self._target_dir(spec.path)
        try:
            target.rmdir()
        except OSError:
            return
        self.db.set_category_status(spec.path, "failed")

    def _recover_pending(self, spec: CategorySpec) -> CategorySpec:
        path = _spelled_category_path(spec.path, spec.parent_path)
        if spec.parent_path:
            parent = self.db.get_category(spec.parent_path)
            if parent is None or parent.status != "active" or "/" in parent.path:
                return self.db.set_category_status(path, "failed")
        target = self._target_dir(path)
        try:
            if target.exists() and not target.is_dir():
                raise CategoryError("分类路径被文件占用")
            target.mkdir(exist_ok=True)
        except Exception:
            return self.db.set_category_status(path, "failed")
        return self.db.set_category_status(path, "active")

    def _target_dir(self, relative_path: str) -> Path:
        return category_directory(self.vault_path, relative_path)
