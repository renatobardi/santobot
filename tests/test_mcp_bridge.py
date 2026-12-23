from __future__ import annotations

import io
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.client import HTTPMessage, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import santobot
from santobot.mcp_bridge import Bridge

TOKEN = "tok-SENTINEL-123"
BASE = "http://127.0.0.1:5000"
SRC = str(Path(santobot.__file__).parents[1])
TOOLS = [{"name": "santo_echo", "description": "Echo.", "inputSchema": {"type": "object"}}]


def rpc(method: str, params: Any = None, msg_id: Any = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


class FakeOpener:
    def __init__(self, outcome: Any = None) -> None:
        self.outcome = outcome
        self.calls: list[tuple[urllib.request.Request, float]] = []

    def open(self, request: urllib.request.Request, timeout: float) -> io.BytesIO:
        self.calls.append((request, timeout))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        if isinstance(self.outcome, bytes):
            return io.BytesIO(self.outcome)
        return io.BytesIO(json.dumps(self.outcome).encode())


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(BASE, code, "x", HTTPMessage(), None)


def handle(message: dict[str, Any], outcome: Any = None) -> dict[str, Any]:
    response = Bridge(BASE, TOKEN, opener=FakeOpener(outcome)).handle(message)
    assert response is not None
    return response


@pytest.mark.parametrize("version", ["2024-11-05", "2025-03-26", "2025-06-18"])
def test_initialize_echoes_supported_version(version: str) -> None:
    assert handle(rpc("initialize", {"protocolVersion": version})) == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "santobot", "version": santobot.__version__},
        },
    }


@pytest.mark.parametrize("params", [None, {}, {"protocolVersion": "1999-01-01"}, []])
def test_initialize_falls_back_to_latest_version(params: Any) -> None:
    assert handle(rpc("initialize", params))["result"]["protocolVersion"] == "2025-06-18"


@pytest.mark.parametrize(
    "method", ["notifications/initialized", "notifications/cancelled", "tools/call"]
)
def test_notifications_are_ignored(method: str) -> None:
    opener = FakeOpener()
    message = {"jsonrpc": "2.0", "method": method, "params": {"name": "santo_echo"}}
    assert Bridge(BASE, TOKEN, opener=opener).handle(message) is None
    assert opener.calls == []


def test_client_response_is_ignored() -> None:
    assert Bridge(BASE, TOKEN).handle({"jsonrpc": "2.0", "id": 7, "result": {}}) is None


def test_request_without_method_is_invalid() -> None:
    assert handle({"jsonrpc": "2.0", "id": 7})["error"]["code"] == -32600


def test_ping() -> None:
    assert handle(rpc("ping", msg_id="p")) == {"jsonrpc": "2.0", "id": "p", "result": {}}


def test_unknown_method() -> None:
    assert handle(rpc("resources/list"))["error"]["code"] == -32601


def test_tools_list_forwards_to_core() -> None:
    opener = FakeOpener({"tools": TOOLS})
    response = Bridge(BASE + "/", TOKEN, opener=opener).handle(rpc("tools/list"))
    assert response == {"jsonrpc": "2.0", "id": 1, "result": {"tools": TOOLS}}
    [(request, timeout)] = opener.calls
    assert (request.get_method(), request.full_url) == ("GET", f"{BASE}/bridge/tools")
    assert request.get_header("Authorization") == f"Bearer {TOKEN}"
    assert timeout == 10


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (http_error(401), "bridge not authorised"),
        (http_error(500), "santobot core unavailable"),
        (urllib.error.URLError("refused"), "santobot core unavailable"),
        (b"<html>", "santobot core unavailable"),
        ({"tools": "no"}, "santobot core unavailable"),
        ([], "santobot core unavailable"),
    ],
)
def test_tools_list_failure_is_jsonrpc_error(outcome: Any, message: str) -> None:
    assert handle(rpc("tools/list"), outcome)["error"] == {"code": -32603, "message": message}


def test_tools_call_forwards_to_core() -> None:
    opener = FakeOpener({"text": "olá", "is_error": False})
    params = {"name": "santo_echo", "arguments": {"a": 1}}
    response = Bridge(BASE, TOKEN, opener=opener).handle(rpc("tools/call", params))
    assert response == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": "olá"}], "isError": False},
    }
    [(request, timeout)] = opener.calls
    assert request.get_method() == "POST"
    assert request.full_url == f"{BASE}/bridge/tools/santo_echo"
    assert request.get_header("Authorization") == f"Bearer {TOKEN}"
    assert request.get_header("Content-type") == "application/json"
    assert isinstance(request.data, bytes)
    assert json.loads(request.data) == {"arguments": {"a": 1}}
    assert timeout == 3600


