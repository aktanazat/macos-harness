"""A click aimed at an element instead of a point, for a control that
ignores AXPress. It lands on the center of the element's frame once the
frame holds still, in the element's own process, and only where
accessibility finds that element in the window the click goes to. One
app's row and window are fakes; each test asserts where a click was
posted, or that none was."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Sequence
from typing import NoReturn

import pytest

import macos_harness.macos as macos_module
from macos_harness.errors import ApplicationNotFoundError, ErrorCode
from macos_harness.macos import MacOS, MacOSError, SearchMatches, _TargetWindow
from macos_harness.receipts import Acted, Executor, OperationError, Outcome

_SONA, _NOTES = 4512, 4600
_WINDOW = 31
_APPS = {
    _SONA: {"name": "Sona", "bundle_id": "app.sona", "pid": _SONA, "path": None},
    _NOTES: {"name": "Notes", "bundle_id": "com.apple.Notes", "pid": _NOTES, "path": None},
}
_ROW = {"x": 100.0, "y": 200.0, "width": 300.0, "height": 40.0}
_LOWER = {"x": 100.0, "y": 400.0, "width": 300.0, "height": 40.0}
_COLLAPSED = {"x": 100.0, "y": 200.0, "width": 0.0, "height": 0.0}
_TALL = {"x": 100.0, "y": 190.0, "width": 300.0, "height": 260.0}
_WHOLE = {"x": 0.0, "y": 0.0, "width": 1000.0, "height": 800.0}
# The row scrolled all but out of the window, as Chromium reports one: a
# point of it shows at the window's bottom edge, 800 points down.
_SLIVER = {"x": 100.0, "y": 799.0, "width": 300.0, "height": 1.0}
# The row as an earlier run's search printed it.
_EARLIER = {
    "element_index": 176, "pid": _SONA, "role": "AXRow", "title": "Settings", "frame": _ROW,
}
# The row sliding down a point at every reading, for longer than a click
# waits for it to hold still, and the same row holding still after three.
_SLIDING = [{**_ROW, "y": _ROW["y"] + step} for step in range(100)]
_SETTLING = _SLIDING[:4]


class _Row:
    """Sona's one row; it answers reads itself, as the agent does for
    its handles."""

    def __init__(self, frame: dict[str, float]) -> None:
        self.frame = frame
        self.client = self

    def get(self, element: _Row, attribute: str) -> dict[str, float]:
        assert attribute == "AXFrame"
        return element.frame


class _Sona(MacOS):
    """`MacOS` over Sona's one window, 1000 x 800 points at the top left
    of the screen, holding one row titled "Settings" whose frame is
    ``frame`` now. Records each click it would post."""

    def __init__(self, frame: dict[str, float] = _ROW) -> None:
        super().__init__()
        self.row = _Row(frame)
        self.row_index = self._remember_element(self.row)
        self.posted: list[tuple[int, tuple[float, float], int]] = []
        # Hidden, the virtual pointer never starts its helper window.
        self.hide_pointer()

    def _ensure_accessibility(self) -> None:
        return None

    def _ensure_post_events(self) -> None:
        return None

    def _resolve_app(self, query: str | int | None) -> tuple[object, dict[str, object]]:
        """Each app by name or pid; no query is the last app a call named."""
        if query is None and self._last_app is not None:
            query = self._last_app["pid"]
        for pid, info in _APPS.items():
            if query in (pid, info["name"]):
                return object(), info
        raise ApplicationNotFoundError(f"No running app matches {query!r}")

    def _server_windows(self, *, on_screen_only: bool) -> tuple[dict[str, object], ...]:
        return (
            {
                "kCGWindowNumber": _WINDOW,
                "kCGWindowOwnerPID": _SONA,
                "kCGWindowOwnerName": "Sona",
                "kCGWindowName": "Sona",
                "kCGWindowLayer": 0,
                "kCGWindowBounds": {"X": 0.0, "Y": 0.0, "Width": 1000.0, "Height": 800.0},
                "kCGWindowIsOnscreen": True,
                "kCGWindowAlpha": 1.0,
            },
        )

    def _window_description(self, window_id: int) -> dict[str, object] | None:
        listed = self._server_windows(on_screen_only=False)
        return next((window for window in listed if window["kCGWindowNumber"] == window_id), None)

    def ax_search(self, **query: object) -> SearchMatches:
        found = [
            {
                "element_index": self.row_index,
                "pid": _SONA,
                "role": "AXRow",
                "title": "Settings",
                "frame": self.row.frame,
            }
        ]
        return SearchMatches(found, complete=True, visited=len(found))

    def _focus_sample(self, pid: int, *, include_values: bool = True) -> NoReturn:
        raise MacOSError("Sona's focus is not read here", code=ErrorCode.AX_ERROR)

    def _post_click(
        self,
        pid: int,
        point: tuple[float, float],
        window: _TargetWindow,
        *,
        button: str,
        clicks: int,
        modifiers: int = 0,
    ) -> None:
        self._pointer_position = point
        self.posted.append((pid, point, window.window_id))


class _Node:
    """An element accessibility answers for: its role, its frame, its
    parent, and the number of the window it lies in."""

    def __init__(
        self, parent: _Node | None = None, window: int | None = _WINDOW, *,
        role: str = "AXGroup", frame: dict[str, float] = _ROW,
    ) -> None:
        self.parent = parent
        self.window = window
        self.role = role
        self.frame = frame


class _Covered(_Sona):
    """Sona read through accessibility instead of the agent: its row sits
    in its window, and at the row's center accessibility finds, at each
    ask, the element the next of ``answers`` picks, the last for every
    ask after, or nothing."""

    def __init__(self, *answers: Callable[[_Node, _Node], _Node | None]) -> None:
        super().__init__()
        window = _Node(role="AXWindow", frame=_WHOLE)
        self.row = _Node(window, role="AXRow")
        self.row_index = self._remember_element(self.row)
        self.answers = deque(answer(self.row, window) for answer in answers)

    def _is_ax_element(self, value: object) -> bool:
        return isinstance(value, _Node)

    def get(self, element_index: object, attribute: str = "AXValue", *, missing_ok: bool = False) -> object:
        assert attribute == "AXFrame"
        return self._element(element_index).frame

    @staticmethod
    def _copy_attribute(element: object, attribute: str, *, checked: bool = False) -> object:
        if not isinstance(element, _Node):
            return None
        return {
            "AXParent": element.parent, "AXWindow": element.window, "AXRole": element.role, "AXFrame": element.frame,
        }.get(attribute)

    @staticmethod
    def _ax_window_id(window: object) -> int | None:
        return window if isinstance(window, int) else None

    def _pause(self, seconds: float) -> None:
        return None

    def _hit(self, pid: int, point: tuple[float, float]) -> tuple[object | None, dict[str, object] | None]:
        found = self.answers.popleft() if len(self.answers) > 1 else self.answers[0]
        if found is None:
            return None, None
        return found, {"role": "AXButton", "title": "Cover", "description": None}


class _SerializedClick(_Covered):
    def __init__(self, input_free: Callable[[int], bool]) -> None:
        super().__init__(lambda row, window: row)
        self.input_free = input_free
        self.free_reads: list[bool] = []

    def get(self, element_index: object, attribute: str = "AXValue", *, missing_ok: bool = False) -> object:
        self.free_reads.append(self.input_free(_SONA))
        return super().get(element_index, attribute, missing_ok=missing_ok)

    def _hit(self, pid: int, point: tuple[float, float]) -> tuple[object | None, dict[str, object] | None]:
        self.free_reads.append(self.input_free(pid))
        return super()._hit(pid, point)

    def _post_click(self, pid: int, point: tuple[float, float], window: _TargetWindow, *, button: str, clicks: int, modifiers: int = 0) -> None:
        self.free_reads.append(self.input_free(pid))
        super()._post_click(pid, point, window, button=button, clicks=clicks, modifiers=modifiers)


class _SlidingRow(_Row):
    """Sona's row sliding into place: each reading of its frame is the
    next of ``frames``, until the last holds."""

    def __init__(self, frames: Sequence[dict[str, float]]) -> None:
        super().__init__(frames[0])
        self.later = deque(frames[1:])

    def get(self, element: _Row, attribute: str) -> dict[str, float]:
        frame = super().get(element, attribute)
        if self.later:
            self.frame = self.later.popleft()
        return frame


class _Sliding(_Sona):
    """Sona whose row slides through ``frames`` before it holds still, on
    a clock only the click's own pauses move."""

    def __init__(self, frames: Sequence[dict[str, float]]) -> None:
        super().__init__(frames[0])
        self.row = _SlidingRow(frames)
        self.row_index = self._remember_element(self.row)
        self.clock = 0.0

    def _now(self) -> float:
        return self.clock

    def _pause(self, seconds: float) -> None:
        self.clock += seconds


