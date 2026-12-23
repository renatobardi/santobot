from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI

from web import COOKIE, CSRF, LAUNCH, SESSION, Site

MIB = 1024 * 1024


def routes(app: FastAPI) -> Iterator[Any]:
    for route in app.routes:
        nested = getattr(route, "original_router", None)  # how FastAPI keeps included routers
        yield from nested.routes if nested is not None else [route]


def example(path: str) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: "ana" if m[1] == "agent_id" else "1", path)


# --- first access ------------------------------------------------------------------------------


async def test_the_launch_link_becomes_a_session_cookie_once(site: Site) -> None:
    reply = await site.raw("GET", f"/?token={LAUNCH}")
    assert (reply.status, reply.headers["Location"]) == (303, f"/#csrf={CSRF}")
    assert LAUNCH not in reply.text and LAUNCH not in str(reply.headers)
    assert CSRF not in reply.text
    name, *flags = reply.headers["Set-Cookie"].split("; ")
    assert name == f"{COOKIE}={SESSION}"
    assert {flag.lower() for flag in flags} == {"httponly", "samesite=strict", "path=/"}
    assert (await site.get("/")).status == 200

    # Whoever reads the link later, on the screen or in a history, gets nothing with it.
    again = await site.raw("GET", f"/?token={LAUNCH}")
    assert again.status == 401 and "Set-Cookie" not in again.headers
    assert CSRF not in str(again.headers)


async def test_the_launch_token_is_no_session(site: Site) -> None:
    for headers in ({"Cookie": f"{COOKIE}={LAUNCH}"}, {"Authorization": f"Bearer {LAUNCH}"}):
        assert (await site.raw("GET", "/", headers)).status == 401
    assert (await site.raw("GET", f"/?token={SESSION}")).status == 401


@pytest.mark.parametrize("path", ["/", "/?token=wrong", "/?token=", "/?token=%ff", "/agents/ana"])
async def test_without_a_session_there_is_only_the_401_page(site: Site, path: str) -> None:
    reply = await site.raw("GET", path)
    assert reply.status == 401
    assert reply.headers["Content-Type"].startswith("text/html")
    assert "terminal" in reply.text and "token" not in reply.text.lower()
    assert "Set-Cookie" not in reply.headers


async def test_token_is_only_exchanged_at_the_root(site: Site) -> None:
    assert (await site.raw("GET", f"/approvals?token={LAUNCH}")).status == 401


async def test_a_reused_link_also_leaves_the_address_bar(site: Site) -> None:
    await site.raw("GET", f"/?token={LAUNCH}")
    reply = await site.raw("GET", f"/?token={LAUNCH}", site.session)
    assert (reply.status, reply.headers["Location"]) == (303, "/")


@pytest.mark.parametrize(
    "headers",
    [
        {"Cookie": f"{COOKIE}=wrong"},
        {"Cookie": f"other={SESSION}"},
        {"Cookie": f"{COOKIE}=\xff"},
        {"Authorization": "Bearer wrong"},
        {"Authorization": f"Basic {SESSION}"},
        {"Authorization": "Bearer "},
    ],
)
async def test_wrong_credentials_are_refused(site: Site, headers: dict[str, str]) -> None:
    assert (await site.raw("GET", "/", headers)).status == 401


async def test_bearer_token_works_for_scripts(site: Site) -> None:
    headers = {"Authorization": f"Bearer {SESSION}"}
    assert (await site.raw("GET", "/", headers)).text == (
        await site.raw("GET", "/", site.session)
    ).text
    reply = await site.raw("GET", "/", headers | {"X-CSRF-Token": CSRF})
    assert reply.status == 200 and "Nenhum agente ainda" in reply.text


ICON = "/favicon.ico"  # a file like those of /static: the same for everybody, no state in it


