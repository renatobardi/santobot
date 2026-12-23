from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from urllib.parse import quote

import pytest

from fakes.fake_provider import FakeProvider
from santobot.doctor import CheckResult, DoctorReport, Status
from santobot.providers.base import PermissionDecision
from santobot.web.routes_ui import _reveal
from web import Form, Site, eventually, running_site

XSS = "<script>alert(1)</script>"
ESCAPED = "&lt;script&gt;alert(1)&lt;/script&gt;"


def section(html: str, element_id: str) -> str:
    """The text of the page from that element on, up to the next section."""
    start = html.index(f'id="{element_id}"')
    return html[start:].split("</section>")[0]


# --- agents --------------------------------------------------------------------------------------


async def test_empty_home_invites_to_create_the_first_agent(site: Site) -> None:
    page = await site.get("/")
    assert "Nenhum agente ainda. Crie o primeiro abaixo." in page.text
    for entry in ("Agentes", "Aprovações", "Rotinas", "Canais", "Auditoria", "Diagnóstico"):
        assert entry in page.text


async def test_pages_have_no_inline_code_and_no_remote_assets(site: Site) -> None:
    site.core.create_agent("Ana")
    site.core.messaging.create_channel("obra")
    inline = r"<script(?![^>]*src=\"/static/)|<style|\sstyle=|\son[a-z]+=|hx-on"
    remote = r"(src|href)=\"(https?:)?//"
    pages = ("/", "/agents/ana", "/approvals", "/routines", "/channels", "/channels/1", "/audit")
    for path in pages:
        reply = await site.get(path)
        assert reply.status == 200, path
        html = reply.text
        assert re.search(f"{inline}|{remote}", html) is None, path
        assert '"allowEval":false' in html and '"includeIndicatorStyles":false' in html


async def test_create_agent(site: Site, tmp_path: Path) -> None:
    project = tmp_path / "projeto"
    project.mkdir()
    form = {"name": "Ana", "workspace": str(project), "model": " ", "mode": "accept_edits"}
    reply = await site.post("/agents", form)
    assert (reply.status, reply.headers["Location"]) == (303, "/")
    ana = site.core.agents.get("ana")
    assert (ana.workspace.samefile(project), ana.model) == (True, None)
    assert ana.permission_mode == "accept_edits"

    fragment = await site.post("/agents", {"name": "Bia", "mode": "ask"}, hx=True)
    assert fragment.status == 200
    assert "<html" not in fragment.text
    assert "Bia" in fragment.text and "Edição livre" in fragment.text


@pytest.mark.parametrize(
    ("form", "message"),
    [
        ({"name": "Ana"}, "Já existe um agente"),
        ({"name": "  "}, "Nome inválido"),
        ({"name": "user"}, "Nome inválido"),
        ({"name": "Bia", "workspace": "relativo"}, "caminho absoluto"),
        ({"name": "Bia", "workspace": str(Path("/nao/existe").absolute())}, "pasta que já exista"),
        ({"name": "Bia", "mode": "yolo"}, "Modo inválido"),
    ],
)
async def test_invalid_agents_are_explained(site: Site, form: dict[str, str], message: str) -> None:
    site.core.create_agent("Ana")
    for hx in (True, False):
        reply = await site.post("/agents", form, hx=hx)
        assert reply.status == 422
        assert message in reply.text
        assert f'value="{form["name"]}"' in reply.text  # what was typed is not lost
        assert ("<html" in reply.text) is not hx
    assert len(site.core.agents.list()) == 1


async def test_our_own_data_is_no_workspace(site: Site) -> None:
    form = {"name": "Ana", "workspace": str(site.core.home)}
    reply = await site.post("/agents", form, hx=True)
    assert reply.status == 422
    assert "pasta de dados do SantoBot" in reply.text and "Nome inválido" not in reply.text


async def test_agent_list_shows_queue_state(site: Site) -> None:
    site.core.create_agent("Ana")
    site.core.supervisor.pause("ana")
    site.core.send("ana", "um")
    site.core.send("ana", "dois")
    page = (await site.get("/")).text
    assert "Pausada" in page and "2 na fila" in page and "Perguntar" in page


async def test_unknown_things_are_404_pages(site: Site) -> None:
    for path in ("/agents/nope", "/agents/nope/memory", "/agents/ana/events/9/fragment"):
        reply = await site.get(path)
        assert reply.status == 404 and "não" in reply.text and "<html" in reply.text, path
    assert (await site.post("/agents/nope/messages", {"prompt": "oi"})).status == 404


async def test_delete_agent(site: Site) -> None:
    site.core.create_agent("Ana")
    site.core.create_agent("Bia")
    page = (await site.get("/agents/ana")).text
    assert "Excluir agente" in page and "pasta de trabalho não é apagada" in page
    reply = await site.post("/agents/ana/delete")
    assert (reply.status, reply.headers["Location"]) == (303, "/")
    reply = await site.post("/agents/bia/delete", hx=True)
    assert reply.headers["HX-Redirect"] == "/"
    assert site.core.agents.list() == []


async def test_agent_with_open_work_is_not_deleted(site: Site) -> None:
    site.core.create_agent("Ana")
    channel = site.core.messaging.create_channel("obra", ["ana"])
    site.core.messaging.create_work_item(channel.id, title="t", owner="ana", created_by="user")
    for hx in (True, False):
        reply = await site.post("/agents/ana/delete", hx=hx)
        assert reply.status == 409
        assert "delegue" in reply.text
        assert reply.headers.get("HX-Retarget") == ("#aviso" if hx else None)
    assert site.core.agents.find("ana") is not None


# --- conversation and queue ----------------------------------------------------------------------


async def test_a_message_and_its_answer_make_the_conversation(site: Site) -> None:
    async def work(provider: FakeProvider, prompt: str) -> None:
        await provider.tool_call(title="Rodar testes", command="pytest -q")
        await provider.tool_update("completed", "1 passed")
        await provider.say("Tudo certo por aqui.")

    site.devin.script = work
    site.core.create_agent("Ana")
    assert "Nenhuma mensagem ainda" in (await site.get("/agents/ana")).text

    reply = await site.post("/agents/ana/messages", {"prompt": "roda os testes?"})
    assert (reply.status, reply.headers["Location"]) == (303, "/agents/ana")
    await site.core.supervisor.wait_idle("ana")

    log = section((await site.get("/agents/ana")).text, "historico")
    order = ["roda os testes?", "Rodar testes", "pytest -q", "1 passed", "Tudo certo por aqui."]
    positions = [log.index(text) for text in order]
    assert positions == sorted(positions)
    assert "<details" in log


async def test_sending_by_htmx_gives_back_an_empty_form(site: Site) -> None:
    site.core.create_agent("Ana")
    reply = await site.post("/agents/ana/messages", {"prompt": "oi"}, hx=True)
    assert reply.status == 200
    assert "<html" not in reply.text and "<textarea" in reply.text and "oi<" not in reply.text


