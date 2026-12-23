"""The agents the user has created, with their permission settings."""

from __future__ import annotations

import builtins
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from santobot.db import Database
from santobot.paths import ensure_private_dir
from santobot.permissions.categories import DEFAULT_CATEGORIES
from santobot.timeutil import to_iso, utcnow

_PERMISSION_MODES = ("ask", "accept_edits", "smart", "full", "full_sandbox")
_EFFECTS = ("allow", "ask", "deny")
# Ids that would be confused with a message author.
_RESERVED_IDS = frozenset({"user", "system", "human"})
_MAX_ID = 40
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


@dataclass(frozen=True)
class Agent:
    id: str
    name: str
    workspace: Path
    model: str | None
    permission_mode: str
    queue_paused: bool
    created_at: str
    proactive: bool
    browser_hidden: bool = False


@dataclass(frozen=True)
class AgentRule:
    id: int
    effect: str
    rule: str


class AgentExists(ValueError):
    pass


def _slug(name: str) -> str:
    plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    slug = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")
    return slug[:_MAX_ID].rstrip("-")


def _check_mode(mode: str) -> None:
    if mode not in _PERMISSION_MODES:
        raise ValueError(f"unknown permission mode: {mode!r}")


def _agent(row: sqlite3.Row) -> Agent:
    return Agent(
        row["id"],
        row["name"],
        Path(row["workspace"]),
        row["model"],
        row["permission_mode"],
        bool(row["queue_paused"]),
        row["created_at"],
        bool(row["proactive"]),
        bool(row["browser_hidden"]),
    )


