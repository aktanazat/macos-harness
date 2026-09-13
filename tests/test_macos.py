from __future__ import annotations

import math
import os
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from types import ModuleType

import pytest
from PIL import Image

import macos_harness.macos as macos_module
from macos_harness._types import AppInfo, AXNode, RunningApplication
from macos_harness.errors import ErrorCode
from macos_harness.macos import (
    _KEYCODES,
    ApplicationNotFoundError,
    FocusChangedError,
    MacOS,
    MacOSError,
    _png_size,
    _split_scroll_delta,
)


def test_png_size(tmp_path: Path) -> None:
    path = tmp_path / "image.png"
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x02\x80\x00\x00\x01\xe0"
    )
    assert _png_size(path) == (640, 480)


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


def test_agent_surface_is_flat_and_explicit() -> None:
    mac = MacOS()

    for verb in ("see", "key", "type", "click", "script", "handoff"):
        assert callable(getattr(mac, verb))
    for verb in (
        "at",
        "query",
        "query_all",
        "wait",
        "wait_gone",
        "press",
        "get",
        "set",
        "perform",
    ):
        assert callable(getattr(mac.ax, verb))
    assert not hasattr(mac, "mouse")
    assert not hasattr(mac, "keyboard")


class _FakeBundleURL:
    def __init__(self, path: str) -> None:
        self._path = path

    def path(self) -> str:
        return self._path


class _FakeRunningApp:
    """Minimal stand-in for NSRunningApplication: only what `_app_info`
    and `_resolve_app`'s exact-pid fast path ever touch."""

    def __init__(
        self,
        pid: int,
        *,
        name: str = "HelperApp",
        bundle_id: str | None = None,
        path: str | None = None,
        terminated: bool = False,
    ) -> None:
        self._pid = pid
        self._name = name
        self._bundle_id = bundle_id
        self._path = path
        self._terminated = terminated

    def localizedName(self) -> str:
        return self._name

    def bundleIdentifier(self) -> str | None:
        return self._bundle_id

    def bundleURL(self) -> _FakeBundleURL | None:
        return None if self._path is None else _FakeBundleURL(self._path)

    def processIdentifier(self) -> int:
        return self._pid

    def isTerminated(self) -> bool:
        return self._terminated


class _FakeApplicationServices(ModuleType):
    kCGEventSourceStatePrivate = macos_module.AS.kCGEventSourceStatePrivate
    kCGEventFlagMaskCommand = macos_module.AS.kCGEventFlagMaskCommand
    kCGEventFlagMaskShift = macos_module.AS.kCGEventFlagMaskShift
    kCGMouseEventClickState = macos_module.AS.kCGMouseEventClickState
    kAXErrorParameterizedAttributeUnsupported = (
        macos_module.AS.kAXErrorParameterizedAttributeUnsupported
    )

    def __init__(self) -> None:
        super().__init__("fake_application_services")
        self.root = object()
        self.trusted = True
        self.preflights = {
            "CGPreflightScreenCaptureAccess": True,
            "CGPreflightPostEventAccess": True,
        }
        self.attribute_value: object = False
        self.timeout_calls: list[tuple[object, float]] = []
        self.attribute_writes: list[tuple[object, str, object]] = []
        self.posted: list[tuple[int, object]] = []
        self.event_sources: list[object] = []

    def CGEventSourceCreate(self, _state: int) -> object:
        source = object()
        self.event_sources.append(source)
        return source

    def AXIsProcessTrusted(self) -> bool:
        return self.trusted

    def CGPreflightScreenCaptureAccess(self) -> bool:
        return self.preflights["CGPreflightScreenCaptureAccess"]

    def CGPreflightPostEventAccess(self) -> bool:
        return self.preflights["CGPreflightPostEventAccess"]

    def AXUIElementCreateApplication(self, _pid: int) -> object:
        return self.root

    def AXUIElementSetMessagingTimeout(self, element: object, timeout: float) -> int:
        self.timeout_calls.append((element, timeout))
        return 0

    def AXUIElementCopyAttributeValue(
        self, _element: object, _attribute: str, _error: None
    ) -> tuple[int, object]:
        return 0, self.attribute_value

    def AXUIElementSetAttributeValue(
        self, element: object, attribute: str, value: object
    ) -> int:
        self.attribute_writes.append((element, attribute, value))
        return 0

    def AXUIElementCopyParameterizedAttributeValue(
        self,
        _element: object,
        _attribute: str,
        _parameter: object,
        _error: None,
    ) -> tuple[int, None]:
        return self.kAXErrorParameterizedAttributeUnsupported, None

    def AXUIElementCopyElementAtPosition(
        self, _root: object, _x: float, _y: float, _error: None
    ) -> tuple[int, None]:
        raise AssertionError("AX hit testing must not run")

    def CGEventCreateKeyboardEvent(
        self, source: object, keycode: int, down: bool
    ) -> dict[str, object]:
        return {"source": source, "keycode": keycode, "down": down}

    def CGEventKeyboardSetUnicodeString(
        self, event: dict[str, object], length: int, text: str
    ) -> None:
        event.update(length=length, text=text)

    def CGEventSetFlags(self, event: dict[str, object], flags: int) -> None:
        event["flags"] = flags

    def CGEventCreateMouseEvent(
        self, source: object, event_type: int, point: tuple[float, float], button: int
    ) -> dict[str, object]:
        return {
            "source": source,
            "event_type": event_type,
            "point": point,
            "button": button,
        }

    def CGEventSetIntegerValueField(
        self, event: dict[str, object], field: int, value: int
    ) -> None:
        event[field] = value

    def CGEventPostToPid(self, pid: int, event: object) -> None:
        self.posted.append((pid, event))


