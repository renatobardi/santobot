"""What no site gets in an agent's browser: nobody is asked, the answer is no."""

from __future__ import annotations

import contextlib
from typing import Any

# A browser that cannot refuse one of these is not used.
_NEVER: tuple[dict[str, Any], ...] = tuple(
    {"name": name}
    for name in (
        "geolocation",
        "camera",
        "microphone",
        "notifications",
        "clipboard-read",
        "clipboard-write",
    )
)
# These are refused where the browser knows them: the names change between versions.
_ALSO: tuple[dict[str, Any], ...] = (
    {"name": "push", "userVisibleOnly": True},
    {"name": "midi", "sysex": True},
    *(
        {"name": name}
        for name in (
            "display-capture",
            "persistent-storage",
            "background-sync",
            "periodic-background-sync",
            "screen-wake-lock",
            "idle-detection",
            "local-fonts",
            "window-management",
            "storage-access",
            "nfc",
            "payment-handler",
            "keyboard-lock",
            "pointer-lock",
            "captured-surface-control",
            "speaker-selection",
            "local-network-access",
            "accelerometer",
        )
    ),
)


async def refuse_site_permissions(cdp: Any, error: type[Exception]) -> None:
    """``cdp``: a session of the browser itself. It overrides what the profile remembers."""
    for permission in _NEVER:
        await cdp.send("Browser.setPermission", {"permission": permission, "setting": "denied"})
    for permission in _ALSO:
        with contextlib.suppress(error):
            await cdp.send("Browser.setPermission", {"permission": permission, "setting": "denied"})


# Interfaces to the machine that no permission setting closes: taken out of the pages altogether,
# frames and workers included. Storage access is refused by permission, above.
_REMOVED = (
    "WebUSB",
    "WebHID",
    "Serial",
    "WebBluetooth",
    "FileSystemAccessLocal",
    "FileSystemAccess",
    "FileSystemAccessGetAsFileSystemHandle",
)
LAUNCH_ARGS = (f"--disable-blink-features={','.join(_REMOVED)}",)
