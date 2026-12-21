"""What a watched route checks between the person's steps, and what the
watch keeps of the keys it sees."""

from __future__ import annotations

import json
import time
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import ApplicationServices as AS
import pytest
from test_routes import _Desk, _Node

from macos_harness.controls import Accessibility
from macos_harness.errors import ErrorCode, MacOSError
from macos_harness.macos import _KEYCODES, MacOS
from macos_harness.ops import _Deadline
from macos_harness.routes import (
    _Check,
    _focused,
    _load_step,
    _Locator,
    _present,
    _Route,
    _step_json,
)
from macos_harness.watch import _Seen, _Watcher

_APP = "com.example.demo"
_NAME = _Locator("AXTextField", "identifier", "name")
_EMAIL = _Locator("AXTextField", "identifier", "email")
_SAVE = _Locator("AXButton", "title", "Save")


def test_typed_text_and_the_step_before_it_check_the_field_has_focus_in_the_route_file() -> None:
    watcher = _Watcher(41, _Deadline(1.0, lambda: 0.0))
    watcher.seen = [
        _Seen("focus", _NAME, "", _NAME, after=_NAME),
        _Seen("type", _NAME, "Ada", _NAME, after=_EMAIL),
        _Seen("key", None, "tab", _EMAIL, after=_EMAIL),
        _Seen("type", _EMAIL, "ada@x", _EMAIL, after=_SAVE),
        _Seen("press", _SAVE, "", _SAVE),
    ]
    goal = _present(_Locator("AXStaticText", "identifier", "saved"))

    saved = [_load_step(json.loads(json.dumps(_step_json(step)))) for step in watcher.steps(goal)]

    assert [step.postcondition for step in saved] == [
        _focused(_NAME), _focused(_NAME), _focused(_EMAIL), _focused(_EMAIL), goal]


_PID = 41
_USER = object()
_MAIL = object()
_PASSWORD = object()
_NEXT = object()
_ROLES = {_USER: ("AXTextField", None), _MAIL: ("AXTextField", None),
          _PASSWORD: ("AXTextField", "AXSecureTextField"), _NEXT: ("AXButton", None)}
_PLACES = {_USER: _Locator("AXTextField", "identifier", "username"),
           _MAIL: _EMAIL,
           _PASSWORD: _Locator("AXTextField", "identifier", "password"),
           _NEXT: _Locator("AXButton", "title", "Next")}


