"""Changes in the UI while an agent may be the one clicking."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from fastapi import APIRouter

from santobot.web import quiet
from web import Form, Reply, Site, eventually

BUSY = "entrada sintética recente: aguarde 4 s"


class Clock:
    now = 1000.0
    last: float | None = None


@pytest.fixture
async def clock(site: Site, monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Ana exists; nothing was clicked until ``last`` is set."""
    clock = Clock()
    monkeypatch.setattr(quiet, "monotonic", lambda: clock.now)
    monkeypatch.setattr(site.core.computer, "last_input_at", lambda: clock.last)
    site.core.create_agent("Ana")
    return clock


@pytest.fixture
async def pending(site: Site, clock: Clock) -> AsyncIterator[list[int]]:
    asking = [
        asyncio.create_task(site.core.approvals.request("ana", origin="tool", rule="r", title=t))
        for t in ("um", "dois")
    ]
    await eventually(lambda: len(site.core.approvals.pending()) == 2)
    yield [approval.id for approval in site.core.approvals.pending()]
    for task in asking:
        task.cancel()


async def during_input(
    site: Site, clock: Clock, path: str, form: Form | None = None, *, hx: bool = True
) -> Reply:
    clock.last = clock.now - 1.5
    return await site.post(path, form, hx=hx)


def is_busy(reply: Reply) -> bool:
    return reply.status == 409 and BUSY in reply.text


async def test_changes_wait_for_the_input_to_settle(site: Site, clock: Clock) -> None:
    site.core.supervisor.pause("ana")
    path = "/agents/ana/resume"
    for hx in (True, False):
        reply = await during_input(site, clock, path, hx=hx)
        assert is_busy(reply)
        assert reply.headers.get("HX-Retarget") == ("#aviso" if hx else None)
    assert site.core.agents.get("ana").queue_paused
    assert (await site.get("/agents/ana")).status == 200  # reading goes on
    # Who may not write learns nothing about it.
    assert (await site.raw("POST", path, site.session)).status == 403
    clock.now += 3.4
    assert "aguarde 1 s" in (await site.post(path)).text
    clock.now += 0.1
    assert (await site.post(path)).status == 303
    assert not site.core.agents.get("ana").queue_paused


async def test_the_bridge_is_not_the_ui(site: Site, clock: Clock) -> None:
    clock.last = clock.now
    bridge = {"Authorization": f"Bearer {site.core.bridge_tokens.issue('ana')}"}
    call = await site.raw("POST", "/bridge/tools/nope", bridge, b'{"arguments": {}}')
    assert call.status == 200


# --- what the owner can always do: take power away from the agents -----------------------------


async def test_pausing_always_works(site: Site, clock: Clock) -> None:
    assert (await during_input(site, clock, "/agents/ana/pause")).status == 200
    assert site.core.agents.get("ana").queue_paused


async def test_cancelling_a_task_always_works(site: Site, clock: Clock) -> None:
    site.core.supervisor.pause("ana")
    task = site.core.send("ana", "oi")
    assert (await during_input(site, clock, f"/tasks/{task.id}/cancel")).status == 200
    assert site.core.queue.get(task.id).status == "cancelled"


@pytest.mark.parametrize("count", [1, 2])
async def test_rejecting_always_works(
    site: Site, clock: Clock, pending: list[int], count: int
) -> None:
    form: Form = {"ids": pending[:count], "decision": "reject"}
    assert (await during_input(site, clock, "/approvals/decide", form)).status == 200
    assert [a.id for a in site.core.approvals.pending()] == pending[count:]


async def test_disabling_a_routine_always_works(site: Site, clock: Clock) -> None:
    routine = site.core.routines.create(
        "ana", name="n", prompt="p", schedule_kind="interval", schedule_expr="1h"
    )
    assert (await during_input(site, clock, f"/routines/{routine.id}/disable")).status == 200
    assert not site.core.routines.get(routine.id).enabled
    assert is_busy(await during_input(site, clock, f"/routines/{routine.id}/enable"))


