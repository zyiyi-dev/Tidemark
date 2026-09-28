from __future__ import annotations

import re

from app.categories import (
    CategoryError,
    normalize_category_path,
    validate_category_path,
)
from app.config import FALLBACK_CATEGORY_PATH
from app.models import CategoryDecision, CategorySpec


def category_catalog(categories: list[CategorySpec]) -> str:
    return "\n".join(
        f"- {item.path}：{item.description}"
        for item in sorted(categories, key=lambda spec: (spec.path.count("/"), spec.path))
        if item.path != FALLBACK_CATEGORY_PATH
    )


def registered_category_path(path: str, categories: list[CategorySpec]) -> str:
    normalized = normalize_category_path(path)
    if not normalized:
        return ""
    exact_matches = [
        item.path for item in categories if normalize_category_path(item.path) == normalized
    ]
    if len(exact_matches) == 1:
        return exact_matches[0]
    compact = re.sub(r"\s+", "", normalized)
    compact_matches = [
        item.path
        for item in categories
        if re.sub(r"\s+", "", normalize_category_path(item.path)) == compact
    ]
    return compact_matches[0] if len(compact_matches) == 1 else ""


def inbox_decision(
    decision: CategoryDecision,
    reason: str,
    *,
    preserve_suggestion: bool = False,
) -> CategoryDecision:
    detail = decision.reason.strip()
    fallback = normalize_category_path(FALLBACK_CATEGORY_PATH)
    path = normalize_category_path(decision.path)
    candidate = decision.candidate_path.strip().strip("/")
    if path != fallback:
        candidate = decision.path.strip().strip("/") or candidate
    return CategoryDecision(
        path=FALLBACK_CATEGORY_PATH,
        confidence="low",
        # Resolving an inbox decision again must not stack the prefix.
        reason=detail if detail.startswith(reason) else reason + (f" {detail}" if detail else ""),
        candidate_path=candidate,
        secondary_path=decision.secondary_path,
        reviewed_by="flash",
        create_new=bool(preserve_suggestion and decision.create_new),
        parent_path=decision.parent_path if preserve_suggestion else "",
        parent_description=decision.parent_description if preserve_suggestion else "",
        description=decision.description if preserve_suggestion else "",
    )


def _first_level_new_category(
    decision: CategoryDecision,
    categories: list[CategorySpec],
) -> CategoryDecision | None:
    raw_path = (decision.path or "").strip().strip("/")
    parent_raw = (decision.parent_path or "").strip().strip("/")
    if parent_raw or not raw_path or "/" in raw_path:
        return None
    try:
        path = validate_category_path(raw_path)
    except CategoryError as exc:
        return inbox_decision(decision, f"新目录路径不安全：{exc}。")
    registered = registered_category_path(path, categories)
    if registered:
        if normalize_category_path(registered) == normalize_category_path(
            FALLBACK_CATEGORY_PATH
        ):
            return inbox_decision(decision, "待归类不能作为新建目录。")
        decision.path = registered
        decision.parent_path = ""
        decision.create_new = False
        decision.reviewed_by = "flash"
        return decision
    if not decision.description:
        return inbox_decision(decision, "未说明新目录的稳定范围。")
    decision.path = path
    decision.parent_path = ""
    decision.create_new = True
    decision.reviewed_by = "flash"
    return decision


def safe_new_category_or_inbox(
    decision: CategoryDecision,
    categories: list[CategorySpec],
) -> CategoryDecision:
    first_level = _first_level_new_category(decision, categories)
    if first_level is not None:
        return first_level
    try:
        parent_path = validate_category_path(decision.parent_path)
        path = validate_category_path(decision.path, parent_path)
    except CategoryError as exc:
        return inbox_decision(decision, f"新目录路径不安全：{exc}。")
    if (
        not parent_path
        or "/" in parent_path
        or "/" not in path
        or normalize_category_path(parent_path) == normalize_category_path(FALLBACK_CATEGORY_PATH)
    ):
        return inbox_decision(decision, "未给出清晰的父目录与子目录关系。")
    registered_parent = registered_category_path(parent_path, categories)
    if registered_parent:
        if registered_parent == FALLBACK_CATEGORY_PATH or "/" in registered_parent:
            return inbox_decision(decision, "指定的父目录不是顶层目录。")
        parent_path = registered_parent
        try:
            path = validate_category_path(path, parent_path)
        except CategoryError as exc:
            return inbox_decision(decision, f"子目录路径不安全：{exc}。")
    elif not decision.parent_description:
        return inbox_decision(decision, "未说明新父目录的稳定范围。")
    if not decision.description:
        return inbox_decision(decision, "未说明新子目录的稳定范围。")
    decision.parent_path = parent_path
    decision.path = path
    decision.create_new = True
    decision.reviewed_by = "flash"
    return decision
