"""Downloads: only from pages and addresses in scope, into ``downloads/`` of the workspace.

The browser writes each one into a private folder under a name of its own choosing; what gets
through is copied from there. Nothing is ever opened, run or unpacked. Told over the browser's
own CDP session: which also sees the requests no page reports, redirects included.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import ctypes
import hashlib
import os
import re
import shutil
import sys
import time
import unicodedata
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urldefrag, urlsplit

from santobot.paths import ensure_private_dir
from santobot.redact import redact, redact_url

_MAX_FILE = 100 * 1024 * 1024
_MAX_FOLDER = 500 * 1024 * 1024
_MAX_NAME = 200  # bytes: file systems take 255, and a number may be added
_MAX_EXTENSION = 20
_MAX_SHOWN = 500  # of an address
_LISTED = 20
_REFUSALS = 10  # audited one by one in a minute; a page can make any number of them
_WINDOW_S = 60.0
_MAX_REQUESTS = 500  # remembered to tell the way a download came
_STALL_S = 60.0  # with nothing more arriving: it is cancelled, as only one runs at a time
_CANCEL_S = 5.0  # for the browser to let go of a download it was told to cancel
_CHUNK = 1024 * 1024
_FOLDER = "downloads"
# Device names of Windows, with or without an extension.
_RESERVED = re.compile(r"(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[0-9¹²³]) *(\..*)?", re.I)
# What a downloaded file may keep being: opened by a program a person chooses, run by none.
# Everything else is renamed, so that no tool loads or runs it for what it is called; JSON and
# Markdown too, as the names that configure tools and instruct agents are without end.
_PASSIVE = frozenset(
    (
        *("pdf", "txt", "csv", "tsv", "log", "rtf", "epub", "ics", "vcf"),
        *("doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp"),
        *("png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff", "heic", "avif", "svg"),
        *("mp3", "wav", "m4a", "ogg", "flac", "aac", "opus"),
        *("mp4", "m4v", "mov", "mkv", "webm", "avi"),
        *("zip", "gz", "tgz", "tar", "bz2", "xz", "7z", "rar"),
    )
)
# Passive by their extension, and yet read by tools that act on what is in them.
_LOADED = re.compile(
    r"cmakelists\.txt|(requirements|constraints).*\.txt"
    r"|test.*\.txt"  # pytest runs the examples of these
)
_INERT = ".download"
_LIMIT = "over the limit of {} MB of a file, or of {} MB in the folder"


def inert_name(name: str) -> str:
    """``name``, or with ``.download`` after it unless nothing would run or load it by itself."""
    stem, _, extension = name.rpartition(".")
    plain = unicodedata.normalize("NFKC", name).casefold()
    passive = bool(stem) and extension.casefold() in _PASSIVE
    return name if passive and not _LOADED.fullmatch(plain) else name + _INERT


def safe_name(suggested: str) -> str:
    """A base name from one a site chose: nothing of a path, nothing hidden or deceiving."""
    name = re.split(r"[/\\]", unicodedata.normalize("NFC", suggested))[-1]
    # Control, format (bidirectional overrides), surrogate and unassigned characters.
    name = "".join(c for c in name if not unicodedata.category(c).startswith("C"))
    name = " ".join(name.split(" ")) if name.strip() else ""
    name = re.sub(r'[<>:"|?*]', "_", name)
    name = name.lstrip(". ").rstrip(". ")
    if _RESERVED.fullmatch(name):
        name = f"_{name}"
    name = _cut(name, _MAX_NAME) or "download"
    if inert_name(name) != name:  # room for what is added to it
        name = _cut(name, _MAX_NAME - len(_INERT))
    return name


def _cut(name: str, limit: int) -> str:
    if len(name.encode()) <= limit:
        return name
    name = redact(name)  # before it is cut: half a secret is no longer recognised
    if len(name.encode()) <= limit:
        return name
    stem, dot, extension = name.rpartition(".")
    if not dot or len(extension.encode()) > _MAX_EXTENSION:
        stem, extension = name, ""
    ending = f".{extension}" if extension else ""
    cut = stem.encode()[: limit - len(ending.encode())].decode(errors="ignore")
    return cut.rstrip(". ") + ending


def _is_it(descriptor: int, path: str | Path, folder: int | None = None) -> bool:
    """Whether ``path`` still names the open file, and no link to it or another one."""
    with contextlib.suppress(OSError):
        ours, named = os.fstat(descriptor), os.stat(path, dir_fd=folder, follow_symlinks=False)
        return (ours.st_dev, ours.st_ino) == (named.st_dev, named.st_ino)
    return False


def mark_from_internet(path: Path, platform: str = sys.platform, descriptor: int = -1) -> bool:
    """Mark the file as browsers do, so that the system checks it before it is run.

    By its open ``descriptor`` where that can be done: the path may lead elsewhere by now.
    """
    try:
        if platform == "darwin":
            libc = ctypes.CDLL(None, use_errno=True)
            value = f"0081;{int(time.time()):x};SantoBot;".encode()
            name = b"com.apple.quarantine"
            size = ctypes.c_size_t(len(value))
            if descriptor < 0:
                return int(libc.setxattr(os.fsencode(path), name, value, size, 0, 0)) == 0
            return int(libc.fsetxattr(descriptor, name, value, size, 0, 0)) == 0
        if platform == "win32":
            if descriptor >= 0 and not _is_it(descriptor, path):
                return False
            with open(f"{path}:Zone.Identifier", "w", encoding="ascii") as stream:
                stream.write("[ZoneTransfer]\nZoneId=3\n")
            return True
    except (OSError, AttributeError):
        pass
    return False


@dataclass(frozen=True)
class Saved:
    name: str
    size: int
    sha256: str
    marked: bool


def _folder(workspace: Path) -> Path:
    """``downloads`` of the workspace; ``OSError`` if it is a link or leads elsewhere."""
    root = workspace.resolve()
    folder = root / _FOLDER
    if folder.is_symlink():
        raise OSError("the downloads folder is a link")
    folder.mkdir(exist_ok=True)
    if folder.resolve() != folder:  # a junction, say
        raise OSError("the downloads folder is a link")
    return folder


def _used(folder: Path) -> int:
    total = 0
    for root, _, files in os.walk(folder):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, name)).st_size
    return total


def _numbered(name: str, number: int) -> str:
    stem, dot, extension = name.rpartition(".")
    if not stem:
        stem, dot, extension = name, "", ""
    return name if number == 1 else f"{stem} ({number}){dot}{extension}"


def _free(folder: Path, name: str) -> Path:
    """Where ``name`` would be saved."""
    taken = (folder / _numbered(name, number) for number in range(1, 10_000))
    return next(path for path in taken if not os.path.lexists(path))


def save_into(workspace: Path, name: str, source: Path) -> Saved:
    """Copy ``source`` into the folder, under ``name`` or, if taken, ``name`` with a number."""
    folder = _folder(workspace)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    # Held open, so that swapping the folder for a link meanwhile changes nothing.
    held = None
    if os.open in os.supports_dir_fd:
        only = getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)  # not on Windows
        held = os.open(folder, os.O_RDONLY | only)
    try:
        for number in range(1, 10_000):
            taken = _numbered(name, number)
            try:
                descriptor = os.open(
                    taken if held is not None else folder / taken, flags, 0o600, dir_fd=held
                )
            except FileExistsError:
                continue
            path = folder / taken
            named: str | Path = taken if held is not None else path
            with os.fdopen(descriptor, "wb") as target:
                try:
                    size, digest = 0, hashlib.sha256()
                    with source.open("rb") as content:
                        while chunk := content.read(_CHUNK):
                            target.write(chunk)
                            digest.update(chunk)
                            size += len(chunk)
                    target.flush()
                except BaseException:
                    # Only what was made here, by the folder held.
                    if _is_it(target.fileno(), named, held):
                        if held is None:
                            target.close()  # an open file is not removed there
                        os.unlink(named, dir_fd=held)
                    raise
                marked = mark_from_internet(path, descriptor=target.fileno())
            return Saved(taken, size, digest.hexdigest(), marked)
        raise OSError("too many files of that name")
    finally:
        if held is not None:
            os.close(held)


@dataclass
class _Record:
    name: str
    state: str = "downloading"
    detail: str = ""
    called: str = ""  # what the site called it, when the file is named otherwise


class _Running:
    def __init__(self) -> None:
        self.size = 0  # the most it is known to have, or to be going to have
        self.received = 0  # what has arrived, which is what tells that it still comes
        self.limit = _MAX_FILE
        self.ended: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.gone = asyncio.Event()  # the browser said it is over with it
        self.moved = asyncio.get_running_loop().time()  # when it last grew

    def end(self, state: str) -> None:
        if not self.ended.done():
            self.ended.set_result(state)

    async def outcome(self, stall_s: float) -> str:
        """How it ends; ``stalled`` once nothing more has arrived for ``stall_s``."""
        loop = asyncio.get_running_loop()
        self.moved = loop.time()
        while not self.ended.done():
            left = self.moved + stall_s - loop.time()
            if left <= 0:
                self.end("stalled")
            else:
                await asyncio.wait({self.ended}, timeout=left)
        return self.ended.result()

    def grew(self, total: int, received: int) -> None:
        """``total``: the length the server said, or 0."""
        if received > self.received:
            self.received, self.moved = received, asyncio.get_running_loop().time()
        self.size = max(self.size, total, received)
        if self.size > self.limit:
            self.end("over")


@dataclass(frozen=True)
class _Watched:
    cdp: Any
    error: type[Exception]
    source: Callable[[str], Awaitable[bool]]  # whether a frame holds a page in scope
    allowed: Callable[[str], bool]
    forbidden: Callable[[str], bool]
    tell: Callable[[str, str], None]


def _shown(url: str) -> str:
    if url.startswith("data:"):
        return "data:…"
    shown = redact_url(url)
    return shown if len(shown) <= _MAX_SHOWN else redact(shown)[:_MAX_SHOWN] + "…"


class Downloads:
    """The downloads of one agent: one at a time, listed and audited."""

    max_file = _MAX_FILE
    max_folder = _MAX_FOLDER
    stall_s = _STALL_S
    window_s = _WINDOW_S

    def __init__(
        self,
        partial: Path,
        *,
        workspace: Callable[[], Path],
        record: Callable[[str, dict[str, Any]], None],
        denied: Callable[[Path], bool],
        confirm: Callable[[Path, int, str], Awaitable[str]] | None = None,
    ) -> None:
        """``partial``: a private folder of its own, emptied; ``denied``: a path that the
        agent's rules do not let be written; ``confirm``: called with a file's place, size and
        host before it is written there, answers why it may not be, or nothing.
        """
        self._partial = partial
        self._workspace = workspace
        self._audit = record
        self._denied = denied
        self._confirm = confirm
        self._records: deque[_Record] = deque(maxlen=_LISTED)
        self._running: dict[str, _Running] = {}
        self._asking = asyncio.Event()  # clear while a person is asked about one
        self._asking.set()
        self._question: asyncio.Future[str] | None = None
        self._busy = ""  # the guid of the one being taken
        self._since = float("-inf")  # when the minute of the refusals being counted began
        self._refusals = 0  # in that minute
        self._count_due: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._cdp: Any = None  # the session of the browser being watched
        self._lent = False  # the person has the browser: what they download is theirs
        self._returning = False  # it is being taken back: what starts now is cancelled
        # request id -> address and the request it was redirected from
        self._requests: OrderedDict[str, tuple[str, str]] = OrderedDict()

    def listing(self) -> str:
        """The latest, newest last."""
        lines = []
        for record in self._records:
            name = f'"{record.name}"'
            if record.called:
                name += f' (the site called it "{record.called}")'
            lines.append(f"{record.state} {name}" + (f": {record.detail}" if record.detail else ""))
        return "\n".join(lines)

    async def watch(
        self,
        cdp: Any,
        *,
        error: type[Exception],
        source: Callable[[str], Awaitable[bool]],
        allowed: Callable[[str], bool],
        forbidden: Callable[[str], bool],
        tell: Callable[[str, str], None],
    ) -> None:
        """Take the downloads of the browser behind ``cdp``, which denied them until now."""
        watched = _Watched(cdp, error, source, allowed, forbidden, tell)
        self._cdp = cdp
        self._lent = self._returning = False
        self._requests.clear()
        shutil.rmtree(self._partial, ignore_errors=True)
        ensure_private_dir(self._partial)

        async def on_paused(event: Any) -> None:
            await self._paused(watched, event)

        cdp.on("Fetch.requestPaused", on_paused)
        cdp.on("Browser.downloadWillBegin", lambda event: self._will_begin(watched, event))
        cdp.on("Browser.downloadProgress", self._progress)
        document = {"urlPattern": "*", "resourceType": "Document", "requestStage": "Request"}
        await cdp.send("Fetch.enable", {"patterns": [document]})
        await self._take_downloads()

    async def lend(self) -> None:
        """Let the browser save as it always does, to the person's own folder, until
        ``reclaim``: none of those is seen, limited, listed or recorded here.
        """
        self._lent = True
        # Events stay on, for the ones of the agent that are still running.
        behavior = {"behavior": "default", "eventsEnabled": True}
        await self._cdp.send("Browser.setDownloadBehavior", behavior)

    async def reclaim(self) -> None:
        """Ours again, and until ``resume`` whatever starts is cancelled, without a word."""
        await self._take_downloads()
        self._returning = True  # after the answer: every event of theirs came before it

    def resume(self) -> None:
        self._lent = self._returning = False

    async def _take_downloads(self) -> None:
        behavior = {"behavior": "allowAndName", "downloadPath": str(self._partial.resolve())}
        await self._cdp.send("Browser.setDownloadBehavior", behavior | {"eventsEnabled": True})

    async def closed(self) -> None:
        """The browser is gone: give up on what was coming."""
        for running in self._running.values():
            running.gone.set()
            running.end("canceled")
        self._audit_left_out()
        if self._tasks:
            _, waiting = await asyncio.wait(set(self._tasks), timeout=_CANCEL_S)
            for task in waiting:  # a question nobody answered
                task.cancel()
            if waiting:
                await asyncio.wait(waiting, timeout=_CANCEL_S)
        shutil.rmtree(self._partial, ignore_errors=True)

    async def _paused(self, watched: _Watched, event: Any) -> None:
        url = urldefrag(event["request"]["url"])[0]
        answer: dict[str, str] = {"requestId": event["requestId"]}
        method = "Fetch.continueRequest"
        if watched.forbidden(url):
            method, answer["errorReason"] = "Fetch.failRequest", "BlockedByClient"
        if not self._lent:
            self._requests[event["requestId"]] = (url, event.get("redirectedRequestId", ""))
        while len(self._requests) > _MAX_REQUESTS:
            self._requests.popitem(last=False)
        with contextlib.suppress(watched.error):
            await watched.cdp.send(method, answer)

    def _way(self, url: str) -> set[str]:
        """Every address a request for ``url`` went through; empty if it was not seen."""
        way: set[str] = set()
        for request, (address, _) in self._requests.items():
            if address == url:
                while request in self._requests:
                    address, request = self._requests[request]
                    way.add(address)
        return way

    def _off_scope(self, watched: _Watched, url: str) -> str:
        """Why the address itself may not be downloaded from, if so."""
        if url.startswith("data:"):
            return ""  # the page it came from is what counts
        if url.startswith("blob:"):
            way = {url.removeprefix("blob:")}
        else:
            way = self._way(urldefrag(url)[0])
        if not way:
            return "the way it came could not be followed"
        for address in way:
            if watched.forbidden(address) or not watched.allowed(address):
                parts = urlsplit(address)
                host = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}/"
                return (
                    f"it goes through {host}, which is not approved: ask for it by opening it "
                    "with santo_browser_open"
                )
        return ""

    def _will_begin(self, watched: _Watched, event: Any) -> None:
        guid = str(event["guid"])
        if self._lent:
            if self._returning:  # a page on its way to being closed: nothing is kept of it
                task = asyncio.ensure_future(self._cancel_unseen(watched, guid))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            return
        running = self._running[guid] = _Running()
        called = safe_name(str(event.get("suggestedFilename", "")))
        name = inert_name(called)
        record = _Record(name, called=called if name != called else "")
        self._records.append(record)
        first = not self._busy
        if first:
            self._busy = guid
        # A context of its own: this is no part of whatever call started the browser.
        task = asyncio.get_running_loop().create_task(
            self._take(watched, event, running, record, first), context=contextvars.Context()
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _cancel_unseen(self, watched: _Watched, guid: str) -> None:
        with contextlib.suppress(watched.error):
            await watched.cdp.send("Browser.cancelDownload", {"guid": guid})

    def _progress(self, event: Any) -> None:
        running = self._running.get(event["guid"])
        if running is None:
            return
        running.grew(int(event.get("totalBytes", 0)), int(event.get("receivedBytes", 0)))
        if event["state"] != "inProgress":
            running.gone.set()
            running.end(str(event["state"]))

    async def _take(
        self,
        watched: _Watched,
        event: Any,
        running: _Running,
        record: _Record,
        first: bool,
    ) -> None:
        guid, url = str(event["guid"]), str(event["url"])
        partial = self._partial / guid
        limit = _LIMIT.format(self.max_file // 2**20, self.max_folder // 2**20)
        try:
            why = "" if first else "one download at a time: another is still running"
            why = why or self._off_scope(watched, url)
            if not why and not await watched.source(str(event["frameId"])):
                why = "it did not come from a page in scope"
            if not why:
                why = self._no_room(running, record.name)
            if why:
                return await self._refuse(watched, guid, url, record, running, why)
            known = f' (the site called it "{record.called}")' if record.called else ""
            started = "a download started"
            self._say(watched, f'{started}: "{record.name}"{known}', started)
            running.grew(0, 0)  # it may have outgrown the limit already
            state = await running.outcome(self.stall_s)
            if state == "stalled":
                why = f"no progress for {self.stall_s:g} s: it was cancelled"
                return await self._refuse(watched, guid, url, record, running, why)
            if state == "by the agent":
                why = "cancelled by the agent"
                return await self._refuse(watched, guid, url, record, running, why)
            if state == "over":
                return await self._refuse(watched, guid, url, record, running, limit)
            if state != "completed":
                record.state, record.detail = "failed", "it was cancelled"
                return
            if partial.stat().st_size > running.limit:
                return await self._refuse(watched, guid, url, record, running, limit)
            if why := await self._confirmed(record, partial.stat().st_size, url):
                return await self._refuse(watched, guid, url, record, running, why)
            saved = await asyncio.to_thread(save_into, self._workspace(), record.name, partial)
            record.state, record.name = "saved", saved.name
            record.detail = f"{saved.size} bytes, sha256 {saved.sha256}, in {_FOLDER}/"
            self._audit(
                "browser.download",
                {
                    "url": _shown(url),
                    "name": saved.name,
                    "bytes": saved.size,
                    "sha256": saved.sha256,
                    "marked_from_internet": saved.marked,
                },
            )
        except OSError as error:
            record.state, record.detail = "failed", f"not saved: {error.strerror or error}"
        finally:
            partial.unlink(missing_ok=True)
            self._asking.set()
            self._running.pop(guid, None)
            if self._busy == guid:
                self._busy = ""

    async def _confirmed(self, record: _Record, size: int, url: str) -> str:
        """Why the file may not be written after all, if so."""
        if self._confirm is None:
            return ""
        path = _free(_folder(self._workspace()), record.name)
        host = urlsplit(url.removeprefix("blob:")).hostname or "data:"
        record.state = "waiting for the person"
        self._asking.clear()  # until what becomes of the file is known
        question = self._question = asyncio.ensure_future(self._confirm(path, size, host))
        try:
            await asyncio.wait({question})
        finally:
            self._question = None
            question.cancel()  # if this was given up on; nothing for one that ended
        record.state = "downloading"
        return "cancelled by the agent" if question.cancelled() else question.result()

    async def cancel(self) -> str:
        """Give up on the download that is running, or on asking about it."""
        if self._question is not None:
            self._question.cancel()
            await asyncio.wait(set(self._tasks), timeout=_CANCEL_S)
            return "the question was withdrawn: the file is not saved"
        running = self._running.get(self._busy)
        if running is None or running.ended.done():
            return "no download is running"
        running.end("by the agent")
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=_CANCEL_S)
        return "the download was cancelled"

    async def answered(self) -> None:
        """Return once no download waits for a person."""
        await self._asking.wait()

    def _no_room(self, running: _Running, name: str) -> str:
        try:
            folder = _folder(self._workspace())
        except OSError:
            return "the downloads folder of the workspace is a link or cannot be made"
        if self._denied(folder / name):
            return "the agent's rules do not let it write there"
        running.limit = min(self.max_file, self.max_folder - _used(folder))
        if running.limit <= 0:
            return _LIMIT.format(self.max_file // 2**20, self.max_folder // 2**20)
        return ""

    async def _refuse(
        self,
        watched: _Watched,
        guid: str,
        url: str,
        record: _Record,
        running: _Running,
        why: str,
    ) -> None:
        with contextlib.suppress(watched.error):  # it may have ended already
            await watched.cdp.send("Browser.cancelDownload", {"guid": guid})
        # Not before the browser let go, or it may write the file after it was removed.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(running.gone.wait(), _CANCEL_S)
        record.state, record.detail = "refused", why
        refused = "a download was refused"
        self._say(watched, f'{refused}, "{record.name}": {why}', refused)
        self._audit_refusal(
            {"url": _shown(url), "name": record.name, "bytes": running.size, "reason": why}
        )

    def _audit_refusal(self, payload: dict[str, Any]) -> None:
        loop = asyncio.get_running_loop()
        if loop.time() - self._since >= self.window_s:
            self._audit_left_out()
            self._since, self._refusals = loop.time(), 0
        self._refusals += 1
        if self._refusals <= _REFUSALS:
            self._audit("browser.download_refused", payload)
        elif self._count_due is None:
            self._count_due = loop.call_at(self._since + self.window_s, self._audit_left_out)

    def _audit_left_out(self) -> None:
        """One entry for those not audited one by one."""
        if self._count_due is None:
            return
        self._count_due.cancel()
        self._count_due = None
        more = self._refusals - _REFUSALS
        self._refusals = _REFUSALS  # counted: what follows in the same minute starts over
        self._audit("browser.download_refused", {"more_refused": more})

    def _say(self, watched: _Watched, what: str, bare: str) -> None:
        """``bare``: what is told on a sealed page, with nothing the site chose."""
        see = "; see santo_browser_downloads"
        watched.tell(what + see, bare + see)
