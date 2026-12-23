"""The macOS accessibility reader over a fake native layer: no application is ever read."""

from __future__ import annotations

import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

from santobot.computer import elements, macos
from santobot.computer.backend import AppInfo, ComputerUnavailable, Element, ElementGone

from .test_macos import FakeNative

NO_VALUE, UNSUPPORTED, INVALID, CANNOT, FAILURE = -25212, -25205, -25202, -25204, -25200


class AXNative(FakeNative):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.app_element: dict[str, Any] = {"AXRole": "AXApplication", "AXTitle": "TextEdit"}
        self.asked: list[str] = []
        self.errors: dict[str, int] = {}
        self.focused_on: list[object] = []
        self.pid: int | None = 42
        self.processes: dict[int, tuple[str, str | None, str | None, bool]] = {}
        self.bundles = {"com.apple.TextEdit": "/System/Applications/TextEdit.app"}

    def front_process(self) -> tuple[str | None, str | None, int] | None:
        return None if self.pid is None else (*self.app, self.pid)

    def ax_application(self, pid: int) -> dict[str, Any]:
        assert pid == 42
        return self.app_element

    def ax_get(self, element: dict[str, Any], attribute: str) -> tuple[int, Any]:
        self.asked.append(attribute)
        if attribute in self.errors:
            return self.errors[attribute], None
        if attribute not in element:
            return NO_VALUE, None
        return 0, element[attribute]

    def ax_actions(self, element: dict[str, Any]) -> list[str]:
        return list(element.get("actions", []))

    def ax_pid(self, element: dict[str, Any]) -> int | None:
        return 42

    def ax_point(self, value: tuple[int, int]) -> tuple[float, float] | None:
        return value

    def ax_size(self, value: tuple[int, int]) -> tuple[float, float] | None:
        return value

    def ax_focus(self, element: object) -> None:
        self.focused_on.append(element)

    def process_app(self, pid: int) -> tuple[str, str | None, str | None, bool] | None:
        return self.processes.get(pid)

    def bundle_path(self, bundle_id: str) -> str | None:
        return self.bundles.get(bundle_id)

    def ax_same(self, one: object, other: object) -> bool:
        return one is other


def reader(**kwargs: Any) -> tuple[Any, AXNative]:
    native = AXNative(**kwargs)
    return macos.MacBackend(native).elements, native


def test_reads_an_element() -> None:
    source, _ = reader()
    button = {
        "AXRole": "AXButton",
        "AXTitle": "",
        "AXDescription": "Salvar",
        "AXEnabled": False,
        "AXFocused": True,
        "AXPosition": (10.4, 20.0),
        "AXSize": (100.0, 30.0),
    }
    assert source.read(button) == Element(
        "AXButton",
        "Salvar",
        states=("desativado", "focado"),
        bounds=(10, 20, 100, 30),
        actionable=True,
        owner=42,
    )


@pytest.mark.parametrize(("value", "shown"), [("texto", "texto"), (1, "1"), (True, "1"), ([], "")])
def test_reads_plain_values_only(value: object, shown: str) -> None:
    source, _ = reader()
    assert source.read({"AXRole": "AXStaticText", "AXValue": value}).value == shown


def test_the_action_to_press_makes_anything_actionable() -> None:
    source, _ = reader()
    assert source.read({"AXRole": "AXImage", "actions": ["AXPress"]}).actionable
    assert not source.read({"AXRole": "AXImage"}).actionable


@pytest.mark.parametrize(
    "element",
    [
        {"AXRole": "AXTextField", "AXSubrole": "AXSecureTextField", "AXValue": "•••"},
        {"AXRole": "AXSecureTextField", "AXValue": "•••"},
    ],
)
def test_the_value_of_a_password_field_is_never_asked_for(element: dict[str, Any]) -> None:
    source, native = reader()
    read = source.read(element)
    assert read.secure and read.value == ""
    assert "AXValue" not in native.asked


