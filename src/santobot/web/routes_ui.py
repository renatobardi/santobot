"""The pages of the local UI. Everything the human reads is in PT-BR."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import Path
from typing import Annotated, Any, Literal

import jinja2
from fastapi import APIRouter, Depends, Form, Request
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException
from starlette.responses import RedirectResponse, Response

from santobot.agents import Agent, AgentExists
from santobot.approvals import Approval
from santobot.audit import Event
from santobot.browser.driver import BrowserError, BrowserUnavailable
from santobot.computer.capture import png_size
from santobot.core import Core
from santobot.doctor import run_doctor
from santobot.messaging import MessagingError
from santobot.notices import KINDS
from santobot.permissions.categories import CATEGORIES
from santobot.permissions.modes import MODE_LABELS_PT
from santobot.routines import Routine
from santobot.runtime import NO_IMAGES
from santobot.schedule import ScheduleError
from santobot.screen import TTL_S, CaptureGone, ScreenError, read_crop, save_crop
from santobot.timeutil import from_iso, local_tz
from santobot.web.sse import event_stream

router = APIRouter()


class NotFound(HTTPException):
    def __init__(self, message: str) -> None:
        super().__init__(404, message)


class Refused(HTTPException):
    """Something the person can put right; the message says what."""

    def __init__(self, message: str) -> None:
        super().__init__(422, message)


class Busy(HTTPException):
    """An agent has just used the mouse or the keyboard: the click may be its own."""

    def __init__(self, seconds: int) -> None:
        super().__init__(
            409,
            "Um agente acabou de usar o mouse ou o teclado — "
            f"entrada sintética recente: aguarde {seconds} s e tente de novo.",
            {"Retry-After": str(seconds)},
        )


def _layout(request: Request) -> dict[str, Any]:
    core: Core = request.app.state.core
    waiting = len(core.approvals.pending()) + len(core.browser.requests())
    return {"pending_count": waiting}


def _local(ts: str) -> str:
    return from_iso(ts).astimezone(local_tz()).strftime("%d/%m/%Y %H:%M")


def _pretty(value: object) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False)


# Drawn as nothing or as a space, though their categories are those of letters and marks:
# Hangul fillers, the Braille blank, the grapheme joiner and the variation selectors.
_BLANK = re.compile(
    "[\u115f\u1160\u3164\uffa0\u2800\u034f\u17b4\u17b5\u180b-\u180f\ufe00-\ufe0f\U000e0100-\U000e01ef]"
)


def _reveal(text: str) -> str:
    """Spell out characters that would hide or reorder what the human is about to approve."""
    shown = []
    leading = True  # marks at the start would be drawn over whatever comes before the text
    for char in text:
        category = unicodedata.category(char)
        leading = leading and category == "Mn"
        hidden = (
            (category in ("Cc", "Cf", "Zl", "Zp", "Zs") and char not in "\n ")
            or leading
            or _BLANK.match(char)
        )
        shown.append(f"\\u{ord(char):04x}" if hidden else char)
    return "".join(shown)


def _source(source: str) -> str:
    """Who asked for a turn, in the words of the UI."""
    kind, _, name = source.partition(":")
    label = {"agent": "agente", "channel": "canal", "routine": "rotina nº"}.get(kind)
    return f"{label} {name}" if label else "você"


_RUNNERS = {"queue": "Fila do agente", "print": "Execução avulsa (devin -p)"}
_MAX_TIMEOUT_S = 86_400
_AUDIT_ROWS = 300
_AUDIT_SEARCHED = 5000  # how far back a filter by kind looks

_templates = Jinja2Templates(
    env=jinja2.Environment(
        loader=jinja2.FileSystemLoader(Path(__file__).parent / "templates"),
        autoescape=True,  # for every template, whatever its name
        undefined=jinja2.StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    ),
    context_processors=[_layout],
)

_templates.env.filters |= {"local": _local, "pretty": _pretty, "reveal": _reveal, "source": _source}
_templates.env.globals |= {
    "MODES": {mode.value: label for mode, label in MODE_LABELS_PT.items()},
    "STATUS": {  # of tasks and of routine runs; masculine, as in "pedido"
        "queued": "Na fila",
        "running": "Em execução",
        "done": "Concluído",
        "failed": "Falhou",
        "cancelled": "Cancelado",
        "timeout": "Tempo esgotado",
        "missed": "Perdido",
    },
    "APPROVAL_STATUS": {"approved": "Aprovada", "rejected": "Rejeitada", "expired": "Expirada"},
    "EFFECTS": {"allow": "Permitir", "ask": "Perguntar", "deny": "Bloquear"},
    "CATEGORIES": CATEGORIES,
    "CHECK_ADDRESS": "Confira o endereço na janela antes de digitar uma senha.",
    "HOLDERS": {
        "agent": "Com o agente",
        "taking": "Passando para você",
        "person": "Com você",
        "returning": "Voltando ao agente",
    },
    "TAKEOVER_EVENTS": (
        "browser.takeover_requested browser.takeover_withdrawn browser.refused browser.taken "
        "browser.handed_back browser.takeover_ended browser.takeover_reminder "
        "browser.takeover_note"
    ),
    "SCHEDULES": {
        "interval": "Intervalo",
        "cron": "Cron",
        "once": "Uma vez",
        "webhook": "Webhook local",
        "after": "Depois de outra rotina",
        "channel": "Mensagem em canal",
    },
    "ENDS": {"any": "concluir ou falhar", "done": "concluir", "failed": "falhar"},
    "RUNNERS": _RUNNERS,
    "CHECKS": {"ok": "OK", "fail": "Falhou", "warn": "Aviso", "skip": "Não verificado"},
}


def render(
    request: Request, template: str, context: dict[str, Any], *, status: int = 200
) -> Response:
    return _templates.TemplateResponse(request, template, context, status_code=status)


def error_page(request: Request, status: int, message: str) -> Response:
    """A whole page, or the notice at the top of the current one for an HTMX request."""
    context = {"status": status, "message": message}
    if "hx-request" not in request.headers:
        return render(request, "error.html", context, status=status)
    reply = render(request, "_notice.html", context, status=status)
    reply.headers["HX-Retarget"] = "#aviso"
    reply.headers["HX-Reswap"] = "innerHTML"
    return reply


def changed(
    request: Request,
    *,
    page: str,
    part: str,
    context: dict[str, Any],
    back_to: str,
    status: int = 200,
) -> Response:
    """The answer to a POST: the updated part for HTMX, the page again for a plain form."""
    if "hx-request" in request.headers:
        return render(request, part, context, status=status)
    if status == 200:
        return RedirectResponse(back_to, 303)
    return render(request, page, context, status=status)


def unauthorized_page(request: Request) -> Response:
    # Not `render`: nothing about the app's state goes to somebody without a session.
    return Response(
        _templates.get_template("unauthorized.html").render(), 401, media_type="text/html"
    )


def shell_page(request: Request) -> Response:
    # Not `render` either: a session alone does not prove that our own page is asking.
    return Response(_templates.get_template("shell.html").render(), media_type="text/html")


async def _core(request: Request) -> Core:
    core: Core = request.app.state.core
    return core


CoreDep = Annotated[Core, Depends(_core)]
Text = Annotated[str, Form()]
Many = Annotated[list[str] | None, Form()]


def _names(core: Core) -> dict[str, str]:
    return {agent.id: agent.name for agent in core.agents.list()}


def _agent(core: Core, agent_id: str) -> Agent:
    agent = core.agents.find(agent_id)
    if agent is None:
        raise NotFound("Este agente não existe.")
    return agent


@router.get("/events")
async def all_events(request: Request) -> Response:
    return event_stream(request)


# --- agents --------------------------------------------------------------------------------------


def _agents_context(core: Core, **extra: Any) -> dict[str, Any]:
    rows = []
    for agent in core.agents.list():
        waiting = core.queue.list(agent.id, statuses=["queued"], limit=1000)
        running = core.queue.list(agent.id, statuses=["running"])
        rows.append({"agent": agent, "queued": len(waiting), "running": len(running)})
    blank = {"name": "", "workspace": "", "model": "", "mode": "ask"}
    return {"rows": rows, "form": blank, "error": "", **extra}


@router.get("/")
async def index(request: Request, core: CoreDep) -> Response:
    return render(request, "index.html", _agents_context(core))


@router.post("/agents")
async def create_agent(
    request: Request,
    core: CoreDep,
    name: Text = "",
    workspace: Text = "",
    model: Text = "",
    mode: Text = "ask",
) -> Response:
    error = _create_agent(core, name, workspace.strip(), model.strip(), mode)
    extra: dict[str, Any] = {}
    if error:
        form = {"name": name, "workspace": workspace, "model": model, "mode": mode}
        extra = {"form": form, "error": error}
    return changed(
        request,
        page="index.html",
        part="_agents.html",
        context=_agents_context(core, **extra),
        back_to="/",
        status=422 if error else 200,
    )


def _create_agent(core: Core, name: str, workspace: str, model: str, mode: str) -> str:
    """Create it, or say what is wrong with the form."""
    if mode not in list(MODE_LABELS_PT):
        return "Modo inválido."
    if workspace and not Path(workspace).is_absolute():
        return "A pasta de trabalho precisa ser um caminho absoluto."
    if workspace and not Path(workspace).is_dir():
        return "A pasta de trabalho precisa ser uma pasta que já exista."
    try:
        core.create_agent(
            name,
            workspace=Path(workspace) if workspace else None,
            model=model or None,
            permission_mode=mode,
        )
    except AgentExists:
        return "Já existe um agente com este nome."
    except ValueError as exc:
        if workspace and "workspace" in str(exc):  # it holds our own data
            return "A pasta de trabalho não pode ser nem conter a pasta de dados do SantoBot."
        return "Nome inválido: use letras ou números (“user”, “system” e “human” são reservados)."
    return ""


# --- one agent -----------------------------------------------------------------------------------

# What the conversation shows; the rest is only in the audit page.
_CONVERSATION = (
    "turn.started",
    "turn.finished",
    "turn.failed",
    "agent.message",
    "tool.call",
    "tool.result",
    "tool.returned",  # only those that carried a picture
    "approval.requested",
    "approval.approved",
    "approval.rejected",
    "approval.expired",
    "permission.allowed",
    "permission.denied",
    "gate.allowed",
    "gate.denied",
    "fs.read",
    "fs.write",
    "provider.crashed",
    "policy.error",
    "model.applied",
)


def _is_shown(event: Event) -> bool:
    if event.kind == "model.applied":  # the page's header has it; only a swap is news
        return bool(event.payload["swapped"])
    if event.kind == "turn.finished":  # the answer already says so, unless it was cut short
        return event.payload.get("stop_reason") != "end_turn"
    if event.kind == "tool.returned":
        # A batch carries the pictures of its steps again: each is noted where it was taken.
        return "images" in event.payload and event.payload["tool"] != "santo_browser_batch"
    return event.kind in _CONVERSATION


def _history(core: Core, agent_id: str) -> list[Event]:
    events = core.audit.tail(agent_id=agent_id, limit=200)
    # The audit outlives its agents: an earlier one may have had this very id.
    born = max((i for i, event in enumerate(events) if event.kind == "agent.created"), default=0)
    return [event for event in events[born:] if _is_shown(event)]


def _mode_note(core: Core, agent: Agent) -> str:
    """Why the mode in force is not the one that was chosen."""
    applied = core.audit.list(agent_id=agent.id, kind="mode.applied", limit=10_000)
    if applied and applied[-1].payload["requested"] == agent.permission_mode:
        reason: str | None = applied[-1].payload["reason"]
        if reason:
            return reason
    return "O modo escolhido passa a valer na próxima mensagem."


def _model_note(core: Core, agent: Agent) -> str:
    """The model in use as Devin told it, or the chosen one until then."""
    applied = core.audit.list(agent_id=agent.id, kind="model.applied", limit=10_000)
    if applied and applied[-1].payload["requested"] == agent.model:
        used = applied[-1].payload
        blind = " (não vê imagens)" if used["sees_images"] is False else ""
        return f"{used['used']}{blind}"
    return agent.model or ""


def _agent_context(core: Core, agent_id: str, *, q: str = "", **extra: Any) -> dict[str, Any]:
    agent = _agent(core, agent_id)
    in_force = core.supervisor.effective_mode(agent_id)
    return {
        "agent": agent,
        "events": _history(core, agent_id),
        "conversation_kinds": " ".join(_CONVERSATION),
        "browser": core.browser.takeover_state(agent_id),
        "browser_error": "",
        "tasks": core.queue.list(agent_id, limit=20),
        "prompt_error": "",
        "stage": "",  # of the question about the screen: "", "ready" or "mark"
        "in_force": in_force,
        "model": _model_note(core, agent),
        "mode_note": "" if in_force == agent.permission_mode else _mode_note(core, agent),
        "chosen_categories": core.agents.categories(agent_id),
        "rules": core.agents.rules(agent_id),
        "rule_form": {"effect": "allow", "rule": ""},
        "permission_error": "",
        "memories": core.memory.search(agent_id, q, 50) if q else core.memory.list(agent_id),
        "q": q,
        "memory_form": {"content": "", "tags": ""},
        "memory_error": "",
        "followups": core.routines.pending_followups(agent_id),
        **extra,
    }


@router.get("/agents/{agent_id}")
async def agent_page(request: Request, core: CoreDep, agent_id: str, view: str = "") -> Response:
    # "santobot ask-screen" lands here: on the button, which only the person presses.
    extra = {"stage": "ready"} if view == "screen" else {}
    return render(request, "agent.html", _agent_context(core, agent_id, **extra))


@router.get("/agents/{agent_id}/events")
async def agent_events(request: Request, core: CoreDep, agent_id: str) -> Response:
    return event_stream(request, _agent(core, agent_id).id)


@router.get("/agents/{agent_id}/events/{event_id}/fragment")
async def event_fragment(request: Request, core: CoreDep, agent_id: str, event_id: int) -> Response:
    found = core.audit.list(agent_id=agent_id, after_id=event_id - 1, limit=1)
    if not found or found[0].id != event_id:
        raise NotFound("Este evento não existe.")
    if not _is_shown(found[0]):
        return Response(status_code=204)
    context = {"event": found[0], "agent": core.agents.find(agent_id)}
    return render(request, "_event.html", context)


def _agent_changed(
    request: Request, core: Core, agent_id: str, part: str, *, status: int = 200, **extra: Any
) -> Response:
    return changed(
        request,
        page="agent.html",
        part=part,
        context=_agent_context(core, agent_id, **extra),
        back_to=f"/agents/{agent_id}",
        status=status,
    )


@router.post("/agents/{agent_id}/messages")
async def send_message(
    request: Request, core: CoreDep, agent_id: str, prompt: Text = ""
) -> Response:
    _agent(core, agent_id)
    if not prompt.strip():
        error = "Escreva uma mensagem antes de enviar."
        return _agent_changed(
            request, core, agent_id, "_composer.html", status=422, prompt_error=error
        )
    core.send(agent_id, prompt)
    return _agent_changed(request, core, agent_id, "_composer.html")


# --- a question about the screen -----------------------------------------------------------------

Number = Annotated[int, Form()]


def _refuse_the_blind(core: Core, agent: Agent) -> None:
    """Say before sending what is already known: that no picture would be seen."""
    if core.supervisor.sees_no_images(agent.id):
        raise Refused(NO_IMAGES)


def _saw_no_images(core: Core, agent: Agent) -> bool:
    """What an earlier session said of this model. It may be out of date: only worth a warning."""
    applied = core.audit.list(agent_id=agent.id, kind="model.applied", limit=10_000)
    last = applied[-1].payload if applied else None
    return bool(last and last["requested"] == agent.model and last["sees_images"] is False)


def _cut(core: Core, agent_id: str, capture_id: str, rect: dict[str, int]) -> bytes:
    try:
        return core.screen.crop(agent_id, capture_id, **rect)
    except CaptureGone as exc:
        raise NotFound(str(exc)) from exc
    except ScreenError as exc:
        raise Refused(str(exc)) from exc


def _screen_view(request: Request, core: Core, agent_id: str, **extra: Any) -> Response:
    context = {"agent": _agent(core, agent_id), "stage": "", **extra}
    return render(request, "_screen.html", context)


def _png(png: bytes) -> Response:
    return Response(png, media_type="image/png")


@router.post("/agents/{agent_id}/screen/countdown")
async def start_countdown(core: CoreDep, agent_id: str) -> Response:
    """Leave to count down, and nothing else: the page asks for the capture when it gets to zero.

    A click made by an agent is refused here, as any change is. Looking only at the end would
    not do: by then the quiet period after that click is over.
    """
    _refuse_the_blind(core, _agent(core, agent_id))
    return Response(status_code=204)


@router.post("/agents/{agent_id}/screen")
async def capture_screen(request: Request, core: CoreDep, agent_id: str) -> Response:
    agent = _agent(core, agent_id)
    _refuse_the_blind(core, agent)
    try:
        capture = await core.screen.capture(agent_id)
    except ScreenError as exc:
        raise Refused(str(exc)) from exc
    if core.agents.find(agent_id) is None:  # deleted while the screen was being grabbed
        core.screen.drop(capture.id)
        raise NotFound("Este agente não existe.")
    core.audit.record("screen.captured", agent_id=agent_id)
    return _screen_view(
        request,
        core,
        agent_id,
        stage="mark",
        capture_id=capture.id,
        seconds=TTL_S,
        doubt=_saw_no_images(core, agent),
    )


@router.get("/agents/{agent_id}/screen/{capture_id}")
async def captured_screen(core: CoreDep, agent_id: str, capture_id: str) -> Response:
    try:
        return _png(core.screen.get(agent_id, capture_id).shown)
    except CaptureGone as exc:
        raise NotFound(str(exc)) from exc


@router.post("/agents/{agent_id}/screen/{capture_id}/crop")
async def preview_crop(
    request: Request,
    core: CoreDep,
    agent_id: str,
    capture_id: str,
    x: Number,
    y: Number,
    width: Number,
    height: Number,
) -> Response:
    rect = {"x": x, "y": y, "width": width, "height": height}
    size = png_size(_cut(core, agent_id, capture_id, rect))
    context = {"agent": _agent(core, agent_id), "capture_id": capture_id, "rect": rect}
    return render(request, "_screen_crop.html", context | {"size": size})


@router.get("/agents/{agent_id}/screen/{capture_id}/crop")
async def cropped_screen(
    core: CoreDep, agent_id: str, capture_id: str, x: int, y: int, width: int, height: int
) -> Response:
    rect = {"x": x, "y": y, "width": width, "height": height}
    return _png(_cut(core, agent_id, capture_id, rect))


@router.post("/agents/{agent_id}/screen/{capture_id}/send")
async def ask_about_screen(
    request: Request,
    core: CoreDep,
    agent_id: str,
    capture_id: str,
    x: Number,
    y: Number,
    width: Number,
    height: Number,
    prompt: Text = "",
) -> Response:
    _refuse_the_blind(core, _agent(core, agent_id))
    png = _cut(core, agent_id, capture_id, {"x": x, "y": y, "width": width, "height": height})
    if not prompt.strip():
        raise Refused("Escreva a pergunta antes de enviar.")
    try:
        crop_id = save_crop(core.agents.agent_dir(agent_id), png)
    except ScreenError as exc:
        raise Refused(str(exc)) from exc
    core.screen.drop(capture_id)  # nothing awaits since it was cut: it is used once
    size = png_size(png)
    core.audit.record(
        "screen.sent",
        agent_id=agent_id,
        payload={
            "width": size[0],
            "height": size[1],
            "bytes": len(png),
            "sha256": hashlib.sha256(png).hexdigest(),
        },
    )
    core.send(agent_id, prompt, image=crop_id)
    return _screen_view(request, core, agent_id)


@router.post("/agents/{agent_id}/screen/{capture_id}/cancel")
async def cancel_capture(
    request: Request, core: CoreDep, agent_id: str, capture_id: str
) -> Response:
    _agent(core, agent_id)
    core.screen.drop(capture_id)
    return _screen_view(request, core, agent_id)


@router.get("/agents/{agent_id}/crops/{crop_id}")
async def sent_crop(core: CoreDep, agent_id: str, crop_id: str) -> Response:
    _agent(core, agent_id)
    try:
        return _png(read_crop(core.agents.agent_dir(agent_id), crop_id))
    except ScreenError as exc:
        raise NotFound(str(exc)) from exc


@router.post("/agents/{agent_id}/pause")
async def pause(request: Request, core: CoreDep, agent_id: str) -> Response:
    _agent(core, agent_id)
    core.supervisor.pause(agent_id)
    return _agent_changed(request, core, agent_id, "_queue.html")


@router.post("/agents/{agent_id}/resume")
async def resume(request: Request, core: CoreDep, agent_id: str) -> Response:
    _agent(core, agent_id)
    core.supervisor.resume(agent_id)
    return _agent_changed(request, core, agent_id, "_queue.html")


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(request: Request, core: CoreDep, task_id: int) -> Response:
    try:
        task = await core.supervisor.cancel(task_id)
    except LookupError as exc:
        raise NotFound("Este pedido não existe.") from exc
    return _agent_changed(request, core, task.agent_id, "_queue.html")


@router.post("/agents/{agent_id}/delete")
async def delete_agent(request: Request, core: CoreDep, agent_id: str) -> Response:
    _agent(core, agent_id)
    try:
        await core.delete_agent(agent_id)
    except ValueError as exc:  # it still owns open work; the message is for the user
        return error_page(request, 409, f"Não foi possível excluir: {exc}.")
    if "hx-request" in request.headers:
        return Response(status_code=204, headers={"HX-Redirect": "/"})
    return RedirectResponse("/", 303)


# --- who has the browser -------------------------------------------------------------------------


def _browser_changed(
    request: Request, core: Core, agent_id: str, page: str, error: str = ""
) -> Response:
    """The panel that was used: the agent's, or the list of what waits for the person."""
    status = 422 if error else 200
    if page != "approvals":
        return _agent_changed(
            request, core, agent_id, "_browser.html", status=status, browser_error=error
        )
    return changed(
        request,
        page="approvals.html",
        part="_approvals.html",
        context=_approvals_context(core, error=error),
        back_to="/approvals",
        status=status,
    )


