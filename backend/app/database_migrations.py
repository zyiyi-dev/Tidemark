"""Task database upgrades: one step per schema version.

``STEPS[n]`` turns a version-``n`` database into version ``n + 1``.
``Database.initialize`` runs every step from the file's ``user_version`` up to
``SCHEMA_VERSION`` in one transaction and then requires the current layout, so
an upgrade that fails, or leaves another layout, changes nothing. Steps stay:
a user can skip any number of releases.
"""

from __future__ import annotations

from collections.abc import Callable
import json
import sqlite3


def _drop_unused_category_rules(conn: sqlite3.Connection) -> None:
    """1 → 2: the category rule columns only ever held "[]"."""
    conn.execute("ALTER TABLE categories DROP COLUMN include_rules_json")
    conn.execute("ALTER TABLE categories DROP COLUMN exclude_rules_json")


def _rename_skill_stage_label(conn: sqlite3.Connection) -> None:
    """2 → 3: jobs stopped while writing keep the stage label from when the rules were a Skill."""
    conn.execute("UPDATE jobs SET stage=? WHERE stage=?", ("生成知识文章", "按 Skill 生成知识文章"))


def _rename_douyin_download_stage_label(conn: sqlite3.Connection) -> None:
    """3 → 4: the download stage gets the picture too and names its platform."""
    conn.execute("UPDATE jobs SET stage=? WHERE stage=?", ("获取抖音视频", "下载抖音音频"))


def _record_chinese_note_language(conn: sqlite3.Connection) -> None:
    """4 → 5: every job carries the note language it was submitted with; earlier ones wrote Chinese.

    Details that are not a JSON object are left as they are: reading them already yields no details.
    """
    rows = conn.execute("SELECT id, details_json FROM jobs").fetchall()
    for job_id, raw in rows:
        try:
            details = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(details, dict) and "note_language" not in details:
            details["note_language"] = "zh"
            conn.execute(
                "UPDATE jobs SET details_json=? WHERE id=?",
                (json.dumps(details, ensure_ascii=False), job_id),
            )


STEPS: dict[int, Callable[[sqlite3.Connection], None]] = {
    1: _drop_unused_category_rules,
    2: _rename_skill_stage_label,
    3: _rename_douyin_download_stage_label,
    4: _record_chinese_note_language,
}


def upgrade(conn: sqlite3.Connection, from_version: int, to_version: int) -> None:
    for version in range(from_version, to_version):
        STEPS[version](conn)