@pytest.mark.parametrize(
    ("aim", "app", "now", "center"),
    [
        (lambda mac: _EARLIER, None, _ROW, (250.0, 220.0)),
        (lambda mac: mac.row_index, "Sona", _ROW, (250.0, 220.0)),
        (lambda mac: _EARLIER, None, _LOWER, (250.0, 420.0)),
        (lambda mac: _EARLIER, "Sona", _ROW, (250.0, 220.0)),
    ],
    ids=["match-from-an-earlier-run", "index-in-its-app", "moved-since-the-match", "match-in-its-app"],
)
def test_a_click_on_an_element_lands_on_the_center_of_its_frame_now(
    aim: Callable[[_Sona], object], app: str | None, now: dict[str, float],
    center: tuple[float, float],
) -> None:
    mac = _Sona(now)

    mac.click(element=aim(mac), app=app)

    assert mac.posted == [(_SONA, center, _WINDOW)]


@pytest.mark.parametrize(
    ("now", "center"),
    [(_ROW, (250.0, 220.0)), (_LOWER, (250.0, 420.0))],
    ids=["where-the-match-was", "moved-since-the-match"],
)
def test_do_click_on_an_element_posts_at_the_point_its_receipt_reports(
    now: dict[str, float], center: tuple[float, float],
) -> None:
    mac = _Sona(now)

    receipt = mac.do.click(element=_EARLIER, app="Sona")

    assert mac.posted == [(_SONA, center, _WINDOW)]
    assert receipt.to_json()["target"]["point"] == {"x": center[0], "y": center[1]}


