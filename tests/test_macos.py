from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple, Never

import pytest
import Quartz
import ScreenCaptureKit
from Foundation import NSURL

import macos_harness.capture as capture_module
import macos_harness.macos as macos_module
from macos_harness.capture import WindowCapture
from macos_harness.errors import ErrorCode
from macos_harness.macos import (
    _KEYCODES,
    ApplicationNotFoundError,
    FocusChangedError,
    MacOS,
    MacOSError,
    SearchMatches,
    _split_scroll_delta,
)
from macos_harness.native import NativeQueryResult
from macos_harness.ops import Operations
from macos_harness.receipts import (
    Acted,
    OperationError,
    Postcondition,
    equals,
    gone,
    present,
)

# Read at import, before the autouse `no_secure_input` fixture swaps it out.
real_secure_input_holder = macos_module._secure_input_holder


def _on_screen_windows(monkeypatch, *windows: tuple[int | float, ...]) -> list[dict[str, object]]:
    """Fake the window server's front-to-back on-screen list.

    Each entry is ``(pid, window_id, x, y, width, height)``, frontmost
    first, on the normal window layer unless a seventh item names one.
    """
    described = [
        {
            "kCGWindowOwnerPID": pid,
            "kCGWindowNumber": window_id,
            "kCGWindowBounds": {"X": x, "Y": y, "Width": width, "Height": height},
            "kCGWindowIsOnscreen": True,
            "kCGWindowLayer": layer[0] if layer else 0,
        }
        for pid, window_id, x, y, width, height, *layer in windows
    ]
    monkeypatch.setattr(
        macos_module.AS, "CGWindowListCopyWindowInfo", lambda options, relative: described
    )
    return described


class _Unattended(MacOS):
    """`MacOS` on a Mac nobody is using, so input to the app in front
    never waits on whoever is at the Mac running these tests."""

    @staticmethod
    def _since_person() -> float:
        return math.inf


class _ResumesAfterOneLook(MacOS):
    """`MacOS` on a Mac whose person pauses for the harness's first look
    and is using it again at every later one."""

    def __init__(self) -> None:
        super().__init__()
        self.looks = 0

    def _since_person(self) -> float:
        self.looks += 1
        return math.inf if self.looks == 1 else 0.0


class _Described(_Unattended):
    """`MacOS` whose window server describes a window by its number from
    ``described``, the list `_on_screen_windows` returns."""

    def __init__(self) -> None:
        super().__init__()
        self.described: list[dict[str, object]] = []

    def _window_description(self, window_id: int) -> dict[str, object] | None:
        return next(
            (entry for entry in self.described if entry["kCGWindowNumber"] == window_id), None
        )


def _found(*matches: dict[str, object], complete: bool = True) -> SearchMatches:
    """A search answer for a fake ``ax_search``: ``matches`` from a search
    that saw every candidate unless ``complete`` says it was cut short."""
    return SearchMatches(matches, complete=complete, visited=len(matches))


def test_render_tree() -> None:
    text = MacOS._render_tree(
        [
            {"element_index": 0, "depth": 0, "role": "AXApplication", "title": "Notes"},
            {
                "element_index": 1,
                "depth": 1,
                "role": "AXButton",
                "title": "Save",
                "url": "https://example.com/save",
                "actions": ["AXPress"],
            },
        ]
    )
    assert text.splitlines() == [
        '0 AXApplication title="Notes"',
        '  1 AXButton title="Save" actions=AXPress',
    ]


def test_split_scroll_delta_preserves_exact_total() -> None:
    assert _split_scroll_delta(-235, 100) == [-100, -100, -35]
    assert _split_scroll_delta(21, 10) == [10, 10, 1]
    assert _split_scroll_delta(0, 10) == [0]


def test_common_navigation_keys_are_supported() -> None:
    assert {_KEYCODES[name] for name in ("home", "end", "pageup", "pagedown")} == {
        115,
        116,
        119,
        121,
    }


class _FakeDate:
    """The one NSDate method `_launched_seconds_ago` reads."""

    def __init__(self, seconds_ago: float) -> None:
        self._seconds_ago = seconds_ago

    def timeIntervalSinceNow(self) -> float:
        return -self._seconds_ago


class _FakeRunningApp:
    """Minimal stand-in for NSRunningApplication: only what `_app_info`,
    `_resolve_app`'s exact-pid fast path, and match ranking ever touch."""

    def __init__(
        self,
        pid: int,
        *,
        name: str = "HelperApp",
        terminated: bool = False,
        launched_seconds_ago: float | None = None,
        bundle_id: str | None = None,
        path: str | None = None,
    ) -> None:
        self._pid = pid
        self._name = name
        self._terminated = terminated
        self._launched_seconds_ago = launched_seconds_ago
        self._bundle_id = bundle_id
        self._path = path

    def localizedName(self) -> str:
        return self._name

    def bundleIdentifier(self) -> str | None:
        return self._bundle_id

    def bundleURL(self) -> NSURL | None:
        return NSURL.fileURLWithPath_(self._path) if self._path is not None else None

    def processIdentifier(self) -> int:
        return self._pid

    def isTerminated(self) -> bool:
        return self._terminated

    def launchDate(self) -> _FakeDate | None:
        if self._launched_seconds_ago is None:
            return None
        return _FakeDate(self._launched_seconds_ago)


class _PidTable(MacOS):
    """AppKit's direct pid lookup answers ``direct``; the running-apps list
    holds ``listed`` and counts how often it is read."""

    def __init__(self, *, direct: _FakeRunningApp | None = None, listed=()) -> None:
        super().__init__()
        self.direct = direct
        self.listed = list(listed)
        self.listings = 0

    def _application_with_pid(self, pid: int) -> _FakeRunningApp | None:
        return self.direct

    def _running_applications(self) -> list[_FakeRunningApp]:
        self.listings += 1
        return self.listed


def test_resolve_app_exact_pid_hit_never_lists_the_running_apps() -> None:
    """A pid AppKit knows resolves directly, without listing every app."""
    mac = _PidTable(direct=_FakeRunningApp(4242, name="HelperApp"))

    app, info = mac._resolve_app(4242)

    assert (app, info["pid"], info["name"], mac.listings) == (mac.direct, 4242, "HelperApp", 0)


def test_resolve_app_exact_pid_miss_reads_the_running_apps_list_once() -> None:
    """AppKit's direct lookup missed 2 of 5 live Calculators the workspace
    listed, so a miss is checked against that list before it is reported."""
    listed = _FakeRunningApp(4242, name="Calculator")
    mac = _PidTable(listed=[_FakeRunningApp(7, name="Finder"), listed])

    app, info = mac._resolve_app(4242)

    assert (app, info["name"], mac.listings) == (listed, "Calculator", 1)


@pytest.mark.parametrize(
    ("direct", "listings"),
    [(None, 1), (_FakeRunningApp(4242, terminated=True), 0)],
    ids=["absent", "terminated"],
)
def test_resolve_app_exact_pid_not_running_carries_code_and_query(direct, listings) -> None:
    mac = _PidTable(direct=direct, listed=[_FakeRunningApp(7, name="Finder")])

    with pytest.raises(ApplicationNotFoundError, match="4242") as caught:
        mac._resolve_app(4242)

    assert (caught.value.code, caught.value.details["query"]) == (ErrorCode.APP_NOT_FOUND, 4242)
    assert mac.listings == listings


def test_resolve_app_string_pid_matches_only_that_exact_pid() -> None:
    mac = _PidTable(
        listed=[_FakeRunningApp(15012, name="Notes"), _FakeRunningApp(907, name="Terminal")]
    )

    # 501 is not running, and must not resolve to 15012 because "501" happens
    # to appear inside it.
    with pytest.raises(ApplicationNotFoundError, match="No running application matches"):
        mac._resolve_app("501")

    assert mac._resolve_app("907")[1]["pid"] == 907
    assert mac._resolve_app("note")[1]["pid"] == 15012


def test_resolve_app_string_query_still_enumerates_workspace(monkeypatch) -> None:
    """A name/bundle-id/path/stringified-pid query is unchanged: it still
    scans NSWorkspace.runningApplications(), never the exact-pid fast
    path."""
    mac = MacOS()
    fake_app = _FakeRunningApp(4242, name="HelperApp")

    class _FakeWorkspace:
        @staticmethod
        def sharedWorkspace() -> type[_FakeWorkspace]:
            return _FakeWorkspace

        @staticmethod
        def runningApplications() -> list[_FakeRunningApp]:
            return [fake_app]

    def _boom(pid: int) -> Never:
        raise AssertionError("string queries must never use the exact-pid fast path")

    class _FakeRunningApplication:
        runningApplicationWithProcessIdentifier_ = staticmethod(_boom)

    monkeypatch.setattr(macos_module, "NSWorkspace", _FakeWorkspace)
    monkeypatch.setattr(macos_module, "NSRunningApplication", _FakeRunningApplication)

    app, info = mac._resolve_app("HelperApp")

    assert app is fake_app
    assert info["pid"] == 4242


def test_resolve_app_last_app_reuse_passes_an_int_pid(monkeypatch) -> None:
    """Reusing `_last_app` (a falsy query with a prior resolution cached)
    must feed the exact-pid fast path an int, not a stringified one -- it
    benefits from the same identity lookup as an explicit int query."""
    mac = MacOS()
    mac._last_app = {"name": "HelperApp", "bundle_id": None, "pid": 4242, "path": None}
    fake_app = _FakeRunningApp(4242, name="HelperApp")

    seen: list[int] = []

    class _FakeRunningApplication:
        @staticmethod
        def runningApplicationWithProcessIdentifier_(pid: int) -> _FakeRunningApp | None:
            seen.append(pid)
            return fake_app

    class _FakeWorkspace:
        @staticmethod
        def sharedWorkspace() -> Never:
            raise AssertionError("must not enumerate for a cached last_app pid reuse")

    monkeypatch.setattr(macos_module, "NSRunningApplication", _FakeRunningApplication)
    monkeypatch.setattr(macos_module, "NSWorkspace", _FakeWorkspace)

    app, info = mac._resolve_app(None)

    assert app is fake_app
    assert info["pid"] == 4242
    assert seen == [4242]
    assert isinstance(seen[0], int)


@pytest.fixture
def messages_apps(monkeypatch):
    apps = [
        _FakeRunningApp(
            41, name="Messages", bundle_id="com.apple.messages.AssistantExtension",
            path="/System/Applications/Messages.app/Contents/PlugIns/Messages Assistant Extension.appex",
        ),
        _FakeRunningApp(
            42, name="Messages", bundle_id="com.apple.MobileSMS",
            path="/System/Applications/Messages.app",
        ),
    ]

    class Workspace:
        @staticmethod
        def sharedWorkspace() -> type[Workspace]:
            return Workspace

        @staticmethod
        def runningApplications() -> list[_FakeRunningApp]:
            return apps

        @staticmethod
        def frontmostApplication() -> None:
            return None

    class RunningApplication:
        @staticmethod
        def runningApplicationWithProcessIdentifier_(pid: int) -> _FakeRunningApp | None:
            return next((app for app in apps if app.processIdentifier() == pid), None)

    monkeypatch.setattr(macos_module, "NSWorkspace", Workspace)
    monkeypatch.setattr(macos_module, "NSRunningApplication", RunningApplication)
    mac = MacOS()
    _on_screen_windows(monkeypatch, (41, 101, 0, 0, 200, 200), (42, 102, 0, 0, 400, 400))
    return mac, apps


@pytest.mark.parametrize(
    ("selector", "window_id"),
    [
        ("Messages", 102),
        ("mEsSaGeS", 102),
        ("com.apple.MobileSMS", 102),
        ("/System/Applications/Messages.app", 102),
        ("com.apple.messages.AssistantExtension", 101),
        ("/System/Applications/Messages.app/Contents/PlugIns/Messages Assistant Extension.appex", 101),
        (41, 101),
        ("41", 101),
    ],
)
def test_windows_app_name_ignores_nested_extension_but_explicit_identity_does_not(
    messages_apps, selector, window_id,
) -> None:
    mac, _ = messages_apps
    assert [window["window_id"] for window in mac.windows(selector)] == [window_id]


@pytest.mark.parametrize(
    "other_path",
    [
        "/Applications/Messages.app",
        "/System/Applications/Messages.app",
        "/Applications/Other.app/Contents/PlugIns/Messages.appex",
    ],
)
def test_windows_app_name_keeps_distinct_windowed_apps_and_unrelated_extensions_ambiguous(
    messages_apps, other_path, monkeypatch,
) -> None:
    mac, apps = messages_apps
    apps.append(_FakeRunningApp(43, name="Messages", path=other_path))
    _on_screen_windows(
        monkeypatch,
        (41, 101, 0, 0, 200, 200),
        (42, 102, 0, 0, 400, 400),
        (43, 103, 0, 0, 300, 300),
    )
    with pytest.raises(MacOSError) as error:
        mac.windows("Messages")
    assert error.value.code == ErrorCode.APP_AMBIGUOUS
    assert {match["pid"] for match in error.value.details["matches"]} == {42, 43}


def test_windows_app_name_still_resolves_extension_without_containing_app(messages_apps) -> None:
    mac, apps = messages_apps
    apps.pop()
    assert [window["window_id"] for window in mac.windows("Messages")] == [101]


def test_doctor_reports_real_permission_preflights(monkeypatch) -> None:
    mac = MacOS()
    monkeypatch.setattr(mac, "is_accessibility_trusted", lambda: True)
    monkeypatch.setattr(
        mac,
        "_preflight_permission",
        lambda name: {
            "CGPreflightScreenCaptureAccess": True,
            "CGPreflightPostEventAccess": False,
        }[name],
    )
    monkeypatch.setattr(mac, "list_apps", lambda: [{"name": "Test"}])

    result = mac.doctor()

    assert result["permissions"] == {
        "accessibility": True,
        "screen_recording": True,
        "post_events": False,
        "automation": "per-target; requested by macOS on first Apple Event",
    }
    assert result["input_monitoring_required"] is False


def test_application_element_enables_enhanced_ax(monkeypatch) -> None:
    root = object()
    writes = []
    monkeypatch.setattr(
        macos_module.AS, "AXUIElementCreateApplication", lambda pid: root
    )
    monkeypatch.setattr(
        macos_module.AS,
        "AXUIElementCopyAttributeValue",
        lambda element, attribute, error: (0, False),
    )
    monkeypatch.setattr(
        macos_module.AS,
        "AXUIElementSetAttributeValue",
        lambda element, attribute, value: writes.append((element, attribute, value)),
    )
    timeouts = []
    monkeypatch.setattr(
        macos_module.AS,
        "AXUIElementSetMessagingTimeout",
        lambda element, timeout: timeouts.append((element, timeout)) or 0,
    )
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    assert MacOS._application_element(42, messaging_timeout=0.5) is root
    assert timeouts == [(root, 0.5)]
    assert writes == [(root, "AXEnhancedUserInterface", True)]

    writes.clear()
    assert MacOS._application_element(42, enhance=False) is root
    assert writes == []


@pytest.mark.parametrize("ships_electron", [True, False])
def test_ships_electron_reads_the_bundle_around_the_executable(tmp_path: Path, ships_electron: bool) -> None:
    contents = tmp_path / "Demo.app" / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    if ships_electron:
        (contents / "Frameworks" / "Electron Framework.framework").mkdir(parents=True)
    assert macos_module._ships_electron(contents / "MacOS" / "Demo") is ships_electron


class _Refused(NamedTuple):
    """The AXError an app answers a read with, in place of a value."""

    code: int


def _focus_ax(
    monkeypatch,
    mac: MacOS,
    data: dict[object, dict[str, object]],
    *,
    batch: bool,
    focused: object,
) -> list[str]:
    """Answer `_focus_sample`'s AX reads from ``data`` -- ``{element:
    {attribute: value}}``, a missing attribute being AX's own "no value"
    -- at the ApplicationServices boundary, so the real readers run. With
    ``batch`` an element's batch read answers every slot at once, error
    sentinels included; without it the batch call is unsupported and the
    readers fall back to single reads. Only ``focused`` may be read in a
    batch: Safari answers a batched root read with no element while
    single reads find it, so the sample must never batch anything else.
    Returns the attribute names requested, in order, appended to as the
    sample runs."""
    AS = macos_module.AS
    requested: list[str] = []

    def answer(element, name):
        value = data[element].get(name, _Refused(AS.kAXErrorNoValue))
        return (value.code, None) if isinstance(value, _Refused) else (0, value)

    def copy_attribute(element, name, _out):
        requested.append(name)
        return answer(element, name)

    def copy_attributes(element, names, options, _out):
        if not batch:
            return AS.kAXErrorNotImplemented, None
        assert element is focused, "only the focused element is read in a batch"
        requested.extend(names)
        values = []
        for name in names:
            error, value = answer(element, name)
            values.append(
                value if error == 0 else AS.AXValueCreate(AS.kAXValueAXErrorType, error)
            )
        return 0, values

    monkeypatch.setattr(AS, "AXUIElementCopyAttributeValue", copy_attribute)
    monkeypatch.setattr(AS, "AXUIElementCopyMultipleAttributeValues", copy_attributes)
    monkeypatch.setattr(mac, "_frontmost_app", lambda: {"name": "Demo", "pid": 42})
    return requested


@pytest.mark.parametrize("batch", [True, False], ids=["batch", "single-reads"])
def test_focus_sample_reads_the_focused_element_without_enhancing_ax(monkeypatch, batch) -> None:
    mac = MacOS()
    root, window, field = object(), object(), object()
    roots: list[dict[str, object]] = []
    data: dict[object, dict[str, object]] = {
        root: {"AXFocusedWindow": window, "AXFocusedUIElement": field},
        window: {"AXTitle": "Login"},
        field: {"AXRole": "AXTextField", "AXValue": "hello", "AXNumberOfCharacters": 5},
    }

    def fake_root(pid, **kwargs):
        roots.append({"pid": pid, **kwargs})
        return root

    monkeypatch.setattr(mac, "_application_element", fake_root)
    requested = _focus_ax(monkeypatch, mac, data, batch=batch, focused=field)

    # An ordinary field has no subrole to report, which is an absence,
    # not a refusal: the sample goes on to read its details.
    assert mac._focus_sample(42) == {
        "frontmost_pid": 42,
        "window": "Login",
        "focused": {"role": "AXTextField", "value": "hello", "characters": 5},
    }
    assert roots == [{"pid": 42, "enhance": False}]

    # A password field reports its identity only: its value, length and
    # selection are never even requested from the app.
    data[field] = {
        "AXRole": "AXTextField",
        "AXSubrole": "AXSecureTextField",
        "AXTitle": "Password",
        "AXValue": "hunter2",
        "AXNumberOfCharacters": 7,
    }
    requested.clear()
    assert mac._focus_sample(42)["focused"] == {
        "role": "AXTextField",
        "subrole": "AXSecureTextField",
    }
    assert not {"AXValue", "AXNumberOfCharacters", "AXSelectedTextRange"} & set(requested)

    # Nothing focused is an absence too.
    data[root] = {}
    assert mac._focus_sample(42) == {"frontmost_pid": 42, "window": None, "focused": None}


@pytest.mark.parametrize("batch", [True, False], ids=["batch", "single-reads"])
@pytest.mark.parametrize(
    ("refused", "code"),
    [
        ("AXFocusedUIElement", -25204),  # kAXErrorCannotComplete: the app did not answer
        ("AXTitle", -25202),  # kAXErrorInvalidUIElement: the window is gone
        ("AXValue", -25211),  # kAXErrorAPIDisabled
    ],
)
def test_focus_sample_raises_on_a_refused_read_instead_of_reporting_an_absence(
    monkeypatch, batch, refused, code
) -> None:
    """A refused read is no observation at all -- the whole sample fails
    -- never a sample in which the field happens to be missing, which a
    receipt would count as focus having moved."""
    mac = MacOS()
    root, window, field = object(), object(), object()
    data: dict[object, dict[str, object]] = {
        root: {"AXFocusedWindow": window, "AXFocusedUIElement": field},
        window: {"AXTitle": "Login"},
        field: {"AXRole": "AXTextField", "AXValue": "hello", "AXNumberOfCharacters": 5},
    }
    for element in data.values():
        if refused in element:
            element[refused] = _Refused(code)
    monkeypatch.setattr(mac, "_application_element", lambda pid, **kwargs: root)
    _focus_ax(monkeypatch, mac, data, batch=batch, focused=field)

    with pytest.raises(MacOSError) as excinfo:
        mac._focus_sample(42)
    assert excinfo.value.code == ErrorCode.AX_ERROR
    assert excinfo.value.details["ax_error"] == code
    assert "hello" not in str(excinfo.value)


@pytest.mark.parametrize("batch", [True, False], ids=["batch", "single-reads"])
def test_focus_sample_requests_no_text_after_a_refused_secure_field_check(
    monkeypatch, batch
) -> None:
    """Only a subrole the app actually reported can clear a field for its
    value, selection and length to be read: a refused subrole read fails
    the sample before any of them is requested."""
    mac = MacOS()
    root, window, field = object(), object(), object()
    data: dict[object, dict[str, object]] = {
        root: {"AXFocusedWindow": window, "AXFocusedUIElement": field},
        window: {"AXTitle": "Login"},
        field: {
            "AXRole": "AXTextField",
            "AXSubrole": _Refused(macos_module.AS.kAXErrorCannotComplete),
            "AXValue": "hunter2",
            "AXNumberOfCharacters": 7,
        },
    }
    monkeypatch.setattr(mac, "_application_element", lambda pid, **kwargs: root)
    requested = _focus_ax(monkeypatch, mac, data, batch=batch, focused=field)

    with pytest.raises(MacOSError):
        mac._focus_sample(42)
    assert "AXSubrole" in requested
    assert not {"AXValue", "AXNumberOfCharacters", "AXSelectedTextRange"} & set(requested)


def _bounded_tree(monkeypatch, mac: MacOS, root: object, children: dict, data: dict) -> dict[object, list[str]]:
    """Serve a fake AX tree through the bounded-walk fallback: the app's
    own search predicate is unsupported, so every query walks ``children``
    from ``root`` and reads each element's attributes from ``data``, where
    a `_Refused` value is a read the app refused with that AXError.
    Returns the names read from each element, in order."""
    asked: dict[object, list[str]] = {}
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(mac, "_application_element", lambda pid, **kwargs: root)
    monkeypatch.setattr(mac, "_is_ax_element", lambda value: value in data)
    monkeypatch.setattr(
        mac,
        "_copy_attribute",
        lambda element, attribute, **kwargs: (
            children.get(element, [])
            if attribute in {"AXChildren", "AXWindows"}
            else None
        ),
    )

    def fake_attributes(element, attributes):
        values = {
            **data.get(element, {}),
            "AXChildren": children.get(element),
            "AXWindows": None,
        }
        read = {attribute: values.get(attribute) for attribute in attributes}
        asked.setdefault(element, []).extend(read)
        return macos_module._AttributeValues(
            ((name, None if isinstance(value, _Refused) else value) for name, value in read.items()),
            failures=((name, value.code) for name, value in read.items() if isinstance(value, _Refused)),
        )

    monkeypatch.setattr(mac, "_copy_attributes", fake_attributes)
    monkeypatch.setattr(mac, "_actions", lambda element: [])
    monkeypatch.setattr(
        macos_module.AS,
        "AXUIElementCopyParameterizedAttributeValue",
        lambda *args: (
            macos_module.AS.kAXErrorParameterizedAttributeUnsupported,
            None,
        ),
    )
    return asked


def test_ax_query_falls_back_to_a_bounded_tree(monkeypatch) -> None:
    mac = MacOS()
    root, button, group, match, too_deep = (object() for _ in range(5))
    children = {root: [button, group], group: [match, too_deep]}
    data = {
        button: {"AXRole": "AXButton", "AXTitle": "Save"},
        group: {"AXRole": "AXGroup"},
        match: {"AXRole": "AXStaticText", "AXValue": "Alessia playlist"},
        too_deep: {"AXRole": "AXStaticText", "AXValue": "Alessia too deep"},
    }
    _bounded_tree(monkeypatch, mac, root, children, data)

    results = mac.ax.query(
        app="Spotify",
        text="Alessia",
        limit=20,
        max_nodes=4,
        include_actions=False,
    )

    assert results == [
        {
            "element_index": 4,
            "role": "AXStaticText",
            "value": "Alessia playlist",
            "pid": 42,
        }
    ]
    # max_nodes stopped the walk one node short, so the fifth element was
    # never examined and this list may not be every match.
    assert results.complete is False
    assert results.visited == 4


def test_a_search_for_values_describes_a_password_field_without_requesting_its_value(monkeypatch) -> None:
    """AppKit answers a password field's AXValue with one bullet per
    character, so even asking for it tells its length. A search over
    values describes the field it matches by role and subrole only."""
    mac = MacOS()
    root, password, name = (object() for _ in range(3))
    children = {root: [password, name]}
    data = {
        root: {"AXRole": "AXWindow"},
        password: {"AXRole": "AXTextField", "AXSubrole": "AXSecureTextField", "AXValue": "\uf79a" * 7},
        name: {"AXRole": "AXTextField", "AXValue": "Ada"},
    }
    asked = _bounded_tree(monkeypatch, mac, root, children, data)

    matches = mac.ax_search(app="Demo", attributes=macos_module._AX_ATTRIBUTES, include_actions=False)

    assert [(match.get("subrole"), match.get("value")) for match in matches] == [
        ("AXSecureTextField", None),
        (None, "Ada"),
    ]
    assert not macos_module._SENSITIVE_ATTRIBUTES & set(asked[password])


def test_ax_search_fallback_keeping_handles_registers_only_its_matches(monkeypatch) -> None:
    """After fallback searches that keep earlier handles, the handles that
    resolve are exactly the ones the searches returned, each naming its match."""
    mac = MacOS()
    root, button, match = (object() for _ in range(3))
    children = {root: [button, match]}
    data = {
        root: {"AXRole": "AXWindow"},
        button: {"AXRole": "AXButton", "AXTitle": "Save"},
        match: {"AXRole": "AXStaticText", "AXValue": "Alessia playlist"},
    }
    _bounded_tree(monkeypatch, mac, root, children, data)

    returned = [
        found["element_index"]
        for _ in range(3)
        for found in mac.ax_search(
            app="Spotify", text="Alessia", include_actions=False, reset_elements=False
        )
    ]

    def resolves(index: int) -> bool:
        try:
            mac.ax.raw(index)
        except MacOSError as error:
            if error.code != ErrorCode.ELEMENT_UNKNOWN:
                raise
            return False
        return True

    assert [mac.ax.raw(index) for index in returned] == [match, match, match]
    assert [index for index in range(max(returned) + 1) if resolves(index)] == returned