def test_a_field_that_cannot_be_told_secure_or_not_is_not_read() -> None:
    source, native = reader()
    native.errors["AXSubrole"] = FAILURE
    with pytest.raises(ElementGone):
        source.read({"AXRole": "AXTextField", "AXValue": "x"})
    assert "AXValue" not in native.asked


@pytest.mark.parametrize(
    ("error", "raised"), [(INVALID, ElementGone), (CANNOT, ComputerUnavailable)]
)
def test_a_vanished_element_and_a_silent_app_are_told_apart(
    error: int, raised: type[Exception]
) -> None:
    source, native = reader()
    native.errors["AXRole"] = error
    with pytest.raises(raised):
        source.read({"AXRole": "AXButton"})


def test_an_attribute_that_fails_is_left_empty() -> None:
    source, native = reader()
    native.errors["AXTitle"] = FAILURE
    native.errors["AXValue"] = UNSUPPORTED
    assert source.read({"AXRole": "AXButton", "AXDescription": "Ok"}).name == "Ok"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_position_that_is_not_a_number_is_left_out(bad: float) -> None:
    source, _ = reader()
    for position, size in (((bad, 1.0), (2.0, 2.0)), ((1.0, 1.0), (2.0, bad))):
        element = {"AXRole": "AXButton", "AXPosition": position, "AXSize": size}
        assert source.read(element).bounds is None


def test_the_menu_bar_is_not_part_of_the_tree() -> None:
    # Its Apple menu names other applications and their documents, and no click reaches it.
    source, native = reader()
    window, bar = {"AXRole": "AXWindow"}, {"AXRole": "AXMenuBar"}
    native.app_element["AXChildren"] = [bar, window]
    later = time.monotonic() + 5
    assert source.children(source.root(source.front()[1]), 10, later) == [window]
    group = {"AXRole": "AXGroup", "AXChildren": [window, bar]}
    assert source.children(group, 1, later) == [window]


def test_children_are_cut_before_any_of_them_is_read() -> None:
    source, native = reader()
    native.app_element["AXChildren"] = [{"AXRole": "AXWindow"}] * 200_000
    assert len(source.children(native.app_element, 10, time.monotonic() + 5)) == 10
    assert native.asked.count("AXRole") <= 13


def test_the_deadline_stops_the_reading_of_children() -> None:
    source, native = reader()
    native.app_element["AXChildren"] = [{"AXRole": "AXWindow"}] * 100
    assert source.children(native.app_element, 100, time.monotonic()) == []
    assert native.asked.count("AXRole") <= 1


def test_only_the_application_itself_is_taken_for_one() -> None:
    source, native = reader()
    bar = {"AXRole": "AXMenuBar"}
    impostor = {"AXRole": "AXApplication", "AXChildren": [bar] * 3}
    assert source.children(impostor, 10, time.monotonic() + 5) == [bar] * 3
    assert native.asked.count("AXRole") <= 1


def test_the_focused_element_and_focusing() -> None:
    source, native = reader()
    field: dict[str, Any] = {"AXRole": "AXTextField"}
    root = source.root(source.front()[1])
    assert source.focused(root) is None
    native.app_element["AXFocusedUIElement"] = field
    assert source.focused(root) is field
    source.focus(field)
    assert native.focused_on == [field]
    assert source.same(field, field) and not source.same(field, root)


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (FAILURE, ElementGone),
        (UNSUPPORTED, ElementGone),
        (INVALID, ElementGone),
        (CANNOT, ComputerUnavailable),
    ],
)
def test_only_no_value_means_that_nothing_has_the_focus(
    error: int, raised: type[Exception]
) -> None:
    source, native = reader()
    root = source.root(source.front()[1])
    native.errors["AXFocusedUIElement"] = error
    with pytest.raises(raised):
        source.focused(root)
    native.errors["AXFocusedUIElement"] = NO_VALUE
    assert source.focused(root) is None


