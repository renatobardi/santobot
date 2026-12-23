"""Who may talk to the local server. Everything passes here before any route is looked up.

Other sites open in the user's browser, other programs on the machine and the browser that an
agent drives can all reach 127.0.0.1. Only the first browser to open the link printed in the
terminal gets in, and only our own pages may read or change anything. The MCP bridge has its own
tokens, valid under ``/bridge/`` and nowhere else; so does the CLI, under ``/api/v1/``, where no
session counts and which is closed unless the person asked for scripts. A webhook
(``POST /hooks/<id>``) needs no session: its route checks the routine's own token, and no web page
may call it.

The session cookie proves little: browsers send it to every port of this machine, so a server
started by an agent may hold it. What it cannot hold is the CSRF token, which leaves here once,
in the fragment of the launch redirect, and which app.js keeps in storage bound to our port.
Without it every address answers with the same empty page.
"""

from __future__ import annotations

import hmac
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

COOKIE = "santobot_session"
MAX_BODY = 1024 * 1024
MAX_HOOK_BODY = 16 * 1024
_HOOK = re.compile("/hooks/[^/]+")
_SAFE_METHODS = ("GET", "HEAD")
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

_log = logging.getLogger(__name__)


def _is_public_file(path: str) -> bool:
    """Assets, and the icon browsers ask for by themselves on pages that name none."""
    return path.startswith("/static/") or path == "/favicon.ico"


def _secret() -> str:
    return secrets.token_urlsafe(32)


@dataclass(frozen=True)
class Keys:
    """The secrets of one run of the server. They only ever live in memory."""

    launch: str = field(default_factory=_secret)  # in the printed link; works once
    session: str = field(default_factory=_secret)  # in the cookie
    csrf: str = field(default_factory=_secret)  # in app.js's storage, sent as a header
    cli: str = field(default_factory=_secret)  # in the credential file, for the CLI


class _TooLarge(Exception):
    pass


class Guard:
    """ASGI middleware with every access rule of the server, in one place."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        keys: Keys,
        port: int,
        scripts: bool,
        agent_for: Callable[[str], str | None],
        unauthorized: Callable[[Request], Response],
        shell: Callable[[Request], Response],
    ) -> None:
        self._app = app
        self._keys = keys
        self._launched = False
        self._scripts = scripts  # off: ``/api/v1/`` is closed to every token
        self._hosts = (f"127.0.0.1:{port}", f"localhost:{port}")
        self._origins = tuple(f"http://{host}" for host in self._hosts)
        self._agent_for = agent_for
        self._unauthorized = unauthorized
        self._shell = shell

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":  # the server is started without lifespan and websockets
            return
        started = False
        static = _is_public_file(scope["path"])

        async def send_secured(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers.update(_HEADERS)
                if not static:
                    headers["Cache-Control"] = "no-store"
            await send(message)

        try:
            refusal = self._refuse(scope)
            if refusal is None:
                if not static:
                    limit = MAX_HOOK_BODY if _is_hook(scope) else MAX_BODY
                    receive = await _buffered(Headers(scope=scope), receive, limit)
                await self._app(scope, receive, send_secured)
            else:
                await refusal(scope, receive, send_secured)
        except _TooLarge:
            await _plain("Requisição grande demais.", 413)(scope, receive, send_secured)
        except Exception:
            _log.exception("unhandled error in %s %s", scope["method"], scope["path"])
            if not started:
                await _plain("Erro interno do SantoBot.", 500)(scope, receive, send_secured)

    def _refuse(self, scope: Scope) -> Response | None:
        """The answer to a request that may not go on, or ``None``."""
        request = Request(scope)
        path, headers = scope["path"], request.headers
        hosts = headers.getlist("host")
        # A foreign name that resolves to 127.0.0.1 makes our pages same-origin with its own.
        if len(hosts) != 1 or hosts[0].lower() not in self._hosts:
            return _plain("Host inválido.", 400)
        if _is_public_file(path):
            return None
        if _is_hook(scope):
            # A script sends no Origin; a web page cannot POST without one.
            if "origin" in headers:
                return _plain("Origem não permitida.", 403)
            return None
        if path.startswith("/bridge/"):
            agent_id = self._agent_for(_bearer(headers))
            if agent_id is None:
                return _plain("Não autorizado.", 401)
            request.state.agent_id = agent_id
            return None
        if path.startswith("/api/v1/"):
            # A script sends no Origin: whatever does is a web page, and none may come here.
            if "origin" in headers:
                return _plain("Origem não permitida.", 403)
            # The client asks this first, to learn who is there before it sends the token.
            hello = path == "/api/v1/hello" and request.method == "GET"
            if self._scripts and (hello or _same(_bearer(headers), self._keys.cli)):
                return None
            return _plain("Não autorizado.", 401)

        has_session = any(
            _same(candidate, self._keys.session)
            for candidate in (request.cookies.get(COOKIE, ""), _bearer(headers))
        )
        if path == "/" and request.method == "GET" and "token" in request.query_params:
            launching = _same(request.query_params["token"], self._keys.launch)
            if launching and not self._launched:
                self._launched = True
                reply = RedirectResponse(f"/#csrf={self._keys.csrf}", 303)
                # No Max-Age: it ends with the browser. No Domain: this host only.
                reply.set_cookie(
                    COOKIE, self._keys.session, path="/", httponly=True, samesite="strict"
                )
                return reply
            if has_session:
                return RedirectResponse("/", 303)
        if not has_session:
            return self._unauthorized(request)
        reading = request.method in _SAFE_METHODS
        if reading and "x-csrf-token" not in headers:  # as in any navigation
            return self._shell(request)
        if not _same(headers.get("x-csrf-token", ""), self._keys.csrf) or not (
            reading or self._is_ours(headers)
        ):
            return _plain("Origem não permitida.", 403)
        return None

    def _is_ours(self, headers: Headers) -> bool:
        """Was the request sent by one of our own pages?"""
        origins = headers.getlist("origin")
        if origins:
            return len(origins) == 1 and origins[0] in self._origins
        try:
            referer = urlsplit(headers.get("referer", ""))
        except ValueError:
            return False
        return f"{referer.scheme}://{referer.netloc}" in self._origins


def _is_hook(scope: Scope) -> bool:
    return scope["method"] == "POST" and _HOOK.fullmatch(scope["path"]) is not None


def _same(candidate: str, secret: str) -> bool:
    return hmac.compare_digest(candidate.encode("utf-8", "replace"), secret.encode())


def _bearer(headers: Headers) -> str:
    scheme, _, credential = headers.get("authorization", "").partition(" ")
    return credential if scheme.lower() == "bearer" else ""


def _plain(text: str, status: int) -> Response:
    return PlainTextResponse(text, status)


async def _buffered(headers: Headers, receive: Receive, limit: int) -> Receive:
    """Read the whole body, up to the limit, and hand it on as a single message."""
    declared = headers.get("content-length", "0")
    if not declared.isdecimal() or int(declared) > limit:
        raise _TooLarge
    body = bytearray()
    more = "content-length" in headers or "transfer-encoding" in headers
    while more:
        message = await receive()
        if message["type"] == "http.disconnect":
            break
        body += message.get("body", b"")
        if len(body) > limit:
            raise _TooLarge
        more = message.get("more_body", False)
    pending: Message | None = {"type": "http.request", "body": bytes(body), "more_body": False}

    async def replay() -> Message:
        nonlocal pending
        if pending is not None:
            message, pending = pending, None
            return message
        return await receive()

    return replay
