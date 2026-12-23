"""The notices that tell the person an agent needs them, and which of them they want."""

from __future__ import annotations

from collections.abc import Collection

from santobot.db import Database

KINDS = ("approvals", "requests", "routines")


class Notices:
    def __init__(self, db: Database) -> None:
        self._db = db

    def enabled(self) -> set[str]:
        return set(KINDS) - {row["kind"] for row in self._db.query("SELECT kind FROM notices_off")}

    def keep(self, kinds: Collection[str]) -> None:
        """Turn on exactly ``kinds``, which the caller has checked against ``KINDS``."""
        with self._db.transaction():
            self._db.execute("DELETE FROM notices_off")
            for kind in KINDS:
                if kind not in kinds:
                    self._db.execute("INSERT INTO notices_off(kind) VALUES (?)", (kind,))