@router.post("/agents/{agent_id}/browser/take")
async def take_browser(request: Request, core: CoreDep, agent_id: str, page: Text = "") -> Response:
    _agent(core, agent_id)
    error = ""
    try:
        await core.browser.take_over(agent_id)
    except BrowserUnavailable as exc:
        error = str(exc)
    except BrowserError:  # in English, and about a page
        error = (
            "Não foi possível assumir o navegador: ele não respondeu, ou uma ação do agente "
            "ainda não terminou. Tente de novo."
        )
    return _browser_changed(request, core, agent_id, page, error)


@router.post("/agents/{agent_id}/browser/return")
async def return_browser(
    request: Request, core: CoreDep, agent_id: str, takeover: Annotated[int, Form()] = 0
) -> Response:
    _agent(core, agent_id)
    await core.browser.hand_back(agent_id, takeover)  # an old one only refreshes the panel
    return _browser_changed(request, core, agent_id, "")


@router.post("/agents/{agent_id}/browser/refuse")
async def refuse_takeover(
    request: Request, core: CoreDep, agent_id: str, page: Text = ""
) -> Response:
    _agent(core, agent_id)
    core.browser.refuse_takeover(agent_id)  # nothing to say if it is no longer asking
    return _browser_changed(request, core, agent_id, page)


