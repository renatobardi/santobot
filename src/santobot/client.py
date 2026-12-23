"""The commands that talk to a running ``santobot serve``, over ``/api/v1/`` on this machine.

Results go to stdout; progress and errors to stderr. Exit status: 0 done; 1 the task failed or was
cancelled, or the server would not do it now; 2 wrong usage or no server.
"""

from __future__ import annotations

import argparse
import contextlib
import hmac
import http.client
import io
import json
import secrets
import socket
import sys
import threading
import time
import unicodedata
import webbrowser
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from santobot import credential
from santobot.paths import santobot_home

POLL_S = 1.0
_TIMEOUT_S = 30  # for one request, however the answer trickles in
_MAX_ANSWER = 64 * 1024 * 1024  # far above any result
_FINAL = ("done", "failed", "cancelled")
_STATUS = {
    "queued": "na fila",
    "running": "em execução",
    "done": "concluído",
    "failed": "falhou",
    "cancelled": "cancelado",
}
_START = (
    "Inicie com `santobot serve --scripts` e tente de novo (com o mesmo SANTOBOT_HOME, se usar um)."
)
_NOT_RUNNING = (
    "O SantoBot não está rodando, ou foi iniciado sem `--scripts` (daqui não dá para saber "
    f"qual). {_START}"
)
Data = dict[str, Any]


class _Failed(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class _Api:
    credential: credential.Credential

    def __call__(self, method: str, path: str, body: Data | None = None) -> Data:
        # http.client, not urllib: no proxy of the environment ever sees the token.
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.credential.port, timeout=_TIMEOUT_S
        )
        headers = {"Authorization": f"Bearer {self.credential.token}"}
        with contextlib.closing(connection), self._greet(connection):
            try:
                data = None if body is None else json.dumps(body).encode()
                connection.request(method, f"/api/v1{path}", data, headers)
                response = connection.getresponse()
                raw = response.read(_MAX_ANSWER + 1)
                if len(raw) > _MAX_ANSWER:
                    raise ValueError("answer too large")
                text = raw.decode("utf-8", "replace")
                if response.status >= 400:
                    # 409 is "not now" and 500 is a failure: the request itself was fine.
                    raise _Failed(text, 1 if response.status in (409, 500) else 2)
                answer: Data = json.loads(text)
            except (OSError, http.client.HTTPException, ValueError) as exc:
                raise _Failed(f"O SantoBot parou de responder. {_START}") from exc
        return answer

    @contextlib.contextmanager
    def _greet(self, connection: http.client.HTTPConnection) -> Iterator[None]:
        """Make the other side prove it holds the token, before the token is sent to it.

        After a crash, any program may be listening on the old port. What is done inside the
        context shares the connection and the time limit.
        """
        nonce = secrets.token_hex(16)
        try:
            connection.connect()
        except OSError as exc:
            raise _Failed(_NOT_RUNNING) from exc
        # One connection only: a second one could reach somebody else.
        connection.auto_open = 0
        # The socket's own timeout is per read: an answer sent a byte at a time never meets it.
        deadline = threading.Timer(_TIMEOUT_S, _cut, [connection.sock])
        deadline.start()
        try:
            try:
                connection.request("GET", f"/api/v1/hello?nonce={nonce}")
                response = connection.getresponse()
                answer = response.read(65)  # a proof is 64 characters
            except (OSError, http.client.HTTPException) as exc:
                raise _Failed(_NOT_RUNNING) from exc
            expected = credential.proof(self.credential.token, nonce).encode()
            if response.status != 200 or not hmac.compare_digest(answer, expected):
                raise _Failed(_NOT_RUNNING)
            yield
        finally:
            deadline.cancel()