class _App:
    """The app as the watch's handling of keys and clicks reads it: which
    field has focus or lies under a click, what kind of field it is and what
    it holds, how a route finds it again, and whether it has secure keyboard
    entry on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.focused: object = _USER
        self.values: dict[object, str] = {}
        self.secure_entry = False
        self.pointed: object = None
        monkeypatch.setattr(AS, "AXUIElementCopyAttributeValue", lambda element, name, out: (0, self.focused))
        monkeypatch.setattr(MacOS, "_copy_attribute", staticmethod(
            lambda element, name, **kwargs: self._read(element, name)))
        monkeypatch.setattr("macos_harness.watch._secure_input_holder",
                            lambda: _PID if self.secure_entry else None)
        self.watcher = _Watcher(_PID, _Deadline(1.0, lambda: 0.0))
        monkeypatch.setattr(self.watcher, "_locate", lambda element, place=True: _PLACES.get(element))
        monkeypatch.setattr(self.watcher, "_hit", lambda x, y: self.pointed)
        monkeypatch.setattr(self.watcher, "_control", lambda element: ("focus", element))

    def _read(self, element: object, name: str) -> object:
        if name == "AXFocusedUIElement":
            return self.focused
        if name == "AXValue":
            return self.values.get(element)
        return dict(zip(("AXRole", "AXSubrole"), _ROLES[element], strict=True)).get(name)

    def key(self, name: str, text: str, *, late: bool = False, at: int | None = None, flags: int = 0,
            repeat: bool = False) -> None:
        """A key the person typed: ``late`` when it came before the watch's
        last read of the app, or ``at`` a time of its own."""
        event = AS.CGEventCreateKeyboardEvent(None, _KEYCODES[name], True)
        AS.CGEventSetFlags(event, flags)
        AS.CGEventKeyboardSetUnicodeString(event, len(text), text)
        AS.CGEventSetIntegerValueField(event, AS.kCGEventTargetUnixProcessID, _PID)
        AS.CGEventSetIntegerValueField(event, AS.kCGKeyboardEventAutorepeat, int(repeat))
        AS.CGEventSetTimestamp(event, 1 if late else time.monotonic_ns() if at is None else at)
        self.watcher._event(AS.kCGEventKeyDown, event)

    def click(self, field: object) -> None:
        """A click the app reports landing on ``field``."""
        self.pointed = field
        event = AS.CGEventCreateMouseEvent(None, AS.kCGEventLeftMouseDown, (0, 0), AS.kCGMouseButtonLeft)
        AS.CGEventSetTimestamp(event, time.monotonic_ns())
        self.watcher._event(AS.kCGEventLeftMouseDown, event)

    def hide_keys(self) -> None:
        """macOS hides the person's keys for a while, as the watch's sampler
        sees it."""
        self.secure_entry = True
        self.watcher._note_hidden()
        self.secure_entry = False
        self.watcher._note_hidden()

    def kept(self) -> list[tuple[str, str]]:
        return [(seen.verb, seen.text) for seen in self.watcher.seen]


def _username_then_tab(app: _App) -> None:
    for letter in "alice":
        app.key(letter, letter)
    app.key("tab", "\t")


def test_a_password_typed_before_the_watch_read_the_app_after_tab_is_kept_as_the_secret(
        monkeypatch: pytest.MonkeyPatch) -> None:
    app = _App(monkeypatch)
    _username_then_tab(app)
    app.focused = _PASSWORD

    for letter in "zqvw":
        app.key(letter, letter, late=True)

    assert app.watcher.error is None
    assert app.kept() == [("type", "alice"), ("key", "tab"), ("secret", "")]


def test_a_late_key_whose_read_still_shows_the_field_before_tab_stops_the_watch(
        monkeypatch: pytest.MonkeyPatch) -> None:
    app = _App(monkeypatch)
    _username_then_tab(app)

    app.key("z", "z", late=True)

    assert app.watcher.error is not None
    assert app.kept() == [("type", "alice"), ("key", "tab")]


def test_a_late_key_mid_word_that_finds_a_secure_field_stops_the_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _App(monkeypatch)
    for letter in "alic":
        app.key(letter, letter)
    app.focused = _PASSWORD

    app.key("e", "e", late=True)

    assert app.watcher.error is not None
    assert app.kept() == [("type", "alic")]


def test_a_late_key_after_text_typed_and_deleted_past_tab_types_where_tab_went(
        monkeypatch: pytest.MonkeyPatch) -> None:
    app = _App(monkeypatch)
    for letter in "alice":
        app.key(letter, letter)
    app.focused = _MAIL
    app.key("tab", "\t")
    app.key("x", "x")
    app.key("backspace", "\x7f")

    app.key("y", "y", late=True)

    assert app.watcher.error is None
    assert app.kept() == [("type", "alice"), ("key", "tab"), ("type", "y")]


def test_a_late_key_after_keys_that_only_edit_the_field_types_into_it(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _App(monkeypatch)
    for letter in "old":
        app.key(letter, letter)
    app.key("a", "a", flags=AS.kCGEventFlagMaskCommand)
    app.key("backspace", "\x7f")

    app.key("n", "n", late=True)

    assert app.watcher.error is None
    assert app.kept() == [("type", "old"), ("key", "cmd+a"), ("key", "backspace"), ("type", "n")]


@pytest.mark.parametrize("shown_by", ["the next key's read", "keys hidden, then a key in another field"])
@pytest.mark.parametrize("read_as", [_USER, _NEXT], ids=["the field", "a button"])
def test_a_key_kept_after_tab_stops_the_watch_once_the_password_field_shows_in_focus(
        monkeypatch: pytest.MonkeyPatch, shown_by: str, read_as: object) -> None:
    app = _App(monkeypatch)
    _username_then_tab(app)
    app.focused = read_as
    app.key("z", "z")
    app.focused = _PASSWORD

    if shown_by == "the next key's read":
        app.key("q", "q")
    else:
        app.hide_keys()
        app.focused = _MAIL
        app.key("b", "b")

    assert app.watcher.error is not None


_NEXT_STEPS = ["tab finds the password field", "tab reads as the same field", "a key reads as another field",
               "a click on another field"]


def _key_after_tab_or_return_then(app: _App, key: str, next_step: str, *, shown: bool) -> None:
    app.values[_USER] = "alice"
    for letter in "alice":
        app.key(letter, letter)
    app.key(key, {"tab": "\t", "return": "\r"}[key])
    app.key("z", "z")
    if shown:
        app.values[_USER] = "alicez"
    if next_step == "tab finds the password field":
        app.focused = _PASSWORD
        app.key("tab", "\t")
    elif next_step == "tab reads as the same field":
        app.key("tab", "\t")
    elif next_step == "a key reads as another field":
        app.focused = _MAIL
        app.key("b", "b")
    else:
        app.click(_MAIL)


@pytest.mark.parametrize("next_step", _NEXT_STEPS)
@pytest.mark.parametrize("key", ["tab", "return"])
def test_a_key_read_as_the_field_before_tab_or_return_stops_the_watch_by_the_next_step_when_that_field_does_not_show_it(
        monkeypatch: pytest.MonkeyPatch, key: str, next_step: str) -> None:
    app = _App(monkeypatch)

    _key_after_tab_or_return_then(app, key, next_step, shown=False)

    assert app.watcher.error is not None


@pytest.mark.parametrize("next_step", _NEXT_STEPS)
def test_a_key_read_as_the_field_before_return_is_kept_once_that_field_shows_it_by_the_next_step(
        monkeypatch: pytest.MonkeyPatch, next_step: str) -> None:
    app = _App(monkeypatch)

    _key_after_tab_or_return_then(app, "return", next_step, shown=True)

    assert app.watcher.error is None
    assert app.kept()[:3] == [("type", "alice"), ("key", "return"), ("type", "z")]


@pytest.mark.parametrize("hidden", ["no keys hidden", "keys hidden after it"])
@pytest.mark.parametrize("before", ["tab", "nothing"])
def test_a_key_that_reads_as_a_plain_field_once_the_password_field_took_focus_stops_the_watch(
        monkeypatch: pytest.MonkeyPatch, before: str, hidden: str) -> None:
    app = _App(monkeypatch)
    if before == "tab":
        _username_then_tab(app)
    app.watcher._notice(_PASSWORD, "AXFocusedUIElementChanged")
    typed_at = time.monotonic_ns()
    if hidden == "keys hidden after it":
        app.hide_keys()

    app.key("z", "z", at=typed_at)

    assert app.watcher.error is not None


@pytest.mark.parametrize("tab_read", ["the username field", "the password field"])
def test_a_login_typed_at_a_normal_pace_keeps_the_password_as_the_secret(
        monkeypatch: pytest.MonkeyPatch, tab_read: str) -> None:
    app = _App(monkeypatch)
    for letter in "alice":
        app.key(letter, letter)
    if tab_read == "the password field":
        app.focused = _PASSWORD
    app.key("tab", "\t")
    app.focused = _PASSWORD
    app.watcher._notice(_PASSWORD, "AXFocusedUIElementChanged")
    app.hide_keys()
    app.focused = _MAIL

    for letter in "bo":
        app.key(letter, letter)

    assert app.watcher.error is None
    assert app.kept()[-2:] == [("secret", ""), ("type", "bo")]


def test_a_password_after_a_field_filled_past_tab_is_kept_as_the_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _App(monkeypatch)
    _username_then_tab(app)
    app.focused = _MAIL
    for letter in "ail":
        app.key(letter, letter)
    app.key("tab", "\t")
    app.hide_keys()
    app.focused = _USER

    app.key("b", "b")

    assert app.watcher.error is None


def test_a_password_after_keys_typed_past_escape_in_the_same_field_is_kept_as_the_secret(
        monkeypatch: pytest.MonkeyPatch) -> None:
    app = _App(monkeypatch)
    for letter in "ali":
        app.key(letter, letter)
    app.key("escape", "\x1b")
    for letter in "ce":
        app.key(letter, letter)
    app.key("tab", "\t")
    app.hide_keys()
    app.focused = _MAIL

    app.key("b", "b")

    assert app.watcher.error is None


@pytest.mark.parametrize("kind", ["option set, plain text", "held until it repeats"])
def test_a_key_whose_text_is_not_what_the_app_shows_stops_the_watch(
        monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    app = _App(monkeypatch)
    for letter in "caf":
        app.key(letter, letter)

    if kind == "option set, plain text":
        app.key("e", "e", flags=AS.kCGEventFlagMaskAlternate)
    else:
        app.key("e", "e", repeat=True)

    assert app.watcher.error is not None
    assert app.kept() == [("type", "caf")]


def test_a_watch_keeps_every_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """A watch stopped at its 65th step."""
    app = _App(monkeypatch)
    for index in range(35):
        app.focused = (_USER, _MAIL)[index % 2]
        app.key("a", "a")
        app.key("tab", "\t")

    assert app.watcher.error is None
    assert len(app.kept()) == 70


def test_a_watch_keeps_long_typing_in_one_field_as_one_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """Typing into one field became a second step past 4,096 characters."""
    app = _App(monkeypatch)
    for _ in range(257):
        app.key("a", "a" * 16)

    assert app.kept() == [("type", "a" * 16 * 257)]


def test_a_key_that_types_many_characters_is_kept_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    """The watch read at most 16 characters of the text a key typed."""
    app = _App(monkeypatch)
    text = "abcdefghijklmnopqrstuvwxyz0123"

    app.key("a", text)

    assert app.kept() == [("type", text)]


def test_a_click_finds_its_control_however_far_above_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A click landing more than six levels under the control that takes
    it was lost."""
    chain = [object() for _ in range(9)]
    parents = dict(pairwise(chain))
    button = chain[-1]
    monkeypatch.setattr(MacOS, "_copy_attributes", staticmethod(
        lambda element, names, **kwargs: {
            "AXRole": "AXButton" if element is button else "AXGroup", "AXParent": parents.get(element),
        }))
    monkeypatch.setattr(AS, "AXUIElementCopyActionNames",
                        lambda element, _: (0, ["AXPress"] if element is button else []))
    watcher = _Watcher(_PID, _Deadline(1.0, lambda: 0.0))

    assert watcher._control(chain[0]) == ("press", button)