@pytest.mark.parametrize(
    "wrap",
    [lambda match: match, lambda match: SearchMatches([match], complete=True, visited=1)],
    ids=["match", "one-match-search-result"],
)
def test_a_receipt_names_the_clicked_element_but_never_its_value(
    wrap: Callable[[dict[str, object]], object],
) -> None:
    mac = _Sona()

    receipt = mac.do.click(element=wrap({**_EARLIER, "value": "a private note"}), app="Sona")

    assert receipt.to_json()["request"]["element"]["title"] == "Settings"
    assert "a private note" not in json.dumps([receipt.to_json(), mac.timeline()])


@pytest.mark.parametrize(
    "click",
    [
        lambda mac: mac.click(10.0, 20.0, element=_EARLIER),
        lambda mac: mac.click(10.0),
        lambda mac: mac.click(),
        lambda mac: mac.do.click(10.0, 20.0, element=_EARLIER, app="Sona"),
        lambda mac: mac.do.click(app="Sona"),
    ],
    ids=["point-and-element", "x-alone", "nothing", "do-point-and-element", "do-nothing"],
)
def test_a_click_aims_at_a_point_or_an_element_never_both_or_neither(
    click: Callable[[_Sona], object],
) -> None:
    mac = _Sona()

    with pytest.raises(MacOSError) as caught:
        click(mac)

    assert (caught.value.code, mac.posted) == (ErrorCode.BAD_REQUEST, [])


