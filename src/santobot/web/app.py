"""The ASGI application: the routes behind the guard, and the error pages."""

from __future__ import annotations

import asyncio
import mimetypes
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, PlainTextResponse, Response
from starlette.staticfiles import StaticFiles

from santobot.core import Core
from santobot.web import routes_api, routes_bridge, routes_hooks, routes_ui
from santobot.web.auth import Guard, Keys
from santobot.web.quiet import wait_for_quiet

_MESSAGES = {
    404: "Página não encontrada.",
    405: "Esta ação não é aceita aqui. Volte e tente de novo.",
}


def create_app(core: Core, *, keys: Keys, port: int, scripts: bool = False) -> FastAPI:
    # On Windows the registry may map these to text/plain, which `nosniff` then blocks.
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/css", ".css")
    mimetypes.add_type("font/woff2", ".woff2")  # Windows takes these from its registry
    mimetypes.add_type("image/svg+xml", ".svg")

    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
        dependencies=[Depends(wait_for_quiet)],
    )
    app.state.core = core
    app.state.cli_token = keys.cli  # for ``/api/v1/hello``
    app.state.closing = asyncio.Event()  # set when the server starts to shut down
    app.include_router(routes_ui.router)
    app.include_router(routes_bridge.router)
    app.include_router(routes_hooks.router)
    app.include_router(routes_api.router)
    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static))
    # The plain-text answers of the guard name no icon, so the browser asks for this one.
    app.add_api_route(
        "/favicon.ico", lambda: FileResponse(static / "favicon.svg", media_type="image/svg+xml")
    )
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _invalid_input)
    app.add_middleware(
        Guard,
        keys=keys,
        port=port,
        scripts=scripts,
        agent_for=core.bridge_tokens.agent_for,
        unauthorized=routes_ui.unauthorized_page,
        shell=routes_ui.shell_page,
    )
    return app


async def _http_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, HTTPException)
    if isinstance(exc, routes_ui.NotFound | routes_ui.Refused | routes_ui.Busy):
        message = exc.detail
    elif request.url.path.startswith("/api/") and exc.status_code not in (404, 405):
        message = exc.detail  # raised by routes_api, already in Portuguese
    else:  # the framework's own, in English
        message = _MESSAGES.get(
            exc.status_code, "Não foi possível atender ao pedido. Volte e tente de novo."
        )
    # No session: a page would describe the panel, and a script could not read it.
    if request.url.path.startswith(("/hooks/", "/api/")):
        return PlainTextResponse(message, exc.status_code, exc.headers)
    return routes_ui.error_page(request, exc.status_code, message)


async def _invalid_input(request: Request, exc: Exception) -> Response:
    return routes_ui.error_page(request, 422, "Dados inválidos no formulário.")