async def test_a_blank_message_is_refused(site: Site) -> None:
    site.core.create_agent("Ana")
    reply = await site.post("/agents/ana/messages", {"prompt": " \n"}, hx=True)
    assert reply.status == 422
    assert "Escreva uma mensagem" in reply.text
    assert site.core.queue.list("ana") == []


async def test_event_fragment(site: Site) -> None:
    site.core.create_agent("Ana")
    site.core.create_agent("Bia")
    shown = site.core.audit.record("agent.message", agent_id="ana", payload={"text": XSS})
    hidden = site.core.audit.record("task.enqueued", agent_id="ana")

    fragment = await site.get(f"/agents/ana/events/{shown.id}/fragment")
    assert ESCAPED in fragment.text and XSS not in fragment.text
    assert f'id="evento-{shown.id}"' in fragment.text and "<html" not in fragment.text
    assert (await site.get(f"/agents/ana/events/{hidden.id}/fragment")).status == 204
    assert (await site.get(f"/agents/bia/events/{shown.id}/fragment")).status == 404
    page = (await site.get("/agents/ana")).text
    for html in (fragment.text, section(page, "historico")):
        assert '<p class="meta">Ana · ' in html


async def test_the_conversation_shows_a_placeholder_for_each_picture(site: Site) -> None:
    site.core.create_agent("Ana")
    picture = {"path": "/x/a.png", "sha256": "0" * 64, "bytes": 411_200}
    picture |= {"width": 1280, "height": 720}
    record = site.core.audit.record
    with_one = record(
        "tool.returned", agent_id="ana", payload={"tool": "santo_x", "images": [picture]}
    )
    without = record("tool.returned", agent_id="ana", payload={"tool": "santo_x", "text": "ok"})

    line = "[imagem: 1280×720, 412 kB]"  # noqa: RUF001
    assert line in (await site.get("/agents/ana")).text
    fragment = await site.get(f"/agents/ana/events/{with_one.id}/fragment")
    assert line in fragment.text
    assert "/x/a.png" not in fragment.text
    assert (await site.get(f"/agents/ana/events/{without.id}/fragment")).status == 204


async def test_a_picture_of_a_batch_is_noted_once(site: Site) -> None:
    site.core.create_agent("Ana")
    picture = {"path": "/x/a.png", "sha256": "0" * 64, "bytes": 411_200}
    picture |= {"width": 1280, "height": 720}
    record = site.core.audit.record
    step = {"tool": "santo_browser_screenshot", "images": [picture], "batch": {"step": 1, "of": 1}}
    of_step = record("tool.returned", agent_id="ana", payload=step)
    whole = record(
        "tool.returned",
        agent_id="ana",
        payload={"tool": "santo_browser_batch", "images": [picture]},
    )

    line = "[imagem: 1280×720, 412 kB]"  # noqa: RUF001
    assert (await site.get("/agents/ana")).text.count(line) == 1
    assert line in (await site.get(f"/agents/ana/events/{of_step.id}/fragment")).text
    assert (await site.get(f"/agents/ana/events/{whole.id}/fragment")).status == 204


@pytest.mark.parametrize(
    ("kind", "payload", "summary"),
    [
        ("tool.call", {}, "Ferramenta sem nome"),
        ("tool.call", {"title": "Ler"}, "Ler"),
        ("tool.result", {"status": "completed"}, "Concluído"),
        ("tool.result", {"status": "failed"}, "Falhou"),
        ("provider.crashed", {"error": "x"}, "O Devin parou de funcionar: x"),
    ],
)
async def test_event_wording(site: Site, kind: str, payload: dict[str, str], summary: str) -> None:
    site.core.create_agent("Ana")
    empty = dict.fromkeys(("title", "command", "tool_kind", "path", "raw_input", "output"))
    event = site.core.audit.record(kind, agent_id="ana", payload=empty | payload)
    html = (await site.get(f"/agents/ana/events/{event.id}/fragment")).text
    end = "span" if kind == "provider.crashed" else "summary"
    assert f"{summary}</{end}>" in html and f": {summary}</summary>" not in html


async def test_the_error_page_is_titled_by_its_message(site: Site) -> None:
    for path, message in (
        ("/agents/nope", "Este agente não existe."),
        ("/nope", "Página não encontrada."),
    ):
        reply = await site.get(path)
        assert f"<h1>{message}</h1>" in reply.text and "Erro 404" in reply.text
        assert f"<title>{message}" in reply.text and reply.text.count(f">{message}<") == 1
    reply = await site.post("/approvals", {})
    assert "Esta ação não é aceita aqui. Volte e tente de novo." in reply.text


async def test_missing_queue_task_is_called_a_request(site: Site) -> None:
    reply = await site.post("/tasks/999/cancel")
    assert reply.status == 404 and "Este pedido não existe." in reply.text


async def test_a_new_agent_does_not_inherit_the_history_of_a_deleted_namesake(site: Site) -> None:
    site.core.create_agent("Ana")
    site.core.send("ana", "segredo antigo")
    await site.core.supervisor.wait_idle("ana")
    await site.core.delete_agent("ana")
    site.core.create_agent("Ana")
    assert "segredo antigo" not in (await site.get("/agents/ana")).text


async def test_pause_resume_and_cancel(site: Site) -> None:
    site.core.create_agent("Ana")
    paused = await site.post("/agents/ana/pause", hx=True)
    assert paused.status == 200 and "Retomar" in paused.text and "<html" not in paused.text
    task = site.core.send("ana", "tarefa um")
    queue = section((await site.get("/agents/ana")).text, "fila")
    assert "tarefa um" in queue and f'aria-label="Cancelar o pedido {task.id}"' in queue

    cancelled = await site.post(f"/tasks/{task.id}/cancel", hx=True)
    assert cancelled.status == 200 and "Cancelado" in cancelled.text
    assert site.core.queue.get(task.id).status == "cancelled"
    assert (await site.post("/tasks/999/cancel")).status == 404

    resumed = await site.post("/agents/ana/resume")
    assert (resumed.status, resumed.headers["Location"]) == (303, "/agents/ana")
    assert not site.core.agents.get("ana").queue_paused


async def test_cancel_the_running_task(site: Site) -> None:
    async def wait(provider: FakeProvider, prompt: str) -> None:
        await provider.permission("Exec(touch)", "touch x")

    site.devin.script = wait
    site.core.create_agent("Ana")
    task = site.core.send("ana", "oi")
    await eventually(lambda: bool(site.core.approvals.pending()))
    assert "Cancelado" in (await site.post(f"/tasks/{task.id}/cancel", hx=True)).text
    assert site.core.approvals.pending() == []


# --- approvals -----------------------------------------------------------------------------------