async def test_every_route_but_static_needs_the_session(site: Site) -> None:
    checked = 0
    for route in routes(site.app):
        # /hooks/ and /api/ have no session: test_hooks.py, test_api.py
        if route.path.startswith(("/static", "/hooks/", "/api/")) or route.path == ICON:
            continue
        for method in route.methods:
            reply = await site.raw(method, example(route.path), {"Origin": site.origin})
            assert reply.status == 401, (method, route.path)
            checked += 1
    assert checked
    assert (await site.raw("GET", "/static/vendor/htmx.min.js")).status == 200


async def test_the_secrets_are_never_echoed(site: Site) -> None:
    site.core.create_agent("Ana")
    pages = ("/", "/agents/ana", "/approvals", "/routines", "/channels", "/audit", "/doctor")
    for path in (*pages, "/nope", f"/nope?q={SESSION}", f"/?token={LAUNCH}x"):
        for headers in (site.reader, site.session):
            reply = await site.raw("GET", path, headers)
            for secret in (SESSION, CSRF):
                assert secret not in reply.text + str(reply.headers), path


# --- the cookie alone: browsers send it to every port of this machine ----------------------------


async def test_the_cookie_alone_reads_nothing(site: Site) -> None:
    """Walks the route table: whatever the address, the answer is the same empty page."""
    site.core.create_agent("Ana Secreta", permission_mode="full")
    empty = await site.raw("GET", "/", site.session)
    assert empty.status == 200 and "/static/app.js" in empty.text
    assert "Ana" not in empty.text and "pendentes" not in empty.text
    paths = [
        example(route.path).replace("/ana", "/ana-secreta")
        for route in routes(site.app)
        if "GET" in (getattr(route, "methods", None) or ())
        and not route.path.startswith(("/bridge", "/api/"))
        if route.path != ICON
    ]
    assert len(paths) > 8
    forged = {"Origin": site.origin, "Referer": f"{site.origin}/", "HX-Request": "true"}
    for path in (*paths, "/nope", "/agents/nope"):
        for headers in (site.session, site.session | forged):
            reply = await site.raw("GET", path, headers)
            assert (reply.status, reply.text) == (200, empty.text), path
        for wrong in ("wrong", SESSION, ""):
            reply = await site.raw("GET", path, site.session | {"X-CSRF-Token": wrong})
            assert reply.status == 403 and "Ana" not in reply.text, path
        assert (await site.raw("GET", path, {"X-CSRF-Token": CSRF})).status == 401, path


async def test_the_empty_page_says_what_to_do_without_javascript(site: Site) -> None:
    page = (await site.raw("GET", "/", site.session)).text
    assert "<noscript>" in page and "JavaScript" in page


async def test_no_generated_docs(site: Site) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await site.get(path)).status == 404


# --- session and bridge do not mix -------------------------------------------------------------


async def test_bridge_token_opens_no_page(site: Site) -> None:
    site.core.create_agent("Ana")
    bridge = site.core.bridge_tokens.issue("ana")
    ours = {"Origin": site.origin, "X-CSRF-Token": CSRF}
    for headers in ({"Authorization": f"Bearer {bridge}"}, {"Cookie": f"{COOKIE}={bridge}"}):
        assert (await site.raw("GET", "/", headers)).status == 401
        assert (await site.raw("POST", "/approvals/decide", headers | ours)).status == 401


async def test_session_token_does_not_open_the_bridge(site: Site) -> None:
    for headers in (site.session, {"Authorization": f"Bearer {SESSION}"}, {}):
        assert (await site.raw("GET", "/bridge/tools", headers)).status == 401


# --- where requests may come from --------------------------------------------------------------


@pytest.mark.parametrize("path", ["/", "/static/app.css", "/bridge/tools"])
@pytest.mark.parametrize(
    "host", ["evil.example", "evil.example:{port}", "127.0.0.1", "localhost:1"]
)
async def test_foreign_host_header_is_refused(site: Site, path: str, host: str) -> None:
    headers = site.session | {"Host": host.format(port=site.port)}
    assert (await site.raw("GET", path, headers)).status == 400


async def test_localhost_is_an_accepted_host(site: Site) -> None:
    headers = site.reader | {"Host": f"localhost:{site.port}"}
    assert (await site.raw("GET", "/", headers)).status == 200


