from __future__ import annotations

import os
import stat
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from santobot.agents import AgentExists, AgentStore
from santobot.db import Database


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path.resolve() / "home"


@pytest.fixture
def store(db: Database, home: Path) -> AgentStore:
    return AgentStore(db, home, now=lambda: datetime(2026, 1, 1, tzinfo=UTC))


def test_create_with_defaults(store: AgentStore, home: Path) -> None:
    agent = store.create("  Pesquisa & Ação!  ")
    assert agent.id == "pesquisa-acao"
    assert agent.name == "Pesquisa & Ação!"
    assert agent.workspace == home / "agents" / "pesquisa-acao" / "workspace"
    assert agent.workspace.is_dir()
    assert (agent.model, agent.permission_mode, agent.queue_paused) == (None, "ask", False)
    assert agent.created_at == "2026-01-01T00:00:00+00:00"
    assert store.get(agent.id) == agent == store.find(agent.id)
    assert store.categories(agent.id) == frozenset({"workspace_read", "santo_read"})


def test_slug_is_capped_and_trimmed(store: AgentStore) -> None:
    assert store.create("a" * 39 + " bcd").id == "a" * 39


@pytest.mark.parametrize("name", ["", "!!!", "日本", "User", "SYSTEM", " human "])
def test_create_rejects_bad_names(store: AgentStore, name: str) -> None:
    with pytest.raises(ValueError):
        store.create(name)
    assert store.list() == []


def test_duplicate_id_or_name(store: AgentStore) -> None:
    store.create("Bob")
    for name in ("Bob", "bob!", "BOB"):
        with pytest.raises(AgentExists):
            store.create(name)


def test_given_workspace(
    store: AgentStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "proj").mkdir()
    monkeypatch.chdir(tmp_path)
    agent = store.create("p", workspace=Path("proj"), model="m", permission_mode="smart")
    assert agent.workspace == (tmp_path / "proj").resolve()
    assert (agent.model, agent.permission_mode) == ("m", "smart")


def test_bad_workspace_or_mode(store: AgentStore, tmp_path: Path) -> None:
    (tmp_path / "file").write_text("")
    for workspace in (tmp_path / "missing", tmp_path / "file"):
        with pytest.raises(ValueError):
            store.create("p", workspace=workspace)
    with pytest.raises(ValueError):
        store.create("p", permission_mode="yolo")
    assert store.list() == []


def test_workspace_may_not_contain_the_home(store: AgentStore, home: Path) -> None:
    (home / "agents").mkdir(parents=True)
    link = home.parent / "link"
    link.symlink_to(home)
    for workspace in (home, home.parent, Path(home.anchor), link):  # the root of its own drive
        with pytest.raises(ValueError, match="dados do SantoBot"):
            store.create("p", workspace=workspace)
    assert store.list() == []
    (home.parent / "home-2").mkdir()
    store.create("p", workspace=home.parent / "home-2")


def test_workspace_may_not_be_inside_the_home(store: AgentStore, home: Path) -> None:
    for name in ("audit", "agents/q", "agents/other/workspace", "agents/q/workspace/sub"):
        (home / name).mkdir(parents=True, exist_ok=True)
        link = home.parent / f"link-{name.replace('/', '-')}"
        link.symlink_to(home / name)
        for workspace in (home / name, link):
            with pytest.raises(ValueError, match="dados do SantoBot"):
                store.create("q", workspace=workspace)
    assert store.list() == []
    own = home / "agents" / "q" / "workspace"  # what it would get by default
    assert store.create("q", workspace=own).workspace == own


@pytest.mark.skipif(not Path("/System/Volumes/Data").exists(), reason="macOS firmlinks")
def test_workspace_may_not_contain_the_home_under_another_name(
    store: AgentStore, home: Path
) -> None:
    home.mkdir()
    alias = Path("/System/Volumes/Data") / home.parent.relative_to("/")
    with pytest.raises(ValueError, match="dados do SantoBot"):
        store.create("p", workspace=alias)