@pytest.mark.parametrize(
    "condition",
    (
        present(app="Demo", title="Save", timeout=1),
        equals(value=False, app="Demo", title="Save", timeout=1),
        gone(app="Demo", title="Absent", timeout=1),
    ),
)
def test_expect_never_enables_app_accessibility_features(monkeypatch, condition: Postcondition) -> None:
    mac = MacOS()
    root, save = object(), object()
    data = {
        root: {"AXRole": "AXApplication", "AXEnhancedUserInterface": False},
        save: {"AXRole": "AXButton", "AXTitle": "Save", "AXValue": False},
    }
    info = {"pid": 42, "name": "Demo", "bundle_id": None, "path": None}
    identity = macos_module._AppIdentity(42, None, 1000.0, "Demo", None)
    monkeypatch.setattr(mac, "_resolve_app", lambda app: (None, info))
    monkeypatch.setattr(mac, "_identity_from_info", lambda app_info: identity)
    monkeypatch.setattr(mac, "_process_identity", lambda app: identity)
    _bounded_tree(monkeypatch, mac, root, {root: [save]}, data)
    monkeypatch.setattr(mac, "_application_element", MacOS._application_element)
    monkeypatch.setattr(macos_module.AS, "AXUIElementCreateApplication", lambda pid: root)
    monkeypatch.setattr(
        macos_module.AS,
        "AXUIElementCopyAttributeValue",
        lambda element, attribute, out: (0, data[element].get(attribute)),
    )

    def set_attribute(element, attribute, value):
        data[element][attribute] = value
        return 0

    monkeypatch.setattr(macos_module.AS, "AXUIElementSetAttributeValue", set_attribute)
    clock = iter(range(100))

    def monotonic():
        return next(clock) * 0.01

    monkeypatch.setattr(macos_module.time, "monotonic", monotonic)
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)
    mac.do = Operations(mac, _monotonic=monotonic)

    receipt = mac.do.expect(condition)

    assert data[root]["AXEnhancedUserInterface"] is False
    assert receipt.verified is True
    assert receipt.acted is Acted.NO
    assert receipt.changed is None


def test_unsupported_fallback_predicate_never_matches_unrelated_controls(monkeypatch) -> None:
    mac = MacOS()
    root, save = object(), object()
    data = {save: {"AXRole": "AXButton", "AXTitle": "Save"}}
    _bounded_tree(monkeypatch, mac, root, {root: [save]}, data)

    with pytest.raises(MacOSError, match="AXHeadingSearchKey") as caught:
        mac.ax.query(
            app="Pages", search_key="AXHeadingSearchKey", include_actions=False
        )

    assert caught.value.code == ErrorCode.UNSUPPORTED_OP


def test_exact_title_rejects_substring_and_case_twins(monkeypatch) -> None:
    """Substring ``text`` is how an agent finds things; an exact ``title``
    is how it proves it found the right one. "Save" must not resolve to
    "Save As…" or "save", and the walk must say it saw every node."""
    mac = MacOS()
    root, save, save_as, lower = (object() for _ in range(4))
    children = {root: [save_as, lower, save]}
    data = {
        save: {"AXRole": "AXButton", "AXTitle": "Save"},
        save_as: {"AXRole": "AXButton", "AXTitle": "Save As…"},
        lower: {"AXRole": "AXStaticText", "AXTitle": "save"},
    }
    _bounded_tree(monkeypatch, mac, root, children, data)

    loose = mac.ax.query(app="Pages", text="save", include_actions=False)
    exact = mac.ax.query(app="Pages", title="Save", include_actions=False)

    assert [match["title"] for match in loose] == ["Save As…", "save", "Save"]
    assert [match["title"] for match in exact] == ["Save"]
    assert exact.complete is True
    assert exact.visited == 4


def test_exact_identifier_twins_are_ambiguous_not_first_match(monkeypatch) -> None:
    """Two elements with the same identifier is exactly the situation an
    exact selector exists to expose; ``wait`` must refuse rather than
    act on whichever the walk reached first."""
    mac = MacOS()
    root, first, second = (object() for _ in range(3))
    children = {root: [first, second]}
    data = {
        first: {"AXRole": "AXButton", "AXIdentifier": "_NS:9", "AXTitle": "OK"},
        second: {"AXRole": "AXButton", "AXIdentifier": "_NS:9", "AXTitle": "Cancel"},
    }
    _bounded_tree(monkeypatch, mac, root, children, data)

    with pytest.raises(MacOSError, match="found 2 matches") as exc_info:
        mac.ax.wait(app="Pages", identifier="_NS:9", timeout=0)

    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["count"] == 2


def test_strict_wait_never_trusts_one_match_from_a_cut_search(monkeypatch) -> None:
    """One match from a walk ``max_nodes`` stopped early may have a twin
    in the part the walk never reached. A substring wait keeps its
    first-match contract; an exact wait keeps polling and times out with
    the bound that stopped the search."""
    mac = MacOS()
    match = {"element_index": 4, "role": "AXButton", "title": "Save"}
    monkeypatch.setattr(mac, "ax_search", lambda **kwargs: _found(match, complete=False))
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    assert mac.ax.wait(app="Pages", text="Save", timeout=0) == match

    with pytest.raises(MacOSError, match="before a complete search") as exc_info:
        mac.ax.wait(app="Pages", title="Save", timeout=0, max_nodes=300)

    assert exc_info.value.code == ErrorCode.TIMEOUT
    assert exc_info.value.details == {
        "timeout": 0,
        "polls": 1,
        "query": {"title": "Save", "app": "Pages", "visible_only": True},
        "complete": False,
        "visited": 1,
        "max_nodes": 300,
        "partial": [],
        "unanswered": 0,
    }


@pytest.mark.parametrize("failure", ["children", "batch"])
def test_strict_wait_rejects_a_branch_that_refused_its_children(monkeypatch, failure) -> None:
    mac = MacOS()
    root, save, blocked = (object() for _ in range(3))
    data = {
        root: {
            "AXRole": "AXApplication",
            "AXChildren": [save, blocked],
        },
        save: {
            "AXRole": "AXButton",
            "AXTitle": "Save",
        },
        blocked: {
            "AXRole": "AXGroup",
            "AXChildren": _Refused(macos_module.AS.kAXErrorCannotComplete) if failure == "children" else [],
        },
    }
    copy_attributes = mac._copy_attributes
    _bounded_tree(monkeypatch, mac, root, {root: [save, blocked]}, data)
    monkeypatch.setattr(mac, "_copy_attributes", copy_attributes)
    _focus_ax(monkeypatch, mac, data, batch=False, focused=root)
    if failure == "batch":
        monkeypatch.setattr(
            macos_module.AS, "AXUIElementCopyMultipleAttributeValues",
            lambda element, *args: (
                macos_module.AS.kAXErrorCannotComplete if element is blocked
                else macos_module.AS.kAXErrorNotImplemented, None
            ),
        )

    with pytest.raises(MacOSError, match="complete search") as caught:
        mac.ax.wait(app="Pages", title="Save", timeout=0)

    assert caught.value.code == ErrorCode.TIMEOUT
    assert caught.value.details["complete"] is False


@pytest.mark.parametrize(
    ("code", "complete"),
    [
        pytest.param(macos_module.AS.kAXErrorFailure, True, id="app-cannot-produce-it"),
        pytest.param(macos_module.AS.kAXErrorInvalidUIElement, False, id="element-vanished"),
        pytest.param(macos_module.AS.kAXErrorCannotComplete, False, id="app-did-not-answer"),
    ],
)
def test_a_refused_read_leaves_a_search_incomplete_only_when_it_can_hide_a_match(
    monkeypatch, code, complete
) -> None:
    """The Dock answers a read of an item's description with
    kAXErrorFailure: no read ever returns that value, so no search can
    match on it, and the walk that met it still saw every match. An
    element that vanished mid-read, or an app that did not answer, may
    hide one."""
    mac = MacOS()
    root, save, item = (object() for _ in range(3))
    data = {
        save: {"AXRole": "AXButton", "AXTitle": "Save"},
        item: {"AXRole": "AXDockItem", "AXTitle": _Refused(code)},
    }
    _bounded_tree(monkeypatch, mac, root, {root: [save, item]}, data)

    matches = mac.ax.query(app="Pages", text="Save", include_actions=False)

    assert [match["title"] for match in matches] == ["Save"]
    assert matches.complete is complete


def test_repeated_child_at_the_node_budget_is_still_complete(monkeypatch) -> None:
    mac = MacOS()
    root, save = object(), object()
    data = {save: {"AXRole": "AXButton", "AXTitle": "Save"}}
    _bounded_tree(monkeypatch, mac, root, {root: [save, save]}, data)

    matches = mac.ax.query(
        app="Pages", title="Save", max_nodes=2, include_actions=False
    )

    assert [match["title"] for match in matches] == ["Save"]
    assert matches.complete is True


def test_wait_gone_never_certifies_absence_from_a_cut_search(monkeypatch) -> None:
    """An empty result from a walk that stopped at ``max_nodes`` says
    nothing about the unseen part, so it must not count toward the two
    empty polls that confirm the match is gone."""
    mac = MacOS()
    monkeypatch.setattr(mac, "ax_search", lambda **kwargs: _found(complete=False))
    clock = iter(range(100))
    monkeypatch.setattr(macos_module.time, "monotonic", lambda: next(clock) * 0.01)
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    with pytest.raises(MacOSError, match="two consecutive empty polls") as exc_info:
        mac.ax.wait_gone("Not Now", app="Chrome", timeout=0.025, max_nodes=300)

    assert exc_info.value.code == ErrorCode.TIMEOUT
    assert exc_info.value.details == {
        "timeout": 0.025,
        "consecutive_empty_polls": 0,
        "complete": False,
        "visited": 0,
        "max_nodes": 300,
        "partial": [],
        "unanswered": 0,
    }


@pytest.mark.parametrize("field", ["title", "identifier", "description"])
def test_exact_selectors_reject_empty_strings(monkeypatch, field: str) -> None:
    """An empty exact selector can never equal an attribute a search
    keeps, so it is a bad request, not a silent never-match -- decided
    before the app is even resolved."""
    mac = MacOS()
    monkeypatch.setattr(mac, "_pid", _fail_if_called)
    monkeypatch.setattr(mac, "_acquire_native", _fail_if_called)

    with pytest.raises(MacOSError, match=f"{field} must be a non-empty str") as exc_info:
        mac.ax.query(app="Pages", **{field: ""})

    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["parameter"] == field


def test_exact_selector_alone_scopes_a_cross_app_search(monkeypatch) -> None:
    """A cross-app search needs something to look for; an exact selector
    is that something even without substring ``text``."""
    mac = MacOS()
    arguments = {}

    def fake_search_all(**kwargs):
        arguments.update(kwargs)
        return _found()

    monkeypatch.setattr(mac, "ax_search_all", fake_search_all)

    mac.ax.query_all(identifier="_NS:9", apps="Pages")

    assert arguments["text"] is None
    assert arguments["identifier"] == "_NS:9"


def test_safe_ax_fallback_does_not_read_values(monkeypatch) -> None:
    mac = MacOS()
    root, button = object(), object()
    requested = []
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(mac, "_application_element", lambda pid, **kwargs: root)
    monkeypatch.setattr(mac, "_is_ax_element", lambda value: value is button)

    def fake_attributes(element, attributes):
        requested.append(tuple(attributes))
        values = {
            root: {"AXRole": "AXApplication", "AXChildren": [button]},
            button: {"AXRole": "AXButton", "AXTitle": "Use Password"},
        }[element]
        return macos_module._AttributeValues(
            (attribute, values.get(attribute)) for attribute in attributes
        )

    monkeypatch.setattr(mac, "_copy_attributes", fake_attributes)
    monkeypatch.setattr(mac, "_actions", lambda element: [])
    monkeypatch.setattr(
        macos_module.AS,
        "AXUIElementCopyParameterizedAttributeValue",
        lambda *args: (
            macos_module.AS.kAXErrorParameterizedAttributeUnsupported,
            None,
        ),
    )

    results = mac.ax.query(
        app="Chrome",
        text="Use Password",
        attributes=mac.ax._SAFE_ATTRIBUTES,
        include_actions=False,
    )

    assert results[0]["title"] == "Use Password"
    assert all("AXValue" not in attributes for attributes in requested)


def test_snapshot_tree_can_preserve_earlier_element_handles(monkeypatch) -> None:
    mac = MacOS()
    first, second = object(), object()
    monkeypatch.setattr(
        mac,
        "_copy_attributes",
        lambda element, attributes: macos_module._AttributeValues(
            (attribute, "AXApplication" if attribute == "AXRole" else None)
            for attribute in attributes
        ),
    )
    monkeypatch.setattr(mac, "_actions", lambda element: [])

    first_snapshot = mac._snapshot_tree(
        first,
        max_depth=1,
        max_nodes=2,
        include_menu_bar=False,
        attributes=("AXRole",),
    )
    second_snapshot = mac._snapshot_tree(
        second,
        max_depth=1,
        max_nodes=2,
        include_menu_bar=False,
        attributes=("AXRole",),
        reset_elements=False,
    )

    assert [node["element_index"] for node in first_snapshot.nodes] == [0]
    assert [node["element_index"] for node in second_snapshot.nodes] == [1]
    assert mac._element(0) is first
    assert mac._element(1) is second


def test_cleared_element_handles_never_alias() -> None:
    mac = MacOS()
    old_index = mac._remember_element(object())
    mac._elements = {}
    new_element = object()
    new_index = mac._remember_element(new_element)

    assert new_index > old_index
    assert mac._element(new_index) is new_element
    with pytest.raises(MacOSError, match="Unknown element index"):
        mac._element(old_index)


class _ProbedMac(MacOS):
    """A Mac whose sweep's up-front answer probe reports ``silent`` as the
    apps that cannot answer, and whose window list reports ``showing`` as
    the apps with a window on screen, so a test's scripted per-app search
    decides every other app's outcome."""

    def __init__(self, silent: frozenset[int] = frozenset(), *, showing: frozenset[int] = frozenset()) -> None:
        super().__init__()
        self.silent = silent
        self.showing = showing

    def _unanswered_pids(self, pids) -> frozenset[int]:
        return self.silent

    def _onscreen_window_owners(self) -> frozenset[int]:
        return self.showing


def test_ax_query_all_scans_every_app_without_mutating_targets(monkeypatch) -> None:
    mac = _ProbedMac()
    apps = [
        {"name": "First", "bundle_id": "one", "pid": 1, "path": "/First"},
        {"name": "Blocked", "bundle_id": "two", "pid": 2, "path": "/Blocked"},
        {
            "name": "Messages",
            "bundle_id": "com.apple.MobileSMS",
            "pid": 99,
            "path": "/Messages",
        },
        {"name": "Third", "bundle_id": "three", "pid": 3, "path": "/Third"},
    ]
    elements = {1: object(), 99: object(), 3: object()}
    calls = []
    original_target = {"name": "Current", "bundle_id": "current", "pid": 7}
    mac._last_app = original_target
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "list_apps", lambda: apps)

    def fake_search(*, app_pid, limit, reset_elements, attributes, **kwargs):
        calls.append(
            (
                app_pid,
                limit,
                reset_elements,
                tuple(attributes),
                kwargs["messaging_timeout"],
                kwargs["enhance"],
            )
        )
        if app_pid == 2:
            raise MacOSError("inaccessible")
        index = mac._remember_element(elements[app_pid])
        return _found({"element_index": index, "role": "AXButton"})

    monkeypatch.setattr(mac, "ax_search", fake_search)

    results = mac.ax.query_all("Not Now", limit=2)

    assert [result["app"]["pid"] for result in results] == [1, 99]
    assert [call[:3] for call in calls] == [
        (1, 2, False),
        (2, 1, False),
        (99, 1, False),
    ]
    assert all("AXValue" not in call[3] for call in calls)
    assert all(call[4:] == (0.5, False) for call in calls)
    assert mac._element(0) is elements[1]
    assert mac._element(1) is elements[99]
    assert mac._last_app is original_target

    with pytest.raises(MacOSError, match="requires non-empty text"):
        mac.ax.query_all()
    with pytest.raises(MacOSError, match="at least one"):
        mac.ax.query_all("Not Now", apps=[])


@pytest.mark.parametrize("method", ["wait", "wait_gone"])
@pytest.mark.parametrize("gap", ["its search failed", "it did not answer"])
def test_cross_app_wait_cannot_certify_a_search_that_skipped_an_app(monkeypatch, method, gap) -> None:
    """One app left unsearched while it shows a window -- its search
    failed, or it did not answer the up-front probe and was skipped
    without a search -- leaves the sweep incomplete, so a wait can neither
    confirm nor rule out a match."""
    silent = frozenset({2}) if gap == "it did not answer" else frozenset()
    mac = _ProbedMac(silent, showing=frozenset({1, 2}))
    apps = [{"name": "Readable", "pid": 1}, {"name": "Unreadable", "pid": 2}]
    answer = _found({"element_index": 7, "role": "AXButton", "title": "Save"}) if method == "wait" else _found()
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "list_apps", lambda: apps)
    searched = []

    def search(*, app_pid, **kwargs):
        searched.append(app_pid)
        if app_pid == 2:
            raise MacOSError("Unreadable app", code=ErrorCode.AX_ERROR)
        return answer

    monkeypatch.setattr(mac, "ax_search", search)
    clock = iter(range(100))
    monkeypatch.setattr(macos_module.time, "monotonic", lambda: next(clock) * 0.1)
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    with pytest.raises(MacOSError, match="timed out") as failure:
        getattr(mac.ax, method)(all_apps=True, title="Save", timeout=0.3)

    assert failure.value.code == ErrorCode.TIMEOUT
    assert failure.value.details["complete"] is False
    assert failure.value.details["unanswered"] == 1
    # An app that did not answer the probe costs no search of its own.
    assert (2 in searched) == (not silent)


class _TwoAppMac(_ProbedMac):
    """A Mac running Readable (pid 1), whose every search finds
    ``answer``, and Unreadable (pid 2), which a sweep cannot search: its
    search fails, or it is ``silent`` and never searched."""

    def __init__(self, answer: SearchMatches, *, silent: frozenset[int], showing: frozenset[int]) -> None:
        super().__init__(silent, showing=showing)
        self.answer = answer

    def _ensure_accessibility(self) -> None:
        return None

    def list_apps(self) -> list[dict[str, object]]:
        return [{"name": "Readable", "pid": 1}, {"name": "Unreadable", "pid": 2}]

    def ax_search(self, *, app_pid: int | None = None, **options: object) -> SearchMatches:
        if app_pid == 2:
            raise MacOSError("Unreadable app", code=ErrorCode.AX_ERROR)
        return self.answer


@pytest.mark.parametrize("gap", ["its search failed", "it did not answer"])
def test_cross_app_wait_settles_past_an_unsearched_app_with_no_window(gap) -> None:
    """What an app shows lives in its windows on screen, so one with none
    hides nothing from a sweep of what is on screen: leaving it unsearched
    stops no wait from confirming a match, or that the match is gone."""
    silent = frozenset({2}) if gap == "it did not answer" else frozenset()
    save = {"element_index": 7, "role": "AXButton", "title": "Save"}
    present = _TwoAppMac(_found(save), silent=silent, showing=frozenset({1}))
    absent = _TwoAppMac(_found(), silent=silent, showing=frozenset({1}))

    assert present.ax.wait(all_apps=True, title="Save", timeout=0)["app"]["pid"] == 1
    assert absent.ax.wait_gone(all_apps=True, title="Save", timeout=5, interval=0.01) is None


def test_ax_role_aliases_and_app_selectors_fail_closed(monkeypatch) -> None:
    mac = MacOS()
    arguments = {}

    def fake_search_all(**kwargs):
        arguments.update(kwargs)
        return _found()

    monkeypatch.setattr(mac, "ax_search_all", fake_search_all)

    mac.ax.query_all("Not Now", role="text_field", apps="Safari")

    assert arguments["text"] == "Not Now"
    assert arguments["search_key"] == "AXTextFieldSearchKey"
    assert arguments["apps"] == ("Safari",)
    assert mac.ax._search_key(None, "any") == "AXAnyTypeSearchKey"

    with pytest.raises(MacOSError, match="Unknown AX role 'buton'; did you mean AXButton"):
        mac.ax.query_all("Not Now", role="buton")
    with pytest.raises(MacOSError, match="role or search_key"):
        mac.ax.query_all(
            "Not Now",
            role="button",
            search_key="AXAnyTypeSearchKey",
        )
    with pytest.raises(MacOSError, match="at least one"):
        mac._normalize_apps([])


@pytest.mark.parametrize("search_key", sorted(macos_module._AX_SEARCH_ROLES))
def test_ax_role_accepts_the_ax_role_name_a_match_reports(search_key) -> None:
    """A match reports its role as "AXButton", so an agent passes that
    straight back: every role the friendly names cover answers to its AX
    name too."""
    arguments = {}

    def sweep(**kwargs):
        arguments.update(kwargs)
        return _found()

    mac = _ScriptedAX(sweep=sweep)

    mac.ax.query_all("Done", role=macos_module._AX_SEARCH_ROLES[search_key])

    assert arguments["search_key"] == search_key


def _app_search(monkeypatch, children: dict, data: dict) -> None:
    """Serve the app's own search predicate over a `_bounded_tree`: the
    descendants of the root's windows, in order, of the role the
    predicate's key names (any kind for the any-type key) and holding its
    text; a visible-only search leaves out an element marked
    ``"offscreen"``. Like a real app's search it never returns windows."""

    def descendants(element):
        for child in children.get(element, []):
            yield child
            yield from descendants(child)

    def search(root, attribute, predicate, _):
        role = macos_module._AX_SEARCH_ROLES.get(predicate["AXSearchKey"])
        text = predicate.get("AXSearchText", "").casefold()
        found = [
            element
            for element in descendants(root)
            if data[element]["AXRole"] != "AXWindow"
            and role in {None, data[element]["AXRole"]}
            and not (predicate["AXVisibleOnly"] and data[element].get("offscreen"))
            and any(text in value.casefold() for value in data[element].values() if isinstance(value, str))
        ]
        limit = predicate["AXResultsLimit"]
        return macos_module._AX_SUCCESS, found if limit < 0 else found[:limit]

    monkeypatch.setattr(macos_module.AS, "AXUIElementCopyParameterizedAttributeValue", search)


def _settings_app(monkeypatch, *, app_search: bool) -> MacOS:
    mac = MacOS()
    root, settings, minimized, theme_menu, theme_button = (object() for _ in range(5))
    children = {root: [settings, minimized], settings: [theme_menu, theme_button]}
    data = {
        root: {"AXRole": "AXApplication"},
        settings: {"AXRole": "AXWindow", "AXTitle": "Settings", "AXMinimized": False},
        minimized: {"AXRole": "AXWindow", "AXTitle": "Settings Backup", "AXMinimized": True},
        theme_menu: {"AXRole": "AXPopUpButton", "AXTitle": "Theme"},
        theme_button: {"AXRole": "AXButton", "AXTitle": "Theme"},
    }
    _bounded_tree(monkeypatch, mac, root, children, data)
    if app_search:
        _app_search(monkeypatch, children, data)
    return mac


def _meetings_app(monkeypatch) -> MacOS:
    mac = MacOS()
    root, window, heading, below = (object() for _ in range(4))
    children = {root: [window], window: [heading, below]}
    data = {
        root: {"AXRole": "AXApplication"},
        window: {"AXRole": "AXWindow", "AXTitle": "Calendar"},
        heading: {"AXRole": "AXStaticText", "AXValue": "Upcoming meetings"},
        below: {"AXRole": "AXStaticText", "AXValue": "Synthetic planning call", "offscreen": True},
    }
    _bounded_tree(monkeypatch, mac, root, children, data)
    _app_search(monkeypatch, children, data)
    return mac


def test_ax_wait_timeout_names_a_match_that_is_only_off_screen(monkeypatch) -> None:
    """A wait for what is on screen that times out says the same query
    matches below the fold, so the caller scrolls instead of retrying."""
    mac = _meetings_app(monkeypatch)

    with pytest.raises(MacOSError, match="matches 1 element.*off screen.*AXStaticText 'Synthetic planning call'") as caught:
        mac.ax.wait("Synthetic planning call", app="Demo", timeout=0)

    assert caught.value.code == ErrorCode.TIMEOUT
    assert caught.value.details["elsewhere"] == [{"role": "AXStaticText"}]


def test_ax_wait_timeout_names_the_on_screen_labels_nearest_its_text(monkeypatch) -> None:
    """A wait whose words are slightly off times out naming the label it
    probably meant, so the caller fixes the text instead of the timing."""
    mac = _meetings_app(monkeypatch)

    with pytest.raises(MacOSError, match="nearest on screen: AXStaticText 'Upcoming meetings'") as caught:
        mac.ax.wait("Upcomng meetings", app="Demo", timeout=0)

    assert caught.value.details["nearest"] == [{"role": "AXStaticText", "label": "Upcoming meetings"}]
    assert "elsewhere" not in caught.value.details


@pytest.mark.parametrize(
    ("role", "app_search"),
    [("pop up button", True), ("AXPopUpButton", True), ("popup-button", False)],
)
def test_ax_role_without_an_apple_search_key_keeps_only_matches_of_that_role(
    monkeypatch, role, app_search
) -> None:
    """Apple's search keys cover 13 roles; any other role, by its AX name
    or in words, narrows an any-kind search to the matches of that role,
    through the app's search or the walk that stands in for it."""
    mac = _settings_app(monkeypatch, app_search=app_search)

    found = mac.ax.query("Theme", app="Demo", role=role, include_actions=False)

    assert [match["role"] for match in found] == ["AXPopUpButton"]
    assert found.complete is True


class _WindowlessAgent:
    """The native agent's search, which like the app's never returns a window."""

    def query(self, params: dict) -> NativeQueryResult:
        return NativeQueryResult([], True, 0)


@pytest.mark.parametrize("backend", ["python", "native"])
@pytest.mark.parametrize("role", ["AXWindow", "window"])
def test_ax_window_role_finds_the_apps_windows_that_its_search_never_returns(
    monkeypatch, role, backend
) -> None:
    """An app's search finds what its windows hold, never the windows, so a
    window role reads the app's window list: a wait for a Settings window
    to appear can name it, and a minimized one is not on screen."""
    mac = _settings_app(monkeypatch, app_search=True)
    if backend == "native":
        mac._backend = "native"
        monkeypatch.setattr(mac, "_acquire_native", lambda: _WindowlessAgent())

    match = mac.ax.wait(app="Demo", role=role, title="Settings", timeout=0, include_actions=False)
    found = mac.ax.query("settings", app="Demo", role=role, include_actions=False)

    assert (match["role"], match["title"]) == ("AXWindow", "Settings")
    assert [window["title"] for window in found] == ["Settings"]