async def test_going_back_to_ask_always_works(site: Site, clock: Clock) -> None:
    site.core.set_mode("ana", "full")
    assert (await during_input(site, clock, "/agents/ana/mode", {"mode": "ask"})).status == 200
    assert site.core.agents.get("ana").permission_mode == "ask"


@pytest.mark.parametrize("effect", ["deny", "ask"])
async def test_adding_a_restriction_always_works(site: Site, clock: Clock, effect: str) -> None:
    form = {"effect": effect, "rule": "Exec(rm)"}
    assert (await during_input(site, clock, "/agents/ana/rules", form)).status == 200
    assert [rule.effect for rule in site.core.agents.rules("ana")] == [effect]


async def test_removing_an_allow_rule_always_works(site: Site, clock: Clock) -> None:
    rules = {e: site.core.add_rule("ana", e, f"Exec({e})") for e in ("allow", "ask", "deny")}
    site.core.create_agent("Bia")
    for effect, rule in rules.items():
        assert is_busy(await during_input(site, clock, f"/agents/bia/rules/{rule.id}/delete"))
        reply = await during_input(site, clock, f"/agents/ana/rules/{rule.id}/delete")
        assert is_busy(reply) is (effect != "allow")
    assert [rule.effect for rule in site.core.agents.rules("ana")] == ["ask", "deny"]


async def test_removing_categories_always_works(site: Site, clock: Clock) -> None:
    site.core.set_categories("ana", ["shell_read", "build_test"])
    path = "/agents/ana/categories"
    assert (await during_input(site, clock, path, {"categories": ["build_test"]})).status == 200
    assert site.core.agents.categories("ana") == {"build_test"}
    for more in (["shell_read"], ["build_test", "shell_read"]):  # a swap also adds one
        assert is_busy(await during_input(site, clock, path, {"categories": more}))
    assert (await during_input(site, clock, path)).status == 200
    assert site.core.agents.categories("ana") == frozenset()


async def test_turning_proactivity_off_always_works(site: Site, clock: Clock) -> None:
    path = "/agents/ana/proactivity"
    assert (await during_input(site, clock, path, {"proactive": "off"})).status == 200
    assert not site.core.agents.get("ana").proactive


async def test_turning_proactivity_on_waits(site: Site, clock: Clock) -> None:
    site.core.set_proactive("ana", False)
    for value in ("on", ["off", "on"], ["on", "off"], ""):
        form: Form = {"proactive": value}
        assert is_busy(await during_input(site, clock, "/agents/ana/proactivity", form)), value
    assert not site.core.agents.get("ana").proactive


# --- everything else waits ---------------------------------------------------------------------


async def test_approving_waits(site: Site, clock: Clock, pending: list[int]) -> None:
    decisions: list[str | list[str]] = ["approve", ["reject", "approve"], ["approve", "reject"], ""]
    for decision in decisions:
        form: Form = {"ids": pending, "decision": decision}
        assert is_busy(await during_input(site, clock, "/approvals/decide", form)), decision
    flags: Form = {"ids": pending, "decision": "approve", "exempt": "1", "effect": "deny"}
    assert is_busy(await during_input(site, clock, "/approvals/decide?decision=reject", flags))
    assert len(site.core.approvals.pending()) == 2


async def test_approving_for_good_waits(site: Site, clock: Clock, pending: list[int]) -> None:
    for form in ({"rule": "Exec(git status)"}, {"rule": "Exec(x)", "decision": "reject"}, {}):
        assert is_busy(await during_input(site, clock, f"/approvals/{pending[0]}/always", form))
    assert len(site.core.approvals.pending()) == 2
    assert site.core.agents.rules("ana") == []


async def test_raising_the_mode_waits(site: Site, clock: Clock) -> None:
    modes: list[str | list[str]] = ["accept_edits", "smart", "full", "full_sandbox"]
    for mode in [*modes, ["ask", "full"], ["full", "ask"], ""]:
        assert is_busy(await during_input(site, clock, "/agents/ana/mode", {"mode": mode})), mode
    assert site.core.agents.get("ana").permission_mode == "ask"


