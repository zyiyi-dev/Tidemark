"""Task database upgrades: one step per schema version.

``STEPS[n]`` turns a version-``n`` database into version ``n + 1``.
``Database.initialize`` runs every step from the file's ``user_version`` up to
``SCHEMA_VERSION`` in one transaction and then requires the current layout, so
an upgrade that fails, or leaves another layout, changes nothing. Steps stay:
a user can skip any number of releases.

The first release starts at ``FIRST_RELEASED_VERSION``. Earlier versions never
left the developer's machine, so they have no steps and are refused.
"""

from __future__ import annotations

from collections.abc import Callable
import sqlite3


FIRST_RELEASED_VERSION = 6

STEPS: dict[int, Callable[[sqlite3.Connection], None]] = {}


def upgrade(conn: sqlite3.Connection, from_version: int, to_version: int) -> None:
    for version in range(from_version, to_version):
        STEPS[version](conn)
