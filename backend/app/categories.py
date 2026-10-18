from __future__ import annotations

import re
import stat
import unicodedata
from pathlib import Path

from app.config import FALLBACK_CATEGORY_PATH, RESERVED_CATEGORY_NAMES, settings
from app.database import Database, db, normalize_category_path
from app.messages import Message, MessageRuntimeError, msg
from app.models import CategoryDecision, CategorySpec


class CategoryError(MessageRuntimeError):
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
        raise CategoryError(msg("category.name_unsafe"))
    cleaned = "/".join(_clean_component(part) for part in path.split("/"))
    parts = cleaned.split("/") if cleaned else []
    if not parts or (max_depth is not None and len(parts) > max_depth):
        raise CategoryError(msg("category.depth"))
    normalized_parent = _clean_component(parent_path)
    if normalized_parent and (len(parts) != 2 or parts[0] != normalized_parent):
        raise CategoryError(msg("category.child_outside_parent"))
    max_length = 40 if max_depth is not None else None
    if any(_is_unsafe_component(part, max_length) for part in parts):
        raise CategoryError(msg("category.name_unsafe"))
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
            raise CategoryError(msg("category.symlink"))
    target = current.resolve()
    if root not in target.parents:
        raise CategoryError(msg("category.outside_vault"))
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
            raise CategoryError(msg("category.vault_missing"))
        fallback = self.db.get_category(FALLBACK_CATEGORY_PATH)
        if fallback is None or fallback.status != "active":
            raise CategoryError(msg("category.inbox_not_registered"))
        fallback_dir = self._target_dir(FALLBACK_CATEGORY_PATH)
        if not fallback_dir.is_dir():
            raise CategoryError(msg("category.inbox_missing"))
        if fallback_dir.is_symlink():
            raise CategoryError(msg("category.inbox_symlink"))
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
            raise CategoryError(msg("category.check_failed", path=path, error=type(exc).__name__)) from exc
        return stat.S_ISDIR(mode) and not stat.S_ISLNK(mode)

    def list_active(self) -> list[CategorySpec]:
        return self.db.list_categories(("active",))

    def require_active(self, path: str) -> CategorySpec:
        if normalize_category_path(path) in _RESERVED_NORMALIZED:
            raise CategoryError(msg("category.clippings_reserved"))
        spec = self.db.get_category(path)
        if spec is None or spec.status != "active":
            raise CategoryError(msg("category.not_active", path=path))
        target = self._target_dir(spec.path)
        if not target.is_dir():
            raise CategoryError(msg("category.folder_missing", path=spec.path))
        return spec

    def create_from_decision(self, decision: CategoryDecision) -> CategorySpec:
        if (
            not decision.create_new
            or decision.confidence != "high"
            or decision.reviewed_by not in _CATEGORY_REVIEWERS
        ):
            raise CategoryError(msg("category.new_needs_confirmation"))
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
            raise CategoryError(msg("category.scope_missing"))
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
            raise CategoryError(msg("category.parent_required"))
        parent_path = validate_category_path(decision.parent_path)
        if (
            not parent_path
            or "/" in parent_path
            or normalize_category_path(parent_path) == normalize_category_path(FALLBACK_CATEGORY_PATH)
        ):
            raise CategoryError(msg("category.parent_required"))
        path = validate_category_path(decision.path, parent_path)
        if "/" not in path:
            raise CategoryError(msg("category.child_depth"))
        if not decision.description:
            raise CategoryError(msg("category.scope_missing"))
        return parent_path, path

    def _ensure_parent(
        self, parent_path: str, decision: CategoryDecision
    ) -> tuple[CategorySpec, bool]:
        """Return an active top-level parent and whether this call created it."""
        parent = self.db.get_category_by_normalized_path(normalize_category_path(parent_path))
        if parent is None or parent.status == "retired":
            if not decision.parent_description:
                raise CategoryError(msg("category.parent_scope_missing"))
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
            raise CategoryError(msg("category.child_only_under_top"))
        if parent.status == "active":
            return self.require_active(parent.path), False
        if parent.status == "pending":
            return self._recover_pending(parent), False
        raise CategoryError(msg("category.parent_unusable"))

    def _create_category(self, spec: CategorySpec) -> CategorySpec:
        path = _spelled_category_path(spec.path, spec.parent_path)
        normalized = normalize_category_path(path)
        existing = self.db.get_category_by_normalized_path(normalized)
        if existing is not None and existing.status != "retired":
            return self._reuse_registered(existing, spec, msg("category.same_name_unusable"))

        target = self._target_dir(path)
        if target.exists():
            raise CategoryError(msg("category.unregistered_exists"))
        reserved, created = self.db.reserve_category(spec, normalized)
        if not created:
            return self._reuse_registered(reserved, spec, msg("category.path_taken"))

        try:
            target.mkdir()
        except FileExistsError:
            current = self.db.get_category(path)
            if current is not None and current.status in {"pending", "active"} and target.is_dir():
                return self.db.set_category_status(path, "active")
            self.db.set_category_status(path, "failed")
            raise CategoryError(msg("category.create_conflict"))
        except Exception:
            self.db.set_category_status(path, "failed")
            raise
        return self.db.set_category_status(path, "active")

    def _reuse_registered(
        self, registered: CategorySpec, requested: CategorySpec, unusable_message: Message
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
            raise CategoryError(msg("category.parent_differs"))
        if (
            existing.source == "auto"
            and cls._normalized_description(existing.description)
            != cls._normalized_description(requested.description)
        ):
            raise CategoryError(msg("category.scope_differs"))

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
                raise CategoryError(msg("category.path_is_file"))
            target.mkdir(exist_ok=True)
        except Exception:
            return self.db.set_category_status(path, "failed")
        return self.db.set_category_status(path, "active")

    def _target_dir(self, relative_path: str) -> Path:
        return category_directory(self.vault_path, relative_path)