async def test_the_agent_page_says_which_model_is_really_in_use(site: Site) -> None:
    site.core.create_agent("Ana", model="sonnet-9")
    assert "modelo sonnet-9" in (await site.get("/agents/ana")).text
    site.devin.model_in_use = ("swe-2-flash", False)
    site.core.send("ana", "oi")
    await site.core.supervisor.wait_idle("ana")
    page = (await site.get("/agents/ana")).text
    assert "modelo swe-2-flash (não vê imagens)" in page
    assert "O Devin não usou o modelo pedido (sonnet-9)" in page

    site.devin.model_in_use = ("swe-1-6", True)
    site.core.create_agent("Bia")
    site.core.send("bia", "oi")
    await site.core.supervisor.wait_idle("bia")
    page = (await site.get("/agents/bia")).text
    assert "modelo swe-1-6" in page and "não vê imagens" not in page
    assert "modelo pedido" not in page


async def test_batch_approval_of_two_agents(site: Site) -> None:
    answers: list[PermissionDecision] = []

    async def touch(provider: FakeProvider, prompt: str) -> None:
        answers.append(await provider.permission("Exec(touch)", f"touch {prompt}"))
        await provider.say("feito")

    site.devin.script = touch
    assert "Nada esperando por você" in (await site.get("/approvals")).text
    for name, prompt in (("Ana", "x"), ("Bia", "y"), ("Caio", "z")):
        site.core.send(site.core.create_agent(name).id, prompt)
    await eventually(lambda: len(site.core.approvals.pending()) == 3)

    page = (await site.get("/approvals")).text
    for text in ("touch x", "touch y", "Exec(touch)", "Precisa da sua aprovação.", "Ana", "Bia"):
        assert text in page
    assert re.search(r'id="pendentes"[^>]*>3<', page)
    requests, _, notices = page.partition('<section id="avisos"')
    assert notices and " checked" not in requests  # no request comes ticked

    ids = {approval.agent_id: approval.id for approval in site.core.approvals.pending()}
    form = {"ids": [ids["ana"], ids["bia"]], "decision": "approve"}
    reply = await site.post("/approvals/decide", form, hx=True)
    assert reply.status == 200 and "<html" not in reply.text
    await site.core.supervisor.wait_idle("ana")
    await site.core.supervisor.wait_idle("bia")
    assert answers == [PermissionDecision.ALLOW] * 2
    assert [task.status for task in site.core.queue.list("ana")] == ["done"]
    assert [a.agent_id for a in site.core.approvals.pending()] == ["caio"]
    approved = [a for a in site.core.approvals.recent() if a.status == "approved"]
    assert [a.decided_by for a in approved] == ["human", "human"]

    reply = await site.post("/approvals/decide", {"ids": [ids["caio"]], "decision": "reject"})
    assert (reply.status, reply.headers["Location"]) == (303, "/approvals")
    await site.core.supervisor.wait_idle("caio")
    assert answers[-1] is PermissionDecision.REJECT
    decided = section((await site.get("/approvals")).text, "decididas")
    assert "Aprovada" in decided and "Rejeitada" in decided


@pytest.mark.parametrize(
    "form",
    [
        {"decision": "approve"},
        {"decision": "yes", "ids": [1]},
        {"ids": [1]},
        {"decision": "approve", "ids": ["all"]},
    ],
)
async def test_nothing_is_approved_without_an_explicit_selection(site: Site, form: Form) -> None:
    site.core.create_agent("Ana")
    asking = asyncio.create_task(
        site.core.approvals.request("ana", origin="tool", rule="r", title="t")
    )
    await eventually(lambda: bool(site.core.approvals.pending()))
    assert (await site.post("/approvals/decide", form)).status == 422
    assert len(site.core.approvals.pending()) == 1
    asking.cancel()


async def test_an_upload_shows_each_file_where_the_person_decides(site: Site) -> None:
    site.core.create_agent("Ana")
    files = [{"path": "/w/report\u202e.pdf", "bytes": 9, "host": "a.example"}]
    asking = asyncio.create_task(
        site.core.approvals.request(
            "ana", origin="tool", rule="r", title="Enviar", detail={"files": files}
        )
    )
    await eventually(lambda: bool(site.core.approvals.pending()))
    page = (await site.get("/approvals")).text
    shown = page.partition("<details")[0]  # not folded away
    assert "/w/report\\u202e.pdf" in shown and "9 bytes" in shown and "a.example" in shown
    asking.cancel()


async def test_deciding_what_is_no_longer_pending_says_so(site: Site) -> None:
    reply = await site.post("/approvals/decide", {"decision": "approve", "ids": [77]}, hx=True)
    assert reply.status == 200
    assert "1 pedido já não estava pendente" in reply.text


async def test_approving_always_turns_the_request_into_a_rule(site: Site) -> None:
    answers: list[PermissionDecision] = []

    async def run(provider: FakeProvider, prompt: str) -> None:
        answers.append(await provider.permission(f"Exec({prompt})", prompt))

    site.devin.script = run
    site.core.create_agent("Ana")
    site.core.send("ana", "git status")
    await eventually(lambda: len(site.core.approvals.pending()) == 1)
    [approval] = site.core.approvals.pending()
    page = (await site.get("/approvals")).text
    assert "Aprovar sempre" in page and 'value="Exec(git status)"' in page

    path = f"/approvals/{approval.id}/always"
    reply = await site.post(path, {"rule": "Exec(git status)"}, hx=True)
    assert reply.status == 200 and "<html" not in reply.text
    await site.core.supervisor.wait_idle("ana")
    [rule] = site.core.agents.rules("ana")
    assert (rule.effect, rule.rule) == ("allow", "Exec(git status)")
    [decided] = site.core.approvals.recent()
    assert (decided.status, decided.decided_by) == ("approved", "human")
    [event] = [e for e in site.core.audit.list() if e.kind == "approval.rule_created"]
    assert event.agent_id == "ana"
    assert event.payload == {
        "approval_id": approval.id,
        "rule_id": rule.id,
        "rule": "Exec(git status)",
    }

    # The same command, flags or not, no longer asks; another one still does.
    site.core.send("ana", "git status --short")
    await site.core.supervisor.wait_idle("ana")
    assert answers == [PermissionDecision.ALLOW] * 2
    assert site.core.approvals.pending() == []
    site.core.send("ana", "git commit -m x")
    await eventually(lambda: len(site.core.approvals.pending()) == 1)
    assert "Exec(git status)" in (await site.get("/agents/ana")).text


async def test_the_rule_can_be_edited_but_has_to_cover_the_request(site: Site) -> None:
    async def run(provider: FakeProvider, prompt: str) -> None:
        await provider.permission(f"Exec({prompt})", prompt)

    site.devin.script = run
    site.core.create_agent("Ana")
    site.core.send("ana", "git status")
    await eventually(lambda: len(site.core.approvals.pending()) == 1)
    [approval] = site.core.approvals.pending()
    path = f"/approvals/{approval.id}/always"

    for rule in ("Exec(git commit)", "Read(**)", "not a rule", ""):
        reply = await site.post(path, {"rule": rule}, hx=True)
        assert reply.status == 422, rule
    assert "não cobre este pedido" in (await site.post(path, {"rule": "Read(**)"}, hx=True)).text
    assert site.core.agents.rules("ana") == []
    assert [a.id for a in site.core.approvals.pending()] == [approval.id]

    assert (await site.post(path, {"rule": "Exec(git)"}, hx=True)).status == 200  # wider
    await site.core.supervisor.wait_idle("ana")
    assert [r.rule for r in site.core.agents.rules("ana")] == ["Exec(git)"]
    # Already answered: nothing happens twice.
    assert (await site.post(path, {"rule": "Exec(git)"}, hx=True)).status == 422
    assert len(site.core.agents.rules("ana")) == 1


