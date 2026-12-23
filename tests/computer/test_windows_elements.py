"""The Windows UI Automation reader over fakes: no application is ever read."""

from __future__ import annotations

import sys
import threading
import time
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from santobot.computer import windows
from santobot.computer.backend import AppInfo, ComputerUnavailable, Element, ElementGone

from .test_windows import FakeNative


def rect(left: int, top: int, right: int, bottom: int) -> SimpleNamespace:
    return SimpleNamespace(left=left, top=top, right=right, bottom=bottom)


class UiaNative(FakeNative):
    def __init__(self) -> None:
        super().__init__()
        self.window: int | None = 7
        self.asked: list[str] = []
        self.top: dict[str, Any] = {"type": "Window", "Name": "a.txt - Notepad"}
        self.focus_on: object | None = None
        self.focused_on: list[object] = []

    def foreground_window(self) -> int | None:
        return self.window

    def window_process_name(self, window: int) -> str | None:
        assert window == 7
        return self.process

    def process_of(self, pid: int) -> str | None:
        return {5: "notepad.exe", 6: "Code.exe", 8: "msedgewebview2.exe"}.get(pid)

    def uia_from_window(self, window: int) -> dict[str, Any]:
        assert window == 7
        return self.top

    def uia_focused(self) -> object | None:
        return self.focus_on

    def uia_children(self, element: dict[str, Any], limit: int, deadline: float) -> list[object]:
        return list(element.get("children", []))[:limit]

    def uia_get(self, element: dict[str, Any], name: str) -> Any:
        self.asked.append(name)
        if element.get("gone"):
            raise ElementGone(name)
        defaults = {"IsPassword": 0, "Name": "", "IsEnabled": 1, "HasKeyboardFocus": 0}
        return element.get(name, {**defaults, "ProcessId": 5, "BoundingRectangle": None}[name])

    def uia_control_type(self, element: dict[str, Any]) -> str:
        return str(element["type"])

    def uia_value(self, element: dict[str, Any]) -> str | None:
        self.asked.append("Value")
        return element.get("value")

    def uia_focus(self, element: object) -> None:
        self.focused_on.append(element)

    def uia_same(self, one: object, other: object) -> bool:
        return one is other


def reader() -> tuple[Any, UiaNative]:
    native = UiaNative()
    return windows.WindowsBackend(native).elements, native


def test_reads_an_element() -> None:
    source, _ = reader()
    edit = {
        "type": "Edit",
        "Name": "Nome",
        "value": "Ana",
        "IsEnabled": 0,
        "HasKeyboardFocus": 1,
        "BoundingRectangle": rect(10, 20, 110, 50),
    }
    assert source.read(edit) == Element(
        "Edit",
        "Nome",
        "Ana",
        states=("desativado", "focado"),
        bounds=(10, 20, 100, 30),
        actionable=True,
        owner=5,
    )
    text = source.read({"type": "Text", "BoundingRectangle": rect(0, 0, 0, 0)})
    assert not text.actionable and text.bounds is None and text.value == ""


def test_the_value_of_a_password_field_is_never_asked_for() -> None:
    source, native = reader()
    read = source.read({"type": "Edit", "IsPassword": 1, "value": "hunter2"})
    assert read.secure and read.value == ""
    assert "Value" not in native.asked


def test_a_vanished_element() -> None:
    source, _ = reader()
    with pytest.raises(ElementGone):
        source.read({"type": "Edit", "gone": True})


def test_the_tree_the_focus_and_focusing() -> None:
    source, native = reader()
    native.top["children"] = [1, 2, 3]
    root = source.root(source.front()[1])
    assert root is native.top
    assert source.children(root, 2, time.monotonic() + 5) == [1, 2]
    assert source.focused(root) is None
    source.focus(root)
    assert native.focused_on == [root]
    assert source.same(root, root) and not source.same(root, 1)
    assert source.front() == (AppInfo("notepad.exe", None), 7)
    native.process = None
    with pytest.raises(ComputerUnavailable):
        source.front()
    native.process, native.window = "notepad.exe", None
    with pytest.raises(ComputerUnavailable):
        source.front()


# --- the calls into comtypes and pywinauto, both faked -------------------------


class ComError(Exception):
    pass


class Automation:
    """IUIAutomation and its control view walker."""

    def __init__(self) -> None:
        self.focused = "focused"
        self.ControlViewWalker = self

    def ElementFromHandle(self, window: int) -> str:
        if window != 7:
            raise ComError
        return "window"

    def GetFocusedElement(self) -> str:
        return self.focused

    def GetFirstChildElement(self, element: str) -> str | None:
        return "a" if element == "window" else None

    def GetNextSiblingElement(self, element: str) -> str | None:
        return {"a": "b", "b": "c"}.get(element)

    def CompareElements(self, one: str, other: str) -> int:
        return int(one == other)