def test_needs_accessibility_and_a_front_application() -> None:
    source, _ = reader(trusted=False)
    with pytest.raises(ComputerUnavailable, match="Acessibilidade"):
        source.front()
    source, native = reader()
    native.pid = None
    with pytest.raises(ComputerUnavailable):
        source.front()


def test_the_front_application_and_its_target_come_from_one_lookup() -> None:
    source, native = reader()
    assert source.front() == (AppInfo("TextEdit", "com.apple.TextEdit"), 42)
    native.app = ("tool", None)
    assert source.front() == (AppInfo("tool", None), 42)


class Services:
    """The signatures of ApplicationServices, as pyobjc exposes them."""

    kAXValueCGPointType, kAXValueCGSizeType = 1, 2

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def AXUIElementCreateSystemWide(self) -> str:
        return "system"

    def AXUIElementCreateApplication(self, pid: int) -> str:
        return f"app {pid}"

    def AXUIElementSetMessagingTimeout(self, element: str, seconds: float) -> int:
        self.calls.append(("timeout", element, seconds))
        return 0

    def AXUIElementCopyAttributeValue(self, element: str, name: str, _: None) -> tuple[int, str]:
        return 0, f"{element}.{name}"

    def AXUIElementCopyActionNames(self, element: str, _: None) -> tuple[int, list[str] | None]:
        return (0, ["AXPress"]) if element == "button" else (FAILURE, None)

    def AXUIElementGetPid(self, element: str, _: None) -> tuple[int, int]:
        return (0, 7) if element == "button" else (INVALID, 0)

    def AXValueGetValue(self, value: str, kind: int, _: None) -> tuple[bool, Any]:
        if kind == 1:
            return value == "point", SimpleNamespace(x=1.0, y=2.0)
        return value == "size", SimpleNamespace(width=3.0, height=4.0)

    def AXUIElementSetAttributeValue(self, element: str, name: str, value: bool) -> int:
        self.calls.append(("set", element, name, value))
        return 0


def test_the_system_calls() -> None:
    native = object.__new__(macos.PyObjCNative)
    services = Services()
    native._services = services
    assert native.ax_application(7) == "app 7"
    assert services.calls == [("timeout", "system", macos.AX_TIMEOUT_S)]
    assert native.ax_get("app", "AXRole") == (0, "app.AXRole")
    assert native.ax_actions("button") == ["AXPress"]
    assert native.ax_actions("other") == []
    assert native.ax_pid("button") == 7
    assert native.ax_pid("other") is None
    assert native.ax_point("point") == (1.0, 2.0)
    assert native.ax_size("size") == (3.0, 4.0)
    assert native.ax_point("size") is None
    native.ax_focus("field")
    assert services.calls[-1] == ("set", "field", "AXFocused", True)


@pytest.mark.skipif(sys.platform != "darwin", reason="needs pyobjc")
def test_the_constants_match_the_framework() -> None:
    services = pytest.importorskip("ApplicationServices")
    assert (
        services.kAXErrorNoValue,
        services.kAXErrorAttributeUnsupported,
        services.kAXErrorInvalidUIElement,
        services.kAXErrorCannotComplete,
    ) == (NO_VALUE, UNSUPPORTED, INVALID, CANNOT)
    # Only values made here: no element of any application is touched.
    native = object.__new__(macos.PyObjCNative)
    native._services = services
    point = services.AXValueCreate(services.kAXValueCGPointType, (3, 4))
    size = services.AXValueCreate(services.kAXValueCGSizeType, (5, 6))
    assert native.ax_point(point) == (3.0, 4.0)
    assert native.ax_size(size) == (5.0, 6.0)


def test_telling_a_password_field_asks_for_nothing_else() -> None:
    source, native = reader()
    field = {"AXRole": "AXTextField", "AXValue": "x" * 1000}
    assert source.secure(field) is False
    assert source.secure({**field, "AXSubrole": "AXSecureTextField"}) is True
    assert set(native.asked) == {"AXRole", "AXSubrole"}
    native.errors["AXSubrole"] = FAILURE
    with pytest.raises(ElementGone):
        source.secure(field)