def test_missing_agent(store: AgentStore) -> None:
    assert store.find("nope") is None
    with pytest.raises(LookupError):
        store.get("nope")
    for call in (
        lambda: store.delete("nope"),
        lambda: store.set_model("nope", "m"),
        lambda: store.set_queue_paused("nope", True),
        lambda: store.set_permission_mode("nope", "ask"),
        lambda: store.set_categories("nope", []),
        lambda: store.add_rule("nope", "allow", "Exec(ls)"),
    ):
        with pytest.raises(LookupError):
            call()


def test_list_in_creation_order(store: AgentStore) -> None:
    created = [store.create(name) for name in ("zed", "amy")]
    assert store.list() == created


def test_setters(store: AgentStore) -> None:
    agent = store.create("a")
    store.set_permission_mode("a", "full_sandbox")
    store.set_model("a", "opus")
    store.set_queue_paused("a", True)
    assert store.get("a") == replace(
        agent, permission_mode="full_sandbox", model="opus", queue_paused=True
    )
    store.set_model("a", None)
    assert store.get("a").model is None
    with pytest.raises(ValueError):
        store.set_permission_mode("a", "bypass")


def test_set_categories_replaces(store: AgentStore) -> None:
    store.create("a")
    store.set_categories("a", ["shell_read", "shell_read"])
    assert store.categories("a") == frozenset({"shell_read"})
    store.set_categories("a", [])
    assert store.categories("a") == frozenset()


def test_set_categories_is_atomic(store: AgentStore) -> None:
    store.create("a")
    before = store.categories("a")
    with pytest.raises(Exception, match="NOT NULL"):
        store.set_categories("a", ["x", None])  # type: ignore[list-item]
    assert store.categories("a") == before


def test_rules(store: AgentStore) -> None:
    store.create("a")
    store.create("b")
    rule = store.add_rule("a", "allow", "Exec(pytest)")
    assert (rule.effect, rule.rule) == ("allow", "Exec(pytest)")
    assert store.add_rule("a", "allow", "Exec(pytest)") == rule
    assert store.rules("a") == [rule]
    with pytest.raises(ValueError):
        store.add_rule("a", "maybe", "x")
    assert store.remove_rule("b", rule.id) is False
    assert store.remove_rule("a", rule.id) is True
    assert store.remove_rule("a", rule.id) is False


def test_delete_cascades_but_keeps_directories(store: AgentStore, db: Database) -> None:
    agent = store.create("a")
    store.add_rule("a", "deny", "x")
    db.execute("INSERT INTO memories(agent_id, content, created_at) VALUES ('a', 'word', 'x')")
    store.delete("a")
    assert store.find("a") is None
    assert agent.workspace.is_dir()
    for table in ("agent_rules", "agent_categories", "memories"):
        assert db.query(f"SELECT * FROM {table}") == []  # noqa: S608
    assert db.query("SELECT * FROM memories_fts WHERE memories_fts MATCH 'word'") == []


def test_agent_dir(store: AgentStore, home: Path) -> None:
    path = store.agent_dir("a")
    assert path == home / "agents" / "a"
    assert path.is_dir()
    if os.name == "posix":
        for directory in (home, home / "agents", path):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700


@pytest.mark.parametrize("bad", ["", "..", "../x", "a/b", "A"])
def test_agent_dir_rejects_non_slugs(store: AgentStore, bad: str) -> None:
    with pytest.raises(ValueError):
        store.agent_dir(bad)


def test_the_browser_is_visible_until_the_person_hides_it(db: Database, tmp_path: Path) -> None:
    agents = AgentStore(db, tmp_path / "home")
    assert agents.create("Ana").browser_hidden is False
    agents.set_browser_hidden("ana", True)
    assert agents.get("ana").browser_hidden is True
