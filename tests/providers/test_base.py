from __future__ import annotations

import pytest

from santobot.providers.base import FsDenied, NoHandlers, PermissionDecision, PermissionRequest


async def test_no_handlers_refuses_everything() -> None:
    handlers = NoHandlers()
    request = PermissionRequest("t1", "Exec(ls)", "ls", "", None, {}, ())
    assert await handlers.on_permission(request) is PermissionDecision.REJECT
    with pytest.raises(FsDenied):
        await handlers.read_text_file("a", None, None)
    with pytest.raises(FsDenied):
        await handlers.write_text_file("a", "x")
