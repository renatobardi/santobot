"""``santobot agents|run|status|routine|approvals`` against a real server."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import io
import json
import os
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from fakes.fake_provider import FakeDevin, FakeProvider
from santobot import cli, client, credential
from santobot.web import quiet
from web import CLI, Site, eventually
from web.test_server import start, stop

Run = Callable[..., Awaitable[tuple[int, str, str]]]


@pytest.fixture
def santobot(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Run:
    monkeypatch.setattr(client, "POLL_S", 0.01)

    def main(argv: list[str]) -> int:
        try:
            return cli.main(argv)
        except SystemExit as exc:  # argparse
            return int(str(exc.code))

    async def run(*argv: str) -> tuple[int, str, str]:
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        assert CLI not in out + err
        return code, out, err

    return run


@pytest.fixture
async def ana(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    site.core.create_agent("Ana")
    monkeypatch.setenv("SANTOBOT_HOME", str(site.core.home))
    credential.write(site.core.home, url=site.origin, token=CLI)


async def never(provider: FakeProvider, prompt: str) -> None:
    await asyncio.Event().wait()


async def pending(site: Site) -> None:
    await eventually(lambda: bool(site.devin.spawned and site.devin.last.prompts))


# --- each command --------------------------------------------------------------------------------


async def test_agents(site: Site, ana: None, santobot: Run) -> None:
    assert await santobot("agents") == (0, "ana  Ana  livre\n", "")
    site.devin.script = never
    site.core.send("ana", "um")
    site.core.send("ana", "dois")
    await pending(site)
    assert (await santobot("agents"))[1] == "ana  Ana  em execução · 1 na fila\n"
    site.core.supervisor.pause("ana")
    assert "pausado" in (await santobot("agents"))[1]
    code, out, _ = await santobot("agents", "--json")
    assert code == 0 and json.loads(out)["agents"][0]["queued"] == 1


async def test_agents_when_there_is_none(
    site: Site, santobot: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANTOBOT_HOME", str(site.core.home))
    credential.write(site.core.home, url=site.origin, token=CLI)
    assert await santobot("agents") == (0, "Nenhum agente.\n", "")


async def test_run_queues_and_returns_at_once(site: Site, ana: None, santobot: Run) -> None:
    site.devin.script = never
    assert await santobot("run", "ana", "faça isto") == (0, "Pedido 1 na fila.\n", "")
    (task,) = site.core.queue.list("ana")
    assert (task.source, task.prompt) == ("cli", "faça isto")
    code, out, _ = await santobot("run", "Ana", "outro", "--json")
    assert code == 0 and json.loads(out)["id"] == 2


async def test_run_wait_prints_the_result(site: Site, ana: None, santobot: Run) -> None:
    async def answer(provider: FakeProvider, prompt: str) -> None:
        await provider.say("pronto\nfim")

    site.devin.script = answer
    code, out, err = await santobot("run", "ana", "oi", "--wait")
    assert (code, out) == (0, "pronto\nfim\n")
    assert "Pedido 1" in err
    code, out, _ = await santobot("run", "ana", "oi", "--wait", "--json")
    data = json.loads(out)
    assert (code, data["status"], data["result"]) == (0, "done", "pronto\nfim")


async def test_run_wait_when_it_fails(site: Site, ana: None, santobot: Run) -> None:
    async def fail(provider: FakeProvider, prompt: str) -> None:
        raise RuntimeError("quebrou")

    site.devin.script = fail
    code, out, err = await santobot("run", "ana", "oi", "--wait")
    assert (code, out) == (1, "")
    assert "Pedido 1 falhou: quebrou" in err
    code, out, _ = await santobot("run", "ana", "oi", "--wait", "--json")
    assert (code, json.loads(out)["status"]) == (1, "failed")


async def test_run_wait_when_it_is_cancelled(site: Site, ana: None, santobot: Run) -> None:
    site.devin.script = never
    waiting = asyncio.create_task(santobot("run", "ana", "oi", "--wait"))
    await pending(site)
    await site.core.supervisor.cancel(1)
    code, out, err = await waiting
    assert (code, out) == (1, "")
    assert "Pedido 1 cancelado." in err


async def test_run_wait_says_why_it_is_stuck(site: Site, ana: None, santobot: Run) -> None:
    async def ask(provider: FakeProvider, prompt: str) -> None:
        await provider.permission("Exec(touch)", command="touch x")
        await provider.say("fim")

    site.devin.script = ask
    waiting = asyncio.create_task(santobot("run", "ana", "oi", "--wait"))
    await eventually(lambda: bool(site.core.approvals.pending()))
    await asyncio.sleep(0.1)  # a few polls, each seeing the same
    site.core.approvals.decide([1], approve=True)
    code, out, err = await waiting
    assert (code, out) == (0, "fim\n")
    assert err.count("aguardando aprovação no painel") == 1


async def test_run_wait_says_that_the_agent_is_paused(site: Site, ana: None, santobot: Run) -> None:
    site.core.supervisor.pause("ana")
    waiting = asyncio.create_task(santobot("run", "ana", "oi", "--wait"))
    await eventually(lambda: bool(site.core.queue.list("ana")))
    await asyncio.sleep(0.1)
    await site.core.supervisor.cancel(1)
    code, _, err = await waiting
    assert code == 1 and "o agente está pausado" in err


async def test_ctrl_c_stops_waiting_and_leaves_the_task(
    site: Site, ana: None, santobot: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    site.devin.script = never
    monkeypatch.setattr("time.sleep", interrupt)
    code, out, err = await santobot("run", "ana", "oi", "--wait")
    assert (code, out) == (130, "")
    assert "O pedido 1 continua" in err
    assert site.core.queue.get(1).status in ("queued", "running")


async def test_a_dash_reads_the_request_from_stdin(
    site: Site, ana: None, santobot: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.devin.script = never
    piped = "\ufefflinha um ç\nlinha dois\n".encode() + b"\xff"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(piped), encoding="cp1252"))
    assert (await santobot("run", "ana", "-"))[0] == 0
    assert site.core.queue.get(1).prompt == "linha um ç\nlinha dois\n\ufffd"


async def test_status(site: Site, ana: None, santobot: Run) -> None:
    site.core.send("ana", "oi")
    await eventually(lambda: site.core.queue.get(1).status == "done")
    assert await santobot("status", "1") == (0, "Pedido 1 (ana): concluído\nok\n", "")
    code, out, _ = await santobot("status", "1", "--json")
    assert (code, json.loads(out)["status"]) == (0, "done")
    assert await santobot("status", "9") == (2, "", "Este pedido não existe.\n")
    assert (await santobot("status", "abc"))[0] == 2


@pytest.mark.parametrize("flags", [(), ("--json",)])
async def test_status_of_a_task_that_did_not_get_there(
    site: Site, ana: None, santobot: Run, flags: tuple[str, ...]
) -> None:
    async def fail(provider: FakeProvider, prompt: str) -> None:
        raise RuntimeError("quebrou")

    site.devin.script = fail
    site.core.send("ana", "oi")
    await eventually(lambda: site.core.queue.get(1).status == "failed")
    code, out, _ = await santobot("status", "1", *flags)
    assert code == 1 and "quebrou" in out
    site.core.supervisor.pause("ana")
    site.core.send("ana", "outro")
    assert (await santobot("status", "2", *flags))[0] == 0  # still waiting
    await site.core.supervisor.cancel(2)
    assert (await santobot("status", "2", *flags))[0] == 1


async def test_a_one_off_routine_has_no_task_to_give(site: Site, ana: None, santobot: Run) -> None:
    site.core.routines.create(
        "ana", name="r", prompt="p", schedule_kind="interval", schedule_expr="1h", runner="print"
    )
    code, out, _ = await santobot("routine", "run", "1", "--json")
    assert (code, json.loads(out)) == (0, {"fired": True, "task_id": None})
    await eventually(lambda: site.core.routines.runs(1)[0].status == "failed")  # no Devin here
    assert await santobot("routine", "run", "1") == (0, "Rotina 1 disparada.\n", "")


async def test_routines(site: Site, ana: None, santobot: Run) -> None:
    assert await santobot("routine", "list") == (0, "Nenhuma rotina.\n", "")
    site.devin.script = never
    site.core.routines.create(
        "ana", name="resumo", prompt="resuma", schedule_kind="interval", schedule_expr="1h"
    )
    code, out, _ = await santobot("routine", "list", "ana")
    assert (code, out) == (0, "1  ana  resumo  interval 1h  ativada\n")
    code, out, _ = await santobot("routine", "list", "--json")
    assert json.loads(out)["routines"][0]["name"] == "resumo"
    assert await santobot("routine", "list", "bia") == (2, "", "Este agente não existe.\n")
    assert await santobot("routine", "run", "1") == (0, "Rotina 1 disparada: pedido 1.\n", "")
    code, out, err = await santobot("routine", "run", "1")
    assert (code, out) == (1, "") and "não foi disparada" in err
    assert (await santobot("routine", "run", "9"))[::2] == (2, "Esta rotina não existe.\n")
    assert len(site.core.queue.list("ana")) == 1


async def test_a_routine_that_fails_to_fire_is_not_a_success(
    site: Site, ana: None, santobot: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args: object, **options: object) -> None:
        raise OSError("disco cheio")

    site.core.routines.create(
        "ana", name="r", prompt="p", schedule_kind="interval", schedule_expr="1h"
    )
    monkeypatch.setattr(site.core.queue, "enqueue", full)
    for flags in ((), ("--json",)):
        code, out, err = await santobot("routine", "run", "1", *flags)
        assert (code, out) == (1, "")
        assert err == "A rotina falhou ao disparar: disco cheio\n"
    assert site.core.queue.list("ana") == []


async def test_ask_screen_opens_the_panel_and_captures_nothing(
    site: Site, ana: None, santobot: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
    grabbed: list[None] = []
    monkeypatch.setattr(site.core.screen, "grab", lambda: grabbed.append(None))
    address = f"{site.origin}/agents/ana?view=screen"  # no token: the session is the browser's
    for agent in ("ana", "Ana"):
        assert await santobot("ask-screen", agent) == (0, f"{address}\n", "")
    code, out, _ = await santobot("ask-screen", "ana", "--json")
    assert (code, json.loads(out)) == (0, {"url": address})
    assert opened == [address] * 3 and grabbed == []

    assert await santobot("ask-screen", "bia") == (2, "", "Este agente não existe.\n")
    assert len(opened) == 3
    monkeypatch.setattr("webbrowser.open", lambda url: False)
    code, out, err = await santobot("ask-screen", "ana")
    assert (code, out) == (1, f"{address}\n") and "navegador" in err


async def test_approvals(site: Site, ana: None, santobot: Run) -> None:
    assert await santobot("approvals") == (0, "Nenhuma aprovação pendente.\n", "")
    asking = asyncio.create_task(
        site.core.approvals.request(
            "ana", origin="tool", rule="Exec(ls)", title="ls -l", reason="Precisa."
        )
    )
    await eventually(lambda: bool(site.core.approvals.pending()))
    code, out, _ = await santobot("approvals")
    assert (code, out) == (0, "1  ana  ls -l\n   Exec(ls) · Precisa.\n")
    code, out, _ = await santobot("approvals", "--json")
    assert json.loads(out)["approvals"][0]["rule"] == "Exec(ls)"
    assert len(site.core.approvals.pending()) == 1
    asking.cancel()


@pytest.mark.parametrize(
    "argv", [["approve", "1"], ["approvals", "approve"], ["routine"], ["run", "ana"]]
)
async def test_usage_errors(santobot: Run, argv: list[str]) -> None:
    assert (await santobot(*argv))[0] == 2


async def test_the_server_refusing_is_said(site: Site, ana: None, santobot: Run) -> None:
    assert await santobot("run", "bia", "oi") == (2, "", "Este agente não existe.\n")
    assert (await santobot("run", "ana", " "))[0] == 2


async def test_right_after_synthetic_input_nothing_is_retried(
    site: Site, ana: None, santobot: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(quiet, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(site.core.computer, "last_input_at", lambda: 998.5)
    code, out, err = await santobot("run", "ana", "oi")
    assert (code, out) == (1, "") and "aguarde 4 s" in err
    assert site.core.queue.list("ana") == []


# --- what an agent wrote goes to a terminal ------------------------------------------------------


async def test_control_characters_do_not_reach_the_terminal(
    site: Site, ana: None, santobot: Run
) -> None:
    async def paint(provider: FakeProvider, prompt: str) -> None:
        await provider.say("a\x1b]0;x\x07b\x9b2J\r\n\tc")

    site.devin.script = paint
    _, out, _ = await santobot("run", "ana", "oi", "--wait")
    assert out == "a\\u001b]0;x\\u0007b\\u009b2J\n\tc\n"


async def test_a_field_cannot_forge_a_line(site: Site, ana: None, santobot: Run) -> None:
    forged = "ls\n99  root  approved\tx"
    asking = asyncio.create_task(
        site.core.approvals.request(
            "ana", origin="tool", rule=forged, title=forged, reason="a\u2028b\u202ec"
        )
    )
    await eventually(lambda: bool(site.core.approvals.pending()))
    shown = "ls\\u000a99  root  approved\\u0009x"
    expected = f"1  ana  {shown}\n   {shown} · a\\u2028b\\u202ec\n"
    assert (await santobot("approvals"))[1] == expected
    out = (await santobot("approvals", "--json"))[1]
    assert "\u202e" not in out and "\u2028" not in out and out.count("\n") == 1
    assert json.loads(out)["approvals"][0]["title"] == forged
    asking.cancel()
    site.devin.script = never
    name = "r\n7  ana  outra  interval 1h  ativada"
    site.core.routines.create(
        "ana", name=name, prompt="p", schedule_kind="interval", schedule_expr="1h"
    )
    assert (await santobot("routine", "list"))[1].count("\n") == 1


async def test_an_error_stays_on_its_line_and_a_result_keeps_its_lines(
    site: Site, ana: None, santobot: Run
) -> None:
    async def fail(provider: FakeProvider, prompt: str) -> None:
        raise RuntimeError("quebrou\nPedido 9 (ana): concluído")

    site.devin.script = fail
    _, _, err = await santobot("run", "ana", "oi", "--wait")
    assert "Pedido 1 falhou: quebrou\\u000aPedido 9" in err
    assert "quebrou\\u000aPedido 9" in (await santobot("status", "1"))[1]

    async def answer(provider: FakeProvider, prompt: str) -> None:
        await provider.say("um\ndois\u202e\u2029")

    site.devin.script = answer
    assert (await santobot("run", "ana", "oi", "--wait"))[1] == "um\ndois\\u202e\\u2029\n"


async def test_a_terminal_that_cannot_draw_a_character(
    site: Site, ana: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def answer(provider: FakeProvider, prompt: str) -> None:
        await provider.say("feito ✅")

    site.devin.script = answer
    monkeypatch.setattr(client, "POLL_S", 0.01)
    written = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(written, encoding="cp1252"))
    assert await asyncio.to_thread(cli.main, ["run", "ana", "oi", "--wait"]) == 0
    sys.stdout.flush()
    assert written.getvalue().splitlines() == [b"feito ?"]


# --- no server, or no usable credential ----------------------------------------------------------


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


COMMANDS = (
    ("agents",),
    ("run", "ana", "oi", "--wait"),
    ("status", "1"),
    ("routine", "list"),
    ("routine", "run", "1"),
    ("approvals",),
)


async def assert_says_how_to_start(santobot: Run, *said: str) -> None:
    for argv in COMMANDS:
        code, out, err = await santobot(*argv)
        assert (code, out) == (2, ""), argv
        for text in ("santobot serve --scripts", "sem `--scripts`", *said):
            assert text in err, argv


async def test_no_server(tmp_path: Path, santobot: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANTOBOT_HOME", str(tmp_path / "nada"))
    await assert_says_how_to_start(santobot, "não está rodando")
    assert not (tmp_path / "nada").exists()


async def test_a_stale_credential(
    tmp_path: Path, santobot: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANTOBOT_HOME", str(tmp_path))
    credential.write(tmp_path, url=f"http://127.0.0.1:{free_port()}", token=CLI)
    await assert_says_how_to_start(santobot, "não está rodando")


async def test_a_credential_of_an_earlier_run(site: Site, ana: None, santobot: Run) -> None:
    credential.write(site.core.home, url=site.origin, token="of-an-earlier-run")
    await assert_says_how_to_start(santobot, "não está rodando")
    assert site.core.queue.list("ana") == []


@pytest.mark.parametrize(
    "content",
    [
        "",
        "[]",
        '{"url": 1, "token": "x"}',
        '{"url": "http://127.0.0.1:1", "token": ""}',
        '{"url": "http://evil.example:80", "token": "x"}',
    ],
)
async def test_a_credential_that_makes_no_sense(
    tmp_path: Path, santobot: Run, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    monkeypatch.setenv("SANTOBOT_HOME", str(tmp_path))
    (tmp_path / "cli.json").write_text(content, encoding="utf-8")
    await assert_says_how_to_start(santobot, "Não foi possível ler")


async def test_a_credential_of_another_user(
    tmp_path: Path, santobot: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(path: Path, *args: object, **options: object) -> str:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setenv("SANTOBOT_HOME", str(tmp_path))
    credential.write(tmp_path, url="http://127.0.0.1:1", token=CLI)
    monkeypatch.setattr(Path, "read_text", refuse)
    await assert_says_how_to_start(santobot, "Não foi possível ler")


class Impostor(ThreadingHTTPServer):
    """Another program that took the port of a SantoBot that died."""

    def __init__(self, answer: Callable[[str], tuple[int, bytes]]) -> None:
        self.seen: list[tuple[str, str, str | None]] = []
        seen = self.seen

        class Handler(BaseHTTPRequestHandler):  # HTTP/1.0: it closes after each answer
            def do_GET(self) -> None:
                seen.append((self.command, self.path, self.headers["Authorization"]))
                status, body = answer(self.path.partition("nonce=")[2])
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_GET

            def log_message(self, format: str, *args: object) -> None:
                pass

        super().__init__(("127.0.0.1", 0), Handler)


@contextlib.contextmanager
def impostor(
    home: Path, answer: Callable[[str], tuple[int, bytes]]
) -> Iterator[list[tuple[str, str, str | None]]]:
    with Impostor(answer) as other:
        thread = threading.Thread(target=other.serve_forever, args=(0.01,))
        thread.start()
        try:
            credential.write(home, url=f"http://127.0.0.1:{other.server_port}", token=CLI)
            yield other.seen
        finally:
            other.shutdown()
            thread.join()


@pytest.mark.parametrize(
    "answer",
    [
        (200, b"0" * 64),
        (200, b""),
        (200, "é".encode() * 40),
        (200, b'{"id": 1, "status": "done", "agents": []}'),
        (404, b"nao"),
        (401, b"nao"),
    ],
)
async def test_an_impostor_never_gets_the_token(
    tmp_path: Path, santobot: Run, monkeypatch: pytest.MonkeyPatch, answer: tuple[int, bytes]
) -> None:
    monkeypatch.setenv("SANTOBOT_HOME", str(tmp_path))
    with impostor(tmp_path, lambda nonce: answer) as seen:
        await assert_says_how_to_start(santobot, "não está rodando")
    assert len(seen) == len(COMMANDS)
    assert {(method, path.partition("?")[0], sent) for method, path, sent in seen} == {
        ("GET", "/api/v1/hello", None)
    }
    assert len({path for _, path, _ in seen}) == len(COMMANDS)  # a fresh nonce each time


async def test_the_token_follows_only_on_the_connection_that_proved_itself(
    tmp_path: Path, santobot: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever answers the next connection may be another program."""

    def proven(nonce: str) -> tuple[int, bytes]:
        return 200, hmac.new(CLI.encode(), nonce.encode(), "sha256").hexdigest().encode()

    monkeypatch.setenv("SANTOBOT_HOME", str(tmp_path))
    with impostor(tmp_path, proven) as seen:  # it closes after the proof
        code, out, err = await santobot("run", "ana", "oi")
    assert (code, out) == (2, "") and "santobot serve --scripts" in err
    assert [sent for _, _, sent in seen] == [None]