def test_a_menu_pick_reaches_the_menu_bar_however_deep_its_menus_nest(monkeypatch: pytest.MonkeyPatch) -> None:
    """A menu item more than 16 levels under the menu bar lost its path."""
    shape = [("AXMenuItem", f"Level {depth}") if index == 0 else ("AXMenu", None)
             for depth in range(10) for index in range(2)]
    shape += [("AXMenuBarItem", "File"), ("AXMenuBar", None)]
    elements = [object() for _ in shape]
    parents = dict(pairwise(elements))
    fields = dict(zip(elements, shape))
    monkeypatch.setattr(MacOS, "_copy_attributes", staticmethod(
        lambda element, names, **kwargs: {
            "AXRole": fields[element][0], "AXTitle": fields[element][1], "AXParent": parents.get(element),
        }))
    watcher = _Watcher(_PID, _Deadline(1.0, lambda: 0.0))

    titles, top, bar = watcher._menu_trail(elements[0])

    assert (titles, top, bar) == ([*(f"Level {depth}" for depth in range(10)), "File"], "AXMenuBar", elements[-1])


class _El:
    """One element of the app the person clicks in: its attributes by AX
    name, and how a route finds it, when it can."""

    def __init__(self, role: str, parent: _El | None = None, *, at: _Locator | None = None,
                 actions: tuple[str, ...] = (), **attributes: object) -> None:
        self.attributes = {"AXRole": role, "AXParent": parent, **attributes}
        self.at = at
        self.actions = list(actions)