class _RecordingOverlay:
    def __init__(self) -> None:
        self.visible = True
        self.calls: list[tuple[object, ...]] = []

    def move(self, x: float, y: float, *, duration: float = 0.16) -> None:
        self.calls.append(("move", x, y, duration))

    def show(self, x: float, y: float) -> None:
        self.visible = True
        self.calls.append(("show", x, y))

    def hide(self) -> None:
        self.visible = False
        self.calls.append(("hide",))

    def click(self) -> None:
        self.calls.append(("click",))

    def close(self) -> None:
        pass


def _mac_for_app(
    app: _FakeRunningApp,
    *,
    services: ModuleType | None = None,
    overlay: _RecordingOverlay | None = None,
    frontmost: Callable[[], RunningApplication | None] | None = None,
    sleep: Callable[[float], None] = lambda _seconds: None,
) -> MacOS:
    return MacOS(
        application_services=services,
        running_apps=lambda: [app],
        running_app_with_pid=lambda pid: app if pid == app.processIdentifier() else None,
        frontmost_app=frontmost or (lambda: None),
        overlay=overlay,
        sleep=sleep,
    )


def test_resolve_app_exact_pid_hit_never_enumerates_workspace() -> None:
    fake_app = _FakeRunningApp(4242, name="HelperApp")

    def _by_pid(pid: int) -> _FakeRunningApp | None:
        assert pid == 4242
        return fake_app

    def _fail_enumeration() -> Iterable[RunningApplication]:
        raise AssertionError("must not enumerate applications for an int pid")

    mac = MacOS(
        running_app_with_pid=_by_pid,
        running_apps=_fail_enumeration,
    )
    app, info = mac._resolve_app(4242)

    assert app is fake_app
    assert info["pid"] == 4242
    assert info["name"] == "HelperApp"

def test_resolve_app_exact_pid_miss_raises_without_enumerating_workspace() -> None:
    def _fail_enumeration() -> Iterable[RunningApplication]:
        raise AssertionError("must not enumerate applications for an int pid")

    mac = MacOS(
        running_app_with_pid=lambda _pid: None,
        running_apps=_fail_enumeration,
    )
    with pytest.raises(ApplicationNotFoundError, match="99999"):
        mac._resolve_app(99999)

def test_resolve_app_exact_pid_rejects_a_terminated_process_without_enumerating() -> None:
    terminated_app = _FakeRunningApp(4242, terminated=True)

    def _fail_enumeration() -> Iterable[RunningApplication]:
        raise AssertionError("must not enumerate applications for an int pid")

    mac = MacOS(
        running_app_with_pid=lambda _pid: terminated_app,
        running_apps=_fail_enumeration,
    )
    with pytest.raises(ApplicationNotFoundError, match="4242"):
        mac._resolve_app(4242)

def test_resolve_app_string_query_still_enumerates_workspace() -> None:
    fake_app = _FakeRunningApp(4242, name="HelperApp")

    def _fail_pid_lookup(_pid: int) -> _FakeRunningApp | None:
        raise AssertionError("string queries must not use the exact-pid path")

    mac = MacOS(
        running_apps=lambda: [fake_app],
        running_app_with_pid=_fail_pid_lookup,
    )
    app, info = mac._resolve_app("HelperApp")

    assert app is fake_app
    assert info["pid"] == 4242

def test_resolve_app_last_app_reuse_passes_an_int_pid() -> None:
    fake_app = _FakeRunningApp(4242, name="HelperApp")
    seen: list[int] = []

    def _by_pid(pid: int) -> _FakeRunningApp | None:
        seen.append(pid)
        return fake_app

    def _fail_enumeration() -> Iterable[RunningApplication]:
        raise AssertionError("must not enumerate for cached pid reuse")

    mac = MacOS(
        running_app_with_pid=_by_pid,
        running_apps=_fail_enumeration,
    )
    mac._last_app = {
        "name": "HelperApp",
        "bundle_id": None,
        "pid": 4242,
        "path": None,
    }
    app, info = mac._resolve_app(None)

    assert app is fake_app
    assert info["pid"] == 4242
    assert seen == [4242]
    assert isinstance(seen[0], int)

def test_doctor_reports_real_permission_preflights() -> None:
    services = _FakeApplicationServices()
    services.preflights["CGPreflightPostEventAccess"] = False
    mac = MacOS(application_services=services)

    result = mac.doctor()

    assert result["permissions"] == {
        "accessibility": True,
        "screen_recording": True,
        "post_events": False,
        "automation": "per-target; requested by macOS on first Apple Event",
    }
    assert result["input_monitoring_required"] is False