@pytest.mark.parametrize(
    "taken", [lambda found: found, lambda found: found[0]], ids=["result", "match-taken-out"]
)
def test_ax_search_result_from_another_instance_finds_its_element_again(monkeypatch, taken) -> None:
    """Each MacOS numbers its elements from zero, so a result or a match
    handed to an instance that did not search it is found again, never
    read as that instance's own element at the same number."""
    searched = _settings_app(monkeypatch, app_search=True)
    menu = searched.ax.query("Theme", app="Demo", role="pop up button", include_actions=False)
    other = _settings_app(monkeypatch, app_search=True)
    other.ax.query("Theme", app="Demo", role="button", include_actions=False)

    found_again = other.ax.raw(taken(menu))

    assert found_again is other.ax.raw(
        other.ax.query("Theme", app="Demo", role="pop up button", include_actions=False)
    )


def test_ax_match_taken_out_of_a_result_is_its_own_element_in_the_same_instance(monkeypatch) -> None:
    """System Settings' sidebar rows carry no label and shift between reads,
    so searching again finds none of them; a match this instance handed
    out still names its element, as its index does."""
    mac = MacOS()
    root, window, first, last = (object() for _ in range(4))
    children = {root: [window], window: [first, last]}
    data = {
        root: {"AXRole": "AXApplication"},
        window: {"AXRole": "AXWindow", "AXTitle": "System Settings"},
        first: {"AXRole": "AXRow"},
        last: {"AXRole": "AXRow"},
    }
    _bounded_tree(monkeypatch, mac, root, children, data)
    _app_search(monkeypatch, children, data)
    rows = mac.ax.query(app="Demo", role="AXRow", include_actions=False)

    assert mac.ax.raw(rows[-1]) is last
    assert json.loads(json.dumps(rows[-1])) == rows[-1]


def test_ax_element_takes_a_one_match_search_result_and_names_matches0_otherwise(
    monkeypatch,
) -> None:
    """Where one element is expected, a search result with one match stands
    for it; one with several fails as a bad request that says to pass
    matches[0] and lists them, not with a raw TypeError."""
    mac = _settings_app(monkeypatch, app_search=True)
    menu = mac.ax.query("Theme", app="Demo", role="pop up button", include_actions=False)
    both = mac.ax.query("Theme", app="Demo", include_actions=False)

    assert mac.ax.raw(menu) is mac.ax.raw(menu[0])
    with pytest.raises(MacOSError, match=r"2 matches; pass matches\[0\].*AXPopUpButton") as caught:
        mac.ax.raw(both)
    assert caught.value.code == ErrorCode.BAD_REQUEST


def _app_state(monkeypatch, root: object, children: dict, data: dict) -> dict:
    mac = MacOS()
    _bounded_tree(monkeypatch, mac, root, children, data)
    monkeypatch.setattr(mac, "_resolve_app", lambda app: (None, {"name": "Demo", "pid": 42}))
    monkeypatch.setattr(mac, "windows", lambda app: [])
    return mac.get_app_state("Demo", include_actions=False, include_settable=False, include_values=False)


def test_app_state_drops_only_the_field_that_read_as_infinity(monkeypatch) -> None:
    """One mis-measured frame costs that field, marked as non-finite; the
    node's other fields and the rest of the tree still come back."""
    root, window, save, label = (object() for _ in range(4))
    infinite = macos_module.AS.AXValueCreate(
        macos_module.AS.kAXValueCGRectType,
        macos_module.AS.CGRect(macos_module.AS.CGPoint(0.0, 0.0), macos_module.AS.CGSize(math.inf, 5.0)),
    )
    data = {
        root: {"AXRole": "AXApplication"},
        window: {"AXRole": "AXWindow", "AXTitle": "Demo"},
        save: {"AXRole": "AXButton", "AXTitle": "Save", "AXFrame": infinite},
        label: {"AXRole": "AXStaticText", "AXTitle": "Saved"},
    }

    state = _app_state(monkeypatch, root, {root: [window], window: [save, label]}, data)

    assert [node["role"] for node in state["nodes"]] == ["AXApplication", "AXWindow", "AXButton", "AXStaticText"]
    button = state["nodes"][2]
    assert (button["title"], button["non_finite"], "frame" in button) == ("Save", ["frame"], False)


def test_app_state_says_which_read_cut_the_tree_short(monkeypatch) -> None:
    """A tree cut by a failed read says where and why: an app that never
    answered the read of its root is not an app with nothing on screen."""
    root = object()
    data = {root: {"AXRole": _Refused(macos_module.AS.kAXErrorCannotComplete)}}

    state = _app_state(monkeypatch, root, {}, data)

    assert state["coverage"]["read_cut"] is True
    assert state["coverage"]["read_failure"] == {
        "depth": 0,
        "attribute": "AXRole",
        "ax_error": macos_module.AS.kAXErrorCannotComplete,
        "meaning": "the app did not answer in time",
    }



def _rect(x: float, y: float, width: float, height: float) -> object:
    return macos_module.AS.AXValueCreate(
        macos_module.AS.kAXValueCGRectType,
        macos_module.AS.CGRect(macos_module.AS.CGPoint(x, y), macos_module.AS.CGSize(width, height)),
    )


def test_ax_menu_item_search_marks_the_items_of_a_closed_menu(monkeypatch) -> None:
    """A menu-item search reaches closed menus too; an item there sits at
    zero size, answers a press but not a click, and says so."""
    mac = MacOS()
    root, bar, menu, closed, shown = (object() for _ in range(5))
    data = {
        root: {"AXRole": "AXApplication"},
        bar: {"AXRole": "AXMenuBar"},
        menu: {"AXRole": "AXMenu"},
        closed: {"AXRole": "AXMenuItem", "AXTitle": "Close Window", "AXFrame": _rect(0, 1117, 0, 0)},
        shown: {"AXRole": "AXMenuItem", "AXTitle": "Close Tab", "AXFrame": _rect(10, 40, 200, 22)},
    }
    children = {root: [bar], bar: [menu], menu: [closed, shown]}
    _bounded_tree(monkeypatch, mac, root, children, data)
    _app_search(monkeypatch, children, data)

    found = mac.ax.query("Close", app="Demo", role="menu item", include_actions=False)

    assert [(match["title"], match.get("in_closed_menu")) for match in found] == [
        ("Close Window", True),
        ("Close Tab", None),
    ]


@pytest.mark.parametrize(
    ("second_at", "numbered"),
    [((300, 200), False), ((100, 100), True)],
    ids=["told-by-frame", "tabs-told-by-ax-number"],
)
def test_ax_match_twins_in_two_windows_name_the_windows_and_take_a_window_id(
    monkeypatch, second_at, numbered
) -> None:
    """Two identical Open panels each hold a Cancel: finding the match again
    fails naming each panel's window id, and the match with one of those
    ids added finds the Cancel in that window. Tabs share one frame, so
    only the AX window's own number names them."""
    mac = MacOS()
    root, first, second, first_cancel, second_cancel = (object() for _ in range(5))
    data = {
        root: {"AXRole": "AXApplication"},
        first: {"AXRole": "AXWindow", "AXTitle": "Open", "AXFrame": _rect(100, 100, 600, 400)},
        second: {"AXRole": "AXWindow", "AXTitle": "Open", "AXFrame": _rect(*second_at, 600, 400)},
        first_cancel: {"AXRole": "AXButton", "AXTitle": "Cancel"},
        second_cancel: {"AXRole": "AXButton", "AXTitle": "Cancel"},
    }
    children = {root: [first, second], first: [first_cancel], second: [second_cancel]}
    _bounded_tree(monkeypatch, mac, root, children, data)
    _app_search(monkeypatch, children, data)
    owner = {first_cancel: first, second_cancel: second}
    monkeypatch.setattr(
        mac,
        "_copy_attribute",
        lambda element, attribute, **kwargs: owner.get(element) if attribute == "AXWindow" else children.get(element, []),
    )
    monkeypatch.setattr(mac, "_server_windows", lambda *, on_screen_only: [
        {"kCGWindowNumber": 8652, "kCGWindowOwnerPID": 42,
         "kCGWindowBounds": {"X": 100, "Y": 100, "Width": 600, "Height": 400}},
        {"kCGWindowNumber": 8875, "kCGWindowOwnerPID": 42,
         "kCGWindowBounds": {"X": second_at[0], "Y": second_at[1], "Width": 600, "Height": 400}},
    ])
    numbers = {first: 8652, second: 8875} if numbered else {}
    monkeypatch.setattr(mac, "_ax_window_id", numbers.get)
    match = {"pid": 42, "role": "AXButton", "title": "Cancel"}

    with pytest.raises(MacOSError, match="in windows 8652 'Open', 8875 'Open'.*add the window_id") as caught:
        mac.ax.raw(match)

    assert caught.value.code == ErrorCode.ELEMENT_UNKNOWN
    assert mac.ax.raw({**match, "window_id": 8875}) is second_cancel


def test_ax_app_resolution_deduplicates_pids(monkeypatch) -> None:
    mac = MacOS()
    info = {"name": "Safari", "bundle_id": "com.apple.Safari", "pid": 42}
    monkeypatch.setattr(mac, "_resolve_app", lambda selector: (object(), info))

    resolved = mac._resolve_apps(("Safari", "com.apple.Safari", "42"))

    assert resolved == [info]


def test_ax_wait_retries_until_one_match(monkeypatch) -> None:
    mac = MacOS()
    responses = iter([_found(), _found({"element_index": 7, "role": "AXButton"})])
    monkeypatch.setattr(mac, "ax_search", lambda **kwargs: next(responses))
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    match = mac.ax.wait(app="Chrome", text="Use Password", timeout=1.0)

    assert match["element_index"] == 7


def test_ax_wait_fails_closed_on_ambiguity_and_timeout(monkeypatch) -> None:
    mac = MacOS()
    monkeypatch.setattr(
        mac,
        "ax_search_all",
        lambda **kwargs: _found(
            {"element_index": 1},
            {"element_index": 2},
        ),
    )
    with pytest.raises(MacOSError, match="found 2 matches"):
        mac.ax.wait(all_apps=True, text="Not Now")

    monkeypatch.setattr(mac, "ax_search", lambda **kwargs: _found())
    with pytest.raises(MacOSError, match="timed out"):
        mac.ax.wait(app="Chrome", text="Missing", timeout=0)

    with pytest.raises(MacOSError, match="requires non-empty text"):
        mac.ax.wait(all_apps=True)


def _unanswered(**kwargs) -> Never:
    """A search the app did not answer in time, as a just-launched app
    answers one."""
    raise macos_module._ax_error(
        "AXUIElementsForSearchPredicate", macos_module.AS.kAXErrorCannotComplete
    )


def test_ax_wait_keeps_polling_while_a_launching_app_does_not_answer() -> None:
    """Secretive and Activity Monitor answer no search for over a second
    after ``open -a``: a wait reads that as not ready yet and polls on."""
    responses = iter([_unanswered, _unanswered, lambda **kwargs: _found({"element_index": 7})])
    mac = _ScriptedAX(
        apps={"Secretive": 9}, search=lambda **kwargs: next(responses)(**kwargs)
    )

    match = mac.ax.wait("Secretive", app="Secretive", timeout=15, interval=0.001)

    assert match["element_index"] == 7


def test_ax_wait_times_out_saying_the_app_never_answered() -> None:
    mac = _ScriptedAX(apps={"Secretive": 9}, search=_unanswered)

    with pytest.raises(MacOSError, match="1 app did not answer") as caught:
        mac.ax.wait("Secretive", app="Secretive", timeout=0)

    assert caught.value.code == ErrorCode.TIMEOUT
    assert caught.value.details["unanswered"] == 1


def test_ax_wait_gone_never_counts_an_unanswered_poll_as_empty() -> None:
    """A poll the app did not answer saw nothing, which is not the same as
    seeing the match gone: it neither fails the wait nor counts toward the
    two empty polls."""
    polls = iter([_found, _unanswered, _found, _found])
    mac = _ScriptedAX(apps={"Secretive": 9}, search=lambda **kwargs: next(polls)())

    mac.ax.wait_gone("Delete", app="Secretive", timeout=15, interval=0.001)

    assert len(mac.reads) == 4


_SCOPED_AX_CALLS = (
    pytest.param(lambda mac, scope: mac.ax.query("Allow", **scope), id="ax.query"),
    pytest.param(lambda mac, scope: mac.ax.query_all("Allow", **scope), id="ax.query_all"),
    pytest.param(lambda mac, scope: mac.ax.wait("Allow", **scope), id="ax.wait"),
    pytest.param(lambda mac, scope: mac.ax.wait_gone("Allow", **scope), id="ax.wait_gone"),
    pytest.param(lambda mac, scope: mac.ax.press("Allow", **scope), id="ax.press"),
    pytest.param(lambda mac, scope: mac.do.press(text="Allow", **scope), id="do.press"),
    pytest.param(lambda mac, scope: mac.do.set("yes", text="Allow", **scope), id="do.set"),
    pytest.param(lambda mac, scope: mac.do.toggle(True, text="Allow", **scope), id="do.toggle"),
)
_ONE_SCOPE = "Pass exactly one of app, all_apps=True, or apps"


@pytest.mark.parametrize(
    ("scope", "message", "details"),
    (
        pytest.param({"app": "Demo", "all_apps": True}, _ONE_SCOPE, {"parameter": "scope"}, id="app+all_apps"),
        pytest.param({"all_apps": True, "apps": ["Demo"]}, _ONE_SCOPE, {"parameter": "scope"}, id="all_apps+apps"),
        pytest.param({"app": "Demo", "apps": "Demo"}, _ONE_SCOPE, {"parameter": "scope"}, id="app+apps"),
        pytest.param(
            {"apps": []},
            "apps must contain at least one non-empty selector",
            {"parameter": "apps"},
            id="no-apps",
        ),
        pytest.param({"app": "  "}, "app must be a nonempty string, not '  '", {"parameter": "app"}, id="blank-app"),
        pytest.param({"app": 0}, "app must be a positive pid, not 0", {"parameter": "app", "value": 0}, id="zero-pid"),
        pytest.param(
            {"apps": ["Demo", ""]},
            "apps must be a nonempty string, not ''",
            {"parameter": "apps"},
            id="blank-apps-entry",
        ),
        pytest.param(
            {"apps": [-1]},
            "apps must be a positive pid, not -1",
            {"parameter": "apps", "value": -1},
            id="negative-apps-pid",
        ),
    ),
)
@pytest.mark.parametrize("call", _SCOPED_AX_CALLS)
def test_every_ax_search_and_mutation_rejects_a_bad_scope_alike(call, scope, message, details) -> None:
    """``app``, ``all_apps=True``, and ``apps`` mean the same thing in
    every call that takes them, so a bad scope fails with the same error
    everywhere, before any app is searched."""
    mac = _ScriptedAX(sweep=lambda **kwargs: pytest.fail("a bad scope must not search"))

    with pytest.raises(MacOSError) as caught:
        call(mac, scope)

    assert caught.value.to_json() == {"code": "bad_request", "message": message, "details": details}
    assert mac.reads == []


class _ScriptedAX(MacOS):
    """A Mac whose AX boundary is scripted instead of read from real apps.

    Each of ``apps`` (name to pid) runs and shows one "Allow" button to the
    per-app search. ``search``, when given, answers the per-app search
    instead, and ``sweep`` the cross-app search in place of searching each
    app. Records the attributes every per-app search read and every action
    performed.
    """

    def __init__(
        self, *, apps: dict[str, int] | None = None, sweep=None, search=None
    ) -> None:
        super().__init__()
        self.apps = apps or {}
        self.sweep = sweep
        self.search = search
        self.reads: list[tuple[str, ...]] = []
        self.pressed: list[tuple[int, str]] = []

    def _ensure_accessibility(self) -> None:
        pass

    def _unanswered_pids(self, pids) -> frozenset[int]:
        return frozenset()

    def list_apps(self) -> list[dict[str, object]]:
        return [{"name": name, "pid": pid} for name, pid in self.apps.items()]

    def _resolve_app(self, query):
        return None, {"name": query, "pid": self.apps[query]}

    def ax_search(self, *, attributes, app=None, app_pid=None, **kwargs) -> SearchMatches:
        self.reads.append(tuple(attributes))
        if self.search is not None:
            return self.search(app=app, app_pid=app_pid, **kwargs)
        pid = app_pid if app_pid is not None else self.apps[app]
        return _found({"element_index": pid, "role": "AXButton", "title": "Allow"})

    def ax_search_all(self, **kwargs) -> SearchMatches:
        if self.sweep is None:
            return super().ax_search_all(**kwargs)
        return self.sweep(**kwargs)

    @classmethod
    def _frontmost_app(cls) -> dict[str, object]:
        return {"name": "Finder", "pid": 1}

    def perform_action(
        self, element_index: macos_module.ElementRef, action: str = "AXPress"
    ) -> None:
        if not isinstance(element_index, int):
            element_index = int(element_index["element_index"])
        self.pressed.append((element_index, action))


@pytest.mark.parametrize(
    ("search", "owners"),
    (
        pytest.param(lambda ax: ax.query("Allow", all_apps=True), [11, 22], id="query-all_apps"),
        pytest.param(lambda ax: ax.query("Allow", apps=["osascript"]), [22], id="query-apps"),
        pytest.param(lambda ax: ax.query_all("Allow"), [11, 22], id="query_all"),
        pytest.param(lambda ax: ax.query_all("Allow", all_apps=True), [11, 22], id="query_all-all_apps"),
        pytest.param(lambda ax: ax.query_all("Allow", apps="osascript"), [22], id="query_all-apps"),
    ),
)
def test_ax_query_and_query_all_search_the_apps_their_scope_names(search, owners) -> None:
    """A cross-app search names each match's owner and, by default, never
    reads ``AXValue`` out of another app."""
    mac = _ScriptedAX(apps={"Finder": 11, "osascript": 22})

    matches = search(mac.ax)

    assert [match["app"]["pid"] for match in matches] == owners
    assert mac.reads and all("AXValue" not in read for read in mac.reads)


@pytest.mark.parametrize("method", ["query", "query_all"])
def test_ax_query_and_query_all_search_only_the_app_named_by_app(method) -> None:
    mac = _ScriptedAX(apps={"Finder": 11, "osascript": 22})

    matches = getattr(mac.ax, method)("Allow", app="osascript")

    assert [match["element_index"] for match in matches] == [22]
    assert "app" not in matches[0]


# Starts an AppKit app with no window or Dock icon, says "ready" once it
# has finished launching, and stays up until killed.
_LATE_APP_SCRIPT = """\
from AppKit import NSApplication, NSApplicationActivationPolicyProhibited
from Foundation import NSDate, NSRunLoop

app = NSApplication.sharedApplication()
app.setActivationPolicy_(NSApplicationActivationPolicyProhibited)
app.finishLaunching()
print("ready", flush=True)
NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(30))
"""


def test_list_apps_sees_an_app_launched_after_the_first_read() -> None:
    """An app that starts after this process first listed apps -- the
    process behind a permission dialog, say -- must appear in later
    lists, or no all-apps sweep can ever reach it."""
    mac = MacOS()
    mac.list_apps()
    late = subprocess.Popen([sys.executable, "-c", _LATE_APP_SCRIPT], stdout=subprocess.PIPE, text=True)
    try:
        assert late.stdout.readline().strip() == "ready"
        deadline = time.monotonic() + 5
        while late.pid not in {app["pid"] for app in mac.list_apps()}:
            assert time.monotonic() < deadline, "an app launched after the first list never appeared"
            time.sleep(0.05)
    finally:
        late.kill()
        late.wait()


def _dialog_button(element_index: int, field: str, label: str) -> dict[str, object]:
    """A pressable dialog button whose ``field`` (title or description)
    reads ``label``, as a cross-app sweep reports it."""
    return {
        "element_index": element_index,
        "role": "AXButton",
        field: label,
        "actions": ["AXPress"],
        "app": {"name": "osascript", "pid": 7},
    }


@pytest.mark.parametrize("field", ["title", "description"])
def test_ax_press_takes_the_one_exact_label_among_substring_matches(field) -> None:
    """Text is a substring search, so "Allow" also finds "Don't Allow".
    The one button labelled exactly "Allow" is the target, even from a
    sweep that could not read every app, as one substring match would be."""
    mac = _ScriptedAX(
        sweep=lambda **kwargs: _found(
            _dialog_button(1, field, "Don't Allow"),
            _dialog_button(2, field, "Allow"),
            complete=False,
        ),
    )

    match = mac.ax.press("Allow", role="button", all_apps=True)

    assert match[field] == "Allow"
    assert mac.pressed == [(2, "AXPress")]


@pytest.mark.parametrize(
    ("sweep", "selectors"),
    (
        pytest.param(
            lambda **kwargs: _found(
                _dialog_button(1, "title", "Allow"),
                _dialog_button(2, "title", "Don't Allow"),
                _dialog_button(3, "description", "Allow"),
            ),
            {},
            id="two-exact-labels",
        ),
        pytest.param(
            lambda **kwargs: _found(
                _dialog_button(1, "title", "Allow Once"),
                _dialog_button(2, "title", "Don't Allow"),
            ),
            {},
            id="no-exact-label",
        ),
        pytest.param(
            lambda **kwargs: _found(
                _dialog_button(1, "title", "Allow"),
                _dialog_button(2, "title", "Don't Allow"),
                complete=False,
            ),
            {"identifier": "dialog-button"},
            id="exact-selector-incomplete-search",
        ),
    ),
)
def test_ax_press_stays_ambiguous_unless_one_exact_label_is_proven(sweep, selectors) -> None:
    """Two exact labels, none, or an exact selector's incomplete search
    leave the tie unsettled, and nothing is pressed."""
    mac = _ScriptedAX(sweep=sweep)

    with pytest.raises(MacOSError, match=r"AX wait found \d+ matches") as caught:
        mac.ax.press("Allow", role="button", all_apps=True, **selectors)

    assert caught.value.code == ErrorCode.BAD_REQUEST
    assert mac.pressed == []


def _done_button(element_index: int, *, enabled: bool, x: float) -> dict[str, object]:
    return {
        "element_index": element_index,
        "role": "AXButton",
        "title": "Done",
        "enabled": enabled,
        "frame": {"x": x, "y": 40.0, "width": 60.0, "height": 24.0},
        "actions": ["AXPress"],
    }


def test_ax_press_takes_the_one_enabled_match_among_identical_labels() -> None:
    """Secretive's sheet answers a search for "Done" with three buttons,
    two of them disabled: a press can only mean the one that works."""
    buttons = (
        _done_button(1, enabled=False, x=10.0),
        _done_button(2, enabled=True, x=80.0),
        _done_button(3, enabled=False, x=150.0),
    )
    mac = _ScriptedAX(apps={"Secretive": 9}, search=lambda **kwargs: _found(*buttons))

    mac.ax.press("Done", role="button", app="Secretive")

    assert mac.pressed == [(2, "AXPress")]


def test_ax_press_never_trades_an_exact_label_for_an_enabled_lookalike() -> None:
    """With "Allow" disabled and "Don't Allow" enabled, the only enabled
    match is the opposite of what was asked: the exact label decides
    before enabled state does."""
    allow = {**_dialog_button(1, "title", "Allow"), "enabled": False}
    refuse = {**_dialog_button(2, "title", "Don't Allow"), "enabled": True}
    mac = _ScriptedAX(apps={"Demo": 9}, search=lambda **kwargs: _found(allow, refuse))

    mac.ax.press("Allow", role="button", app="Demo")

    assert mac.pressed == [(1, "AXPress")]


def test_ax_press_tie_lists_every_match_with_its_frame_and_enabled_state() -> None:
    """Two enabled "Done" buttons stay a tie; the error shows where each
    match is and whether it works, for all of them, so the caller can
    narrow the search in one step."""
    buttons = [_done_button(index, enabled=index <= 2, x=70.0 * index) for index in range(1, 6)]
    mac = _ScriptedAX(apps={"Secretive": 9}, search=lambda **kwargs: _found(*buttons))

    with pytest.raises(MacOSError, match=r"AX wait found 5 matches") as caught:
        mac.ax.press("Done", role="button", app="Secretive")

    assert caught.value.code == ErrorCode.BAD_REQUEST
    assert "AXButton 'Done' at (140, 40) 60x24, enabled" in str(caught.value)
    assert "AXButton 'Done' at (350, 40) 60x24, disabled" in str(caught.value)
    assert [
        (match["element_index"], match["enabled"], match["frame"]["x"])
        for match in caught.value.details["matches"]
    ] == [(index, index <= 2, 70.0 * index) for index in range(1, 6)]
    assert mac.pressed == []


class _Demo(_ScriptedAX):
    """`_ScriptedAX` over one app, Demo, this test process, named by its
    name or pid, whose search answers ``search``."""

    def __init__(self, search) -> None:
        super().__init__(apps={"Demo": os.getpid()}, search=search)

    def _resolve_app(self, query):
        return None, {"name": "Demo", "pid": os.getpid()}


def test_a_press_that_found_nothing_says_nothing_was_pressed() -> None:
    """ax.press's not-found timeout carried no reason, so do.press reported
    a press that never found its target as acted=unknown."""
    mac = _Demo(lambda **kwargs: _found())

    with pytest.raises(MacOSError, match="nothing was pressed") as raw:
        mac.ax.press("Allow", role="button", app="Demo", timeout=0)
    with pytest.raises(OperationError) as done:
        mac.do.press("Allow", role="button", app="Demo", timeout=0)

    assert (raw.value.code, raw.value.details["reason"]) == (ErrorCode.TIMEOUT.value, "no_match")
    assert (done.value.receipt.acted, done.value.receipt.changed) == (Acted.NO, False)
    assert mac.pressed == []


def test_expect_present_that_never_appears_stays_unmet() -> None:
    """The press's no-match reason stays out of what a postcondition's
    wait raises, which reads any reason as a deadline that left no look."""
    mac = _Demo(lambda **kwargs: _found())

    with pytest.raises(OperationError) as failed:
        mac.do.expect(present("Allow", app="Demo", timeout=0))

    assert failed.value.receipt.observed["state"] == "unmet"


