from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import threading
import unicodedata

from app.config import is_hidden_or_reserved_component
from app.fs_utils import replace_synced_temp, write_synced_temp
from app.messages import MessageValueError, msg


MAX_MANIFEST_BYTES = 1_048_576
# One worker owns a data directory, so serializing its own threads is enough.
_manifest_lock = threading.Lock()


@dataclass(frozen=True)
class WorkspaceCategory:
    path: str
    parent_path: str
    description: str


def discover_workspace_categories(vault_root: Path) -> list[WorkspaceCategory]:
    vault = vault_root.resolve(strict=True)
    result: list[WorkspaceCategory] = []
    scan_errors: list[OSError] = []
    normalized_seen: set[str] = set()
    for root, directory_names, _file_names in os.walk(
        vault, followlinks=False, onerror=scan_errors.append
    ):
        root_path = Path(root)
        directory_names[:] = sorted(
            name
            for name in directory_names
            if not is_hidden_or_reserved_component(name)
            and not _part_is_unsafe_only_after_nfkc(name)
            and not (root_path / name).is_symlink()
        )
        for name in directory_names:
            directory = root_path / name
            relative = directory.relative_to(vault)
            path = relative.as_posix()
            normalized = _row_identity(path)
            if normalized in normalized_seen:
                raise MessageValueError(msg("workspace.normalized_collision", path=path))
            normalized_seen.add(normalized)
            parent = relative.parent.as_posix() if relative.parent != Path(".") else ""
            result.append(
                WorkspaceCategory(path, parent, f"用户确认的现有目录：{path}")
            )
    if scan_errors:
        raise scan_errors[0]
    return sorted(result, key=lambda item: item.path.casefold())


def _manifest_present(manifest: Path) -> bool:
    return manifest.is_file() and not manifest.is_symlink()


def _read_manifest(manifest: Path) -> dict:
    if manifest.stat().st_size > MAX_MANIFEST_BYTES:
        raise MessageValueError(msg("workspace.manifest_too_large"))
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise MessageValueError(msg("workspace.manifest_version"))
    # Strict: the App always writes every field read here, so a missing one
    # fails the read instead of being filled in. A format change bumps
    # schema_version and adds an upgrade step.
    categories = payload.get("categories")
    if (
        not isinstance(categories, list)
        or not isinstance(payload.get("author_categories"), dict)
        or not isinstance(payload.get("excluded_category_paths"), list)
        or any(
            not isinstance(item, dict)
            or not isinstance(item.get("path"), str)
            or not isinstance(item.get("description"), str)
            for item in categories
        )
    ):
        raise MessageValueError(msg("workspace.manifest_invalid"))
    return payload


def _merged_category_entries(
    discovered: list[WorkspaceCategory], previous_entries: list
) -> list[dict[str, str]]:
    """Keep user-edited descriptions for directories that still exist."""
    existing = {item["path"]: item["description"] for item in previous_entries}
    return [
        {
            "path": item.path,
            "parent_path": item.parent_path,
            "description": existing.get(item.path) or item.description,
        }
        for item in discovered
    ]


def _active_author_mapping(mapping: dict, active_paths: set[str]) -> dict[str, str]:
    return {
        str(author): str(category)
        for author, category in mapping.items()
        if str(author).strip() and str(category) in active_paths
    }


def _excluded_identities(payload: dict) -> set[str]:
    return {_category_identity(str(path)) for path in payload["excluded_category_paths"]}


def _without_excluded(
    discovered: list[WorkspaceCategory], payload: dict, fallback_path: str
) -> list[WorkspaceCategory]:
    """Drop directories the user left unticked at setup; the fallback always stays."""
    excluded = _excluded_identities(payload)
    return [
        item
        for item in discovered
        if item.path == fallback_path or _category_identity(item.path) not in excluded
    ]


def reconcile_workspace_manifest(
    manifest: Path,
    vault_root: Path,
    fallback_path: str = "待归类",
) -> list[WorkspaceCategory]:
    discovered = discover_workspace_categories(vault_root)
    if not any(item.path == fallback_path for item in discovered):
        raise MessageValueError(msg("workspace.fallback_missing", path=fallback_path))
    if not _manifest_present(manifest):
        return discovered
    with _manifest_lock:
        payload = _read_manifest(manifest)
        discovered = _without_excluded(discovered, payload, fallback_path)
        categories = _merged_category_entries(discovered, payload["categories"])
        original = dict(payload)
        payload["author_categories"] = _active_author_mapping(
            payload["author_categories"], {item.path for item in discovered}
        )
        payload["categories"] = categories
        if payload != original:
            _replace_manifest(manifest, payload)
    return [
        WorkspaceCategory(
            item["path"], item["parent_path"], item["description"]
        )
        for item in categories
    ]