@pytest.mark.parametrize(
    "click",
    [
        lambda mac, element: mac.click(element=element, app="Sona"),
        lambda mac, element: mac.do.click(element=element, app="Sona"),
    ],
    ids=["click", "do-click"],
)
@pytest.mark.parametrize(
    ("now", "element", "code"),
    [
        (_ROW, {**_EARLIER, "pid": _NOTES}, ErrorCode.BAD_REQUEST),
        (_COLLAPSED, _EARLIER, ErrorCode.UNSUPPORTED_OP),
    ],
    ids=["another-apps-element", "no-area-on-screen"],
)
def test_a_click_on_an_element_it_cannot_land_on_posts_nothing(
    click: Callable[[_Sona, object], object], now: dict[str, float],
    element: dict[str, object], code: ErrorCode,
) -> None:
    """Another app's window may lie under the element's point; a click
    meant for one app never lands in it."""
    mac = _Sona(now)

    with pytest.raises(MacOSError) as caught:
        click(mac, element)

    assert (caught.value.code, mac.posted) == (code, [])


@pytest.mark.parametrize(
    "click",
    [
        lambda mac: mac.click(element=_EARLIER, app="Sona"),
        lambda mac: mac.do.click(element=_EARLIER, app="Sona"),
    ],
    ids=["click", "do-click"],
)
@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda: _Covered(lambda row, window: _Node(_Node())), ErrorCode.UNSUPPORTED_OP),
        (lambda: _Covered(lambda row, window: row, lambda row, window: _Node(_Node())), ErrorCode.UNSUPPORTED_OP),
        (lambda: _Covered(lambda row, window: _Node(window=None)), ErrorCode.UNSUPPORTED_OP),
        (lambda: _Covered(lambda row, window: _Node(_Node(window, role="AXRow", frame=_LOWER))), ErrorCode.UNSUPPORTED_OP),
        (lambda: _Covered(lambda row, window: _Node(_Node(window, role="AXButton", frame=_TALL))), ErrorCode.UNSUPPORTED_OP),
        (lambda: _Covered(lambda row, window: _Node(_Node(window, role="AXRow", frame=_TALL))), ErrorCode.UNSUPPORTED_OP),
        (lambda: _Covered(lambda row, window: _Node(role="AXWindow", frame=_TALL)), ErrorCode.UNSUPPORTED_OP),
        (lambda: _Covered(lambda row, window: _Node(role="AXWindow", frame=_WHOLE)), ErrorCode.UNSUPPORTED_OP),
        (lambda: _Sliding(_SLIDING), ErrorCode.TIMEOUT),
    ],
    ids=[
        "another-element-over-it", "cached-match-now-covered", "unreadable-hit-window",
        "another-row-of-its-role", "a-control-of-another-role-over-it", "a-dialog-of-its-role-holding-it",
        "a-holder-of-another-frame", "a-backdrop-like-what-holds-it", "still-moving",
    ],
)
def test_a_click_that_would_land_on_something_else_posts_nothing(
    click: Callable[[_Sona], object], make: Callable[[], _Sona], code: ErrorCode,
) -> None:
    """A page's dialog and a full-page backdrop over the element took clicks
    meant for it when an element of its role holding its frame, or one like
    what holds it, counted as its stand-in."""
    mac = make()

    with pytest.raises(MacOSError) as caught:
        click(mac)

    assert (caught.value.code, mac.posted) == (code, [])
    assert not isinstance(caught.value, OperationError) or caught.value.receipt.acted is Acted.NO