class _TwoSaveWindows(_ScriptedAX):
    """TextEdit, pid 9, with two document windows, 101 and 102, each
    holding a Save button, and a sheet in window 102 holding an OK button
    like the one in the window behind it. Its search looks under the
    element it is given, else across the whole app; ``closed`` windows are
    gone, and a search under one fails as AX does for a dead element."""

    def __init__(self) -> None:
        super().__init__(apps={"TextEdit": 9})
        first, second, self.sheet = object(), object(), object()
        self.windows = {101: first, 102: second}
        self.window_of: dict[object, object] = {}
        sheet_ok = self._button(second)
        self.tree: dict[object, list[tuple[object, str]]] = {
            first: [(self._button(first), "Save"), (self._button(first), "OK")],
            second: [(self._button(second), "Save"), (self._button(second), "OK"), (sheet_ok, "OK")],
            self.sheet: [(sheet_ok, "OK")],
        }
        self.closed: set[object] = set()
        self.searched_under: list[object | None] = []

    def _button(self, window: object) -> object:
        button = object()
        self.window_of[button] = window
        return button

    def _state_window(self, pid: int, window_id: int | None) -> object:
        assert pid == 9
        return self.windows[window_id]

    def _is_ax_element(self, value) -> bool:
        return True

    def _element_pid(self, element) -> int:
        return 9

    def _copy_attribute(self, element, attribute, **kwargs):
        assert attribute == "AXWindow"
        return self.window_of[element]

    def _ax_window_id(self, window) -> int:
        return next(number for number, held in self.windows.items() if held is window)

    def ax_search(self, *, attributes, app=None, element_index=None, text=None, limit=-1, **kwargs) -> SearchMatches:
        root = None if element_index is None else self._elements[element_index]
        self.searched_under.append(root)
        if root in self.closed:
            raise MacOSError("gone", details={"ax_error": macos_module.AS.kAXErrorInvalidUIElement})
        scopes = list(self.windows.values()) if root is None else [root]
        found = [
            {"element_index": self._remember_element(button), "role": "AXButton", "title": label,
             "enabled": True, "actions": ["AXPress"]}
            for scope in scopes if scope not in self.closed
            for button, label in self.tree[scope] if label == text
        ]
        return _found(*{match["element_index"]: match for match in found}.values())


def test_ax_press_tie_across_windows_names_each_window_and_window_id_settles_it() -> None:
    """Two documents' Save buttons were a tie no argument could settle."""
    mac = _TwoSaveWindows()

    with pytest.raises(MacOSError, match="pass window_id= or within=") as tie:
        mac.ax.press("Save", role="button", app="TextEdit")
    mac.ax.press("Save", role="button", app="TextEdit", window_id=102)

    assert [match["window_id"] for match in tie.value.details["matches"]] == [101, 102]
    assert "in window_id 101" in str(tie.value)
    (pressed, _), = mac.pressed
    assert mac.window_of[mac._elements[pressed]] is mac.windows[102]


def test_ax_wait_within_a_sheet_finds_its_button_and_not_the_one_behind_it() -> None:
    mac = _TwoSaveWindows()
    sheet = mac._remember_element(mac.sheet)

    with pytest.raises(MacOSError, match="AX wait found 2 matches"):
        mac.ax.wait("OK", app="TextEdit", window_id=102)
    match = mac.ax.wait("OK", app="TextEdit", within=sheet)

    assert (match["pid"], mac.searched_under[-1]) == (9, mac.sheet)
    assert mac._elements[match["element_index"]] in dict(mac.tree[mac.sheet])


def test_ax_wait_in_a_window_stamps_the_window_so_the_match_is_found_there_again() -> None:
    mac = _TwoSaveWindows()

    match = mac.ax.wait("Save", app="TextEdit", window_id=101)

    assert (match["pid"], match["window_id"]) == (9, 101)


def test_ax_wait_gone_in_a_window_ends_when_that_window_closes() -> None:
    mac = _TwoSaveWindows()
    mac.closed.add(mac.windows[101])

    mac.ax.wait_gone("Save", app="TextEdit", window_id=101, timeout=1, interval=0.001)

    assert mac.searched_under == [mac.windows[101]]


@pytest.mark.parametrize(
    "scope",
    [{"window_id": 101, "within": {"pid": 9, "element_index": 0}}, {"window_id": 101, "all_apps": True}],
    ids=["both", "cross-app"],
)
def test_a_scoped_wait_refuses_a_second_scope_before_searching(scope) -> None:
    mac = _TwoSaveWindows()

    with pytest.raises(MacOSError) as refused:
        mac.ax.wait("Save", **({"app": "TextEdit"} if "all_apps" not in scope else {}), **scope)

    assert (refused.value.code, mac.searched_under) == (ErrorCode.BAD_REQUEST.value, [])


def test_ax_press_reports_target_activation(monkeypatch) -> None:
    mac = MacOS()
    frontmost = iter(
        [
            {"name": "Ghostty", "pid": 1},
            {"name": "Chrome", "pid": 42},
        ]
    )
    monkeypatch.setattr(
        mac,
        "ax_wait",
        lambda **kwargs: {
            "element_index": 4,
            "role": "AXButton",
            "app": {"name": "Chrome", "pid": 42},
        },
    )
    monkeypatch.setattr(mac, "_pid", lambda app: 99)
    monkeypatch.setattr(mac, "_frontmost_app", lambda: next(frontmost))
    monkeypatch.setattr(mac, "perform_action", lambda element_index, action: None)

    with pytest.raises(FocusChangedError, match="became frontmost"):
        mac.ax.press(app="Chrome", text="Not Now")


def test_ax_press_keeps_a_failed_action_error_when_the_target_activates(monkeypatch) -> None:
    """The focus guard runs only after `AXPress` returned: an action that
    raised keeps its own error even when the target came frontmost
    meanwhile, since `FocusChangedError` is what `press()` reads as
    proof that the press landed. The guard's after-reading is never
    taken, so the second frontmost state stays unread."""
    mac = MacOS()
    frontmost = iter(
        [
            {"name": "Ghostty", "pid": 1},
            {"name": "Chrome", "pid": 42},
        ]
    )

    def failing_action(element_index, action):
        raise MacOSError("AXPress failed with AXError -25204", code=ErrorCode.AX_ERROR)

    monkeypatch.setattr(
        mac,
        "ax_wait",
        lambda **kwargs: {
            "element_index": 4,
            "role": "AXButton",
            "app": {"name": "Chrome", "pid": 42},
        },
    )
    monkeypatch.setattr(mac, "_frontmost_app", lambda: next(frontmost))
    monkeypatch.setattr(mac, "perform_action", failing_action)

    with pytest.raises(MacOSError, match="AXPress failed") as raised:
        mac.ax.press(app="Chrome", text="Not Now")

    assert raised.value.code == ErrorCode.AX_ERROR
    assert next(frontmost) == {"name": "Chrome", "pid": 42}


def _press_that_reports_attribute_unsupported(monkeypatch, mac: MacOS, *, role_read) -> int:
    """Register a real AX element whose ``AXPress`` answers -25205, as
    Secretive's sheet Delete button did, and whose ``AXRole`` read
    afterwards answers ``role_read``. Returns its element index."""
    AS = macos_module.AS
    index = mac._remember_element(AS.AXUIElementCreateApplication(os.getpid()))
    monkeypatch.setattr(AS, "AXUIElementCopyActionNames", lambda element, _out: (0, ["AXPress"]))
    monkeypatch.setattr(
        AS, "AXUIElementPerformAction", lambda element, action: AS.kAXErrorAttributeUnsupported
    )
    monkeypatch.setattr(
        AS, "AXUIElementCopyAttributeValue",
        lambda element, name, _out: role_read if name == "AXRole" else (AS.kAXErrorNoValue, None),
    )
    return index


def test_perform_reports_an_action_that_took_its_element_away_as_done(monkeypatch) -> None:
    """Secretive's Delete deleted the key and closed its sheet, yet AXPress
    answered -25205. An element that is gone right after its own action
    shows the action reached the app."""
    mac = MacOS()
    index = _press_that_reports_attribute_unsupported(
        monkeypatch, mac, role_read=(macos_module.AS.kAXErrorInvalidUIElement, None)
    )

    assert mac.ax.perform(index, "AXPress")["action"] == "AXPress"


def test_perform_still_fails_when_the_element_outlives_a_failed_action(monkeypatch) -> None:
    mac = MacOS()
    index = _press_that_reports_attribute_unsupported(monkeypatch, mac, role_read=(0, "AXButton"))

    with pytest.raises(MacOSError, match="AXError -25205") as caught:
        mac.ax.perform(index, "AXPress")

    assert caught.value.details["ax_error"] == -25205


class _Controls(MacOS):
    """One element of pid 42's window 7, element index 0, whose
    attributes ``values`` holds; a set lands as ``applied`` turns it, as
    a slider snaps to its steps. Records each attribute read."""

    def __init__(self, monkeypatch, values: dict[str, object], applied=lambda value: value) -> None:
        super().__init__()
        self.values = values
        self.reads: list[str] = []
        self.element, self.window = object(), object()
        self._remember_element(self.element)
        AS = macos_module.AS

        def set_value(element, attribute, value):
            self.values[attribute] = applied(value)
            return 0

        monkeypatch.setattr(AS, "AXUIElementSetAttributeValue", set_value)
        monkeypatch.setattr(AS, "AXUIElementCopyActionNames", lambda element, _out: (0, ["AXPress"]))
        monkeypatch.setattr(AS, "AXUIElementPerformAction", lambda element, action: 0)

    def _is_ax_element(self, value) -> bool:
        return value in (self.element, self.window)

    def _element_pid(self, element) -> int:
        return 42

    def _hold_before_input(self, pid, window_id=None) -> None:
        return None

    def _refuse_secret_input(self, pid, operation) -> None:
        return None

    def _frontmost_app(self) -> dict[str, object]:
        return {"name": "Other", "pid": 7}

    def _copy_attribute(self, element, attribute, **kwargs):
        return self.window if attribute == "AXWindow" else self.values.get(attribute)

    def _ax_window_id(self, window) -> int:
        assert window is self.window
        return 7

    def get(self, element_index, attribute="AXValue", *, missing_ok=False):
        self.reads.append(attribute)
        return self.values.get(attribute)

    def get_attributes(self, element_index, attributes):
        self.reads.extend(attributes)
        return {name: self.values.get(name) for name in attributes}


def test_set_returns_the_value_the_app_took_with_its_window(monkeypatch) -> None:
    """set returned None, so a slider that snapped 0.33 to 0.3 took
    another read to notice."""
    mac = _Controls(monkeypatch, {"AXRole": "AXSlider", "AXValue": 0.0}, applied=lambda value: round(value, 1))

    result = mac.ax.set(0, "AXValue", 0.33)

    assert result == {
        "attribute": "AXValue", "value": 0.3, "pid": 42, "window_id": 7,
        "frontmost": {"name": "Other", "pid": 7},
    }


def test_set_on_a_secure_field_never_reads_its_value_back(monkeypatch) -> None:
    mac = _Controls(monkeypatch, {"AXRole": "AXTextField", "AXSubrole": "AXSecureTextField"})

    result = mac.ax.set(0, "AXValue", "hunter2")

    assert result["value_withheld"] == "secure text field"
    assert "value" not in result and "AXValue" not in mac.reads


def test_perform_returns_the_action_its_window_and_the_app_in_front(monkeypatch) -> None:
    mac = _Controls(monkeypatch, {"AXRole": "AXButton"})

    assert mac.ax.perform(0, "press") == {
        "action": "AXPress", "pid": 42, "window_id": 7, "frontmost": {"name": "Other", "pid": 7},
    }


def test_perform_takes_an_apps_own_action_by_the_name_it_shows(monkeypatch) -> None:
    """A notification banner lists its Close action as
    "Name:Close\\nTarget:0x0\\nSelector:(null)"; "Close" names it."""
    AS = macos_module.AS
    mac = MacOS()
    index = mac._remember_element(AS.AXUIElementCreateApplication(os.getpid()))
    close = "Name:Close\nTarget:0x0\nSelector:(null)"
    actions = ["AXPress", "Name:Show\nTarget:0x0\nSelector:(null)", close]
    performed: list[str] = []
    monkeypatch.setattr(AS, "AXUIElementCopyActionNames", lambda element, _out: (0, actions))
    monkeypatch.setattr(
        AS, "AXUIElementPerformAction", lambda element, action: performed.append(action) or 0
    )

    mac.ax.perform(index, "Close")

    assert performed == [close]


def test_ax_wait_gone_requires_two_empty_polls(monkeypatch) -> None:
    mac = MacOS()
    responses = iter(
        [
            _found({"element_index": 1}),
            _found(),
            _found({"element_index": 2}),
            _found(),
            _found(),
        ]
    )
    monkeypatch.setattr(mac, "ax_search", lambda **kwargs: next(responses))
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    mac.ax.wait_gone("Not Now", app="Chrome", timeout=1.0)

    # The second consecutive empty poll is the fifth response; a wait that
    # returned on the first empty poll would leave three unread.
    assert list(responses) == []


def test_ax_wait_gone_handles_exit_and_timeout(monkeypatch) -> None:
    mac = MacOS()
    monkeypatch.setattr(
        mac,
        "ax_search",
        lambda **kwargs: (_ for _ in ()).throw(ApplicationNotFoundError("not running")),
    )
    mac.ax.wait_gone("Not Now", app="Chrome")

    monkeypatch.setattr(
        mac,
        "ax_search",
        lambda **kwargs: _found({"element_index": 1}),
    )
    with pytest.raises(MacOSError, match="AX wait timed out") as exc_info:
        mac.ax.wait_gone("Not Now", app="Chrome", timeout=0)
    assert exc_info.value.code == ErrorCode.TIMEOUT
    assert exc_info.value.details["consecutive_empty_polls"] == 0


def test_ax_wait_gone_timeout_after_one_empty_poll_reports_truthful_count(
    monkeypatch,
) -> None:
    """A single empty poll before timeout must not be reported as if the
    match had remained present: only two consecutive empty polls confirm
    absence, so the message and details must reflect that exactly one
    empty poll -- not zero -- was observed."""
    mac = MacOS()
    monkeypatch.setattr(mac, "ax_search", lambda **kwargs: _found())

    with pytest.raises(MacOSError, match="two consecutive empty polls") as exc_info:
        mac.ax.wait_gone("Not Now", app="Chrome", timeout=0)

    assert exc_info.value.code == ErrorCode.TIMEOUT
    assert exc_info.value.details["consecutive_empty_polls"] == 1
    assert "match remained" not in str(exc_info.value)


def test_background_click_posts_to_pid_without_warp_or_activate(monkeypatch) -> None:
    mac = MacOS()
    posted = []
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(mac, "_post", lambda event, pid: posted.append(pid))
    mac.hide_pointer()
    _on_screen_windows(monkeypatch, (42, 7, 0, 0, 800, 600))
    monkeypatch.setattr(
        macos_module.AS,
        "CGWarpMouseCursorPosition",
        lambda point: pytest.fail("background click must not warp the cursor"),
    )

    mac.click(
        10,
        20,
        app="Slack",
        coordinate_space="screen",
    )

    assert posted == [42, 42]


def _routed(monkeypatch, mac: MacOS) -> list[tuple[int, int, tuple[float, float]]]:
    """Capture ``(pid, window_id, window-local point)`` for every posted event."""
    routed: list[tuple[int, int, tuple[float, float]]] = []
    locals_by_event: dict[int, tuple[float, float]] = {}
    monkeypatch.setattr(
        macos_module,
        "_set_window_location",
        lambda event, point: locals_by_event.__setitem__(event, (point.x, point.y)),
    )

    def post(event, pid):
        window_id = macos_module.AS.CGEventGetIntegerValueField(
            event, macos_module._CG_EVENT_WINDOW_NUMBER
        )
        routed.append((pid, window_id, locals_by_event[macos_module.objc.pyobjc_id(event)]))

    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(mac, "_post", post)
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)
    mac.hide_pointer()
    return routed


def test_click_routes_to_the_apps_frontmost_window_under_the_point(monkeypatch) -> None:
    """AppKit hit-tests a posted click against the window number and
    window-local point carried by the event, so both name the app's own
    frontmost window under the point, even with another app's window on
    top of it."""
    mac = MacOS()
    routed = _routed(monkeypatch, mac)
    _on_screen_windows(
        monkeypatch,
        (99, 1, 0, 0, 2000, 2000),  # another app covers everything
        (42, 8, 300, 100, 200, 200),  # the app's sheet, over its document
        (42, 7, 100, 50, 800, 600),
    )

    result = mac.click(310, 120, app="Demo", coordinate_space="screen")

    assert routed == [(42, 8, (10.0, 20.0)), (42, 8, (10.0, 20.0))]
    assert result["window_id"] == 8


def test_click_skips_the_apps_own_overlay_over_the_window(monkeypatch) -> None:
    """A same-app surface above the normal layer (a tooltip, a menu bar
    extra's popover) is not a window `see` would list, so input routes
    past it to the window underneath."""
    mac = MacOS()
    routed = _routed(monkeypatch, mac)
    _on_screen_windows(
        monkeypatch,
        (42, 9, 300, 100, 200, 200, 25),  # the app's own overlay, layer 25
        (42, 7, 100, 50, 800, 600),
    )

    result = mac.click(310, 120, app="Demo", coordinate_space="screen")

    assert routed == [(42, 7, (210.0, 70.0)), (42, 7, (210.0, 70.0))]
    assert result["window_id"] == 7


def test_click_fails_before_posting_when_window_routing_is_unavailable(monkeypatch) -> None:
    mac = MacOS()
    routed = _routed(monkeypatch, mac)
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 800, 600))
    monkeypatch.setattr(macos_module, "_set_window_location", None)

    with pytest.raises(MacOSError) as excinfo:
        mac.click(310, 120, app="Demo", coordinate_space="screen")

    assert excinfo.value.code == ErrorCode.UNSUPPORTED_OP.value
    assert routed == []


@pytest.mark.parametrize("clicks", [0, 4, True])
def test_click_rejects_a_count_outside_one_to_three_before_posting(monkeypatch, clicks) -> None:
    mac = MacOS()
    routed = _routed(monkeypatch, mac)
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 800, 600))

    with pytest.raises(MacOSError) as excinfo:
        mac.click(310, 120, app="Demo", coordinate_space="screen", clicks=clicks)

    assert excinfo.value.code == ErrorCode.BAD_REQUEST.value
    assert excinfo.value.details == {"parameter": "clicks", "value": clicks, "limit": 3}
    assert routed == []


def test_click_outside_every_window_of_the_app_posts_nothing(monkeypatch) -> None:
    mac = MacOS()
    routed = _routed(monkeypatch, mac)
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 800, 600))

    with pytest.raises(MacOSError) as excinfo:
        mac.click(10, 20, app="Demo", coordinate_space="screen")

    assert excinfo.value.code == ErrorCode.BAD_REQUEST.value
    assert routed == []


def test_drag_keeps_every_event_on_the_window_that_took_the_mouse_down(monkeypatch) -> None:
    mac = MacOS()
    routed = _routed(monkeypatch, mac)
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 200, 200), (42, 8, 300, 50, 200, 200))

    mac.drag(110, 60, 310, 60, app="Demo", coordinate_space="screen", steps=2)

    assert routed == [
        (42, 7, (10.0, 10.0)),
        (42, 7, (110.0, 10.0)),
        (42, 7, (210.0, 10.0)),
        (42, 7, (210.0, 10.0)),
    ]


_MODIFIER_MASK = (
    macos_module.AS.kCGEventFlagMaskCommand | macos_module.AS.kCGEventFlagMaskShift
    | macos_module.AS.kCGEventFlagMaskAlternate | macos_module.AS.kCGEventFlagMaskControl
)


def _posted_kinds(monkeypatch, mac: MacOS) -> list[tuple[int, int, int, int]]:
    """Capture ``(pid, event type, window_id, modifier flags)`` for every
    posted pointer event, with each routed as `_routed` routes it."""
    _routed(monkeypatch, mac)
    posted: list[tuple[int, int, int, int]] = []

    def post(event, pid):
        AS = macos_module.AS
        posted.append((
            pid, AS.CGEventGetType(event),
            AS.CGEventGetIntegerValueField(event, macos_module._CG_EVENT_WINDOW_NUMBER),
            AS.CGEventGetFlags(event) & _MODIFIER_MASK,
        ))

    monkeypatch.setattr(mac, "_post", post)
    return posted


_DOWN, _UP = macos_module.AS.kCGEventLeftMouseDown, macos_module.AS.kCGEventLeftMouseUp


@pytest.mark.parametrize(
    ("modifiers", "flags"),
    [
        ("shift", macos_module.AS.kCGEventFlagMaskShift),
        ("cmd+shift", macos_module.AS.kCGEventFlagMaskCommand | macos_module.AS.kCGEventFlagMaskShift),
        (["option", "control"], macos_module.AS.kCGEventFlagMaskAlternate | macos_module.AS.kCGEventFlagMaskControl),
        (None, 0),
    ],
)
def test_click_holds_its_modifiers_on_every_event(monkeypatch, modifiers, flags) -> None:
    """click had no modifiers, so a shift-click or command-click to extend
    a selection was impossible."""
    mac = _Unattended()
    posted = _posted_kinds(monkeypatch, mac)
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 800, 600))

    mac.click(310, 120, app="Demo", coordinate_space="screen", modifiers=modifiers)

    assert posted == [(42, _DOWN, 7, flags), (42, _UP, 7, flags)]


def _with_shift(create):
    def created(*args):
        event = create(*args)
        macos_module.AS.CGEventSetFlags(event, macos_module.AS.kCGEventFlagMaskShift)
        return event
    return created


@pytest.mark.parametrize("act", [
    pytest.param(lambda mac: mac.click(310, 120, app="Demo", coordinate_space="screen"), id="click"),
    pytest.param(lambda mac: mac.hover(310, 120, app="Demo", coordinate_space="screen"), id="hover"),
    pytest.param(lambda mac: mac.drag(110, 60, 150, 60, app="Demo", coordinate_space="screen", steps=2), id="drag"),
    pytest.param(lambda mac: mac.scroll(-10, x=310, y=120, app="Demo", coordinate_space="screen"), id="scroll"),
])
def test_a_plain_input_holds_no_key_that_the_input_before_it_held(monkeypatch, act) -> None:
    """The event source gives each new event the modifiers of the last one
    posted: after a shift-click, a plain click still arrived with Shift."""
    AS = macos_module.AS
    mac = _Unattended()
    posted = _posted_kinds(monkeypatch, mac)
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 800, 600))
    for name in ("CGEventCreateMouseEvent", "CGEventCreateScrollWheelEvent"):
        monkeypatch.setattr(AS, name, _with_shift(getattr(AS, name)))

    act(mac)

    assert posted
    assert {flags for *_, flags in posted} == {0}


def test_drag_holds_its_modifiers_on_every_event(monkeypatch) -> None:
    mac = _Unattended()
    posted = _posted_kinds(monkeypatch, mac)
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 200, 200))

    mac.drag(110, 60, 150, 60, app="Demo", coordinate_space="screen", steps=2, modifiers="option")

    assert {flags for *_, flags in posted} == {macos_module.AS.kCGEventFlagMaskAlternate}
    assert len(posted) == 4


@pytest.mark.parametrize("pointer", ["click", "drag", "do.click"])
def test_a_pointer_input_refuses_a_modifier_it_has_no_flag_for_and_posts_nothing(monkeypatch, pointer) -> None:
    mac = _Unattended()
    posted = _posted_kinds(monkeypatch, mac)
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 800, 600))
    act = {
        "click": lambda: mac.click(310, 120, app="Demo", coordinate_space="screen", modifiers="cmd+fn"),
        "drag": lambda: mac.drag(310, 120, 320, 120, app="Demo", coordinate_space="screen", modifiers=["fn"]),
        "do.click": lambda: Operations(mac).click(
            310, 120, app=42, coordinate_space="screen", modifiers="hyper"
        ),
    }[pointer]

    with pytest.raises(MacOSError) as refused:
        act()

    assert (refused.value.code, refused.value.details["parameter"], posted) == (
        ErrorCode.BAD_REQUEST.value, "modifiers", []
    )


@pytest.mark.parametrize(("act", "menu", "holder", "pressing", "pointed", "refused"), [
    pytest.param("click", [True], None, False, 7, "menu_open", id="a click into the app showing the person's menu"),
    pytest.param("click", [False, True], None, False, 7, "menu_open",
                 id="the person's menu opened while the click aimed"),
    pytest.param("right", [True], None, False, 7, "menu_open", id="a key to the app showing the person's menu"),
    pytest.param("escape", [True], None, False, 7, None, id="Escape to the app showing a menu"),
    pytest.param("click", [False], 99, False, 7, "keyboard_elsewhere", id="a click while Spotlight has the keyboard"),
    pytest.param("right", [False], 99, False, 7, None, id="a key while Spotlight has the keyboard"),
    pytest.param("click", [False], None, True, 42, "person_pressing",
                 id="a click while the person holds a mouse button on the app"),
    pytest.param("click", [False], None, True, 7, None, id="a click while the person holds a mouse button elsewhere"),
    pytest.param("click", [False], None, "near", 42, "person_pressing",
                 id="a click just after the person pressed on the app"),
    pytest.param("click", [False], None, False, 7, None, id="a click with nothing of theirs open"),
])
def test_input_behind_the_person_waits_out_a_menu_it_would_close_or_act_in(
    monkeypatch, act: str, menu: list[bool], holder: int | None, pressing: bool | str, pointed: int,
    refused: str | None,
) -> None:
    """A second agent's click into the app where the person had opened a
    context menu closed it, and a click into any app closed Spotlight
    while the person typed into it; keys only reach the app they go to.
    A button the person held in their own window failed every background
    click as if a menu were open, and Escape to an app showing the agent's
    own menu was held as well. ``menu`` holds the answers to each look, the
    last one repeating."""
    mac = _Unattended()
    if act == "click":
        posted: list = _posted_kinds(monkeypatch, mac)
        monkeypatch.setattr(mac, "_frontmost_app", lambda: {"name": "Other", "pid": 7})
        monkeypatch.setattr(mac, "_hold_before_input", lambda pid, window_id=None: None)
        _on_screen_windows(monkeypatch, (42, 8, 300, 100, 200, 200))
    else:
        posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=7)
        monkeypatch.setattr(mac, "_keyboard_window", lambda pid, window_id, in_front: None)
    clock = [0.0]
    monkeypatch.setattr(mac, "_now", lambda: clock[0])
    monkeypatch.setattr(mac, "_pause", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(macos_module._focus, "foreign_menu", lambda pid: menu.pop(0) if len(menu) > 1 else menu[0])
    monkeypatch.setattr(macos_module._focus, "keyboard_elsewhere", lambda pid: holder)
    monkeypatch.setattr(macos_module._focus, "person_pressing", lambda: pressing is True)
    monkeypatch.setattr(macos_module._focus, "pressed_near", lambda pid: pressing == "near")
    monkeypatch.setattr(macos_module._focus, "under_pointer", lambda: pointed)

    def run() -> None:
        if act == "click":
            mac.click(310, 120, app=42, coordinate_space="screen")
        else:
            mac.key(act, app=42)

    if refused is None:
        run()
    else:
        with pytest.raises(MacOSError) as held:
            run()
        assert held.value.details["reason"] == refused
    assert bool(posted) == (refused is None)


def test_hover_posts_one_mouse_moved_event_to_the_window_under_the_point(monkeypatch) -> None:
    """move only animated the overlay; nothing reached the app, so a
    tooltip or hover menu never showed."""
    mac = _Unattended()
    posted = _posted_kinds(monkeypatch, mac)
    monkeypatch.setattr(mac, "_hold_before_input", lambda pid, window_id=None: None)
    monkeypatch.setattr(mac, "_frontmost_app", lambda: {"name": "Other", "pid": 7})
    _on_screen_windows(monkeypatch, (42, 8, 300, 100, 200, 200), (42, 7, 100, 50, 800, 600))

    result = mac.hover(310, 120, app="Demo", coordinate_space="screen")

    assert posted == [(42, macos_module.AS.kCGEventMouseMoved, 8, 0)]
    assert (result["window_id"], result["target_is_frontmost"]) == (8, False)


def test_hover_on_the_app_in_front_posts_nothing_while_the_person_keeps_going(monkeypatch) -> None:
    mac = _ClickInFront()
    mac.hide_pointer()
    _on_screen_windows(monkeypatch, (222, 9, 0, 0, 800, 600))

    with pytest.raises(MacOSError) as refused:
        mac.hover(10, 20, app="B", coordinate_space="screen")

    assert (refused.value.details["reason"], mac.posted) == ("person_active", [])


def test_hover_outside_every_window_of_the_app_posts_nothing(monkeypatch) -> None:
    mac = _Unattended()
    posted = _posted_kinds(monkeypatch, mac)
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 800, 600))

    with pytest.raises(MacOSError) as refused:
        mac.hover(10, 20, app="Demo", coordinate_space="screen")

    assert (refused.value.code, posted) == (ErrorCode.BAD_REQUEST.value, [])