def test_the_answer_for_a_text_result_is_byte_for_byte_what_it_was() -> None:
    response = handle(rpc("tools/call", {"name": "santo_echo"}), {"text": "ok", "is_error": False})
    assert json.dumps(response) == (
        '{"jsonrpc": "2.0", "id": 1, "result": '
        '{"content": [{"type": "text", "text": "ok"}], "isError": false}}'
    )


def test_images_are_answered_as_mcp_image_content() -> None:
    reply = {"text": "saved", "is_error": False, "images": ["iVBORw0KGgoA", "iVBORw0KGgoB"]}
    response = handle(rpc("tools/call", {"name": "santo_echo"}), reply)
    assert response["result"] == {
        "content": [
            {"type": "text", "text": "saved"},
            {"type": "image", "data": "iVBORw0KGgoA", "mimeType": "image/png"},
            {"type": "image", "data": "iVBORw0KGgoB", "mimeType": "image/png"},
        ],
        "isError": False,
    }


@pytest.mark.parametrize("images", ["iVBOR", [1], None, {}])
def test_malformed_images_from_the_core_are_an_error_result(images: Any) -> None:
    reply = {"text": "saved", "is_error": False, "images": images}
    response = handle(rpc("tools/call", {"name": "santo_echo"}), reply)
    assert response["result"] == {
        "content": [{"type": "text", "text": "santobot core unavailable"}],
        "isError": True,
    }


def test_tools_call_without_arguments_sends_empty_object() -> None:
    opener = FakeOpener({"text": "ok", "is_error": False})
    Bridge(BASE, TOKEN, opener=opener).handle(rpc("tools/call", {"name": "santo_echo"}))
    assert opener.calls[0][0].data == b'{"arguments": {}}'


@pytest.mark.parametrize(
    ("outcome", "text"),
    [
        ({"text": "boom", "is_error": True}, "boom"),
        (http_error(401), "bridge not authorised"),
        (http_error(403), "bridge not authorised"),
        (http_error(404), "santobot core unavailable"),
        (urllib.error.URLError("refused"), "santobot core unavailable"),
        (TimeoutError(), "santobot core unavailable"),
        (ConnectionResetError(), "santobot core unavailable"),
        (IncompleteRead(b""), "santobot core unavailable"),
        (ValueError(f"Invalid header value {TOKEN}"), "santobot core unavailable"),
        (b"not json", "santobot core unavailable"),
        (b"\xff", "santobot core unavailable"),
        ({"text": 1, "is_error": False}, "santobot core unavailable"),
        ({"text": "x"}, "santobot core unavailable"),
    ],
)
def test_tools_call_error_results(outcome: Any, text: str) -> None:
    response = handle(rpc("tools/call", {"name": "santo_echo", "arguments": {}}), outcome)
    assert response["result"] == {"content": [{"type": "text", "text": text}], "isError": True}


@pytest.mark.parametrize(
    "params",
    [
        None,
        [],
        {},
        {"name": 3},
        {"name": ""},
        {"name": "../x"},
        {"name": "santo_a/b"},
        {"name": "santo_a?x=1"},
        {"name": "santo_%2e"},
        {"name": "Santo"},
        {"name": "santo_a\n"},
        {"name": "santo_echo", "arguments": []},
        {"name": "santo_echo", "arguments": None},
    ],
)
def test_tools_call_invalid_params(params: Any) -> None:
    opener = FakeOpener()
    response = Bridge(BASE, TOKEN, opener=opener).handle(rpc("tools/call", params))
    assert response is not None
    assert response["error"]["code"] == -32602
    assert opener.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:1",
        "http://evil.example:80",
        "http://127.0.0.1@evil.example/",
        "http://user@127.0.0.1:1",
        "http://127.0.0.1.evil.example:1",
        "http://127.0.0.1:1@evil.example",
        "http://127.0.0.1:1/path",
        "http://127.0.0.1:1?q=1",
        "http://127.0.0.1\\@evil.example",
        "http://[::1]:1",
        "https://127.0.0.1:1",
        "file://127.0.0.1/etc/passwd",
        "127.0.0.1:1",
        "",
    ],
)
def test_bridge_rejects_non_loopback_url(url: str) -> None:
    with pytest.raises(ValueError):
        Bridge(url, TOKEN)


# --- integration: real HTTP server + real subprocess ---------------------------------


GATHER = 20
BIG = 100_000  # larger than a pipe buffer, so unlocked writes could interleave


@dataclass
class Core:
    url: str = ""
    status: int = 200
    requests: list[tuple[str, str, str | None, Any]] = field(default_factory=list)
    # santo_slow blocks until release[k] is set; santo_gather until GATHER calls are in flight.
    release: dict[str, threading.Event] = field(
        default_factory=lambda: {"a": threading.Event(), "b": threading.Event()}
    )
    entered: threading.Semaphore = field(default_factory=lambda: threading.Semaphore(0))
    gather: threading.Barrier = field(default_factory=lambda: threading.Barrier(GATHER, timeout=3))


