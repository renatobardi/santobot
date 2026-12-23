"""The notices that tell the person an agent needs them, and which of them they want."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from santobot.agents import AgentStore
from santobot.db import Database
from santobot.taskqueue import TaskQueue

KINDS = ("approvals", "requests", "routines")


class Notices:
    def __init__(self, db: Database, agents: AgentStore, queue: TaskQueue) -> None:
        self._db = db
        self._agents = agents
        self._queue = queue

    def enabled(self) -> set[str]:
        return set(KINDS) - {row["kind"] for row in self._db.query("SELECT kind FROM notices_off")}

    def keep(self, kinds: Collection[str]) -> None:
        """Turn on exactly ``kinds``, which the caller has checked against ``KINDS``."""
        with self._db.transaction():
            self._db.execute("DELETE FROM notices_off")
            for kind in KINDS:
                if kind not in kinds:
                    self._db.execute("INSERT INTO notices_off(kind) VALUES (?)", (kind,))

    def about(self, event: dict[str, Any]) -> dict[str, Any] | None:
        """What to tell the person about a bus event, if anything.

        The text is a fixed template around the agent's name, which the person chose: nothing
        written by an agent, a page, a command or a file ever gets into a notice.
        """
        match event["kind"]:
            case "approval.requested":
                kind, text = "approvals", "{} pede aprovação"
            case "browser.takeover_requested":
                kind, text = "approvals", "{} pede que você assuma o navegador"
            case "browser.takeover_reminder":
                kind, text = "approvals", "O navegador de {} continua com você"
            case "task.finished":
                status = event["payload"]["status"]
                if status not in ("done", "failed"):
                    return None
                kind = "requests"
                ending = "concluído" if status == "done" else "falhou"
                text = f"Pedido para {{}} {ending}"
            case "routine.failed" | "routine.timeout":
                kind, text = "routines", "Rotina de {} falhou"
            case _:
                return None
        agent = self._agents.find(event["agent_id"])
        if agent is None or kind not in self.enabled():
            return None
        # The person's own, by the panel or by the command line.
        if kind == "requests" and self._queue.get(event["task_id"]).source not in ("user", "cli"):
            return None
        own = f"/agents/{agent.id}"
        url, seen_on = {
            "approvals": ("/approvals", ["/approvals", own]),
            "requests": (own, [own]),
            "routines": (own, ["/routines"]),  # a print run shows nowhere else
        }[kind]
        return {"text": text.format(agent.name), "url": url, "seen_on": seen_on}