def test_hover_stops_when_the_app_comes_forward(monkeypatch) -> None:
    mac = _Unattended()
    _posted_kinds(monkeypatch, mac)
    monkeypatch.setattr(mac, "_hold_before_input", lambda pid, window_id=None: None)
    front = iter([{"name": "Other", "pid": 7}, {"name": "Other", "pid": 7}, {"name": "Demo", "pid": 42}])
    monkeypatch.setattr(mac, "_frontmost_app", lambda: next(front))
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 800, 600))

    with pytest.raises(FocusChangedError, match="during hover"):
        mac.hover(310, 120, app="Demo", coordinate_space="screen")


def test_drag_returns_the_window_it_went_to_and_both_ends(monkeypatch) -> None:
    mac = _Unattended()
    _routed(monkeypatch, mac)
    monkeypatch.setattr(mac, "_frontmost_app", lambda: {"name": "Other", "pid": 7})
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 200, 200))

    result = mac.drag(110, 60, 150, 70, app="Demo", coordinate_space="screen", steps=2)

    assert (result["window_id"], result["target_is_frontmost"]) == (7, False)
    assert (result["start"], result["screen"]) == ({"x": 110.0, "y": 60.0}, {"x": 150.0, "y": 70.0})


class _ScrollBars(_Unattended):
    """An app whose list, under any point, is a text inside a scroll area
    whose vertical bar stands at ``position`` and moves by ``step`` at
    each scroll event it takes."""

    def __init__(self, position: float | None, step: float) -> None:
        super().__init__()
        self.position, self.step = position, step
        self.text, self.area, self.bar = object(), object(), object()

    def _hit(self, pid, point):
        return self.text, {"role": "AXStaticText", "title": None, "description": None}

    def _copy_attribute(self, element, attribute, **kwargs):
        return {
            (self.text, "AXRole"): "AXStaticText", (self.text, "AXParent"): self.area,
            (self.area, "AXRole"): "AXScrollArea",
            (self.area, "AXVerticalScrollBar"): None if self.position is None else self.bar,
            (self.bar, "AXValue"): self.position,
        }.get((element, attribute))

    def _post(self, event, pid):
        if self.position is not None:
            self.position = min(1.0, self.position + self.step)


@pytest.mark.parametrize(
    ("position", "step", "scrolled", "after"),
    [(0.5, 0.25, True, {"vertical": 0.75}), (1.0, 0.25, False, {"vertical": 1.0}), (None, 0.25, None, None)],
    ids=["moved", "at-its-end", "no-scroll-area"],
)
def test_scroll_says_whether_its_scroll_bars_moved(monkeypatch, position, step, scrolled, after) -> None:
    """scroll returned None, so an agent scrolled a list already at its end
    and took a screenshot to learn nothing moved."""
    mac = _ScrollBars(position, step)
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(mac, "_hold_before_input", lambda pid, window_id=None: None)
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)
    clock = [0.0]
    monkeypatch.setattr(mac, "_now", lambda: clock[0])
    monkeypatch.setattr(mac, "_pause", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    mac.hide_pointer()
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 800, 600))

    result = mac.scroll(-50, app="Demo", x=300, y=200, coordinate_space="screen")

    assert (result["window_id"], result["scrolled"], result["scroll_position"]) == (7, scrolled, after)


def test_scroll_without_a_point_targets_the_screenshot_window_center(monkeypatch) -> None:
    mac = _Described()
    routed = _routed(monkeypatch, mac)
    mac.described = _on_screen_windows(monkeypatch, (42, 7, 100, 50, 800, 600))
    mac._last_screenshot = {
        "pid": 42,
        "window_id": 7,
        "bounds": {"x": 100.0, "y": 50.0, "width": 800.0, "height": 600.0},
        "width": 800,
        "height": 600,
        "scale_x": 1.0,
        "scale_y": 1.0,
    }
    monkeypatch.setattr(mac, "_require_window_unchanged", lambda shot: None)

    mac.scroll(-3, app="Demo", unit="line")

    assert routed == [(42, 7, (400.0, 300.0))]


def test_scroll_without_a_point_or_a_screenshot_of_the_app_targets_its_frontmost_window(
    monkeypatch,
) -> None:
    """A fresh process has no screenshot of the app, and agents there
    had to compute a point by hand before they could scroll at all."""
    mac = MacOS()
    routed = _routed(monkeypatch, mac)
    _on_screen_windows(monkeypatch, (42, 7, 100, 50, 800, 600))
    mac._last_screenshot = {"pid": 11, "bounds": {"x": 0.0, "y": 0.0, "width": 8.0, "height": 6.0}}

    mac.scroll(-3, app="Demo", unit="line")

    assert routed == [(42, 7, (400.0, 300.0))]


def test_scroll_without_a_point_at_an_app_with_no_window_is_refused(monkeypatch) -> None:
    mac = MacOS()
    routed = _routed(monkeypatch, mac)
    _on_screen_windows(monkeypatch)

    with pytest.raises(MacOSError) as excinfo:
        mac.scroll(-3, app="Demo")

    assert excinfo.value.code == ErrorCode.BAD_REQUEST.value
    assert "window_id=" in str(excinfo.value)
    assert routed == []


@pytest.mark.parametrize(
    ("person", "appkit_takes", "accessibility_takes", "activated", "via", "ax_requests"),
    [
        (_Unattended, True, False, True, "appkit", []),
        (_Unattended, False, True, True, "accessibility", [(42, "AXFrontmost", True)]),
        (_Unattended, False, False, False, None, [(42, "AXFrontmost", True)]),
        (_ResumesAfterOneLook, False, True, False, None, []),
    ],
    ids=["appkit", "accessibility", "neither", "person-resumed-before-accessibility"],
)
def test_activate_falls_back_to_accessibility_once_and_reports_what_macos_did(
    monkeypatch, person, appkit_takes, accessibility_takes, activated, via, ax_requests
) -> None:
    mac = person()
    other = {"name": "Other", "bundle_id": None, "pid": 7, "path": None}
    info = {"name": "Test", "bundle_id": None, "pid": 42, "path": None}
    front = [other]
    requests = []

    class _Running:
        def activateWithOptions_(self, options: int) -> bool:
            requests.append(options)
            if appkit_takes:
                front[0] = info
            return True

    def set_attribute(element, attribute, value):
        requests.append((element, attribute, value))
        if accessibility_takes:
            front[0] = info
        return 0

    monkeypatch.setattr(mac, "_resolve_app", lambda app: (_Running(), info))
    monkeypatch.setattr(mac, "_frontmost_app", lambda: front[0])
    monkeypatch.setattr(mac, "is_accessibility_trusted", lambda: True)
    monkeypatch.setattr(macos_module.AS, "AXUIElementCreateApplication", lambda pid: pid)
    monkeypatch.setattr(macos_module.AS, "AXUIElementSetAttributeValue", set_attribute)
    clock = iter(range(10_000))
    monkeypatch.setattr(macos_module.time, "monotonic", lambda: next(clock) * 0.1)
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    result = mac.activate("Test", timeout=0.5)

    assert requests == [macos_module.NSApplicationActivateIgnoringOtherApps, *ax_requests]
    assert result["activated"] is activated
    assert result["via"] == via
    assert result["previous"] == other
    assert result["frontmost"] == (info if activated else other)


class _Typist(MacOS):
    """`MacOS` on a Mac where someone types until ``stops_ms`` on a clock
    that moves only while the harness pauses, or never stops for None.
    Whole milliseconds keep the pause it waits for exact."""

    def __init__(self, stops_ms: int | None) -> None:
        super().__init__()
        self.stops_ms = stops_ms
        self.ms = 0

    def _now(self) -> float:
        return self.ms / 1000

    def _pause(self, seconds: float) -> None:
        self.ms += round(seconds * 1000)

    def _since_person(self) -> float:
        if self.stops_ms is None:
            return 0.0
        return max(0, self.ms - self.stops_ms) / 1000


def test_activate_asks_nothing_while_the_person_at_the_mac_never_pauses() -> None:
    """An app brought forward mid-keystroke took the person's next keys."""
    requests: list[int] = []

    class _Running:
        def activateWithOptions_(self, options: int) -> bool:
            requests.append(options)
            return True

    class _Behind(_Typist):
        def _resolve_app(self, query: str | int | None) -> tuple[_Running, dict[str, object]]:
            return _Running(), {"name": "Test", "bundle_id": None, "pid": 42, "path": None}

        @classmethod
        def _frontmost_app(cls) -> dict[str, object]:
            return {"name": "Other", "bundle_id": None, "pid": 7, "path": None}

    mac = _Behind(None)

    with pytest.raises(MacOSError) as refused:
        mac.activate("Test")

    assert refused.value.code == ErrorCode.TIMEOUT.value
    assert refused.value.details["reason"] == "person_active"
    assert requests == []
    assert mac.ms == 2500


class _Control:
    """An element of process ``pid`` that is its own handle's client and
    records each action performed on it; with ``role``, an Accessibility
    element of that role."""

    def __init__(self, pid: int, role: str | None = None) -> None:
        self.pid = pid
        self.role = role
        self.client = self
        self.performed: list[str] = []

    def perform(self, element: _Control, action: str) -> None:
        element.performed.append(action)


class _Presses(_Typist):
    """`_Typist` whose person never pauses, with process 42 in front and
    `_Control` elements."""

    def __init__(self) -> None:
        super().__init__(None)

    @classmethod
    def _frontmost_app(cls) -> dict[str, object]:
        return {"name": "Front", "bundle_id": None, "pid": 42, "path": None}

    def _element_pid(self, element: int) -> int:
        return self._element(element).pid

    @staticmethod
    def _is_ax_element(value: object) -> bool:
        return isinstance(value, _Control) and value.role is not None

    @staticmethod
    def _copy_attribute(element: _Control, attribute: str, *, checked: bool = False) -> str | None:
        return element.role if attribute == "AXRole" else None


@pytest.mark.parametrize(
    ("pid", "role", "action"),
    [(42, None, "AXPress"), (7, "AXPopUpButton", "AXPress"), (7, None, "AXShowMenu")],
    ids=["press-in-the-app-in-front", "pop-up-button-behind", "menu-behind"],
)
def test_a_press_that_would_take_the_persons_keys_waits_for_them_to_pause(
    pid: int, role: str | None, action: str
) -> None:
    """A press in the app in front moved the focus its person typed into,
    and a menu opened in any app took their next keys; a plain press in
    an app behind takes neither, so it goes at once."""
    mac = _Presses()
    behind, control = _Control(7), _Control(pid, role)

    mac.perform_action(mac._remember_element(behind), "AXPress")
    with pytest.raises(MacOSError) as refused:
        mac.perform_action(mac._remember_element(control), action)

    assert refused.value.details["reason"] == "person_active"
    assert (behind.performed, control.performed, mac.ms) == (["AXPress"], [], 2500)


def test_input_without_target_is_refused(monkeypatch) -> None:
    mac = MacOS()
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(
        macos_module.AS,
        "AXUIElementCopyElementAtPosition",
        lambda *args: pytest.fail("untargeted input must stop before AX hit testing"),
    )

    with pytest.raises(MacOSError, match="requires an app"):
        mac.type("hello")
    with pytest.raises(MacOSError, match="requires an app"):
        mac.click(10, 20, coordinate_space="screen")


def _typing_fakes(monkeypatch, mac: MacOS, *, frontmost_pid: int) -> tuple[list, list[float]]:
    """Fake the keyboard event calls; return the posted events and sleeps."""
    posted: list = []
    sleeps: list[float] = []
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(mac, "_frontmost_app", lambda: {"name": "Front", "pid": frontmost_pid})
    monkeypatch.setattr(mac, "_post", lambda event, pid: posted.append((event, pid)))
    monkeypatch.setattr(mac, "_application_with_pid", lambda pid: None)
    monkeypatch.setattr(mac, "_running_applications", list)
    monkeypatch.setattr(macos_module, "_secure_input_holder", lambda: None)
    monkeypatch.setattr(macos_module.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        macos_module.AS,
        "CGEventCreateKeyboardEvent",
        lambda source, keycode, down: {"keycode": keycode, "down": down},
    )
    monkeypatch.setattr(
        macos_module.AS,
        "CGEventKeyboardSetUnicodeString",
        lambda event, length, text: event.update(length=length, text=text),
    )
    monkeypatch.setattr(
        macos_module.AS,
        "CGEventSetFlags",
        lambda event, flags: event.update(flags=flags),
    )
    return posted, sleeps


def _keyboard_focus(monkeypatch, mac: MacOS, role: str | None) -> None:
    """Fake accessibility naming an element of ``role`` as the app's
    keyboard focus, or no focused element for None, at the
    ApplicationServices boundary."""
    AS = macos_module.AS
    root, focused = object(), object()
    answers = {(root, "AXFocusedUIElement"): focused if role else None, (focused, "AXRole"): role}

    def copy_attribute(element, name, _out):
        value = answers.get((element, name))
        return (AS.kAXErrorNoValue, None) if value is None else (0, value)

    monkeypatch.setattr(mac, "_application_element", lambda pid, **kwargs: root)
    monkeypatch.setattr(AS, "AXUIElementCopyAttributeValue", copy_attribute)


def test_type_into_an_inactive_app_posts_one_event_pair_per_character(monkeypatch) -> None:
    mac = MacOS()
    posted, sleeps = _typing_fakes(monkeypatch, mac, frontmost_pid=7)

    mac.type("aB !🙂", app="Spotify")

    downs = [event for (event, pid) in posted if event["down"]]
    assert [event["keycode"] for event in downs] == [0, 11, 49, 18, 0]
    assert [event["text"] for event in downs] == ["a", "B", " ", "!", "🙂"]
    assert [event["length"] for event in downs] == [1, 1, 1, 1, 2]
    assert downs[0]["flags"] == 0
    assert downs[1]["flags"] == macos_module.AS.kCGEventFlagMaskShift
    assert downs[3]["flags"] == macos_module.AS.kCGEventFlagMaskShift
    assert all(pid == 42 for _, pid in posted)
    assert sleeps == [0.01] * 5


@pytest.mark.parametrize("role", ["AXTextArea", None], ids=["text-area", "focus-not-named"])
def test_type_into_the_frontmost_app_packs_runs_of_text_per_event(monkeypatch, role) -> None:
    """A frontmost app takes text in runs of up to 20 UTF-16 units per
    key event with no pause, split only between code points; a newline
    still travels alone as the Return key. Chrome names no focus until
    its tree is built, and one key per event took 60 characters 0.8 s
    there instead of 0.06 s."""
    mac = _Unattended()
    posted, sleeps = _typing_fakes(monkeypatch, mac, frontmost_pid=42)
    _keyboard_focus(monkeypatch, mac, role)

    mac.type("a" * 19 + "😀" + "b\n" + "c", app="Spotify")

    downs = [event for (event, pid) in posted if event["down"]]
    assert [event["text"] for event in downs] == ["a" * 19, "😀b", "\n", "c"]
    assert [event["length"] for event in downs] == [19, 3, 1, 1]
    assert [event["keycode"] for event in downs] == [0, 0, 36, 0]
    assert [event["flags"] for event in downs] == [0, 0, 0, 0]
    assert [pid for _, pid in posted] == [42] * 8
    assert sleeps == []


def test_type_into_the_frontmost_app_sends_a_key_per_character_outside_text(monkeypatch) -> None:
    """Calculator's keypad reads one key per event: "12+34=" packed into
    one event left only "1" on its display, 36 of 36 runs."""
    mac = _Unattended()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=42)
    _keyboard_focus(monkeypatch, mac, "AXUnknown")

    mac.type("12+34=", app="Calculator")

    assert [event["text"] for event, _ in posted if event["down"]] == list("12+34=")


@pytest.mark.parametrize(
    ("frontmost_pid", "stops_ms", "sent", "waited_ms"),
    [(42, 1000, ["hi"], 1450), (7, None, ["h", "i"], 0)],
    ids=["in-front-after-the-person-pauses", "behind-at-once"],
)
def test_typing_waits_for_the_person_at_the_mac_only_in_the_app_in_front(
    monkeypatch, frontmost_pid, stops_ms, sent, waited_ms
) -> None:
    """Text sent to the app in front while its person typed landed in
    the middle of theirs; an app behind keeps its keys apart from theirs."""
    mac = _Typist(stops_ms)
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=frontmost_pid)
    _keyboard_focus(monkeypatch, mac, "AXTextArea")

    mac.type("hi", app="Spotify")

    assert [event["text"] for event, _ in posted if event["down"]] == sent
    assert mac.ms == waited_ms


def test_typing_into_the_app_in_front_sends_nothing_while_the_person_never_pauses(
    monkeypatch,
) -> None:
    mac = _Typist(None)
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=42)

    with pytest.raises(MacOSError) as refused:
        mac.type("hi", app="Spotify")

    assert refused.value.code == ErrorCode.TIMEOUT.value
    assert refused.value.details["reason"] == "person_active"
    assert posted == []
    assert mac.ms == 2500


class _RunningApp:
    def __init__(self, bundle_id: str, name: str, pid: int = 42) -> None:
        self._bundle_id, self._name, self._pid = bundle_id, name, pid

    def processIdentifier(self) -> int:
        return self._pid

    def bundleIdentifier(self) -> str:
        return self._bundle_id

    def localizedName(self) -> str:
        return self._name

    def isTerminated(self) -> bool:
        return False

    def bundleURL(self) -> None:
        return None


def test_type_sends_nothing_while_another_app_holds_secure_keyboard_entry(monkeypatch) -> None:
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=7)
    apps = {42: _RunningApp("com.apple.TextEdit", "TextEdit"), 77: _RunningApp("com.apple.Terminal", "Terminal")}
    monkeypatch.setattr(mac, "_application_with_pid", apps.get)
    monkeypatch.setattr(macos_module, "_secure_input_holder", lambda: 77)

    with pytest.raises(MacOSError) as refused:
        mac.type("hunter2", app="TextEdit")

    assert refused.value.code == ErrorCode.UNSUPPORTED_OP.value
    assert refused.value.details == {
        "reason": "secure_input_elsewhere", "operation": "type", "pid": 42,
        "holder_pid": 77, "holder": "Terminal",
    }
    assert "hunter2" not in str(refused.value)
    assert posted == []


def test_type_sends_nothing_while_the_app_itself_holds_secure_keyboard_entry(monkeypatch) -> None:
    """A hidden-answer prompt in the target app holds secure entry itself:
    its password field has focus, and typed text would land in it."""
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=42)
    monkeypatch.setattr(macos_module, "_secure_input_holder", lambda: 42)

    with pytest.raises(MacOSError) as refused:
        mac.type("dummy", app="System Events")

    assert refused.value.code == ErrorCode.UNSUPPORTED_OP.value
    assert refused.value.details == {
        "reason": "secure_input_in_app", "operation": "type", "pid": 42, "holder_pid": 42,
    }
    assert posted == []


@pytest.mark.parametrize("holder", [42, 77], ids=["the-app", "another-app"])
def test_key_sends_nothing_while_secure_keyboard_entry_is_on(monkeypatch, holder: int) -> None:
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=42)
    monkeypatch.setattr(macos_module, "_secure_input_holder", lambda: holder)

    with pytest.raises(MacOSError) as refused:
        mac.key("cmd+v", app="TextEdit")

    assert refused.value.details["reason"] == (
        "secure_input_in_app" if holder == 42 else "secure_input_elsewhere"
    )
    assert refused.value.details["operation"] == "key"
    assert posted == []


def test_key_sends_nothing_to_an_app_that_keeps_secrets(monkeypatch) -> None:
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=42)
    monkeypatch.setattr(mac, "_application_with_pid",
                        lambda pid: _RunningApp("com.apple.keychainaccess", "Keychain Access"))

    with pytest.raises(MacOSError) as refused:
        mac.key("cmd+v", app="Keychain Access")

    assert refused.value.details["reason"] == "secret_keeper_app"
    assert posted == []


def _set_fakes(monkeypatch, mac: MacOS) -> list:
    written: list = []
    monkeypatch.setattr(mac, "_element", lambda index: object())
    monkeypatch.setattr(mac, "_element_pid", lambda index: 42)
    monkeypatch.setattr(mac, "_yield_to_person", lambda pid, doing, forward=False, press=False, closes_menus=False: None)
    monkeypatch.setattr(mac, "_hold_before_input", lambda pid: None)
    monkeypatch.setattr(mac, "_show_element_pointer", lambda index: False)
    monkeypatch.setattr(mac, "_is_ax_element", lambda element: True)
    monkeypatch.setattr(mac, "_application_with_pid", lambda pid: None)
    monkeypatch.setattr(mac, "_running_applications", list)
    monkeypatch.setattr(
        macos_module.AS, "AXUIElementSetAttributeValue",
        lambda element, attribute, value: written.append((attribute, value)) or 0,
    )
    return written


def test_set_writes_no_text_while_secure_keyboard_entry_is_on(monkeypatch) -> None:
    mac = MacOS()
    written = _set_fakes(monkeypatch, mac)
    monkeypatch.setattr(macos_module, "_secure_input_holder", lambda: 77)

    with pytest.raises(MacOSError) as refused:
        mac.set(3, "dummy")

    assert refused.value.details["reason"] == "secure_input_elsewhere"
    assert refused.value.details["operation"] == "set"
    assert written == []


def test_set_writes_no_text_to_an_app_that_keeps_secrets(monkeypatch) -> None:
    mac = MacOS()
    written = _set_fakes(monkeypatch, mac)
    monkeypatch.setattr(macos_module, "_secure_input_holder", lambda: None)
    monkeypatch.setattr(mac, "_application_with_pid",
                        lambda pid: _RunningApp("com.1password.1password", "1Password"))

    with pytest.raises(MacOSError) as refused:
        mac.set(3, "dummy")

    assert refused.value.details["reason"] == "secret_keeper_app"
    assert written == []


def test_set_of_a_non_text_value_goes_on_under_secure_keyboard_entry(monkeypatch) -> None:
    mac = MacOS()
    written = _set_fakes(monkeypatch, mac)
    monkeypatch.setattr(macos_module, "_secure_input_holder", lambda: 77)

    mac.set(3, True, "AXExpanded")

    assert written == [("AXExpanded", True)]


@pytest.mark.parametrize("bundle_id", sorted(macos_module._SECRET_KEEPERS))
def test_type_sends_nothing_to_an_app_that_keeps_secrets(monkeypatch, bundle_id: str) -> None:
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=42)
    monkeypatch.setattr(mac, "_application_with_pid", lambda pid: _RunningApp(bundle_id, "Keeper"))

    with pytest.raises(MacOSError) as refused:
        mac.type("hunter2", app="Keeper")

    assert refused.value.code == ErrorCode.UNSUPPORTED_OP.value
    assert refused.value.details["reason"] == "secret_keeper_app"
    assert refused.value.details["bundle_id"] == bundle_id
    assert posted == []


def test_type_finds_a_secret_keeper_the_direct_pid_lookup_misses(monkeypatch) -> None:
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=42)
    monkeypatch.setattr(mac, "_running_applications",
                        lambda: [_RunningApp("com.apple.TextEdit", "TextEdit", pid=7),
                                 _RunningApp("com.bitwarden.desktop", "Bitwarden", pid=42)])

    with pytest.raises(MacOSError) as refused:
        mac.type("hunter2", app="Bitwarden")

    assert refused.value.details["reason"] == "secret_keeper_app"
    assert refused.value.details["bundle_id"] == "com.bitwarden.desktop"
    assert posted == []


def test_type_names_a_secure_input_holder_the_direct_pid_lookup_misses(monkeypatch) -> None:
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=42)
    monkeypatch.setattr(mac, "_running_applications",
                        lambda: [_RunningApp("com.apple.Terminal", "Terminal", pid=77)])
    monkeypatch.setattr(macos_module, "_secure_input_holder", lambda: 77)

    with pytest.raises(MacOSError) as refused:
        mac.type("hunter2", app="TextEdit")

    assert refused.value.details["holder"] == "Terminal"
    assert posted == []


def _allow_secret_input(monkeypatch, tmp_path, minutes: float) -> None:
    monkeypatch.setenv("MACOS_HARNESS_HOME", str(tmp_path))
    macos_module.allow_secret_input(minutes)


def test_type_reaches_a_password_manager_while_the_owner_allows_it(monkeypatch, tmp_path) -> None:
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=42)
    monkeypatch.setattr(mac, "_application_with_pid",
                        lambda pid: _RunningApp("com.apple.Passwords", "Passwords"))
    monkeypatch.setattr(macos_module, "_secure_input_holder", lambda: 42)
    _allow_secret_input(monkeypatch, tmp_path, 5)

    mac.type("hi", app="Passwords")

    assert [event["text"] for event, _ in posted if event["down"]] == ["hi"]


