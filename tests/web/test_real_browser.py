"""The UI in the installed Chrome/Edge, headless; opt in with SANTOBOT_BROWSER_TESTS=1."""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

import screens
from fakes.fake_provider import FakeProvider
from santobot.browser.channels import detect_channel
from santobot.computer.capture import capture_png
from santobot.screen import save_crop
from santobot.timeutil import local_tz
from web import CSRF, LAUNCH, SESSION, Site, eventually

pytestmark = [
    pytest.mark.browser,
    pytest.mark.skipif(
        os.environ.get("SANTOBOT_BROWSER_TESTS") != "1",
        reason="set SANTOBOT_BROWSER_TESTS=1 to drive the installed browser",
    ),
]

LINK_NOTICE = "Abra o link impresso pelo santobot serve"


@pytest.fixture
async def context() -> AsyncIterator[Any]:
    from playwright.async_api import async_playwright

    channel = detect_channel()
    if channel is None:
        pytest.skip("no Chrome or Edge installed")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel=channel, headless=True)
        context = await browser.new_context()
        context.set_default_timeout(5000)
        yield context
        await browser.close()


@dataclass
class Intruder:
    """What an agent can run: a server on another port of this machine."""

    port: int = 0
    seen: list[str] = field(default_factory=list)  # every request, headers included


@pytest.fixture
def intruder() -> Iterator[Intruder]:
    state = Intruder()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            state.seen.append(f"{self.path}\n{self.headers}")
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"hi")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield state
    server.shutdown()
    server.server_close()


async def launch(site: Site, context: Any) -> tuple[Any, list[str]]:
    """The page the launch link leads to, and the errors of its console from then on."""
    page = await context.new_page()
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(f"{site.origin}/?token={LAUNCH}")
    await page.wait_for_selector("h1:text('Agentes')")
    return page, errors


async def test_the_launch_link_leads_to_a_working_ui(site: Site, context: Any) -> None:
    async def work(provider: FakeProvider, prompt: str) -> None:
        await provider.permission("Exec(touch)", "touch x")
        await provider.say("Feito.")

    site.devin.script = work
    page, errors = await launch(site, context)
    assert page.url == f"{site.origin}/"
    assert await page.title() == "Agentes · SantoBot"
    assert CSRF not in await page.content()

    await page.fill("input[name=name]", "Ana")
    await page.click("button:text('Criar agente')")
    await page.click("a.row-main")
    await page.fill("#mensagem", "oi")
    await page.press("#mensagem", "Enter")
    # Both arrive through the event streams, without a reload.
    await page.wait_for_selector("#historico >> text=Aguardando sua aprovação")
    await page.wait_for_selector("#pendentes:text('1')")

    approvals = await context.new_page()  # another tab, straight to its address
    await approvals.goto(f"{site.origin}/approvals")
    await approvals.check("input[name=ids]")
    await approvals.click("button:text('Aprovar selecionadas')")
    await approvals.wait_for_selector("#decididas >> text=Aprovada")
    await page.wait_for_selector("#historico >> text=Feito.")
    assert [task.status for task in site.core.queue.list("ana")] == ["done"]

    await page.reload()
    await page.wait_for_selector("#historico >> text=Feito.")
    await page.goto(f"{site.origin}/audit")
    await page.fill("input[name=kind]", "approval.")
    await page.click("button:text('Filtrar')")
    await page.wait_for_url("**/audit?*kind=approval.")
    await page.wait_for_selector("td.kind:text('approval.approved')")
    assert errors == []

    # An agent that controls the screen has just clicked somewhere.
    setattr(site.core.computer, "_last_input", asyncio.get_running_loop().time())  # noqa: B010
    await page.goto(f"{site.origin}/agents/ana")
    await page.click("button:text('Pausar')")  # stopping it always works
    await page.click("button:text('Retomar')")
    await page.wait_for_selector("#aviso >> text=entrada sintética recente")
    assert site.core.agents.get("ana").queue_paused