def proof(nonce: str) -> bytes:
    return hmac.new(CLI.encode(), nonce.encode(), "sha256").hexdigest().encode()


@contextlib.contextmanager
def trickler(home: Path, head: bytes) -> Iterator[None]:
    """Sends ``head`` at once and then a byte now and then, so that no single read times out."""
    listening = socket.create_server(("127.0.0.1", 0))
    stop_ = threading.Event()

    def answer() -> None:
        with contextlib.suppress(OSError), listening.accept()[0] as peer:
            peer.recv(4096)
            peer.sendall(head)
            for _ in range(100):
                if stop_.wait(0.05):
                    break
                peer.sendall(b"a")

    thread = threading.Thread(target=answer)
    thread.start()
    try:
        url = f"http://127.0.0.1:{listening.getsockname()[1]}"
        credential.write(home, url=url, token=CLI)
        yield
    finally:
        stop_.set()
        listening.close()
        thread.join()


@pytest.mark.parametrize(
    "head",
    [b"HTTP/1.1 200 OK\r\nContent-Length: 64\r\n\r\n", b"HTTP/1.1 200 OK\r\nX-Slow: "],
)
async def test_a_slow_answer_does_not_hold_the_script(
    tmp_path: Path, santobot: Run, monkeypatch: pytest.MonkeyPatch, head: bytes
) -> None:
    monkeypatch.setenv("SANTOBOT_HOME", str(tmp_path))
    monkeypatch.setattr(client, "_TIMEOUT_S", 0.3)
    with trickler(tmp_path, head):
        async with asyncio.timeout(2):
            code, _, err = await santobot("agents")
    assert code == 2 and "santobot serve --scripts" in err


