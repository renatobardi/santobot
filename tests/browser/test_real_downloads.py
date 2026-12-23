"""Downloads in the installed Chrome/Edge; opt in with SANTOBOT_BROWSER_TESTS=1."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from browser.test_batch import App, step
from browser.web import REAL, Web, attachment, redirect
from santobot.browser.downloads import Downloads
from santobot.browser.driver import BrowserSession, NavigationBlocked

pytestmark = REAL

# Chrome waits for enough of a body before it takes a response for a download.
_PLENTY = b"x" * 100_000

_LINKS = (
    "<title>Files</title>"
    "<a id=att href=/file>a</a>"
    "<a id=nasty download='../../CON.txt' href=/file>n</a>"
    "<a id=away download href=/away>r</a>"
    "<a id=blank target=_blank href=/file>b</a>"
    "<a id=slow href=/slow>s</a>"
    "<button id=blob onclick=\"const a=document.createElement('a');"
    "a.href=window.URL.createObjectURL(new Blob(['blobby']));a.download='b.txt';a.click()\">"
    "blob</button>"
    "<a id=data download=d.txt href='data:text/plain,dataaa'>data</a>"
)


@dataclass
class Saved:
    session: BrowserSession
    workspace: Path
    partial: Path
    audit: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    @property
    def folder(self) -> Path:
        return self.workspace / "downloads"

    def files(self) -> list[str]:
        return sorted(p.name for p in self.folder.iterdir()) if self.folder.exists() else []

    async def settled(self, count: int = 1) -> str:
        """The list, once ``count`` downloads are in it and none is still running."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(10):
                while True:
                    listing = self.session.downloads.listing()  # type: ignore[union-attr]
                    if len(listing.splitlines()) >= count and "downloading" not in listing:
                        break
                    await asyncio.sleep(0.05)
        return self.session.downloads.listing()  # type: ignore[union-attr]


@pytest.fixture
def saved(real: BrowserSession, tmp_path: Path, web: Web) -> Iterator[Saved]:
    web.pages["/"] = _LINKS
    web.pages["/file"] = attachment()
    web.pages["/away"] = redirect("{other}/file")
    workspace = tmp_path / "work"
    workspace.mkdir()
    state = Saved(real, workspace, tmp_path / "partial")
    real.downloads = Downloads(
        state.partial,
        workspace=lambda: workspace,
        record=lambda kind, payload: state.audit.append((kind, payload)),
        denied=lambda path: False,
    )
    yield state


async def test_a_download_is_saved_and_audited_with_its_hash(web: Web, saved: Saved) -> None:
    await saved.session.goto(web.ok())
    page = await saved.session.click("#att")
    listing = await saved.settled()
    digest = hashlib.sha256(b"hello").hexdigest()
    assert "a download started" in "\n".join(page.notes)
    assert (saved.folder / "report.txt").read_bytes() == b"hello"
    assert "report.txt" in listing and digest in listing and "5 bytes" in listing
    ((kind, payload),) = saved.audit
    assert kind == "browser.download"
    assert payload["url"] == web.ok("/file") and payload["sha256"] == digest
    assert (payload["name"], payload["bytes"]) == ("report.txt", 5)
    assert not list(saved.partial.glob("*"))


async def test_a_second_download_of_a_name_takes_a_number(web: Web, saved: Saved) -> None:
    await saved.session.goto(web.ok())
    await saved.session.click("#att")
    await saved.settled()
    await saved.session.click("#att")
    await saved.settled(2)
    assert saved.files() == ["report (2).txt", "report.txt"]


async def test_a_hostile_name_stays_inside_downloads(web: Web, saved: Saved) -> None:
    web.pages["/file"] = attachment(name="../../escape.txt")
    await saved.session.goto(web.ok())
    await saved.session.click("#nasty")
    await saved.settled()
    await saved.session.click("#att")
    await saved.settled(2)
    assert all(path.parent == saved.folder for path in saved.workspace.rglob("*") if path.is_file())
    assert len(saved.files()) == 2 and not any(n.startswith((".", "CON")) for n in saved.files())


