"""Task database upgrades: one step per schema version.

``STEPS[n]`` turns a version-``n`` database into version ``n + 1``.
``Database.initialize`` runs every step from the file's ``user_version`` up to
``SCHEMA_VERSION`` in one transaction and then requires the current layout, so
an upgrade that fails, or leaves another layout, changes nothing. Steps stay:
a user can skip any number of releases.
"""

from __future__ import annotations

from collections.abc import Callable
import sqlite3


def _drop_unused_category_rules(conn: sqlite3.Connection) -> None:
    """1 → 2: the category rule columns only ever held "[]"."""
    conn.execute("ALTER TABLE categories DROP COLUMN include_rules_json")
    conn.execute("ALTER TABLE categories DROP COLUMN exclude_rules_json")


STEPS: dict[int, Callable[[sqlite3.Connection], None]] = {
    1: _drop_unused_category_rules,
}


def upgrade(conn: sqlite3.Connection, from_version: int, to_version: int) -> None:
    for version in range(from_version, to_version):
        STEPS[version](conn)