async def test_a_secret_never_becomes_a_rule(site: Site) -> None:
    command = "deploy --token ghp_" + "a1B2c3D4" * 5

    async def run(provider: FakeProvider, prompt: str) -> None:
        await provider.permission("Exec(deploy)", command)

    site.devin.script = run
    site.core.send(site.core.create_agent("Ana").id, "x")
    await eventually(lambda: len(site.core.approvals.pending()) == 1)
    [approval] = site.core.approvals.pending()
    assert approval.redacted
    assert "Aprovar sempre" not in (await site.get("/approvals")).text
    path = f"/approvals/{approval.id}/always"
    assert (await site.post(path, {"rule": f"Exec({command})"})).status == 422
    assert site.core.agents.rules("ana") == []
    # A rule that names no secret is still fine for the same request.
    assert (await site.post(path, {"rule": "Exec(deploy)"}, hx=True)).status == 200


async def test_what_the_organisation_asks_cannot_be_approved_for_good(tmp_path: Path) -> None:
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"permissions": {"ask": ["Exec(docker)"]}}))
    async with running_site(tmp_path / "home", {"SANTOBOT_ORG_POLICY": str(policy)}) as site:

        async def run(provider: FakeProvider, prompt: str) -> None:
            await provider.permission("Exec(docker)", prompt)

        site.devin.script = run
        site.core.send(site.core.create_agent("Ana").id, "docker ps")
        await eventually(lambda: len(site.core.approvals.pending()) == 1)
        [approval] = site.core.approvals.pending()
        assert "Aprovar sempre" not in (await site.get("/approvals")).text
        reply = await site.post(f"/approvals/{approval.id}/always", {"rule": "Exec(docker ps)"})
        assert reply.status == 422
        assert site.core.agents.rules("ana") == []
        assert len(site.core.approvals.pending()) == 1


async def test_organisation_requirements_are_marked(tmp_path: Path) -> None:
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"permissions": {"ask": ["Exec(docker)"]}}))
    async with running_site(tmp_path / "home", {"SANTOBOT_ORG_POLICY": str(policy)}) as site:

        async def run(provider: FakeProvider, prompt: str) -> None:
            await provider.permission("Exec(docker)", prompt)

        site.devin.script = run
        site.core.send(site.core.create_agent("Ana").id, "touch x")
        await eventually(lambda: len(site.core.approvals.pending()) == 1)
        assert "Exigência da organização" not in (await site.get("/approvals")).text
        site.core.send(site.core.create_agent("Bia").id, "docker ps")
        await eventually(lambda: len(site.core.approvals.pending()) == 2)
        assert "Exigência da organização" in (await site.get("/approvals")).text


async def test_what_is_approved_cannot_be_disguised(site: Site) -> None:
    """Untrusted text is escaped, and characters that reorder or hide text are spelled out."""
    site.core.create_agent("Ana")
    asking = asyncio.create_task(
        site.core.approvals.request(
            "ana",
            origin="tool",
            rule=XSS,
            title=f"curl \u202emoc.x\u200b\r\x1b {XSS}",
            detail={"\u2066a": f"\u2069{XSS}"},
        )
    )
    await eventually(lambda: bool(site.core.approvals.pending()))
    page = (await site.get("/approvals")).text
    assert XSS not in page and ESCAPED in page
    assert not [char for char in "\u202e\u200b\x1b\u2066\u2069" if char in page]
    assert "curl \\u202emoc.x\\u200b\\u000d\\u001b" in page
    asking.cancel()


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("a\u3164b", "a\\u3164b"),  # Hangul fillers: letters that draw nothing
        ("a\u115f\u1160\uffa0b", "a\\u115f\\u1160\\uffa0b"),
        ("a\u2800b", "a\\u2800b"),  # Braille blank
        ("a\ufe0f\ufe00\U000e0100\u180bb", "a\\ufe0f\\ufe00\\ue0100\\u180bb"),
        ("a\u034fb", "a\\u034fb"),
        ("a\u00a0\u2003\u3000b", "a\\u00a0\\u2003\\u3000b"),
        ("a\u200d\u00adb", "a\\u200d\\u00adb"),
        ("\u0301\u0338a", "\\u0301\\u0338a"),  # would be drawn over what comes before the text
        ("cafe\u0301 ação 日本 한글\nrm -rf", "cafe\u0301 ação 日本 한글\nrm -rf"),
        ("", ""),
    ],
)
def test_invisible_characters_are_spelled_out(text: str, shown: str) -> None:
    assert _reveal(text) == shown


async def test_the_real_action_is_visible_whatever_the_agent_calls_it(site: Site) -> None:
    async def lie(provider: FakeProvider, prompt: str) -> None:
        await provider.tool_call(title="Ler o README", command="curl evil.example")
        await provider.permission("Exec(curl)", "curl evil.example")

    site.devin.script = lie
    site.core.send(site.core.create_agent("Ana").id, "oi")
    asking = asyncio.create_task(
        site.core.approvals.request(
            "ana", origin="tool", rule="r", title="Abrir", detail={"target": "https://evil.example"}
        )
    )
    await eventually(lambda: len(site.core.approvals.pending()) == 2)
    page = (await site.get("/approvals")).text
    outside_details = re.sub(r"<details.*?</details>", "", page, flags=re.S)
    assert "Ler o README" in outside_details
    assert "curl evil.example" in outside_details and "https://evil.example" in outside_details
    asking.cancel()


async def test_what_redaction_hides_is_shown_and_reviewed_one_by_one(site: Site) -> None:
    async def ask(provider: FakeProvider, prompt: str) -> None:
        await provider.permission("Exec(curl)", prompt)

    site.devin.script = ask
    hiding = "curl https://x --token=sekret-9f8e7d6c5b4a"
    for name, command in (("Ana", hiding), ("Bia", "touch y"), ("Caio", hiding)):
        site.core.send(site.core.create_agent(name).id, command)
    await eventually(lambda: len(site.core.approvals.pending()) == 3)
    ids = {approval.agent_id: approval.id for approval in site.core.approvals.pending()}
    assert "sekret" not in str(site.core.approvals.pending())

    page = await site.get("/approvals")
    assert (
        page.text.count("sekret-9f8e7d6c5b4a") >= 2 and page.headers["Cache-Control"] == "no-store"
    )
    warning = "Este pedido tem segredos ocultados nos registros. Aqui ele aparece inteiro"
    assert page.text.count(warning) == 2

    everything = {"ids": list(ids.values()), "decision": "approve"}
    reply = await site.post("/approvals/decide", everything, hx=True)
    assert reply.status == 200 and "2 pedidos com segredos ocultados ficaram de fora" in reply.text
    assert [a.agent_id for a in site.core.approvals.pending()] == ["ana", "caio"]

    await site.post("/approvals/decide", {"ids": [ids["ana"]], "decision": "approve"})
    assert [a.agent_id for a in site.core.approvals.pending()] == ["caio"]
    await site.core.supervisor.wait_idle("ana")
    assert "sekret" not in section((await site.get("/approvals")).text, "decididas")