async def test_another_port_gets_the_cookie_and_nothing_else(
    site: Site, context: Any, intruder: Intruder
) -> None:
    site.core.create_agent("Ana")
    page, _ = await launch(site, context)
    await page.goto(f"http://127.0.0.1:{intruder.port}/")
    assert SESSION in intruder.seen[0]  # the premise: cookies ignore ports
    # An address that a careless script would take for another server's.
    await page.goto(f"{site.origin}//127.0.0.1:{intruder.port}/stolen")
    await page.wait_for_selector("text=Página não encontrada.")
    assert CSRF not in "".join(intruder.seen)


async def test_a_foreign_link_does_not_replace_the_token(site: Site, context: Any) -> None:
    page, _ = await launch(site, context)
    await page.goto("about:blank")
    await page.goto(f"{site.origin}/approvals#csrf=forged")
    await page.wait_for_selector("h1:text('Aprovações')")
    assert page.url == f"{site.origin}/approvals"
    await page.reload()
    await page.wait_for_selector("h1:text('Aprovações')")


async def test_without_the_token_the_page_asks_for_the_link(site: Site, context: Any) -> None:
    page, _ = await launch(site, context)
    for stored in ("localStorage.clear()", "localStorage.setItem('santobot.csrf', 'old')"):
        await page.evaluate(stored)
        await page.reload()
        await page.wait_for_selector(f"#aviso >> text={LINK_NOTICE}")
        await eventually(lambda: not site.core.bus._subscribers)


async def test_a_send_shows_progress_and_is_not_repeated(site: Site, context: Any) -> None:
    page, errors = await launch(site, context)
    posts: list[str] = []
    answer = asyncio.Event()

    async def hold(route: Any) -> None:
        posts.append(route.request.method)
        await answer.wait()
        await route.continue_()

    await page.route("**/agents", hold)
    await page.fill("input[name=name]", "Ana")
    await page.click("button:text('Criar agente')")
    await page.wait_for_selector("button[data-busy]:text('Criar agente')")
    await page.click("button:text('Criar agente')", force=True)  # an impatient second click
    await page.press("input[name=name]", "Enter")  # and the keyboard
    answer.set()
    await page.wait_for_selector("a.row-main:has-text('Ana')")
    assert posts == ["POST"]
    assert await page.locator("button[data-busy]").count() == 0
    assert errors == []


async def test_a_refused_send_gives_the_button_back(site: Site, context: Any) -> None:
    site.core.create_agent("Ana")
    page, _ = await launch(site, context)
    await page.fill("input[name=name]", "Ana")  # the name is taken
    await page.click("button:text('Criar agente')")
    await page.wait_for_selector("text=Já existe um agente com este nome.")
    assert await page.locator("button[data-busy]").count() == 0
    await page.fill("input[name=name]", "Bia")
    await page.click("button:text('Criar agente')")
    await page.wait_for_selector("a.row-main:has-text('Bia')")


async def test_the_routine_form_follows_its_trigger(site: Site, context: Any) -> None:
    """Which fields show is pure CSS, and the token must survive the list refreshing."""

    async def never(provider: FakeProvider, prompt: str) -> None:
        await asyncio.Event().wait()

    site.core.create_agent("Ana")
    site.devin.script = never  # the fired task stays pending
    page, errors = await launch(site, context)
    await page.click("nav >> text=Rotinas")
    await page.wait_for_selector("h1:text('Rotinas')")

    fields = {
        "interval": "input[name=schedule_expr]",
        "after": "select[name=after_routine_id]",
        "channel": "input[name=contains]",
    }
    for kind in ("webhook", "after", "channel", "interval"):
        await page.select_option("select[name=schedule_kind]", kind)
        for owner, selector in fields.items():
            assert await page.is_visible(selector) is (owner == kind), (kind, owner)

    # An event only runs in the agent's queue: the other runner is not on offer, and the
    # choice made before moves, taking its fields along.
    runner, box = "select[name=runner]", "input[name=read_only]"
    printing = "select[name=runner] option[value=print]"
    sentence = "text=rodam na fila do agente"
    for kind in ("webhook", "after", "channel"):
        await page.select_option("select[name=schedule_kind]", "interval")
        assert await page.is_enabled(printing)
        assert not await page.is_visible(sentence)
        await page.select_option(runner, "print")
        assert await page.is_visible(box)
        await page.select_option("select[name=schedule_kind]", kind)
        assert await page.input_value(runner) == "queue", kind
        assert await page.is_disabled(printing), kind
        assert not await page.is_visible(box), kind
        assert not await page.is_visible("input[name=timeout_s]"), kind
        assert await page.is_visible(sentence), kind
    await page.select_option("select[name=schedule_kind]", "interval")
    assert await page.is_enabled(printing)

    await page.fill("input[name=name]", "gancho")
    await page.fill("textarea[name=prompt]", "olhe")
    await page.select_option("select[name=schedule_kind]", "webhook")
    await page.click("button:text('Criar rotina')")
    token = await page.inner_text("#hook-token")
    (routine,) = site.core.routines.list()
    path = f"/hooks/{routine.id}"
    fired = await site.raw("POST", path, {"X-SantoBot-Hook-Token": token}, b"oi")
    assert fired.status == 202
    # The firing refreshes the list through the event stream; the notice stays.
    await page.wait_for_selector("#lista-routines >> text=Prompt e últimas execuções")
    await page.click("#lista-routines summary")
    await page.wait_for_selector("#lista-routines td >> text=Na fila")
    assert await page.inner_text("#hook-token") == token
    assert errors == []