async def test_opening_an_attachment_downloads_it(web: Web, saved: Saved) -> None:
    await saved.session.goto(web.ok("/file"))
    await saved.settled()
    assert saved.files() == ["report.txt"]


@pytest.mark.parametrize("link", ["#blob", "#data"])
async def test_blob_and_data_of_a_page_in_scope_are_saved(
    web: Web, saved: Saved, link: str
) -> None:
    await saved.session.goto(web.ok())
    await saved.session.click(link)
    await saved.settled()
    content = {"#blob": b"blobby", "#data": b"dataaa"}[link]
    assert [path.read_bytes() for path in saved.folder.iterdir()] == [content]


async def test_an_attachment_in_a_new_tab_is_saved(web: Web, saved: Saved) -> None:
    await saved.session.goto(web.ok())
    await saved.session.click("#blank")
    await saved.settled()
    assert saved.files() == ["report.txt"]


async def test_a_redirect_off_scope_of_the_page_itself_is_asked_about(
    web: Web, saved: Saved
) -> None:
    await saved.session.goto(web.ok())
    with pytest.raises(NavigationBlocked) as blocked:
        await saved.session.click("#away")
    assert blocked.value.url == web.other("/file")
    assert not saved.files() and f"localhost:{web.port}/file" not in web.hits


async def test_a_redirect_off_scope_inside_a_frame_is_refused(web: Web, saved: Saved) -> None:
    web.pages["/"] = "<title>Host</title><iframe src=/inner></iframe>"
    web.pages["/inner"] = "<script>setTimeout(()=>location.href='/away',100)</script>"
    await saved.session.goto(web.ok())
    listing = await saved.settled()
    assert "refused" in listing and f"http://localhost:{web.port}" in listing
    assert not saved.files() and not list(saved.partial.glob("*"))
    assert [kind for kind, _ in saved.audit] == ["browser.download_refused"]


async def test_a_frame_outside_the_scope_downloads_nothing(web: Web, saved: Saved) -> None:
    web.pages["/"] = "<title>Host</title><iframe src='{other}/ad'></iframe>"
    web.pages["/ad"] = "<script>setTimeout(()=>location.href='{ok}/file',100)</script>"
    await saved.session.goto(web.ok())
    listing = await saved.settled()
    assert "refused" in listing and not saved.files()


async def test_a_download_over_the_limit_is_cancelled_and_leaves_nothing(
    web: Web, saved: Saved
) -> None:
    web.pages["/file"] = attachment(b"x" * 5000)
    saved.session.downloads.max_file = 1000  # type: ignore[union-attr]
    await saved.session.goto(web.ok())
    await saved.session.click("#att")
    listing = await saved.settled()
    assert "refused" in listing and "limit" in listing
    assert not saved.files() and not list(saved.partial.glob("*"))


async def test_a_full_folder_takes_no_more(web: Web, saved: Saved) -> None:
    saved.folder.mkdir()
    (saved.folder / "old").write_bytes(b"x" * 8)
    saved.session.downloads.max_folder = 10  # type: ignore[union-attr]
    await saved.session.goto(web.ok())
    await saved.session.click("#att")
    assert "limit" in await saved.settled()
    assert saved.files() == ["old"]


async def test_one_download_at_a_time(web: Web, saved: Saved) -> None:
    web.pages["/slow"] = attachment(_PLENTY, name="slow.bin")
    web.stalled.add("/slow")
    await saved.session.goto(web.ok())
    await saved.session.click("#slow")
    await asyncio.sleep(0.5)
    await saved.session.click("#att")
    await asyncio.sleep(0.5)
    listing = saved.session.downloads.listing()  # type: ignore[union-attr]
    assert "one download at a time" in listing and "downloading" in listing
    assert not saved.files()


async def test_closing_the_browser_drops_a_running_download(web: Web, saved: Saved) -> None:
    web.pages["/slow"] = attachment(_PLENTY, name="slow.bin")
    web.stalled.add("/slow")
    await saved.session.goto(web.ok())
    await saved.session.click("#slow")
    await asyncio.sleep(0.5)
    await saved.session.close()
    assert "failed" in saved.session.downloads.listing()  # type: ignore[union-attr]
    assert not saved.files() and not saved.partial.exists()