def serve(core: Core) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def reply(self, body: Any) -> None:
            length = int(self.headers.get("Content-Length", 0))
            received = json.loads(self.rfile.read(length)) if length else None
            auth = self.headers.get("Authorization")
            core.requests.append((self.command, self.path, auth, received))
            if self.path.endswith("santo_slow"):
                key = received["arguments"]["k"]
                core.entered.release()
                core.release[key].wait(10)
                body = {"text": key, "is_error": False}
            elif self.path.endswith("santo_gather"):
                core.gather.wait()
                k = received["arguments"]["k"]
                body = {"text": str(k) * BIG, "is_error": False}
            data = json.dumps(body).encode()
            self.send_response(core.status)
            if core.status == 302:
                self.send_header("Location", f"{core.url}/elsewhere")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            self.reply({"tools": TOOLS})

        def do_POST(self) -> None:
            failed = self.path.endswith("santo_fail")
            self.reply({"text": "nope" if failed else "done", "is_error": failed})

    class Server(ThreadingHTTPServer):
        request_queue_size = 64

    server = Server(("127.0.0.1", 0), Handler)
    core.url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    return server


@pytest.fixture
def core() -> Iterator[Core]:
    state = Core()
    server = serve(state)
    yield state
    for event in state.release.values():
        event.set()
    server.shutdown()
    server.server_close()


def bridge_env(url: str | None, token: str | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("SANTOBOT_")}
    env["PYTHONPATH"] = SRC
    # A proxy from the environment must never see loopback traffic or the token.
    env["HTTP_PROXY"] = env["http_proxy"] = "http://127.0.0.1:9"
    env.pop("NO_PROXY", None)
    env.pop("no_proxy", None)
    if url is not None:
        env["SANTOBOT_BRIDGE_URL"] = url
    if token is not None:
        env["SANTOBOT_BRIDGE_TOKEN"] = token
    return env


class Session:
    """A live bridge subprocess. Every stdout line must be one whole JSON-RPC message."""

    def __init__(self, url: str | None, token: str | None = TOKEN) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "santobot.mcp_bridge"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=bridge_env(url, token),
        )
        self.lines: queue.Queue[bytes] = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.put(line)

    def send(self, *messages: Any) -> None:
        assert self.proc.stdin is not None
        for message in messages:
            data = message if isinstance(message, bytes) else json.dumps(message).encode()
            self.proc.stdin.write(data + b"\n")
        self.proc.stdin.flush()

    def recv(self, timeout: float = 3) -> Any:
        return self.parse(self.lines.get(timeout=timeout))

    def parse(self, line: bytes) -> Any:
        assert TOKEN.encode() not in line
        response = json.loads(line)
        assert response["jsonrpc"] == "2.0" and "id" in response
        return response

    def close(self, timeout: float = 3) -> tuple[int, list[Any], str]:
        """EOF on stdin; returns exit code, unread responses and stderr."""
        assert self.proc.stdin is not None and self.proc.stderr is not None
        self.proc.stdin.close()
        code = self.proc.wait(timeout=timeout)
        self.reader.join(timeout)
        stderr = self.proc.stderr.read().decode()
        assert TOKEN not in stderr
        rest = []
        while not self.lines.empty():
            rest.append(self.parse(self.lines.get()))
        return code, rest, stderr

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc: object) -> None:
        self.proc.kill()
        self.proc.wait()


def run_bridge(
    url: str | None, lines: list[Any], expect: int, token: str | None = TOKEN
) -> tuple[int, list[Any], str]:
    with Session(url, token) as session:
        if lines:
            session.send(*lines)
        responses = [session.recv() for _ in range(expect)]
        code, rest, stderr = session.close()
    return code, responses + rest, stderr


def call(name: str, msg_id: int) -> dict[str, Any]:
    return rpc("tools/call", {"name": name, "arguments": {"q": "é"}}, msg_id)