@router.post("/agents/{agent_id}/browser/visibility")
async def set_browser_visibility(
    request: Request, core: CoreDep, agent_id: str, hidden: Annotated[Literal["on", "off"], Form()]
) -> Response:
    _agent(core, agent_id)
    error = ""
    try:
        await core.set_browser_hidden(agent_id, hidden == "on")
    except ValueError as exc:  # the person has it; the message is for them
        error = f"Não foi possível mudar: {exc}."
    return _browser_changed(request, core, agent_id, "", error)


# --- proactivity ---------------------------------------------------------------------------------


@router.post("/agents/{agent_id}/proactivity")
async def set_proactivity(
    request: Request,
    core: CoreDep,
    agent_id: str,
    proactive: Annotated[Literal["on", "off"], Form()],
) -> Response:
    _agent(core, agent_id)
    core.set_proactive(agent_id, proactive == "on")
    return _agent_changed(request, core, agent_id, "_followups.html")


@router.post("/agents/{agent_id}/followups/{routine_id}/cancel")
async def cancel_followup(
    request: Request, core: CoreDep, agent_id: str, routine_id: int
) -> Response:
    _agent(core, agent_id)
    if routine_id not in [r.id for r in core.routines.pending_followups(agent_id)]:
        raise NotFound("Este retorno não está mais pendente.")
    core.routines.delete(routine_id)
    return _agent_changed(request, core, agent_id, "_followups.html")


