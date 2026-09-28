from app.models import CategoryDecision, CategorySpec
from app.organizer_category_policy import (
    registered_category_path,
    safe_new_category_or_inbox,
)


def test_category_policy_maps_spacing_variation_to_registered_path() -> None:
    categories = [
        CategorySpec("AI 知识与原理/学习路线", "AI 知识与原理", "学习路线")
    ]

    assert (
        registered_category_path("AI知识与原理/学习路线", categories)
        == "AI 知识与原理/学习路线"
    )


def test_new_category_policy_requires_stable_parent_and_child_descriptions() -> None:
    decision = CategoryDecision(
        path="软件工程/交付实践",
        confidence="high",
        reason="稳定主题",
        reviewed_by="flash",
        create_new=True,
        parent_path="软件工程",
        description="",
    )

    resolved = safe_new_category_or_inbox(decision, [])

    assert resolved.path == "待归类"
    assert "稳定范围" in resolved.reason
