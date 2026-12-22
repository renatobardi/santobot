from __future__ import annotations

from datetime import UTC, datetime

import pytest

from santobot.db import Database
from santobot.memory import MemoryStore

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def store(db: Database) -> MemoryStore:
    for name in ("alice", "bob"):
        db.execute(
            "INSERT INTO agents(id, name, workspace, created_at) VALUES (?, ?, '/w', 'x')",
            (name, name),
        )
    return MemoryStore(db, now=lambda: NOW)


def test_remember(store: MemoryStore) -> None:
    memory = store.remember("alice", "likes tea", ["Food", "a b", "x_1-y", "food", ""])
    assert (memory.agent_id, memory.content) == ("alice", "likes tea")
    assert memory.tags == ("food", "x_1-y")
    assert memory.created_at == "2026-01-01T00:00:00+00:00"
    assert store.list("alice") == [memory]


@pytest.mark.parametrize("content", ["", "  \n\t", "x" * 10_001])
def test_remember_rejects_bad_content(store: MemoryStore, content: str) -> None:
    with pytest.raises(ValueError):
        store.remember("alice", content)


def test_remember_accepts_max_length(store: MemoryStore) -> None:
    assert len(store.remember("alice", "x" * 10_000).content) == 10_000


def test_list_newest_first_with_limit(store: MemoryStore) -> None:
    ids = [store.remember("alice", f"n{i}").id for i in range(3)]
    assert [m.id for m in store.list("alice", limit=2)] == ids[:0:-1]


def test_search_diacritics_and_tags(store: MemoryStore) -> None:
    memory = store.remember("alice", "Reunião de planejamento", ["work"])
    assert store.search("alice", "reuniao") == [memory]
    assert store.search("alice", "work") == [memory]


def test_search_ranks_best_first_and_limits(store: MemoryStore) -> None:
    weak = store.remember("alice", "python is one of many words in this long sentence here")
    strong = store.remember("alice", "python python python")
    assert store.search("alice", "python") == [strong, weak]
    assert store.search("alice", "python", limit=1) == [strong]


def test_search_and_then_or(store: MemoryStore) -> None:
    both = store.remember("alice", "green apple")
    one = store.remember("alice", "green pear")
    assert store.search("alice", "green apple") == [both]
    assert {m.id for m in store.search("alice", "apple pear")} == {both.id, one.id}


@pytest.mark.parametrize(
    "query", ['"', 'a"b', "NEAR(", "content:x", "-x", "x*", "AND", "(", "^a", "a\x00b", "OR OR"]
)
def test_search_is_safe_against_fts_syntax(store: MemoryStore, query: str) -> None:
    store.remember("alice", "something")
    store.search("alice", query)


@pytest.mark.parametrize("query", ["", "   ", '"" -- ()', "_"])
def test_search_without_tokens_is_empty(store: MemoryStore, query: str) -> None:
    store.remember("alice", "something _")
    assert store.search("alice", query) == []


def test_fts_operators_are_literal(store: MemoryStore) -> None:
    store.remember("alice", "apple")
    assert store.search("alice", "zzz* NOT") == []


def test_isolation_between_agents(store: MemoryStore) -> None:
    mine = store.remember("alice", "alice secret plan")
    theirs = store.remember("bob", "bob plan")
    assert store.search("bob", "secret") == []
    assert store.search("bob", "alice plan") == [theirs]  # OR fallback stays scoped
    assert store.list("bob") == [theirs]
    assert store.forget("bob", mine.id) is False
    assert store.search("alice", "secret") == [mine]


def test_secrets_are_not_stored(store: MemoryStore) -> None:
    secret = "ghp_" + "a1B2" * 9
    memory = store.remember("alice", f"deploy token {secret}")
    assert memory.content == "deploy token [REDACTED]"
    assert store.list("alice") == [memory]
    assert store.search("alice", "deploy") == [memory]


def test_forget(store: MemoryStore) -> None:
    memory = store.remember("alice", "temporary fact")
    assert store.forget("alice", memory.id) is True
    assert store.forget("alice", memory.id) is False
    assert store.search("alice", "temporary") == []
    assert store.list("alice") == []