# --- permissions ---------------------------------------------------------------------------------


def _permissions_changed(
    request: Request, core: Core, agent_id: str, error: str = "", **extra: Any
) -> Response:
    return _agent_changed(
        request,
        core,
        agent_id,
        "_permissions.html",
        status=422 if error else 200,
        permission_error=error,
        **extra,
    )


@router.post("/agents/{agent_id}/mode")
async def set_mode(request: Request, core: CoreDep, agent_id: str, mode: Text = "") -> Response:
    _agent(core, agent_id)
    try:
        core.set_mode(agent_id, mode)
    except ValueError:
        return _permissions_changed(request, core, agent_id, "Modo inválido.")
    return _permissions_changed(request, core, agent_id)


@router.post("/agents/{agent_id}/categories")
async def set_categories(
    request: Request, core: CoreDep, agent_id: str, categories: Many = None
) -> Response:
    _agent(core, agent_id)
    try:
        core.set_categories(agent_id, categories or [])
    except ValueError:
        return _permissions_changed(request, core, agent_id, "Categoria desconhecida.")
    return _permissions_changed(request, core, agent_id)


@router.post("/agents/{agent_id}/rules")
async def add_rule(
    request: Request, core: CoreDep, agent_id: str, effect: Text = "", rule: Text = ""
) -> Response:
    _agent(core, agent_id)
    try:
        core.add_rule(agent_id, effect, rule)
    except ValueError as exc:
        form = {"effect": effect, "rule": rule}
        error = f"Regra inválida. Use Tipo(padrão), como Exec(pytest). Detalhe: {exc}"
        return _permissions_changed(request, core, agent_id, error, rule_form=form)
    return _permissions_changed(request, core, agent_id)