def test_type_is_refused_again_once_the_owner_ends_the_allowance(monkeypatch, tmp_path) -> None:
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=42)
    monkeypatch.setattr(mac, "_application_with_pid",
                        lambda pid: _RunningApp("com.apple.Passwords", "Passwords"))
    _allow_secret_input(monkeypatch, tmp_path, 5)
    macos_module.allow_secret_input(None)

    with pytest.raises(MacOSError) as refused:
        mac.type("hunter2", app="Passwords")

    assert refused.value.details["reason"] == "secret_keeper_app"
    assert posted == []


def test_an_expired_allowance_refuses(monkeypatch, tmp_path) -> None:
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=42)
    monkeypatch.setattr(mac, "_application_with_pid",
                        lambda pid: _RunningApp("com.apple.Passwords", "Passwords"))
    _allow_secret_input(monkeypatch, tmp_path, -1)

    with pytest.raises(MacOSError) as refused:
        mac.type("hunter2", app="Passwords")

    assert refused.value.details["reason"] == "secret_keeper_app"
    assert posted == []


def test_the_allowance_does_not_cover_a_password_field_in_another_app(monkeypatch, tmp_path) -> None:
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=42)
    monkeypatch.setattr(mac, "_running_applications",
                        lambda: [_RunningApp("com.apple.Terminal", "Terminal", pid=77)])
    monkeypatch.setattr(macos_module, "_secure_input_holder", lambda: 77)
    _allow_secret_input(monkeypatch, tmp_path, 5)

    with pytest.raises(MacOSError) as refused:
        mac.type("hunter2", app="TextEdit")

    assert refused.value.details["reason"] == "secure_input_elsewhere"
    assert posted == []


def test_secure_input_holder_reads_the_session_dictionary(monkeypatch) -> None:
    monkeypatch.setattr(macos_module.AS, "CGSessionCopyCurrentDictionary",
                        lambda: {"kCGSSessionSecureInputPID": 77})
    assert real_secure_input_holder() == 77
    monkeypatch.setattr(macos_module.AS, "CGSessionCopyCurrentDictionary", dict)
    assert real_secure_input_holder() is None


def test_type_waits_while_another_run_sends_the_app_input(monkeypatch, hold_app_input) -> None:
    """Keys go to whichever window the app has focused, so another run
    typing into a second window of the app would carry these keys there."""
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=7)
    holder = hold_app_input(42)
    typing = threading.Thread(target=mac.type, args=("hi",), kwargs={"app": "Spotify"})

    typing.start()
    typing.join(0.2)
    sent_while_held = list(posted)
    assert holder.stdin is not None
    holder.stdin.close()
    typing.join(5)

    assert sent_while_held == []
    assert [event["text"] for event, _ in posted if event["down"]] == ["h", "i"]


def test_key_posts_real_modifier_transitions(monkeypatch) -> None:
    mac = MacOS()
    posted = []
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(mac, "_frontmost_app", lambda: {"name": "Other", "pid": 7})
    monkeypatch.setattr(mac, "_post", lambda event, pid: posted.append((event, pid)))
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        macos_module.AS,
        "CGEventCreateKeyboardEvent",
        lambda source, keycode, down: {"keycode": keycode, "down": down},
    )
    monkeypatch.setattr(
        macos_module.AS,
        "CGEventSetFlags",
        lambda event, flags: event.update(flags=flags),
    )

    mac.key("cmd+shift+a", app="Spotify")

    command = macos_module.AS.kCGEventFlagMaskCommand
    shift = macos_module.AS.kCGEventFlagMaskShift
    assert [event for event, _ in posted] == [
        {"keycode": 55, "down": True, "flags": command},
        {"keycode": 56, "down": True, "flags": command | shift},
        {"keycode": 0, "down": True, "flags": command | shift},
        {"keycode": 0, "down": False, "flags": command | shift},
        {"keycode": 56, "down": False, "flags": command},
        {"keycode": 55, "down": False, "flags": 0},
    ]
    assert all(pid == 42 for _, pid in posted)


class _KeysInBackground(MacOS):
    """`MacOS` sending keys to pid 42 behind another app, recording each
    key event it posts as (keycode, down, flags) and nothing else."""

    def __init__(self, monkeypatch) -> None:
        super().__init__()
        self.posted: list[tuple[int, bool, int]] = []
        self.front = [{"name": "Other", "pid": 7}]
        monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)
        monkeypatch.setattr(macos_module, "_resume", lambda pid: None)
        monkeypatch.setattr(
            macos_module.AS, "CGEventCreateKeyboardEvent",
            lambda source, keycode, down: {"keycode": keycode, "down": down, "flags": 0},
        )
        monkeypatch.setattr(macos_module.AS, "CGEventSetFlags", lambda event, flags: event.update(flags=flags))

    def _ensure_accessibility(self) -> None:
        return None

    def _ensure_post_events(self) -> None:
        return None

    def _pid(self, app: str | int | None) -> int:
        return 42

    def _frontmost_app(self) -> dict[str, object]:
        return self.front[0] if len(self.front) == 1 else self.front.pop(0)

    def _hold_before_input(self, pid: int | None, window_id: int | None = None) -> None:
        return None

    def _keyboard_window(self, pid: int, window_id: int | None, in_front: bool) -> int | None:
        return None

    def _name_warning(self, *args: object) -> None:
        return None

    def _post(self, event: dict[str, object], pid: int | None) -> None:
        assert pid == 42
        self.posted.append((event["keycode"], event["down"], event["flags"]))


_CMD = macos_module.AS.kCGEventFlagMaskCommand
_SHIFT = macos_module.AS.kCGEventFlagMaskShift


def _pressed(keycode: int, flags: int = 0) -> list[tuple[int, bool, int]]:
    return [(keycode, True, flags), (keycode, False, flags)]


@pytest.mark.parametrize(
    ("key", "posted"),
    [
        ("cmd+-", [(55, True, _CMD), *_pressed(27, _CMD), (55, False, 0)]),
        ("-", _pressed(27)),
        ("cmd+shift+-", [
            (55, True, _CMD), (56, True, _CMD | _SHIFT), *_pressed(27, _CMD | _SHIFT),
            (56, False, _CMD), (55, False, 0),
        ]),
        ("cmd+?", [
            (55, True, _CMD), (56, True, _CMD | _SHIFT), *_pressed(44, _CMD | _SHIFT),
            (56, False, _CMD), (55, False, 0),
        ]),
        ("cmd--", [(55, True, _CMD), *_pressed(27, _CMD), (55, False, 0)]),
        ("cmd-z", [(55, True, _CMD), *_pressed(6, _CMD), (55, False, 0)]),
        ("f5", _pressed(96)),
        ("page-down", _pressed(121)),
        ("forwarddelete", _pressed(117)),
        ("slash", _pressed(44)),
        ("minus", _pressed(27)),
    ],
)
def test_key_presses_the_key_it_names(monkeypatch, key, posted) -> None:
    """"-" was taken for a separator, so cmd+- pressed nothing; "?" and the
    other names here were refused."""
    mac = _KeysInBackground(monkeypatch)

    mac.key(key, app=42)

    assert mac.posted == posted


@pytest.mark.parametrize(
    ("number", "keycode"),
    list(enumerate((122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111, 105, 107, 113, 106, 64, 79, 80, 90), 1)),
)
def test_key_presses_each_function_key(monkeypatch, number, keycode) -> None:
    """kVK_F1 to kVK_F20 from HIToolbox's Events.h."""
    mac = _KeysInBackground(monkeypatch)

    mac.key(f"F{number}", app=42)

    assert mac.posted == _pressed(keycode)


def test_key_repeat_presses_the_key_that_many_times_under_one_hold(monkeypatch) -> None:
    mac = _KeysInBackground(monkeypatch)

    mac.key("cmd+down", app=42, repeat=3)

    assert mac.posted == [(55, True, _CMD), *_pressed(125, _CMD) * 3, (55, False, 0)]


def test_key_repeat_stops_once_the_app_comes_forward(monkeypatch) -> None:
    mac = _KeysInBackground(monkeypatch)
    # Asked before the person's pause, before the first press, then before each next one.
    mac.front = [*[{"name": "Other", "pid": 7}] * 3, {"name": "Target", "pid": 42}]

    with pytest.raises(FocusChangedError):
        mac.key("down", app=42, repeat=5)

    assert mac.posted == _pressed(125) * 2


@pytest.mark.parametrize("repeat", [0, -1, True, 1.5])
def test_key_refuses_a_repeat_that_is_no_count_and_sends_nothing(monkeypatch, repeat) -> None:
    mac = _KeysInBackground(monkeypatch)

    with pytest.raises(MacOSError) as refused:
        mac.key("down", app=42, repeat=repeat)

    assert (refused.value.code, refused.value.details["parameter"], mac.posted) == (
        ErrorCode.BAD_REQUEST.value, "repeat", []
    )


@pytest.mark.parametrize(
    ("key", "parameter"),
    [("", "key"), ("cmd+", "key"), ("hyper+a", "modifier"), ("cmd+é", "key")],
)
def test_key_refuses_what_names_no_key_and_sends_nothing(monkeypatch, key, parameter) -> None:
    mac = _KeysInBackground(monkeypatch)

    with pytest.raises(MacOSError) as refused:
        mac.key(key, app=42)

    assert (refused.value.code, refused.value.details["parameter"], mac.posted) == (
        ErrorCode.BAD_REQUEST.value, parameter, []
    )


@pytest.mark.parametrize(("front", "stopped"), [
    pytest.param(42, False, id="the person switched to the target before the keys went"),
    pytest.param(7, True, id="the target came forward during the keys"),
])
def test_typing_is_measured_against_the_app_in_front_as_its_keys_begin(
    monkeypatch, front: int, stopped: bool,
) -> None:
    """The person cmd-tabbed to the agent's target while its focus records
    took a second; measured against the app read before, the agent's
    typing stopped with FocusChangedError as if the target had come forward
    by itself."""
    mac = _Unattended()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=7)
    fronts = iter([front, 42])
    monkeypatch.setattr(mac, "_keyboard_window", lambda pid, window_id, in_front: None)
    monkeypatch.setattr(mac, "_application_with_pid", lambda pid: _RunningApp("com.example.app", f"pid {pid}", pid))
    monkeypatch.setattr(mac, "_app_info", lambda app: {"name": app.localizedName(), "pid": app.processIdentifier()})
    monkeypatch.setattr(macos_module._focus, "_SKY", object())
    monkeypatch.setattr(macos_module._focus, "front_pid", lambda: next(fronts, 42))
    monkeypatch.setattr(macos_module._focus, "_arm", lambda target, menus: (macos_module._focus.front_pid(), False))
    monkeypatch.setattr(macos_module._focus, "give_back", lambda target: False)

    if stopped:
        with pytest.raises(FocusChangedError):
            mac.type("a", app=42)
    else:
        mac.type("a", app=42)

    assert [event["text"] for event, _ in posted if event["down"]] == ["a"]


def test_typing_stops_if_target_becomes_frontmost(monkeypatch) -> None:
    mac = MacOS()
    posted = []
    focus = iter(
        [
            {"name": "Terminal", "pid": 7},
            {"name": "Terminal", "pid": 7},
            {"name": "Spotify", "pid": 42},
        ]
    )
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(mac, "_frontmost_app", lambda: next(focus))
    monkeypatch.setattr(mac, "_post", lambda event, pid: posted.append((event, pid)))
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        macos_module.AS,
        "CGEventCreateKeyboardEvent",
        lambda source, keycode, down: {"keycode": keycode, "down": down},
    )
    monkeypatch.setattr(
        macos_module.AS,
        "CGEventKeyboardSetUnicodeString",
        lambda event, length, text: event.update(text=text),
    )
    monkeypatch.setattr(
        macos_module.AS,
        "CGEventSetFlags",
        lambda event, flags: event.update(flags=flags),
    )

    with pytest.raises(FocusChangedError, match="became frontmost during typing"):
        mac.type("ab", app="Spotify")

    assert len(posted) == 2


class _Desk(_Unattended):
    """An app whose keys go to window ``key``, at a focused control or none,
    until focus records or a raise make window 6 its key window."""

    def __init__(self, key: int, control: object | None) -> None:
        super().__init__()
        self.key, self.control = key, control

    def _focused_window_id(self, pid: int) -> int | None:
        return self.key

    def _focused_control(self, pid: int) -> object | None:
        return self.control

    def _keyboard_target(self, pid: int, window_id: int) -> None:
        return None

    def _hold_before_input(self, pid: int | None, window_id: int | None = None) -> None:
        return None

    def _focus_takes_single_keys(self, pid: int) -> bool:
        return False

    def _ax_windows(self, pid: int) -> list[object]:
        return ["window 6"]

    @staticmethod
    def _ax_window_id(window: object) -> int | None:
        return 6


@pytest.mark.parametrize(("frontmost", "records", "key", "control", "named", "menu", "made", "raised"), [
    pytest.param(7, True, 5, object(), 6, False, [(6, 5)], [], id="another window has the keys of an app behind"),
    pytest.param(7, True, 6, None, None, False, [(6, 6)], [],
                 id="the window of an app behind holds no focused control"),
    pytest.param(7, True, 6, None, None, True, [], [], id="an app behind shows a menu, which has its keys"),
    pytest.param(42, True, 5, object(), 6, False, [], ["AXRaise"],
                 id="another window has the keys of the app in front"),
    pytest.param(7, False, 5, object(), 6, False, [], ["AXRaise"], id="no focus records on this macOS"),
])
def test_keys_to_another_window_raise_it_only_where_the_person_sees_what_takes_them(
    monkeypatch, frontmost: int, records: bool, key: int, control: object | None, named: int | None, menu: bool,
    made: list[tuple[int, int]], raised: list[str],
) -> None:
    """Raising the window to give it the keys put it over the person's
    window, and a LibreOffice never made active dropped every key. In the
    app in front the keys must go where the person sees them: there, and
    where the focus records are missing, the window is raised as before.
    The Down key an agent sent to the menu its press had opened closed it,
    the window it went to being made key."""
    mac = _Desk(key, control)
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=frontmost)
    performed: list[str] = []
    asked: list[tuple[int, int]] = []

    def make_key(window_id: int, current: int) -> bool:
        asked.append((window_id, current))
        mac.key, mac.control = window_id, object()
        return True

    def perform(element: object, action: str) -> int:
        performed.append(action)
        mac.key = 6
        return 0

    monkeypatch.setattr(macos_module._focus, "available", lambda: records)
    monkeypatch.setattr(macos_module._focus, "make_key", make_key)
    monkeypatch.setattr(macos_module._focus, "menus", lambda pid: {500} if menu else set())
    monkeypatch.setattr(macos_module.AS, "AXUIElementPerformAction", perform)
    monkeypatch.setattr(macos_module.AS, "AXUIElementSetAttributeValue", lambda element, name, value: 0)

    result = mac.type("a", app=42, window_id=named)

    assert (asked, performed, result["window_id"]) == (made, raised, 6)
    assert [event["text"] for event, _ in posted if event["down"]] == ["a"]


class _KeysMoveAway(MacOS):
    """An app whose keys go to window 5 until, at look ``moved_at``,
    something else has moved them to window 6."""

    def __init__(self, moved_at: int) -> None:
        super().__init__()
        self.focused = iter([5] * (moved_at - 1) + [6])

    def _keyboard_window(self, pid: int, window_id: int | None, in_front: bool) -> int | None:
        return 5

    def _focused_window_id(self, pid: int) -> int | None:
        return next(self.focused)


@pytest.mark.parametrize(
    ("moved_at", "sent", "reason"),
    [(3, ["a", "b"], None), (1, [], "focus_moved_before_dispatch")],
    ids=["mid-text", "before-the-first-character"],
)
def test_typing_stops_once_the_app_moves_its_keys_to_another_window(
    monkeypatch, moved_at, sent, reason
) -> None:
    """Something that does not wait its turn, a person's click or the app
    itself, moving the app's keys to another window mid-text sent the rest
    of the text into that window. Only a stop before the first character
    says nothing was sent, which frees a `mac.do` call's ``once`` token."""
    mac = _KeysMoveAway(moved_at)
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=7)

    with pytest.raises(FocusChangedError) as stopped:
        mac.type("abc", app=42)

    assert [event["text"] for event, _ in posted if event["down"]] == sent
    assert stopped.value.details["focused_window_id"] == 6
    assert stopped.value.details["characters_sent"] == len(sent)
    assert stopped.value.details.get("reason") == reason


def test_keys_for_a_named_window_follow_no_element_while_another_window_has_them(
    monkeypatch,
) -> None:
    """Another run may focus its own window between a `do.type` naming
    window 5 and its keys, and the raw verb focuses window 5 again before
    sending, so focus over there must not read as the keys' element
    moving."""
    mac = MacOS()
    field = object()
    monkeypatch.setattr(mac, "_focused_window_id", lambda pid: 6)
    monkeypatch.setattr(mac, "_application_element", lambda pid, **kwargs: object())
    monkeypatch.setattr(mac, "_copy_attribute", lambda element, attribute, **kwargs: field)

    assert mac._focused_element(42, 5) is None
    assert mac._element(mac._focused_element(42, 6)) is field
    assert mac._element(mac._focused_element(42, None)) is field


def test_coordinate_click_never_guesses_an_ax_action(monkeypatch) -> None:
    mac = MacOS()
    posted = []
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(
        mac,
        "_application_element",
        lambda pid: pytest.fail("raw click must not inspect AX"),
    )
    monkeypatch.setattr(mac, "_post", lambda event, pid: posted.append(pid))
    mac.hide_pointer()
    _on_screen_windows(monkeypatch, (42, 7, 0, 0, 800, 600))

    mac.click(10, 20, app="Slack", coordinate_space="screen")

    assert posted == [42, 42]


def test_click_screen_space_omits_image_coordinates_from_a_different_app(
    monkeypatch,
) -> None:
    """A screenshot of app A must never leak into the pointer info of a
    screen-space click aimed at app B: the ``image``/``inside`` keys are
    only meaningful for the app the retained screenshot actually belongs
    to, and ``coordinate_space='screen'`` never even asserts they match."""
    mac = MacOS()
    mac._last_screenshot = {
        "pid": 111,  # app A
        "bounds": {"x": 0.0, "y": 0.0, "width": 400.0, "height": 300.0},
        "width": 800,
        "height": 600,
        "scale_x": 2.0,
        "scale_y": 2.0,
    }
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 222)  # app B
    monkeypatch.setattr(mac, "_post", lambda event, pid: None)
    mac.hide_pointer()
    _on_screen_windows(monkeypatch, (222, 9, 0, 0, 800, 600))

    pointer = mac.click(10, 20, app="B", coordinate_space="screen")

    assert pointer["screen"] == {"x": 10.0, "y": 20.0}
    assert pointer["window_id"] == 9
    assert "image" not in pointer
    assert "inside" not in pointer


@pytest.mark.parametrize(("frontmost_pid", "in_front"), [(222, True), (7, False)])
def test_click_reports_whether_its_app_was_in_front(monkeypatch, frontmost_pid, in_front) -> None:
    mac = _Unattended()
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 222)
    monkeypatch.setattr(mac, "_post", lambda event, pid: None)
    monkeypatch.setattr(mac, "_frontmost_app", lambda: {"name": "Front", "pid": frontmost_pid})
    mac.hide_pointer()
    _on_screen_windows(monkeypatch, (222, 9, 0, 0, 800, 600))

    pointer = mac.click(10, 20, app="B", coordinate_space="screen")

    assert pointer["target_is_frontmost"] is in_front
    assert ("mac.activate(222)" in pointer.get("note", "")) is not in_front


class _ClickInFront(_ResumesAfterOneLook):
    """A click aimed at process 222, the app in front, that keeps the pid
    of each event it would post."""

    def __init__(self) -> None:
        super().__init__()
        self.posted: list[int | None] = []

    def _ensure_accessibility(self) -> None:
        pass

    def _ensure_post_events(self) -> None:
        pass

    def _pid(self, app: str | int | None) -> int:
        return 222

    @classmethod
    def _frontmost_app(cls) -> dict[str, object]:
        return {"name": "Front", "pid": 222}

    def _post(self, event: object, pid: int | None) -> None:
        self.posted.append(pid)


def test_a_click_in_front_posts_nothing_once_the_person_resumes(monkeypatch) -> None:
    """The person at the Mac started again while the click found its
    window; posting it then moved their caret mid-keystroke."""
    mac = _ClickInFront()
    mac.hide_pointer()
    _on_screen_windows(monkeypatch, (222, 9, 0, 0, 800, 600))

    with pytest.raises(MacOSError) as refused:
        mac.click(10, 20, app="B", coordinate_space="screen")

    assert refused.value.details["reason"] == "person_active"
    assert (mac.looks, mac.posted) == (2, [])


def test_screen_point_requires_screenshot() -> None:
    mac = MacOS()
    with pytest.raises(MacOSError) as failure:
        mac._screen_point(10, 20, "screenshot")
    assert failure.value.code == ErrorCode.BAD_REQUEST


def test_screen_point_converts_retina_pixels() -> None:
    mac = MacOS()
    mac._last_screenshot = {
        "bounds": {"x": -100.0, "y": 50.0, "width": 800.0, "height": 600.0},
        "scale_x": 2.0,
        "scale_y": 2.0,
        "width": 1600,
        "height": 1200,
    }
    assert mac._screen_point(400, 200, "screenshot") == (100.0, 150.0)
    assert mac._screen_point(400, 200, "window") == (300.0, 250.0)
    assert mac._screen_point(400, 200, "screen") == (400.0, 200.0)


def test_move_is_logical_only(monkeypatch) -> None:
    mac = MacOS()
    overlay_moves = []
    mac._last_screenshot = {
        "pid": 42,
        "window_id": 7,
        "bounds": {"x": 100.0, "y": 200.0, "width": 400.0, "height": 300.0},
        "width": 800,
        "height": 600,
        "scale_x": 2.0,
        "scale_y": 2.0,
    }
    monkeypatch.setattr(mac, "_require_window_unchanged", lambda shot: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(
        mac,
        "_post",
        lambda event, pid: pytest.fail("logical movement must not post an event"),
    )
    monkeypatch.setattr(
        mac._overlay,
        "move",
        lambda x, y, *, duration: overlay_moves.append((x, y, duration)),
    )

    position = mac.move(200, 100, app="Test", duration=0.3)

    assert position == {
        "screen": {"x": 200.0, "y": 250.0},
        "image": {"x": 200.0, "y": 100.0},
        "inside": True,
    }
    assert overlay_moves == [(200.0, 250.0, 0.3)]


def test_move_requires_an_app_for_non_screen_coordinates(monkeypatch) -> None:
    mac = MacOS()
    mac._last_screenshot = {
        "pid": 42,
        "bounds": {"x": 100.0, "y": 200.0, "width": 400.0, "height": 300.0},
        "width": 800,
        "height": 600,
        "scale_x": 2.0,
        "scale_y": 2.0,
    }
    monkeypatch.setattr(
        mac._overlay,
        "move",
        lambda x, y, *, duration: pytest.fail(
            "must reject before ever moving the overlay pointer"
        ),
    )

    # No app given and no prior app snapshot: a screenshot/window-relative
    # move has nothing to bind its conversion to, and must fail closed
    # rather than silently reusing whatever `_last_screenshot` holds.
    with pytest.raises(MacOSError, match="requires an app") as exc_info:
        mac.move(200, 100)
    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["parameter"] == "app"


def test_move_rejects_a_screenshot_bound_to_a_different_app(monkeypatch) -> None:
    mac = MacOS()
    mac._last_screenshot = {
        "pid": 99,
        "bounds": {"x": 100.0, "y": 200.0, "width": 400.0, "height": 300.0},
        "width": 800,
        "height": 600,
        "scale_x": 2.0,
        "scale_y": 2.0,
    }
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(
        mac._overlay,
        "move",
        lambda x, y, *, duration: pytest.fail(
            "must reject before ever moving the overlay pointer"
        ),
    )

    with pytest.raises(MacOSError, match="targets pid 99") as exc_info:
        mac.move(200, 100, app="Other")
    assert exc_info.value.code == ErrorCode.BAD_REQUEST


def test_move_screen_space_stays_app_free(monkeypatch) -> None:
    mac = MacOS()
    overlay_moves = []
    monkeypatch.setattr(mac, "_pid", lambda app: pytest.fail("screen-space move must not resolve an app"))
    monkeypatch.setattr(
        mac._overlay,
        "move",
        lambda x, y, *, duration: overlay_moves.append((x, y, duration)),
    )

    position = mac.move(10, 20, coordinate_space="screen")

    assert position == {"screen": {"x": 10.0, "y": 20.0}}
    assert overlay_moves == [(10.0, 20.0, 0.16)]


def test_pointer_overlay_controls(monkeypatch) -> None:
    mac = MacOS()
    calls = []
    monkeypatch.setattr(
        mac._overlay,
        "move",
        lambda x, y, *, duration: calls.append(("move", x, y, duration)),
    )
    monkeypatch.setattr(
        mac._overlay,
        "show",
        lambda x, y: calls.append(("show", x, y)),
    )
    monkeypatch.setattr(mac._overlay, "hide", lambda: calls.append(("hide",)))

    mac.move(10, 20, coordinate_space="screen")
    mac.hide_pointer()
    mac.show_pointer()

    assert calls == [
        ("move", 10.0, 20.0, 0.16),
        ("hide",),
        ("show", 10.0, 20.0),
    ]


_SRGB = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
_RGBA = Quartz.kCGImageAlphaPremultipliedLast | Quartz.kCGBitmapByteOrder32Big


def _white_image(width: int, height: int):
    context = Quartz.CGBitmapContextCreate(None, width, height, 8, 0, _SRGB, _RGBA)
    Quartz.CGContextSetRGBFillColor(context, 1, 1, 1, 1)
    Quartz.CGContextFillRect(context, Quartz.CGRectMake(0, 0, width, height))
    return Quartz.CGBitmapContextCreateImage(context)


def _png_pixel(path: Path, x: int, y: int) -> tuple[int, ...]:
    """Return the RGBA bytes of top-left pixel (x, y) in the PNG at ``path``."""
    source = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(str(path)), None)
    image = Quartz.CGImageSourceCreateImageAtIndex(source, 0, None)
    width = Quartz.CGImageGetWidth(image)
    height = Quartz.CGImageGetHeight(image)
    context = Quartz.CGBitmapContextCreate(None, 1, 1, 8, 4, _SRGB, _RGBA)
    # Core Graphics draws bottom-up; shift so the wanted pixel lands at (0, 0).
    Quartz.CGContextDrawImage(
        context, Quartz.CGRectMake(-x, -(height - 1 - y), width, height), image
    )
    pixel = Quartz.CGBitmapContextCreateImage(context)
    data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(pixel))
    return tuple(bytes(data)[:4])


