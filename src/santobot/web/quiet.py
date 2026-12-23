"""Changes in the UI while an agent may be the one clicking.

They wait, except those that can only take power away from the agents, so that one that never stops
clicking cannot keep its owner from stopping it, turning off the notices that no agent waits on, and
dropping a capture of the screen,
and taking an agent's browser over.
What is not listed here waits.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from time import monotonic

from fastapi import Request
from starlette.datastructures import FormData

from santobot.core import Core
from santobot.web import routes_ui

INPUT_QUIET_S = 5.0  # an agent that controls the screen could click in our own pages


def _always(request: Request, form: FormData) -> bool:
    return True


def _rejects(request: Request, form: FormData) -> bool:
    return form.getlist("decision") == ["reject"]


def _lowers_mode(request: Request, form: FormData) -> bool:
    return form.getlist("mode") == ["ask"]


def _turns_proactivity_off(request: Request, form: FormData) -> bool:
    return form.getlist("proactive") == ["off"]


def _restricts(request: Request, form: FormData) -> bool:
    return form.getlist("effect") in (["deny"], ["ask"])


def _removes_allow_rule(request: Request, form: FormData) -> bool:
    core: Core = request.app.state.core
    rules = core.agents.rules(request.path_params["agent_id"])
    allowing = [str(rule.id) for rule in rules if rule.effect == "allow"]
    return request.path_params["rule_id"] in allowing


def _only_removes_categories(request: Request, form: FormData) -> bool:
    core: Core = request.app.state.core
    current = core.agents.categories(request.path_params["agent_id"])
    return current.issuperset(form.getlist("categories"))


def _only_turns_off_other_notices(request: Request, form: FormData) -> bool:
    """Not the one of approvals: an agent could silence it right before asking for something."""
    core: Core = request.app.state.core
    on, kept = core.notices.enabled(), form.getlist("kinds")
    return on.issuperset(kept) and ("approvals" in kept or "approvals" not in on)


# By the function that serves the route. Each looks at what will really be done, in full: a field
# sent twice, for one, never passes.
_ONLY_REDUCES: dict[object, Callable[[Request, FormData], bool]] = {
    routes_ui.pause: _always,
    # Both take power from the agent. Handing the browser back gives it: that one waits.
    routes_ui.take_browser: _always,
    routes_ui.refuse_takeover: _always,
    routes_ui.cancel_capture: _always,  # drops a picture of the screen, nothing else
    routes_ui.cancel_task: _always,
    routes_ui.disable_routine: _always,
    routes_ui.decide: _rejects,
    routes_ui.set_mode: _lowers_mode,
    routes_ui.set_proactivity: _turns_proactivity_off,
    routes_ui.add_rule: _restricts,
    routes_ui.remove_rule: _removes_allow_rule,
    routes_ui.set_categories: _only_removes_categories,
    # Stopping pop-ups that nothing waits on must not wait for an agent that keeps clicking.
    routes_ui.save_notices: _only_turns_off_other_notices,
}


async def wait_for_quiet(request: Request) -> None:
    """Dependency of every route: refuse changes right after synthetic input."""
    if request.method in ("GET", "HEAD") or request.url.path.startswith("/bridge/"):
        return
    core: Core = request.app.state.core
    last = core.computer.last_input_at()
    if last is None or (wait := last + INPUT_QUIET_S - monotonic()) <= 0:
        return
    only_reduces = _ONLY_REDUCES.get(request.scope["endpoint"])
    if only_reduces is not None and only_reduces(request, await request.form()):
        return
    raise routes_ui.Busy(math.ceil(wait))