def test_application_element_enables_enhanced_ax() -> None:
    services = _FakeApplicationServices()
    mac = MacOS(
        application_services=services,
        sleep=lambda _seconds: None,
    )

    assert mac._application_element(42, messaging_timeout=0.5) is services.root
    assert services.timeout_calls == [(services.root, 0.5)]
    assert services.attribute_writes == [
        (services.root, "AXEnhancedUserInterface", True)
    ]

    services.attribute_writes.clear()
    assert mac._application_element(42, enhance=False) is services.root
    assert services.attribute_writes == []

def test_ax_query_falls_back_to_a_bounded_tree() -> None:
    root, button, group, match, too_deep = (object() for _ in range(5))
    children = {root: [button, group], group: [match, too_deep]}
    data = {
        button: {"AXRole": "AXButton", "AXTitle": "Save"},
        group: {"AXRole": "AXGroup"},
        match: {"AXRole": "AXStaticText", "AXValue": "Alessia playlist"},
        too_deep: {"AXRole": "AXStaticText", "AXValue": "Alessia too deep"},
    }

    class _TreeMacOS(MacOS):
        def _ensure_accessibility(self) -> None:
            pass

        def _pid(self, _app: str | int | None) -> int:
            return 42

        def _application_element(
            self, _pid: int, **_kwargs: object
        ) -> object:
            return root

        @staticmethod
        def _is_ax_element(value: object) -> bool:
            return value in data

        @staticmethod
        def _copy_attribute(element: object, attribute: str) -> object | None:
            if attribute in {"AXChildren", "AXWindows"}:
                return children.get(element, [])
            return None

        @staticmethod
        def _copy_attributes(
            element: object, attributes: Iterable[str]
        ) -> dict[str, object | None]:
            values = {
                **data.get(element, {}),
                "AXChildren": children.get(element),
                "AXWindows": None,
            }
            return {attribute: values.get(attribute) for attribute in attributes}

        @staticmethod
        def _actions(_element: object) -> list[str]:
            return []

    mac = _TreeMacOS(application_services=_FakeApplicationServices())
    results = mac.ax.query(
        app="Spotify",
        text="Alessia",
        limit=20,
        max_nodes=4,
        include_actions=False,
    )

    assert results == [
        {
            "element_index": 3,
            "role": "AXStaticText",
            "value": "Alessia playlist",
        }
    ]


def test_safe_ax_fallback_does_not_read_values() -> None:
    root, button = object(), object()
    requested: list[tuple[str, ...]] = []

    class _SafeTreeMacOS(MacOS):
        def _ensure_accessibility(self) -> None:
            pass

        def _pid(self, _app: str | int | None) -> int:
            return 42

        def _application_element(
            self, _pid: int, **_kwargs: object
        ) -> object:
            return root

        @staticmethod
        def _is_ax_element(value: object) -> bool:
            return value is button

        @staticmethod
        def _copy_attributes(
            element: object, attributes: Iterable[str]
        ) -> dict[str, object | None]:
            requested.append(tuple(attributes))
            values = {
                root: {"AXRole": "AXApplication", "AXChildren": [button]},
                button: {"AXRole": "AXButton", "AXTitle": "Use Password"},
            }[element]
            return {attribute: values.get(attribute) for attribute in attributes}

        @staticmethod
        def _actions(_element: object) -> list[str]:
            return []

    mac = _SafeTreeMacOS(application_services=_FakeApplicationServices())
    results = mac.ax.query(
        app="Chrome",
        text="Use Password",
        attributes=mac.ax._SAFE_ATTRIBUTES,
        include_actions=False,
    )

    assert results[0]["title"] == "Use Password"
    assert all("AXValue" not in attributes for attributes in requested)


def test_snapshot_tree_can_preserve_earlier_element_handles() -> None:
    first, second = object(), object()

    class _SnapshotMacOS(MacOS):
        @staticmethod
        def _copy_attributes(
            _element: object, attributes: Iterable[str]
        ) -> dict[str, object | None]:
            return {
                attribute: "AXApplication" if attribute == "AXRole" else None
                for attribute in attributes
            }

        @staticmethod
        def _actions(_element: object) -> list[str]:
            return []

    mac = _SnapshotMacOS()
    mac._snapshot_tree(
        first,
        max_depth=1,
        max_nodes=2,
        include_menu_bar=False,
        attributes=("AXRole",),
    )
    mac._snapshot_tree(
        second,
        max_depth=1,
        max_nodes=2,
        include_menu_bar=False,
        attributes=("AXRole",),
        reset_elements=False,
    )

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


