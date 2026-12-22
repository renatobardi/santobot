from __future__ import annotations

import asyncio
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from santobot.audit import Audit, Event
from santobot.bus import EventBus
from santobot.db import Database
from santobot.redact import REDACTED

GH = "ghp_" + "a1B2c3D4" * 5


class Clock:
    def __init__(self) -> None:
        self.value = datetime(2026, 3, 4, 23, 59, 59, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def audit(db: Database, tmp_path: Path, clock: Clock) -> Audit:
    return Audit(db, tmp_path / "logs", now=clock)


def lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_record_writes_db_and_jsonl(audit: Audit, tmp_path: Path) -> None:
    event = audit.record(
        "tool", agent_id="bob", session_id="s1", task_id=7, payload={"msg": "ação"}
    )
    assert event == Event(
        event.id, "2026-03-04T23:59:59+00:00", "bob", "s1", 7, "tool", {"msg": "ação"}
    )
    path = tmp_path / "logs" / "audit-2026-03-04.jsonl"
    assert lines(path) == [
        {"id": event.id, "ts": event.ts, "agent_id": "bob", "session_id": "s1",
         "task_id": 7, "kind": "tool", "payload": {"msg": "ação"}}
    ]  # fmt: skip
    assert "ação" in path.read_text(encoding="utf-8")
    assert audit.list() == [event]


def test_file_rotates_by_utc_date(audit: Audit, clock: Clock, tmp_path: Path) -> None:
    audit.record("a")
    clock.value = datetime(2026, 3, 5, 0, 0, 1, tzinfo=UTC)
    audit.record("b")
    assert [p.name for p in sorted((tmp_path / "logs").iterdir())] == [
        "audit-2026-03-04.jsonl",
        "audit-2026-03-05.jsonl",
    ]


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_log_permissions(audit: Audit, tmp_path: Path) -> None:
    audit.record("a")
    assert stat.S_IMODE((tmp_path / "logs").stat().st_mode) == 0o700
    path = tmp_path / "logs" / "audit-2026-03-04.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


async def test_redacted_in_all_three_sinks(db: Database, tmp_path: Path, clock: Clock) -> None:
    bus = EventBus()
    audit = Audit(db, tmp_path, bus, now=clock)
    audit.add_secret("web-session-value")

    class Weird:
        def __str__(self) -> str:
            return f"Weird({GH})"

    async with bus.subscribe() as sub:
        event = audit.record(
            "x",
            payload={
                "out": f"{GH} web-session-value",
                "obj": Weird(),
                "raw": b"PASSWORD=zz",
                "path": Path("/tmp/a"),
                "password": "pw",
            },
        )
        published = await asyncio.wait_for(anext(sub), 0.2)
    stored = db.query_one("SELECT payload FROM events")[0]
    logged = (tmp_path / "audit-2026-03-04.jsonl").read_text()
    for blob in (stored, logged, json.dumps(published), json.dumps(event.payload)):
        assert GH not in blob
        assert "web-session-value" not in blob
        assert "zz" not in blob
        assert '"pw"' not in blob
    assert published["payload"] == event.payload == json.loads(stored)
    assert set(published) == {"id", "ts", "agent_id", "session_id", "task_id", "kind", "payload"}
    assert event.payload["out"] == f"{REDACTED} {REDACTED}"
    assert event.payload["path"] == str(Path("/tmp/a"))


def test_unserialisable_values_never_raise(audit: Audit) -> None:
    payload = {(1, 2): {3}, "nan": float("nan"), "bad": "a\ud800b", "when": datetime(2026, 1, 1)}
    event = audit.record("x", payload=payload)  # type: ignore[arg-type]
    assert audit.list() == [event]


def test_truncates_after_redaction(audit: Audit) -> None:
    text = "x" * 19_990 + " " + GH + " " + "y" * 100
    out = audit.record("x", payload={"a": [text]}).payload["a"][0]
    assert "ghp_" not in out
    assert out.startswith("x" * 19_990 + f" {REDACTED}"[:10])
    full = len("x" * 19_990 + f" {REDACTED} " + "y" * 100)
    assert out.endswith(f"…[truncated {full - 20_000} chars]")
    assert len(out.split("…")[0]) == 20_000


def test_jsonl_failure_keeps_db_row_and_raises(db: Database, tmp_path: Path) -> None:
    blocker = tmp_path / "logs"
    blocker.write_text("not a directory")
    audit = Audit(db, blocker)
    with pytest.raises(OSError):
        audit.record("x")
    assert [e.kind for e in audit.list()] == ["x"]


def test_list_filters_and_tail(audit: Audit) -> None:
    a = audit.record("k1", agent_id="a", task_id=1)
    b = audit.record("k2", agent_id="b", task_id=2)
    c = audit.record("k1", agent_id="a", task_id=2)
    assert audit.list() == [a, b, c]
    assert audit.list(agent_id="a") == [a, c]
    assert audit.list(kind="k2") == [b]
    assert audit.list(task_id=2) == [b, c]
    assert audit.list(after_id=a.id) == [b, c]
    assert audit.list(limit=2) == [a, b]
    assert audit.tail(limit=2) == [b, c]
    assert audit.tail(agent_id="a") == [a, c]


async def test_transient_events_only_reach_the_bus(
    db: Database, tmp_path: Path, clock: Clock
) -> None:
    bus = EventBus()
    audit = Audit(db, tmp_path / "logs", bus, now=clock)
    async with bus.subscribe() as sub:
        audit.publish_transient(
            "stream.message", agent_id="bob", task_id=7, payload={"text": f"oi {GH}"}
        )
        published = await asyncio.wait_for(anext(sub), 0.2)
    assert published == {
        "id": None, "ts": "2026-03-04T23:59:59+00:00", "agent_id": "bob", "session_id": None,
        "task_id": 7, "kind": "stream.message", "payload": {"text": f"oi {REDACTED}"},
    }  # fmt: skip
    assert audit.list() == []
    assert not (tmp_path / "logs").exists()


def test_transient_without_a_bus_is_a_no_op(audit: Audit) -> None:
    audit.publish_transient("stream.message", agent_id="bob", payload={"text": "oi"})
    assert audit.list() == []