class NoPattern(Exception):
    pass


@pytest.fixture
def native(monkeypatch: pytest.MonkeyPatch) -> windows.WindowsNative:
    automation = Automation()
    initialised: list[int] = []

    def pattern(element: Any, name: str) -> SimpleNamespace:
        assert name == "Value"
        if element == "text":
            raise NoPattern
        return SimpleNamespace(CurrentValue="v")

    made: list[tuple[object, object]] = []

    def create(clsid: object, *, interface: object, clsctx: int) -> Automation:
        made.append((clsid, interface))
        return automation

    comtypes: Any = ModuleType("comtypes")
    comtypes.CoCreateInstance = create
    comtypes.CLSCTX_INPROC_SERVER = 1
    comtypes.COMError = ComError
    comtypes.CoInitializeEx = initialised.append
    defines: Any = ModuleType("pywinauto.uia_defines")
    module = SimpleNamespace(
        CUIAutomation8=SimpleNamespace(_reg_clsid_="clsid 8"), IUIAutomation2="version 2"
    )
    defines.IUIA = lambda: SimpleNamespace(UIA_dll=module, known_control_type_ids={50004: "Edit"})
    defines.get_elem_interface = pattern
    defines.NoPatternInterfaceError = NoPattern
    monkeypatch.setitem(sys.modules, "comtypes", comtypes)
    monkeypatch.setitem(sys.modules, "pywinauto", ModuleType("pywinauto"))
    monkeypatch.setitem(sys.modules, "pywinauto.uia_defines", defines)
    native = object.__new__(windows.WindowsNative)
    native._com = threading.local()
    native.initialised = initialised  # type: ignore[attr-defined]
    native.made, native.automation = made, automation  # type: ignore[attr-defined]
    return native


def test_the_system_calls(native: windows.WindowsNative) -> None:
    assert native.uia_from_window(7) == "window"
    later = time.monotonic() + 5
    assert native.uia_children("window", 10, later) == ["a", "b", "c"]
    assert native.uia_children("window", 2, later) == ["a", "b"]
    assert native.uia_children("a", 10, later) == []
    assert native.uia_children("window", 10, time.monotonic()) == []
    assert native.uia_focused() == "focused"
    assert native.uia_same("a", "a") is True and native.uia_same("a", "b") is False
    element = SimpleNamespace(CurrentName="n", CurrentControlType=50004, set=[])
    element.SetFocus = lambda: element.set.append(True)
    assert native.uia_get(element, "Name") == "n"
    assert native.uia_control_type(element) == "Edit"
    native.uia_focus(element)
    assert element.set == [True]
    assert native.uia_value("edit") == "v"
    assert native.uia_value("text") is None
    assert native.initialised == [0]  # type: ignore[attr-defined]  # multithreaded, once


def test_ui_automation_calls_have_a_timeout(native: Any) -> None:
    native.uia_from_window(7)
    native.uia_focused()
    assert native.made == [("clsid 8", "version 2")]
    assert native.automation.ConnectionTimeout == windows.UIA_TIMEOUT_MS
    assert native.automation.TransactionTimeout == windows.UIA_TIMEOUT_MS


def test_com_errors_are_a_vanished_element(native: windows.WindowsNative) -> None:
    with pytest.raises(ElementGone):
        native.uia_from_window(8)

    def fail() -> None:
        raise ComError

    with pytest.raises(ElementGone):
        native.uia_focus(SimpleNamespace(SetFocus=fail))
    assert native.uia_control_type(SimpleNamespace(CurrentControlType=1)) == "Desconhecido"


def test_telling_a_password_field_asks_for_nothing_else() -> None:
    source, native = reader()
    assert source.secure({"type": "Edit", "value": "x"}) is False
    assert source.secure({"type": "Edit", "IsPassword": 1}) is True
    assert native.asked == ["IsPassword", "IsPassword"]
    with pytest.raises(ElementGone):
        source.secure({"gone": True})


def test_another_application_is_one_with_windows_of_its_own() -> None:
    source, _ = reader()  # Code.exe and notepad.exe have windows
    other = source.foreign(AppInfo("notepad.exe", None), lambda owner: False)
    assert other(6) is True
    assert other(5) is False
    assert other(8) is False  # a helper: no window of its own
    assert other(99) is False and other(None) is False


def test_a_denied_owner_is_another_application() -> None:
    source, _ = reader()
    denied = source.foreign(
        AppInfo("notepad.exe", None), lambda owner: "msedgewebview2" in owner.names
    )
    assert denied(8) is True
    assert denied(5) is False


def test_the_owner_of_an_element_asks_for_nothing_else() -> None:
    source, native = reader()
    assert source.owner({"ProcessId": 6, "value": "x"}) == 6
    assert native.asked == ["ProcessId"]