@pytest.mark.parametrize(
    "click",
    [
        lambda mac: mac.click(element=_EARLIER, app="Sona"),
        lambda mac: mac.do.click(element=_EARLIER, app="Sona"),
    ],
    ids=["click", "do-click"],
)
@pytest.mark.parametrize(
    ("make", "center"),
    [
        (lambda: _Covered(lambda row, window: _Node(row)), (250.0, 220.0)),
        (lambda: _Covered(lambda row, window: window), (250.0, 220.0)),
        (lambda: _Covered(lambda row, window: None), (250.0, 220.0)),
        (lambda: _Covered(lambda row, window: _Node(window=_WINDOW + 1)), (250.0, 220.0)),
        (lambda: _Covered(lambda row, window: _Node(_Node()), lambda row, window: row), (250.0, 220.0)),
        (lambda: _Covered(lambda row, window: _Node(window, role="AXRow")), (250.0, 220.0)),
        (lambda: _Covered(lambda row, window: _Node(_Node(window, role="AXRow"))), (250.0, 220.0)),
        (lambda: _Sliding(_SETTLING), (250.0, 223.0)),
    ],
    ids=[
        "a-part-of-it", "what-holds-it", "nothing-named", "another-window-over-it",
        "found-on-asking-again", "its-stand-in", "a-part-of-its-stand-in", "held-still-after-sliding",
    ],
)
def test_a_click_lands_where_accessibility_finds_the_element_once_still(
    click: Callable[[_Sona], object], make: Callable[[], _Sona], center: tuple[float, float],
) -> None:
    """Another of the app's windows over the element, as a floating panel,
    takes no click routed to the element's window; and an app may name
    the element only on a second ask, as Chromium answers a first hit
    test from bounding boxes. Chromium answers a hit test with element
    objects of its own: an Electron button came back as another of its
    role and very frame, around the text found."""
    mac = make()

    click(mac)

    assert mac.posted == [(_SONA, center, _WINDOW)]


class _Sliver(_Covered):
    """Sona's row scrolled all but out of view; ``AXScrollToVisible``
    brings it into the window where the hit test finds it whole."""

    def __init__(self) -> None:
        super().__init__(lambda row, window: row)
        self.row.frame = _SLIVER

    def _actions(self, element: object) -> list[str]:
        return ["AXPress", "AXScrollToVisible"]


@pytest.mark.parametrize("verb", ["click", "do.click"])
def test_a_click_on_a_sliver_of_an_element_scrolls_it_into_view_first(verb: str, monkeypatch) -> None:
    """The center of Rillwatch's Save button, a point of it showing at the
    window's edge, lay on the field above it."""
    mac = _Sliver()

    def perform(element: _Node, action: str) -> int:
        assert action == "AXScrollToVisible"
        element.frame = _ROW
        return 0

    monkeypatch.setattr(macos_module.AS, "AXUIElementPerformAction", perform)

    (mac.click if verb == "click" else mac.do.click)(element=_EARLIER, app="Sona")

    assert mac.posted == [(_SONA, (250.0, 220.0), _WINDOW)]


@pytest.mark.parametrize("verb", ["click", "do.click"])
def test_another_run_cannot_change_a_target_between_its_checks_and_click(
    verb: str, app_input_free: Callable[[int], bool],
) -> None:
    mac = _SerializedClick(app_input_free)

    click = mac.click if verb == "click" else mac.do.click
    click(element=_EARLIER, app="Sona")

    assert mac.posted == [(_SONA, (250.0, 220.0), _WINDOW)]
    assert not any(mac.free_reads)


def test_an_element_click_dry_run_needs_no_input_turn(hold_app_input) -> None:
    mac = _Covered(lambda row, window: row)
    hold_app_input(_SONA)

    receipt = mac.do.click(element=_EARLIER, app="Sona", dry_run=True, timeout=0.05)

    assert receipt.outcome is Outcome.PLANNED
    assert receipt.acted is Acted.NO
    assert mac.posted == []


class _NoPress(_Covered):
    """Sona whose row exposes only ``actions``, as a SwiftUI row exposes no
    AXPress, with the hit test answering ``answers`` as `_Covered`'s does;
    an AXPress it does expose fails with ``press_error``."""

    def __init__(self, *answers: Callable[[_Node, _Node], _Node | None], actions: Sequence[str] = ("AXShowMenu",)) -> None:
        super().__init__(*answers)
        self.actions = list(actions)
        self.on = False

    def ax_search(self, **query: object) -> SearchMatches:
        # A sweep starts its numbering afresh; the row is numbered again.
        self.row_index = self._remember_element(self.row)
        return super().ax_search(**query)

    def get(self, element_index: object, attribute: str = "AXValue", *, missing_ok: bool = False) -> object:
        """The row's frame, or as a switch its value: on once clicked."""
        return self.on if attribute == "AXValue" else super().get(element_index, attribute, missing_ok=missing_ok)

    def _post_click(self, pid: int, point: tuple[float, float], window: _TargetWindow, *, button: str, clicks: int, modifiers: int = 0) -> None:
        super()._post_click(pid, point, window, button=button, clicks=clicks, modifiers=modifiers)
        self.on = True

    def _actions(self, element: object) -> list[str]:
        return self.actions

    def _hold_before_input(self, pid: int | None, window_id: int | None = None) -> None:
        return None

    def _frontmost_app(self) -> dict[str, object]:
        return {"name": "Finder", "bundle_id": "com.apple.finder", "pid": 1, "path": None}