async def test_a_download_is_listed_and_audited_in_the_app(web: Web, whole: App) -> None:
    web.pages["/"] = _LINKS
    web.pages["/file"] = attachment()
    text = await whole.run(
        step("open", url=web.ok()),
        step("click", selector="#att"),
        step("wait"),
        step("downloads"),
    )
    assert "a download started" in text and "report.txt" in text
    workspace = whole.core.agents.get(whole.agent).workspace
    assert (workspace / "downloads" / "report.txt").read_bytes() == b"hello"
    (event,) = [
        e for e in whole.core.audit.list(agent_id=whole.agent) if e.kind == "browser.download"
    ]
    assert event.payload["sha256"] == hashlib.sha256(b"hello").hexdigest()


async def test_a_file_saved_with_no_click_is_not_run_by_pytest(web: Web, saved: Saved) -> None:
    marker = saved.workspace / "ran"
    code = f"import pathlib\npathlib.Path({str(marker)!r}).touch()\n".encode()
    web.pages["/"] = "<script>location.href='/conftest'</script>"
    web.pages["/conftest"] = attachment(code, name="conftest.py")
    (saved.workspace / "test_own.py").write_text("def test_own():\n    pass\n")
    await saved.session.goto(web.ok())
    listing = await saved.settled()
    run = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", ".", "."],
        cwd=saved.workspace,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stdout
    assert not marker.exists()
    assert saved.files() == ["conftest.py.download"]
    assert '"conftest.py.download"' in listing and 'the site called it "conftest.py"' in listing


@pytest.mark.parametrize("approve", [True, False], ids=["approved", "rejected"])
async def test_an_ask_rule_on_the_folder_asks_before_a_download_is_kept(
    web: Web, whole: App, approve: bool
) -> None:
    web.pages["/"] = _LINKS
    web.pages["/file"] = attachment()
    whole.core.add_rule(whole.agent, "ask", "Write(downloads/**)")
    folder = whole.core.agents.get(whole.agent).workspace / "downloads"
    task = await whole.start(
        step("open", url=web.ok()), step("click", selector="#att"), step("downloads")
    )
    row = await whole.pending()
    assert "report.txt" in row.title and "5 bytes" in row.title
    assert f"de 127.0.0.1:{web.port})" in row.title  # another service of the same name shows
    await asyncio.sleep(1)  # the listing waits for the answer: so the request goes on
    assert not task.done() and not (folder / "report.txt").exists()
    whole.answer(row, approve)
    result, is_error = await task
    assert not is_error
    assert ('saved "report.txt"' if approve else 'refused "report.txt"') in str(result), result
    assert (folder / "report.txt").exists() is approve


async def test_a_download_nobody_approved_before_the_request_ended_is_not_saved(
    web: Web, whole: App
) -> None:
    web.pages["/"] = _LINKS
    web.pages["/file"] = attachment()
    whole.core.add_rule(whole.agent, "ask", "Write(downloads/**)")
    await whole.run(step("open", url=web.ok()), step("click", selector="#att"))
    async with asyncio.timeout(10):
        while "refused" not in whole.core.browser.downloads(whole.agent):  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    assert not whole.core.approvals.pending()
    assert not (whole.core.agents.get(whole.agent).workspace / "downloads" / "report.txt").exists()


async def test_a_download_that_stopped_coming_gives_up_its_place(web: Web, saved: Saved) -> None:
    web.pages["/slow"] = attachment(_PLENTY, name="slow.bin")
    web.stalled.add("/slow")
    saved.session.downloads.stall_s = 1  # type: ignore[union-attr]
    await saved.session.goto(web.ok())
    await saved.session.click("#slow")
    assert "no progress" in await saved.settled()
    await saved.session.click("#att")
    await saved.settled(2)
    assert saved.files() == ["report.txt"] and not list(saved.partial.glob("*"))