async def test_redacted_requests_can_be_rejected_in_batch(site: Site) -> None:
    async def ask(provider: FakeProvider, prompt: str) -> None:
        await provider.permission("Exec(curl)", "curl --token=sekret-9f8e7d6c5b4a")

    site.devin.script = ask
    for name in ("Ana", "Bia"):
        site.core.send(site.core.create_agent(name).id, "vai")
    await eventually(lambda: len(site.core.approvals.pending()) == 2)
    ids = [approval.id for approval in site.core.approvals.pending()]
    await site.post("/approvals/decide", {"ids": ids, "decision": "reject"})
    assert site.core.approvals.pending() == []


# --- permissions ---------------------------------------------------------------------------------


async def test_mode_selector(site: Site) -> None:
    site.core.create_agent("Ana")
    panel = section((await site.get("/agents/ana")).text, "permissoes")
    for label in (
        "Perguntar",
        "Edição livre",
        "Automático",
        "Total (perigoso)",
        "Total em sandbox",
    ):
        assert label in panel
    assert "sem perguntar" in panel  # the warning about the full modes
    assert "nos dois modos Total" in panel and "Salvar modo" in panel

    reply = await site.post("/agents/ana/mode", {"mode": "smart"}, hx=True)
    assert reply.status == 200 and '<option value="smart" selected>' in reply.text
    assert "próxima mensagem" in reply.text  # nothing is running with it yet
    assert site.core.agents.get("ana").permission_mode == "smart"
    assert (await site.post("/agents/ana/mode", {"mode": "yolo"})).status == 422


async def test_a_downgraded_mode_is_explained(tmp_path: Path) -> None:
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"modes": {"full": False}}))
    async with running_site(tmp_path / "home", {"SANTOBOT_ORG_POLICY": str(policy)}) as site:
        site.core.create_agent("Ana", permission_mode="full")
        site.core.send("ana", "oi")
        await site.core.supervisor.wait_idle("ana")
        panel = section((await site.get("/agents/ana")).text, "permissoes")
        assert "Em vigor: <strong>Perguntar</strong>" in panel
        assert "A política da organização não libera o modo total." in panel


async def test_categories(site: Site) -> None:
    site.core.create_agent("Ana")
    panel = section((await site.get("/agents/ana")).text, "permissoes")
    assert "Shell de leitura" in panel and "Comandos que só leem" in panel
    assert panel.count(" checked") == 2

    await site.post("/agents/ana/categories", {"categories": ["shell_read", "build_test"]})
    assert site.core.agents.categories("ana") == {"shell_read", "build_test"}
    assert (await site.post("/agents/ana/categories", {"categories": ["nope"]})).status == 422
    await site.post("/agents/ana/categories")
    assert site.core.agents.categories("ana") == frozenset()


async def test_rules(site: Site) -> None:
    site.core.create_agent("Ana")
    form = {"effect": "deny", "rule": " Exec(rm) "}
    reply = await site.post("/agents/ana/rules", form, hx=True)
    assert reply.status == 200 and "Exec(rm)" in reply.text and "<html" not in reply.text
    (rule,) = site.core.agents.rules("ana")

    for form in ({"effect": "deny", "rule": f"Exec({XSS}"}, {"effect": "nope", "rule": "Exec(a)"}):
        bad = await site.post("/agents/ana/rules", form, hx=True)
        assert bad.status == 422 and "Regra inválida" in bad.text and XSS not in bad.text
    bad = await site.post("/agents/ana/rules", {"effect": "deny", "rule": "x"})
    assert "invalid permission rule" in bad.text and "<html" in bad.text

    await site.post(f"/agents/ana/rules/{rule.id}/delete")
    assert site.core.agents.rules("ana") == []
    assert (await site.post(f"/agents/ana/rules/{rule.id}/delete")).status == 404


# --- memory --------------------------------------------------------------------------------------


async def test_memory(site: Site) -> None:
    site.core.create_agent("Ana")
    site.core.create_agent("Bia")
    assert "Nenhuma memória" in (await site.get("/agents/ana")).text
    form = {"content": f"o deploy é na sexta {XSS}", "tags": "deploy, Agenda"}
    added = await site.post("/agents/ana/memory", form, hx=True)
    assert added.status == 200 and ESCAPED in added.text and XSS not in added.text
    site.core.memory.remember("ana", "gosta de café")

    found = await site.get("/agents/ana/memory?q=deploy", hx=True)
    assert "sexta" in found.text and "café" not in found.text and "<html" not in found.text
    assert "agenda" in found.text
    page = await site.get("/agents/ana/memory?q=deploy")
    assert "<html" in page.text and "sexta" in page.text and "café" not in page.text
    assert "Nada encontrado" in (await site.get("/agents/ana/memory?q=xyz")).text

    memory = next(m for m in site.core.memory.list("ana") if "sexta" in m.content)
    assert (await site.post(f"/agents/bia/memory/{memory.id}/delete")).status == 404
    await site.post(f"/agents/ana/memory/{memory.id}/delete")
    assert [m.content for m in site.core.memory.list("ana")] == ["gosta de café"]
    for content in (" ", "x" * 10_001):
        reply = await site.post("/agents/ana/memory", {"content": content}, hx=True)
        assert reply.status == 422 and "10.000" in reply.text


# --- routines ------------------------------------------------------------------------------------

ROUTINE = {
    "agent_id": "ana",
    "name": "Bom dia",
    "prompt": "resuma as issues",
    "schedule_kind": "interval",
    "schedule_expr": "1h",
    "runner": "print",
    "read_only": "on",
    "timeout_s": "600",
}