@router.post("/agents/{agent_id}/rules/{rule_id}/delete")
async def remove_rule(request: Request, core: CoreDep, agent_id: str, rule_id: int) -> Response:
    _agent(core, agent_id)
    if not core.remove_rule(agent_id, rule_id):
        raise NotFound("Esta regra não existe mais.")
    return _permissions_changed(request, core, agent_id)


# --- memory --------------------------------------------------------------------------------------


@router.get("/agents/{agent_id}/memory")
async def search_memory(request: Request, core: CoreDep, agent_id: str, q: str = "") -> Response:
    template = "_memory.html" if "hx-request" in request.headers else "agent.html"
    return render(request, template, _agent_context(core, agent_id, q=q.strip()))


@router.post("/agents/{agent_id}/memory")
async def remember(
    request: Request, core: CoreDep, agent_id: str, content: Text = "", tags: Text = ""
) -> Response:
    _agent(core, agent_id)
    try:
        core.memory.remember(agent_id, content, tags.split(","))
    except ValueError:
        return _agent_changed(
            request,
            core,
            agent_id,
            "_memory.html",
            status=422,
            memory_error="A memória precisa ter texto, com até 10.000 caracteres.",
            memory_form={"content": content, "tags": tags},
        )
    return _agent_changed(request, core, agent_id, "_memory.html")