def _cut(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def _connect() -> _Api:
    home = santobot_home()
    try:
        return _Api(credential.read(home))
    except FileNotFoundError as exc:
        raise _Failed(_NOT_RUNNING) from exc
    except (OSError, ValueError) as exc:
        message = (
            f"Não foi possível ler a credencial em {home}: o SantoBot pode estar parado ou ter "
            f"sido iniciado sem `--scripts`. {_START}"
        )
        raise _Failed(message) from exc


def execute(args: argparse.Namespace) -> int:
    """Run the command chosen on the command line; ``args.call`` is one of those below."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")  # a Windows pipe may not draw every character
    try:
        code: int = args.call(_connect(), args)
    except _Failed as exc:
        _say(str(exc))
        return exc.code
    except KeyboardInterrupt:
        return 130
    return code


def agents(api: _Api, args: argparse.Namespace) -> int:
    answer = api("GET", "/agents")
    lines = []
    for agent in answer["agents"]:
        state = ["em execução" if agent["running"] else "livre"]
        if agent["paused"]:
            state = ["pausado", *(state if agent["running"] else [])]
        if agent["queued"]:
            state.append(f"{agent['queued']} na fila")
        if agent["approvals"]:
            state.append(f"{agent['approvals']} aguardando aprovação")
        lines.append(f"{agent['id']}  {_field(agent['name'])}  {' · '.join(state)}")
    return _show(args, answer, lines or ["Nenhum agente."])


def run(api: _Api, args: argparse.Namespace) -> int:
    prompt = args.request
    if prompt == "-":
        # The bytes, as UTF-8: the encoding Windows gives a pipe is another one.
        prompt = sys.stdin.buffer.read().decode("utf-8-sig", "replace").replace("\r\n", "\n")
    task = api("POST", "/tasks", {"agent": args.agent, "prompt": prompt})
    if not args.wait:
        return _show(args, task, [f"Pedido {task['id']} na fila."])
    try:
        task = _wait(api, task)
    except KeyboardInterrupt:
        _say(f"Parei de esperar. O pedido {task['id']} continua no SantoBot.")
        return 130
    if task["status"] != "done":
        why = (
            f"falhou: {_field(task['error'] or '')}" if task["status"] == "failed" else "cancelado."
        )
        _say(f"Pedido {task['id']} {why}")
    lines = [task["result"]] if task["result"] else []
    _show(args, task, lines)
    return 0 if task["status"] == "done" else 1


def _wait(api: _Api, task: Data) -> Data:
    number, said = task["id"], ""
    while task["status"] not in _FINAL:
        state = _STATUS[task["status"]]
        if task["waiting_approval"]:
            state = "aguardando aprovação no painel"
        elif task["status"] == "queued" and task["agent_paused"]:
            state = "na fila, e o agente está pausado"
        if state != said:
            _say(f"Pedido {number}: {state}")
            said = state
        time.sleep(POLL_S)
        task = api("GET", f"/tasks/{number}")
    return task


def status(api: _Api, args: argparse.Namespace) -> int:
    task = api("GET", f"/tasks/{args.task}")
    state = _STATUS[task["status"]]
    if task["waiting_approval"]:
        state += ", aguardando aprovação no painel"
    lines = [f"Pedido {task['id']} ({task['agent_id']}): {state}"]
    lines += [_field(task["error"])] if task["error"] else []
    lines += [task["result"]] if task["result"] else []
    _show(args, task, lines)
    return 1 if task["status"] in ("failed", "cancelled") else 0


def list_routines(api: _Api, args: argparse.Namespace) -> int:
    query = "" if args.agent is None else f"?{urlencode({'agent': args.agent})}"
    answer = api("GET", f"/routines{query}")
    lines = []
    for routine in answer["routines"]:
        when = f"{routine['schedule_kind']} {routine['schedule_expr']}".strip()
        state = "ativada" if routine["enabled"] else "desativada"
        parts = (str(routine["id"]), routine["agent_id"], routine["name"], when, state)
        lines.append("  ".join(map(_field, parts)))
    return _show(args, answer, lines or ["Nenhuma rotina."])


def run_routine(api: _Api, args: argparse.Namespace) -> int:
    answer = api("POST", f"/routines/{args.routine}/run", {})
    task = f": pedido {answer['task_id']}" if answer["task_id"] else ""
    return _show(args, answer, [f"Rotina {args.routine} disparada{task}."])


def ask_screen(api: _Api, args: argparse.Namespace) -> int:
    """Only opens the panel: a script captures nothing, the person presses the button there."""
    known = api("GET", "/agents")["agents"]
    found = [a for key in ("id", "name") for a in known if a[key] == args.agent]
    if not found:
        raise _Failed("Este agente não existe.")
    # No token in it: it only works in the browser that already holds the session.
    url = f"http://127.0.0.1:{api.credential.port}/agents/{found[0]['id']}?view=screen"
    opened = webbrowser.open(url)
    _show(args, {"url": url}, [url])
    if not opened:
        _say("Não foi possível abrir o navegador: abra o endereço no que já mostra o painel.")
    return 0 if opened else 1


def approvals(api: _Api, args: argparse.Namespace) -> int:
    answer = api("GET", "/approvals")
    lines = []
    for approval in answer["approvals"]:
        why = " · ".join(map(_field, filter(None, (approval["rule"], approval["reason"]))))
        title = _field(approval["title"])
        lines.append(f"{approval['id']}  {approval['agent_id']}  {title}")
        lines.append(f"   {why}")
    return _show(args, answer, lines or ["Nenhuma aprovação pendente."])


def _show(args: argparse.Namespace, data: Data, lines: list[str]) -> int:
    if args.json:
        print(json.dumps(data))  # ASCII: safe on any terminal and for any parser
    else:
        for line in lines:
            print(_printable(line))
    return 0


def _say(message: str) -> None:
    print(_printable(message), file=sys.stderr, flush=True)


def _printable(text: str) -> str:
    """Agents and web pages write some of this: nothing of theirs drives or reorders the terminal.

    Escaped: control and format characters and the line and paragraph separators.
    """
    return "".join(
        f"\\u{ord(c):04x}"
        if c not in "\n\t" and unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp")
        else c
        for c in text.replace("\r\n", "\n")
    )


def _field(text: str) -> str:
    """A value that has one line to itself: it may not start another, nor a column."""
    return _printable(text).replace("\n", "\\u000a").replace("\t", "\\u0009")