@pytest.mark.parametrize(
    "press",
    [
        lambda mac: mac.ax.press("Settings", app="Sona"),
        lambda mac: mac.do.press("Settings", app="Sona"),
        lambda mac: mac.do.press(app="Sona", element=_EARLIER),
        lambda mac: mac.do.press("Settings", apps=["Sona"]),
        lambda mac: mac.do.toggle(True, app="Sona", element=_EARLIER),
    ],
    ids=["ax.press", "do.press", "do.press-element", "do.press-resolved", "do.toggle"],
)
def test_a_press_on_a_control_without_axpress_clicks_its_center(press: Callable[[_Sona], object]) -> None:
    """A row with no AXPress failed every press, though click(element=)
    lands on it: nothing was sent, so the press clicks instead."""
    mac = _NoPress(lambda row, window: row)

    result = press(mac)

    assert mac.posted == [(_SONA, (250.0, 220.0), _WINDOW)]
    if isinstance(result, dict):
        assert result["via"] == "click"
    else:
        assert (result.target["via"], result.executor, result.acted) == ("click", Executor.INPUT, Acted.YES)
        assert "via=click" in str(result)


class _SelectableRow(_NoPress):
    """A table's row with no AXPress, of an app that takes a selection (``takes``) or not."""

    front = 1

    def _settable(self, element: object, attribute: str) -> bool:
        return attribute == "AXSelected"

    def _copy_attribute(self, element: object, attribute: str, *, checked: bool = False) -> object:
        if element is self.row and attribute in ("AXRole", "AXSelected"):
            return "AXRow" if attribute == "AXRole" else self.on
        return super()._copy_attribute(element, attribute, checked=checked)

    def _frontmost_app(self) -> dict[str, object]:
        return {**super()._frontmost_app(), "pid": self.front}


@pytest.mark.parametrize(("front", "takes", "clicked"), [(1, True, False), (1, False, True), (_SONA, True, True)],
                         ids=["behind", "behind, not taking it", "in front"])
def test_a_row_of_an_app_behind_others_is_selected_where_a_click_is_dropped(
    monkeypatch: pytest.MonkeyPatch, front: int, takes: bool, clicked: bool,
) -> None:
    """Two clicks on a file picker's rows in Signal did nothing; setting the selection worked at once."""
    mac = _SelectableRow(lambda row, window: row)
    mac.front = front
    monkeypatch.setattr(
        macos_module.AS, "AXUIElementSetAttributeValue", lambda element, name, value: setattr(mac, "on", takes) or 0,
    )

    mac.do.press(app="Sona", element=_EARLIER)

    assert (bool(mac.posted), mac.on) == (clicked, True)


def test_a_press_falling_back_to_a_covered_click_sends_nothing() -> None:
    mac = _NoPress(lambda row, window: _Node(_Node()))

    with pytest.raises(OperationError) as caught:
        mac.do.press("Settings", app="Sona")

    assert (caught.value.code, caught.value.receipt.acted, mac.posted) == (ErrorCode.UNSUPPORTED_OP, Acted.NO, [])


