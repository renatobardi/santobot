"""What is held of a page's dialog, and what is answered at once; no browser."""

from __future__ import annotations

import asyncio
import itertools
from typing import Any

import pytest

from santobot.browser.dialogs import DialogError, Dialogs, quoted
from santobot.browser.refs import References, RefError

OK = "https://ok.example/"


class Cdp:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, method: str, params: dict[str, Any]) -> None:
        assert method == "Page.handleJavaScriptDialog"
        self.sent.append(params)


class Tab:
    def __init__(self, answer_s: float = 30, password: bool = False) -> None:
        self.cdp = Cdp()
        self.told: list[tuple[str, str]] = []
        self.dialogs = Dialogs(
            "t1",
            self.cdp,
            RuntimeError,
            numbers=itertools.count(1),
            answer_s=answer_s,
            in_scope=lambda url: url == OK,
            may_hold_password=lambda: password,
            tell=lambda told, bare: self.told.append((told, bare)),
        )

    async def open(self, kind: str = "confirm", message: str = "Sure?", url: str = OK) -> None:
        await self.dialogs.opened({"type": kind, "message": message, "url": url})


def test_what_a_page_writes_is_one_bounded_and_visible_line() -> None:
    said = quoted("a\nb\u2028c\u202ed" + "x" * 1000)
    assert said.startswith('"a b c\\\\u202ed') and len(said) < 320 and "\n" not in said


async def test_a_held_dialog_is_answered_once() -> None:
    tab = Tab()
    await tab.open()
    assert tab.dialogs.open and tab.dialogs.held.is_set() and not tab.cdp.sent
    await tab.dialogs.take(tab.dialogs.id, True, None)()
    assert tab.cdp.sent == [{"accept": True}]
    assert not tab.dialogs.open and not tab.dialogs.held.is_set()


async def test_the_sealed_note_holds_nothing_of_the_dialog() -> None:
    tab = Tab()
    await tab.open(message="hunter2")
    ((told, bare),) = tab.told
    assert "hunter2" in told and "hunter2" not in bare


@pytest.mark.parametrize(("accept", "kind"), [(False, "prompt"), (True, "confirm")])
async def test_text_only_answers_an_accepted_prompt(accept: bool, kind: str) -> None:
    tab = Tab()
    await tab.open(kind)
    with pytest.raises(DialogError, match="only answers a prompt"):
        tab.dialogs.take(tab.dialogs.id, accept, "words")
    assert tab.dialogs.open


async def test_nobody_answering_dismisses_it() -> None:
    tab = Tab(answer_s=0.01)
    await tab.open()
    await asyncio.sleep(0.05)
    assert tab.cdp.sent == [{"accept": False}] and not tab.dialogs.open


@pytest.mark.parametrize("url", ["https://evil.example/", "about:srcdoc"])
async def test_a_dialog_from_outside_the_scope_is_dismissed_unread(url: str) -> None:
    tab = Tab()
    await tab.open(message="SECRET", url=url)
    assert tab.cdp.sent == [{"accept": False}] and not tab.dialogs.open
    assert "SECRET" not in str(tab.told)


async def test_only_a_few_in_a_row_are_held() -> None:
    tab = Tab()
    for _ in range(5):
        await tab.open()
        await tab.dialogs.take(tab.dialogs.id, False, None)()
    await tab.open()
    assert not tab.dialogs.open and "dialog after dialog" in tab.told[-1][0]


async def test_leaving_is_accepted_only_while_a_tool_is_leaving() -> None:
    tab = Tab()
    await tab.open("beforeunload", "")
    assert tab.dialogs.open and not tab.cdp.sent
    tab.dialogs.closed()
    tab.dialogs.departing = True
    await tab.open("beforeunload", "")
    assert tab.cdp.sent == [{"accept": True}] and not tab.dialogs.open


@pytest.mark.parametrize("kind", ["confirm", "prompt"])
async def test_a_page_with_a_password_field_gives_no_text_and_takes_no_yes(kind: str) -> None:
    tab = Tab(password=True)
    await tab.open(kind, "hunter2")
    assert "hunter2" not in str(tab.told) + tab.dialogs.describe()
    with pytest.raises(DialogError, match="only be dismissed"):
        tab.dialogs.take(tab.dialogs.id, True, None)
    await tab.dialogs.take(tab.dialogs.id, False, None)()
    assert tab.cdp.sent == [{"accept": False}]


def test_a_secret_is_redacted_before_the_text_is_cut() -> None:
    secret = "ghp_" + "a1B2" * 10
    assert "ghp_" not in quoted("x" * 280 + " " + secret)


async def test_a_page_too_large_to_look_through_may_hold_a_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refs = References(lambda url: True)

    async def too_large(*args: object) -> bool:
        raise RefError("too large")

    monkeypatch.setattr(refs, "_look_through", too_large)
    with pytest.raises(RefError):
        await refs.survey(None, None, None)
    assert refs.may_hold_password(acting=False)


async def test_an_answer_names_the_dialog_it_answers() -> None:
    tab = Tab()
    await tab.open()
    old = tab.dialogs.id
    tab.dialogs.closed()
    await tab.open()
    assert tab.dialogs.id != old
    with pytest.raises(DialogError, match=f"that dialog is gone.*{tab.dialogs.id}"):
        tab.dialogs.take(old, True, None)
    assert tab.dialogs.open