_WHITE = (255, 255, 255, 255)


def _fake_app(mac: MacOS, monkeypatch) -> None:
    """Stand in for the OS: app Test, pid 42, frontmost, with one window, 7."""
    monkeypatch.setattr(mac, "_ensure_screen_recording", lambda: None)
    monkeypatch.setattr(
        mac, "_resolve_app", lambda app: (object(), {"name": "Test", "pid": 42})
    )
    monkeypatch.setattr(
        mac,
        "windows",
        lambda app: [{"window_id": 7, "title": "Doc", "pid": 42, "layer": 0, "on_screen": True}],
    )
    monkeypatch.setattr(
        mac,
        "_frontmost_app",
        lambda: {"name": "Test", "bundle_id": "test", "pid": 42, "path": None},
    )
    monkeypatch.setattr(mac._overlay, "_send", lambda payload, *, start=True: None)


def _fake_window_capture(mac: MacOS, monkeypatch) -> None:
    """Stand in for the OS: a 400x300pt window on another Space, rendered 2x."""
    _fake_app(mac, monkeypatch)

    def capture_window(window_id, *, max_width, max_height, catalog, size=None, timeout=5.0):
        return WindowCapture(
            image=_white_image(800, 600),
            width=800,
            height=600,
            bounds={"x": 100.0, "y": 200.0, "width": 400.0, "height": 300.0},
            on_screen=False,
            captured_at=1234.5,
        )

    monkeypatch.setattr(capture_module, "capture_window", capture_window)


def _cropped_window_shot(mac: _Described, monkeypatch, tmp_path: Path) -> dict[str, object]:
    """`see` a 200x100pt part of the 400x300pt window at (100, 200), drawn at
    twice its 2x pixels, with clicks routed as `_routed` records them."""
    _fake_window_capture(mac, monkeypatch)
    mac.described = _on_screen_windows(monkeypatch, (42, 7, 100, 200, 400, 300))
    return mac.see("Test", path=tmp_path / "part.png", crop=(100, 50, 200, 100), zoom=2)


def test_a_cropped_zoomed_picture_maps_its_pixels_back_to_the_window(
    tmp_path: Path, monkeypatch
) -> None:
    """A game window shrunk to fit a picture had text too small to read;
    a cut drawn larger must still map its pixels to the right point."""
    mac = _Described()
    routed = _routed(monkeypatch, mac)
    shot = _cropped_window_shot(mac, monkeypatch, tmp_path)

    mac.click(400, 200, app="Test")

    assert (shot["width"], shot["height"]) == (800, 400)
    assert shot["bounds"] == {"x": 200.0, "y": 250.0, "width": 200.0, "height": 100.0}
    assert routed[0] == (42, 7, (200.0, 100.0))


def test_a_point_outside_the_picture_is_refused_before_any_click(
    tmp_path: Path, monkeypatch
) -> None:
    """A point misread off a picture landed beside its button while the
    result said it was inside; a point past the picture's edge must not
    reach the app at all."""
    mac = _Described()
    routed = _routed(monkeypatch, mac)
    _cropped_window_shot(mac, monkeypatch, tmp_path)

    with pytest.raises(MacOSError) as refused:
        mac.click(801, 200, app="Test")

    assert refused.value.code == ErrorCode.BAD_REQUEST
    assert routed == []


def test_see_reports_pointer_position_and_draws_it_only_on_request(
    tmp_path: Path, monkeypatch
) -> None:
    mac = MacOS()
    _fake_window_capture(mac, monkeypatch)
    path = tmp_path / "window.png"
    mac.move(300, 350, coordinate_space="screen")

    plain = mac.see("Test", path=path, max_width=800, max_height=800)

    assert (plain["width"], plain["height"]) == (800, 600)
    assert plain["virtual_pointer"] == {
        "screen": {"x": 300.0, "y": 350.0},
        "image": {"x": 400.0, "y": 300.0},
        "inside": True,
        "visible": True,
    }
    assert plain["focus"] == {
        "frontmost": {"name": "Test", "bundle_id": "test", "pid": 42, "path": None},
        "target_is_frontmost": True,
    }
    assert (plain["on_screen"], plain["captured_at"]) == (False, 1234.5)
    assert _png_pixel(path, 404, 312) == _WHITE

    drawn = mac.see("Test", path=path, max_width=800, max_height=800, show_pointer=True)

    assert drawn["virtual_pointer"]["visible"] is True
    assert _png_pixel(path, 404, 312) != _WHITE


def test_see_does_not_draw_a_hidden_pointer(tmp_path: Path, monkeypatch) -> None:
    mac = MacOS()
    _fake_window_capture(mac, monkeypatch)
    path = tmp_path / "window.png"
    mac.move(300, 350, coordinate_space="screen")
    mac.hide_pointer()

    hidden = mac.see(
        "Test", path=path, max_width=800, max_height=800, show_pointer=True
    )

    assert hidden["virtual_pointer"]["visible"] is False
    assert _png_pixel(path, 404, 312) == _WHITE


class _ServerWindow:
    """One window of pid 42 as the window server lists it now."""

    def __init__(self, window_id: int, bounds: tuple[float, float, float, float]) -> None:
        self.window_id = window_id
        self.bounds = bounds

    def entry(self) -> dict[str, object]:
        x, y, width, height = self.bounds
        return {
            "kCGWindowNumber": self.window_id,
            "kCGWindowOwnerPID": 42,
            "kCGWindowBounds": {"X": x, "Y": y, "Width": width, "Height": height},
            "kCGWindowIsOnscreen": True,
            "kCGWindowLayer": 0,
        }


class _ListedWindow:
    """An ``SCWindow``: a window as it stood when ScreenCaptureKit listed it."""

    def __init__(self, window: _ServerWindow) -> None:
        self._window_id = window.window_id
        self._bounds = window.bounds

    def windowID(self) -> int:
        return self._window_id

    def frame(self) -> object:
        return Quartz.CGRectMake(*self._bounds)

    def isOnScreen(self) -> bool:
        return True

    def owningApplication(self) -> _ListedWindow:
        return self

    def processID(self) -> int:
        return 42


class _ListedContent(NamedTuple):
    listed: list[_ListedWindow]

    def windows(self) -> list[_ListedWindow]:
        return self.listed

    def displays(self) -> list[object]:
        return []


class _PictureFilter:
    def pointPixelScale(self) -> float:
        return 2.0


class _ScreenCaptureKit:
    """ScreenCaptureKit on a 2x display over ``windows``: each listing
    counted and frozen as the windows stood, each picture white."""

    def __init__(self, windows: list[_ServerWindow]) -> None:
        self._windows = windows
        self.listings = 0
        self.SCShareableContent = self
        self.SCContentFilter = self
        self.SCScreenshotManager = self

    def __getattr__(self, name: str) -> object:
        return getattr(ScreenCaptureKit, name)

    def getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
        self, exclude_desktop: bool, on_screen_only: bool, handler
    ) -> None:
        self.listings += 1
        handler(_ListedContent([_ListedWindow(each) for each in self._windows]), None)

    def alloc(self) -> _ScreenCaptureKit:
        return self

    def initWithDesktopIndependentWindow_(self, window: _ListedWindow) -> _PictureFilter:
        return _PictureFilter()

    def captureImageWithFilter_configuration_completionHandler_(
        self, content_filter: _PictureFilter, config, handler
    ) -> None:
        handler(_white_image(int(config.width()), int(config.height())), None)


def _fake_screen(mac: MacOS, monkeypatch, windows: list[_ServerWindow]) -> _ScreenCaptureKit:
    """Stand in for the OS as `_fake_app` does, with ``windows``, window 7
    first, on screen as the list says now."""
    _fake_app(mac, monkeypatch)
    screen_capture_kit = _ScreenCaptureKit(windows)
    monkeypatch.setattr(capture_module, "SCK", screen_capture_kit)
    monkeypatch.setattr(
        Quartz,
        "CGWindowListCreateDescriptionFromArray",
        lambda ids: [each.entry() for each in windows if each.window_id in ids],
    )
    monkeypatch.setattr(
        Quartz,
        "CGWindowListCopyWindowInfo",
        lambda options, relative: [each.entry() for each in windows],
    )
    return screen_capture_kit


def test_see_lists_windows_again_only_once_the_window_server_shows_a_move(
    tmp_path: Path, monkeypatch
) -> None:
    mac = MacOS()
    window = _ServerWindow(7, (100.0, 200.0, 400.0, 300.0))
    screen_capture_kit = _fake_screen(mac, monkeypatch, [window])

    first = mac.see("Test", path=tmp_path / "first.png")
    again = mac.see("Test", path=tmp_path / "again.png")
    window.bounds = (300.0, 250.0, 500.0, 300.0)
    moved = mac.see("Test", path=tmp_path / "moved.png")

    assert first["bounds"] == again["bounds"] == {
        "x": 100.0, "y": 200.0, "width": 400.0, "height": 300.0
    }
    assert moved["bounds"] == {"x": 300.0, "y": 250.0, "width": 500.0, "height": 300.0}
    assert (moved["width"], moved["height"]) == (1000, 600)
    assert screen_capture_kit.listings == 2


def test_see_lists_windows_again_once_the_app_shows_a_tip_over_its_window(
    tmp_path: Path, monkeypatch
) -> None:
    mac = MacOS()
    windows = [_ServerWindow(7, (100.0, 200.0, 400.0, 300.0))]
    screen_capture_kit = _fake_screen(mac, monkeypatch, windows)

    mac.see("Test", path=tmp_path / "plain.png")
    windows.append(_ServerWindow(8, (150.0, 180.0, 120.0, 40.0)))
    mac.see("Test", path=tmp_path / "tipped.png")

    assert screen_capture_kit.listings == 2


def test_unknown_element_index_carries_element_unknown_code() -> None:
    mac = MacOS()
    with pytest.raises(MacOSError, match="Unknown element index") as exc_info:
        mac._element(999)
    assert exc_info.value.code == ErrorCode.ELEMENT_UNKNOWN
    assert exc_info.value.details["element_index"] == 999


def test_resolve_app_ambiguous_carries_code_query_and_matches(monkeypatch) -> None:
    mac = MacOS()
    first = _FakeRunningApp(11, name="Helper One")
    second = _FakeRunningApp(22, name="Helper Two")

    class _FakeWorkspace:
        @staticmethod
        def sharedWorkspace() -> type[_FakeWorkspace]:
            return _FakeWorkspace

        @staticmethod
        def runningApplications() -> list[_FakeRunningApp]:
            return [first, second]

    class _FakeRunningApplication:
        runningApplicationWithProcessIdentifier_ = staticmethod(lambda pid: None)

    monkeypatch.setattr(macos_module, "NSWorkspace", _FakeWorkspace)
    monkeypatch.setattr(macos_module, "NSRunningApplication", _FakeRunningApplication)
    monkeypatch.setattr(mac, "_frontmost_app", lambda: None)
    monkeypatch.setattr(mac, "windows", lambda app: [])

    with pytest.raises(MacOSError, match="ambiguous") as exc_info:
        mac._resolve_app("Helper")

    assert exc_info.value.code == ErrorCode.APP_AMBIGUOUS
    assert exc_info.value.details["query"] == "Helper"
    assert {match["pid"] for match in exc_info.value.details["matches"]} == {11, 22}


def test_resolve_app_ambiguous_ranks_frontmost_then_windows_then_newest(
    monkeypatch,
) -> None:
    """Two TextEdits after a relaunch: the caller needs the likely one first,
    with the evidence, and no pid chosen on its behalf."""
    mac = MacOS()
    stale = _FakeRunningApp(44, name="Helper", launched_seconds_ago=900.0)
    frontmost = _FakeRunningApp(33, name="Helper", launched_seconds_ago=600.0)
    windowed = _FakeRunningApp(22, name="Helper", launched_seconds_ago=300.0)
    newest = _FakeRunningApp(11, name="Helper", launched_seconds_ago=2.0)
    on_screen = {"window_id": 1, "on_screen": True}
    hidden = {"window_id": 2, "on_screen": False}
    windows_by_pid = {44: [hidden], 33: [], 22: [on_screen, on_screen], 11: []}

    class _FakeWorkspace:
        @staticmethod
        def sharedWorkspace() -> type[_FakeWorkspace]:
            return _FakeWorkspace

        @staticmethod
        def runningApplications() -> list[_FakeRunningApp]:
            return [stale, frontmost, windowed, newest]

    monkeypatch.setattr(macos_module, "NSWorkspace", _FakeWorkspace)
    monkeypatch.setattr(mac, "_frontmost_app", lambda: {"name": "Helper", "pid": 33})
    monkeypatch.setattr(mac, "windows", lambda app: windows_by_pid[app])

    with pytest.raises(MacOSError, match=r"pass a pid: Helper \(33: frontmost") as exc_info:
        mac._resolve_app("Helper")

    matches = exc_info.value.details["matches"]
    assert [match["pid"] for match in matches] == [33, 22, 11, 44]
    assert matches[1] == {
        "name": "Helper",
        "bundle_id": None,
        "pid": 22,
        "path": None,
        "frontmost": False,
        "on_screen_windows": 2,
        "launched_seconds_ago": 300.0,
    }


def test_wait_for_window_returns_the_first_non_empty_poll(monkeypatch) -> None:
    mac = MacOS()
    monkeypatch.setattr(
        mac, "_resolve_app", lambda app: (object(), {"name": "TextEdit", "pid": 42})
    )
    polls = iter([[], [], [{"window_id": 7, "on_screen": True}]])
    monkeypatch.setattr(mac, "windows", lambda app: next(polls))
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    assert mac.wait_for_window("TextEdit", timeout=1.0) == [{"window_id": 7, "on_screen": True}]