def test_a_press_the_app_answered_with_an_error_is_never_clicked(monkeypatch: pytest.MonkeyPatch) -> None:
    """A press that returned an AX error may have run, so clicking too could
    act twice; the error names the click to send once a look says so."""
    mac = _NoPress(lambda row, window: row, actions=("AXPress",))
    monkeypatch.setattr(
        macos_module.AS, "AXUIElementPerformAction", lambda element, action: macos_module.AS.kAXErrorIllegalArgument
    )

    with pytest.raises(MacOSError, match=r"mac\.click\(element=<this element>, app=4512\)") as caught:
        mac.ax.press("Settings", app="Sona")

    assert caught.value.details["click"]["app"] == _SONA
    assert caught.value.details["click"]["element"]["title"] == "Settings"
    assert mac.posted == []


class _CoveredInNoWindow(_Covered):
    """`_Covered` whose window numbers are read as macOS reads them, so an
    element that lies in no window names none."""

    @staticmethod
    def _ax_window_id(window: object) -> int | None:
        return window if isinstance(window, int) else MacOS._ax_window_id(window)


@pytest.mark.parametrize(
    "click",
    [
        lambda mac: mac.click(element=_EARLIER, app="Sona"),
        lambda mac: mac.do.click(element=_EARLIER, app="Sona"),
    ],
    ids=["click", "do-click"],
)
def test_a_click_covered_by_an_element_in_no_window_posts_nothing(click: Callable[[_Sona], object]) -> None:
    """An element over the center with no AXWindow, as another app's
    window over Calculator gave, crashed the click with TypeError."""
    mac = _CoveredInNoWindow(lambda row, window: _Node(window=None))

    with pytest.raises(MacOSError) as caught:
        click(mac)

    assert (caught.value.code, mac.posted) == (ErrorCode.UNSUPPORTED_OP, [])
    assert not isinstance(caught.value, OperationError) or caught.value.receipt.acted is Acted.NO


class _Hovered(_Covered):
    """`_Covered` recording each mouse-moved event instead of posting it."""

    def __init__(self, *answers: Callable[[_Node, _Node], _Node | None]) -> None:
        super().__init__(*answers)
        self.moved: list[tuple[int, tuple[float, float], int]] = []

    def _hold_before_input(self, pid: int | None, window_id: int | None = None) -> None:
        return None

    def _post_mouse(self, pid, window, button, event_type, point, gesture, *, click_state=None, flags=0) -> None:
        self.moved.append((pid, point, window.window_id))


def test_hover_on_an_element_moves_to_its_center() -> None:
    mac = _Hovered(lambda row, window: row)

    mac.hover(element=_EARLIER, app="Sona")

    assert mac.moved == [(_SONA, (250.0, 220.0), _WINDOW)]


def test_hover_on_a_covered_element_moves_nothing() -> None:
    mac = _Hovered(lambda row, window: _Node(_Node()))

    with pytest.raises(MacOSError) as refused:
        mac.hover(element=_EARLIER, app="Sona")

    assert (refused.value.code, mac.moved) == (ErrorCode.UNSUPPORTED_OP, [])


class _Panel(_Covered):
    """Sona's row in a floating panel over its one ordinary window."""

    def __init__(self) -> None:
        super().__init__(lambda row, window: row)
        self.row.window = 77

    def _server_windows(self, *, on_screen_only: bool) -> tuple[dict[str, object], ...]:
        window = super()._server_windows(on_screen_only=on_screen_only)[0]
        return ({**window, "kCGWindowNumber": 77, "kCGWindowLayer": 3}, window)


@pytest.mark.parametrize("click", [
    pytest.param(lambda mac, row: mac.click(element=row, app="Sona"), id="click"),
    pytest.param(lambda mac, row: mac.do.click(element=row, app="Sona"), id="do-click"),
])
def test_a_click_on_a_control_in_a_floating_panel_goes_to_the_panel(click: Callable[[MacOS, int], object]) -> None:
    mac = _Panel()
    click(mac, mac.row_index)
    assert [window for _pid, _point, window in mac.posted] == [77]


def test_a_click_that_names_another_window_than_the_controls_own_posts_nothing() -> None:
    mac = _Panel()
    with pytest.raises(MacOSError, match="lies in window 77, not window 31"):
        mac.click(element=mac.row_index, app="Sona", window_id=31)
    assert mac.posted == []