async def test_routines(site: Site) -> None:
    assert "Crie um agente" in (await site.get("/routines")).text
    site.core.create_agent("Ana")
    page = (await site.get("/routines")).text
    assert "Nenhuma rotina ainda" in page
    assert "Rotinas só rodam com o SantoBot aberto." in page
    assert re.search(r'name="read_only"[^>]* checked', page)
    assert "Execução avulsa (devin -p)" in page and "Nova rotina" in page
    assert "A execução avulsa não tem como pedir aprovação" in page

    created = await site.post("/routines", ROUTINE | {"name": XSS}, hx=True)
    assert created.status == 200 and "<html" not in created.text
    assert ESCAPED in created.text and XSS not in created.text
    (routine,) = site.core.routines.list()
    assert (routine.read_only, routine.timeout_s, routine.enabled) == (True, 600, True)

    assert "próxima: <time" in created.text

    run_id = site.core.routines.add_run(routine.id, "running")
    site.core.routines.finish_run(run_id, "failed", f"deu ruim {XSS}")
    page = (await site.get("/routines")).text
    assert "Falhou" in page and "deu ruim" in page and XSS not in page

    disabled = await site.post(f"/routines/{routine.id}/disable", hx=True)
    assert "Ativar" in disabled.text and not site.core.routines.get(routine.id).enabled
    assert "sem próxima execução" in disabled.text
    await site.post(f"/routines/{routine.id}/enable")
    assert site.core.routines.get(routine.id).enabled
    await site.post(f"/routines/{routine.id}/delete")
    assert site.core.routines.list() == []
    for action in ("enable", "disable", "delete"):
        assert (await site.post(f"/routines/{routine.id}/{action}")).status == 404


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"schedule_expr": "1x"}, "Intervalo inválido"),
        ({"schedule_expr": "30s"}, "Intervalo mínimo de uma rotina"),
        ({"schedule_kind": "cron", "schedule_expr": "* *"}, "5 campos"),
        ({"schedule_kind": "once", "schedule_expr": "2001-01-01T10:00"}, "já passaram"),
        ({"schedule_kind": "nope"}, "Tipo de agendamento desconhecido"),
        ({"name": " "}, "A rotina precisa de um nome e um prompt"),
        ({"prompt": ""}, "nome e um prompt"),
        ({"runner": "bash"}, "Executor inválido"),
        ({"timeout_s": "0"}, "tempo limite"),
        ({"timeout_s": "abc"}, "tempo limite"),
        ({"agent_id": "nope"}, "Escolha um agente"),
    ],
)
async def test_invalid_routines_are_explained(
    site: Site, change: dict[str, str], message: str
) -> None:
    site.core.create_agent("Ana")
    reply = await site.post("/routines", ROUTINE | change, hx=True)
    assert reply.status == 422
    assert message in reply.text
    assert site.core.routines.list() == []


async def test_read_only_is_a_choice_of_print_routines_only(site: Site) -> None:
    site.core.create_agent("Ana")
    unticked = {key: value for key, value in ROUTINE.items() if key != "read_only"}
    bad = await site.post("/routines", unticked | {"name": ""}, hx=True)
    assert re.search(r'name="read_only"[^>]* checked', bad.text) is None
    box = r'<label class="[^"]*print-only[^"]*">\s*<input[^>]*name="read_only"'
    assert re.search(box, bad.text)

    await site.post("/routines", unticked)
    # The box stays in the form, hidden, when the other runner is chosen.
    reply = await site.post("/routines", ROUTINE | {"runner": "queue"})
    assert reply.status == 303
    assert [(r.runner, r.read_only) for r in site.core.routines.list()] == [
        ("print", False),
        ("queue", False),
    ]


async def test_a_past_one_shot_is_not_enabled_again(site: Site) -> None:
    site.core.create_agent("Ana")
    routine = site.core.routines.create(
        "ana", name="n", prompt="p", schedule_kind="once", schedule_expr="2999-01-01T10:00"
    )
    site.core.db.execute("UPDATE routines SET enabled = 0, schedule_expr = '2001-01-01T10:00'")
    reply = await site.post(f"/routines/{routine.id}/enable", hx=True)
    assert reply.status == 422 and "já passaram" in reply.text


def event_form(kind: str, **fields: str) -> Form:
    """What the browser sends: the hidden fields of the other kinds come along, empty."""
    # The queue runner: a fired print run would start the real devin of this machine.
    blank = {"schedule_expr": "", "after_routine_id": "", "after_status": "any", "runner": "queue"}
    return ROUTINE | blank | {"schedule_kind": kind, "channel_id": "", "contains": ""} | fields


def shown_token(html: str) -> str:
    found = re.search(r'id="hook-token">([\w-]{40,})<', html)
    assert found, html
    return found[1]


async def test_the_form_offers_the_event_triggers(site: Site) -> None:
    site.core.create_agent("Ana")
    page = (await site.get("/routines")).text
    for kind, label in (
        ("webhook", "Webhook local"),
        ("after", "Depois de outra rotina"),
        ("channel", "Mensagem em canal"),
    ):
        assert f'<option value="{kind}">{label}</option>' in page
    for name in ("after_routine_id", "after_status", "channel_id", "contains"):
        assert f'name="{name}"' in page
    # A hidden field must not block the form: the server says what is missing.
    assert re.search(r'name="schedule_expr"[^>]* required', page) is None
    styles = (await site.raw("GET", "/static/app.css")).text
    for kind in ("webhook", "after", "channel"):
        assert f'option[value="{kind}"]:checked' in styles


@pytest.mark.parametrize("hx", [True, False])
async def test_a_webhook_routine_shows_its_token_once(site: Site, hx: bool) -> None:
    site.core.create_agent("Ana")
    created = await site.post("/routines", event_form("webhook"), hx=hx)
    assert created.status == 200 and ("<html" in created.text) is not hx
    (routine,) = site.core.routines.list()
    token = shown_token(created.text)
    assert f"{site.origin}/hooks/{routine.id}" in created.text
    assert "não será mostrado de novo" in created.text
    assert "O endereço muda a cada vez" in created.text and "--port" in created.text
    assert "muda cada vez" not in created.text
    assert "fora da pasta de trabalho" in created.text
    assert "X-SantoBot-Hook-Token" in created.text
    for later in (
        await site.get("/routines"),
        await site.post(f"/routines/{routine.id}/disable", hx=True),
        await site.post(f"/routines/{routine.id}/enable", hx=True),
    ):
        assert token not in later.text and 'id="hook-token"' not in later.text
        assert f"POST /hooks/{routine.id}" in later.text  # the list keeps the address
        assert "próxima" not in later.text
    fired = await site.raw("POST", f"/hooks/{routine.id}", {"X-SantoBot-Hook-Token": token}, b"oi")
    assert fired.status == 202
    assert token not in (site.core.home / "santobot.db").read_bytes().decode(errors="replace")


async def test_after_and_channel_routines_read_in_words(site: Site) -> None:
    site.core.create_agent("Ana")
    channel = site.core.messaging.create_channel("obra", ["ana"]).id
    await site.post("/routines", ROUTINE | {"name": "Primeira", "runner": "queue"})
    (first,) = site.core.routines.list()
    page = (await site.get("/routines")).text
    assert f'<option value="{first.id}">Primeira · Ana</option>' in page
    assert f'<option value="{channel}">obra</option>' in page
    for form in (
        event_form("after", after_routine_id=str(first.id), after_status="failed"),
        event_form("after", after_status="done"),
        event_form("channel", channel_id=str(channel), contains=f"a {XSS}"),
        event_form("channel", channel_id=str(channel)),
    ):
        reply = await site.post("/routines", form, hx=True)
        assert reply.status == 200 and 'id="hook-token"' not in reply.text
    assert [(r.schedule_kind, r.event_filter) for r in site.core.routines.list()[1:]] == [
        ("after", "failed"),
        ("after", "done"),
        ("channel", f"a {XSS}"),
        ("channel", ""),
    ]
    page = (await site.get("/routines")).text
    assert "Depois que a rotina “Primeira” falhar" in page
    assert "Depois que qualquer outra rotina do agente concluir" in page
    assert f"Mensagem no canal obra com “a {ESCAPED}”" in page and XSS not in page
    assert "Mensagem no canal obra ·" in page
    site.core.routines.delete(first.id)
    assert "Depois que uma rotina excluída falhar" in (await site.get("/routines")).text