def test_ax_query_all_scans_every_app_without_mutating_targets() -> None:
    apps: list[AppInfo] = [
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
    calls: list[tuple[int, int, bool, tuple[str, ...], float | None, bool]] = []

    class _QueryAllMacOS(MacOS):
        def _ensure_accessibility(self) -> None:
            pass

        def list_apps(self) -> list[AppInfo]:
            return apps

        def ax_search(
            self,
            *,
            app_pid: int,
            limit: int,
            reset_elements: bool,
            attributes: Iterable[str],
            messaging_timeout: float | None,
            enhance: bool,
            **_kwargs: object,
        ) -> list[AXNode]:
            calls.append(
                (
                    app_pid,
                    limit,
                    reset_elements,
                    tuple(attributes),
                    messaging_timeout,
                    enhance,
                )
            )
            if app_pid == 2:
                raise MacOSError("inaccessible")
            index = self._remember_element(elements[app_pid])
            return [{"element_index": index, "role": "AXButton"}]

    mac = _QueryAllMacOS()
    original_target: AppInfo = {
        "name": "Current",
        "bundle_id": "current",
        "pid": 7,
        "path": None,
    }
    mac._last_app = original_target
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


def test_ax_role_aliases_and_app_selectors_fail_closed() -> None:
    arguments: dict[str, object] = {}

    class _RoleMacOS(MacOS):
        def ax_search_all(self, **kwargs: object) -> list[AXNode]:
            arguments.update(kwargs)
            return []

    mac = _RoleMacOS()
    mac.ax.query_all("Not Now", role="text_field", apps="Safari")

    assert arguments["text"] == "Not Now"
    assert arguments["search_key"] == "AXTextFieldSearchKey"
    assert arguments["apps"] == "Safari"
    assert mac.ax._search_key(None, "any") == "AXAnyTypeSearchKey"

    with pytest.raises(MacOSError, match="Unknown AX role"):
        mac.ax.query_all("Not Now", role="buton")
    with pytest.raises(MacOSError, match="role or search_key"):
        mac.ax.query_all(
            "Not Now",
            role="button",
            search_key="AXAnyTypeSearchKey",
        )
    with pytest.raises(MacOSError, match="at least one"):
        mac._normalize_apps([])


def test_ax_app_resolution_deduplicates_pids() -> None:
    app = _FakeRunningApp(
        42,
        name="Safari",
        bundle_id="com.apple.Safari",
        path="/Applications/Safari.app",
    )
    mac = _mac_for_app(app)

    resolved = mac._resolve_apps(("Safari", "com.apple.Safari", "42"))

    assert resolved == [mac._app_info(app)]


def test_ax_wait_retries_until_one_match() -> None:
    responses = iter(
        [[], [{"element_index": 7, "role": "AXButton"}]]
    )

    class _WaitMacOS(MacOS):
        def ax_search(self, **_kwargs: object) -> list[AXNode]:
            return next(responses)

    mac = _WaitMacOS(sleep=lambda _seconds: None)
    match = mac.ax.wait(app="Chrome", text="Use Password", timeout=1.0)

    assert match["element_index"] == 7


def test_ax_wait_fails_closed_on_ambiguity_and_timeout() -> None:
    class _AmbiguousWaitMacOS(MacOS):
        def ax_search_all(self, **_kwargs: object) -> list[AXNode]:
            return [
                {"element_index": 1, "role": "AXButton"},
                {"element_index": 2, "role": "AXButton"},
            ]

        def ax_search(self, **_kwargs: object) -> list[AXNode]:
            return []

    mac = _AmbiguousWaitMacOS()
    with pytest.raises(MacOSError, match="found 2 matches"):
        mac.ax.wait(all_apps=True, text="Not Now")
    with pytest.raises(MacOSError, match="timed out"):
        mac.ax.wait(app="Chrome", text="Missing", timeout=0)
    with pytest.raises(MacOSError, match="exactly one"):
        mac.ax.wait(app="Chrome", all_apps=True, text="Not Now")
    with pytest.raises(MacOSError, match="all_apps=True or apps"):
        mac.ax.wait(all_apps=True, apps=["Chrome"], text="Not Now")
    with pytest.raises(MacOSError, match="requires non-empty text"):
        mac.ax.wait(all_apps=True)


def test_ax_press_supports_one_line_cross_app_use() -> None:
    match: AXNode = {
        "element_index": 4,
        "role": "AXButton",
        "actions": ["AXPress"],
        "app": {
            "name": "Chrome",
            "bundle_id": "com.google.Chrome",
            "pid": 42,
            "path": "/Applications/Google Chrome.app",
        },
    }
    wait_arguments: dict[str, object] = {}
    actions: list[tuple[int, str]] = []

    class _PressMacOS(MacOS):
        def ax_wait(self, **kwargs: object) -> AXNode:
            wait_arguments.update(kwargs)
            return match

        def _frontmost_app(self) -> AppInfo:
            return {
                "name": "Ghostty",
                "bundle_id": "com.mitchellh.ghostty",
                "pid": 1,
                "path": "/Applications/Ghostty.app",
            }

        def perform_action(self, element_index: int, action: str) -> None:
            actions.append((element_index, action))

    mac = _PressMacOS()
    assert mac.ax.press("Not Now", role="button", all_apps=True) is match
    assert wait_arguments["text"] == "Not Now"
    assert wait_arguments["search_key"] == "AXButtonSearchKey"
    assert wait_arguments["include_actions"] is True
    assert actions == [(4, "AXPress")]


def test_ax_press_reports_target_activation() -> None:
    frontmost = iter(
        [
            {
                "name": "Ghostty",
                "bundle_id": "com.mitchellh.ghostty",
                "pid": 1,
                "path": "/Applications/Ghostty.app",
            },
            {
                "name": "Chrome",
                "bundle_id": "com.google.Chrome",
                "pid": 42,
                "path": "/Applications/Google Chrome.app",
            },
        ]
    )

    class _FocusPressMacOS(MacOS):
        def ax_wait(self, **_kwargs: object) -> AXNode:
            return {
                "element_index": 4,
                "role": "AXButton",
                "app": {
                    "name": "Chrome",
                    "bundle_id": "com.google.Chrome",
                    "pid": 42,
                    "path": "/Applications/Google Chrome.app",
                },
            }

        def _pid(self, _app: str | int | None) -> int:
            return 99

        def _frontmost_app(self) -> AppInfo:
            return next(frontmost)

        def perform_action(self, _element_index: int, _action: str) -> None:
            pass

    mac = _FocusPressMacOS()
    with pytest.raises(FocusChangedError, match="became frontmost"):
        mac.ax.press(app="Chrome", text="Not Now")


def test_ax_wait_gone_requires_two_empty_polls() -> None:
    responses = iter(
        [
            [{"element_index": 1, "role": "AXButton"}],
            [],
            [{"element_index": 2, "role": "AXButton"}],
            [],
            [],
        ]
    )

    class _GoneMacOS(MacOS):
        def ax_search(self, **_kwargs: object) -> list[AXNode]:
            return next(responses)

    mac = _GoneMacOS(sleep=lambda _seconds: None)
    mac.ax.wait_gone("Not Now", app="Chrome", timeout=1.0)


def test_ax_wait_gone_handles_exit_and_timeout() -> None:
    class _ExitedMacOS(MacOS):
        def ax_search(self, **_kwargs: object) -> list[AXNode]:
            raise ApplicationNotFoundError("not running")

    exited = _ExitedMacOS()
    exited.ax.wait_gone("Not Now", app="Chrome")

    class _PresentMacOS(MacOS):
        def ax_search(self, **_kwargs: object) -> list[AXNode]:
            return [{"element_index": 1, "role": "AXButton"}]

    present = _PresentMacOS()
    with pytest.raises(MacOSError, match="AX wait timed out") as exc_info:
        present.ax.wait_gone("Not Now", app="Chrome", timeout=0)
    assert exc_info.value.code == ErrorCode.TIMEOUT
    assert exc_info.value.details["consecutive_empty_polls"] == 0


def test_ax_wait_gone_timeout_after_one_empty_poll_reports_truthful_count() -> None:
    class _EmptyMacOS(MacOS):
        def ax_search(self, **_kwargs: object) -> list[AXNode]:
            return []

    empty = _EmptyMacOS()
    with pytest.raises(MacOSError, match="two consecutive empty polls") as exc_info:
        empty.ax.wait_gone("Not Now", app="Chrome", timeout=0)

    assert exc_info.value.code == ErrorCode.TIMEOUT
    assert exc_info.value.details["consecutive_empty_polls"] == 1
    assert "match remained" not in str(exc_info.value)

def test_background_click_posts_to_pid_without_warp_or_activate() -> None:
    services = _FakeApplicationServices()
    app = _FakeRunningApp(42, name="Slack")
    mac = _mac_for_app(
        app,
        services=services,
        overlay=_RecordingOverlay(),
    )

    mac.click(10, 20, app="Slack", coordinate_space="screen")

    assert [pid for pid, _event in services.posted] == [42, 42]


def test_input_without_target_is_refused() -> None:
    mac = MacOS(
        application_services=_FakeApplicationServices(),
        overlay=_RecordingOverlay(),
        sleep=lambda _seconds: None,
    )

    with pytest.raises(MacOSError, match="requires an app"):
        mac.type("hello")
    with pytest.raises(MacOSError, match="requires an app"):
        mac.click(10, 20, coordinate_space="screen")


def test_type_posts_one_physical_event_pair_per_character() -> None:
    services = _FakeApplicationServices()
    mac = _mac_for_app(
        _FakeRunningApp(42, name="Spotify"),
        services=services,
        sleep=lambda _seconds: None,
    )

    mac.type("aB !🙂", app="Spotify")

    posted = [(event, pid) for pid, event in services.posted]
    downs = [event for event, _pid in posted if event["down"]]
    assert [event["keycode"] for event in downs] == [0, 11, 49, 18, 0]
    assert [event["text"] for event in downs] == ["a", "B", " ", "!", "🙂"]
    assert [event["length"] for event in downs] == [1, 1, 1, 1, 2]
    assert downs[0]["flags"] == 0
    assert downs[1]["flags"] == services.kCGEventFlagMaskShift
    assert downs[3]["flags"] == services.kCGEventFlagMaskShift
    assert all(pid == 42 for _event, pid in posted)


def test_key_posts_real_modifier_transitions() -> None:
    services = _FakeApplicationServices()
    mac = _mac_for_app(
        _FakeRunningApp(42, name="Spotify"),
        services=services,
        sleep=lambda _seconds: None,
    )

    mac.key("cmd+shift+a", app="Spotify")

    posted = [(event, pid) for pid, event in services.posted]
    command = services.kCGEventFlagMaskCommand
    shift = services.kCGEventFlagMaskShift
    assert [
        {key: value for key, value in event.items() if key != "source"}
        for event, _pid in posted
    ] == [
        {"keycode": 55, "down": True, "flags": command},
        {"keycode": 56, "down": True, "flags": command | shift},
        {"keycode": 0, "down": True, "flags": command | shift},
        {"keycode": 0, "down": False, "flags": command | shift},
        {"keycode": 56, "down": False, "flags": command},
        {"keycode": 55, "down": False, "flags": 0},
    ]
    assert all(pid == 42 for _event, pid in posted)


def test_typing_stops_if_target_becomes_frontmost() -> None:
    services = _FakeApplicationServices()
    terminal = _FakeRunningApp(7, name="Terminal")
    spotify = _FakeRunningApp(42, name="Spotify")
    focus = iter([terminal, spotify])
    mac = _mac_for_app(
        spotify,
        services=services,
        frontmost=lambda: next(focus),
        sleep=lambda _seconds: None,
    )

    with pytest.raises(FocusChangedError, match="became frontmost during typing"):
        mac.type("ab", app="Spotify")

    assert len(services.posted) == 2


def test_background_click_uses_private_event_source() -> None:
    services = _FakeApplicationServices()
    mac = _mac_for_app(
        _FakeRunningApp(42, name="Slack"),
        services=services,
        overlay=_RecordingOverlay(),
    )

    mac.click(10, 20, app="Slack", coordinate_space="screen")

    assert [event["source"] for _pid, event in services.posted] == [
        mac._event_source,
        mac._event_source,
    ]


def test_coordinate_click_never_guesses_an_ax_action() -> None:
    services = _FakeApplicationServices()
    mac = _mac_for_app(
        _FakeRunningApp(42, name="Slack"),
        services=services,
        overlay=_RecordingOverlay(),
    )

    mac.click(10, 20, app="Slack", coordinate_space="screen")

    assert [pid for pid, _event in services.posted] == [42, 42]


def test_click_screen_space_omits_image_coordinates_from_a_different_app() -> None:
    services = _FakeApplicationServices()
    mac = _mac_for_app(
        _FakeRunningApp(222, name="B"),
        services=services,
        overlay=_RecordingOverlay(),
    )
    mac._last_screenshot = {
        "pid": 111,
        "bounds": {"x": 0.0, "y": 0.0, "width": 400.0, "height": 300.0},
        "width": 800,
        "height": 600,
        "scale_x": 2.0,
        "scale_y": 2.0,
    }

    pointer = mac.click(10, 20, app="B", coordinate_space="screen")

    assert pointer == {"screen": {"x": 10.0, "y": 20.0}}
    assert "image" not in pointer
    assert "inside" not in pointer

def test_screen_point_requires_screenshot() -> None:
    mac = MacOS()
    with pytest.raises(MacOSError, match="Take a screenshot"):
        mac._screen_point(10, 20, "screenshot")


def test_screen_point_converts_retina_pixels() -> None:
    mac = MacOS()
    mac._last_screenshot = {
        "bounds": {"x": -100.0, "y": 50.0, "width": 800.0, "height": 600.0},
        "scale_x": 2.0,
        "scale_y": 2.0,
    }
    assert mac._screen_point(400, 200, "screenshot") == (100.0, 150.0)
    assert mac._screen_point(400, 200, "window") == (300.0, 250.0)
    assert mac._screen_point(400, 200, "screen") == (400.0, 200.0)


def test_move_is_logical_only() -> None:
    overlay = _RecordingOverlay()
    mac = _mac_for_app(_FakeRunningApp(42, name="Test"), overlay=overlay)
    mac._last_screenshot = {
        "pid": 42,
        "bounds": {"x": 100.0, "y": 200.0, "width": 400.0, "height": 300.0},
        "width": 800,
        "height": 600,
        "scale_x": 2.0,
        "scale_y": 2.0,
    }

    position = mac.move(200, 100, app="Test", duration=0.3)

    assert position == {
        "screen": {"x": 200.0, "y": 250.0},
        "image": {"x": 200.0, "y": 100.0},
        "inside": True,
    }
    assert overlay.calls == [("move", 200.0, 250.0, 0.3)]


def test_move_requires_an_app_for_non_screen_coordinates() -> None:
    overlay = _RecordingOverlay()
    mac = MacOS(overlay=overlay)
    mac._last_screenshot = {
        "pid": 42,
        "bounds": {"x": 100.0, "y": 200.0, "width": 400.0, "height": 300.0},
        "width": 800,
        "height": 600,
        "scale_x": 2.0,
        "scale_y": 2.0,
    }

    with pytest.raises(MacOSError, match="requires an app") as exc_info:
        mac.move(200, 100)
    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["parameter"] == "app"
    assert overlay.calls == []


def test_move_rejects_a_screenshot_bound_to_a_different_app() -> None:
    overlay = _RecordingOverlay()
    mac = _mac_for_app(_FakeRunningApp(42, name="Other"), overlay=overlay)
    mac._last_screenshot = {
        "pid": 99,
        "bounds": {"x": 100.0, "y": 200.0, "width": 400.0, "height": 300.0},
        "width": 800,
        "height": 600,
        "scale_x": 2.0,
        "scale_y": 2.0,
    }

    with pytest.raises(MacOSError, match="targets pid 99") as exc_info:
        mac.move(200, 100, app="Other")
    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert overlay.calls == []


def test_move_screen_space_stays_app_free() -> None:
    overlay = _RecordingOverlay()
    mac = MacOS(overlay=overlay)

    position = mac.move(10, 20, coordinate_space="screen")

    assert position == {"screen": {"x": 10.0, "y": 20.0}}
    assert overlay.calls == [("move", 10.0, 20.0, 0.16)]


def test_pointer_overlay_controls() -> None:
    overlay = _RecordingOverlay()
    mac = MacOS(overlay=overlay)

    mac.move(10, 20, coordinate_space="screen")
    mac.hide_pointer()
    mac.show_pointer()

    assert overlay.calls == [
        ("move", 10.0, 20.0, 0.16),
        ("hide",),
        ("show", 10.0, 20.0),
    ]


def test_see_bounds_image_and_draws_virtual_pointer(tmp_path: Path) -> None:
    path = tmp_path / "window.png"
    Image.new("RGB", (800, 600), "white").save(path)

    def fake_capture(*args, **kwargs):
        return {
            "path": str(path),
            "app": {"name": "Test", "pid": 42},
            "pid": 42,
            "window_id": 7,
            "width": 800,
            "height": 600,
            "bounds": {
                "x": 100.0,
                "y": 200.0,
                "width": 400.0,
                "height": 300.0,
            },
            "scale_x": 2.0,
            "scale_y": 2.0,
        }

    class _ScreenshotMacOS(MacOS):
        def capture_screenshot(self, *_args: object, **_kwargs: object):
            return fake_capture()

    overlay = _RecordingOverlay()
    mac = _ScreenshotMacOS(
        overlay=overlay,
        frontmost_app=lambda: _FakeRunningApp(
            42, name="Test", bundle_id="test"
        ),
    )
    mac.move(300, 350, coordinate_space="screen")

    result = mac.see("Test", max_width=400, max_height=400)

    assert (result["width"], result["height"]) == (400, 300)
    assert result["virtual_pointer"] == {
        "screen": {"x": 300.0, "y": 350.0},
        "image": {"x": 200.0, "y": 150.0},
        "inside": True,
        "visible": True,
    }
    assert result["focus"] == {
        "frontmost": {
            "name": "Test",
            "bundle_id": "test",
            "pid": 42,
            "path": None,
        },
        "target_is_frontmost": True,
    }
    with Image.open(path) as image:
        assert image.getpixel((205, 170)) != (255, 255, 255, 255)

    Image.new("RGB", (800, 600), "white").save(path)
    mac.hide_pointer()
    hidden = mac.see("Test", max_width=400, max_height=400)
    assert hidden["virtual_pointer"]["visible"] is False
    with Image.open(path) as image:
        assert image.getpixel((205, 170)) == (255, 255, 255, 255)


def test_unknown_element_index_carries_element_unknown_code() -> None:
    mac = MacOS()
    with pytest.raises(MacOSError, match="Unknown element index") as exc_info:
        mac._element(999)
    assert exc_info.value.code == ErrorCode.ELEMENT_UNKNOWN
    assert exc_info.value.details["element_index"] == 999


def test_resolve_app_not_found_carries_code_and_query_detail() -> None:
    mac = MacOS(running_app_with_pid=lambda _pid: None)

    with pytest.raises(ApplicationNotFoundError) as exc_info:
        mac._resolve_app(99999)

    assert exc_info.value.code == ErrorCode.APP_NOT_FOUND
    assert exc_info.value.details["query"] == 99999


def test_resolve_app_ambiguous_carries_code_query_and_matches() -> None:
    first = _FakeRunningApp(11, name="Helper One")
    second = _FakeRunningApp(22, name="Helper Two")
    mac = MacOS(running_apps=lambda: [first, second])

    with pytest.raises(MacOSError, match="ambiguous") as exc_info:
        mac._resolve_app("Helper")

    assert exc_info.value.code == ErrorCode.APP_AMBIGUOUS
    assert exc_info.value.details["query"] == "Helper"
    assert {match["pid"] for match in exc_info.value.details["matches"]} == {
        11,
        22,
    }


def test_ax_wait_ambiguous_and_timeout_carry_machine_readable_codes() -> None:
    class _CodedWaitMacOS(MacOS):
        def ax_search_all(self, **_kwargs: object) -> list[AXNode]:
            return [
                {"element_index": 1, "role": "AXButton"},
                {"element_index": 2, "role": "AXButton"},
            ]

        def ax_search(self, **_kwargs: object) -> list[AXNode]:
            return []

    mac = _CodedWaitMacOS()
    with pytest.raises(MacOSError, match="found 2 matches") as ambiguous:
        mac.ax.wait(all_apps=True, text="Not Now")
    assert ambiguous.value.code == ErrorCode.BAD_REQUEST
    assert ambiguous.value.details["count"] == 2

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


def _fail_if_called(*_args: object, **_kwargs: object) -> None:
    pytest.fail("must not act before timing validation")


@pytest.mark.parametrize("value", _NONFINITE_TIMING_VALUES)
@pytest.mark.parametrize("field", ["timeout", "interval"])
def test_ax_wait_rejects_nonfinite_timeout_and_interval(field, value) -> None:
    class _NoWaitSearchMacOS(MacOS):
        def ax_search(self, **_kwargs: object) -> list[AXNode]:
            _fail_if_called()

        def ax_search_all(self, **_kwargs: object) -> list[AXNode]:
            _fail_if_called()

    mac = _NoWaitSearchMacOS(sleep=_fail_if_called)
    kwargs = {"app": "Chrome", "text": "Not Now", "timeout": 1.0, "interval": 0.1}
    kwargs[field] = value

    with pytest.raises(MacOSError, match="finite") as exc_info:
        mac.ax.wait(**kwargs)

    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["parameter"] == field
    assert str(exc_info.value.details["value"]) == str(value)


@pytest.mark.parametrize("value", _NONFINITE_TIMING_VALUES)
@pytest.mark.parametrize("field", ["timeout", "interval"])
def test_ax_wait_gone_rejects_nonfinite_timeout_and_interval(field, value) -> None:
    class _NoGoneSearchMacOS(MacOS):
        def ax_search(self, **_kwargs: object) -> list[AXNode]:
            _fail_if_called()

        def ax_search_all(self, **_kwargs: object) -> list[AXNode]:
            _fail_if_called()

    mac = _NoGoneSearchMacOS(sleep=_fail_if_called)
    kwargs = {"app": "Chrome", "text": "Not Now", "timeout": 1.0, "interval": 0.1}
    kwargs[field] = value

    with pytest.raises(MacOSError, match="finite") as exc_info:
        mac.ax.wait_gone(**kwargs)

    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["parameter"] == field
    assert str(exc_info.value.details["value"]) == str(value)


@pytest.mark.parametrize("value", _NONFINITE_TIMING_VALUES)
@pytest.mark.parametrize("field", ["timeout", "interval"])
def test_ax_press_rejects_nonfinite_timeout_and_interval(field, value) -> None:
    class _NoPressMacOS(MacOS):
        def ax_wait(self, **_kwargs: object) -> AXNode:
            _fail_if_called()

        def _pid(self, _app: str | int | None) -> int:
            _fail_if_called()

        def perform_action(self, _element_index: int, _action: str) -> None:
            _fail_if_called()

    mac = _NoPressMacOS(sleep=_fail_if_called)
    kwargs = {"app": "Chrome", "text": "Not Now", "timeout": 1.0, "interval": 0.1}
    kwargs[field] = value

    with pytest.raises(MacOSError, match="finite") as exc_info:
        mac.ax.press(**kwargs)

    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert exc_info.value.details["parameter"] == field
    assert str(exc_info.value.details["value"]) == str(value)


def test_click_rejects_a_screenshot_from_a_different_app() -> None:
    services = _FakeApplicationServices()
    mac = _mac_for_app(
        _FakeRunningApp(99, name="OtherApp"),
        services=services,
        overlay=_RecordingOverlay(),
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
    assert services.posted == []


def test_click_accepts_a_screenshot_from_the_same_app() -> None:
    services = _FakeApplicationServices()
    mac = _mac_for_app(
        _FakeRunningApp(42, name="SameApp"),
        services=services,
        overlay=_RecordingOverlay(),
    )
    mac._last_screenshot = {
        "pid": 42,
        "bounds": {"x": 100.0, "y": 200.0, "width": 400.0, "height": 300.0},
        "width": 400,
        "height": 300,
        "scale_x": 1.0,
        "scale_y": 1.0,
    }

    mac.click(10, 20, app="SameApp")

    assert [pid for pid, _event in services.posted] == [42, 42]


def test_get_app_state_never_invalidates_a_still_valid_screenshot() -> None:
    app = _FakeRunningApp(42, name="Chrome")

    class _StateMacOS(MacOS):
        def _snapshot_tree(
            self, *_args: object, **_kwargs: object
        ) -> list[AXNode]:
            return []

        def windows(self, _app: str | None = None):
            return []

    mac = _StateMacOS(
        application_services=_FakeApplicationServices(),
        running_apps=lambda: [app],
    )
    existing_screenshot = {"pid": 42, "path": "/tmp/x.png"}
    mac._last_screenshot = existing_screenshot

    state = mac.get_app_state("Chrome", screenshot=False)

    assert state["screenshot"] is None
    assert mac._last_screenshot is existing_screenshot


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