class _Clicks:
    """The watch reading one window of the app through `_El`s: what lies
    under each click, each element's attributes and actions, and the app's
    status item bar."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.window = _El("AXWindow", at=_Locator("AXWindow", "title", "Demo"), AXTitle="Demo")
        self.extras = _El("AXMenuBar")
        self.pointed: _El | None = None
        self.watcher = _Watcher(_PID, _Deadline(1.0, lambda: 0.0))

        def read(element: object, name: str) -> object:
            if element is self.watcher._app:
                return self.extras if name == "AXExtrasMenuBar" else None
            return element.attributes.get(name) if isinstance(element, _El) else None

        monkeypatch.setattr(MacOS, "_copy_attribute", staticmethod(lambda element, name, **kwargs: read(element, name)))
        monkeypatch.setattr(MacOS, "_copy_attributes", staticmethod(
            lambda element, names, **kwargs: {name: read(element, name) for name in names}))
        monkeypatch.setattr(AS, "AXUIElementCopyActionNames", lambda element, _: (0, element.actions))
        monkeypatch.setattr(self.watcher, "_hit", lambda x, y: self.pointed)
        monkeypatch.setattr(self.watcher, "_locate", lambda element, place=True: element.at)

    def click(self, element: _El) -> None:
        self.pointed = element
        for kind in (AS.kCGEventLeftMouseDown, AS.kCGEventLeftMouseUp):
            event = AS.CGEventCreateMouseEvent(None, kind, (0, 0), AS.kCGMouseButtonLeft)
            AS.CGEventSetTimestamp(event, time.monotonic_ns())
            self.watcher._event(kind, event)

    def scroll(self) -> None:
        event = AS.CGEventCreateScrollWheelEvent(None, AS.kCGScrollEventUnitLine, 1, -3)
        AS.CGEventSetTimestamp(event, time.monotonic_ns())
        self.watcher._event(AS.kCGEventScrollWheel, event)

    def kept(self) -> list[tuple[str, str, _Locator | None, str | None]]:
        return [(seen.verb, seen.text, seen.target, seen.name) for seen in self.watcher.seen]


def test_a_control_clicked_after_scrolling_is_revealed_first(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _Clicks(monkeypatch)
    area = _El("AXScrollArea", app.window)
    far = _El("AXButton", area, at=_SAVE, actions=("AXPress",))
    near = _El("AXButton", app.window, at=_Locator("AXButton", "title", "Near"), actions=("AXPress",))

    app.scroll()
    app.click(far)
    app.click(far)
    app.scroll()
    app.click(near)

    assert [verb for verb, *_ in app.kept()] == ["reveal", "press", "press", "press"]
    assert app.watcher.seen[0].check(app.watcher.seen[1]) == _present(_SAVE)


def test_clicks_are_kept_as_the_step_each_control_takes(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _Clicks(monkeypatch)
    canvas = _El("AXImage", app.window, at=_Locator("AXImage", "description", "Canvas"))
    unknown = _El("AXGroup", app.window)
    close = _El("AXButton", app.window, actions=("AXPress",), AXSubrole="AXCloseButton", AXWindow=app.window)

    app.click(unknown)
    app.click(canvas)
    app.click(close)

    assert app.kept() == [("click", "", canvas.at, None), ("window", "close", app.window.at, None)]
    assert app.watcher.skipped == [{"event": "click", "reason": "no control under the pointer"}]


def test_a_pick_in_a_status_item_or_pop_up_menu_is_kept_as_one_step(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _Clicks(monkeypatch)
    status = _El("AXMenuBarItem", app.extras, AXDescription="Demo")
    status_menu = _El("AXMenu", status)
    opener = _El("AXMenuItem", status_menu, AXTitle="Open Demo", AXEnabled=True)
    theme = _Locator("AXPopUpButton", "title", "Theme")
    popup = _El("AXPopUpButton", app.window, at=theme, actions=("AXPress",))
    dark = _El("AXMenuItem", _El("AXMenu", popup), AXTitle="Dark", AXEnabled=True)

    app.click(status)
    app.click(opener)
    app.click(popup)
    app.click(dark)

    assert app.kept() == [("status_item", "Open Demo", None, "Demo"), ("set", "Dark", theme, None)]


def test_a_shortcut_of_one_menu_item_is_kept_as_a_search_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _App(monkeypatch)
    items = [{"steps": ["File", "New Note"], "at": [1, 0], "shortcut": "cmd+n"},
             {"steps": ["Edit", "Note"], "at": [2, 0]},
             {"steps": ["Window", "Close"], "at": [3, 0], "shortcut": "cmd+w"},
             {"steps": ["File", "Close"], "at": [1, 1], "shortcut": "cmd+shift+w"}]
    monkeypatch.setattr("macos_harness.watch.read_index", lambda finder, pid: SimpleNamespace(items=items))
    app.watcher._finder = SimpleNamespace()
    app.watcher._read_shortcuts()

    for key, flags in (("n", AS.kCGEventFlagMaskCommand), ("w", AS.kCGEventFlagMaskCommand),
                       ("w", AS.kCGEventFlagMaskCommand | AS.kCGEventFlagMaskShift),
                       ("k", AS.kCGEventFlagMaskCommand)):
        app.key(key, key, flags=flags)

    assert app.kept() == [("menu_search", "New Note"), ("menu_search", "Window > Close"),
                          ("menu_search", "File > Close"), ("key", "cmd+k")]


def test_a_watched_route_of_every_new_step_saves_and_replays(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MACOS_HARNESS_HOME", str(tmp_path))
    app = _Desk()
    canvas = _Locator("AXImage", "description", "Canvas")
    far = _Locator("AXButton", "title", "Far")
    theme = _Locator("AXPopUpButton", "title", "Theme")
    window = _Locator("AXWindow", "title", "Demo")
    app.window.add(_Node("AXImage", click=lambda: app.did("drew"), AXDescription="Canvas"),
                   _Node("AXScrollArea", app.button("went far", AXTitle="Far", frame=(0, 900, 80, 20)),
                         frame=(0, 100, 800, 200)),
                   _Node("AXPopUpButton", AXTitle="Theme", AXValue="Dark"))
    watcher = _Watcher(41, _Deadline(1.0, lambda: 0.0))
    watcher.seen = [
        _Seen("click", canvas, "", canvas),
        _Seen("reveal", far, "", None),
        _Seen("press", far, "", far, after=theme),
        _Seen("set", theme, "Dark", theme, after=theme),
        _Seen("status_item", None, "Open Demo", None, after=_Locator("AXStaticText", "title", "opened demo")),
        _Seen("menu_search", None, "New Note", None, after=_Locator("AXStaticText", "title", "new note")),
        _Seen("window", window, "close", None),
    ]
    goal = _Check("gone", window, timeout=1.0)
    steps = watcher.steps(goal)
    app.route._save(_Route("watched", _APP, "Demo", "2026-12-21T10:00:00.000+00:00", "1", "10",
                           _present(_Locator("AXStaticText", "title", "start")), goal, tuple(steps)))

    result = app.route.run("watched", app=_APP)

    assert [step.verb for step in steps] == ["click", "reveal", "press", "set", "status_item", "menu_search",
                                             "window"]
    assert (result.status, result.error) == ("done", None)
    assert app.log == ["drew", "revealed Far", "went far", "opened demo", "new note", "close Demo"]


def test_a_control_without_a_unique_label_is_found_inside_the_nearest_labeled_one(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A click on one of two "Delete" buttons, or on an unlabeled icon,
    could not be kept."""
    window = _El("AXWindow", AXTitle="Demo", AXFrame=(0, 0, 800, 600))
    account = _El("AXGroup", window, AXTitle="Account", AXFrame=(0, 0, 400, 100))
    delete = _El("AXButton", account, AXTitle="Delete", AXFrame=(10, 10, 80, 20))
    device = _El("AXGroup", window, AXTitle="Device", AXFrame=(0, 100, 400, 100))
    other = _El("AXButton", device, AXTitle="Delete", AXFrame=(10, 110, 80, 20))
    toolbar = _El("AXGroup", window, AXDescription="Toolbar", AXFrame=(0, 200, 400, 40))
    icons = [_El("AXButton", toolbar, AXFrame=(10 + 30 * index, 210, 20, 20)) for index in range(3)]
    table = _El("AXTable", window, AXTitle="Inbox", AXFrame=(0, 300, 400, 200))
    rows = [_El("AXRow", table, AXFrame=(0, 300 + 30 * index, 400, 30)) for index in range(3)]
    archive = _El("AXCheckBox", rows[1], AXFrame=(0, 330, 20, 20))
    invoice = _El("AXCell", rows[2], AXTitle="Invoice 1042, due Dec 21", AXFrame=(0, 360, 400, 30))
    badge = _El("AXButton", window, AXTitle="Inbox (3)", AXFrame=(0, 500, 80, 20))
    order = [window, account, delete, device, other, toolbar, *icons, table, *rows[:2], archive, rows[2], invoice, badge]

    def node(index: int, element: _El) -> dict[str, object]:
        x, y, width, height = element.attributes["AXFrame"]
        depth, parent = 0, element.attributes["AXParent"]
        while parent is not None:
            depth, parent = depth + 1, parent.attributes["AXParent"]
        return {"element_index": index, "depth": depth, "role": element.attributes["AXRole"],
                "title": element.attributes.get("AXTitle"), "description": element.attributes.get("AXDescription"),
                "frame": {"x": x, "y": y, "width": width, "height": height}}

    def ax_wait(**query: object) -> object:
        raise MacOSError("AX wait found 2 matches", code=ErrorCode.BAD_REQUEST)

    watcher = _Watcher(_PID, _Deadline(1.0, lambda: 0.0))
    watcher._finder = SimpleNamespace(
        get_app_state=lambda pid, **options: {"nodes": [node(index, element) for index, element in enumerate(order)],
                                              "coverage": {"complete": True}},
        _element=order.__getitem__, ax_wait=ax_wait, ax=SimpleNamespace(_search_key=Accessibility._search_key))
    monkeypatch.setattr(MacOS, "_copy_attributes", staticmethod(
        lambda element, names, **kwargs: {name: element.attributes.get(name) for name in names}))

    monkeypatch.setattr(MacOS, "_copy_attribute", staticmethod(
        lambda element, name, **kwargs: element.attributes.get(name)))

    assert watcher._locate(delete) == _Locator("AXButton", "title", "Delete",
                                               within=_Locator("AXGroup", "title", "Account"))
    assert watcher._locate(icons[1]) == _Locator("AXButton", within=_Locator("AXGroup", "description", "Toolbar"),
                                                 position=(1, 3))
    assert watcher._locate(icons[1], place=False) is None
    # Another message sits in the second row tomorrow: its place names neither it nor what is in it.
    assert watcher._locate(rows[1]) is None
    assert watcher._locate(archive) is None
    # The numbers in a row's label say which row it is; a badge's only count.
    assert watcher._locate(invoice).loose is False
    assert watcher._locate(badge) == _Locator("AXButton", "title", "Inbox (3)", loose=True)