async def test_every_mutating_route_needs_our_origin(site: Site) -> None:
    """Walks the route table, so that a new route cannot be forgotten."""
    foreign: list[dict[str, str]] = [
        {},
        {"Origin": "null"},
        {"Origin": "http://evil.example"},
        {"Origin": "http://127.0.0.1:1"},
        {"Origin": f"https://127.0.0.1:{site.port}"},
        {"Origin": f"{site.origin}.evil.example"},
        {"Origin": "http://evil.example", "Referer": f"{site.origin}/"},
        {"Referer": "http://evil.example/"},
        {"Referer": f"http://evil.example/{site.origin}/"},
        {"Referer": f"http://127.0.0.1:{site.port}@evil.example/"},
    ]
    paths = [
        example(route.path)
        for route in routes(site.app)
        if set(getattr(route, "methods", None) or ()) - {"GET", "HEAD"}
        and not route.path.startswith(("/bridge", "/hooks/", "/api/"))  # their own tests
    ]
    assert paths
    for path in paths:
        for headers in foreign:
            sent = site.session | {"X-CSRF-Token": CSRF} | headers
            assert (await site.raw("POST", path, sent)).status == 403, (path, headers)
        for csrf in ({}, {"X-CSRF-Token": "wrong"}, {"X-CSRF-Token": SESSION}):
            sent = site.session | {"Origin": site.origin} | csrf
            assert (await site.raw("POST", path, sent)).status == 403, (path, csrf)
        # The browser an agent drives knows the address, but has no session.
        sent = {"Origin": site.origin, "X-CSRF-Token": CSRF}
        assert (await site.raw("POST", path, sent)).status == 401, path
    bearer = {"Authorization": f"Bearer {SESSION}"}
    assert (await site.raw("POST", "/agents", bearer)).status == 403
    assert site.core.agents.list() == []


async def test_referer_stands_in_for_a_missing_origin(site: Site) -> None:
    headers = site.session | {
        "X-CSRF-Token": CSRF,
        "Referer": f"http://localhost:{site.port}/agents/ana",
    }
    assert (await site.raw("POST", "/nope", headers)).status == 404


# --- every response ----------------------------------------------------------------------------


async def test_security_headers(site: Site) -> None:
    replies = {
        path: await site.get(path) for path in ("/", "/nope", "/static/app.css", "/bridge/tools")
    }
    replies["401"] = await site.raw("GET", "/")
    replies["400"] = await site.raw("GET", "/", {"Host": "evil.example"})
    for path, reply in replies.items():
        assert reply.headers["Content-Security-Policy"] == (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        ), path
        assert reply.headers["X-Content-Type-Options"] == "nosniff"
        assert reply.headers["Referrer-Policy"] == "no-referrer"
        cached = path.startswith("/static")
        assert (reply.headers["Cache-Control"] == "no-store") is not cached, path


async def test_an_unexpected_error_is_a_plain_500_with_the_headers(
    site: Site, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken() -> None:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(site.core.agents, "list", broken)
    reply = await site.get("/")
    assert reply.status == 500
    assert "secret detail" not in reply.text
    assert reply.headers["X-Content-Type-Options"] == "nosniff"
    assert "secret detail" in caplog.text


async def test_bodies_over_one_mib_are_refused(site: Site) -> None:
    headers = site.ours
    declared = await site.raw("POST", "/agents", headers | {"Content-Length": str(MIB + 1)})
    assert declared.status == 413
    chunked = await site.raw(
        "POST",
        "/agents",
        headers | {"Transfer-Encoding": "chunked"},
        b"".join([b"%x\r\n" % (MIB + 1), b"x" * (MIB + 1), b"\r\n0\r\n\r\n"]),
    )
    assert chunked.status == 413
    bridge = {"Authorization": f"Bearer {site.core.bridge_tokens.issue('ana')}"}
    big = await site.raw("POST", "/bridge/tools/x", bridge | {"Content-Length": str(MIB + 1)})
    assert big.status == 413