TEXTEDIT = AppInfo("TextEdit", "com.apple.TextEdit")
INSIDE = "/System/Applications/TextEdit.app/Contents/XPCServices/H.app"
NOBODY = lambda owner: False  # noqa: E731


@pytest.mark.parametrize(
    ("identity", "path", "regular", "foreign"),
    [
        ("com.apple.TextEdit", "/elsewhere/TextEdit.app", True, False),
        ("com.apple.textedit.helper", INSIDE, True, False),
        ("com.apple.textedit.canary", "/Applications/Canary.app", True, True),
        ("com.apple.textedit.helper", None, True, True),
        ("com.apple.appkit.xpc.openAndSavePanelService", None, True, False),
        ("com.apple.WebKit.WebContent", None, True, False),
        ("com.apple.webkit.evil", None, True, True),
        ("com.apple.appkit.xpc.evil", None, True, True),
        ("com.apple.Notes", None, True, True),
        ("com.apple.TextEditor", None, True, True),
        ("com.apple.Notes", None, False, False),  # a background process
    ],
)
def test_which_processes_are_another_application(
    identity: str, path: str | None, regular: bool, foreign: bool
) -> None:
    source, native = reader()
    native.processes[7] = ("X", identity, path, regular)
    other = source.foreign(TEXTEDIT, NOBODY)
    assert other(7) is foreign
    assert other(8) is False and other(None) is False


@pytest.mark.parametrize("rule", ["com.apple.WebKit.WebContent", "Web Content", "webcontent"])
def test_a_denied_owner_is_another_application_however_it_is_named(rule: str) -> None:
    source, native = reader()
    native.processes[7] = ("Web Content", "com.apple.WebKit.WebContent", None, False)
    native.files["com.apple.WebKit.WebContent"] = ("webcontent",)
    other = source.foreign(TEXTEDIT, lambda owner: rule in owner.names)
    assert other(7) is True


@pytest.mark.parametrize(("policy", "regular"), [(0, True), (1, True), (2, False)])
def test_what_is_known_of_a_process(policy: int, regular: bool) -> None:
    url = SimpleNamespace(path=lambda: "/Applications/X.app")
    running = SimpleNamespace(
        activationPolicy=lambda: policy,
        bundleIdentifier=lambda: "com.x",
        localizedName=lambda: "X",
        bundleURL=lambda: url,
    )
    native = object.__new__(macos.PyObjCNative)
    apps = SimpleNamespace(
        runningApplicationWithProcessIdentifier_=lambda pid: running if pid == 7 else None,
        runningApplicationsWithBundleIdentifier_=lambda name: [running] if name == "com.x" else [],
    )
    native._appkit = SimpleNamespace(NSRunningApplication=apps)
    assert native.process_app(7) == ("X", "com.x", "/Applications/X.app", regular)
    assert native.process_app(8) is None
    assert native.bundle_path("com.x") == "/Applications/X.app"
    assert native.bundle_path("com.y") is None


def test_the_owner_of_an_element_asks_for_nothing_else() -> None:
    source, native = reader()
    assert source.owner({"AXRole": "AXTextField", "AXValue": "x"}) == 42
    assert native.asked == []


def test_one_vanished_window_does_not_empty_the_tree() -> None:
    source, native = reader()

    class Gone(dict[str, Any]):
        pass

    gone, window = Gone(), {"AXRole": "AXWindow", "AXTitle": "fica"}
    real = native.ax_get
    native.ax_get = lambda element, name: (  # type: ignore[method-assign]
        (INVALID, None) if element is gone else real(element, name)
    )
    native.app_element["AXChildren"] = [gone, window]
    walked, cut = elements.walk(source, native.app_element, lambda owner: False)
    assert [node.element.name for node in walked] == ["TextEdit", "fica"]
    assert cut == ["um elemento sumiu durante a leitura"]
