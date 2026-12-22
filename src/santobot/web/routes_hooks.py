"""Local webhooks: scripts fire a routine with its own token. No session, no page.

``auth.Guard`` lets exactly ``POST /hooks/<something>`` through without one, after refusing
whatever carries an ``Origin`` header and whatever body is over its limit.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Request
from starlette.responses import PlainTextResponse, Response

from santobot.core import Core
from santobot.routines import TooSoon

router = APIRouter(prefix="/hooks")

TOKEN_HEADER = "X-SantoBot-Hook-Token"  # noqa: S105 - the name of a header
_ID = re.compile("[0-9]{1,18}")  # what fits SQLite's integers


@router.post("/{routine_id}")
async def fire(request: Request, routine_id: str) -> Response:
    # The id is read here: a validation error would answer with a page of the panel.
    core: Core = request.app.state.core
    body = (await request.body()).decode("utf-8", "replace")
    token = request.headers.get(TOKEN_HEADER, "")
    number = int(routine_id) if _ID.fullmatch(routine_id) else 0  # no routine has id 0
    try:
        fired = core.scheduler.fire_webhook(number, token, body)
    except TooSoon as exc:
        headers = {"Retry-After": str(exc.seconds)}
        return PlainTextResponse("Aguarde antes de disparar de novo.", 429, headers)
    if fired is None:
        return PlainTextResponse("Não encontrado.", 404)
    if not fired:
        return PlainTextResponse("A rotina não foi disparada: já está em execução ou parada.", 409)
    return PlainTextResponse("Rotina disparada.", 202)