@router.post("/agents/{agent_id}/memory/{memory_id}/delete")
async def forget(request: Request, core: CoreDep, agent_id: str, memory_id: int) -> Response:
    _agent(core, agent_id)
    if not core.memory.forget(agent_id, memory_id):
        raise NotFound("Esta memória não existe mais.")
    return _agent_changed(request, core, agent_id, "_memory.html")


# --- approvals -----------------------------------------------------------------------------------


def _as_it_will_run(core: Core, approval: Approval) -> dict[str, Any]:
    """Title, rule and detail without redaction: nobody can judge what they cannot see."""
    raw = core.approvals.raw_detail(approval.id)
    if raw is None:
        return {"title": approval.title, "rule": approval.rule, "detail": approval.detail}
    shown: dict[str, Any] = json.loads(raw)
    return shown


def _approvals_context(core: Core, **extra: Any) -> dict[str, Any]:
    pending = core.approvals.pending()
    # Enough of the latest ones to find 30 decided among those still waiting.
    recent = core.approvals.recent(len(pending) + 30)
    return {
        "pending": [(approval, _as_it_will_run(core, approval)) for approval in pending],
        "standing": {a.id: core.approvals.standing_rule(a.id) for a in pending},
        "takeovers": [
            (agent_id, reason, core.browser.request_host(agent_id))
            for agent_id, reason in core.browser.requests()
        ],
        "decided": [approval for approval in recent if approval.status != "pending"][:30],
        "names": _names(core),
        "notes": [],
        "error": "",
        "notices_on": core.notices.enabled(),
        "notices_note": "",
        "notices_error": "",
        **extra,
    }


@router.get("/approvals")
async def approvals_page(request: Request, core: CoreDep) -> Response:
    return render(request, "approvals.html", _approvals_context(core))


@router.post("/approvals/decide")
async def decide(
    request: Request,
    core: CoreDep,
    decision: Annotated[Literal["approve", "reject"], Form()],
    ids: Annotated[list[int] | None, Form()] = None,
) -> Response:
    """Only what was ticked by hand: there is deliberately no way to approve everything."""
    context: dict[str, Any] = {}
    if ids:
        context["notes"] = _decide(core, set(ids), approve=decision == "approve")
    else:
        context["error"] = "Selecione ao menos um pedido."
    return changed(
        request,
        page="approvals.html",
        part="_approvals.html",
        context=_approvals_context(core, **context),
        back_to="/approvals",
        status=200 if ids else 422,
    )


@router.post("/approvals/{approval_id}/always")
async def approve_always(
    request: Request, core: CoreDep, approval_id: int, rule: Annotated[str, Form()] = ""
) -> Response:
    """Approve one request and keep the rule that covers it. Never part of a batch."""
    context: dict[str, Any] = {}
    try:
        added = core.approve_always(approval_id, rule)
        context["notes"] = [f"Aprovado. Regra criada: {added.rule}."]
    except ValueError:  # an unreadable rule is one too
        context["error"] = (
            "Essa regra não cobre este pedido, ou ele já não está pendente. Nada foi aprovado."
        )
    return changed(
        request,
        page="approvals.html",
        part="_approvals.html",
        context=_approvals_context(core, **context),
        back_to="/approvals",
        status=422 if "error" in context else 200,
    )


def _decide(core: Core, chosen: set[int], *, approve: bool) -> list[str]:
    """Settle the chosen requests and say which ones were left out, and why."""
    notes = []
    if approve and len(chosen) > 1:
        # In a batch it is too easy to overlook that part of a command is hidden in the logs.
        hidden = {a.id for a in core.approvals.pending() if a.redacted} & chosen
        chosen = chosen - hidden
        if hidden:
            notes.append(
                _count(
                    len(hidden),
                    "pedido com segredos ocultados ficou de fora",
                    "pedidos com segredos ocultados ficaram de fora",
                )
                + ": revise e aprove um de cada vez."
            )
    decided = core.approvals.decide(sorted(chosen), approve=approve)
    if late := len(chosen) - len(decided):
        notes.append(
            _count(late, "pedido já não estava pendente", "pedidos já não estavam pendentes") + "."
        )
    return notes


@router.post("/notices/preferences")
async def save_notices(request: Request, core: CoreDep, kinds: Many = None) -> Response:
    context: dict[str, Any] = {}
    if set(kinds or ()) <= set(KINDS):
        core.set_notices(kinds or ())
        context["notices_note"] = "Preferências salvas."
    else:
        context["notices_error"] = "Tipo de aviso desconhecido."
    return changed(
        request,
        page="approvals.html",
        part="_notices.html",
        context=_approvals_context(core, **context),
        back_to="/approvals",
        status=422 if "notices_error" in context else 200,
    )


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


# --- routines ------------------------------------------------------------------------------------