class AgentStore:
    def __init__(self, db: Database, home: Path, *, now: Callable[[], datetime] = utcnow) -> None:
        self._db = db
        self.home = home.resolve()
        self._now = now

    def create(
        self,
        name: str,
        *,
        workspace: Path | None = None,
        model: str | None = None,
        permission_mode: str = "ask",
    ) -> Agent:
        name = name.strip()
        agent_id = _slug(name)
        if not agent_id or agent_id in _RESERVED_IDS:
            raise ValueError(f"invalid agent name: {name!r}")
        _check_mode(permission_mode)
        if workspace is not None:
            workspace = workspace.expanduser().resolve()
            if not workspace.is_dir():
                raise ValueError(f"workspace is not a directory: {workspace}")
            # Compared as files: one folder may have several names, even without links.
            homes = (path for path in (self.home, *self.home.parents) if path.exists())
            if any(workspace.samefile(path) for path in homes):
                raise ValueError(
                    f"o workspace não pode ser nem conter a pasta de dados do SantoBot: {workspace}"
                )
            own = self.home / "agents" / agent_id / "workspace"  # the one it gets by default
            inside = self.home.exists() and any(
                parent.samefile(self.home) for parent in workspace.parents
            )
            if inside and not (own.exists() and workspace.samefile(own)):
                raise ValueError(
                    f"o workspace não pode ficar dentro da pasta de dados do SantoBot: {workspace}"
                )
        with self._db.transaction():
            if self._db.query_opt(
                "SELECT 1 FROM agents WHERE id = ? OR name = ?", (agent_id, name)
            ):
                raise AgentExists(f"agent already exists: {name!r}")
            if workspace is None:
                workspace = ensure_private_dir(self.agent_dir(agent_id) / "workspace")
            self._db.execute(
                "INSERT INTO agents(id, name, workspace, model, permission_mode, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (agent_id, name, str(workspace), model, permission_mode, to_iso(self._now())),
            )
            self._insert_categories(agent_id, DEFAULT_CATEGORIES)
        return self.get(agent_id)

    def get(self, agent_id: str) -> Agent:
        agent = self.find(agent_id)
        if agent is None:
            raise LookupError(f"no such agent: {agent_id!r}")
        return agent

    def find(self, agent_id: str) -> Agent | None:
        row = self._db.query_opt("SELECT * FROM agents WHERE id = ?", (agent_id,))
        return None if row is None else _agent(row)

    def list(self) -> list[Agent]:
        return [_agent(row) for row in self._db.query("SELECT * FROM agents ORDER BY rowid")]

    def delete(self, agent_id: str) -> None:
        """Forget the agent. Directories stay: the workspace may be a real project."""
        self.get(agent_id)
        self._db.execute("DELETE FROM agents WHERE id = ?", (agent_id,))

    def set_permission_mode(self, agent_id: str, mode: str) -> None:
        _check_mode(mode)
        self.get(agent_id)
        self._db.execute("UPDATE agents SET permission_mode = ? WHERE id = ?", (mode, agent_id))

    def set_model(self, agent_id: str, model: str | None) -> None:
        self.get(agent_id)
        self._db.execute("UPDATE agents SET model = ? WHERE id = ?", (model, agent_id))

    def set_proactive(self, agent_id: str, proactive: bool) -> None:
        self.get(agent_id)
        self._db.execute("UPDATE agents SET proactive = ? WHERE id = ?", (int(proactive), agent_id))

    def set_browser_hidden(self, agent_id: str, hidden: bool) -> None:
        self.get(agent_id)
        self._db.execute(
            "UPDATE agents SET browser_hidden = ? WHERE id = ?", (int(hidden), agent_id)
        )

    def set_queue_paused(self, agent_id: str, paused: bool) -> None:
        self.get(agent_id)
        self._db.execute("UPDATE agents SET queue_paused = ? WHERE id = ?", (int(paused), agent_id))

    def categories(self, agent_id: str) -> frozenset[str]:
        rows = self._db.query(
            "SELECT category FROM agent_categories WHERE agent_id = ?", (agent_id,)
        )
        return frozenset(row["category"] for row in rows)

    def set_categories(self, agent_id: str, categories: Iterable[str]) -> None:
        wanted = dict.fromkeys(categories)
        with self._db.transaction():
            self.get(agent_id)
            self._db.execute("DELETE FROM agent_categories WHERE agent_id = ?", (agent_id,))
            self._insert_categories(agent_id, wanted)

    def _insert_categories(self, agent_id: str, categories: Iterable[str]) -> None:
        for category in categories:
            self._db.execute(
                "INSERT INTO agent_categories(agent_id, category) VALUES (?, ?)",
                (agent_id, category),
            )

    def rules(self, agent_id: str) -> builtins.list[AgentRule]:
        rows = self._db.query(
            "SELECT id, effect, rule FROM agent_rules WHERE agent_id = ? ORDER BY id", (agent_id,)
        )
        return [AgentRule(row["id"], row["effect"], row["rule"]) for row in rows]

    def add_rule(self, agent_id: str, effect: str, rule: str) -> AgentRule:
        if effect not in _EFFECTS:
            raise ValueError(f"unknown rule effect: {effect!r}")
        key = (agent_id, effect, rule)
        with self._db.transaction():
            self.get(agent_id)
            self._db.execute(
                "INSERT OR IGNORE INTO agent_rules(agent_id, effect, rule) VALUES (?, ?, ?)", key
            )
            row = self._db.query_one(
                "SELECT id FROM agent_rules WHERE agent_id = ? AND effect = ? AND rule = ?", key
            )
        return AgentRule(row["id"], effect, rule)

    def remove_rule(self, agent_id: str, rule_id: int) -> bool:
        cursor = self._db.execute(
            "DELETE FROM agent_rules WHERE id = ? AND agent_id = ?", (rule_id, agent_id)
        )
        return cursor.rowcount == 1

    def agent_dir(self, agent_id: str) -> Path:
        if not _SLUG.fullmatch(agent_id):
            raise ValueError(f"invalid agent id: {agent_id!r}")
        path = self.home
        for part in ("", "agents", agent_id):
            path = ensure_private_dir(path / part)
        return path