async def test_the_proactivity_card(site: Site, context: Any) -> None:
    async def schedule(provider: FakeProvider, prompt: str) -> None:
        when = datetime.now(local_tz({})) + timedelta(hours=1)
        arguments = {"when": when.strftime("%Y-%m-%dT%H:%M"), "request": "ver o deploy"}
        await site.core.tools.call("ana", "santo_followup_create", arguments)

    site.core.create_agent("Ana", permission_mode="full")
    site.devin.script = schedule
    page, errors = await launch(site, context)
    await page.goto(f"{site.origin}/agents/ana")
    await page.wait_for_selector("#proatividade >> text=Nenhum retorno pendente.")

    # The agent schedules while the page is open: the card catches up by itself.
    await page.fill("#mensagem", "agende")
    await page.press("#mensagem", "Enter")
    await page.wait_for_selector("#proatividade li >> text=ver o deploy")
    assert await page.is_visible("#proatividade >> text=criada pelo agente")

    await page.click("#proatividade button:text('Cancelar')")
    await page.wait_for_selector("#proatividade >> text=Nenhum retorno pendente.")
    assert site.core.routines.list() == []

    await page.click("#proatividade button:text('Desligar')")
    await page.wait_for_selector("#proatividade .tag:text('Desligada')")
    assert not site.core.agents.get("ana").proactive
    await page.click("#proatividade button:text('Ligar')")
    await page.wait_for_selector("#proatividade .tag:text('Ligada')")
    assert site.core.agents.get("ana").proactive
    assert errors == []


async def test_an_unbroken_routine_name_stays_in_its_column(site: Site, context: Any) -> None:
    site.core.create_agent("Ana")
    site.core.routines.create(
        "ana", name="x" * 60, prompt="p", schedule_kind="interval", schedule_expr="1h"
    )
    page, _ = await launch(site, context)
    await page.set_viewport_size({"width": 390, "height": 800})
    await page.goto(f"{site.origin}/routines")
    name = page.locator("#lista-routines .row-main")
    assert await name.evaluate("e => e.scrollWidth <= e.clientWidth")