def _category_identity(path: str) -> str:
    parts = []
    for raw in path.split("/"):
        component = unicodedata.normalize("NFKC", raw).strip()
        if component:
            parts.append(component.casefold())
    return "/".join(parts)


def _row_identity(path: str) -> str:
    """database.normalize_category_path's identity: two directories that share it would share a row."""
    return re.sub(r"\s+", " ", _category_identity(path))


def _part_is_literally_unsafe(part: str) -> bool:
    if part in {".", ".."}:
        return True
    normalized = unicodedata.normalize("NFKC", part)
    # A name that becomes reserved only after NFKC is excluded later, not rejected as a literal.
    if normalized != part and is_hidden_or_reserved_component(normalized):
        return False
    return is_hidden_or_reserved_component(part)


def _part_is_unsafe_only_after_nfkc(part: str) -> bool:
    normalized = unicodedata.normalize("NFKC", part)
    return normalized != part and is_hidden_or_reserved_component(normalized)


def _manifest_category_path(raw: object) -> tuple[str, list[str]]:
    if not isinstance(raw, dict):
        raise MessageValueError(msg("workspace.category_invalid"))
    # Keep the manifest's original spelling for the disk lookup.
    path = str(raw["path"]).strip(" /")
    parts = path.split("/") if path else []
    if not parts or any(_part_is_literally_unsafe(part) for part in parts):
        raise MessageValueError(msg("workspace.category_path_invalid"))
    return path, parts


def _is_real_directory_in(vault: Path, path: str) -> bool:
    try:
        target = (vault / path).resolve(strict=True)
    except FileNotFoundError:
        return False
    return vault in target.parents and target.is_dir() and not target.is_symlink()


def load_workspace_categories(manifest: Path, vault_root: Path) -> list[WorkspaceCategory]:
    if not _manifest_present(manifest):
        return []
    payload = _read_manifest(manifest)
    vault = vault_root.resolve(strict=True)
    result: list[WorkspaceCategory] = []
    normalized_seen: set[str] = set()
    for raw in payload["categories"]:
        path, parts = _manifest_category_path(raw)
        if any(_part_is_unsafe_only_after_nfkc(part) for part in parts):
            # Manifests are reconciled. Drop a fullwidth reserved name instead
            # of refusing to start; the real directory is not renamed.
            continue
        normalized = _row_identity(path)
        if normalized in normalized_seen:
            raise MessageValueError(msg("workspace.category_duplicate"))
        normalized_seen.add(normalized)
        if not _is_real_directory_in(vault, path):
            # The manifest is reconciled against the Vault, so a vanished folder is skipped.
            continue
        result.append(
            WorkspaceCategory(
                path=path,
                parent_path="/".join(parts[:-1]),
                description=(raw["description"] or f"用户确认的目录：{path}").strip(),
            )
        )
    return result


def append_confirmed_categories(
    manifest: Path,
    confirmed: list[WorkspaceCategory],
) -> None:
    with _manifest_lock:
        payload = _read_manifest(manifest)
        categories = payload["categories"]
        known = {item["path"] for item in categories}
        # A category the user confirms is no longer one they excluded.
        confirmed_identities = {_category_identity(item.path) for item in confirmed}
        payload["excluded_category_paths"] = [
            path for path in payload["excluded_category_paths"]
            if _category_identity(str(path)) not in confirmed_identities
        ]
        for category in confirmed:
            if category.path in known:
                continue
            categories.append(asdict(category))
            known.add(category.path)
        _replace_manifest(manifest, payload)


def load_author_categories(manifest: Path) -> dict[str, str]:
    if not _manifest_present(manifest):
        return {}
    result: dict[str, str] = {}
    for author, category in _read_manifest(manifest)["author_categories"].items():
        # Authors match by NFKC; the folder keeps its registered spelling so reconcile finds it.
        key = unicodedata.normalize("NFKC", str(author)).strip()
        value = str(category).strip(" /")
        if key and value:
            result[key] = value
    return result


def save_author_category(manifest: Path, author: str, category: str) -> None:
    author = unicodedata.normalize("NFKC", author).strip()
    category = category.strip(" /")
    if not author or not category or not _manifest_present(manifest):
        return
    with _manifest_lock:
        payload = _read_manifest(manifest)
        payload["author_categories"][author] = category
        _replace_manifest(manifest, payload)


def _replace_manifest(manifest: Path, payload: dict) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temp_name = write_synced_temp(
        manifest.parent,
        text,
        prefix=f".{manifest.name}.",
        suffix=".tmp",
    )
    replace_synced_temp(temp_name, manifest)