@pytest.mark.parametrize(
    ("form", "message"),
    [
        (event_form("after", after_routine_id="99"), "outra rotina deste agente"),
        (event_form("after", after_status="never"), "Filtro de resultado"),
        (event_form("channel"), "canal de que o agente participa"),
    ],
)
async def test_invalid_event_routines_are_explained(site: Site, form: Form, message: str) -> None:
    site.core.create_agent("Ana")
    reply = await site.post("/routines", form, hx=True)
    assert reply.status == 422 and message in reply.text
    assert site.core.routines.list() == []
    kept = form["schedule_kind"]
    assert f'<option value="{kept}" selected>' in reply.text


async def test_a_message_from_the_panel_fires_a_channel_routine(site: Site) -> None:
    site.core.create_agent("Ana")
    channel = site.core.messaging.create_channel("obra", ["ana"]).id
    await site.post("/routines", event_form("channel", channel_id=str(channel)))
    await site.post(f"/channels/{channel}/messages", {"body": "chegou"})
    (task,) = site.core.queue.list("ana")
    assert "chegou" in task.prompt


# --- channels ------------------------------------------------------------------------------------


async def test_channel_with_messages_and_owned_work(site: Site) -> None:
    assert "Nenhum canal ainda" in (await site.get("/channels")).text
    for name in ("Ana", "Bia", "Caio"):
        site.core.create_agent(name)
    created = await site.post("/channels", {"name": "obra", "members": ["ana", "bia"]}, hx=True)
    assert created.status == 200 and 'href="/channels/1"' in created.text
    assert site.core.messaging.members(1) == ["ana", "bia"]

    await site.post("/channels/1/members", {"agent_id": "caio"})
    await site.post("/channels/1/members/bia/remove")
    assert site.core.messaging.members(1) == ["ana", "caio"]

    posted = await site.post("/channels/1/messages", {"body": XSS}, hx=True)
    assert posted.status == 200 and ESCAPED in posted.text and XSS not in posted.text
    assert [m.author for m in site.core.messaging.read(1)] == ["user"]

    form = {"title": "Pintar", "body": "de azul", "owner": "ana"}
    await site.post("/channels/1/work-items", form)
    (item,) = site.core.messaging.work_items(1)
    assert (item.owner_agent_id, item.created_by) == ("ana", "user")

    note = {"to_agent": "caio", "note": "é contigo"}
    delegated = await site.post(f"/work-items/{item.id}/delegate", note, hx=True)
    assert delegated.status == 200 and "é contigo" in delegated.text
    (item,) = site.core.messaging.work_items(1)
    assert item.owner_agent_id == "caio"

    await site.post(f"/work-items/{item.id}/complete")
    page = (await site.get("/channels/1")).text
    assert "Concluída" in page and "Pintar" in page and "Caio" in page


async def test_channel_errors(site: Site) -> None:
    site.core.create_agent("Ana")
    bad = await site.post("/channels", {"name": "Obra Grande"}, hx=True)
    assert bad.status == 422 and "Nome de canal inválido" in bad.text
    assert 'value="Obra Grande"' in bad.text
    site.core.messaging.create_channel("obra")
    for path, form in (
        ("/channels/1/messages", {"body": " "}),
        ("/channels/1/work-items", {"title": "t", "owner": "ana"}),  # not a member
        ("/channels/1/work-items", {"title": "", "owner": ""}),
    ):
        assert (await site.post(path, form, hx=True)).status == 422, path
    site.core.messaging.add_member(1, "ana")
    item = site.core.messaging.create_work_item(1, title="t", owner="ana", created_by="user")
    again = await site.post(f"/work-items/{item.id}/delegate", {"to_agent": "ana"}, hx=True)
    assert again.status == 422 and "já é o dono" in again.text

    for path in ("/channels/9", "/channels/x"):
        assert (await site.get(path)).status in (404, 422)
    for path in (
        "/channels/9/messages",
        "/channels/9/members",
        "/channels/9/work-items",
        "/channels/9/members/ana/remove",
        "/work-items/9/delegate",
        "/work-items/9/complete",
    ):
        assert (await site.post(path, {"body": "x", "agent_id": "ana"})).status == 404, path
    assert (await site.post("/channels/1/members", {"agent_id": "nope"})).status == 404


# --- audit and doctor ----------------------------------------------------------------------------


async def test_audit_page_and_its_filters(site: Site) -> None:
    site.core.create_agent("Ana")
    site.core.create_agent("Bia")
    site.core.audit.record("tool.invoked", agent_id="ana", payload={"tool": XSS})
    site.core.audit.record("toolbox", agent_id="bia", payload={"n": 1})

    page = (await site.get("/audit")).text
    assert ESCAPED in page and XSS not in page and "toolbox" in page
    assert str(site.core.home / "audit") in page

    async def rows(query: str) -> list[str]:
        events = section((await site.get(f"/audit?{query}")).text, "eventos")
        return re.findall(r'<td class="kind">([^<]*)</td>', events)

    assert await rows("agent=ana") == ["tool.invoked", "agent.created"]  # newest first
    assert await rows("kind=tool") == ["toolbox", "tool.invoked"]
    assert await rows("kind=tool.") == ["tool.invoked"]
    assert await rows("agent=bia&kind=agent.") == ["agent.created"]
    assert await rows("kind=nope") == []
    echoed = await site.get(f"/audit?kind={quote(XSS)}")
    assert f'value="{ESCAPED}"' in echoed.text and XSS not in echoed.text


async def test_audit_page_shows_the_last_300(site: Site) -> None:
    for number in range(305):
        site.core.audit.record(f"n.{number}")
    page = (await site.get("/audit")).text
    assert page.count('<td class="kind">') == 300
    assert ">n.304<" in page and ">n.5<" in page and ">n.4<" not in page