async def test_marking_an_area_of_the_screen_and_asking_about_it(
    site: Site, context: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.core.create_agent("Ana")
    monkeypatch.setattr(site.core.screen, "grab", screens.grab)  # never the real screen
    page, errors = await launch(site, context)
    await page.goto(f"{site.origin}/agents/ana")
    await page.click("button:text('Perguntar sobre a tela')")
    await page.wait_for_selector("#captura[width='1280']")

    canvas = page.locator("#captura")
    await canvas.scroll_into_view_if_needed()
    box = await canvas.bounding_box()
    scale = box["width"] / 1280

    async def drag(start: tuple[int, int], end: tuple[int, int]) -> None:
        await page.mouse.move(box["x"] + start[0] * scale, box["y"] + start[1] * scale)
        await page.mouse.down()
        await page.mouse.move(box["x"] + end[0] * scale, box["y"] + end[1] * scale, steps=5)
        await page.mouse.up()

    await drag((400, 250), (100, 50))  # backwards is as good
    await page.wait_for_selector("#recorte canvas[width]")
    marked = [
        int(await page.input_value(f"#marcar input[name={name}]"))
        for name in ("x", "y", "width", "height")
    ]
    assert all(abs(got - want) <= 3 for got, want in zip(marked, (100, 50, 300, 200), strict=True))
    preview = page.locator("#recorte canvas")
    size = [int(await preview.get_attribute(name)) for name in ("width", "height")]
    assert size == [marked[2] * 2, marked[3] * 2]

    # The keyboard: arrows on the numbers, and the old preview goes with the old selection.
    await page.press("#marcar input[name=width]", "ArrowUp")
    assert await page.locator("#recorte canvas").count() == 0
    await page.press("#marcar input[name=width]", "ArrowDown")
    await page.click("button:text('Ver o recorte')")
    await page.fill("#recorte textarea", "o que é isto?")
    await page.click("button:text('Enviar recorte')")

    await page.wait_for_selector("#historico canvas.thumb[width]")
    assert await page.locator("#captura").count() == 0
    await page.wait_for_selector("#historico >> text=o que é isto?")
    (crop,) = site.devin.last.images
    assert list(screens.decode(crop)[:2]) == size
    assert errors == []

    # Leaving with a capture open drops it.
    await page.click("button:text('Perguntar sobre a tela')")
    await page.wait_for_selector("#captura[width='1280']")
    assert site.core.screen.pending
    await page.goto(f"{site.origin}/approvals")
    await eventually(lambda: not site.core.screen.pending)


async def hide(page: Any, hidden: bool) -> None:
    """Headless tabs are never hidden: pretend, and tell the page."""
    await page.evaluate(
        """hidden => {
            Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
            document.dispatchEvent(new Event("visibilitychange"));
        }""",
        hidden,
    )


async def test_the_screen_is_captured_after_a_countdown(
    site: Site, context: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    grabs: list[None] = []

    def grab() -> tuple[bytes, int, int]:
        grabs.append(None)
        return screens.grab()

    site.core.create_agent("Ana")
    monkeypatch.setattr(site.core.screen, "grab", grab)
    page, errors = await launch(site, context)
    await page.clock.install()
    await page.goto(f"{site.origin}/agents/ana")
    start = page.locator("button:text('Capturar em 5 segundos')")
    line = page.locator("#contagem")

    await start.click()
    await page.wait_for_selector("#contagem >> text=Captura em 5 s")
    assert (await page.title()).startswith("(5 s) Ana")
    # A throttled tab runs one late tick, not all of them: the clock is what counts.
    await page.clock.fast_forward(3000)
    await page.wait_for_selector("#contagem >> text=Captura em 2 s")
    assert (await page.title()).startswith("(2 s) Ana")
    assert grabs == []
    await page.click("button:text('Cancelar a contagem')")
    assert not await line.is_visible()
    await page.clock.fast_forward(10_000)
    assert grabs == [] and (await page.title()).startswith("Ana")

    await start.click()
    await page.wait_for_selector("#contagem >> text=Captura em 5 s")
    await hide(page, True)
    await page.clock.fast_forward(5000)
    await page.wait_for_selector("#captura[width='1280']")
    await page.wait_for_function("document.title.startsWith('(captura pronta) Ana')")
    await page.clock.run_for(3000)
    assert len(grabs) == 1 and not await line.is_visible()
    await hide(page, False)
    assert (await page.title()).startswith("Ana")

    # Capturing at once calls off a countdown: one capture for each click.
    await start.click()
    await page.wait_for_selector("#contagem >> text=Captura em 5 s")
    await page.click("button:text('Perguntar sobre a tela')")
    await eventually(lambda: len(grabs) == 2)
    await page.wait_for_selector("#captura[width='1280']")
    await page.clock.run_for(8000)
    assert len(grabs) == 2
    assert errors == []

    # Synthetic input during the countdown: nothing is captured at its end.
    await start.click()
    await page.wait_for_selector("#contagem >> text=Captura em 5 s")
    setattr(site.core.computer, "_last_input", asyncio.get_running_loop().time() + 60)  # noqa: B010
    await page.clock.fast_forward(5000)
    await page.wait_for_selector("#aviso >> text=entrada sintética recente")
    assert len(grabs) == 2

    # Closing the page leaves nothing behind that could capture.
    setattr(site.core.computer, "_last_input", None)  # noqa: B010
    await start.click()
    await page.wait_for_selector("#contagem >> text=Captura em 5 s")
    await page.close()
    await asyncio.sleep(5.5)
    assert len(grabs) == 2


async def test_the_capture_leaves_the_page_when_the_server_drops_it(
    site: Site, context: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.core.create_agent("Ana")
    monkeypatch.setattr(site.core.screen, "grab", screens.grab)
    page, errors = await launch(site, context)
    await page.clock.install()
    await page.goto(f"{site.origin}/agents/ana")
    await page.evaluate(
        """() => {
            const make = window.createImageBitmap;
            window.made = [];
            window.createImageBitmap = async (blob) => {
                const picture = await make(blob);
                window.made.push(picture);
                return picture;
            };
        }"""
    )
    await page.click("button:text('Perguntar sobre a tela')")
    await page.wait_for_selector("#captura[width='1280']")
    await page.fill("#marcar input[name=x]", "100")
    await page.fill("#marcar input[name=y]", "50")
    await page.fill("#marcar input[name=width]", "300")
    await page.fill("#marcar input[name=height]", "200")
    await page.click("button:text('Ver o recorte')")
    await page.wait_for_selector("#recorte canvas[width]")

    await page.clock.fast_forward(110_000)
    await page.clock.run_for(1000)
    assert await page.locator("#captura").count() == 1
    await page.clock.fast_forward(10_000)  # by the clock, however few ticks there were
    await page.wait_for_selector("#tela >> text=A captura expirou. Capture a tela de novo.")
    assert await page.locator("#tela canvas, #marcar, #recorte").count() == 0
    assert await page.evaluate("made.map((picture) => picture.width)") == [0, 0]
    assert errors == []


async def test_the_command_line_view_shows_the_button_and_leaves_the_keys_alone(
    site: Site, context: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    grabs: list[None] = []

    def grab() -> tuple[bytes, int, int]:
        grabs.append(None)
        return screens.grab()

    site.core.create_agent("Ana")
    monkeypatch.setattr(site.core.screen, "grab", grab)
    page, errors = await launch(site, context)
    await page.set_viewport_size({"width": 390, "height": 500})
    await page.goto(f"{site.origin}/agents/ana?view=screen")
    button = page.locator("button:text('Perguntar sobre a tela')")
    await button.wait_for()
    box = await button.bounding_box()
    assert box["y"] >= 0 and box["y"] + box["height"] <= 500  # brought into view
    assert await button.evaluate("e => getComputedStyle(e).boxShadow") != "none"
    # Whatever the person was typing when the page came up must not press it.
    await page.keyboard.press("Space")
    await page.keyboard.press("Enter")
    await asyncio.sleep(0.3)
    assert grabs == []
    assert await page.evaluate("document.activeElement === document.body")
    assert errors == []


async def test_a_reconnection_does_not_redraw_a_conversation_with_pictures(
    site: Site, context: Any
) -> None:
    site.core.create_agent("Ana")
    folder = site.core.agents.agent_dir("ana")
    png = capture_png(grab=lambda: (bytes(16 * 16 * 4), 16, 16))
    kept, gone = save_crop(folder, png), save_crop(folder, png)
    for crop_id in (kept, gone):
        site.core.send("ana", "o que é isto?", image=crop_id)
    await site.core.supervisor.wait_idle("ana")
    (folder / "crops" / f"{gone}.png").unlink()  # one picture is no longer there
    page, _ = await launch(site, context)
    fetched: list[str] = []
    page.on("request", lambda r: fetched.append(r.url) if "/crops/" in r.url else None)
    await page.goto(f"{site.origin}/agents/ana")
    await page.wait_for_selector("#historico canvas.thumb[width]")
    await page.wait_for_selector("#historico >> text=Esta imagem não está mais disponível.")
    assert len(fetched) == 2
    await page.evaluate("window.kept = document.querySelector('#historico canvas[width]')")

    for hidden in (True, False, True, False):  # each return reconnects and compares
        if hidden:
            await hide(page, True)
        else:
            async with page.expect_response(lambda r: r.url == f"{site.origin}/agents/ana"):
                await hide(page, False)
            await asyncio.sleep(0.3)
    assert await page.evaluate("window.kept.isConnected")
    assert len(fetched) == 2


# --- notices ---------------------------------------------------------------------------------

# Headless Chrome has no real notifications, and every page of it has the focus. This stands in
# for both: `shown` is what this tab showed; the storage keeps one notice per tag, as a system
# does; `santobot.away` in the tab's session says the person is not looking at it.
STUB = """
window.shown = [];
window.asked = 0;
document.hasFocus = () => !sessionStorage.getItem("santobot.away");
window.Notification = class {
  static get permission() { return localStorage.getItem("test.permission") ?? "default"; }
  static async requestPermission() {
    window.asked += 1;
    localStorage.setItem("test.permission", localStorage.getItem("test.answer") ?? "granted");
    return this.permission;
  }
  constructor(title, options = {}) {
    Object.assign(this, { title }, options);
    window.shown.push(this);
    const kept = JSON.parse(localStorage.getItem("test.kept") ?? "{}");
    kept[options.tag ?? Math.random()] = title;
    localStorage.setItem("test.kept", JSON.stringify(kept));
  }
  close() {}
};
"""
SETTLE_MS = 900  # longer than a page waits before showing a notice
SECRETS = ("título secreto", "comando secreto", "/caminho/secreto", "regra", "motivo secreto")


async def open_at(site: Site, context: Any, path: str, *, away: bool = False) -> Any:
    page = await context.new_page()
    await page.goto(f"{site.origin}{path}")
    await page.wait_for_selector("h1")
    if away:
        await page.evaluate("sessionStorage.setItem('santobot.away', '1')")
    await eventually(lambda: bool(site.core.bus._subscribers))
    return page


@pytest.fixture
async def watched(site: Site, context: Any) -> Any:
    """A launched panel, with notifications stubbed and allowed, and an agent."""
    await context.add_init_script(STUB)
    site.core.create_agent("Ana")
    page, errors = await launch(site, context)
    await page.evaluate("localStorage.setItem('test.permission', 'granted')")
    await page.close()
    yield site
    assert errors == []


def ask(site: Site) -> asyncio.Task[bool]:
    return asyncio.create_task(
        site.core.approvals.request(
            "ana",
            origin="tool",
            rule="Exec(regra)",
            title="título secreto",
            detail={"command": "comando secreto", "path": "/caminho/secreto"},
            reason="motivo secreto",
        )
    )


async def until(page: Any, expression: str) -> None:
    """Like `wait_for_function`, which our own CSP refuses: it evaluates a string in the page."""
    async with asyncio.timeout(5):
        while not await page.evaluate(expression):  # noqa: ASYNC110 - the state is in the page
            await asyncio.sleep(0.02)


async def titles(page: Any) -> list[str]:
    return await page.evaluate("window.shown.map((notice) => notice.title)")


async def test_the_tab_title_counts_what_waits_for_the_person(watched: Site, context: Any) -> None:
    page = await open_at(watched, context, "/routines")
    assert await page.title() == "Rotinas · SantoBot"
    assert await page.inner_text("#anuncio") == ""
    asking = ask(watched)
    await until(page, "document.title === '(1) Rotinas · SantoBot'")
    assert await page.inner_text("#anuncio") == "Aprovações pendentes: 1"
    watched.core.approvals.decide([watched.core.approvals.pending()[0].id], approve=False)
    await until(page, "document.title === 'Rotinas · SantoBot'")
    assert await page.inner_text("#anuncio") == "Nenhuma aprovação pendente"
    await asking


async def test_permission_is_only_asked_by_the_button(watched: Site, context: Any) -> None:
    page = await open_at(watched, context, "/approvals")
    await page.evaluate("localStorage.removeItem('test.permission')")
    await page.reload()
    await page.wait_for_selector("#estado-avisos >> text=ainda não ativados")
    assert await page.evaluate("window.asked") == 0
    await page.click("button:text('Ativar avisos')")
    await page.wait_for_selector("#estado-avisos >> text=Avisos ativados neste navegador.")
    assert await page.evaluate("window.asked") == 1
    assert not await page.is_visible("#ativar-avisos")


async def test_a_refused_permission_is_explained(watched: Site, context: Any) -> None:
    page = await open_at(watched, context, "/approvals")
    await page.evaluate("localStorage.setItem('test.permission', 'denied')")
    await page.reload()
    await page.wait_for_selector("#estado-avisos >> text=bloqueados")
    await page.click("button:text('Ativar avisos')")
    await page.wait_for_selector("#estado-avisos >> text=libere as notificações")
    assert await page.evaluate("window.asked") == 0  # the browser would not ask again
    asking = ask(watched)
    await until(page, "document.title.startsWith('(1) ')")
    await page.wait_for_timeout(SETTLE_MS)
    assert await titles(page) == []
    asking.cancel()


async def test_an_approval_gives_one_notice_with_nothing_of_the_request(
    watched: Site, context: Any
) -> None:
    page = await open_at(watched, context, "/routines")
    asking = ask(watched)
    await until(page, "window.shown.length > 0")
    await page.wait_for_timeout(SETTLE_MS)
    assert await titles(page) == ["Ana pede aprovação"]
    said = await page.evaluate("JSON.stringify(window.shown)")
    assert not [secret for secret in SECRETS if secret in said]
    await page.evaluate("window.shown[0].onclick()")
    await page.wait_for_url("**/approvals")
    asking.cancel()


async def test_a_kind_turned_off_gives_no_notice(watched: Site, context: Any) -> None:
    page = await open_at(watched, context, "/approvals", away=True)
    await page.uncheck("input[value=approvals]")
    await page.click("button:text('Salvar preferências')")
    await page.wait_for_selector("text=Preferências salvas.")
    asking = ask(watched)
    await until(page, "document.title.startsWith('(1) ')")
    watched.core.audit.record("routine.failed", agent_id="ana")  # still on
    await until(page, "window.shown.length > 0")
    await page.wait_for_timeout(SETTLE_MS)
    assert await titles(page) == ["Rotina de Ana falhou"]
    asking.cancel()


async def test_no_notice_for_what_the_person_is_looking_at(watched: Site, context: Any) -> None:
    looking = await open_at(watched, context, "/approvals")
    elsewhere = await open_at(watched, context, "/routines", away=True)
    asking = ask(watched)
    for page in (looking, elsewhere):
        await until(page, "document.title.startsWith('(1) ')")
    await elsewhere.wait_for_timeout(SETTLE_MS)
    assert await titles(looking) == await titles(elsewhere) == []
    asking.cancel()


async def test_several_tabs_show_one_notice(watched: Site, context: Any) -> None:
    pages = [await open_at(watched, context, path, away=True) for path in ("/", "/approvals")]
    asking = ask(watched)
    for page in pages:
        await until(page, "window.shown.length === 1")
    tags = [await page.evaluate("window.shown[0].tag") for page in pages]
    assert tags[0] and tags[0] == tags[1]
    assert await pages[0].evaluate("Object.keys(JSON.parse(localStorage['test.kept']))") == [
        tags[0]
    ]
    asking.cancel()


async def test_the_person_takes_and_hands_back_the_browser_from_the_panel(
    site: Site, context: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(site.core.browser, "_headless", True)  # never a window in the tests
    monkeypatch.setattr(site.core.browser, "_turn", lambda agent_id: 1)
    site.core.create_agent("Ana")
    page, errors = await launch(site, context)
    await page.click("a.row-main")
    await page.wait_for_selector("#navegador >> text=Com o agente")
    asking = asyncio.create_task(site.core.browser.request_takeover("ana", "Entre na conta"))
    # Told live, on the page and in the badge.
    await page.wait_for_selector("#navegador >> text=Entre na conta")
    await page.wait_for_selector("#pendentes:text('1')")
    await page.click("button:text('Assumir o navegador')")
    await page.wait_for_selector("#navegador >> text=Com você")
    assert not asking.done()
    await page.click("button:text('Devolver ao agente')")
    await page.wait_for_selector("#navegador >> text=Com o agente")
    assert "handed the browser back" in await asking
    assert errors == []