def _routines_context(core: Core, **extra: Any) -> dict[str, Any]:
    routines, names = core.routines.list(), _names(core)
    return {
        "rows": [(r, core.routines.runs(r.id, limit=5)) for r in routines],
        "names": names,
        # Keyed by text, which is how a routine stores what it follows or listens to.
        "routine_names": {str(r.id): r.name for r in routines},
        "sources": {"": "Qualquer outra rotina do agente"}
        | {
            str(r.id): f"{r.name} · {names.get(r.agent_id, r.agent_id)}"
            for r in routines
            if r.origin is None
        },
        "channels": {str(c.id): c.name for c in core.messaging.channels()},
        "hook": None,  # the address and token of a webhook routine, right after it is created
        "form": {
            "agent_id": "",
            "name": "",
            "prompt": "",
            "schedule_kind": "interval",
            "schedule_expr": "",
            "after_routine_id": "",
            "after_status": "any",
            "channel_id": "",
            "contains": "",
            "runner": "queue",
            "read_only": True,
            "timeout_s": "600",
        },
        "error": "",
        **extra,
    }


def _routines_changed(request: Request, core: Core, **extra: Any) -> Response:
    if extra.get("hook") and "hx-request" not in request.headers:
        # No redirect: the token exists only in this answer.
        return render(request, "routines.html", _routines_context(core, **extra))
    return changed(
        request,
        page="routines.html",
        part="_routines.html",
        context=_routines_context(core, **extra),
        back_to="/routines",
        status=422 if extra.get("error") else 200,
    )


@router.get("/routines")
async def routines_page(request: Request, core: CoreDep) -> Response:
    return render(request, "routines.html", _routines_context(core))


@router.post("/routines")
async def create_routine(
    request: Request,
    core: CoreDep,
    agent_id: Text = "",
    name: Text = "",
    prompt: Text = "",
    schedule_kind: Text = "",
    schedule_expr: Text = "",
    after_routine_id: Text = "",
    after_status: Text = "any",
    channel_id: Text = "",
    contains: Text = "",
    runner: Text = "",
    read_only: Text = "",
    timeout_s: Text = "",
) -> Response:
    form = {
        "agent_id": agent_id,
        "name": name,
        "prompt": prompt,
        "schedule_kind": schedule_kind,
        "schedule_expr": schedule_expr.strip(),
        "after_routine_id": after_routine_id,
        "after_status": after_status,
        "channel_id": channel_id,
        "contains": contains,
        "runner": runner,
        # An unticked box is not sent at all; a hidden one is, so the runner decides.
        "read_only": runner == "print" and bool(read_only),
        "timeout_s": timeout_s,
    }
    created = _create_routine(core, form)
    if isinstance(created, str):
        return _routines_changed(request, core, error=created, form=form)
    if created.token is None:
        return _routines_changed(request, core)
    hook = {"url": f"{request.base_url}hooks/{created.id}", "token": created.token}
    return _routines_changed(request, core, hook=hook)


def _create_routine(core: Core, form: dict[str, Any]) -> Routine | str:
    """Create it, or say what is wrong with the form."""
    seconds = form["timeout_s"].strip()
    if core.agents.find(form["agent_id"]) is None:
        return "Escolha um agente."
    if not form["name"].strip() or not form["prompt"].strip():
        return "A rotina precisa de um nome e um prompt."
    if form["runner"] not in _RUNNERS:
        return "Executor inválido."
    if not re.fullmatch("[0-9]{1,5}", seconds) or not 0 < int(seconds) <= _MAX_TIMEOUT_S:
        return f"O tempo limite vai de 1 a {_MAX_TIMEOUT_S} segundos."
    kind = form["schedule_kind"]
    # What names the source of the trigger, and what narrows it.
    expr, narrowed = {
        "after": (form["after_routine_id"], form["after_status"]),
        "channel": (form["channel_id"], form["contains"]),
    }.get(kind, (form["schedule_expr"], ""))
    try:
        return core.routines.create(
            form["agent_id"],
            name=form["name"],
            prompt=form["prompt"],
            schedule_kind=kind,
            schedule_expr=expr,
            event_filter=narrowed,
            runner=form["runner"],
            read_only=form["read_only"],
            timeout_s=int(seconds),
        )
    except ScheduleError as exc:
        return str(exc)


@router.post("/routines/{routine_id}/enable")
async def enable_routine(request: Request, core: CoreDep, routine_id: int) -> Response:
    try:
        core.routines.set_enabled(routine_id, True)
    except LookupError as exc:
        raise NotFound("Esta rotina não existe.") from exc
    except ScheduleError as exc:
        return error_page(request, 422, str(exc))
    return _routines_changed(request, core)


@router.post("/routines/{routine_id}/disable")
async def disable_routine(request: Request, core: CoreDep, routine_id: int) -> Response:
    try:
        core.routines.set_enabled(routine_id, False)
    except LookupError as exc:
        raise NotFound("Esta rotina não existe.") from exc
    return _routines_changed(request, core)


@router.post("/routines/{routine_id}/delete")
async def delete_routine(request: Request, core: CoreDep, routine_id: int) -> Response:
    try:
        core.routines.delete(routine_id)
    except LookupError as exc:
        raise NotFound("Esta rotina não existe.") from exc
    return _routines_changed(request, core)


# --- channels ------------------------------------------------------------------------------------


def _channels_context(core: Core, **extra: Any) -> dict[str, Any]:
    channels = core.messaging.channels()
    return {
        "rows": [(channel, core.messaging.members(channel.id)) for channel in channels],
        "names": _names(core),
        "form": {"name": "", "members": []},
        "error": "",
        **extra,
    }


@router.get("/channels")
async def channels_page(request: Request, core: CoreDep) -> Response:
    return render(request, "channels.html", _channels_context(core))


