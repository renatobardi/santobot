"""Who has one agent's browser: the agent, or the person. Kept in memory only.

While it is not the agent's, its calls wait here, outside the session's lock and outside every
budget of work.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable

from santobot.approvals import waited

_LIMIT_S = 600.0
_POLL_S = 0.2  # to notice that the call is no longer wanted
_STILL = "the person still has the browser after {:g} minutes: nothing was done"


class Control:
    limit_s = _LIMIT_S

    def __init__(
        self,
        watch: Callable[[], Callable[[], str]] = lambda: lambda: "",
        barred: Callable[[], str] = lambda: "",
    ) -> None:
        """``watch()``, asked when a call starts to wait, gives what says why it is no longer
        wanted. ``barred()`` says why no call is taken, whoever has the browser.
        """
        self._watch = watch
        self._barred = barred
        self.holder = "agent"  # or "taking", "person", "returning"
        self.switching = asyncio.Lock()  # one take-over or hand-back at a time
        self._given_back = asyncio.Event()
        self._ends = 0  # how many times it came back other than by a hand-back
        self._why = ""

    @property
    def free(self) -> bool:
        """Whether the agent has it."""
        return self.holder == "agent"

    def hold(self) -> None:
        """From this instant no call of the agent starts anything."""
        self.holder = "taking"
        self._given_back.clear()

    def release(self, why: str = "") -> None:
        """The agent has it again. With ``why``, those who were waiting give up instead."""
        self.holder = "agent"
        if why:
            self._ends, self._why = self._ends + 1, why
        self._given_back.set()

    async def wait(self) -> str:
        """Return once the agent has the browser: nothing, or why the call is not to be made."""
        if why := self._barred():
            return why
        if self.free:
            return ""
        unwanted, ends = self._watch(), self._ends
        clock = asyncio.get_running_loop().time
        began = clock()
        try:
            while not self.free:
                if why := unwanted():
                    return why
                left = began + self.limit_s - clock()
                if left <= 0:
                    return _STILL.format(self.limit_s / 60)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._given_back.wait(), min(_POLL_S, left))
            return self._why if self._ends != ends else self._barred()
        finally:
            if (spent := waited.get()) is not None:  # a person's time is not the work's
                spent.append(clock() - began)
