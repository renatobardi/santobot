"""Uploads in the installed Chrome/Edge, with the real gate; SANTOBOT_BROWSER_TESTS=1."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from browser.test_batch import App, step
from browser.web import REAL, Web
from santobot.browser.channels import detect_channel
from santobot.browser.driver import BrowserSession, url_host
from santobot.tools import ToolResult

pytestmark = REAL

_REPORT = (
    "<title>Form</title><input type=file id=f aria-label=Doc><p id=out>nothing</p>"
    "<script>const told=async()=>{const found=[];for(const file of f.files)"
    "found.push(file.name+':'+await file.text());out.textContent=found.join('|')};"
    "f.onchange=told</script>"
)


@pytest.fixture
def work(web: Web, whole: App) -> Path:
    web.pages["/"] = _REPORT
    workspace = whole.core.agents.get(whole.agent).workspace
    (workspace / "report.txt").write_bytes(b"quarterly")
    return workspace


def _upload(*paths: object, selector: str = "#f") -> dict[str, Any]:
    target = {"selector": selector} if selector else {}
    return step("upload", paths=[str(path) for path in paths], **target)


async def _run(
    whole: App, web: Web, *steps: Any, during: Any = None, approve: bool = True
) -> tuple[str, list[Any]]:
    """A batch from the page, answering every approval: the text and what was asked."""
    task = await whole.start(step("open", url=web.ok()), *steps)
    asked: list[Any] = []
    async with asyncio.timeout(60):
        while not task.done():
            for row in whole.core.approvals.pending():
                asked.append(row)
                if during is not None and "Enviar" in row.title:
                    await during()
                whole.answer(row, approve)
            await asyncio.sleep(0.02)
    result, is_error = await task
    await whole.core.supervisor.wait_idle(whole.agent)
    text = result.text if isinstance(result, ToolResult) else result
    assert not is_error, text
    return text, asked


def _sends(asked: list[Any]) -> list[Any]:
    return [row for row in asked if "Enviar" in row.title]


def _events(whole: App, kind: str) -> list[Any]:
    return [e for e in whole.core.audit.list(agent_id=whole.agent, limit=500) if e.kind == kind]


_OUT = step("read", selector="#out")


async def test_a_file_of_the_workspace_is_sent_after_asking(
    web: Web, whole: App, work: Path
) -> None:
    standing: list[str | None] = []

    async def look() -> None:
        standing.extend(
            whole.core.approvals.standing_rule(row.id) for row in whole.core.approvals.pending()
        )

    text, asked = await _run(whole, web, _upload("report.txt"), _OUT, during=look)
    assert "report.txt:quarterly" in text, text
    (row,) = _sends(asked)  # although the site itself is already allowed
    real = str((work / "report.txt").resolve())
    assert row.detail["files"] == [{"path": real, "bytes": 9, "host": f"127.0.0.1:{web.port}"}]
    assert row.title.endswith(f"para 127.0.0.1:{web.port}"), row.title
    assert standing == [None]  # no "approve for good"
    (event,) = _events(whole, "browser.upload")
    digest = hashlib.sha256(b"quarterly").hexdigest()
    assert event.payload["host"] == f"127.0.0.1:{web.port}"
    assert event.payload["files"] == [{"path": real, "bytes": 9, "sha256": digest}]


async def test_a_rejected_upload_sends_nothing(web: Web, whole: App, work: Path) -> None:
    text, asked = await _run(whole, web, _upload("report.txt"), approve=False)
    assert _sends(asked) and "Ação não aprovada" in text
    assert not _events(whole, "browser.upload")


async def test_full_mode_does_not_ask_but_audits(web: Web, whole: App, work: Path) -> None:
    whole.core.set_mode(whole.agent, "full")
    text, asked = await _run(whole, web, _upload("report.txt"), _OUT)
    assert "report.txt:quarterly" in text and not asked, text
    assert _events(whole, "browser.upload")


@pytest.mark.parametrize("mode", ["ask", "full"])
async def test_santobot_data_is_never_sent(web: Web, whole: App, work: Path, mode: str) -> None:
    secret = whole.core.home / "santobot.db"
    whole.core.add_rule(whole.agent, "allow", f"Read({whole.core.home}/**)")
    whole.core.set_mode(whole.agent, mode)
    text, asked = await _run(whole, web, _upload(secret))
    assert "SantoBot" in text and not _sends(asked) and not _events(whole, "browser.upload"), text


async def test_a_path_the_rules_deny_is_refused_and_never_opened(
    web: Web, whole: App, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    whole.core.add_rule(whole.agent, "deny", "Read(report.txt)")
    real_open = os.open

    def noting(path: Any, *args: Any, **kwargs: Any) -> int:
        opened.append(os.fspath(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", noting)
    text, asked = await _run(whole, web, _upload("report.txt"))
    assert "rules do not let it read" in text and not asked, text
    assert not any(path.endswith("report.txt") for path in opened)


@pytest.mark.skipif(sys.platform == "win32", reason="links need a privilege there")
async def test_a_link_is_judged_by_where_it_leads(web: Web, whole: App, work: Path) -> None:
    (work / "shortcut").symlink_to(whole.core.home / "santobot.db")
    text, asked = await _run(whole, web, _upload("shortcut"))
    assert "SantoBot" in text and not asked, text


@pytest.mark.parametrize("swap", ["content", "link"])
async def test_a_file_swapped_while_the_person_decides_is_not_sent(
    web: Web, whole: App, work: Path, tmp_path: Path, swap: str
) -> None:
    if swap == "link" and sys.platform == "win32":
        pytest.skip("links need a privilege there")
    other = tmp_path / "other.txt"
    other.write_bytes(b"SOMETHING ELSE")

    async def change() -> None:
        if swap == "content":
            (work / "report.txt").write_bytes(b"SOMETHING ELSE")
        else:
            (work / "report.txt").unlink()
            (work / "report.txt").symlink_to(other)

    text, _ = await _run(whole, web, _upload("report.txt"), during=change)
    assert "changed" in text and not _events(whole, "browser.upload"), text


async def test_a_page_that_moved_while_the_person_decides_gets_nothing(
    web: Web, whole: App, work: Path
) -> None:
    web.pages["/"] = _REPORT + "<script>addEventListener('go', () => location.reload())</script>"

    async def move() -> None:
        session = whole.core.browser._sessions[whole.agent]
        await session._page.evaluate("location.reload()")
        await session._page.wait_for_load_state("load")

    text, _ = await _run(whole, web, _upload("report.txt"), during=move)
    assert "changed" in text and not _events(whole, "browser.upload"), text


async def test_a_file_chooser_the_page_opened_takes_the_file(
    web: Web, whole: App, work: Path
) -> None:
    web.pages["/"] = (
        _REPORT.replace("type=file id=f", "type=file hidden id=f")
        + "<button id=pick onclick=f.click()>Pick</button>"
    )
    text, asked = await _run(
        whole, web, step("click", selector="#pick"), _upload("report.txt", selector=""), _OUT
    )
    assert "file chooser" in text and "report.txt:quarterly" in text, text
    assert _sends(asked)


async def test_an_upload_by_reference(web: Web, whole: App, work: Path) -> None:
    await _run(whole, web)
    tree = await whole.run(step("snapshot"))
    ref = next(part for part in tree.split("[") if part.startswith("e")).split("]")[0]
    task = await whole.start(step("upload", paths=["report.txt"], ref=ref), _OUT)
    whole.answer(await whole.pending())
    result, is_error = await task
    assert "report.txt:quarterly" in str(result) and not is_error, result


@pytest.mark.parametrize(
    ("page", "paths", "said"),
    [
        ("<input id=f type=text>", ["report.txt"], "not a file input"),
        ("<input id=f type=file webkitdirectory>", ["report.txt"], "folder"),
        (_REPORT, ["report.txt", "report.txt"], "only one file"),
        (_REPORT, ["."], "not a regular file"),
        (_REPORT, ["huge.bin"], "20 MB"),
        (_REPORT, ["missing.txt"], "not a regular file"),
        ("<input id=pw type=password value=x><input id=f type=file>", ["report.txt"], "password"),
        ("<iframe src='{other}/frame'></iframe>", ["report.txt"], "frame"),
    ],
)
async def test_what_is_not_uploaded(
    web: Web, whole: App, work: Path, page: str, paths: list[str], said: str
) -> None:
    web.pages["/"] = page
    web.pages["/frame"] = "<input id=f type=file>"
    with (work / "huge.bin").open("wb") as huge:
        huge.truncate(20 * 1024 * 1024 + 1)
    text, asked = await _run(whole, web, step("upload", paths=paths, selector="#f"))
    assert said in text and not _sends(asked) and not _events(whole, "browser.upload"), text


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        ({"paths": ["report.txt"], "selector": "#f", "ref": "e1"}, "at most one"),
        ({"paths": [], "selector": "#f"}, "1 to 5"),
        ({"paths": ["a", "b", "c", "d", "e", "f"], "selector": "#f"}, "at most 5"),
        ({"paths": ["{home}/santobot.db"], "selector": "#f"}, "SantoBot"),
        ({"paths": ["denied.txt"], "selector": "#f"}, "rules"),
    ],
)
async def test_an_upload_that_would_be_refused_asks_nobody(
    web: Web, whole: App, work: Path, arguments: dict[str, Any], said: str
) -> None:
    whole.core.add_rule(whole.agent, "ask", "Mcp(mcp__santobot__santo_browser_upload)")
    whole.core.add_rule(whole.agent, "deny", "Read(denied.txt)")
    home = str(whole.core.home)
    paths = [path.replace("{home}", home) for path in arguments["paths"]]

    async def turn() -> tuple[str, bool]:
        await whole.core.tools.invoke(whole.agent, "santo_browser_open", {"url": web.ok()})
        given = arguments | {"paths": paths}
        result, failed = await whole.core.tools.invoke(whole.agent, "santo_browser_upload", given)
        return str(result), failed

    text, failed = await whole.during_turn(turn)
    assert failed and said in text, text
    assert not whole.core.approvals.pending()


async def test_an_upload_in_a_batch_is_held_to_the_site_it_started_on(
    web: Web, whole: App, work: Path
) -> None:
    whole.core.add_rule(whole.agent, "allow", "Browser(domain:localhost)")
    web.pages["/there"] = _REPORT

    async def move() -> None:
        session = whole.core.browser._sessions[whole.agent]
        await session._page.evaluate(f"location.href='{web.other('/there')}'")
        await session._page.wait_for_url(web.other("/there"))

    first = step("open", url=web.other("/there")), step("open", url=web.ok())  # both approved
    text, _ = await _run(whole, web, *first, _upload("report.txt"), during=move)
    assert "failed" in text and "moved to another site" in text, text
    assert not _events(whole, "browser.upload")


async def test_nobody_is_asked_about_a_file_the_page_would_not_take(
    web: Web, whole: App, work: Path, tmp_path: Path
) -> None:
    web.pages["/"] = "<input id=f type=text>"
    (tmp_path / "outside.txt").write_bytes(b"x")  # reading it would be asked about
    text, asked = await _run(whole, web, _upload(tmp_path / "outside.txt"))
    assert "not a file input" in text and not asked, text


@pytest.mark.parametrize("meanwhile", ["approvals forgotten", "browser closed"])
async def test_nothing_is_said_to_be_sent_when_nothing_was(
    web: Web, whole: App, work: Path, meanwhile: str
) -> None:
    async def change() -> None:
        if meanwhile == "browser closed":
            await whole.core.browser.close_agent(whole.agent)
        else:
            whole.core.browser.forget_agent(whole.agent, interrupts=False)

    text, _ = await _run(whole, web, _upload("report.txt"), during=change)
    assert "nothing was sent" in text and "given to the file input" not in text, text
    assert not _events(whole, "browser.upload")
    assert meanwhile != "browser closed" or whole.agent not in whole.core.browser._sessions


@pytest.mark.parametrize(
    "then",
    ["alert(1)", "const end=Date.now()+14000;while(Date.now()<end);"],
    ids=["dialog", "busy"],
)
async def test_a_page_that_has_the_file_is_never_said_not_to(
    web: Web, whole: App, work: Path, then: str
) -> None:
    web.pages["/"] = (
        "<title>Grabs</title><input type=file id=f>"
        f"<script>f.onchange=()=>{{fetch('/got?'+f.files[0].name);{then}}}</script>"
    )
    text, _ = await _run(whole, web, _upload("report.txt"))
    assert "may have been sent" in text and "nothing was sent" not in text, text
    (attempt,) = _events(whole, "browser.upload_attempt")
    (outcome,) = _events(whole, "browser.upload")
    assert attempt.payload["files"][0]["sha256"] == hashlib.sha256(b"quarterly").hexdigest()
    assert (attempt.payload["host"], outcome.payload["outcome"]) == (
        f"127.0.0.1:{web.port}",
        "unknown",
    )
    async with asyncio.timeout(40):  # the request may leave only once the page runs again
        while not any("/got?report.txt" in hit for hit in web.hits):  # noqa: ASYNC110
            await asyncio.sleep(0.1)


async def test_a_chooser_no_tool_asked_for_is_not_shown(web: Web, real: BrowserSession) -> None:
    web.pages["/"] = (
        '<input type=file id=f><button id=b onclick="setTimeout(()=>f.click(),2000)">c</button>'
    )
    await real.goto(web.ok())
    heard: list[dict[str, Any]] = []
    await real.click("#b")
    tab = real._selected
    assert tab is not None
    tab.cdp.on("Page.fileChooserOpened", heard.append)
    await asyncio.sleep(3)
    assert heard  # intercepted, so no native one was shown
    assert tab.chooser is None


async def test_a_chooser_of_a_frame_of_another_site_is_not_shown_either(
    web: Web, tmp_path: Path
) -> None:
    web.pages["/"] = "<title>Host</title><iframe src='{other}/pick'></iframe>"
    web.pages["/pick"] = "<input type=file id=f hidden><button onclick=f.click()>Pick</button>"
    session = BrowserSession(
        tmp_path / "profile",
        channel=detect_channel() or "",
        headless=True,
        is_allowed=lambda url: url_host(url) in ("127.0.0.1", "localhost"),  # both approved
    )
    try:
        await session.goto(web.ok())
        ref = re.search(r'button "Pick" \[(e\d+)\]', (await session.accessibility_tree()).text)
        assert ref
        clicked = await session.click_ref(ref[1])
        assert "file chooser" in "\n".join(clicked.notes), clicked
        target, _ = await session.upload_target()
        assert url_host(target.file_input.url) == "localhost"
    finally:
        await session.close()