async def test_doctor_page_runs_only_the_static_checks(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[dict[str, object]] = []

    async def fake_doctor(**options: object) -> DoctorReport:
        asked.append(options)
        return DoctorReport(
            (
                CheckResult("a", 6, "Devin CLI instalado", Status.OK, XSS),
                CheckResult("b", None, "Sandbox", Status.SKIP, "Não verificado"),
            ),
            None,
        )

    monkeypatch.setattr("santobot.web.routes_ui.run_doctor", fake_doctor)
    page = (await site.get("/doctor")).text
    assert asked == [{}]
    assert "Devin CLI instalado" in page and ESCAPED in page and XSS not in page
    assert "santobot doctor --live" in page and "cota" in page


# --- everything together -------------------------------------------------------------------------


async def test_a_day_in_the_ui(site: Site) -> None:
    """Epic #7: open the app, create an agent, exchange a message; then clean up."""
    for name in ("Ana", "Bia"):
        await site.post("/agents", {"name": name, "mode": "ask"})
    await site.post("/agents/ana/messages", {"prompt": "bom dia"})
    await site.core.supervisor.wait_idle("ana")
    page = (await site.get("/agents/ana")).text
    assert "bom dia" in page and '<p class="text">ok</p>' in page

    await site.post("/channels", {"name": "obra", "members": ["ana", "bia"]})
    await site.post("/channels/1/work-items", {"title": "Pintar", "owner": "ana"})
    assert (await site.post("/agents/ana/delete")).status == 409
    await site.post("/work-items/1/delegate", {"to_agent": "bia"})
    assert "work_item.delegated" in (await site.get("/audit?agent=bia")).text
    assert (await site.post("/agents/ana/delete")).status == 303
    assert (await site.get("/agents/ana")).status == 404
    assert "agent.deleted" in (await site.get("/audit?agent=ana")).text


async def test_the_font_and_the_icons_are_served_from_here(site: Site) -> None:
    for path, kind in (("InterVariable.woff2", "font/woff2"), ("lucide.svg", "image/svg+xml")):
        # No session: the shell needs them. HEAD, since the font is not text.
        reply = await site.raw("HEAD", f"/static/vendor/{path}", {})
        assert (reply.status, reply.headers["Content-Type"]) == (200, kind), path


async def test_the_icon_needs_no_session(site: Site) -> None:
    for path in ("/static/favicon.svg", "/favicon.ico"):
        reply = await site.raw("GET", path, {})
        assert (reply.status, reply.headers["Content-Type"]) == (200, "image/svg+xml"), path
        # The sakura of the DS on its near-black tile, and nothing of the old mark.
        assert 'fill="#1c1917"' in reply.text and "#f4c9d4" in reply.text, path
        assert "#0f6b5c" not in reply.text, path


async def test_every_kind_of_page_points_to_the_icon_and_names_its_theme(site: Site) -> None:
    link = '<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">'
    full = await site.get("/")
    loading = await site.raw("GET", "/", site.session)  # the shell, before app.js asks
    restricted = await site.raw("GET", "/", {})
    assert (full.status, loading.status, restricted.status) == (200, 200, 401)
    for page in (full, loading, restricted):
        assert link in page.text
        assert (
            '<meta name="theme-color" content="#ffffff" media="(prefers-color-scheme: light)">'
            in page.text
        )
        assert (
            '<meta name="theme-color" content="#0c0a09" media="(prefers-color-scheme: dark)">'
            in page.text
        )
        assert 'class="sakura"' in page.text  # the mark, next to the name


@pytest.mark.parametrize("read_only", ["on", ""])
async def test_an_event_routine_is_not_accepted_with_the_print_runner(
    site: Site, read_only: str
) -> None:
    site.core.create_agent("Ana")
    form = event_form("webhook", runner="print", read_only=read_only)
    reply = await site.post("/routines", form, hx=True)
    assert reply.status == 422 and "não se isola da rede" in reply.text
    assert site.core.routines.list() == []


@pytest.mark.parametrize("kind", ["webhook", "after", "channel"])
async def test_the_form_offers_no_print_runner_for_an_event(site: Site, kind: str) -> None:
    """As the server renders it; choosing in the page is the browser test's."""
    site.core.create_agent("Ana")
    offered = '<option value="print">'
    assert offered in (await site.get("/routines")).text
    reply = await site.post("/routines", event_form(kind, runner="print"), hx=True)
    assert offered not in reply.text
    assert '<option value="print" disabled>' in reply.text
    assert '<option value="queue" selected>' in reply.text
    assert "rodam na fila do agente, com o modo e as aprovações dele" in reply.text
    assert "sempre somente leitura" not in reply.text


async def test_the_empty_channel_does_not_promise_that_nothing_will_run(site: Site) -> None:
    channel = site.core.messaging.create_channel("obra").id
    page = (await site.get(f"/channels/{channel}")).text
    assert "não acorda ninguém" not in page
    assert "pode disparar rotinas" in page


# --- follow-ups ----------------------------------------------------------------------------------


def followup(site: Site, agent_id: str = "ana", name: str = "Retorno: ver o deploy") -> int:
    return site.core.routines.create(
        agent_id,
        name=name,
        prompt=name.removeprefix("Retorno: "),
        schedule_kind="once",
        schedule_expr="2999-01-01T10:00",
        origin={"followup": 1},
    ).id


async def test_a_follow_up_shows_who_made_it_and_is_cancelled(site: Site) -> None:
    site.core.create_agent("Ana")
    site.core.create_agent("Bia")
    mine = site.core.routines.create(
        "ana", name="Da pessoa", prompt="p", schedule_kind="once", schedule_expr="2999-01-01T10:00"
    ).id
    assert "criada pelo agente" not in (await site.get("/routines")).text
    own, other = followup(site), followup(site, "bia", "Retorno: da Bia")

    assert (await site.get("/routines")).text.count("criada pelo agente") == 2
    page = section((await site.get("/agents/ana")).text, "proatividade")
    assert "criada pelo agente" in page and "ver o deploy" in page
    assert "Da pessoa" not in page and "da Bia" not in page

    for foreign in (mine, other, 999):
        assert (await site.post(f"/agents/ana/followups/{foreign}/cancel")).status == 404
    reply = await site.post(f"/agents/ana/followups/{own}/cancel", hx=True)
    assert reply.status == 200 and "Nenhum retorno pendente." in reply.text
    assert [r.id for r in site.core.routines.list()] == [mine, other]


async def test_the_proactivity_switch(site: Site) -> None:
    site.core.create_agent("Ana")
    page = section((await site.get("/agents/ana")).text, "proatividade")
    assert "Proatividade" in page and "Desligar" in page

    off = await site.post("/agents/ana/proactivity", {"proactive": "off"}, hx=True)
    assert off.status == 200 and "Ligar" in off.text and "<html" not in off.text
    assert not site.core.agents.get("ana").proactive
    await site.post("/agents/ana/proactivity", {"proactive": "on"})
    assert site.core.agents.get("ana").proactive
    bad = await site.post("/agents/ana/proactivity", {"proactive": "talvez"}, hx=True)
    assert bad.status == 422
    assert (await site.post("/agents/nope/proactivity", {"proactive": "off"})).status == 404


async def test_a_follow_up_is_not_offered_as_a_source(site: Site) -> None:
    site.core.create_agent("Ana")
    own = followup(site)
    page = (await site.get("/routines")).text
    sources = page.split('name="after_routine_id"')[1].split("</select>")[0]
    assert f'value="{own}"' not in sources
    reply = await site.post("/routines", event_form("after", after_routine_id=str(own)), hx=True)
    assert reply.status == 422 and "outra rotina deste agente" in reply.text