@router.post("/channels")
async def create_channel(
    request: Request, core: CoreDep, name: Text = "", members: Many = None
) -> Response:
    extra: dict[str, Any] = {}
    try:
        core.messaging.create_channel(name.strip(), members or [])
    except MessagingError as exc:
        extra = {"error": _sentence(exc), "form": {"name": name, "members": members or []}}
    except LookupError as exc:
        raise NotFound("Este agente não existe.") from exc
    return changed(
        request,
        page="channels.html",
        part="_channels.html",
        context=_channels_context(core, **extra),
        back_to="/channels",
        status=422 if extra else 200,
    )


def _sentence(exc: MessagingError) -> str:
    text = str(exc)
    return f"{text[:1].upper()}{text[1:]}."


def _channel_context(core: Core, channel_id: int, **extra: Any) -> dict[str, Any]:
    channel = next((c for c in core.messaging.channels() if c.id == channel_id), None)
    if channel is None:
        raise NotFound("Este canal não existe.")
    items = core.messaging.work_items(channel_id)
    return {
        "channel": channel,
        "members": core.messaging.members(channel_id),
        "names": _names(core),
        "messages": core.messaging.read(channel_id, limit=100),
        "items": [(item, core.messaging.delegations(item.id)) for item in reversed(items)],
        "body": "",
        "item_form": {"title": "", "body": "", "owner": ""},
        "message_error": "",
        "item_error": "",
        **extra,
    }


def _channel_changed(
    request: Request, core: Core, channel_id: int, part: str, **extra: Any
) -> Response:
    return changed(
        request,
        page="channel.html",
        part=part,
        context=_channel_context(core, channel_id, **extra),
        back_to=f"/channels/{channel_id}",
        status=422 if extra else 200,
    )


@router.get("/channels/{channel_id}")
async def channel_page(request: Request, core: CoreDep, channel_id: int) -> Response:
    return render(request, "channel.html", _channel_context(core, channel_id))


@router.post("/channels/{channel_id}/members")
async def add_member(
    request: Request, core: CoreDep, channel_id: int, agent_id: Text = ""
) -> Response:
    try:
        core.messaging.add_member(channel_id, agent_id)
    except LookupError as exc:
        raise NotFound("Este canal ou agente não existe.") from exc
    return _channel_changed(request, core, channel_id, "_channel.html")


@router.post("/channels/{channel_id}/members/{agent_id}/remove")
async def remove_member(
    request: Request, core: CoreDep, channel_id: int, agent_id: str
) -> Response:
    core.messaging.remove_member(channel_id, agent_id)
    return _channel_changed(request, core, channel_id, "_channel.html")


@router.post("/channels/{channel_id}/messages")
async def post_message(
    request: Request, core: CoreDep, channel_id: int, body: Text = ""
) -> Response:
    extra: dict[str, Any] = {}
    try:
        core.messaging.post(channel_id, "user", body)
    except MessagingError as exc:
        extra = {"message_error": _sentence(exc), "body": body}
    except LookupError as exc:
        raise NotFound("Este canal não existe.") from exc
    return _channel_changed(request, core, channel_id, "_channel_messages.html", **extra)


@router.post("/channels/{channel_id}/work-items")
async def create_work_item(
    request: Request,
    core: CoreDep,
    channel_id: int,
    title: Text = "",
    body: Text = "",
    owner: Text = "",
) -> Response:
    extra: dict[str, Any] = {}
    try:
        core.messaging.create_work_item(
            channel_id, title=title, body=body, owner=owner, created_by="user"
        )
    except MessagingError as exc:
        form = {"title": title, "body": body, "owner": owner}
        extra = {"item_error": _sentence(exc), "item_form": form}
    except LookupError as exc:
        raise NotFound("Este canal não existe.") from exc
    return _channel_changed(request, core, channel_id, "_work_items.html", **extra)


@router.post("/work-items/{item_id}/delegate")
async def delegate(
    request: Request, core: CoreDep, item_id: int, to_agent: Text = "", note: Text = ""
) -> Response:
    try:
        item = core.messaging.delegate(item_id, to_agent=to_agent, by="user", note=note)
    except MessagingError as exc:
        return error_page(request, 422, _sentence(exc))
    except LookupError as exc:
        raise NotFound("Esta tarefa não existe.") from exc
    return _channel_changed(request, core, item.channel_id, "_work_items.html")


@router.post("/work-items/{item_id}/complete")
async def complete(request: Request, core: CoreDep, item_id: int) -> Response:
    try:
        item = core.messaging.complete(item_id, by="user")
    except MessagingError as exc:
        return error_page(request, 422, _sentence(exc))
    except LookupError as exc:
        raise NotFound("Esta tarefa não existe.") from exc
    return _channel_changed(request, core, item.channel_id, "_work_items.html")


# --- audit and doctor ----------------------------------------------------------------------------


@router.get("/audit")
async def audit_page(request: Request, core: CoreDep, agent: str = "", kind: str = "") -> Response:
    kind = kind.strip()
    limit = _AUDIT_SEARCHED if kind else _AUDIT_ROWS
    events = core.audit.tail(agent_id=agent or None, limit=limit)
    found = [event for event in events if event.kind.startswith(kind)][-_AUDIT_ROWS:]
    context = {
        "events": found[::-1],
        "names": _names(core),
        "agent": agent,
        "kind": kind,
        "rows": _AUDIT_ROWS,
        "searched": _AUDIT_SEARCHED,
        "folder": core.home / "audit",
    }
    return render(request, "audit.html", context)


@router.get("/doctor")
async def doctor_page(request: Request) -> Response:
    return render(request, "doctor.html", {"results": (await run_doctor()).results})