def test_session_over_stdio(core: Core) -> None:
    code, responses, _ = run_bridge(
        core.url,
        [
            rpc("initialize", {"protocolVersion": "2025-03-26"}, 1),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            rpc("tools/list", msg_id=2),
            call("santo_echo", 3),
            call("santo_fail", 4),
            b"{oops",
            b"",
            b"\xff",
            b"[1]",
            b"[" * 100_000,
            rpc("nope", msg_id=5),
            call("../secrets", 6),
        ],
        expect=10,
    )
    assert code == 0
    assert len(responses) == 10
    inline = [r["id"] for r in responses if r["id"] not in (3, 4, 6)]
    assert inline == [1, 2, None, None, None, None, 5]
    responses.sort(key=lambda r: (r["id"] is None, r["id"] or 0))
    assert responses[0]["result"]["protocolVersion"] == "2025-03-26"
    assert responses[1]["result"] == {"tools": TOOLS}
    assert responses[2]["result"] == {
        "content": [{"type": "text", "text": "done"}],
        "isError": False,
    }
    assert responses[3]["result"] == {
        "content": [{"type": "text", "text": "nope"}],
        "isError": True,
    }
    errors = [r["error"]["code"] for r in responses[4:]]
    assert errors == [-32601, -32602, -32700, -32700, -32600, -32700]
    bearer = f"Bearer {TOKEN}"
    assert sorted(core.requests, key=lambda r: r[1]) == [
        ("GET", "/bridge/tools", bearer, None),
        ("POST", "/bridge/tools/santo_echo", bearer, {"arguments": {"q": "é"}}),
        ("POST", "/bridge/tools/santo_fail", bearer, {"arguments": {"q": "é"}}),
    ]


def test_unauthorised(core: Core) -> None:
    core.status = 401
    code, [response], _ = run_bridge(core.url, [call("santo_echo", 1)], expect=1)
    assert code == 0
    assert response["result"]["isError"] is True
    assert response["result"]["content"][0]["text"] == "bridge not authorised"


def test_redirect_is_not_followed(core: Core) -> None:
    core.status = 302
    _, [response], _ = run_bridge(core.url, [rpc("tools/list")], expect=1)
    assert response["error"]["code"] == -32603
    assert [request[1] for request in core.requests] == ["/bridge/tools"]


def test_core_down() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    code, responses, _ = run_bridge(
        f"http://127.0.0.1:{port}", [call("santo_echo", 1), rpc("ping", msg_id=2)], expect=2
    )
    assert code == 0
    responses.sort(key=lambda r: r["id"])
    assert responses[0]["result"]["isError"] is True
    assert responses[1]["result"] == {}


@pytest.mark.parametrize(
    ("url", "token"),
    [
        (None, TOKEN),
        ("http://127.0.0.1:1", None),
        ("http://127.0.0.1:1", ""),
        ("http://localhost:1", TOKEN),
        ("http://evil.example:80", TOKEN),
        ("http://127.0.0.1@evil.example/", TOKEN),
    ],
)
def test_env_validation(url: str | None, token: str | None) -> None:
    code, responses, stderr = run_bridge(url, [], expect=0, token=token)
    assert code == 2
    assert responses == []
    assert len(stderr.strip().splitlines()) == 1


def slow(key: str, msg_id: int) -> dict[str, Any]:
    return rpc("tools/call", {"name": "santo_slow", "arguments": {"k": key}}, msg_id)


def text_of(response: Any) -> str:
    text: str = response["result"]["content"][0]["text"]
    return text


def test_ping_is_answered_while_a_call_blocks(core: Core) -> None:
    with Session(core.url) as session:
        session.send(slow("a", 1), rpc("ping", msg_id=2))
        assert session.recv() == {"jsonrpc": "2.0", "id": 2, "result": {}}
        core.release["a"].set()
        response = session.recv()
        assert (response["id"], text_of(response)) == (1, "a")
        assert session.close()[0] == 0


def test_slow_calls_run_concurrently(core: Core) -> None:
    with Session(core.url) as session:
        session.send(slow("a", 1), slow("b", 2))
        assert core.entered.acquire(timeout=3) and core.entered.acquire(timeout=3)
        for key, msg_id in (("b", 2), ("a", 1)):  # finish in reverse order
            core.release[key].set()
            response = session.recv()
            assert (response["id"], text_of(response)) == (msg_id, key)


def test_eof_exits_promptly_and_drops_calls_in_flight(core: Core) -> None:
    with Session(core.url) as session:
        session.send(slow("a", 1), slow("b", 2))
        assert core.entered.acquire(timeout=3) and core.entered.acquire(timeout=3)
        assert session.close(timeout=2) == (0, [], "")


def test_concurrent_responses_are_never_interleaved(core: Core) -> None:
    calls = [
        rpc("tools/call", {"name": "santo_gather", "arguments": {"k": k}}, 100 + k)
        for k in range(GATHER)
    ]
    with Session(core.url) as session:
        session.send(*calls)
        responses = [session.recv(timeout=10) for _ in calls]  # recv parses each whole line
        assert session.close() == (0, [], "")
    assert sorted(r["id"] for r in responses) == list(range(100, 100 + GATHER))
    assert all(text_of(r) == str(r["id"] - 100) * BIG for r in responses)