def test_wait_for_window_times_out_at_the_deadline_with_the_app_in_details(
    monkeypatch,
) -> None:
    mac = MacOS()
    info = {"name": "TextEdit", "pid": 42}
    monkeypatch.setattr(mac, "_resolve_app", lambda app: (object(), info))
    polls: list[int] = []
    monkeypatch.setattr(mac, "windows", lambda app: polls.append(app) or [])
    clock = iter(float(tick) * 0.5 for tick in range(100))
    monkeypatch.setattr(macos_module.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    with pytest.raises(MacOSError, match="TextEdit is running but showed no window within 1s") as exc_info:
        mac.wait_for_window("TextEdit", timeout=1.0)

    assert exc_info.value.code == ErrorCode.TIMEOUT
    assert exc_info.value.details == {"app": info, "timeout": 1.0}
    # The clock reads 0.0 at the start and 1.0 after the second poll, which
    # is the deadline; a third poll would mean the wait overshot it.
    assert polls == [42, 42]


def _clocked(monkeypatch, mac: MacOS) -> None:
    """Advance the waits' clock half a second per look, never sleeping."""
    clock = iter(float(tick) * 0.5 for tick in range(100))
    monkeypatch.setattr(mac, "_now", lambda: next(clock))
    monkeypatch.setattr(mac, "_pause", lambda seconds: None)


def test_wait_for_window_gives_an_app_not_yet_running_its_timeout_to_start(monkeypatch) -> None:
    """Right after ``open -a`` the app may not be running yet: the wait
    keeps looking for it instead of failing at once."""
    mac = MacOS()
    starts = iter([False, False, True])

    def resolve(app):
        if not next(starts):
            raise macos_module.ApplicationNotFoundError("No running application matches 'Sona'")
        return object(), {"name": "Sona", "pid": 42}

    monkeypatch.setattr(mac, "_resolve_app", resolve)
    monkeypatch.setattr(mac, "windows", lambda app: [{"window_id": 7, "title": "Sona"}])
    _clocked(monkeypatch, mac)

    assert mac.wait_for_window("Sona", timeout=5.0) == [{"window_id": 7, "title": "Sona"}]


def test_wait_for_window_says_the_app_never_started(monkeypatch) -> None:
    mac = MacOS()

    def resolve(app):
        raise macos_module.ApplicationNotFoundError(
            "No running application matches 'Sona'", details={"query": "Sona"}
        )

    monkeypatch.setattr(mac, "_resolve_app", resolve)
    _clocked(monkeypatch, mac)

    with pytest.raises(macos_module.ApplicationNotFoundError, match="did not start within 1s") as caught:
        mac.wait_for_window("Sona", timeout=1.0)
    assert caught.value.details == {"query": "Sona", "timeout": 1.0}


def test_wait_for_window_with_a_title_waits_past_the_apps_other_windows(monkeypatch) -> None:
    """A Settings window opening beside the main one is the event a caller
    waits for; the main window alone does not end that wait."""
    mac = MacOS()
    main, settings = {"window_id": 7, "title": "Sona"}, {"window_id": 8, "title": "Settings"}
    looks = iter([[main], [main, settings]])
    monkeypatch.setattr(mac, "_resolve_app", lambda app: (object(), {"name": "Sona", "pid": 42}))
    monkeypatch.setattr(mac, "windows", lambda app: next(looks))
    _clocked(monkeypatch, mac)

    assert mac.wait_for_window("Sona", title="settings", timeout=5.0) == [settings]


def test_wait_for_window_is_not_ended_by_an_untitled_window_off_screen(monkeypatch) -> None:
    """Xcode keeps an untitled 500x500 helper window off screen from its
    first moment; the wait still waits for the window the app shows."""
    mac = MacOS()
    helper = {"window_id": 2, "title": "", "on_screen": False}
    project = {"window_id": 1, "title": "Project", "on_screen": True}
    looks = iter([[helper], [project, helper]])
    monkeypatch.setattr(mac, "_resolve_app", lambda app: (object(), {"name": "Xcode", "pid": 42}))
    monkeypatch.setattr(mac, "windows", lambda app: next(looks))
    _clocked(monkeypatch, mac)

    assert mac.wait_for_window("Xcode", timeout=5.0) == [project, helper]


class _WindowlessApp(MacOS):
    """Secretive running with no window, launched ``launched_seconds_ago``."""

    def __init__(self, launched_seconds_ago: float) -> None:
        super().__init__()
        self.running = _FakeRunningApp(
            9, name="Secretive", launched_seconds_ago=launched_seconds_ago
        )

    def _ensure_screen_recording(self) -> None:
        pass

    def _resolve_app(self, app):
        return self.running, {
            "name": "Secretive",
            "bundle_id": "com.maxgoedjen.Secretive.Host",
            "pid": 9,
        }

    def windows(self, app=None, *, all_layers=False) -> list[dict[str, object]]:
        return []


@pytest.mark.parametrize("launched_seconds_ago", [1.0, 600.0], ids=["just-launched", "long-running"])
def test_see_names_the_call_that_opens_a_window_for_a_running_app_with_none(
    monkeypatch, launched_seconds_ago
) -> None:
    """Secretive runs with no window until asked: an agent that reads the
    error learns the app is running and the one call that opens a window
    without bringing the app forward."""
    mac = _WindowlessApp(launched_seconds_ago)
    clock = iter(float(tick) for tick in range(100))
    monkeypatch.setattr(macos_module.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(macos_module.time, "sleep", lambda seconds: None)

    with pytest.raises(MacOSError) as caught:
        mac.see("Secretive")

    assert "Secretive is running but" in str(caught.value)
    assert (
        """mac.script('tell application id "com.maxgoedjen.Secretive.Host" to reopen')"""
        in str(caught.value)
    )


def test_a_script_that_never_returns_is_stopped_naming_the_app_it_addressed(monkeypatch) -> None:
    """A script waiting on a dialog or a permission prompt hung the whole
    step until the agent's own timeout killed it; a timeout given stops
    it and says where to look."""

    def hang(command, **options):
        raise subprocess.TimeoutExpired(command, options["timeout"])

    monkeypatch.setattr(macos_module.subprocess, "run", hang)

    with pytest.raises(MacOSError) as caught:
        MacOS().script('tell application "Sona" to activate', timeout=15)

    assert caught.value.code == ErrorCode.TIMEOUT
    assert "within 15s" in str(caught.value)
    assert "Sona may be showing a dialog" in str(caught.value)


@pytest.mark.parametrize(("own", "flagged"), [(True, True), (False, None)], ids=["harness", "an-app"])
def test_frontmost_flags_the_harness_own_process(monkeypatch, own, flagged) -> None:
    """Agents read the harness's own Python in front as an app that had
    stolen focus."""
    pid = os.getpid() if own else os.getpid() + 1
    monkeypatch.setattr(MacOS, "_frontmost_app", classmethod(lambda cls: {"name": "Python", "pid": pid}))

    assert MacOS().frontmost().get("harness_owned") is flagged


def test_ax_wait_ambiguous_and_timeout_carry_machine_readable_codes(monkeypatch) -> None:
    mac = MacOS()
    monkeypatch.setattr(
        mac,
        "ax_search_all",
        lambda **kwargs: _found(
            {"element_index": 1, "role": "AXButton"},
            {"element_index": 2, "role": "AXButton"},
        ),
    )
    with pytest.raises(MacOSError, match="found 2 matches") as ambiguous:
        mac.ax.wait(all_apps=True, text="Not Now")
    assert ambiguous.value.code == ErrorCode.BAD_REQUEST
    assert ambiguous.value.details["count"] == 2

    monkeypatch.setattr(mac, "ax_search", lambda **kwargs: _found())
    with pytest.raises(MacOSError, match="timed out") as timed_out:
        mac.ax.wait(app="Chrome", text="Missing", timeout=0)
    assert timed_out.value.code == ErrorCode.TIMEOUT
    assert timed_out.value.details["timeout"] == 0


_NONFINITE_TIMING_VALUES = (
    pytest.param(math.nan, id="nan"),
    pytest.param(math.inf, id="inf"),
    pytest.param(-math.inf, id="-inf"),
)


@pytest.mark.parametrize("value", _NONFINITE_TIMING_VALUES)
def test_jsonable_rejects_a_bare_nonfinite_float(value) -> None:
    with pytest.raises(MacOSError, match="non-finite") as exc_info:
        MacOS._jsonable(value)
    assert exc_info.value.code == ErrorCode.AX_ERROR
    assert exc_info.value.details["value"] == str(float(value))


def test_jsonable_preserves_finite_floats_and_scalars() -> None:
    assert MacOS._jsonable(3.5) == 3.5
    assert MacOS._jsonable(0.0) == 0.0
    assert MacOS._jsonable(-2) == -2
    assert MacOS._jsonable("ok") == "ok"
    assert MacOS._jsonable(True) is True
    assert MacOS._jsonable(None) is None


def test_jsonable_rejects_a_nonfinite_ax_point() -> None:
    point = macos_module.AS.AXValueCreate(
        macos_module.AS.kAXValueCGPointType,
        macos_module.AS.CGPoint(math.nan, 1.0),
    )

    with pytest.raises(MacOSError, match="non-finite") as exc_info:
        MacOS._jsonable(point)

    assert exc_info.value.code == ErrorCode.AX_ERROR
    assert exc_info.value.details["field"] == "x"


def test_jsonable_rejects_a_nonfinite_ax_rect_while_keeping_finite_fields() -> None:
    rect = macos_module.AS.AXValueCreate(
        macos_module.AS.kAXValueCGRectType,
        macos_module.AS.CGRect(
            macos_module.AS.CGPoint(0.0, 0.0),
            macos_module.AS.CGSize(math.inf, 5.0),
        ),
    )

    with pytest.raises(MacOSError, match="non-finite") as exc_info:
        MacOS._jsonable(rect)

    assert exc_info.value.code == ErrorCode.AX_ERROR
    assert exc_info.value.details["field"] == "width"


def test_jsonable_converts_a_finite_ax_rect_unchanged() -> None:
    rect = macos_module.AS.AXValueCreate(
        macos_module.AS.kAXValueCGRectType,
        macos_module.AS.CGRect(
            macos_module.AS.CGPoint(1.0, 2.0),
            macos_module.AS.CGSize(3.0, 4.0),
        ),
    )

    assert MacOS._jsonable(rect) == {"x": 1.0, "y": 2.0, "width": 3.0, "height": 4.0}


def test_jsonable_converts_an_ax_range_to_location_and_length() -> None:
    selected = macos_module.AS.AXValueCreate(
        macos_module.AS.kAXValueCFRangeType,
        macos_module.AS.CFRange(4, 3),
    )

    assert MacOS._jsonable(selected) == {"location": 4, "length": 3}


def _fail_if_called(*_args: object, **_kwargs: object) -> None:
    pytest.fail("must not act before timing validation")


@pytest.mark.parametrize("value", _NONFINITE_TIMING_VALUES)
@pytest.mark.parametrize("field", ["timeout", "interval"])
def test_ax_wait_rejects_nonfinite_timeout_and_interval(monkeypatch, field, value) -> None:
    mac = MacOS()
    monkeypatch.setattr(mac, "ax_search", _fail_if_called)
    monkeypatch.setattr(mac, "ax_search_all", _fail_if_called)
    monkeypatch.setattr(macos_module.time, "sleep", _fail_if_called)
    kwargs = {"app": "Chrome", "text": "Not Now", "timeout": 1.0, "interval": 0.1}
    kwargs[field] = value

    with pytest.raises(MacOSError, match="finite") as exc_info:
        mac.ax.wait(**kwargs)

    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["parameter"] == field
    assert str(exc_info.value.details["value"]) == str(value)


@pytest.mark.parametrize("value", _NONFINITE_TIMING_VALUES)
@pytest.mark.parametrize("field", ["timeout", "interval"])
def test_ax_wait_gone_rejects_nonfinite_timeout_and_interval(
    monkeypatch, field, value
) -> None:
    mac = MacOS()
    monkeypatch.setattr(mac, "ax_search", _fail_if_called)
    monkeypatch.setattr(mac, "ax_search_all", _fail_if_called)
    monkeypatch.setattr(macos_module.time, "sleep", _fail_if_called)
    kwargs = {"app": "Chrome", "text": "Not Now", "timeout": 1.0, "interval": 0.1}
    kwargs[field] = value

    with pytest.raises(MacOSError, match="finite") as exc_info:
        mac.ax.wait_gone(**kwargs)

    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["parameter"] == field
    assert str(exc_info.value.details["value"]) == str(value)


@pytest.mark.parametrize("value", _NONFINITE_TIMING_VALUES)
@pytest.mark.parametrize("field", ["timeout", "interval"])
def test_ax_press_rejects_nonfinite_timeout_and_interval(monkeypatch, field, value) -> None:
    mac = MacOS()
    monkeypatch.setattr(mac, "ax_wait", _fail_if_called)
    monkeypatch.setattr(mac, "_pid", _fail_if_called)
    monkeypatch.setattr(mac, "perform_action", _fail_if_called)
    monkeypatch.setattr(macos_module.time, "sleep", _fail_if_called)
    kwargs = {"app": "Chrome", "text": "Not Now", "timeout": 1.0, "interval": 0.1}
    kwargs[field] = value

    with pytest.raises(MacOSError, match="finite") as exc_info:
        mac.ax.press(**kwargs)

    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["parameter"] == field
    assert str(exc_info.value.details["value"]) == str(value)


def test_click_rejects_a_screenshot_from_a_different_app(monkeypatch) -> None:
    """A window/screenshot-relative coordinate computed from one app's
    screenshot must never be silently posted to a different app's pid --
    it fails closed instead of mapping through the wrong window."""
    mac = MacOS()
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 99)
    monkeypatch.setattr(
        mac,
        "_post",
        lambda event, pid: pytest.fail("must not dispatch to the wrong app"),
    )
    mac._last_screenshot = {
        "pid": 42,
        "bounds": {"x": 0.0, "y": 0.0, "width": 800.0, "height": 600.0},
        "scale_x": 1.0,
        "scale_y": 1.0,
    }

    with pytest.raises(MacOSError, match="not the pid") as exc_info:
        mac.click(10, 20, app="OtherApp")

    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["parameter"] == "coordinate_space"
    assert exc_info.value.details["screenshot_pid"] == 42
    assert exc_info.value.details["target_pid"] == 99


def test_click_accepts_a_screenshot_from_the_same_app(monkeypatch) -> None:
    mac = _Described()
    posted = []
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(mac, "_post", lambda event, pid: posted.append(pid))
    mac.hide_pointer()
    mac._last_screenshot = {
        "pid": 42,
        "window_id": 7,
        "bounds": {"x": 100.0, "y": 200.0, "width": 400.0, "height": 300.0},
        "width": 400,
        "height": 300,
        "scale_x": 1.0,
        "scale_y": 1.0,
    }
    monkeypatch.setattr(mac, "_require_window_unchanged", lambda shot: None)
    mac.described = _on_screen_windows(monkeypatch, (42, 7, 100, 200, 400, 300))

    mac.click(10, 20, app="SameApp")

    assert posted == [42, 42]


@pytest.mark.parametrize(
    ("described", "reason"),
    [
        ([], "closed"),
        (
            [
                {
                    "kCGWindowBounds": {
                        "X": 100,
                        "Y": 240,
                        "Width": 400,
                        "Height": 300,
                    },
                    "kCGWindowIsOnscreen": True,
                }
            ],
            "moved",
        ),
        (
            [
                {
                    "kCGWindowBounds": {
                        "X": 100,
                        "Y": 200,
                        "Width": 400,
                        "Height": 300,
                    },
                    "kCGWindowIsOnscreen": False,
                }
            ],
            "off_screen",
        ),
    ],
)
def test_click_refuses_screenshot_coordinates_once_the_window_changed(
    monkeypatch, described, reason
) -> None:
    mac = MacOS()
    posted = []
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(mac, "_ensure_post_events", lambda: None)
    monkeypatch.setattr(mac, "_pid", lambda app: 42)
    monkeypatch.setattr(mac, "_post", lambda event, pid: posted.append(pid))
    monkeypatch.setattr(
        macos_module.AS,
        "CGWindowListCreateDescriptionFromArray",
        lambda window_ids: described if list(window_ids) == [7] else [],
    )
    mac._last_screenshot = {
        "pid": 42,
        "window_id": 7,
        "bounds": {"x": 100.0, "y": 200.0, "width": 400.0, "height": 300.0},
        "width": 400,
        "height": 300,
        "scale_x": 1.0,
        "scale_y": 1.0,
    }

    with pytest.raises(
        MacOSError, match="take a fresh screenshot|cannot land"
    ) as exc_info:
        mac.click(10, 20, app="SameApp")

    assert exc_info.value.code == "window.changed"
    assert exc_info.value.details["reason"] == reason
    assert posted == []


def test_get_app_state_never_invalidates_a_still_valid_screenshot(monkeypatch) -> None:
    mac = MacOS()
    monkeypatch.setattr(mac, "_ensure_accessibility", lambda: None)
    monkeypatch.setattr(
        mac, "_resolve_app", lambda app: (object(), {"name": "Chrome", "pid": 42})
    )
    monkeypatch.setattr(mac, "_application_element", lambda pid, *, enhance=True: object())
    monkeypatch.setattr(
        mac,
        "_snapshot_tree",
        lambda *args, **kwargs: macos_module._TreeSnapshot(
            [], node_cut=False, depth_cut=False, read_cut=False
        ),
    )
    monkeypatch.setattr(mac, "windows", lambda app: [])
    existing_screenshot = {"pid": 42, "path": "/tmp/x.png"}
    mac._last_screenshot = existing_screenshot

    state = mac.get_app_state("Chrome", screenshot=False)

    assert state["screenshot"] is None  # this call did not request a new one
    assert mac._last_screenshot is existing_screenshot  # but the prior one survives


# --- fork safety: never deadlock on an inherited _native_lock -------------
#
# `os.fork()` runs inside a small helper script launched via `subprocess.run`,
# never inside the pytest worker process itself -- the worker has other
# threads besides the one deliberate lock-holder this scenario needs (pytest's
# own capture machinery, etc.), so forking it directly triggers CPython's
# "process is multi-threaded, fork() may lead to deadlocks" `DeprecationWarning`
# on every run, unrelated to anything actually under test here. A fresh,
# single-purpose child interpreter has exactly the threads this scenario
# deliberately starts, and its own `os.fork()` call still exercises the exact
# same production code against a real fork boundary; only that warning
# (emitted to the *helper's* own stderr, which this test never inspects) is
# what moving the fork there avoids.

_MACOS_NATIVE_LOCK_FORK_SCRIPT = r'''
import os
import sys
import threading
import time

from macos_harness.macos import MacOS, MacOSError

mac = MacOS()

# A background thread holds `_native_lock` across the fork, exactly like a
# real concurrent `close()`/`_acquire_native()` caller could -- the one
# scenario that would deadlock a forked child if either acquired the lock
# before checking pid identity first.
lock_held = threading.Event()
release_lock = threading.Event()


def _hold_lock():
    with mac._native_lock:
        lock_held.set()
        release_lock.wait(timeout=5.0)


holder = threading.Thread(target=_hold_lock)
holder.start()
if not lock_held.wait(timeout=5.0):
    print("SETUP_FAILED", flush=True)
    sys.exit(2)

child_pid = os.fork()
if child_pid == 0:
    # Both `close()` and `_acquire_native()` on a forked child's copy of
    # this instance must raise the one specific, expected `MacOSError`
    # (fork boundary crossed) rather than ever acquiring the lock; any
    # other exception is left to crash this child loudly instead of
    # being hidden, which os.waitpid() below still observes as a
    # (non-hanging) exit.
    for label, action in (("close", mac.close), ("acquire", mac._acquire_native)):
        start = time.monotonic()
        try:
            action()
        except MacOSError as exc:
            print(
                "CHILD %s code=%s elapsed=%.3f" % (label, exc.code, time.monotonic() - start),
                flush=True,
            )
        else:
            print(
                "CHILD %s code=none elapsed=%.3f" % (label, time.monotonic() - start),
                flush=True,
            )
    os._exit(0)

deadline = time.monotonic() + 5.0
exited = False
status = 0
while time.monotonic() < deadline:
    done_pid, status = os.waitpid(child_pid, os.WNOHANG)
    if done_pid == child_pid:
        exited = True
        break
    time.sleep(0.01)

release_lock.set()
holder.join(timeout=5.0)

if not exited:
    os.kill(child_pid, 9)
    os.waitpid(child_pid, 0)
    print("CHILD_TIMED_OUT", flush=True)
    sys.exit(3)

print(
    "PARENT_DONE child_exit_ok=%s"
    % (os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0),
    flush=True,
)
'''


def test_macos_native_lock_after_fork_fails_fast_instead_of_deadlocking() -> None:
    """A forked child inherits a byte-for-byte copy of a live ``MacOS``
    instance, including ``_native_lock``, which some other thread might
    hold at the exact instant of ``fork()``. Both ``close()`` and
    ``_acquire_native()`` acquire that lock, and both must recognize the
    fork boundary and raise *before* ever attempting to -- never hang
    waiting on a lock only a now-nonexistent parent thread could release.
    See ``_MACOS_NATIVE_LOCK_FORK_SCRIPT`` above for why the fork itself
    happens in a helper subprocess rather than inline here.
    """
    if not hasattr(os, "fork"):
        pytest.skip("os.fork() is not available on this platform")

    result = subprocess.run(
        [sys.executable, "-c", _MACOS_NATIVE_LOCK_FORK_SCRIPT],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )

    assert result.returncode == 0, (
        f"helper subprocess failed (exit {result.returncode}); "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert "CHILD close code=unsupported_op" in result.stdout, result.stdout
    assert "CHILD acquire code=unsupported_op" in result.stdout, result.stdout
    assert "PARENT_DONE child_exit_ok=True" in result.stdout, result.stdout


def test_waking_an_app_marks_it_for_the_companion_before_continuing_it(tmp_path) -> None:
    # The mark is a FIFO, so touching it blocks until it is read: the app must
    # still be stopped then, since the companion re-reads the mark after its
    # SIGSTOP and only a mark made before SIGCONT undoes that pause.
    app = subprocess.Popen(["/bin/sleep", "30"])
    try:
        os.mkfifo(tmp_path / str(app.pid))
        os.kill(app.pid, signal.SIGSTOP)
        assert os.WIFSTOPPED(os.waitpid(app.pid, os.WUNTRACED)[1])
        waking = threading.Thread(target=macos_module._resume, args=(app.pid, tmp_path))
        waking.start()
        time.sleep(0.3)

        while_marking = os.waitpid(app.pid, os.WCONTINUED | os.WNOHANG)
        os.close(os.open(tmp_path / str(app.pid), os.O_RDONLY | os.O_NONBLOCK))
        waking.join(5)

        assert while_marking == (0, 0)
        assert os.WIFCONTINUED(os.waitpid(app.pid, os.WCONTINUED)[1])
    finally:
        app.kill()
        app.wait()


def _deep_and_wide(depth: int, rows: int) -> tuple[object, dict, dict]:
    """A window ``depth`` groups deep over ``rows`` static texts, each
    reading "Track N", for `_bounded_tree`."""
    root = object()
    groups = [object() for _ in range(depth)]
    tracks = [object() for _ in range(rows)]
    parents = [root, *groups]
    children: dict[object, list[object]] = {parent: [child] for parent, child in zip(parents, groups)}
    children[parents[-1]] = tracks
    data = {
        root: {"AXRole": "AXWindow"},
        **{group: {"AXRole": "AXGroup"} for group in groups},
        **{track: {"AXRole": "AXStaticText", "AXValue": f"Track {index}"} for index, track in enumerate(tracks)},
    }
    return root, children, data


@pytest.mark.parametrize(
    ("depth", "rows", "bounds"),
    [
        pytest.param(0, 25, {}, id="matches-past-20"),
        pytest.param(0, 5_100, {"limit": 10_000}, id="nodes-past-5000"),
        pytest.param(60, 1, {}, id="deeper-than-50"),
    ],
)
def test_ax_query_reads_every_match_and_node_unless_bounded(monkeypatch, depth, rows, bounds) -> None:
    """A query stopped at 20 matches and 5,000 nodes, and its walk at
    depth 50, though nobody asked; unset, nothing cuts it."""
    mac = MacOS()
    root, children, data = _deep_and_wide(depth, rows)
    _bounded_tree(monkeypatch, mac, root, children, data)

    found = mac.ax.query("Track", app="Spotify", include_actions=False, **bounds)

    assert len(found) == rows
    assert found.complete is True


def test_an_exact_selector_judges_every_candidate_the_app_finds(monkeypatch) -> None:
    """With an exact selector the app was asked for at most 5,000
    candidates, so a window holding more read as incomplete."""
    mac = MacOS()
    root, window = object(), object()
    rows = [object() for _ in range(5_100)]
    children = {root: [window], window: rows}
    data = {
        root: {"AXRole": "AXApplication"},
        window: {"AXRole": "AXWindow"},
        **{row: {"AXRole": "AXButton", "AXTitle": "Row"} for row in rows},
    }
    _bounded_tree(monkeypatch, mac, root, children, data)
    _app_search(monkeypatch, children, data)

    found = mac.ax.query(title="Row", app="Demo", limit=10_000, include_actions=False)

    assert len(found) == 5_100
    assert found.complete is True


def test_a_sweep_returns_every_match_across_apps_by_default() -> None:
    """A cross-app search stopped at 20 matches in all."""

    def search(*, app_pid, limit, **kwargs):
        buttons = [{"element_index": app_pid * 100 + index, "role": "AXButton", "title": "Allow"} for index in range(10)]
        return _found(*(buttons if limit < 0 else buttons[:limit]))

    mac = _ScriptedAX(apps={"Finder": 1, "Mail": 2, "Notes": 3}, search=search)

    found = mac.ax.query_all("Allow")

    assert len(found) == 30
    assert found.complete is True


def _past_node_5000(*, present: bool):
    """A per-app search over an app whose "Track 5099" sits past node
    5,000: a search bounded below 5,100 nodes never reaches it."""

    def search(*, max_nodes, **kwargs):
        reached = max_nodes is None or max_nodes < 0 or max_nodes >= 5_100
        track = {**_dialog_button(5_099, "title", "Track 5099"), "app": {"name": "Spotify", "pid": 7}}
        return _found(*([track] if reached and present else []), complete=reached)

    return search


def test_a_wait_finds_a_control_past_5000_nodes_by_default() -> None:
    """A wait searched 5,000 nodes, so a control further down an app's
    tree was never found."""
    mac = _ScriptedAX(apps={"Spotify": 7}, search=_past_node_5000(present=True))

    found = mac.ax.wait("Track 5099", app="Spotify", timeout=0.2)

    assert found["element_index"] == 5_099


def test_a_press_finds_a_control_past_5000_nodes_by_default() -> None:
    """A press searched 5,000 nodes, so a control further down an app's
    tree was never pressed."""
    mac = _ScriptedAX(apps={"Spotify": 7}, search=_past_node_5000(present=True))

    mac.ax.press("Track 5099", app="Spotify", timeout=0.2)

    assert mac.pressed == [(5_099, "AXPress")]


def test_wait_gone_sees_a_control_gone_from_past_5000_nodes_by_default() -> None:
    """wait_gone searched 5,000 nodes, so in a larger tree it could never
    tell a control was gone."""
    mac = _ScriptedAX(apps={"Spotify": 7}, search=_past_node_5000(present=False))

    assert mac.ax.wait_gone("Track 5099", app="Spotify", timeout=0.2) is None


def test_a_text_press_reads_every_match_to_settle_a_tie() -> None:
    """A text search read 20 matches, so with more on screen the one exact
    "Allow" stayed ambiguous: an unread match could have been another."""
    buttons = [
        _dialog_button(0, "title", "Allow"),
        *(_dialog_button(index, "title", f"Don't Allow {index}") for index in range(1, 25)),
    ]
    mac = _ScriptedAX(sweep=lambda *, limit, **kwargs: _found(*buttons[:limit]))

    match = mac.ax.press("Allow", role="button", all_apps=True)

    assert match["title"] == "Allow"
    assert mac.pressed == [(0, "AXPress")]


def test_an_unknown_role_names_every_close_role() -> None:
    """An unknown role suggested at most three roles."""
    mac = MacOS()

    with pytest.raises(MacOSError) as caught:
        mac.ax.query_all("Save", role="butto")

    suggested = str(caught.value).split("did you mean ", 1)[1].split("?", 1)[0]
    assert suggested.split(", ") == ["AXButton", "AXMenuButton", "AXRadioButton", "AXPopUpButton"]


@pytest.mark.parametrize(("source", "noted"), [
    pytest.param('tell application "Calculator" to activate', [42], id="it brings Calculator forward"),
    pytest.param('tell application "Calculator" to get name', [], id="it only asks Calculator"),
    pytest.param("return 1", [], id="it addresses no app"),
])
def test_a_script_notes_only_the_app_it_brings_forward(monkeypatch, source: str, noted: list[int]) -> None:
    """Every script noted every app as one an agent brought forward, and
    meanwhile the person's typing went into another agent's open menu."""
    mac = MacOS()
    calls: list[int] = []
    monkeypatch.setattr(macos_module._focus, "allow_front", calls.append)
    monkeypatch.setattr(mac, "_application_url", lambda app: app)
    monkeypatch.setattr(
        mac, "_running_copy", lambda url: _RunningApp("com.apple.calculator", "Calculator") if url == "Calculator" else None,
    )
    monkeypatch.setattr(
        macos_module.subprocess, "run",
        lambda command, **options: subprocess.CompletedProcess(command, 0, stdout="", stderr=""),
    )

    mac.script(source)

    assert calls == noted


def test_a_script_runs_until_it_ends_without_a_timeout(monkeypatch) -> None:
    """`script` stopped every script at 15 s unless the caller passed a
    longer timeout; this one outlasts any timeout it is given."""

    def run(command, **options):
        if options["timeout"] is not None:
            raise subprocess.TimeoutExpired(command, options["timeout"])
        return subprocess.CompletedProcess(command, 0, stdout="done\n", stderr="")

    monkeypatch.setattr(macos_module.subprocess, "run", run)

    assert MacOS().script('tell application "Sona" to activate') == "done"


def test_app_state_text_shows_whole_labels_and_actions() -> None:
    """Labels past 160 characters and actions past 80 were cut in the
    state's text."""
    title = "Save " + "x" * 300
    action = "Name:" + "y" * 100

    text = MacOS._render_tree(
        [{"element_index": 0, "depth": 0, "role": "AXButton", "title": title, "actions": [action]}]
    )

    assert text == f'0 AXButton title="{title}" actions={action}'


def test_resolve_app_ambiguous_names_every_match(monkeypatch) -> None:
    """An ambiguous name listed eight of its matches."""
    mac = MacOS()
    helpers = [_FakeRunningApp(pid, name="Helper") for pid in range(11, 21)]

    class _FakeWorkspace:
        @staticmethod
        def sharedWorkspace() -> type[_FakeWorkspace]:
            return _FakeWorkspace

        @staticmethod
        def runningApplications() -> list[_FakeRunningApp]:
            return helpers

    class _FakeRunningApplication:
        runningApplicationWithProcessIdentifier_ = staticmethod(lambda pid: None)

    monkeypatch.setattr(macos_module, "NSWorkspace", _FakeWorkspace)
    monkeypatch.setattr(macos_module, "NSRunningApplication", _FakeRunningApplication)
    monkeypatch.setattr(mac, "_frontmost_app", lambda: None)
    monkeypatch.setattr(mac, "windows", lambda app: [])

    with pytest.raises(MacOSError) as caught:
        mac._resolve_app("Helper")

    assert all(f"({pid}" in str(caught.value) for pid in range(11, 21))


def test_ax_element_lists_every_match_of_a_search_result() -> None:
    """Where one element is expected, a search result listed five of its
    matches."""
    mac = MacOS()
    matches = _found(*({"element_index": index, "role": "AXButton", "title": f"Row {index}"} for index in range(7)))

    with pytest.raises(MacOSError) as caught:
        mac.ax.raw(matches)

    assert all(f"'Row {index}'" in str(caught.value) for index in range(7))


def _labels_app(monkeypatch, labels: dict[str, bool]) -> MacOS:
    """An app whose window shows a static text per ``labels`` key, off
    screen where its value is True, searched as the app's own search does."""
    mac = MacOS()
    root, window = object(), object()
    texts = {object(): (label, offscreen) for label, offscreen in labels.items()}
    children = {root: [window], window: list(texts)}
    data = {
        root: {"AXRole": "AXApplication"},
        window: {"AXRole": "AXWindow", "AXTitle": "Calendar"},
        **{
            text: {"AXRole": "AXStaticText", "AXValue": label, "offscreen": offscreen}
            for text, (label, offscreen) in texts.items()
        },
    }
    _bounded_tree(monkeypatch, mac, root, children, data)
    _app_search(monkeypatch, children, data)
    return mac


def test_ax_wait_timeout_names_every_match_off_screen(monkeypatch) -> None:
    """A timed-out wait named at most five of the matches off screen."""
    mac = _labels_app(monkeypatch, {f"Planning call {index}": True for index in range(7)})

    with pytest.raises(MacOSError) as caught:
        mac.ax.wait("Planning call", app="Demo", timeout=0)

    assert len(caught.value.details["elsewhere"]) == 7


def test_ax_wait_timeout_names_every_near_label(monkeypatch) -> None:
    """A timed-out wait named the five labels nearest its text."""
    mac = _labels_app(monkeypatch, {f"Upcoming meetings {index}": False for index in range(7)})

    with pytest.raises(MacOSError) as caught:
        mac.ax.wait("Upcomng meetings", app="Demo", timeout=0)

    assert len(caught.value.details["nearest"]) == 7


def test_ax_wait_timeout_ranks_labels_past_the_first_200(monkeypatch) -> None:
    """A timed-out wait ranked only the first 200 labels on screen."""
    mac = _labels_app(monkeypatch, {f"Item {index}": False for index in range(250)} | {"Upcoming meetings": False})

    with pytest.raises(MacOSError) as caught:
        mac.ax.wait("Upcomng meetings", app="Demo", timeout=0)

    assert caught.value.details["nearest"] == [{"role": "AXStaticText", "label": "Upcoming meetings"}]


def test_ax_wait_timeout_names_a_near_label_whole(monkeypatch) -> None:
    """A timed-out wait cut each near label at 80 characters."""
    label = "Upcoming meetings for the planning week, with every team lead and the design review board"
    mac = _labels_app(monkeypatch, {label: False})

    with pytest.raises(MacOSError) as caught:
        mac.ax.wait(label.replace("Upcoming", "Upcomng"), app="Demo", timeout=0)

    assert caught.value.details["nearest"] == [{"role": "AXStaticText", "label": label}]


def test_a_timed_out_sweep_names_every_app_it_searched_in_part() -> None:
    """A timed-out wait named five of the apps it searched in part, then a
    count of the rest."""
    apps = [f"App {index}" for index in range(7)]

    def sweep(**kwargs):
        matches = _found(complete=False)
        matches.partial.extend(apps)
        return matches

    mac = _ScriptedAX(sweep=sweep)

    with pytest.raises(MacOSError) as caught:
        mac.ax.wait("Allow", all_apps=True, timeout=0)

    assert all(app in str(caught.value) for app in apps)


def test_type_waits_for_another_runs_input_however_long_it_takes(monkeypatch, hold_app_input) -> None:
    """Raw input gave up once another run had sent the app input for 60 s.
    Each clock reading here is 30 s after the last."""
    mac = MacOS()
    posted, _ = _typing_fakes(monkeypatch, mac, frontmost_pid=7)
    readings = iter(range(0, 10**9, 30))
    monkeypatch.setattr(macos_module.time, "monotonic", lambda: float(next(readings)))
    holder = hold_app_input(42)
    failures: list[MacOSError] = []

    def typing() -> None:
        try:
            mac.type("hi", app="Spotify")
        except MacOSError as exc:
            failures.append(exc)

    thread = threading.Thread(target=typing)
    thread.start()
    thread.join(0.3)
    sent_while_held = list(posted)
    assert holder.stdin is not None
    holder.stdin.close()
    thread.join(5)

    assert failures == []
    assert sent_while_held == []
    assert [event["text"] for event, _ in posted if event["down"]] == ["h", "i"]


@pytest.mark.parametrize(
    ("depth", "rows"),
    [pytest.param(3_000, 1, id="deeper-than-recursion"), pytest.param(0, 5_100, id="past-5000-nodes")],
)
def test_app_state_reads_the_whole_tree_by_default(monkeypatch, depth, rows) -> None:
    """`get_app_state` stopped at depth 25 and 5,000 nodes unless asked for
    more; unset, it reads every node at any depth."""
    root, children, data = _deep_and_wide(depth, rows)

    state = _app_state(monkeypatch, root, children, data)

    assert state["coverage"]["complete"] is True
    assert len(state["nodes"]) == 1 + depth + rows


@pytest.mark.parametrize(
    ("depth", "rows"),
    [pytest.param(60, 1, id="deeper-than-50"), pytest.param(0, 2_100, id="past-2000-nodes")],
)
def test_state_lists_every_control_by_default(monkeypatch, tmp_path, depth, rows) -> None:
    """`state` stopped at 2,000 nodes and depth 50 and called the window
    incomplete; unset, it lists every control."""
    mac = MacOS()
    root, children, data = _deep_and_wide(depth, rows)
    _bounded_tree(monkeypatch, mac, root, children, data)
    monkeypatch.setattr(mac, "_resolve_app", lambda app: (None, {"name": "Demo", "pid": 42}))
    monkeypatch.setattr(mac, "_state_window", lambda pid, window_id: root)
    monkeypatch.setattr(
        mac, "_window_geometry", lambda window: ({"x": 0.0, "y": 0.0, "width": 800.0, "height": 600.0}, False)
    )
    monkeypatch.setattr(mac, "_memory_place", lambda pid: (tmp_path, None, pid, 1.0))
    monkeypatch.setattr(mac, "_ax_window_id", lambda window: 100)

    text = str(mac.state("Demo"))

    assert "Tree incomplete" not in text
    assert text.count('"Track ') == rows


@pytest.mark.parametrize(("returncode", "outcome"), [(0, "succeeded"), (1, "failed")])
def test_a_script_run_reaches_the_trail_as_its_app_never_its_source(
    monkeypatch, returncode, outcome
) -> None:
    """Agents driving an app by AppleScript left no line in the companion's
    trail; the line names the app and the outcome, never the source or
    what the script printed."""
    import socket
    import tempfile
    from contextlib import nullcontext

    import macos_harness.activity as activity_module

    monkeypatch.setattr(
        macos_module.subprocess,
        "run",
        lambda command, **options: subprocess.CompletedProcess(
            command, returncode, stdout="secret-output\n", stderr="secret-error"
        ),
    )
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        path = os.path.join(directory, "activity.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        listener.bind(path)
        listener.settimeout(2)
        monkeypatch.setattr(activity_module, "socket_path", lambda: path)

        with pytest.raises(MacOSError) if returncode else nullcontext():
            MacOS().script('tell application "Notes" to make new note with body "hunter2"')

        sent = json.loads(listener.recv(4096))
        listener.close()
    assert (sent["op"], sent["app"], sent["outcome"]) == ("script", "Notes", outcome)
    assert not [s for s in ("hunter2", "secret-output", "secret-error") if s in json.dumps(sent)]