async def test_allowing_waits(site: Site, clock: Clock) -> None:
    for effect in ("allow", ["deny", "allow"], ""):
        form: Form = {"effect": effect, "rule": "Exec(rm)"}
        assert is_busy(await during_input(site, clock, "/agents/ana/rules", form)), effect
    assert site.core.agents.rules("ana") == []


@pytest.mark.parametrize(
    "path",
    [
        "/agents",
        "/agents/ana/delete",
        "/agents/ana/messages",
        "/agents/ana/resume",
        "/agents/ana/memory",
        "/agents/ana/memory/1/delete",
        "/agents/ana/followups/1/cancel",
        "/routines",
        "/routines/1/enable",
        "/routines/1/delete",
        "/channels",
        "/channels/1/members",
        "/channels/1/members/ana/remove",
        "/channels/1/messages",
        "/channels/1/work-items",
        "/work-items/1/delegate",
        "/work-items/1/complete",
    ],
)
async def test_the_other_changes_wait(site: Site, clock: Clock, path: str) -> None:
    assert is_busy(await during_input(site, clock, path, {"name": "Bia", "prompt": "oi"}))


async def test_a_new_route_waits_until_it_is_listed(site: Site, clock: Clock) -> None:
    async def new() -> str:
        return "feito"

    router = APIRouter()
    router.post("/novo/pause")(new)
    site.app.include_router(router)
    site.app.post("/novo")(new)
    for path in ("/novo", "/novo/pause"):
        assert is_busy(await during_input(site, clock, path)), path
        clock.last = None
        assert (await site.post(path)).status == 200


# --- notices -----------------------------------------------------------------------------------

NOTICES = "/notices/preferences"
KINDS = {"approvals", "requests", "routines"}


@pytest.mark.parametrize("kind", ["requests", "routines"])
async def test_turning_off_a_notice_that_nothing_waits_on_always_works(
    site: Site, clock: Clock, kind: str
) -> None:
    form: Form = {"kinds": sorted(KINDS - {kind})}
    assert (await during_input(site, clock, NOTICES, form)).status == 200
    assert site.core.notices.enabled() == KINDS - {kind}


async def test_with_approval_notices_off_the_others_still_turn_off(
    site: Site, clock: Clock
) -> None:
    site.core.set_notices(["requests", "routines"])
    for kinds in (["routines"], []):
        assert (await during_input(site, clock, NOTICES, {"kinds": kinds})).status == 200, kinds
    assert site.core.notices.enabled() == set()


async def test_turning_off_the_approval_notices_waits(site: Site, clock: Clock) -> None:
    """An agent with the screen could silence the one notice that it is waiting, then ask."""
    forms: list[Form] = [
        {"kinds": ["requests", "routines"]},
        {"kinds": ["requests", "requests"]},
        {"kinds": ["requests", "routines"], "decision": "reject", "mode": "ask"},
        {},
    ]
    for form in forms:
        assert is_busy(await during_input(site, clock, NOTICES, form)), form
    # Only what the route reads counts, not the address it is sent to.
    query = f"{NOTICES}?kinds=approvals"
    assert is_busy(await during_input(site, clock, query, {"kinds": ["requests"]}))
    assert site.core.notices.enabled() == KINDS


@pytest.mark.parametrize("kind", sorted(KINDS))
async def test_turning_a_notice_on_waits(site: Site, clock: Clock, kind: str) -> None:
    site.core.set_notices(KINDS - {kind})
    for kinds in (sorted(KINDS), [kind], [kind, kind]):
        assert is_busy(await during_input(site, clock, NOTICES, {"kinds": kinds})), kinds
    assert site.core.notices.enabled() == KINDS - {kind}
    unknown: Form = {"kinds": [*sorted(KINDS), "tudo"]}
    assert is_busy(await during_input(site, clock, NOTICES, unknown))