async def test_an_endless_answer_is_not_read(
    tmp_path: Path, santobot: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even from whoever proved it holds the token."""
    body = b'{"agents": []' + b" " * 2000 + b"}"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            nonce = self.path.partition("nonce=")[2]
            sent = proof(nonce) if nonce else body
            self.send_response(200)
            self.send_header("Content-Length", str(len(sent)))
            self.end_headers()
            self.wfile.write(sent)

        def log_message(self, format: str, *args: object) -> None:
            pass

    monkeypatch.setenv("SANTOBOT_HOME", str(tmp_path))
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            credential.write(tmp_path, url=url, token=CLI)
            assert (await santobot("agents"))[0] == 0
            monkeypatch.setattr(client, "_MAX_ANSWER", 1000, raising=False)
            code, out, err = await santobot("agents")
        finally:
            server.shutdown()
            thread.join()
    assert (code, out) == (2, "") and "parou de responder" in err


async def test_the_real_server_and_no_proxy(
    tmp_path: Path, santobot: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The credential that ``serve`` itself writes, on a machine with a proxy configured."""
    for name in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{free_port()}")
    home = tmp_path / "home"
    monkeypatch.setenv("SANTOBOT_HOME", str(home))
    task, _ = await start(home, provider_factory=FakeDevin().factory, scripts=True)
    assert await santobot("agents") == (0, "Nenhum agente.\n", "")
    await stop(task)
    assert "não está rodando" in (await santobot("agents"))[2]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_the_real_commands_as_processes(tmp_path: Path) -> None:
    """With no agent there is nothing that could start a Devin."""
    home = tmp_path / "home"
    env = {**os.environ, "SANTOBOT_HOME": str(home), "PYTHONUNBUFFERED": "1"}
    command = [sys.executable, "-m", "santobot"]
    serving = subprocess.Popen(
        [*command, "serve", "--scripts", "--port", "0"], stdout=subprocess.PIPE, text=True, env=env
    )
    try:
        assert serving.stdout is not None
        assert serving.stdout.readline().startswith("SantoBot em ")
        assert "Ctrl-C" in serving.stdout.readline()
        assert "em seu nome" in serving.stdout.readline()
        listed = subprocess.run(
            [*command, "agents"], capture_output=True, text=True, env=env, timeout=30
        )
        assert (listed.returncode, listed.stdout) == (0, "Nenhum agente.\n")
        serving.send_signal(signal.SIGINT)
        serving.wait(timeout=20)
    finally:
        serving.kill()
        serving.wait()
    gone = subprocess.run([*command, "agents"], capture_output=True, text=True, env=env, timeout=30)
    assert gone.returncode == 2 and "santobot serve --scripts" in gone.stderr
    assert not (home / "cli.json").exists()


async def test_a_server_started_without_the_flag(
    tmp_path: Path, santobot: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("SANTOBOT_HOME", str(home))
    task, _ = await start(home, provider_factory=FakeDevin().factory)
    await assert_says_how_to_start(santobot, "não está rodando")
    await stop(task)