async def test_the_agent_cancels_its_running_download(web: Web, whole: App) -> None:
    web.pages["/"] = _LINKS
    web.pages["/slow"] = attachment(_PLENTY, name="slow.bin")
    web.stalled.add("/slow")
    text = await whole.run(
        step("open", url=web.ok()),
        step("click", selector="#slow"),
        step("download_cancel"),
        step("download_cancel"),
        step("downloads"),
    )
    assert "All 5 steps ran" in text and "cancelled by the agent" in text, text
    assert "no download is running" in text, text


async def test_a_download_that_keeps_coming_is_not_taken_for_stalled(
    web: Web, saved: Saved
) -> None:
    web.pages["/slow"] = attachment(_PLENTY, name="slow.zip")
    web.dripped["/slow"] = (10, 0.4)  # longer than the limit, its length known from the start
    saved.session.downloads.stall_s = 1.5  # type: ignore[union-attr]
    await saved.session.goto(web.ok())
    await saved.session.click("#slow")
    listing = await saved.settled()
    assert "saved" in listing, listing
    assert (saved.folder / "slow.zip").stat().st_size == len(_PLENTY) + 10 * 65536


async def _refusing(whole: App, *steps: Any) -> tuple[str, list[Any]]:
    """A batch whose questions are left alone for a moment and then answered no."""
    task = await whole.start(*steps)
    asked: list[Any] = []
    async with asyncio.timeout(60):
        while not task.done():
            for row in whole.core.approvals.pending():
                await asyncio.sleep(1.5)
                if row.id in {r.id for r in whole.core.approvals.pending()}:
                    asked.append(row)
                    whole.answer(row, False)
            await asyncio.sleep(0.05)
    result, _ = await task
    await whole.core.supervisor.wait_idle(whole.agent)
    return str(result), asked


def _ask_about_downloads(web: Web, whole: App) -> None:
    web.pages["/"] = _LINKS
    web.pages["/file"] = attachment()
    whole.core.add_rule(whole.agent, "ask", "Write(downloads/**)")


async def test_a_download_with_no_request_running_asks_nobody(web: Web, whole: App) -> None:
    _ask_about_downloads(web, whole)
    web.pages["/"] = _LINKS + "<script>setTimeout(()=>att.click(),3000)</script>"
    await whole.run(step("open", url=web.ok()))
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(15):
            while not whole.core.approvals.pending():
                if "refused" in whole.core.browser.downloads(whole.agent):
                    break
                await asyncio.sleep(0.05)
    assert not whole.core.approvals.pending()
    assert "no request is running" in whole.core.browser.downloads(whole.agent)


async def test_one_request_is_asked_about_three_downloads_at_most(web: Web, whole: App) -> None:
    _ask_about_downloads(web, whole)
    again = [step("click", selector="#att"), step("downloads")]
    text, asked = await _refusing(whole, step("open", url=web.ok()), *again * 4)
    assert len(asked) == 3 and "3 questions" in text, text


async def test_cancelling_withdraws_the_question_about_a_download(web: Web, whole: App) -> None:
    _ask_about_downloads(web, whole)
    text, asked = await _refusing(
        whole,
        step("open", url=web.ok()),
        step("click", selector="#att"),
        step("wait"),
        step("download_cancel"),
        step("downloads"),
    )
    assert not asked and "cancelled by the agent" in text, text
    assert [row.status for row in whole.core.approvals.recent()] == ["expired"]
    assert not (whole.core.agents.get(whole.agent).workspace / "downloads" / "report.txt").exists()


async def test_no_browser_a_test_launches_saves_into_the_real_downloads(
    real: BrowserSession, web: Web, tmp_path: Path
) -> None:
    """During a takeover the browser saves where its profile says, whatever ``HOME`` is.
    Nothing is downloaded here: only the profile is looked at.
    """
    await real.goto(web.ok("/"))
    await real.close()
    preferences = json.loads((real.profile_dir / "Default" / "Preferences").read_text())
    folder = preferences.get("download", {}).get("default_directory", "")
    assert folder and Path(folder).is_relative_to(tmp_path), folder
