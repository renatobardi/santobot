"""Page dialogs in the installed Chrome/Edge; opt in with SANTOBOT_BROWSER_TESTS=1."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable

import pytest

from browser.test_batch import App, step
from browser.web import REAL, Web
from santobot.browser.driver import BrowserError, BrowserSession, PageSnapshot

pytestmark = REAL

_BUTTONS = (
    "<title>Asks</title><p id=out>nothing</p>"
    "<button id=confirm onclick=\"out.textContent=confirm('Delete all?')\">c</button>"
    "<button id=prompt onclick=\"out.textContent=prompt('Your name?')\">p</button>"
    "<button id=alert onclick=\"alert('Line one\\nLine two');out.textContent='after'\">a</button>"
    "<button id=flood onclick=\"for(let i=0;i<9;i++)alert('again '+i);out.textContent='over'\">"
    "f</button>"
)
_LEAVE = (
    "<title>Leave</title><button id=touch>t</button><a id=away href=/next>away</a>"
    "<script>onbeforeunload=event=>{event.preventDefault();return 'x'}</script>"
)


def _answer(
    session: BrowserSession, accept: bool, text: str | None = None
) -> Awaitable[PageSnapshot]:
    """To whatever dialog is open on the selected tab."""
    assert session._selected is not None
    return session.dialog(session._selected.dialogs.id, accept, text)


def _id(said: object) -> str:
    """The id of the dialog that an answer tells of."""
    found = re.search(r"dialog (d\d+)", str(said))
    assert found is not None, said
    return found[1]


def _news(page: PageSnapshot) -> str:
    return "\n".join(page.notes)


@pytest.mark.parametrize(("accept", "answer"), [(True, "true"), (False, "false")])
async def test_a_confirm_is_answered_by_the_agent(
    web: Web, real: BrowserSession, accept: bool, answer: str
) -> None:
    web.pages["/"] = _BUTTONS
    await real.goto(web.ok())
    asked = await asyncio.wait_for(real.click("#confirm"), 15)
    assert re.search(r'confirm dialog d\d+: "Delete all\?"', _news(asked))
    after = await _answer(real, accept)
    assert answer in after.text


async def test_a_prompt_takes_the_agents_text(web: Web, real: BrowserSession) -> None:
    web.pages["/"] = _BUTTONS
    await real.goto(web.ok())
    await asyncio.wait_for(real.click("#prompt"), 15)
    assert "Ada" in (await _answer(real, True, "Ada")).text


async def test_other_actions_wait_for_the_answer_and_other_tabs_work(
    web: Web, real: BrowserSession
) -> None:
    web.pages["/"] = _BUTTONS
    web.pages["/b"] = "<title>B</title><p>second tab</p>"
    await real.goto(web.ok())
    asked = await asyncio.wait_for(real.click("#alert"), 15)
    assert '"Line one Line two"' in _news(asked)
    for action in (
        real.snapshot(),
        real.click("#confirm"),
        real.goto(web.ok("/b")),
        real.screenshot(),
        real.tab_close("t1"),
    ):
        with pytest.raises(BrowserError, match="santo_browser_dialog"):
            await asyncio.wait_for(action, 15)
    assert "second tab" in (await real.tab_open(web.ok("/b"))).text
    assert "a dialog is open" in (await real.tabs()).text
    await real.tab_select("t1")
    assert "after" in (await _answer(real, True)).text


async def test_a_dialog_nobody_answers_is_dismissed(web: Web, real: BrowserSession) -> None:
    web.pages["/"] = _BUTTONS
    real.dialog_s = 0.5
    await real.goto(web.ok())
    await asyncio.wait_for(real.click("#confirm"), 15)
    await asyncio.sleep(1.5)
    page = await real.snapshot()
    assert "false" in page.text and "dismissed" in _news(page)
    with pytest.raises(BrowserError, match="no dialog is open"):
        await _answer(real, True)


async def test_a_flood_of_dialogs_is_dismissed_after_a_few(web: Web, real: BrowserSession) -> None:
    web.pages["/"] = _BUTTONS
    await real.goto(web.ok())
    asked = await asyncio.wait_for(real.click("#flood"), 15)
    notes = [_news(asked)]
    for _ in range(5):
        notes.append(_news(await asyncio.wait_for(_answer(real, True), 15)))
    assert "dialog after dialog" in "\n".join(notes)
    assert "over" in (await real.snapshot()).text


@pytest.mark.parametrize("move", ["goto", "reload", "back"])
async def test_the_agents_own_move_leaves_a_page_that_asks_to_stay(
    web: Web, real: BrowserSession, move: str
) -> None:
    web.pages["/start"] = "<title>Start</title>start"
    web.pages["/"] = _LEAVE
    web.pages["/next"] = "<title>Next</title>arrived"
    await real.goto(web.ok("/start"))
    await real.goto(web.ok())
    await real.click("#touch")  # a page may only ask after a gesture
    moves = {"goto": lambda: real.goto(web.ok("/next")), "reload": real.reload, "back": real.back}
    page = await asyncio.wait_for(moves[move](), 15)
    assert "asked whether to leave" in _news(page)
    assert {"goto": "Next", "reload": "Leave", "back": "Start"}[move] == page.title


async def test_closing_a_tab_leaves_a_page_that_asks_to_stay(
    web: Web, real: BrowserSession
) -> None:
    web.pages["/"] = _LEAVE
    await real.goto(web.ok())
    await real.click("#touch")
    closed = await asyncio.wait_for(real.tab_close("t1"), 15)
    assert "asked whether to leave" in _news(closed)
    assert "Leave" not in closed.text


async def test_a_click_that_leaves_asks_the_agent(web: Web, real: BrowserSession) -> None:
    web.pages["/"] = _LEAVE
    web.pages["/next"] = "<title>Next</title>arrived"
    await real.goto(web.ok())
    asked = await asyncio.wait_for(real.click("#away"), 15)
    assert "beforeunload" in _news(asked) or "leave page" in _news(asked)
    assert (await _answer(real, True)).title == "Next"


async def test_a_dialog_of_a_frame_outside_the_scope_is_dismissed_unread(
    web: Web, real: BrowserSession
) -> None:
    web.pages["/"] = "<title>Host</title><p>host</p><iframe src='{other}/ad'></iframe>"
    web.pages["/ad"] = "<script>setTimeout(()=>alert('SECRET-AD'),300)</script>"
    opened = await real.goto(web.ok())
    await asyncio.sleep(1)
    page = await real.snapshot()
    said = _news(opened) + _news(page)
    assert "outside the approved sites" in said
    assert "SECRET-AD" not in said + page.text


_SIGN_IN = (
    "<title>In</title><input id=pw type=password aria-label=Secret>"
    "<input id=user aria-label=User oninput=\"out.textContent=confirm('TYPED-TEXT')\">"
    "<button id=b onclick=\"out.textContent=confirm('ASKED-TEXT')\">c</button><p id=out></p>"
)


async def test_an_empty_sign_in_form_does_not_hide_a_dialog(web: Web, real: BrowserSession) -> None:
    web.pages["/"] = _SIGN_IN
    await real.goto(web.ok())
    asked = await asyncio.wait_for(real.click("#b"), 15)
    assert re.search(r'dialog d\d+: "ASKED-TEXT"', _news(asked))
    assert "true" in (await _answer(real, True)).text


# The person fills the field, and the page says what is in it, while the agent is only waiting.
_ECHOES = "setTimeout(()=>{pw.value='TYPED-TEXT';alert(pw.value)},1500)"


def _told(session: BrowserSession, page: PageSnapshot | None = None) -> str:
    assert session._selected is not None
    return (_news(page) if page else "") + session._selected.dialogs.describe()


@pytest.mark.parametrize("meanwhile", ["nothing", "waiting"])
async def test_a_password_filled_by_the_person_is_not_told_by_a_dialog(
    web: Web, real: BrowserSession, meanwhile: str
) -> None:
    web.pages["/"] = _SIGN_IN + f"<script>{_ECHOES}</script>"
    await real.goto(web.ok())
    if meanwhile == "waiting":
        asked = await real.wait(text="never there", timeout_s=8)
    else:
        await asyncio.sleep(2)
        asked = None
    said = _told(real, asked)
    assert "withheld" in said and "TYPED-TEXT" not in said


async def test_a_document_not_looked_at_yet_gives_no_text(web: Web, real: BrowserSession) -> None:
    web.pages["/"] = "<title>A</title><script>setTimeout(()=>location.href='/in',1000)</script>"
    web.pages["/in"] = f"<input type=password id=pw><script>{_ECHOES}</script>"
    await real.goto(web.ok())  # looked at here: no password field
    await asyncio.sleep(4)
    said = _told(real)
    assert "withheld" in said and "TYPED-TEXT" not in said


async def test_a_click_that_leads_to_a_page_that_alerts_gives_no_text(
    web: Web, real: BrowserSession
) -> None:
    web.pages["/"] = "<a id=go href=/in>go</a>"
    web.pages["/in"] = "<script>confirm('ON-LOAD-TEXT')</script>"
    await real.goto(web.ok())
    asked = await asyncio.wait_for(real.click("#go"), 15)
    said = _told(real, asked)
    assert "withheld" in said and "ON-LOAD-TEXT" not in said
    with pytest.raises(BrowserError, match="only be dismissed") as refused:
        await _answer(real, True)
    assert "-TEXT" not in str(refused.value)
    await _answer(real, False)


@pytest.mark.parametrize("act", ["type", "key", "reference"])
async def test_the_agents_own_action_on_a_sign_in_page_is_told_its_dialog(
    web: Web, real: BrowserSession, act: str
) -> None:
    web.pages["/"] = _SIGN_IN + "<script>b.focus()</script>"
    await real.goto(web.ok())
    if act == "type":
        asked = await asyncio.wait_for(real.type("#user", "x"), 15)
    else:
        tree = (await real.accessibility_tree()).text
        ref = re.search(r'button "c" \[(e\d+)\]', tree)
        assert ref
        if act == "reference":
            asked = await asyncio.wait_for(real.click_ref(ref[1]), 15)
        else:
            asked = await asyncio.wait_for(real.press_key("Enter"), 15)
    assert "-TEXT" in _told(real, asked)


async def test_a_filled_password_still_hides_a_dialog(web: Web, real: BrowserSession) -> None:
    web.pages["/"] = (
        "<input type=password value=hunter2>"
        "<script>setTimeout(()=>confirm('ASKED-TEXT'),1500)</script>"
    )
    await real.goto(web.ok())
    await asyncio.sleep(2)
    assert "ASKED-TEXT" not in real._selected.dialogs.describe()  # type: ignore[union-attr]


async def test_closing_the_browser_with_a_dialog_open_does_not_hang(
    web: Web, real: BrowserSession
) -> None:
    web.pages["/"] = _BUTTONS
    await real.goto(web.ok())
    await asyncio.wait_for(real.click("#confirm"), 15)
    await asyncio.wait_for(real.close(), 20)
    assert not real.alive


async def test_a_batch_cannot_accept_a_dialog_before_reading_it(web: Web, whole: App) -> None:
    web.pages["/"] = _BUTTONS
    text = await whole.run(
        step("open", url=web.ok()),
        step("click", selector="#confirm"),
        step("dialog", id="d1", accept=True),
        step("read", selector="#out"),
    )
    assert text.startswith("Stopped at step 3."), text
    assert "that dialog is gone" in text and "Delete all?" in text


async def test_a_batch_answers_a_dialog_already_read(web: Web, whole: App) -> None:
    web.pages["/"] = _BUTTONS

    async def turn() -> str:
        invoke = whole.core.tools.invoke
        await invoke(whole.agent, "santo_browser_open", {"url": web.ok()})
        said, _ = await invoke(whole.agent, "santo_browser_click", {"selector": "#confirm"})
        steps = [step("dialog", id=_id(said), accept=True), step("read", selector="#out")]
        return str((await invoke(whole.agent, "santo_browser_batch", {"steps": steps}))[0])

    text = await whole.during_turn(turn)
    assert text.startswith("All 2 steps ran."), text
    assert "  true" in text


async def test_a_batch_stops_at_a_step_on_a_page_with_a_dialog(web: Web, whole: App) -> None:
    web.pages["/"] = _BUTTONS
    text = await whole.run(
        step("open", url=web.ok()), step("click", selector="#confirm"), step("read")
    )
    assert text.startswith("Stopped at step 3."), text
    assert "a dialog is open" in text


@pytest.mark.parametrize(
    ("steps", "answer", "said"),
    [
        (0, {"id": "d1", "accept": True}, "no dialog is open"),
        (1, {"accept": False, "text": "Ada"}, "only answers a prompt"),
        (1, {"id": "d1", "accept": True}, "that dialog is gone"),
    ],
)
async def test_a_dialog_answer_that_would_be_refused_asks_nobody(
    web: Web, whole: App, steps: int, answer: dict[str, object], said: str
) -> None:
    web.pages["/"] = _BUTTONS
    whole.core.add_rule(whole.agent, "ask", "Mcp(mcp__santobot__santo_browser_dialog)")
    before = [step("open", url=web.ok()), step("click", selector="#confirm")][: steps + 1]

    async def turn() -> tuple[str, bool]:
        said: object = ""
        for one in before:
            said, _ = await whole.core.tools.invoke(whole.agent, one["tool"], one["arguments"])
        given = answer if "id" in answer else {"id": _id(said)} | answer
        result = await whole.core.tools.invoke(whole.agent, "santo_browser_dialog", dict(given))
        return str(result[0]), result[1]

    text, failed = await whole.during_turn(turn)
    assert failed and said in text, text
    assert not whole.core.approvals.pending()


async def test_a_late_answer_does_not_reach_the_next_dialog(web: Web, whole: App) -> None:
    web.pages["/"] = (
        "<button id=b onclick=\"out.textContent=confirm('first')+' '+confirm('second')\">c</button>"
        "<p id=out></p>"
    )

    async def turn() -> list[str]:
        invoke = whole.core.tools.invoke
        await invoke(whole.agent, "santo_browser_open", {"url": web.ok()})
        said = [await invoke(whole.agent, "santo_browser_click", {"selector": "#b"})]
        first = _id(said[0][0])
        for accept in (False, True):  # the second is late: it names the dialog already answered
            answer = {"id": first, "accept": accept}
            said.append(await invoke(whole.agent, "santo_browser_dialog", answer))
        answer = {"id": _id(said[-1][0]), "accept": True}
        said.append(await invoke(whole.agent, "santo_browser_dialog", answer))
        said.append(await invoke(whole.agent, "santo_browser_read", {"selector": "#out"}))
        return [str(result) for result, _ in said]

    click, first, late, second, out = await whole.during_turn(turn)
    assert '"first"' in click and '"second"' in first and _id(click) != _id(first), (click, first)
    assert "that dialog is gone" in late and '"second"' in late, late
    assert "false true" in out, (second, out)
