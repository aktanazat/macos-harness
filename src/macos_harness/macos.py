"""Direct macOS control through public ApplicationServices APIs.

No Codex or OpenAI Computer Use runtime is used here. Accessibility supplies
the semantic tree/actions; Core Graphics supplies raw input; ScreenCaptureKit
renders a specific window (see ``capture.py``).
"""

from __future__ import annotations

import ctypes
import errno
import json
import math
import operator
import os
import pwd
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, Self, TypeVar

from . import _focus, activity, client, picker
from ._input_lock import app_input
from ._paths import config_dir, user_temp_dir
from ._pool import pooled_methods
from .errors import (
    AccessibilityPermissionError,
    ApplicationNotFoundError,
    ErrorCode,
    FocusChangedError,
    MacOSError,
)
from .handoff import HandoffReason, HumanHandoff
from .ops import _Deadline, _menu_steps, _utc_timestamp
from .overlay import LivePointerOverlay
from .pasteboard import Board, general
from .receipts import (
    JSONValue,
    Receipt,
    validate_click_aim,
    validate_exact_selectors,
    validate_repeat,
    validate_scope,
)
from .state import (
    TEXT_INPUT_ROLES,
    AppState,
    Memory,
    Read,
    Reads,
    build_lines,
    field_key,
    project,
)
from .state import diff as state_diff
from .text import (
    Match,
    WindowText,
    is_text_match,
    names_text_line,
    recognize,
    still_reads,
    window_text,
)

if TYPE_CHECKING:
    # Only for annotations -- `native.py` imports from this module at
    # runtime, so importing it back here for real would be circular, and
    # `capture.py` loads Quartz and ScreenCaptureKit, which a command that
    # never captures should not pay for, so each capture imports it there.
    # `from __future__ import annotations` (above) already makes every
    # annotation in this file a deferred string, so this import never
    # needs to run outside a type checker.
    from .capture import GrayPrint, WindowCapture, WindowCatalog
    from .data import AppData
    from .native import NativeClient, _NativeHandle
    from .routes import Routes

try:
    import ApplicationServices as AS
    import objc
    from AppKit import (
        NSURL,
        NSApplicationActivateIgnoringOtherApps,
        NSRunningApplication,
        NSWorkspace,
        NSWorkspaceOpenConfiguration,
    )
    from AppKit import (
        NSApplicationActivationPolicyAccessory as _ACCESSORY_POLICY,
    )
except ImportError as exc:  # pragma: no cover - exercised on non-macOS hosts
    AS = None  # type: ignore[assignment]
    objc = None  # type: ignore[assignment]
    NSURL = None  # type: ignore[assignment]
    NSApplicationActivateIgnoringOtherApps = 0
    _ACCESSORY_POLICY = 1
    NSRunningApplication = None  # type: ignore[assignment]
    NSWorkspace = None  # type: ignore[assignment]
    NSWorkspaceOpenConfiguration = None  # type: ignore[assignment]
    _IMPORT_ERROR: ImportError | None = exc
else:
    _IMPORT_ERROR = None


class _CGPoint(ctypes.Structure):
    _fields_ = (("x", ctypes.c_double), ("y", ctypes.c_double))


class _TargetWindow(NamedTuple):
    """The window a posted mouse or scroll event is bound to."""

    window_id: int
    origin: tuple[float, float]  # top-left screen point

class _AppIdentity(NamedTuple):
    pid: int
    bundle_id: str | None
    launched_at: float
    name: str
    path: str | None


@dataclass(slots=True)
class _Picture:
    """A window as this process last pictured it, where the next
    `wait_change` of it measures from, ``taken`` at that `_now`.
    ``owner`` is the pid whose window it is, and ``first_of`` the pid
    whose first window it was then, the one input naming only that app
    reaches; ``acted`` says an input has reached the window since, and
    ``checked`` that one checked by its postcondition reached its app
    without a picture, so the window may have changed since in a way
    this picture does not show. ``still`` is two pictures with no input
    between them, the second taken just before an input since the last
    `see`: what differs between them changed by itself, like a clock."""

    window_id: int
    capture: WindowCapture
    taken: float
    owner: int
    first_of: int | None = None
    acted: bool = False
    checked: bool = False
    still: tuple[WindowCapture, WindowCapture] | None = None


class BeforeInputStore(Protocol):
    """Where the picture of a window taken just before an input outlives
    the `MacOS` that took it, so a `wait_change` or ``see(after_change=)``
    in another instance, or another call of a long-lived service, measures
    from before that input instead of from when it begins. ``save`` gets
    each picture an input is about to change, the very object its taker
    keeps updating; ``load`` gives back the newest for that agent
    (``agent_id``, None for an unnamed one) and window, or None."""

    def load(self, agent_id: str | None, window_id: int) -> _Picture | None: ...

    def save(self, agent_id: str | None, window_id: int, picture: _Picture) -> None: ...


class ServicePictures:
    """The pictures kept by the shared service, for a named agent: one that
    acts in one process and waits in the next still measures from before its
    input. A picture is given back once, since a wait moves its baseline on;
    without a service it keeps nothing."""

    def load(self, agent_id: str | None, window_id: int) -> _Picture | None:
        from .capture import from_wire

        held = None if agent_id is None else client.held(agent_id, window_id)
        if held is None:
            return None
        about, pixels = held
        return _Picture(
            window_id, from_wire(about["capture"], pixels), about["taken"], about["owner"],
            about["first_of"], acted=True,
        )

    def save(self, agent_id: str | None, window_id: int, picture: _Picture) -> None:
        from .capture import to_wire

        if agent_id is None:
            return
        fields, pixels = to_wire(picture.capture)
        client.hold(agent_id, window_id, {
            "capture": fields, "taken": picture.taken, "owner": picture.owner, "first_of": picture.first_of,
        }, pixels)


# What a wait that measures from when it begins says about why.
_NOW_BASELINE = {
    "checked_input": "the last input was checked by its postcondition and took no picture before it",
    "no_picture": (
        "no picture of the window from before the last input was held here or kept by "
        "MacOS.before_input_store, so a change that input already made does not count"
    ),
    "by_ax": "by='ax' compares the app's text from when the wait began",
}


# A mouse or scroll event posted with ``CGEventPostToPid`` skips the window
# server's hit test, so AppKit has to learn the destination window from the
# event itself: the window number in this private ``CGEventField`` plus the
# window-local point written by the private ``CGEventSetWindowLocation``.
# Without both, AppKit finds no window under the event and drops it, and
# the caret in TextEdit never moves (measured 2026-09-13; the field is the
# one ``NSEvent.mouseEventWithType:...windowNumber:`` fills, and the
# recipe is the one https://github.com/Lakr233/bgclick-rev-skill recovered).
_CG_EVENT_WINDOW_NUMBER = 51
# A posted mouse-down made AppKit, Electron and LibreOffice order the
# clicked window over the window in front, in every trial, unless the
# event came from a source with the HID system's state and carried this
# private field, set to one number for the whole gesture: then in none,
# and the click still landed (macOS 27.2, 3 to 6 trials a variant; either
# alone still raised). Cua Driver stamps it on each event of a gesture as
# a click-group id, which is where it was learned.
_CG_EVENT_GESTURE = 58
_CORE_GRAPHICS = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"


def _load_window_location_setter() -> Callable[[int, _CGPoint], None] | None:
    """Resolve ``CGEventSetWindowLocation``; ``None`` on a macOS that dropped it."""
    try:
        setter = ctypes.CDLL(_CORE_GRAPHICS).CGEventSetWindowLocation
    except (OSError, AttributeError):
        return None
    setter.argtypes = (ctypes.c_void_p, _CGPoint)
    setter.restype = None
    return setter


_set_window_location = _load_window_location_setter() if AS else None

class _ProcessBSDInfo(ctypes.Structure):
    # sys/proc_info.h: PROC_PIDTBSDINFO / struct proc_bsdinfo.
    _fields_ = (
        ("pbi_flags", ctypes.c_uint32), ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32), ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32), ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32), ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32), ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32), ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16), ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32), ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32), ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32), ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64), ("pbi_start_tvusec", ctypes.c_uint64),
    )


def _load_process_info() -> Callable[[int, int, int, object, int], int] | None:
    try:
        function = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidinfo
    except (OSError, AttributeError):
        return None
    function.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
    function.restype = ctypes.c_int
    return function


_process_info = _load_process_info() if AS else None


def _load_process_path() -> Callable[[int, object, int], int] | None:
    try:
        function = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidpath
    except (OSError, AttributeError):
        return None
    function.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    function.restype = ctypes.c_int
    return function


_process_path = _load_process_path() if AS else None


def _load_window_number_reader() -> Callable[[int, object], int] | None:
    """Resolve the private ``_AXUIElementGetWindow``; ``None`` on a macOS
    that dropped it."""
    try:
        function = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )._AXUIElementGetWindow
    except (OSError, AttributeError):
        return None
    function.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))
    function.restype = ctypes.c_int32
    return function


_window_number = _load_window_number_reader() if AS else None


def _process_start_us(pid: int) -> int:
    """When ``pid``'s process started, in microseconds since 1970."""
    if _process_info is None:
        raise MacOSError("Process start identity is unavailable", code=ErrorCode.UNSUPPORTED_OP)
    info = _ProcessBSDInfo()
    size = ctypes.sizeof(info)
    returned = _process_info(pid, 3, 0, ctypes.byref(info), size)
    if returned != size:
        error = ctypes.get_errno()
        if returned == 0 and error == errno.ESRCH:
            raise ApplicationNotFoundError("The process exited before its identity could be read",
                                           details={"pid": pid})
        raise MacOSError("Could not read the process start identity", code=ErrorCode.UNSUPPORTED_OP,
                         details={"pid": pid, "errno": error, "bytes_read": returned})
    return info.pbi_start_tvsec * 1_000_000 + info.pbi_start_tvusec


def _process_start_time(pid: int) -> float:
    return _process_start_us(pid) / 1_000_000


def _ships_electron(executable: Path) -> bool:
    """Whether ``executable`` sits in an app bundle that ships Electron."""
    return (executable.parent.parent / "Frameworks" / "Electron Framework.framework").is_dir()


_ELECTRON_CACHE: dict[tuple[int, int], bool] = {}
_CHROMIUM_CACHE: dict[tuple[int, int], bool] = {}
_ENHANCED_CACHE: dict[tuple[int, int], float] = {}
_RESUME_CACHE: dict[tuple[int, int], float] = {}
_VALUELESS_ROLES = frozenset({
    "AXApplication", "AXWindow", "AXSheet", "AXDrawer", "AXGroup", "AXSplitGroup",
    "AXScrollArea", "AXLayoutArea", "AXToolbar", "AXTabGroup", "AXTable", "AXOutline",
    "AXList", "AXBrowser", "AXColumn", "AXMenuBar", "AXMenuBarItem", "AXMenu",
    "AXImage", "AXGrowArea", "AXMatte", "AXRuler", "AXPopover",
})


def _safe_start_us(pid: int) -> int:
    try:
        return _process_start_us(pid)
    except MacOSError:
        return 0


def _pid_exe_path(pid: int) -> str | None:
    if _process_path is None:
        return None
    buffer = ctypes.create_string_buffer(4096)  # PROC_PIDPATHINFO_MAXSIZE
    if _process_path(pid, buffer, len(buffer)) <= 0:
        return None
    return os.fsdecode(buffer.value)


def _runs_electron(pid: int) -> bool:
    """Whether ``pid`` runs from an app bundle that ships Electron, by the
    kernel's executable path: AppKit's pid lookup misses apps launched a
    moment ago."""
    start_us = _safe_start_us(pid)
    key = (pid, start_us)
    if start_us > 0 and key in _ELECTRON_CACHE:
        return _ELECTRON_CACHE[key]
    raw = _pid_exe_path(pid)
    if raw is None:
        return False
    result = _ships_electron(Path(raw))
    if start_us > 0:
        if len(_ELECTRON_CACHE) >= 128:
            _ELECTRON_CACHE.clear()
        _ELECTRON_CACHE[key] = result
    return result


def _ships_chromium_framework(executable: Path) -> bool:
    """Whether ``executable`` sits in an app bundle that embeds Chromium (CEF / QtWebEngine)."""
    frameworks = executable.parent.parent / "Frameworks"
    return (
        (frameworks / "Chromium Embedded Framework.framework").is_dir()
        or (frameworks / "QtWebEngineCore.framework").is_dir()
    )


def _is_chromium_app(pid: int) -> bool:
    """Whether ``pid`` is Chromium/Electron/CEF-based (or unknown/unresolvable,
    so we conservatively keep the async hit-test refresh)."""
    start_us = _safe_start_us(pid)
    key = (pid, start_us)
    if start_us > 0 and key in _CHROMIUM_CACHE:
        return _CHROMIUM_CACHE[key]
    raw = _pid_exe_path(pid)
    if raw is None:
        return True
    if _runs_electron(pid) or _ships_chromium_framework(Path(raw)):
        result = True
    else:
        lowered = raw.casefold()
        result = any(
            token in lowered
            for token in ("chromium", "chrome", "helium", "brave", "arc.app", "edge", "vivaldi", "opera", "dia.app", "comet")
        )
    if start_us > 0:
        if len(_CHROMIUM_CACHE) >= 128:
            _CHROMIUM_CACHE.clear()
        _CHROMIUM_CACHE[key] = result
    return result


_AX_SUCCESS = 0
_AX_ATTRIBUTES = (
    "AXRole",
    "AXSubrole",
    "AXRoleDescription",
    "AXMain",
    "AXModal",
    "AXTitle",
    "AXDescription",
    "AXHelp",
    "AXIdentifier",
    "AXDOMIdentifier",
    "AXURL",
    "AXValue",
    "AXPlaceholderValue",
    "AXEnabled",
    "AXFocused",
    "AXSelected",
    "AXHidden",
    "AXPosition",
    "AXSize",
    "AXFrame",
    "AXChildren",
    "AXWindows",
)
_AX_SAFE_ATTRIBUTES = (
    "AXRole",
    "AXSubrole",
    "AXMain",
    "AXModal",
    "AXTitle",
    "AXDescription",
    "AXPlaceholderValue",
    "AXHelp",
    "AXIdentifier",
    "AXDOMIdentifier",
    "AXEnabled",
    "AXFocused",
    "AXSelected",
    "AXHidden",
    "AXFrame",
)
# What `MacOS.state` reads per control; no actions or settable probes,
# each of which would cost another round trip to the app.
_STATE_ATTRIBUTES = (
    "AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXIdentifier", "AXValue",
    "AXPlaceholderValue", "AXEnabled", "AXFocused", "AXSelected", "AXFrame",
)
# What a list names its parts in view by, for the files a picker lists.
_VISIBLE_PARTS = {"AXOutline": "AXVisibleRows", "AXTable": "AXVisibleRows", "AXList": "AXVisibleChildren"}
_AX_CROSS_APP_MESSAGING_TIMEOUT = 0.5
# How many apps a broad sweep asks at once whether they can answer
# Accessibility (`MacOS._silent_pids`): enough that the few that never
# answer cost one messaging timeout together instead of one each.
_AX_PROBE_WORKERS = 16
# A process younger than this with no window is presumed still launching,
# and a capture waits for its first window instead of failing at once.
_LAUNCH_GRACE_SECONDS = 5.0
_LAUNCH_WINDOW_TIMEOUT = 2.0
# How long `launch` waits for a started app's window, and starting an app a
# script addresses does when the script has no deadline of its own.
_LAUNCH_SECONDS = 15.0
# `wait_change` looks at a window this often, and a look counts as changed
# once about 64 square points of it moved in brightness -- one short word
# of body text; a blinking caret is about 20 -- or 2% of a watched region,
# whichever is less. A whole-window print keeps one pixel per 2 points.
_CHANGE_POLL_SECONDS = 0.05
_CHANGE_SETTLE_SECONDS = 0.15
_CHANGE_AREA = 64.0
_CHANGE_REGION_SHARE = 0.02
_CHANGE_BASELINE_SIZE = 640
_PRINT_POINTS_PER_PIXEL = 2.0
# What changed by itself between two pictures of a window with no input
# between them is left out of a wait in squares of 16 points, unless it
# covers more than a quarter of the window, or moved less than half of
# what counts as a change: a blinking caret moves about 20 square
# points, one tick of a 20-point seconds clock 20 to 79. Pictures under
# a second apart rarely span a tick, so an input that soon after a look
# keeps what was learned before instead of picturing the window again.
_STILL_CELL_POINTS = 16.0
_STILL_LEAST_SHARE = 0.5
_STILL_MOST = 0.25
_STILL_GAP_SECONDS = 1.0
_PRINT_MAX_WIDTH = 400
_AREA_SAMPLES = 32
# What `wait_change(by="ax")` compares: what an element says and its
# state, not where it sits.
_AX_LOOK_ATTRIBUTES = (
    "AXSubrole", "AXTitle", "AXDescription", "AXValue", "AXPlaceholderValue",
    "AXEnabled", "AXSelected",
)
_Look = TypeVar("_Look")
_AX_NODE_MAPPING = {
    "AXSubrole": "subrole",
    "AXMain": "main",
    "AXModal": "modal",
    "AXRoleDescription": "role_description",
    "AXTitle": "title",
    "AXDescription": "description",
    "AXHelp": "help",
    "AXIdentifier": "identifier",
    "AXDOMIdentifier": "dom_identifier",
    "AXURL": "url",
    "AXValue": "value",
    "AXPlaceholderValue": "placeholder",
    "AXEnabled": "enabled",
    "AXFocused": "focused",
    "AXSelected": "selected",
    "AXHidden": "hidden",
    "AXPosition": "position",
    "AXSize": "size",
    "AXFrame": "frame",
}
# The attributes a bounded walk's substring match reads, in the order it
# checks them (`MacOS._bounded_ax_search`).
_AX_MATCH_ATTRIBUTES = (
    "AXTitle",
    "AXDescription",
    "AXValue",
    "AXHelp",
    "AXIdentifier",
    "AXDOMIdentifier",
    "AXPlaceholderValue",
)
# What `_focus_sample` reads from the focused element, and the receipt
# name for each. Identity first, on its own: it decides whether the
# details may be read at all, so a secure field's value, length and
# selection are never requested, not merely dropped -- and an identity
# read that failed raises (see `_copy_attributes`), so it authorizes
# nothing either.
_FOCUS_IDENTITY_ATTRIBUTES = {
    "AXRole": "role",
    "AXSubrole": "subrole",
}
_FOCUS_DETAIL_ATTRIBUTES = {
    "AXTitle": "title",
    "AXDescription": "description",
    "AXPosition": "position",
    "AXSize": "size",
    "AXValue": "value",
    "AXSelectedTextRange": "selected_range",
    "AXNumberOfCharacters": "characters",
}
_SECURE_SUBROLE = "AXSecureTextField"
# The session names the process that turned on secure keyboard entry: a
# password field, or a prompt for one, has the keys of the person at this Mac,
# and while it is on no event tap sees a key, the watch's stop hotkey included.
_SECURE_INPUT = "kCGSSessionSecureInputPID"
# Apps whose text is a password, a PIN or an admin's credentials: macOS's own
# sign-in and authorization prompts and the password managers in common use.
# `type`, `key`, `set` with text and the `do` verbs on them refuse to send
# them any. `script` runs arbitrary code and is not covered.
_SECRET_KEEPERS = frozenset({
    "com.apple.SecurityAgent",
    "com.apple.LocalAuthentication.UIAgent",
    "com.apple.loginwindow",
    "com.apple.NetAuthAgent",
    "com.apple.security.Keychain-Circle-Notification",
    "com.apple.Passwords",
    "com.apple.keychainaccess",
    "com.1password.1password",
    "com.agilebits.onepassword7",
    "com.bitwarden.desktop",
    "com.lastpass.LastPass",
    "org.keepassxc.keepassxc",
})
_SENSITIVE_ATTRIBUTES = frozenset({"AXValue", "AXSelectedText", "AXSelectedTextRange", "AXNumberOfCharacters"})
_SETTABLE_CANDIDATES = ("AXValue", "AXFocused", "AXSelected")
_FOCUS_ATTRIBUTES = frozenset({"AXFocused", "AXMain", "AXFrontmost"})
_MENU_ROLES = frozenset({"AXMenuBarItem", "AXMenuButton", "AXPopUpButton"})
# Roles whose value is what they read as, and the fields whose value a person
# reads there too.
_VALUE_LABELLED = frozenset({"AXStaticText"})
_READABLE_FIELDS = frozenset({"AXTextField", "AXTextArea", "AXComboBox"})
_ACTION_ALIASES = {
    "press": "AXPress",
    "show menu": "AXShowMenu",
    "confirm": "AXConfirm",
    "cancel": "AXCancel",
    "increment": "AXIncrement",
    "decrement": "AXDecrement",
    "raise": "AXRaise",
}
_NOTIFICATION_CENTER = "com.apple.notificationcenterui"
_NOTIFICATION_SUBROLES = frozenset({"AXNotificationCenterBanner", "AXNotificationCenterAlert"})
_NOTIFICATION_TEXTS = ("title", "subtitle", "body")
_NOTIFICATION_BUTTON = "action_button"
_BUTTONS = {
    "left": (AS.kCGMouseButtonLeft if AS else 0),
    "right": (AS.kCGMouseButtonRight if AS else 1),
    "middle": (AS.kCGMouseButtonCenter if AS else 2),
}
_MOUSE_EVENTS = {
    "left": (
        AS.kCGEventLeftMouseDown if AS else 1,
        AS.kCGEventLeftMouseUp if AS else 2,
        AS.kCGEventLeftMouseDragged if AS else 6,
    ),
    "right": (
        AS.kCGEventRightMouseDown if AS else 3,
        AS.kCGEventRightMouseUp if AS else 4,
        AS.kCGEventRightMouseDragged if AS else 7,
    ),
    "middle": (
        AS.kCGEventOtherMouseDown if AS else 25,
        AS.kCGEventOtherMouseUp if AS else 26,
        AS.kCGEventOtherMouseDragged if AS else 27,
    ),
}
_MODIFIER_FLAGS = {
    "cmd": AS.kCGEventFlagMaskCommand if AS else 0,
    "command": AS.kCGEventFlagMaskCommand if AS else 0,
    "super": AS.kCGEventFlagMaskCommand if AS else 0,
    "ctrl": AS.kCGEventFlagMaskControl if AS else 0,
    "control": AS.kCGEventFlagMaskControl if AS else 0,
    "alt": AS.kCGEventFlagMaskAlternate if AS else 0,
    "option": AS.kCGEventFlagMaskAlternate if AS else 0,
    "shift": AS.kCGEventFlagMaskShift if AS else 0,
}
_MODIFIER_KEYCODES = {
    "cmd": 55,
    "command": 55,
    "super": 55,
    "shift": 56,
    "alt": 58,
    "option": 58,
    "ctrl": 59,
    "control": 59,
}
_AX_SEARCH_ROLES = {
    f"AX{name}SearchKey": f"AX{name}"
    for name in (
        "Button",
        "CheckBox",
        "ComboBox",
        "Image",
        "Link",
        "List",
        "Menu",
        "MenuItem",
        "RadioButton",
        "StaticText",
        "Table",
        "TextArea",
        "TextField",
    )
}
# The searches for menus or their items, which a closed menu holds too: a
# closed menu's command still answers a press.
_AX_MENU_SEARCH_KEYS = frozenset({"AXMenuSearchKey", "AXMenuItemSearchKey"})
# The role each role search key finds, the other way round, so a match's
# role names the search that finds it again (`MacOS._find_again`).
_SEARCH_KEY_OF_ROLE = {role: key for key, role in _AX_SEARCH_ROLES.items()}
# Apple's roles (AXRoleConstants.h) and WebKit's, each by its AX name, so
# `Accessibility._search_key` reads "pop up button" as "AXPopUpButton".
_AX_ROLES = tuple(
    f"AX{name}"
    for name in (
        "Application", "Browser", "BusyIndicator", "Button", "Cell", "CheckBox",
        "ColorWell", "Column", "ComboBox", "DateField", "DisclosureTriangle",
        "DockItem", "Drawer", "Grid", "Group", "GrowArea", "Handle", "Heading",
        "HelpTag", "Image", "Incrementor", "LayoutArea", "LayoutItem",
        "LevelIndicator", "Link", "List", "Matte", "Menu", "MenuBar", "MenuBarItem",
        "MenuButton", "MenuItem", "Outline", "Popover", "PopUpButton",
        "ProgressIndicator", "RadioButton", "RadioGroup", "RelevanceIndicator",
        "Row", "Ruler", "RulerMarker", "ScrollArea", "ScrollBar", "Sheet", "Slider",
        "SplitGroup", "Splitter", "StaticText", "TabGroup", "Table", "TextArea",
        "TextField", "TimeField", "Toolbar", "ValueIndicator", "WebArea", "Window",
    )
)


def _role_filter(search_key: str) -> str | None:
    """The AX role a search's matches must carry when ``search_key`` names
    a role, not one of Apple's search keys, which all end in "SearchKey".
    Apple has keys for 13 roles only, so a search for any other role --
    "AXWindow", "AXPopUpButton", "AXRow" -- asks the app for every kind of
    element and keeps those of that role."""
    return None if search_key.endswith("SearchKey") else search_key


def _action_name(action: str) -> str:
    """The name ``action`` goes by: an app's own action reads
    "Name:Close\\nTarget:0x0\\nSelector:(null)" and goes by "Close"."""
    return action.removeprefix("Name:").partition("\n")[0] if action.startswith("Name:") else action


def _button_name(title: object, description: object) -> str:
    """What a notification's button is called: its title, else its
    description, as agent-desktop names it."""
    return next((name for name in (title, description) if isinstance(name, str) and name), "")


def _notification_texts(
    description: str, children: Sequence[Mapping[str, object]]
) -> tuple[str | None, dict[str, str]]:
    """The app that sent a notification and its texts by part. Its
    ``description`` reads "<app>, <title>, <subtitle>, <body>", so the app
    is what comes before the first of its text ``children`` that the
    description names. A text without a ``title``, ``subtitle``, or
    ``body`` identifier is read as agent-desktop reads one: that first
    text is the title and the rest of the description the body, or with
    nothing after it, the app shows as the title and the text is the body.
    """
    shown = [
        (child.get("identifier"), value)
        for child in children
        if child.get("role") == "AXStaticText" and isinstance(value := child.get("value"), str)
    ]
    texts = {part: value for part, value in shown if isinstance(part, str) and part in _NOTIFICATION_TEXTS}
    named = sorted((start, value) for _, value in shown if (start := description.find(f", {value}")) > 0)
    if not named:
        return None, texts
    start, first = named[0]
    app = description[:start]
    if not texts:
        rest = description[start + len(first) + 2:].removeprefix(", ")
        texts = {"title": first, "body": rest} if rest else {"title": app, "body": first}
    return app, texts


def _of_role(matches: SearchMatches, role: str, limit: int) -> SearchMatches:
    """``matches`` cut to those of ``role``, at most ``limit`` of them
    unless ``limit`` is negative."""
    kept = [match for match in matches if match.get("role") == role]
    cut = 0 <= limit < len(kept)
    return SearchMatches(
        kept[:limit] if cut else kept,
        complete=matches.complete and not cut,
        visited=matches.visited,
    )


def _on_screen_only(visible_only: bool, search_key: str) -> bool:
    """Whether a search looks only at what is on screen: ``visible_only``,
    and not a search for menus or their items (`_AX_MENU_SEARCH_KEYS`)."""
    return visible_only and search_key not in _AX_MENU_SEARCH_KEYS


def _in_closed_menus(matches: SearchMatches, search_key: str) -> SearchMatches:
    """``matches`` with each one a closed menu holds marked
    ``in_closed_menu``: a search for menus or their items reaches closed
    menus too, whose items AppKit keeps at zero size, and such an item
    answers a press but cannot take a click."""
    if search_key in _AX_MENU_SEARCH_KEYS:
        for match in matches:
            frame = match.get("frame")
            if isinstance(frame, Mapping) and frame.get("width") == 0 and frame.get("height") == 0:
                match["in_closed_menu"] = True
    return matches


# Where a menu path's first step is looked for, by the bar it starts in.
_MENU_BAR_PLACES = {"AXMenuBar": "in its menu bar", "AXExtrasMenuBar": "among its status items"}


def _menu_label(text: str) -> str:
    """``text`` as a menu path step compares it: case and runs of spaces
    ignored, and "..." read as the "…" menus use."""
    return " ".join(text.replace("...", "…").split()).casefold()


# The title bar button `mac.do.window` presses for each action.
_WINDOW_BUTTONS = {"close": "AXCloseButton", "minimize": "AXMinimizeButton", "zoom": "AXZoomButton"}

# What `MacOS.menus` reads of each item, in one batch.
_MENU_LISTING_ATTRIBUTES = (
    "AXTitle", "AXDescription", "AXEnabled", "AXMenuItemMarkChar",
    "AXMenuItemCmdChar", "AXMenuItemCmdModifiers", "AXChildren",
)
# AXMenuItemCmdModifiers' bits, as `key` names them; Command is held
# unless the 8 bit says it is not.
_MENU_MODIFIER_BITS = ((4, "ctrl"), (2, "alt"), (1, "shift"))


def _menu_shortcut(character: object, modifiers: object) -> str | None:
    """A menu item's keyboard shortcut in `MacOS.key`'s syntax, such as
    ``"cmd+shift+n"``; None for an item without one, or one on a key
    with no character to name it by."""
    if not isinstance(character, str) or len(character) != 1:
        return None
    if character.isspace() or not character.isprintable():
        return None
    bits = modifiers if isinstance(modifiers, int) else 0
    if _key_code(character) is None:
        return None
    names = [name for bit, name in _MENU_MODIFIER_BITS if bits & bit]
    if not bits & 8:
        names.append("cmd")
    return "+".join((*names, character.casefold()))


# The apps an AppleScript or JavaScript for Automation source addresses, by
# name or bundle ID: AppleScript starts each that is not running when the
# script first sends it an event.
_SCRIPT_APPS = re.compile(
    r'\b(?:tell|activate|launch|run|reopen)\s+app(?:lication)?\s+(?:id\s+)?"([^"]+)"'
    r'|\bApplication\(\s*["\']([^"\']+)["\']\s*\)',
    re.IGNORECASE,
)
# A script command that brings an app forward.
_SCRIPT_FORWARD = re.compile(
    r"\bactivate\b|\breopen\b|\bset\s+(?:the\s+)?frontmost\b|\.frontmost\s*=\s*true", re.IGNORECASE
)
# A shell `open` that starts an app by name, bundle ID or bundle path, which
# no door sees.
_SHELL_OPEN_APP = re.compile(r"""(?<![\w.])open\s+(?:-\w+\s+)*(?:-[ab]\b|'[^']*\.app\b|\\?"[^"\\]*\.app\b|[^\s"';]*\.app\b)""")


def _menu_miss(
    pid: int, before: Sequence[str | None], step: str | None, found: int, bar: str
) -> str:
    """Why a menu path stops at ``step``, which ``found`` items answer
    after the steps ``before``."""
    if step is None:
        return (
            f"Process {pid} has {found} status items, not one; "
            "with several, name= picks one by its title or description"
        )
    place = (
        f"under {' > '.join(name or 'its status item' for name in before)}"
        if before else _MENU_BAR_PLACES[bar]
    )
    return (
        f"Process {pid} has {found} items named {step!r} {place}; "
        "a menu path needs exactly one at each step"
    )


_KEYCODES = {
    "a": 0,
    "s": 1,
    "d": 2,
    "f": 3,
    "h": 4,
    "g": 5,
    "z": 6,
    "x": 7,
    "c": 8,
    "v": 9,
    "b": 11,
    "q": 12,
    "w": 13,
    "e": 14,
    "r": 15,
    "y": 16,
    "t": 17,
    "1": 18,
    "2": 19,
    "3": 20,
    "4": 21,
    "6": 22,
    "5": 23,
    "=": 24,
    "9": 25,
    "7": 26,
    "-": 27,
    "8": 28,
    "0": 29,
    "]": 30,
    "o": 31,
    "u": 32,
    "[": 33,
    "i": 34,
    "p": 35,
    "return": 36,
    "enter": 36,
    "l": 37,
    "j": 38,
    "'": 39,
    "k": 40,
    ";": 41,
    "\\": 42,
    ",": 43,
    "/": 44,
    "n": 45,
    "m": 46,
    ".": 47,
    "tab": 48,
    "space": 49,
    "`": 50,
    "backspace": 51,
    "delete": 51,
    "escape": 53,
    "esc": 53,
    "home": 115,
    "pageup": 116,
    "page_up": 116,
    "forward_delete": 117,
    "end": 119,
    "pagedown": 121,
    "page_down": 121,
    "left": 123,
    "right": 124,
    "down": 125,
    "up": 126,
    "minus": 27,
    "slash": 44,
    "forwarddelete": 117,
    # kVK_F1 to kVK_F20, from HIToolbox's Events.h.
    "f1": 122,
    "f2": 120,
    "f3": 99,
    "f4": 118,
    "f5": 96,
    "f6": 97,
    "f7": 98,
    "f8": 100,
    "f9": 101,
    "f10": 109,
    "f11": 103,
    "f12": 111,
    "f13": 105,
    "f14": 107,
    "f15": 113,
    "f16": 106,
    "f17": 64,
    "f18": 79,
    "f19": 80,
    "f20": 90,
}
_SHIFTED_CHARACTERS = dict(
    zip('~!@#$%^&*()_+{}|:"<>?', "`1234567890-=[]\\;',./", strict=True)
)
# Characters `type` sends by key name rather than by character: a space
# so the keycode is right, and the three that must always arrive as a
# key press, never inside a packed run of text.
_KEY_NAMES = {" ": "space", "\n": "return", "\r": "return", "\t": "tab"}
_KEY_ONLY_CHARACTERS = frozenset("\n\r\t")
# The most UTF-16 units one packed key event carries: 20 landed exactly
# in every app measured, and larger payloads were not measured.
_TYPE_CHUNK_UNITS = 20
# macOS has no gesture past a triple click.
_MAX_CLICKS = 3
# Raw input to an app another call is sending input to waits until that
# call's input ends, however long it runs: input to one app never mixes,
# and none is refused while another call's runs.
_INPUT_WAIT: float | None = None
# An element click reads the frame again a display frame later and goes
# only once two readings agree, waiting at most this long for a target
# still sliding into place.
_FRAME_SECONDS = 1 / 60
_STILL_SECONDS = 0.5
# How long a scroll's result watches its scroll bars, a display frame
# apart, for them to move. A posted input's effect on focus showed within
# 62ms in 360 trials (`ops._FOCUS_WATCH_SECONDS`), so bars still unmoved
# after this are reported unmoved; scroll bars themselves were not timed.
_SCROLL_WATCH_SECONDS = 0.1
# How long a window given an app's key window waits to show it, with a
# focused control, before the records go again: LibreOffice took 0.36s.
_KEY_WINDOW_SECONDS = 0.4
# An element frame narrower or shorter than this shows only a sliver of a
# control scrolled almost out of view (1 point in Chromium), whose center
# may lie on its neighbour: a click scrolls it into view first.
_SLIVER_POINTS = 4.0
# How long a click waits before asking accessibility again what lies at an
# element's center when the first answer named something else.
_HIT_AGAIN_SECONDS = 0.1
# An input that would take the focus or the keys of the person at this
# Mac waits for a pause this long in their input, and at most this long.
_PERSON_PAUSE_SECONDS = 0.45
_PERSON_WAIT_SECONDS = 2.5


def _event_source(state: int) -> object:
    """A Core Graphics event source with ``state`` that never quiets the
    person's own input. A fresh source suppresses the user's hardware
    input for 250 ms after every posted event; nothing here needs that
    quiet window, and a typing loop would turn it into a stuck keyboard,
    so every local event goes through in both states."""
    source = AS.CGEventSourceCreate(state)
    if source is None:
        raise MacOSError("Could not create a Core Graphics event source", code=ErrorCode.AX_ERROR)
    AS.CGEventSourceSetLocalEventsSuppressionInterval(source, 0.0)
    for suppression in (
        AS.kCGEventSuppressionStateRemoteMouseDrag,
        AS.kCGEventSuppressionStateSuppressionInterval,
    ):
        AS.CGEventSourceSetLocalEventsFilterDuringSuppressionState(
            source, AS.kCGEventFilterMaskPermitAllEvents, suppression
        )
    return source


def _gesture() -> int:
    """The number every event of one gesture carries (`_CG_EVENT_GESTURE`); never 0."""
    return time.monotonic_ns() % 0x7FFFFFFF or 1


def _secure_input_holder() -> int | None:
    holder = (AS.CGSessionCopyCurrentDictionary() or {}).get(_SECURE_INPUT)
    return None if holder is None else int(holder)


_SECRET_INPUT_ALLOWANCE = "allow-secret-input"


def _secret_input_allowance() -> Path:
    return config_dir() / _SECRET_INPUT_ALLOWANCE


def secret_input_allowed() -> bool:
    """Whether the owner has allowed text to go to a password manager or a
    password field: the allowance file holds the epoch second it ends."""
    try:
        return time.time() < float(_secret_input_allowance().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False


def allow_secret_input(minutes: float | None) -> dict[str, object]:
    """Allow secret input for ``minutes`` from now, or end the allowance when
    ``minutes`` is None. Run only on the owner's explicit word."""
    path = _secret_input_allowance()
    if minutes is None:
        path.unlink(missing_ok=True)
        return {"allowed": False}
    until = time.time() + minutes * 60
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{until}\n", encoding="utf-8")
    return {"allowed": True, "until_epoch": until}


def _character_key(character: str) -> tuple[int, int]:
    """The keycode and modifier flags one typed ``character`` rides on."""
    base = _SHIFTED_CHARACTERS.get(character, _KEY_NAMES.get(character, character.casefold()))
    flags = (
        AS.kCGEventFlagMaskShift
        if character.isupper() or character in _SHIFTED_CHARACTERS
        else 0
    )
    return _KEYCODES.get(base, 0), flags


# agent-display's folder, and in it the agent screen companion's folder of
# wake marks. The account's own home, as both read it, whatever HOME says.
_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
_AGENT_DISPLAY = _HOME / ".agent-display"
_ACTING = _AGENT_DISPLAY / "acting"


def _door() -> bool:
    """Whether this Mac keeps the agents' screen, agent-display's
    ``Agents`` display. There agents start apps only through
    ``agent-display launch``, which starts one in the background with its
    windows on that screen and claims it for the agent session that asked,
    and they bring forward or hand files only to apps it claimed: any other
    app is the person's, on his screen."""
    return (_AGENT_DISPLAY / "displays" / "Agents.json").is_file()


def _claimed_for_agents(pid: int) -> bool:
    """Whether agent-display's claims file holds ``pid``: one line per app,
    ``pid start owners launched wholeApp windows``, ``start`` in
    microseconds, so a later process given the same pid is not taken for it."""
    try:
        lines = (_AGENT_DISPLAY / "claims").read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        fields = line.split()
        if len(fields) == 6 and fields[0] == str(pid):
            try:
                return int(fields[1]) == _process_start_us(pid)
            except (MacOSError, ValueError):
                return False
    return False


def _has_windows(bundle: Path) -> bool:
    """Whether the app at ``bundle`` is one that opens windows as it starts:
    neither background-only nor a menu bar app (``LSUIElement``)."""
    import plistlib

    try:
        info = plistlib.loads((bundle / "Contents" / "Info.plist").read_bytes())
    except (OSError, plistlib.InvalidFileException):
        return True
    return not any(info.get(key) in (True, 1, "1", "YES", "true") for key in ("LSUIElement", "LSBackgroundOnly"))


def _resume(pid: int, acting: Path = _ACTING) -> None:
    """Wake ``pid`` if the agent screen companion paused it (SIGSTOP) to
    save battery: a stopped app neither answers accessibility nor takes
    input. SIGCONT does nothing to a running process. The mark touched
    first in ``acting``, the folder the companion keeps, tells it an agent
    is about to act on ``pid``, so a pause it takes meanwhile undoes
    itself; without that folder no companion pauses."""
    start_us = _safe_start_us(pid) if acting == _ACTING else 0
    now = time.monotonic()
    key = (pid, start_us)
    cached = _RESUME_CACHE.get(key)
    if start_us > 0 and cached is not None and (now - cached) < 1.5:
        return
    if acting.is_dir():
        with suppress(OSError):
            fd = os.open(acting / str(pid), os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
            try:
                os.utime(fd)
            finally:
                os.close(fd)
    with suppress(OSError):
        os.kill(pid, signal.SIGCONT)
    if start_us > 0:
        if len(_RESUME_CACHE) >= 128:
            _RESUME_CACHE.clear()
        _RESUME_CACHE[key] = now


def _typing_chunks(text: str, *, packed: bool) -> Iterator[str]:
    """The strings each key event of `MacOS.type` carries, in order.

    A `_KEY_ONLY_CHARACTERS` member always travels alone; unpacked, so
    does every other character. Packed, the rest group into runs of at
    most `_TYPE_CHUNK_UNITS` UTF-16 units, split only between code
    points so a surrogate pair never straddles two events.
    """
    run: list[str] = []
    units = 0
    for character in text:
        if not packed or character in _KEY_ONLY_CHARACTERS:
            if run:
                yield "".join(run)
                run, units = [], 0
            yield character
            continue
        width = 2 if ord(character) > 0xFFFF else 1
        if units + width > _TYPE_CHUNK_UNITS:
            yield "".join(run)
            run, units = [], 0
        run.append(character)
        units += width
    if run:
        yield "".join(run)


def _key_code(name: str) -> tuple[int, bool] | None:
    """The keycode key name ``name`` presses, and whether Shift goes with
    it: a `_KEYCODES` name, spelled with ``-`` or ``_`` between its words
    or with neither (``page-down``, ``forward_delete``), or a character
    typed with Shift (``?`` is Shift and ``/``). None for any other."""
    folded = name.casefold()
    for spelling in (folded, folded.replace("-", "_"), folded.replace("-", "").replace("_", "")):
        if spelling in _KEYCODES:
            return _KEYCODES[spelling], False
    if folded in _SHIFTED_CHARACTERS:
        return _KEYCODES[_SHIFTED_CHARACTERS[folded]], True
    return None


# A leading modifier and the ``+`` or ``-`` after it, with a key still to come.
_KEY_MODIFIER = re.compile(r"([A-Za-z]+)[+-](?=.)")


def _split_key(key: str) -> tuple[list[str], str]:
    """``key``'s modifiers, in order, and the key they hold. Only a
    modifier name followed by ``+`` or ``-`` is split off, so the key
    itself may be ``-``, ``+`` or ``page-down``: ``cmd+-``, ``cmd--``
    and ``cmd+shift+page-down`` all hold their last part."""
    modifiers: list[str] = []
    rest = key
    while (found := _KEY_MODIFIER.match(rest)) and found[1].casefold() in _MODIFIER_KEYCODES:
        modifiers.append(found[1].casefold())
        rest = rest[found.end():]
    return modifiers, rest


def _parse_key(key: str) -> tuple[int, tuple[tuple[int, int], ...]]:
    """The keycode ``key`` presses and the modifiers held around it, each
    as its own keycode and flag, Shift added for a shifted character.
    The one parser of key names: `_menu_shortcut` lists only shortcuts
    it accepts."""
    if not key:
        raise MacOSError(
            "Key must not be empty",
            code=ErrorCode.BAD_REQUEST,
            details={"parameter": "key"},
        )
    modifiers, base = _split_key(key)
    code = _key_code(base)
    if code is None:
        head, plus, _ = base.partition("+")
        if plus and head and _key_code(head) is None and head.casefold() not in _MODIFIER_KEYCODES:
            raise MacOSError(
                f"Unsupported modifier {head!r}",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "modifier", "value": head},
            )
        raise MacOSError(
            f"Unsupported key {base!r}; use mac.type() for arbitrary text",
            code=ErrorCode.BAD_REQUEST,
            details={"parameter": "key", "value": base},
        )
    keycode, shifted = code
    if shifted:
        modifiers.append("shift")

    parsed_modifiers: list[tuple[int, int]] = []
    seen_keycodes: set[int] = set()
    for modifier in modifiers:
        modifier_keycode = _MODIFIER_KEYCODES[modifier]
        if modifier_keycode not in seen_keycodes:
            seen_keycodes.add(modifier_keycode)
            parsed_modifiers.append((modifier_keycode, _MODIFIER_FLAGS[modifier]))
    return keycode, tuple(parsed_modifiers)


def _require_macos() -> None:
    if AS is None or NSWorkspace is None:
        raise MacOSError(
            "macOS ApplicationServices bindings are unavailable. Run on macOS "
            "after installing project dependencies with `uv sync`.",
            code=ErrorCode.AX_ERROR,
        ) from _IMPORT_ERROR


def _one_line(value: str) -> str:
    return value.replace("\n", "\\n")


# What the AXError codes agents meet mean, so an error says what happened
# instead of only a number. Apple's `AXError.h`, in words.
_AX_ERROR_MEANINGS = {
    -25202: "the element is gone, or scrolled out of a list that keeps only what it shows; scroll, then query it again",
    -25204: "the app did not answer in time",
    -25205: "the element has no such attribute",
    -25206: "the element does not support that action",
    -25208: "the app does not implement Accessibility",
    -25211: "Accessibility is off for this process, or the app refuses it",
    -25212: "the attribute has no value",
}


def _ax_error(
    operation: str, error: int, *, hint: str | None = None, **details: object
) -> MacOSError:
    meaning = _AX_ERROR_MEANINGS.get(int(error))
    message = f"{operation} failed with AXError {error}"
    if meaning is not None:
        message += f" ({meaning})"
    if hint is not None:
        message += f"; {hint}"
    return MacOSError(
        message,
        code=ErrorCode.AX_ERROR,
        details={"ax_error": int(error), "operation": operation, **details},
    )


def _ax_absent(error: int) -> bool:
    """Whether ``error`` is AX reporting that an attribute has nothing to
    say -- the element has no such attribute, or it has no value right
    now -- as opposed to a read that failed: the app did not answer, the
    element is gone, the API is off. A lossy read treats both as absent;
    a checked one (`MacOS._copy_attribute`) only the first."""
    return error in (AS.kAXErrorNoValue, AS.kAXErrorAttributeUnsupported)


def _hides_match(error: int) -> bool:
    """Whether a read that failed with ``error`` can hide a search match.

    kAXErrorFailure is the app answering that it cannot produce the value
    -- the Dock for an item's description, Ghostty for a radio button's.
    No read ever returns that value, so no search can match on it, and a
    search that met the failure still saw everything it could. Every other
    failure (the app did not answer, the element went away mid-read) may
    hide a match.
    """
    return error != AS.kAXErrorFailure


def _secure(identity: Mapping[str, object]) -> bool:
    """Whether the element whose role and subrole read as ``identity`` is
    a secure text field, whose value, length and selection are never read."""
    return _SECURE_SUBROLE in (identity.get("AXRole"), identity.get("AXSubrole"))


def _guarded_reads(names: Iterable[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``names`` split into the two reads `MacOS._read_guarded` makes:
    every name that is not sensitive, with the role and subrole when one
    is, then the sensitive ones."""
    names = tuple(dict.fromkeys(names))
    sensitive = tuple(name for name in names if name in _SENSITIVE_ATTRIBUTES)
    first = (
        *(name for name in names if name not in _SENSITIVE_ATTRIBUTES),
        *(_FOCUS_IDENTITY_ATTRIBUTES if sensitive else ()),
    )
    return tuple(dict.fromkeys(first)), sensitive


class _AttributeValues(dict[str, Any | None]):
    """Best-effort attribute values without treating failed reads as absence.

    ``failures`` maps each attribute whose read failed -- as opposed to one
    the element lacks or has no value for (`_ax_absent`) -- to its AXError.
    """

    __slots__ = ("failures",)

    def __init__(
        self,
        values: Iterable[tuple[str, Any | None]] = (),
        *,
        failures: Iterable[tuple[str, int]] = (),
    ) -> None:
        super().__init__(values)
        self.failures = dict(failures)

    @property
    def complete(self) -> bool:
        """Every read succeeded or found the attribute absent."""
        return not self.failures

    @property
    def conclusive(self) -> bool:
        """No failed read can hide a search match (`_hides_match`)."""
        return not any(_hides_match(error) for error in self.failures.values())


class SearchMatches(list[dict[str, JSONValue]]):
    """The matches of one AX search, plus whether they are all of them.

    ``complete`` is True when no limit or failed read left part of the
    searched scope unexamined. ``visited`` counts the candidates returned
    by an app's optimized search, or nodes visited by the bounded walk.
    Exact waits require completeness before accepting one match;
    disappearance waits require it before accepting an empty search.
    """

    __slots__ = ("complete", "partial", "pid", "unanswered", "visited")

    def __init__(
        self,
        matches: Iterable[dict[str, JSONValue]] = (),
        *,
        complete: bool,
        visited: int,
    ) -> None:
        super().__init__(matches)
        self.complete = complete
        self.visited = visited
        # A cross-app sweep's gaps: the apps it searched only in part, by
        # name, and how many apps did not answer at all.
        self.partial: list[str] = []
        self.unanswered = 0
        # The process one app's search ran in, which a wait watches for
        # changes between searches (`AppChanges`).
        self.pid: int | None = None


class _OwnedMatch(dict[str, JSONValue]):
    """One match as a search hands it out: a plain mapping that also
    knows the `MacOS` whose element index it carries, since every
    instance numbers its elements from zero."""

    __slots__ = ("owner",)

    def __init__(self, match: Mapping[str, JSONValue], owner: object) -> None:
        super().__init__(match)
        self.owner = owner


# An element: an index this run's last search or snapshot handed out, or
# a match a search returned, in this run or an earlier one, which
# `MacOS._find_again` finds again by its pid, role, labels, and frame.
ElementRef = int | Mapping[str, JSONValue]


def _with_pid(matches: SearchMatches, pid: int | None, owner: object) -> SearchMatches:
    """``matches``, each naming the process its one searched app runs as,
    so that a later run can find it again (`MacOS._find_again`), and
    marked as ``owner``'s, whose element indices they carry."""
    if pid is not None:
        for match in matches:
            match["pid"] = pid
    matches[:] = [_OwnedMatch(match, owner) for match in matches]
    matches.pid = pid
    return matches


def _search_gaps(matches: SearchMatches, max_nodes: int | None) -> tuple[str, dict[str, JSONValue]]:
    """What an incomplete search left out, for a timeout to say: the apps
    a sweep searched only in part, the apps that did not answer, or the
    node budget that cut one app's walk short."""
    note = ""
    if matches.partial:
        note += (
            f"; searched only in part: {', '.join(matches.partial)}"
            + " (pass app= to search one of them alone"
            + (", or a larger max_nodes)" if max_nodes is not None else ")")
        )
    elif not matches.unanswered and max_nodes is not None and matches.visited >= max_nodes:
        note += f"; the search stopped at max_nodes={max_nodes}, so pass a larger max_nodes"
    if matches.unanswered:
        apps = "1 app" if matches.unanswered == 1 else f"{matches.unanswered} apps"
        note += f"; {apps} did not answer"
    return note, {
        "complete": False,
        "visited": matches.visited,
        "max_nodes": max_nodes,
        "partial": list(matches.partial),
        "unanswered": matches.unanswered,
    }


def _did_not_answer(exc: MacOSError) -> bool:
    """Whether a search failed only because its app did not answer in time
    (AXError -25204). An app still launching or busy answers nothing for a
    while -- Secretive and Activity Monitor for over a second after
    ``open -a`` -- so a wait polls on (`_unanswered_search`)."""
    return exc.details.get("ax_error") == AS.kAXErrorCannotComplete


def _wait_query(
    *,
    app: str | int | None,
    search_key: str,
    text: str | None,
    title: str | None,
    identifier: str | None,
    description: str | None,
    visible_only: bool,
) -> dict[str, JSONValue]:
    """What a wait looked for, as its timeout reports it."""
    role = _role_filter(search_key) or _AX_SEARCH_ROLES.get(search_key)
    fields: dict[str, JSONValue] = {
        "text": text,
        "role": role,
        "search_key": None if role or search_key == "AXAnyTypeSearchKey" else search_key,
        "title": title,
        "identifier": identifier,
        "description": description,
        "app": app if isinstance(app, (str, int)) else None,
    }
    return {name: value for name, value in fields.items() if value is not None} | {
        "visible_only": visible_only
    }


def _clue_summary(match: Mapping[str, JSONValue], sought: str) -> str:
    """One match a timeout names as a clue: its role, label -- or the text
    ``sought`` that it matched -- and place."""
    label = next(
        (match[field] for field in ("title", "description")
         if isinstance(match.get(field), str) and match[field]),
        sought,
    )
    frame = match.get("frame")
    at = f" at ({frame['x']:g}, {frame['y']:g})" if isinstance(frame, Mapping) else ""
    return f"{match.get('role')} {label!r}{at}"


def _unanswered_search() -> SearchMatches:
    """The poll a wait records for a search its app did not answer: one
    that found nothing and saw nothing, its one app unanswered."""
    matches = SearchMatches(complete=False, visited=0)
    matches.unanswered = 1
    return matches


def _no_window_error(
    info: Mapping[str, object],
    *,
    timeout: float | None = None,
    surfaces: Sequence[int] = (),
    menu_bar: bool = False,
) -> MacOSError:
    """A running app with no window to capture, and the call that opens
    one. An app such as Secretive keeps running with no window until its
    Dock icon is clicked; AppleScript's ``reopen`` is that click, and
    TextEdit answered it without coming forward. An app that shows only
    a panel or prompt off the normal layer names those by window id. A
    ``menu_bar`` app (accessory, no Dock icon) opens from its status
    item instead."""
    target = (
        f'id "{info["bundle_id"]}"' if info.get("bundle_id") else f'"{info["name"]}"'
    )
    if surfaces:
        return MacOSError(
            f"{info['name']} has no normal window but shows "
            f"{len(surfaces)} other surface(s), such as a panel or prompt: "
            f"mac.see(window_id={surfaces[0]}) captures one, and "
            f"mac.windows({info['pid']}, all_layers=True) lists them",
            code=ErrorCode.ELEMENT_UNKNOWN,
            details={"app": info, "window_ids": list(surfaces)},
        )
    state = (
        "has no open windows"
        if timeout is None
        else f"showed no window within {timeout:g}s"
    )
    if menu_bar:
        return MacOSError(
            f"{info['name']} is a menu bar app and {state}; "
            f"mac.do.status_item(app={info['pid']}) opens its menu in the menu bar, "
            "and mac.launch(..., window=False) starts one without waiting for a window",
            code=ErrorCode.ELEMENT_UNKNOWN if timeout is None else ErrorCode.TIMEOUT,
            details={"app": info, "menu_bar": True, "timeout": timeout},
        )
    return MacOSError(
        f"{info['name']} is running but {state}; "
        f"mac.script('tell application {target} to reopen') asks it to open "
        "its window, as clicking its Dock icon would",
        code=ErrorCode.ELEMENT_UNKNOWN if timeout is None else ErrorCode.TIMEOUT,
        details={"app": info} if timeout is None else {"app": info, "timeout": timeout},
    )


def _png_output(path: str | Path | None, *, fmt: str | None = None) -> Path:
    """Where `see` writes its image: ``path``, or a fresh temporary file."""
    if path is None:
        suffix = ".png"
        if fmt is not None and fmt.lower() != "png":
            from .capture import preferred_lossy_uti

            _, _, lossy_suffix = preferred_lossy_uti()
            suffix = ".jpg" if fmt.lower() in ("jpg", "jpeg") else lossy_suffix
        with tempfile.NamedTemporaryFile(
            prefix="macos-harness-", suffix=suffix, delete=False
        ) as handle:
            return Path(handle.name)
    output = Path(path).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    return output


# What `see` records beside each PNG, so a later run can map that
# image's pixels to the screen and check its window has not moved.
_CAPTURE_RECORD_KEYS = (
    "app", "pid", "window_id", "bounds", "width", "height", "scale_x", "scale_y",
    "captured_at",
)


def _record_path(png: str | Path) -> Path:
    """The capture record of the PNG ``png``: beside it, ``.json`` appended."""
    return Path(f"{Path(png).expanduser().resolve()}.json")


def _capture_record(png: str | Path) -> dict[str, JSONValue]:
    """The screenshot `see` recorded beside ``png``, in this run or an
    earlier one, as `_screen_point` maps coordinates through it."""
    try:
        record = json.loads(_record_path(png).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = None
    if not isinstance(record, dict) or not record.keys() >= set(_CAPTURE_RECORD_KEYS):
        raise MacOSError(
            f"{png} has no capture record beside it; pass a PNG that mac.see() "
            "wrote, or see again",
            code=ErrorCode.BAD_REQUEST,
            details={"parameter": "screenshot", "value": str(png)},
        )
    return record


class _ExactSelector(NamedTuple):
    """The exact-equality half of a search: each field that is set must
    equal the element's attribute of the same name, character for
    character. Substring ``text`` narrows the candidates; this decides
    them."""

    title: str | None
    identifier: str | None
    description: str | None

    @classmethod
    def parse(
        cls, *, title: str | None, identifier: str | None, description: str | None
    ) -> _ExactSelector:
        validate_exact_selectors(
            title=title, identifier=identifier, description=description
        )
        return cls(title, identifier, description)

    @property
    def active(self) -> bool:
        return any(value is not None for value in self)

    @property
    def attributes(self) -> tuple[str, ...]:
        """The AX attributes a candidate must be read for before `matches`
        can judge it."""
        return tuple(
            source
            for source, target in _EXACT_ATTRIBUTES.items()
            if getattr(self, target) is not None
        )

    def matches(self, fields: Mapping[str, JSONValue]) -> bool:
        """Whether ``fields`` -- wire-named, as `_describe_element` builds
        them -- carries every set selector's value exactly."""
        return all(
            value is None or fields.get(name) == value
            for name, value in zip(self._fields, self, strict=True)
        )


_EXACT_ATTRIBUTES = {
    "AXTitle": "title",
    "AXIdentifier": "identifier",
    "AXDescription": "description",
}


class _NonFiniteValue(MacOSError):
    """An AX value that read as NaN or infinity, which JSON cannot carry."""


class _TreeSnapshot(NamedTuple):
    """Visited nodes and the limits or failed reads that left gaps."""

    nodes: list[dict[str, JSONValue]]
    node_cut: bool
    depth_cut: bool
    read_cut: bool
    # The first read that cut the walk: its depth, attribute, and AXError.
    read_failure: dict[str, JSONValue] | None = None
    # The nodes, by place in ``nodes``, whose children did not read, so a
    # subtree may be missing under each.
    unread: tuple[int, ...] = ()


_BACKENDS = ("python", "native", "auto")


def _resolve_backend(backend: str | None) -> str:
    """Resolve python/native/auto from an explicit value or MACOS_HARNESS_BACKEND."""
    if backend is None:
        backend = os.environ.get("MACOS_HARNESS_BACKEND", "python")
    normalized = str(backend).strip().casefold() or "python"
    if normalized not in _BACKENDS:
        raise MacOSError(
            f"Unknown backend {normalized!r}; choose one of: {', '.join(_BACKENDS)}",
            code=ErrorCode.BAD_REQUEST,
            details={"parameter": "backend", "value": normalized},
        )
    return normalized


def _split_scroll_delta(delta: int, maximum: int) -> list[int]:
    """Split a wheel delta into small exact steps accepted reliably by apps."""
    if maximum <= 0:
        raise ValueError("maximum must be positive")
    remaining = int(delta)
    steps: list[int] = []
    while remaining:
        step = max(-maximum, min(maximum, remaining))
        steps.append(step)
        remaining -= step
    return steps or [0]


class _Unresolved:
    """Sentinel type for ``MacOS._resolved_native_client``: its one
    instance below marks "no cached client, error, or fallback yet" --
    distinct from an ``auto`` backend's already-resolved ``None``.
    """

    __slots__ = ()


#: The single ``_Unresolved`` instance ever constructed.
_UNRESOLVED = _Unresolved()


def _finalize_native_session(
    session_box: list[Any | None], overlay: LivePointerOverlay
) -> None:
    """Finalize this instance's private agent and disposable pointer child.

    The callback keeps only the session box and the separately owned pointer,
    never a bound method or closure over ``MacOS`` itself. Neither resource
    refers back to the instance, so the finalizer cannot keep it alive.
    ``MacOS.close()``
    calls this same finalizer directly (idempotent: a finalizer only ever
    fires once), and it also runs automatically once the owning instance
    is unreachable or the interpreter exits, even if ``close()`` was
    never called at all.
    """
    session, session_box[0] = session_box[0], None
    try:
        if session is not None:
            session.close()
    finally:
        overlay.close()


#: Every ``MacOS`` instance that might still hold a live native-agent
#: finalizer, tracked weakly so this registry never keeps an instance (or
#: anything it in turn keeps alive) reachable a moment longer than it
#: otherwise would be. Exists solely so a ``fork()`` elsewhere in the
#: embedding process can disarm every copied instance's finalizer before
#: any of the child's own code resumes -- see
#: ``_disarm_inherited_native_state_after_fork`` below.
_live_macos_instances: weakref.WeakSet[MacOS] = weakref.WeakSet()


def _disarm_inherited_native_state_after_fork() -> None:
    """Disarm every live ``MacOS`` instance's copied native-session
    finalizer in a freshly forked child, before any of the child's own
    code resumes.

    Registered once, process-wide, via ``os.register_at_fork`` below.
    Runs with exactly one thread alive (the thread that called
    ``fork()``), so it deliberately never acquires any instance's own
    ``_native_lock`` -- some *other* thread could have held it at the
    exact moment of ``fork()``, and that thread does not exist in this
    child at all. ``weakref.finalize.detach()`` marks a finalizer dead
    without ever invoking its callback: the ``AgentSession`` this child
    inherited a copy of is never closed, signaled, or otherwise touched
    from here -- it is the *parent* process's child to tear down, on the
    parent's own schedule. ``MacOS._check_native_owner`` independently
    fails closed if this child's own code goes on to use the inherited
    native state anyway (``close()``, ``_acquire_native()``), and
    ``native.py``'s own ``os.register_at_fork`` hook independently slams
    shut every live ``NativeClient``'s raw socket the same way.
    """
    for instance in list(_live_macos_instances):
        instance._native_finalizer.detach()


if hasattr(os, "register_at_fork"):  # pragma: no branch - always true on macOS
    os.register_at_fork(after_in_child=_disarm_inherited_native_state_after_fork)


@pooled_methods
class MacOS:
    """Low-level macOS observation and control for one persistent process."""

    # Identity for `inspect` and `diff`, held on the class so it reads as
    # "nothing inspected yet" and every write below replaces it with an
    # instance attribute. `_observation_refs` maps the accessibility
    # elements of the previous inspection to their `ref`; only that one
    # generation is kept.
    _observation_session: str | None = None
    _observation_sequence: int = 0
    _observation_refs: Mapping[Any, int] = MappingProxyType({})
    _observation_ref_seq: int = 0
    # Set by a host that keeps pictures across calls (`BeforeInputStore`);
    # without one, a wait holds only what this instance pictured.
    before_input_store: BeforeInputStore | None = None

    # Whether `state` prints a window whole unless asked for changes only.
    whole_looks: bool = False

    def __init__(self, *, backend: str | None = None, agent_id: str | None = None) -> None:
        _require_macos()
        self._elements: dict[int, Any] = {}
        self._state_reads = Reads()
        from ._ax_changes import AXShadowTree

        self._shadow_tree = AXShadowTree()
        self._element_seq = 0
        self._last_app: dict[str, Any] | None = None
        self._last_windows: list[dict[str, Any]] = []
        self._last_screenshot: dict[str, Any] | None = None
        # The last `see` before its pointer was drawn, or a picture in its
        # pixels taken since, by a wait's look or `_hold_before_input`:
        # where the next `wait_change` of that window measures from.
        self._last_capture: _Picture | None = None
        # The same for one window no `see` holds, at most 640 pixels a side.
        self._before_input: _Picture | None = None
        # Apps whose latest input was checked by its postcondition, taking no
        # picture: a wait on one of their windows with none held says why
        # it measures from when it begins.
        self._unpictured: set[int] = set()
        # The thread whose `mac.do` input is checked: its inputs take no
        # picture, while plain inputs from other threads still do.
        self._checked_thread: int | None = None
        self._unheld_thread: int | None = None
        self._event_source = _event_source(AS.kCGEventSourceStatePrivate)
        # Mouse events come from the HID system's state (`_CG_EVENT_GESTURE`).
        self._pointer_source = _event_source(AS.kCGEventSourceStateHIDSystemState)

        from .controls import Accessibility
        from .ops import Operations

        self._pointer_position: tuple[float, float] | None = None
        self._overlay = LivePointerOverlay(agent_id=agent_id)
        self.ax = Accessibility(self)
        self.do = Operations(self, agent_id=self._overlay.agent_id)
        self._backend = _resolve_backend(backend)
        self._native_client: NativeClient | None = None
        self._native_error: Exception | None = None
        self._native_closed = False
        self._native_lock = threading.Lock()
        # A plain mutable box, not a `self._native_session` attribute: the
        # finalizer below must never capture `self` (see
        # `_finalize_native_session`), so it is handed this box instead,
        # and `close()`/`_acquire_native()` mutate its one slot in place.
        self._native_session_box: list[Any | None] = [None]
        self._native_finalizer = weakref.finalize(
            self, _finalize_native_session, self._native_session_box, self._overlay
        )
        # See `_check_native_owner` below: a forked child inherits a
        # byte-for-byte copy of this instance, including `_native_lock`,
        # without ever going through `__init__` again -- recorded here so
        # every later native-session entry point can tell.
        self._creator_pid = os.getpid()
        _live_macos_instances.add(self)

    def timeline(self) -> list[dict[str, JSONValue]]:
        """Return every receipted operation without observing the desktop."""
        return [receipt.to_json() for receipt in self.do.history()]

    def _diagnostic_identity(self, app: str | int | Receipt) -> _AppIdentity:
        if not isinstance(app, Receipt):
            return self._process_identity(app)
        process, target = app.process, app.target
        info = target.get("app") if isinstance(target, Mapping) else None
        if not isinstance(process, Mapping) or not isinstance(info, Mapping):
            raise MacOSError("Receipt has no bound app identity; select an app explicitly",
                             code=ErrorCode.BAD_REQUEST)
        pid, launched = process.get("pid"), process.get("launched_at")
        if type(pid) is not int or type(launched) not in (int, float):
            raise MacOSError("Receipt has no process launch identity", code=ErrorCode.BAD_REQUEST)
        bundle, name, path = info.get("bundle_id"), info.get("name"), info.get("path")
        return _AppIdentity(pid, bundle if isinstance(bundle, str) else None, launched,
                            name if isinstance(name, str) else "", path if isinstance(path, str) else None)

    def _status_identity(self, identity: _AppIdentity) -> dict[str, JSONValue]:
        return {
            "app": {"pid": identity.pid, "name": identity.name,
                    "bundle_id": identity.bundle_id, "path": identity.path},
            "process": self._observe_process(identity),
            "build": self._build_status(identity), "observed_at": _utc_timestamp(time.time()),
        }

    def status(self, app: str | int | Receipt) -> dict[str, JSONValue]:
        """Read app lifetime and on-disk build metadata without reading its UI."""
        self.do._check_owner()
        return self._status_identity(self._diagnostic_identity(app))

    def inspect(
        self, app: str | int | Receipt, *, max_depth: int | None = None, max_nodes: int | None = None,
        include_values: bool = False, screenshot: bool = False,
    ) -> dict[str, JSONValue]:
        """Collect a non-enhancing snapshot; values and capture are opt-in.

        Unset, ``max_depth`` and ``max_nodes`` walk the whole tree; given,
        they bound it, and ``coverage`` says when they cut it."""
        from .diagnostics import inspection_findings

        self.do._check_owner()
        if max_nodes is not None and (isinstance(max_nodes, bool) or not isinstance(max_nodes, int) or max_nodes < 1):
            raise MacOSError("max_nodes must be a positive integer", code=ErrorCode.BAD_REQUEST)
        if max_depth is not None and (isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0):
            raise MacOSError("max_depth must be a non-negative integer", code=ErrorCode.BAD_REQUEST)
        if not isinstance(include_values, bool) or not isinstance(screenshot, bool):
            raise MacOSError("include_values and screenshot must be booleans", code=ErrorCode.BAD_REQUEST)
        with self.do._dispatch_lock:
            identity = self._diagnostic_identity(app)
            status = self._status_identity(identity)
            process = status["process"]
            if isinstance(process, Mapping) and process.get("state") == "running":
                try:
                    state = self.get_app_state(
                        identity.pid, max_depth=max_depth, max_nodes=max_nodes,
                        include_values=include_values, screenshot=screenshot,
                        include_actions=False, include_settable=False, enhance=False,
                    )
                except MacOSError as exc:
                    state = {"error": exc.to_json()}
                try:
                    state["focus"] = self._focus_sample(identity.pid, include_values=include_values)
                except MacOSError as exc:
                    state["focus_error"] = exc.to_json()
                state.update(status)
                state["process"] = self._observe_process(identity)
            else:
                state = status
            state["observed_at"] = _utc_timestamp(time.time())
            self._identify_observation(state)
            state.update(inspection_findings(state, app if isinstance(app, Receipt) else None))
            return state

    def _identify_observation(self, state: dict[str, JSONValue]) -> None:
        """Give each inspected control a `ref` that survives one re-inspection.

        `element_index` cannot: `_snapshot_tree` clears `self._elements`
        and `_remember_element` hands out the next unused integer, so the
        same control is numbered differently in every snapshot and
        comparing those numbers would read an untouched window as wholly
        removed and re-added. A node keeps its previous `ref` whenever
        accessibility returns an element equal to one seen last time --
        `CFEqual`, the same equality the tree walk already uses to avoid
        visiting a control twice -- and gets a fresh one otherwise.

        Only the previous inspection's elements are retained, so this
        holds one extra reference per node and costs one dictionary
        lookup each. The price is that only consecutive inspections can
        be compared, which `state["observation"]` records: the session
        that numbered these refs, this inspection's number, and the
        number of the inspection its refs were matched against.
        `diagnostics.diff_inspections` refuses every other pair rather
        than trusting two integers that happen to agree.
        """
        nodes = state.get("nodes")
        if not isinstance(nodes, list):
            return
        previous, refs = self._observation_refs, {}
        ref_seq = self._observation_ref_seq
        for node in nodes:
            element = self._elements[node["element_index"]]
            ref = previous.get(element)
            if ref is None:
                ref, ref_seq = ref_seq, ref_seq + 1
            refs[element] = ref
            node["ref"] = ref
        if self._observation_session is None:
            self._observation_session = uuid.uuid4().hex
        state["observation"] = {
            "session": self._observation_session,
            "sequence": self._observation_sequence + 1,
            "previous": self._observation_sequence or None,
        }
        self._observation_refs, self._observation_ref_seq = refs, ref_seq
        self._observation_sequence += 1

    def _diagnostic_pid(self, subject: Receipt | tuple[str, str], app: str | int | None) -> int:
        from .diagnostics import receipt_pid

        if isinstance(subject, Receipt):
            if app is not None:
                raise MacOSError("A receipt already supplies the target app", code=ErrorCode.BAD_REQUEST)
            return receipt_pid(subject)
        if isinstance(app, int) and not isinstance(app, bool) and app > 0:
            return app
        if isinstance(app, str):
            return self._process_identity(app).pid
        raise MacOSError("An explicit time interval needs an app or pid", code=ErrorCode.BAD_REQUEST)

    def logs(
        self, subject: Receipt | tuple[str, str], *, app: str | int | None = None,
        subsystem: str | None = None, category: str | None = None, level: str = "info",
        limit: int | None = None, timeout: float | None = None, max_bytes: int | None = None,
    ) -> dict[str, JSONValue]:
        """Read unified logs for an action or explicit UTC interval: every entry
        unless ``limit``, ``timeout`` or ``max_bytes`` bounds it."""
        from .diagnostics import collect_logs

        self.do._check_owner()
        return collect_logs(subject, self._diagnostic_pid(subject, app), subsystem=subsystem,
                            category=category, level=level, limit=limit, timeout=timeout, max_bytes=max_bytes)

    def crashes(
        self, subject: Receipt | tuple[str, str], *, app: str | int | None = None,
        limit: int | None = None, max_files: int | None = None,
    ) -> dict[str, JSONValue]:
        """Look up modern crash reports, every one unless ``limit`` or
        ``max_files`` bounds it; absence is only this lookup's result."""
        from .diagnostics import collect_crashes

        self.do._check_owner()
        return collect_crashes(subject, self._diagnostic_pid(subject, app), limit=limit, max_files=max_files,
                               directories=(Path.home() / "Library/Logs/DiagnosticReports",
                                            Path("/Library/Logs/DiagnosticReports")))

    def sample(
        self, app: str | int | Receipt, *, duration: int = 1, timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> dict[str, JSONValue]:
        """Collect a call graph explicitly, without diagnosing a hang from it."""
        from .diagnostics import collect_sample

        self.do._check_owner()
        identity = self._diagnostic_identity(app)
        process = self._observe_process(identity)
        if process.get("state") != "running":
            return {"kind": "sample", "status": "failed", "pid": identity.pid, "process": process,
                    "error": MacOSError("The bound app is no longer available for sampling",
                                        code=ErrorCode.APP_EXITED if process.get("state") == "exited"
                                        else ErrorCode.UNSUPPORTED_OP).to_json()}
        result = collect_sample(identity.pid, duration=duration, timeout=timeout, max_bytes=max_bytes)
        result["process"] = self._observe_process(identity)
        return result

    @staticmethod
    def explain(receipt: Receipt, *evidence: Mapping[str, JSONValue]) -> dict[str, JSONValue]:
        """Explain a receipt using only supplied evidence, without a fresh observation."""
        from .diagnostics import explain

        return explain(receipt, evidence)

    @staticmethod
    def diff_windows(before: Mapping[str, JSONValue], after: Mapping[str, JSONValue]) -> dict[str, JSONValue]:
        """Compare supplied window snapshots without observing the desktop."""
        from .diagnostics import diff_windows

        return diff_windows(before, after)

    @staticmethod
    def diff(before: Mapping[str, JSONValue], after: Mapping[str, JSONValue]) -> dict[str, JSONValue]:
        """Compare two consecutive inspections of one app without observing it again."""
        from .diagnostics import diff_inspections

        return diff_inspections(before, after)

    def _check_native_owner(self) -> None:
        """Fail closed before touching ``_native_lock`` from a forked child.

        Called first thing by every method that acquires ``_native_lock``
        (``close()``, ``_resolved_native_client()`` on behalf of
        ``_acquire_native()``) -- never from inside the ``with
        self._native_lock:`` block itself. If some other thread of the
        parent process held that lock at the exact instant of a
        ``fork()`` elsewhere in the embedding application, it stays held
        forever in a forked child (that thread does not exist here to
        release it); checking ownership before ever attempting to
        acquire it turns what would otherwise be a silent, permanent
        hang into this immediate, explicit error instead.
        """
        pid = os.getpid()
        if pid != self._creator_pid:
            raise MacOSError(
                f"This MacOS instance was created in pid {self._creator_pid} "
                f"and cannot be used from pid {pid} (a fork boundary was "
                "crossed); construct a fresh MacOS in this process instead",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"creator_pid": self._creator_pid, "pid": pid},
            )

    def close(self) -> None:
        """Reap this instance's private helpers, never app windows or documents.

        Idempotent: safe to call more than once, and safe when no native
        session was ever launched (the common, default ``python`` backend
        never opens a socket at all). Once closed, any further attempt to
        route a call through the native agent raises explicitly rather
        than silently relaunching a new child or falling back to another
        backend — construct a new ``MacOS`` to use ``native``/``auto``
        again. Also runs automatically, via the same finalizer this calls
        directly, if this instance becomes unreachable or the interpreter
        exits without an explicit ``close()``.

        Raises if called on a forked child's inherited copy of this
        instance (see ``_check_native_owner``); the automatic finalizer
        path a fork alone triggers is never affected by this raise, since
        ``_disarm_inherited_native_state_after_fork`` (module level, see
        above) already detaches every live instance's finalizer in the
        child before any of its own code -- including this method -- ever
        runs.
        """
        self._check_native_owner()
        with self._native_lock:
            self._native_closed = True
            self._native_client = None
        try:
            self._native_finalizer()
        finally:
            self._overlay.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @cached_property
    def _capture_catalog(self) -> WindowCatalog:
        from .capture import WindowCatalog

        return WindowCatalog()

    @cached_property
    def route(self) -> Routes:
        from .routes import Routes

        return Routes(self)

    @cached_property
    def data(self) -> AppData:
        from .data import AppData

        return AppData()

    # --- permissions and app discovery ---------------------------------

    def is_accessibility_trusted(self) -> bool:
        return bool(AS.AXIsProcessTrusted())

    def request_accessibility_permission(self) -> bool:
        """Show Apple's Accessibility permission prompt and return current trust."""
        options = {AS.kAXTrustedCheckOptionPrompt: True}
        return bool(AS.AXIsProcessTrustedWithOptions(options))

    @staticmethod
    def _preflight_permission(name: str) -> bool | None:
        function = getattr(AS, name, None)
        return None if function is None else bool(function())

    def permissions(self) -> dict[str, bool | str | None]:
        """Return non-prompting checks for the permissions this harness uses."""
        return {
            "accessibility": self.is_accessibility_trusted(),
            "screen_recording": self._preflight_permission(
                "CGPreflightScreenCaptureAccess"
            ),
            "post_events": self._preflight_permission("CGPreflightPostEventAccess"),
            "automation": "per-target; requested by macOS on first Apple Event",
        }

    def request_permissions(self) -> dict[str, bool | str | None]:
        """Ask macOS for missing global permissions, then return current status."""
        self.request_accessibility_permission()
        for name in ("CGRequestScreenCaptureAccess", "CGRequestPostEventAccess"):
            function = getattr(AS, name, None)
            if function is not None:
                function()
        return self.permissions()

    def doctor(self) -> dict[str, Any]:
        return {
            "platform": "macOS",
            "permissions": self.permissions(),
            "input_monitoring_required": False,
        }

    def handoff(
        self,
        *,
        reason: HandoffReason | str,
        app: str | int,
    ) -> HumanHandoff:
        """Describe a known human-only security boundary without acting.

        This reads only running-application identity and current frontmost
        identity. It never opens, activates, inspects, or changes the target.
        """
        try:
            normalized_reason = HandoffReason(reason)
        except (TypeError, ValueError):
            raise MacOSError(
                "Handoff reason must be 'authentication_required' or "
                "'account_recovery_required'",
                code=ErrorCode.BAD_REQUEST,
                details={
                    "parameter": "reason",
                    "valid_reasons": [item.value for item in HandoffReason],
                },
            ) from None

        invalid_app = (
            isinstance(app, bool)
            or not isinstance(app, (str, int))
            or (isinstance(app, str) and not app.strip())
            or (isinstance(app, int) and app <= 0)
        )
        if invalid_app:
            raise MacOSError(
                "Handoff app must be a nonempty app name, bundle ID, path, or "
                "positive PID",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "app"},
            )

        try:
            _, target = self._resolve_app(app)
        except ApplicationNotFoundError:
            raise ApplicationNotFoundError(
                "Handoff target app is not running",
                details={"parameter": "app"},
            ) from None
        except MacOSError as exc:
            if exc.code != ErrorCode.APP_AMBIGUOUS:
                raise
            raise MacOSError(
                "Handoff target app is ambiguous",
                code=ErrorCode.APP_AMBIGUOUS,
                details={"parameter": "app"},
            ) from None
        frontmost = self._frontmost_app()
        return HumanHandoff(
            reason=normalized_reason,
            target_is_frontmost=(
                frontmost is not None and int(frontmost["pid"]) == int(target["pid"])
            ),
        )

    def list_apps(self) -> list[dict[str, Any]]:
        if self._backend != "python":
            client = self._acquire_native()
            if client is not None:
                return client.list_apps()
        apps: list[dict[str, Any]] = []
        for app in self._running_applications():
            info = self._app_info(app)
            if not info["name"]:
                continue
            apps.append(info)
        return sorted(apps, key=lambda item: (item["name"].casefold(), item["pid"]))

    @staticmethod
    def _take_in_workspace_changes() -> None:
        """Let `NSWorkspace` catch up with every app that launched, quit,
        or came to the front since this process last looked.

        It updates ``runningApplications`` and ``frontmostApplication``
        from notifications it takes in on the main thread's run loop,
        which this process otherwise never turns. Without a turn, an app
        that launches after the first read -- the process behind a
        permission dialog, say -- stays missing for good, and the
        frontmost app stays whatever it was: `activate` never sees its
        request take, and every focus guard compares one stale reading
        with itself. One zero-wait turn takes the changes in.
        """
        from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop

        NSRunLoop.currentRunLoop().runMode_beforeDate_(NSDefaultRunLoopMode, NSDate.date())

    @classmethod
    def _running_applications(cls) -> Iterable[NSRunningApplication]:
        """Every running app as of now, not as of this process's last look."""
        cls._take_in_workspace_changes()
        return NSWorkspace.sharedWorkspace().runningApplications()

    @classmethod
    def _still_listed(cls, pid: int) -> bool:
        """Whether macOS still lists ``pid`` as an app, its process ended or not."""
        return any(int(app.processIdentifier()) == pid for app in cls._running_applications())

    @staticmethod
    def _app_info(app: Any) -> dict[str, Any]:
        name = app.localizedName()
        bundle_id = app.bundleIdentifier()
        path = app.bundleURL().path() if app.bundleURL() is not None else None
        return {
            "name": str(name or bundle_id or path or ""),
            "bundle_id": str(bundle_id) if bundle_id else None,
            "pid": int(app.processIdentifier()),
            "path": str(path) if path else None,
        }

    def _process_identity(self, query: str | int) -> _AppIdentity:
        try:
            _, info = self._resolve_app(query)
        except ApplicationNotFoundError:
            if not isinstance(query, int) or isinstance(query, bool):
                raise
            # Command-line processes have a kernel identity without an AppKit record.
            info = {"pid": query}
        return self._identity_from_info(info)

    @staticmethod
    def _identity_from_info(info: Mapping[str, JSONValue]) -> _AppIdentity:
        pid = info.get("pid")
        if type(pid) is not int or pid <= 0:
            raise MacOSError("Resolved app has no valid pid", code=ErrorCode.AX_ERROR)
        bundle_id, name, path = info.get("bundle_id"), info.get("name"), info.get("path")
        return _AppIdentity(
            pid=pid, launched_at=_process_start_time(pid),
            bundle_id=bundle_id if isinstance(bundle_id, str) else None,
            name=name if isinstance(name, str) else "",
            path=path if isinstance(path, str) else None,
        )

    def _observe_process(self, expected: _AppIdentity) -> dict[str, JSONValue]:
        observation: dict[str, JSONValue] = {
            "pid": expected.pid, "launched_at": expected.launched_at,
        }
        try:
            observation["state"] = "running" if self._same_process(expected) else "exited"
        except MacOSError as exc:
            observation.update(state="unknown", error=exc.to_json())
        return observation

    def _same_process(self, expected: _AppIdentity) -> bool:
        try:
            current = self._process_identity(expected.pid)
        except ApplicationNotFoundError:
            return False
        return (current.pid, current.bundle_id, current.launched_at) == (
            expected.pid, expected.bundle_id, expected.launched_at
        )

    @staticmethod
    def _bundle_info(path: str | None) -> dict[str, object]:
        if path is None:
            return {}
        import plistlib

        try:
            with (Path(path) / "Contents" / "Info.plist").open("rb") as source:
                info = plistlib.load(source)
        except (OSError, plistlib.InvalidFileException, ValueError):
            return {}
        return info if isinstance(info, dict) else {}

    @classmethod
    def _bundle_version(cls, path: str | None) -> tuple[str | None, str | None]:
        info = cls._bundle_info(path)
        version = info.get("CFBundleShortVersionString")
        build = info.get("CFBundleVersion")
        return (version if isinstance(version, str) else None,
                build if isinstance(build, str) else None)

    def _build_status(self, identity: _AppIdentity) -> dict[str, JSONValue]:
        info = self._bundle_info(identity.path)
        version, build = info.get("CFBundleShortVersionString"), info.get("CFBundleVersion")
        result: dict[str, JSONValue] = {
            "on_disk_version": version if isinstance(version, str) else None,
            "on_disk_build": build if isinstance(build, str) else None,
            "executable_modified_at": None, "potentially_stale": None,
        }
        executable = info.get("CFBundleExecutable")
        if (identity.path is None or not isinstance(executable, str)
                or not executable or Path(executable).name != executable):
            return result
        try:
            modified = (Path(identity.path) / "Contents" / "MacOS" / executable).stat().st_mtime
        except OSError as exc:
            result["error"] = str(exc)
        else:
            result["executable_modified_at"] = _utc_timestamp(modified)
            result["potentially_stale"] = modified > identity.launched_at
        return result

    @classmethod
    def _frontmost_app(cls) -> dict[str, Any] | None:
        """The app in front now, not as of this process's last look."""
        cls._take_in_workspace_changes()
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return None if app is None else cls._app_info(app)

    def _guard_focus(
        self,
        before: dict[str, Any] | None,
        target_pid: int,
        operation: str,
    ) -> None:
        after = self._frontmost_app()
        if (
            before is not None
            and int(before["pid"]) != target_pid
            and after is not None
            and int(after["pid"]) == target_pid
        ):
            raise FocusChangedError(
                f"{after['name']} became frontmost during {operation}; stopped",
                details={
                    "operation": operation,
                    "target_pid": target_pid,
                    "frontmost": after,
                },
            )

    @staticmethod
    def _since_person() -> float:
        """Seconds since the person at this Mac last pressed a key or
        used a mouse, trackpad, or tablet. macOS counts an event posted
        to one process, the only way any harness run sends input, under
        `kCGAnyInputEventType` but never under its own type (measured on
        macOS 27), so these clocks of each type leave every harness run's
        input out."""
        return min(
            AS.CGEventSourceSecondsSinceLastEventType(AS.kCGEventSourceStateHIDSystemState, kind)
            for kind in (
                AS.kCGEventKeyDown, AS.kCGEventKeyUp, AS.kCGEventFlagsChanged,
                AS.kCGEventMouseMoved, AS.kCGEventScrollWheel,
                AS.kCGEventLeftMouseDown, AS.kCGEventLeftMouseUp, AS.kCGEventLeftMouseDragged,
                AS.kCGEventRightMouseDown, AS.kCGEventRightMouseUp, AS.kCGEventRightMouseDragged,
                AS.kCGEventOtherMouseDown, AS.kCGEventOtherMouseUp, AS.kCGEventOtherMouseDragged,
                AS.kCGEventTabletPointer, AS.kCGEventTabletProximity,
            )
        )

    def _yield_to_person(self, pid: int | None, operation: str, *, forward: bool = False) -> None:
        """Hold ``operation`` for a pause in the input of the person at
        this Mac when it would take their focus or their keys: input to
        ``pid`` while it is the app in front, or, with ``forward``,
        bringing ``pid`` there from behind. Anything else goes at once."""
        front = self._frontmost_app()
        if (front is not None and int(front["pid"]) == pid) != forward:
            self._await_person_pause(operation)

    def _await_person_pause(self, operation: str, wait: float = _PERSON_WAIT_SECONDS) -> None:
        """Return once the person at this Mac has gone
        `_PERSON_PAUSE_SECONDS` without input, so ``operation`` never
        lands mid-stroke. Without that pause in ``wait`` seconds it
        raises `timeout`, reason ``person_active``, having sent
        nothing."""
        started = self._now()
        while (idle := self._since_person()) < _PERSON_PAUSE_SECONDS:
            waited = self._now() - started
            if waited >= wait:
                raise MacOSError(
                    f"Someone is using this Mac's keyboard or mouse, and {operation} would "
                    "take their focus or their keys, so nothing was sent: try again in a "
                    "moment, or ask them to do this step",
                    code=ErrorCode.TIMEOUT,
                    details={
                        "reason": "person_active",
                        "operation": operation,
                        "waited_ms": round(waited * 1000),
                    },
                )
            self._pause(min(_PERSON_PAUSE_SECONDS - idle, wait - waited))

    def _resolve_app(self, query: str | int | None) -> tuple[Any, dict[str, Any]]:
        if not query and self._last_app:
            query = self._last_app["pid"]
        if not query:
            raise MacOSError(
                "Specify an app name, bundle ID, path, or PID",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "app"},
            )

        if isinstance(query, int):
            # The direct pid lookup is quick but no witness of absence: it
            # missed 2 of 5 Calculators this process had just launched while
            # the workspace list held each one, live and finished launching.
            # A miss falls back to that list.
            app = self._application_with_pid(query)
            if app is None:
                app = next(
                    (
                        candidate for candidate in self._running_applications()
                        if int(candidate.processIdentifier()) == query
                    ),
                    None,
                )
            if app is None or app.isTerminated():
                raise ApplicationNotFoundError(
                    f"No running application matches {query!r}",
                    details={"query": query},
                )
            info = self._app_info(app)
            if info["pid"] == -1:
                # AppKit can hand back an app it has not tied to a process
                # yet (Device Hub, every time): the pid asked for is it.
                info["pid"] = query
            return app, info

        needle = str(query).casefold()
        exact, candidates = self._app_matches(needle)
        matches = exact or candidates
        if len(exact) > 1:
            # Extensions can inherit their containing app's localized name.
            # A name selects that app, not its nested extension; distinct apps
            # still require the caller to choose an explicit identity.
            app_paths = tuple(
                info["path"].casefold() + "/"
                for _, info in exact
                if info["name"].casefold() == needle
                and info["path"] and info["path"].casefold().endswith(".app")
            )
            if app_paths:
                matches = [
                    (app, info) for app, info in exact
                    if not (
                        info["name"].casefold() == needle
                        and info["path"]
                        and info["path"].casefold().endswith(".appex")
                        and info["path"].casefold().startswith(app_paths)
                    )
                ]
        if not matches:
            hint = (
                f"; mac.launch({query!r}) starts it and waits for its window"
                if needle.rstrip("/").endswith(".app") else ""
            )
            raise ApplicationNotFoundError(
                f"No running application matches {query!r}{hint}",
                details={"query": query},
            )
        ready = [match for match in matches if match[1]["pid"] != -1]
        if not ready:
            name = matches[0][1]["name"]
            raise ApplicationNotFoundError(
                f"{name} is still launching: macOS lists it without a process "
                f"yet. mac.launch({name!r}) waits until it has one",
                details={"query": query, "launching": [info for _, info in matches]},
            )
        matches = ready
        if len(matches) > 1:
            ranked = self._rank_matches(matches)
            windowed = [item["pid"] for item in ranked if item["on_screen_windows"]]
            if exact and len(windowed) == 1 and ranked[0]["pid"] == windowed[0]:
                # A twin without a window is a copy still quitting or one
                # nobody sees: the one with a window is the app meant,
                # unless a windowless twin is in front.
                return next(match for match in matches if match[1]["pid"] == windowed[0])
            names = ", ".join(self._describe_match(info) for info in ranked)
            # Only partial matches usually means the app itself is not
            # running and the name hit its helpers ("Passwords" finding
            # PasswordsMenuBarExtra): picking a pid would act on the wrong
            # process.
            choose = (
                "pass a pid"
                if exact
                else f"no running app is named exactly {query!r}, so launch it "
                "first, or pass the pid of one of these"
            )
            raise MacOSError(
                f"Application query {query!r} is ambiguous; {choose}: {names}",
                code=ErrorCode.APP_AMBIGUOUS,
                details={"query": query, "matches": ranked},
            )
        return matches[0]

    def _app_matches(
        self, needle: str
    ) -> tuple[list[tuple[Any, dict[str, JSONValue]]], list[tuple[Any, dict[str, JSONValue]]]]:
        """The running apps ``needle`` names exactly, by name, bundle ID,
        path, or pid, and those whose name, bundle ID, or path holds it."""
        candidates: list[tuple[Any, dict[str, JSONValue]]] = []
        exact: list[tuple[Any, dict[str, JSONValue]]] = []
        for app in self._running_applications():
            info = self._app_info(app)
            # A pid names one process exactly. Substring-matching it lets a pid
            # that is no longer running match an unrelated app that is, and the
            # caller then posts events at that app without ever being told.
            if needle == str(info["pid"]):
                exact.append((app, info))
                continue
            values = [info["name"], info["bundle_id"], info["path"]]
            lowered = [str(value).casefold() for value in values if value]
            if needle in lowered:
                exact.append((app, info))
            elif any(needle in value for value in lowered):
                candidates.append((app, info))
        return exact, candidates

    def _name_warning(
        self,
        app: str | int | None,
        pid: int,
        window_id: int | None = None,
        windows: Sequence[Mapping[str, JSONValue]] | None = None,
    ) -> str | None:
        """What a call that named its app by name should hear: the other
        processes that name also fits besides ``pid``, and, when the call
        let ``window_id`` be picked for it, ``pid``'s other windows on
        screen, from ``windows`` when the caller already listed them."""
        if not isinstance(app, str):
            return None
        parts = []
        twins = sorted(
            int(info["pid"])
            for _, info in self._app_matches(app.casefold())[0]
            if int(info["pid"]) not in (pid, -1)
        )
        if twins:
            parts.append(
                f"{app!r} also names pid{'s' if len(twins) > 1 else ''} "
                f"{', '.join(map(str, twins))}; this went to pid {pid}. Pass app=<pid> "
                "to choose"
            )
        if window_id is not None:
            listed_windows = self.windows(pid) if windows is None else windows
            shown = [window for window in listed_windows if window["on_screen"]]
            if len(shown) > 1:
                listed = ", ".join(f"{window['window_id']} {window['title']!r}" for window in shown)
                parts.append(
                    f"pid {pid} shows {len(shown)} windows ({listed}); this went to "
                    f"{window_id}. Pass window_id= to choose"
                )
        return "; ".join(parts) or None

    @staticmethod
    def _launched_seconds_ago(app: Any) -> float | None:
        launched = app.launchDate()
        if launched is None:
            return None
        return max(0.0, -float(launched.timeIntervalSinceNow()))

    def _rank_matches(
        self, matches: list[tuple[Any, dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        """Order ambiguous matches by the evidence a caller picks a pid on.

        Two processes with one name are common: a relaunch that has not
        exited yet, or a helper beside its parent. The frontmost one, then
        the one with on-screen windows, then the newest, is almost always
        the one meant. An exact name whose only windowed process also ranks
        first is picked for the caller (`_resolve_app`); otherwise this
        ranks the choices the error reports.
        """
        frontmost = self._frontmost_app()
        frontmost_pid = None if frontmost is None else int(frontmost["pid"])
        ranked: list[dict[str, Any]] = []
        for app, info in matches:
            on_screen = [
                window for window in self.windows(info["pid"]) if window["on_screen"]
            ]
            ranked.append(
                {
                    **info,
                    "frontmost": info["pid"] == frontmost_pid,
                    "on_screen_windows": len(on_screen),
                    "launched_seconds_ago": self._launched_seconds_ago(app),
                }
            )
        ranked.sort(
            key=lambda item: (
                not item["frontmost"],
                -item["on_screen_windows"],
                math.inf
                if item["launched_seconds_ago"] is None
                else item["launched_seconds_ago"],
                item["pid"],
            )
        )
        return ranked

    @staticmethod
    def _describe_match(info: dict[str, Any]) -> str:
        notes = []
        if info["frontmost"]:
            notes.append("frontmost")
        notes.append(f"{info['on_screen_windows']} on-screen window(s)")
        age = info["launched_seconds_ago"]
        if age is not None:
            notes.append(f"launched {age:.0f}s ago")
        return f"{info['name']} ({info['pid']}: {', '.join(notes)})"

    # --- AX tree ---------------------------------------------------------

    def _ensure_accessibility(self) -> None:
        if not self.is_accessibility_trusted():
            raise AccessibilityPermissionError(
                "Accessibility permission is required. Grant it to the terminal or "
                "agent host in System Settings → Privacy & Security → Accessibility, "
                "or call mac.request_accessibility_permission() to show Apple's prompt.",
                details={"permission": "accessibility"},
            )

    def _ensure_screen_recording(self) -> None:
        if self._preflight_permission("CGPreflightScreenCaptureAccess") is False:
            raise AccessibilityPermissionError(
                "Screen Recording permission is required. Grant it to the terminal "
                "or agent host in System Settings → Privacy & Security → Screen & "
                "System Audio Recording, or call mac.request_permissions().",
                details={"permission": "screen_recording"},
            )

    def _ensure_post_events(self) -> None:
        if self._preflight_permission("CGPreflightPostEventAccess") is False:
            raise AccessibilityPermissionError(
                "Permission to post input events is required. Grant control access "
                "to the terminal or agent host, or call mac.request_permissions().",
                details={"permission": "post_events"},
            )

    @staticmethod
    def _application_element(
        pid: int,
        *,
        messaging_timeout: float | None = None,
        enhance: bool = True,
    ) -> Any:
        """Create the AX root for ``pid``.

        ``enhance`` sets ``AXEnhancedUserInterface``, the "a screen reader
        is running" signal Chromium and Electron use to build their full
        tree, and on an Electron app ``AXManualAccessibility``, the switch
        Electron documents for other assistive apps. It also changes how
        AppKit apps animate and lay out, so a caller that only needs the
        root can pass ``enhance=False``.
        """
        _resume(pid)
        root = AS.AXUIElementCreateApplication(pid)
        if messaging_timeout is not None:
            error = AS.AXUIElementSetMessagingTimeout(root, messaging_timeout)
            if error != _AX_SUCCESS:
                raise _ax_error("Set AX messaging timeout", error, pid=pid)
        if not enhance:
            return root
        start_us = _safe_start_us(pid)
        key = (pid, start_us)
        now = time.monotonic()
        cached = _ENHANCED_CACHE.get(key)
        if start_us > 0 and cached is not None and (now - cached) < 30.0:
            return root
        error, enhanced = AS.AXUIElementCopyAttributeValue(
            root, "AXEnhancedUserInterface", None
        )
        ok = error == _AX_SUCCESS
        if ok and not enhanced:
            set_err = AS.AXUIElementSetAttributeValue(root, "AXEnhancedUserInterface", True)
            ok = set_err == _AX_SUCCESS
            if _runs_electron(pid):
                AS.AXUIElementSetAttributeValue(root, "AXManualAccessibility", True)
            time.sleep(0.05)
        if ok and start_us > 0:
            if len(_ENHANCED_CACHE) >= 128:
                _ENHANCED_CACHE.clear()
            _ENHANCED_CACHE[key] = now
        return root

    @staticmethod
    def _copy_attribute(element: Any, attribute: str, *, checked: bool = False) -> Any | None:
        """One attribute, ``None`` when the element has nothing to report
        for it. A read that failed outright is ``None`` too, unless
        ``checked``, where it raises: a witness must not pass a refused
        read off as an absence (see `_ax_absent`)."""
        error, value = AS.AXUIElementCopyAttributeValue(element, attribute, None)
        if error == _AX_SUCCESS:
            return value
        if checked and not _ax_absent(error):
            raise _ax_error(f"Read {attribute}", error)
        return None

    @staticmethod
    def _copy_attributes(
        element: Any, attributes: Iterable[str], *, checked: bool = False
    ) -> _AttributeValues:
        """Read AX attributes in one application round trip when supported.

        One attribute, or an unsupported batch API, reads singly: a batch
        of one costs more than the single read. A failed batch stays
        incomplete rather than repeating its failure for each attribute.
        ``checked`` raises for failed reads on either path.
        """
        names = tuple(dict.fromkeys(str(attribute) for attribute in attributes))
        if len(names) < 2:
            return MacOS._read_singly(element, names, checked=checked)
        try:
            error, values = AS.AXUIElementCopyMultipleAttributeValues(
                element, names, 0, None
            )
        except (AttributeError, TypeError, ValueError):
            error, values = AS.kAXErrorNotImplemented, None
        if error not in (_AX_SUCCESS, AS.kAXErrorNotImplemented, AS.kAXErrorAttributeUnsupported):
            if checked:
                raise _ax_error("Read attribute batch", error)
            return _AttributeValues(
                ((name, None) for name in names),
                failures=((name, int(error)) for name in names),
            )
        if error != _AX_SUCCESS or values is None or len(values) != len(names):
            return MacOS._read_singly(element, names, checked=checked)
        result = _AttributeValues()
        for name, value in zip(names, values, strict=True):
            slot_error = MacOS._slot_error(value)
            if slot_error is not None:
                if not _ax_absent(slot_error):
                    if checked:
                        raise _ax_error(f"Read {name}", slot_error)
                    result.failures[name] = slot_error
                value = None
            result[name] = value
        return result

    @staticmethod
    def _read_singly(element: object, names: Iterable[str], *, checked: bool) -> _AttributeValues:
        result = _AttributeValues()
        for name in names:
            error, value = AS.AXUIElementCopyAttributeValue(element, name, None)
            if error != _AX_SUCCESS:
                if not _ax_absent(error):
                    if checked:
                        raise _ax_error(f"Read {name}", error)
                    result.failures[name] = int(error)
                value = None
            result[name] = value
        return result

    @staticmethod
    def _slot_error(value: Any) -> int | None:
        """The AXError an ``AXUIElementCopyMultipleAttributeValues`` slot
        carries in place of a value, ``None`` for a real value."""
        if not isinstance(value, AS.AXValueRef) or AS.AXValueGetType(value) != AS.kAXValueAXErrorType:
            return None
        _, code = AS.AXValueGetValue(value, AS.kAXValueAXErrorType, None)
        return int(code)

    def _read_guarded(
        self, element: object, first: tuple[str, ...], sensitive: tuple[str, ...]
    ) -> tuple[_AttributeValues, dict[str, int]]:
        """Read ``first``, then ``sensitive`` (`_guarded_reads`) only from
        an element whose role and subrole read in full and name no secure
        text field. Also returns the role and subrole reads that failed,
        which left ``sensitive`` unread."""
        raw = self._copy_attributes(element, first)
        if not sensitive:
            return raw, {}
        unread = {name: raw.failures[name] for name in _FOCUS_IDENTITY_ATTRIBUTES if name in raw.failures}
        if not unread and not _secure(raw):
            if sensitive == ("AXValue",) and raw.get("AXRole") in _VALUELESS_ROLES:
                return raw, unread
            values = self._copy_attributes(element, sensitive)
            raw.update(values)
            raw.failures.update(values.failures)
        return raw, unread

    @staticmethod
    def _actions(element: Any) -> list[str]:
        error, value = AS.AXUIElementCopyActionNames(element, None)
        return [str(item) for item in value] if error == _AX_SUCCESS and value else []

    @staticmethod
    def _settable(element: Any, attribute: str) -> bool:
        error, value = AS.AXUIElementIsAttributeSettable(element, attribute, None)
        return bool(value) if error == _AX_SUCCESS else False

    def _focus_sample(self, pid: int, *, include_values: bool = True) -> dict[str, JSONValue]:
        """What has keyboard focus in ``pid`` right now, in one cheap reading.

        Up to five AX calls and no ``AXEnhancedUserInterface`` toggle, so
        it costs about a millisecond and is safe to take before and after
        every posted input. The root's focused window and focused element
        are read one at a time: Safari answers a batched read of the two
        with no element (10 of 10 tries) while single reads find it every
        time. Then the window's title, the focused element's identity,
        and -- only when that identity is not a secure field -- its
        details, so a password's value, length and selection are never
        requested. ``value`` is the raw attribute; a receipt summarizes
        it before storing.

        Every read is checked: one the app refuses raises `MacOSError`
        rather than reading as an absence, so a sample is either a whole
        observation or no observation. A refused identity read therefore
        never lets the details be requested, and a focused element that
        stopped answering never counts as focus having moved.
        """
        root = self._application_element(pid, enhance=False)
        window = self._copy_attribute(root, "AXFocusedWindow", checked=True)
        focused = self._copy_attribute(root, "AXFocusedUIElement", checked=True)
        frontmost = self._frontmost_app()
        sample: dict[str, JSONValue] = {
            "frontmost_pid": None if frontmost is None else int(frontmost["pid"]),
            "window": None
            if window is None
            else self._jsonable(self._copy_attribute(window, "AXTitle", checked=True)),
            "focused": None,
        }
        if focused is None:
            return sample
        attributes = self._copy_attributes(focused, _FOCUS_IDENTITY_ATTRIBUTES, checked=True)
        if not _secure(attributes):
            details = _FOCUS_DETAIL_ATTRIBUTES if include_values else (
                name for name in _FOCUS_DETAIL_ATTRIBUTES if name not in _SENSITIVE_ATTRIBUTES
            )
            attributes.update(self._copy_attributes(focused, details, checked=True))
        names = {**_FOCUS_IDENTITY_ATTRIBUTES, **_FOCUS_DETAIL_ATTRIBUTES}
        sample["focused"] = {
            names[name]: self._jsonable(value)
            for name, value in attributes.items()
            if value is not None
        }
        return sample

    @staticmethod
    def _is_ax_element(value: Any) -> bool:
        try:
            return AS.CFGetTypeID(value) == AS.AXUIElementGetTypeID()
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _finite_float(value: float, *, field: str | None = None) -> float:
        """Coerce ``value`` to a JSON-safe finite ``float``.

        ``AXValueGetValue`` and plain AX attribute reads can hand back a
        NaN or infinity (a mis-measured element geometry, a stale layout
        pass, ...); those have no JSON representation and
        ``Receipt.canonicalize`` raises ``ValueError`` on them well after
        the fact, with no machine-readable code. Reject them here, the
        single place raw AX values become ``dict``/``list``/scalar JSON
        values, so every caller -- ``mac.do``, snapshotting, attribute
        reads -- gets a structured ``MacOSError`` before the value ever
        reaches a ``Receipt``.
        """
        value = float(value)
        if math.isfinite(value):
            return value
        details: dict[str, object] = {"value": str(value)}
        if field is not None:
            details["field"] = field
        raise _NonFiniteValue(
            "Accessibility API returned a non-finite value with no JSON "
            "representation",
            code=ErrorCode.AX_ERROR,
            details=details,
        )

    @staticmethod
    def _jsonable(value: Any) -> Any:
        if value is None or isinstance(value, (int, bool)):
            return value
        if isinstance(value, str):
            # An AX string arrives as `pyobjc_unicode`; a receipt's value
            # summary names the type, so hand back the plain `str`.
            return str(value)
        if isinstance(value, float):
            return MacOS._finite_float(value)
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        if isinstance(value, (list, tuple)):
            return [
                MacOS._jsonable(item)
                for item in value
                if not MacOS._is_ax_element(item)
            ]
        if isinstance(value, dict):
            return {str(key): MacOS._jsonable(item) for key, item in value.items()}

        try:
            value_type = AS.AXValueGetType(value)
        except (TypeError, ValueError):
            return str(value)

        kinds = {
            AS.kAXValueCGPointType: "point",
            AS.kAXValueCGSizeType: "size",
            AS.kAXValueCGRectType: "rect",
            AS.kAXValueCFRangeType: "range",
        }
        kind = kinds.get(value_type)
        if kind is None:
            return str(value)
        ok, decoded = AS.AXValueGetValue(value, value_type, None)
        if not ok:
            return str(value)
        if kind == "point":
            return {
                "x": MacOS._finite_float(decoded.x, field="x"),
                "y": MacOS._finite_float(decoded.y, field="y"),
            }
        if kind == "size":
            return {
                "width": MacOS._finite_float(decoded.width, field="width"),
                "height": MacOS._finite_float(decoded.height, field="height"),
            }
        if kind == "rect":
            return {
                "x": MacOS._finite_float(decoded.origin.x, field="x"),
                "y": MacOS._finite_float(decoded.origin.y, field="y"),
                "width": MacOS._finite_float(decoded.size.width, field="width"),
                "height": MacOS._finite_float(decoded.size.height, field="height"),
            }
        # A decoded ``CFRange`` arrives as a plain ``(location, length)``
        # tuple, not a struct wrapper with named fields.
        location, length = decoded
        return {"location": int(location), "length": int(length)}

    @staticmethod
    def _lenient_json(raw: Mapping[str, object], name: str, non_finite: list[str]) -> JSONValue:
        """``raw[name]`` as JSON, or None with ``name``'s field added to
        ``non_finite`` when it holds a NaN or infinity: one mis-measured
        value costs its own field, not the node or the tree around it."""
        try:
            return MacOS._jsonable(raw.get(name))
        except _NonFiniteValue:
            non_finite.append(_AX_NODE_MAPPING.get(name, name))
            return None

    def _snapshot_tree(
        self,
        root: Any,
        *,
        max_depth: int | None,
        max_nodes: int | None,
        include_menu_bar: bool,
        attributes: Iterable[str] = _AX_ATTRIBUTES,
        extra_attributes: Iterable[str] = (),
        include_actions: bool = True,
        include_settable: bool = True,
        reset_elements: bool = True,
        skip_unseen: bool = False,
    ) -> _TreeSnapshot:
        if reset_elements:
            self._elements = {}
        nodes: list[dict[str, Any]] = []
        seen: set[Any] = set()
        read_failure: dict[str, JSONValue] | None = None
        node_cut = depth_cut = read_cut = False
        unread: list[int] = []
        requested_attributes = tuple(
            dict.fromkeys(
                (
                    *(str(item) for item in attributes),
                    "AXRole",
                    "AXChildren",
                    "AXWindows",
                    *(str(item) for item in extra_attributes),
                )
            )
        )
        standard_attributes = {
            *(str(item) for item in attributes),
            "AXRole",
            "AXChildren",
            "AXWindows",
        }

        batch_attributes, value_attributes = _guarded_reads(requested_attributes)
        child_batch_attributes = tuple(a for a in batch_attributes if a != "AXWindows")
        requested_set = set(requested_attributes)
        active_mapping = tuple((src, dst) for src, dst in _AX_NODE_MAPPING.items() if src in requested_set)
        extra_names = tuple(name for name in requested_attributes if name not in standard_attributes)

        # Depth-first in document order, on an explicit stack so a tree of
        # any depth walks without running out of Python's recursion.
        pending: list[tuple[Any, int, bool]] = [(root, 0, False)]
        while pending:
            element, depth, in_picker = pending.pop()
            if element in seen:
                continue
            if max_depth is not None and depth > max_depth:
                depth_cut = True
                continue
            if max_nodes is not None and len(nodes) >= max_nodes:
                node_cut = True
                continue
            seen.add(element)

            raw, failures = self._read_guarded(
                element, batch_attributes if depth == 0 else child_batch_attributes, value_attributes
            )
            if not raw.conclusive:
                failures.update(
                    (name, error) for name, error in raw.failures.items() if _hides_match(error)
                )
            if failures and read_failure is None:
                attribute, error = next(iter(failures.items()))
                read_failure = {"depth": depth, "attribute": attribute, "ax_error": int(error)}
                if int(error) in _AX_ERROR_MEANINGS:
                    read_failure["meaning"] = _AX_ERROR_MEANINGS[int(error)]
            read_cut = read_cut or bool(failures)
            if "AXChildren" in failures:
                unread.append(len(nodes))
            role = raw.get("AXRole")
            if role == "AXMenuBar" and not include_menu_bar:
                continue
            # AppKit keeps a closed menu in the tree, items and all, though
            # none of it is on screen.
            if skip_unseen and role == "AXMenu" and self._closed_menu(element):
                continue
            index = self._remember_element(element)
            non_finite: list[str] = []
            node: dict[str, Any] = {
                "element_index": index,
                "depth": depth,
                "role": self._lenient_json(raw, "AXRole", non_finite),
            }
            for source, target in active_mapping:
                value = self._lenient_json(raw, source, non_finite)
                if value not in (None, "", [], {}):
                    node[target] = value
            if extra_names:
                extra = {
                    name: value
                    for name in extra_names
                    for value in (self._lenient_json(raw, name, non_finite),)
                    if value not in (None, "", [], {})
                }
                if extra:
                    node["attributes"] = extra
            if non_finite:
                node["non_finite"] = non_finite
            if include_actions:
                actions = self._actions(element)
                if actions:
                    node["actions"] = actions
            if include_settable:
                settable = [
                    name
                    for name in _SETTABLE_CANDIDATES
                    if self._settable(element, name)
                ]
                if settable:
                    node["settable"] = settable
            nodes.append(node)

            children = raw.get("AXChildren")
            if not children and depth == 0:
                children = raw.get("AXWindows")
            if isinstance(children, Iterable) and not isinstance(
                children, (str, bytes, dict)
            ):
                in_picker = in_picker or skip_unseen and role in ("AXWindow", "AXSheet") and (
                    self._copy_attribute(element, "AXIdentifier") in (picker.OPEN, picker.SAVE)
                )
                if in_picker and role in _VISIBLE_PARTS:
                    # Every file of its folder is in there, and reading each of
                    # ten thousand took over a minute; None where it cannot say.
                    shown = self._copy_attribute(element, _VISIBLE_PARTS[role])
                    children = children if shown is None else shown
                elements = [child for child in children if self._is_ax_element(child)]
                pending.extend((child, depth + 1, in_picker) for child in reversed(elements))

        return _TreeSnapshot(nodes, node_cut, depth_cut, read_cut, read_failure, tuple(unread))

    def _closed_menu(self, menu: object) -> bool:
        """Whether ``menu`` is closed: AppKit keeps a closed menu at zero
        size and gives an open one its size on screen. A menu whose size
        does not read counts as open."""
        try:
            return self._jsonable(self._copy_attribute(menu, "AXSize")) == {"width": 0.0, "height": 0.0}
        except _NonFiniteValue:
            return False

    @staticmethod
    def _render_tree(nodes: list[dict[str, Any]], *, truncated: bool = False) -> str:
        lines: list[str] = []
        for node in nodes:
            parts = [str(node["element_index"]), str(node.get("role") or "AXUnknown")]
            for key in ("subrole", "title", "description", "value"):
                if key in node:
                    encoded = json.dumps(_one_line(str(node[key])), ensure_ascii=False)
                    parts.append(f"{key}={encoded}")
            if "frame" in node:
                frame = node["frame"]
                if isinstance(frame, dict):
                    parts.append(
                        "frame=({x:g},{y:g},{width:g},{height:g})".format(**frame)
                    )
            if node.get("settable"):
                parts.append(f"settable={','.join(node['settable'])}")
            if node.get("actions"):
                actions = ",".join(_one_line(str(action)) for action in node["actions"])
                parts.append(f"actions={actions}")
            lines.append("  " * int(node["depth"]) + " ".join(parts))
        if truncated:
            lines.append("… tree incomplete: a max_nodes or max_depth given cut it, or part did not read")
        return "\n".join(lines)

    def get_app_state(
        self,
        app: str | int,
        *,
        screenshot: bool = False,
        max_depth: int | None = None,
        max_nodes: int | None = None,
        window_index: int = 0,
        include_menu_bar: bool = False,
        extra_attributes: Iterable[str] = (),
        include_actions: bool = True,
        include_settable: bool = True,
        include_values: bool = True,
        enhance: bool = True,
    ) -> dict[str, Any]:
        self._ensure_accessibility()
        _, info = self._resolve_app(app)
        root = self._application_element(info["pid"], enhance=enhance)
        snapshot = self._snapshot_tree(
            root,
            max_depth=max_depth,
            max_nodes=max_nodes,
            include_menu_bar=include_menu_bar,
            attributes=_AX_ATTRIBUTES if include_values else _AX_SAFE_ATTRIBUTES,
            extra_attributes=tuple(name for name in extra_attributes
                                   if include_values or name not in _SENSITIVE_ATTRIBUTES),
            include_actions=include_actions,
            include_settable=include_settable,
        )
        nodes = snapshot.nodes
        self._last_app = info
        self._last_windows = self.windows(info["pid"])
        state: dict[str, Any] = {
            "app": info,
            "nodes": nodes,
            "text": self._render_tree(
                nodes, truncated=snapshot.node_cut or snapshot.depth_cut or snapshot.read_cut
            ),
            "windows": self._last_windows,
            "coverage": {"complete": not (snapshot.node_cut or snapshot.depth_cut or snapshot.read_cut),
                         "node_cut": snapshot.node_cut, "depth_cut": snapshot.depth_cut,
                         "read_cut": snapshot.read_cut},
        }
        if snapshot.read_failure is not None:
            state["coverage"]["read_failure"] = snapshot.read_failure
        if screenshot:
            try:
                self._last_screenshot = self.capture_screenshot(
                    app, window_index=window_index
                )
                state["screenshot"] = self._last_screenshot
            except MacOSError as exc:
                state["screenshot"] = None
                state["screenshot_error"] = str(exc)
        else:
            state["screenshot"] = None
        return state

    snapshot = get_app_state

    def state(
        self,
        app: str | int,
        *,
        query: str | None = None,
        window_id: int | None = None,
        diff: bool | None = None,
        max_nodes: int | None = None,
    ) -> AppState:
        """One window of ``app`` as compact text, a line per control:
        ``[12] button "All Clear"``. The focused window unless
        ``window_id`` names another.

        An id names the same control in later calls and later runs, for
        this agent (``agent_id``) and this launch of the app, also after its
        label changes in place inside the window, as All Clear turning
        Clear; ``state[12]`` is its match for ``click(element=)``,
        ``ax.perform`` or ``ax.set``. Ids belong to one window: another
        window's id is refused, naming its ``window_id``. Unlabeled layout
        groups fold into their children, and controls scrolled out of the
        window are counted, not listed.

        Reading the text (``print``, ``str``, ``.text``) makes it this
        agent's last look at the window. ``state[12]`` refuses an id whose
        role or label changed since that look, an unlabeled one whose line
        changed at all, or one no read of this window showed, until this
        state is read; a labeled control whose value, selection or enabled
        flag alone changed is handed out. With a named agent, ``diff=True``, its
        default there unless ``whole_looks`` is set, then returns only what
        changed since the last look (``~`` changed, ``+`` added, removed ids),
        or the whole window when that is shorter.
        ``query`` shows only the lines that mention it, their ancestors, and
        small subtrees, from the whole window, scrolled out or not; when none
        has all its words, those with some, each once and alone; it
        leaves the last look as it was, and only the ids it shows count as
        read."""
        self._ensure_accessibility()
        if query is not None and not isinstance(query, str):
            raise MacOSError("query must be a string", code=ErrorCode.BAD_REQUEST)
        if max_nodes is not None and (isinstance(max_nodes, bool) or not isinstance(max_nodes, int) or max_nodes < 1):
            raise MacOSError("max_nodes must be a positive integer", code=ErrorCode.BAD_REQUEST)
        _, info = self._resolve_app(app)
        pid = int(info["pid"])
        window = self._state_window(pid, window_id)
        frame, _ = self._window_geometry(window)
        number = self._ax_window_id(window)
        shadow_key = str(number) if number is not None else None
        snapshot = None
        tree_rev = 0
        if max_nodes is None and shadow_key is not None:
            requested_set = set(_STATE_ATTRIBUTES) | {"AXRole", "AXChildren", "AXWindows"}
            batch_attrs, value_attrs = _guarded_reads(tuple(requested_set))
            child_batch_attrs = tuple(a for a in batch_attrs if a != "AXWindows")
            active_mapping = tuple((src, dst) for src, dst in _AX_NODE_MAPPING.items() if src in requested_set)

            def _refresh_leaf(elem: Any, old_node: dict[str, Any]) -> dict[str, Any] | None:
                raw, failures = self._read_guarded(
                    elem, batch_attrs if old_node.get("depth") == 0 else child_batch_attrs, value_attrs
                )
                if any(int(err) == AS.kAXErrorInvalidUIElement for err in failures.values()):
                    return None
                if any(int(err) == AS.kAXErrorInvalidUIElement for err in raw.failures.values()):
                    return None
                non_finite: list[str] = []
                updated: dict[str, Any] = {
                    "element_index": old_node["element_index"],
                    "depth": old_node["depth"],
                    "role": self._lenient_json(raw, "AXRole", non_finite) or old_node.get("role"),
                }
                for source, target in active_mapping:
                    value = self._lenient_json(raw, source, non_finite)
                    if value not in (None, "", [], {}):
                        updated[target] = value
                if non_finite:
                    updated["non_finite"] = non_finite
                return updated

            cached = self._shadow_tree.try_get(pid, shadow_key, refresh_node=_refresh_leaf)
            if cached is not None:
                self._elements = dict(cached.elements)
                snapshot = _TreeSnapshot(
                    nodes=cached.nodes,
                    node_cut=cached.node_cut,
                    depth_cut=cached.depth_cut,
                    read_cut=cached.read_cut,
                    read_failure=cached.read_failure,
                    unread=list(cached.unread),
                )
                tree_rev = cached.tree_rev
        if snapshot is None:
            snapshot = self._snapshot_tree(
                window, max_depth=None, max_nodes=max_nodes, include_menu_bar=False,
                attributes=_STATE_ATTRIBUTES, include_actions=False, include_settable=False,
                skip_unseen=True,
            )
            if max_nodes is None and shadow_key is not None:
                tree_rev = self._shadow_tree.store(
                    pid,
                    shadow_key,
                    nodes=snapshot.nodes,
                    elements=self._elements,
                    complete=not (snapshot.node_cut or snapshot.depth_cut or snapshot.unread),
                    node_cut=snapshot.node_cut,
                    depth_cut=snapshot.depth_cut,
                    read_cut=snapshot.read_cut,
                    unread=tuple(snapshot.unread),
                    read_failure=snapshot.read_failure,
                )
        self._last_app = info
        place = self._memory_place(pid)
        agent_id = place[1]
        root = snapshot.nodes[0] if snapshot.nodes else {}
        title = root.get("title", "")
        # A sheet has no title: a file picker on one is described as "open".
        shown_title = title or root.get("description", "")
        # Without a window server number, only the title tells two windows apart.
        window_key = str(number) if number is not None else f"{root.get('role')}:{root.get('subrole', '')}:{title}"
        # A label that did not read shortens one line; children that did
        # not read may hide a subtree, which a diff would call removed, and
        # a control that moved, which `build_lines` would take as relabelled.
        complete = not (snapshot.node_cut or snapshot.depth_cut or snapshot.unread)
        with Memory.locked(*place) as memory:
            held = memory.window(window_key)
            prev_next_id = memory.next_id
            prev_ids_len = len(held.ids)
            lines, offscreen, memory.next_id, slots = build_lines(
                snapshot.nodes, held.ids, memory.next_id, frame, held.slots if complete else {}, window_key,
                unread=snapshot.unread, cut=snapshot.node_cut,
            )
            if memory.next_id != prev_next_id or len(held.ids) != prev_ids_len:
                held.dirty = True
            previous = held.look
            seen, known, typed = memory.seen(window_key), held.marks, frozenset(held.typed)
        header = f"{info['name']} window {json.dumps(shown_title, ensure_ascii=False)}" + (
            f" (window_id {number})" if number is not None else ""
        )
        focused = self._copy_attribute(self._application_element(pid), "AXFocusedUIElement")
        focus = next(
            (line.id for line in lines if focused is not None and self._elements[line.node["element_index"]] == focused),
            None,
        )
        if focus is not None:
            header += f"\nFocused: [{focus}]"
        notes: list[str] = []
        if not complete:
            notes.append(
                f"[Tree incomplete: stopped at max_nodes={max_nodes}; pass a larger max_nodes, "
                "or use mac.see for what is missing.]" if snapshot.node_cut else
                "[Tree incomplete: part of the window did not answer; "
                "use mac.see for what is missing.]"
            )
        look = [(line.id, line.render(), out) for line, out in zip(lines, offscreen, strict=True)]
        marks = {line.id: line.mark for line in lines}
        if query is not None:
            body, shows = project(lines, query)
        else:
            visible = [(element_id, text) for element_id, text, out in look if not out]
            body = [text for _, text in visible]
            shows = {element_id for element_id, _ in visible}
            hidden = sum(offscreen)
            if hidden:
                notes.append(f"{hidden} more controls lie outside the window; scroll, or pass query= to find them.")
            # Without a name, another agent's look could be the baseline.
            wants_changes = not self.whole_looks if diff is None else diff
            if wants_changes and agent_id and complete and previous is not None:
                changes = state_diff(
                    [(element_id, text) for element_id, text, out in previous if not out],
                    visible, {element_id for element_id, _, _ in look},
                )
                if changes is not None and len(changes) < len("\n".join(body)):
                    body = [changes]

        def remember() -> None:
            with Memory.locked(*place) as memory:
                if query is None and complete:
                    memory.remember(window_key, look, slots, marks)
                else:
                    memory.glance(
                        window_key, {element_id: text for element_id, text, _ in look if element_id in shows}, marks,
                    )

        def owner(element_id: int) -> int | None:
            with Memory.locked(*place) as memory:
                window = memory.window_of(element_id)
            return int(window) if window is not None and window != window_key and window.isdigit() else None

        matches: dict[int, Mapping[str, JSONValue]] = {}
        for line in lines:
            node = line.node
            matches[line.id] = self._match(node, pid, number)
        read = {line.id: line.text for line in lines}
        return AppState(
            "\n".join([header, *body, *notes]), matches, complete=complete, lines=read,
            seen=seen, shows=shows, on_show=remember, owner=owner,
            latest=self._state_reads.latest((pid, window_key), Read(read, marks, complete)), window_id=number,
            marks=marks, known=known, nodes=snapshot.nodes, typed=typed,
            outside=frozenset(element_id for element_id, _, out in look if out),
            tree_rev=tree_rev,
        )

    def _match(self, node: Mapping[str, JSONValue], pid: int, window_id: int | None) -> _OwnedMatch:
        """One node of a window's walk as the match a verb takes for ``element``."""
        match = {"element_index": node["element_index"], "role": node["role"], "pid": pid}
        match.update({key: node[key] for key in ("title", "identifier", "description", "frame") if key in node})
        if window_id is not None:
            match["window_id"] = window_id
        return _OwnedMatch(match, self)

    def _state_window(self, pid: int, window_id: int | None) -> object:
        """The AX window `state` reads: ``window_id``'s, or else the
        focused, main, or first window of ``pid``."""
        if window_id is not None:
            window = self._numbered_window(pid, window_id)
            if window is not None:
                return window
            raise MacOSError(
                f"Process {pid} shows no Accessibility window {window_id} on this Space",
                code=ErrorCode.BAD_REQUEST, details={"pid": pid, "window_id": window_id},
            )
        root = self._application_element(pid)
        for name in ("AXFocusedWindow", "AXMainWindow"):
            window = self._copy_attribute(root, name)
            if window is not None and self._is_ax_element(window):
                return window
        windows = self._ax_windows(pid)
        if not windows:
            raise MacOSError(
                f"Process {pid} shows no window on this Space", code=ErrorCode.UNSUPPORTED_OP,
                details={"pid": pid},
            )
        return windows[0]

    def _note_typed(self, pid: int, window_id: int | None, element: object | None) -> None:
        """Note that this agent typed into or set ``element`` of window
        ``window_id``: a kept id lets that text field's value change until
        the agent's next look there (`state`). A field a label names no
        state could tell apart, so nothing is noted for one without."""
        if window_id is None or element is None or not self._is_ax_element(element):
            return
        role = self._copy_attribute(element, "AXRole")
        if role not in TEXT_INPUT_ROLES:
            return
        label = next(
            (value for value in (self._copy_attribute(element, name) for name in ("AXTitle", "AXDescription"))
             if isinstance(value, str) and value.strip()),
            None,
        )
        if label is None:
            return
        with Memory.locked(*self._memory_place(pid)) as memory:
            memory.typed_into(str(window_id), field_key(str(role), label))

    def _memory_place(self, pid: int) -> tuple[Path, str | None, int, float]:
        """Where `Memory.locked` keeps this agent's (``agent_id``) ids and
        last looks at the windows of ``pid``: a directory a launch of the app."""
        identity = self._overlay.identity
        agent_id = identity.agent_id if identity is not None else None
        return Path(user_temp_dir()) / "macos-harness-state", agent_id, pid, _process_start_time(pid)

    def text(
        self, app: str | int, *, query: str | None = None, window_id: int | None = None
    ) -> WindowText:
        """The text in one window of ``app``, read from its pixels by Apple
        Vision, a line each: ``[t3] "Continue"``, top to bottom and left to
        right. For a window accessibility cannot see into, such as iPhone
        Mirroring, a canvas, or an image. The window is the one `see`
        captures unless ``window_id`` names another; one off screen reads
        as it last drew.

        ``text["t3"]`` is the line's match for ``click(element=)``, which
        reads that box again just before it clicks and refuses, clicking
        nothing, once its text changed or the window moved. Printing a
        read (``print``, ``str``, ``.text``) makes the lines it shows this
        agent's last look at the window, as with `state`; before this read
        is printed, as in a later run, ``text[3]`` refuses when t3 is not
        the line that look showed, at the same place in the window. ``query``
        shows only the lines that hold it, or else any of its words of
        three letters or more."""
        self._ensure_screen_recording()
        if query is not None and not isinstance(query, str):
            raise MacOSError("query must be a string", code=ErrorCode.BAD_REQUEST)
        _, info = self._resolve_app(app)
        window = self._app_window(info, window_id, 0)
        number = int(window["window_id"])
        # Vision misses small text drawn a pixel per point, as on iPhone
        # Mirroring's scaled-down screen.
        captured = self._window_image(number, max_width=None, max_height=None)
        self._last_app = info
        pid = int(info["pid"])
        place = self._memory_place(pid)
        with Memory.locked(*place) as memory:
            seen = memory.window(str(number)).texts

        def remember(shown: Mapping[str, Match]) -> None:
            with Memory.locked(*place) as memory:
                memory.remember_text(str(number), shown)

        return window_text(
            recognize(captured.image, captured.bounds),
            header=f"{info['name']} window {json.dumps(window['title'], ensure_ascii=False)} "
            f"(window_id {number})",
            query=query, pid=pid, window_id=number, window=captured.bounds, seen=seen, remember=remember,
        )

    # --- AX actions ------------------------------------------------------

    def _element(self, element_index: ElementRef) -> Any:
        """The element an index from this run names, or that a match
        describes (`_find_again`); a search result stands for its one match."""
        if names_text_line(element_index):
            raise MacOSError(
                "A line mac.text read is not an accessibility element: only click(element=) "
                "and do.click(element=) take one, as the match text[3] returns",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "element"},
            )
        if isinstance(element_index, SearchMatches):
            if len(element_index) != 1:
                listed = "; ".join(self._match_summary(match) for match in element_index)
                raise MacOSError(
                    f"Expected one element but got a search result with "
                    f"{len(element_index)} matches; pass matches[0], or narrow "
                    f"the search{': ' + listed if listed else ''}",
                    code=ErrorCode.BAD_REQUEST,
                    details={"parameter": "element_index", "found": len(element_index)},
                )
            element_index = element_index[0]
        if isinstance(element_index, Mapping):
            index = element_index.get("element_index")
            if (
                isinstance(element_index, _OwnedMatch) and element_index.owner is self
                and isinstance(index, int) and index in self._elements
            ):
                return self._elements[index]
            return self._find_again(element_index)
        try:
            return self._elements[int(element_index)]
        except (KeyError, ValueError, TypeError) as exc:
            raise MacOSError(
                f"Unknown element index {element_index!r}; an index lasts only "
                "until the next search or snapshot in the same macos-harness "
                "run. Pass the match itself, which finds the element again in "
                "any run, or query again",
                code=ErrorCode.ELEMENT_UNKNOWN,
                details={"element_index": element_index},
            ) from exc

    def _find_again(self, match: Mapping[str, JSONValue]) -> object:
        """The element ``match`` describes -- a match a search returned, in
        this run or an earlier one -- searched for again in its app: the
        one element of its role and labels or, among several, the one at
        its frame. An index cannot outlive its run; a match can."""
        pid, role = match.get("pid"), match.get("role")
        if not isinstance(pid, int) or not isinstance(role, str):
            raise MacOSError(
                "An element passed as a match needs the pid and role its "
                "search returned",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "element_index"},
            )
        title, identifier, description = (
            value if isinstance(value, str) and value else None
            for value in (
                match.get("title"), match.get("identifier"), match.get("description")
            )
        )
        found = self.ax_search(
            app_pid=pid,
            search_key=_SEARCH_KEY_OF_ROLE.get(role, role),
            title=title,
            identifier=identifier,
            description=description,
            limit=-1,
            attributes=("AXRole", "AXFrame"),
            include_actions=False,
            reset_elements=False,
        )
        same = [candidate for candidate in found if candidate.get("role") == role]
        frame = match.get("frame")
        if frame is not None and (len(same) > 1 or not found.complete):
            same = [candidate for candidate in same if candidate.get("frame") == frame]
        scope = match.get("window_id")
        scoped = isinstance(scope, int) and not isinstance(scope, bool)
        located: list[dict[str, JSONValue]] = []
        if len(same) > 1 or scoped:
            located = self._candidate_windows(pid, same)
            if scoped:
                kept = [index for index, window in enumerate(located) if window["window_id"] == scope]
                same, located = [same[index] for index in kept], [located[index] for index in kept]
        if len(same) != 1:
            label = title or identifier or description or "untitled"
            where = f" in window {scope}" if scoped else ""
            if len(same) > 1:
                where += " in windows " + ", ".join(
                    f"{window['window_id'] or '(no id)'} {window['title']!r}" for window in located
                )
            raise MacOSError(
                f"Found {len(same)} {role} {label!r} in process {pid}{where} where "
                "the match needs exactly one; add the window_id of the one you "
                "mean to the match, or query it again",
                code=ErrorCode.ELEMENT_UNKNOWN,
                details={"pid": pid, "role": role, "found": len(same), "windows": located},
            )
        return self._elements[int(same[0]["element_index"])]

    def _candidate_windows(
        self, pid: int, candidates: Sequence[Mapping[str, JSONValue]]
    ) -> list[dict[str, JSONValue]]:
        """The window each of ``pid``'s ``candidates`` sits in: its title,
        and the window server's id for it, or None where it cannot be told.
        The id is the AX window's own number, else the one window whose
        bounds match the AX window's frame; tabs of one window share a
        frame, so only the number tells them apart."""
        read: list[tuple[JSONValue, JSONValue, int | None]] = []
        for candidate in candidates:
            element = self._elements[int(candidate["element_index"])]
            window = self._copy_attribute(element, "AXWindow") if self._is_ax_element(element) else None
            local = window is not None and self._is_ax_element(window)
            raw: Mapping[str, object] = self._copy_attributes(window, ("AXTitle", "AXFrame")) if local else {}
            read.append((
                self._lenient_json(raw, "AXTitle", []), self._lenient_json(raw, "AXFrame", []),
                self._ax_window_id(window) if local else None,
            ))
        listed = [
            self._window_entry(value)
            for value in self._server_windows(on_screen_only=False)
            if int(value.get(AS.kCGWindowOwnerPID, -1)) == pid
        ] if any(number is None and isinstance(frame, Mapping) for _, frame, number in read) else []
        located: list[dict[str, JSONValue]] = []
        for title, frame, number in read:
            ids = [number] if number is not None else [
                entry["window_id"]
                for entry in listed
                if isinstance(frame, Mapping)
                and all(abs(frame[key] - entry["bounds"][key]) < 1 for key in entry["bounds"])
            ]
            located.append({"window_id": ids[0] if len(ids) == 1 else None, "title": title})
        return located

    def _remember_element(self, element: Any) -> int:
        index = self._element_seq
        self._element_seq += 1
        self._elements[index] = element
        return index

    def _local_element(self, element_index: ElementRef) -> Any:
        """Resolve element_index to a local AXUIElement; never a native handle."""
        element = self._element(element_index)
        if not self._is_ax_element(element):
            raise MacOSError(
                f"Element {element_index} is a native agent handle; this "
                "operation is local-only and unsupported for native handles",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"element_index": element_index},
            )
        return element

    def _resolved_native_client(self) -> NativeClient | None | _Unresolved:
        """Return the already-resolved client or ``auto`` fallback, or
        ``_UNRESOLVED`` when a fresh ``agent.launch()`` attempt is still
        needed -- including when the cached client's connection already
        failed, which ``_acquire_native`` then replaces.

        Raises directly for the four states that must never fall through
        to another launch attempt: this call crossed a fork boundary (see
        ``_check_native_owner``, checked first so a forked child's copy
        of ``_native_client`` is never silently handed back to it), this
        instance's ``close()`` already ran, ``backend == "native"``
        already knows the agent is unavailable from an earlier call, or
        ``backend == "auto"`` has a cached failure that is not an
        ``AgentUnavailableError`` (a hard handshake/protocol mismatch
        never becomes fallback-eligible just because a later call asks
        again).
        """
        self._check_native_owner()
        client = self._native_client
        if client is not None and client.connected:
            return client
        if self._native_closed:
            raise MacOSError(
                "This MacOS instance's close() already tore down its "
                f"native agent child; construct a new MacOS to use "
                f"backend={self._backend!r} again",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"backend": self._backend},
            )
        if self._native_error is not None:
            from . import agent

            if self._backend == "auto" and isinstance(
                self._native_error, agent.AgentUnavailableError
            ):
                return None
            raise self._native_error
        return _UNRESOLVED

    def _acquire_native(self) -> NativeClient | None:
        """Lazily launch this instance's own private native agent child.

        Returns the connected, handshake-verified client, or ``None``
        when ``backend == "auto"`` and the agent could not be made
        available at all — an ``AgentUnavailableError`` ``agent.launch()``
        raised before a real handshake response was ever received (no
        override, bundled, or buildable executable; a spawn failure; or
        the child crashing, closing its socket, or never answering
        before its own timeout). ``backend == "native"`` always raises
        instead of returning ``None``.

        Every other native failure — a protocol-version mismatch or an
        ``expected_pid`` identity mismatch discovered by the very
        handshake the freshly spawned child just answered — means a real
        response already came back from *some* process, so it hard-fails
        even under ``auto`` rather than silently falling back to what
        could be a wrong or unexpected agent. Every ``agent.launch()``
        failure is cached here, so repeated calls never re-attempt a
        launch already known to fail; only ``AgentUnavailableError`` is
        ever fallback-eligible under ``auto`` -- a cached hard mismatch
        keeps raising on every later call instead of silently spawning
        another child.

        Concurrent first use from multiple threads on the same instance
        launches exactly one child: the actual launch only ever happens
        while holding ``self._native_lock``, and every caller re-checks
        under that lock in case another thread already resolved (or
        failed) it while this one was waiting.

        A session whose connection failed after its handshake -- a reply
        that timed out, an agent that exited -- is closed and dropped on
        the next call, which launches a fresh agent, or under ``auto``
        falls back when none can start. The call that hit the failure
        already raised it; nothing it sent is ever retried.

        Each ``MacOS`` instance launches — and, via ``close()``, tears
        down — its own private child, never a client shared with any
        other instance or process.

        Ownership transfer from a successful ``agent.launch()`` into
        this instance's own storage (``_native_session_box``,
        ``_native_client``) is itself ``BaseException``-safe: a
        ``KeyboardInterrupt`` landing after ``launch()`` has already
        returned a live session but before that storage step finishes
        would otherwise orphan it -- a real child process this instance
        never records anywhere, so nothing (not even ``close()``) would
        ever reap it. Any such interruption instead clears whatever
        partial state was written, closes that exact session, and
        re-raises unchanged.
        """
        resolved = self._resolved_native_client()
        if resolved is not _UNRESOLVED:
            return resolved
        from . import agent

        with self._native_lock:
            resolved = self._resolved_native_client()
            if resolved is not _UNRESOLVED:
                return resolved
            dead, self._native_session_box[0] = self._native_session_box[0], None
            self._native_client = None
            if dead is not None:
                dead.close()
            try:
                session = agent.launch()
            except Exception as exc:
                self._native_error = exc
                if self._backend == "auto" and isinstance(
                    exc, agent.AgentUnavailableError
                ):
                    return None
                raise
            try:
                self._native_session_box[0] = session
                self._native_client = session.client
            except BaseException:
                self._native_session_box[0] = None
                self._native_client = None
                session.close()
                raise
            return self._native_client

    def _intern_native_match(self, raw: dict[str, Any], client: Any) -> dict[str, Any]:
        """Turn one wire match descriptor into a client-side element_index."""
        from .native import _NativeHandle

        match = dict(raw)
        handle = match.pop("handle")
        sentinel = _NativeHandle(client, handle, client.generation)
        match["element_index"] = self._remember_element(sentinel)
        return match

    def _native_query(
        self,
        client: Any,
        *,
        pid: int,
        search_key: str,
        text: str | None,
        exact: _ExactSelector,
        visible_only: bool,
        limit: int,
        direction: str,
        immediate_descendants_only: bool,
        attributes: Iterable[str],
        include_actions: bool,
        max_nodes: int | None,
        reset_elements: bool,
        messaging_timeout: float | None,
        enhance: bool,
    ) -> SearchMatches:
        if reset_elements:
            self._elements = {}
        params = {
            "app_pid": pid,
            "search_key": search_key,
            "text": text,
            "title": exact.title,
            "identifier": exact.identifier,
            "description": exact.description,
            "visible_only": bool(visible_only),
            "limit": int(limit),
            "direction": direction,
            "immediate_descendants_only": bool(immediate_descendants_only),
            "attributes": [str(item) for item in attributes],
            "include_actions": bool(include_actions),
            # None leaves the node budget to the agent, whose own ceiling
            # a cut walk reports through ``complete``.
            "max_nodes": max_nodes,
            "reset_elements": bool(reset_elements),
            "messaging_timeout": messaging_timeout,
            "enhance": bool(enhance),
        }
        result = client.query(params)
        return SearchMatches(
            (self._intern_native_match(raw, client) for raw in result.matches),
            complete=result.complete,
            visited=result.visited,
        )

    def _native_press(
        self,
        client: Any,
        *,
        pid: int,
        search_key: str,
        text: str | None,
        exact: _ExactSelector,
        visible_only: bool,
        direction: str,
        immediate_descendants_only: bool,
        attributes: Iterable[str],
        max_nodes: int | None,
        timeout: float,
        deadline: _Deadline,
        single_attempt: bool,
        interval: float,
    ) -> dict[str, Any]:
        """Press via the agent, retrying only a not-yet-unique match.

        Mirrors ``ax_wait``'s own deadline/retry shape: ``element.unknown``
        is the one outcome ``PressCoordinator`` (agent-side) guarantees
        happens before any ``AXPress`` is ever dispatched -- no match, or
        one match from a search an exact selector needs complete -- so it
        is the only failure retried here, from one monotonic deadline.
        Every other code -- ``focus.changed`` (the press already
        happened), ``permission.accessibility``, or any
        transport/protocol failure whose relation to dispatch is unknown
        -- propagates immediately: retrying those could fire ``AXPress``
        a second time. A timeout carries the agent's last reason
        (``complete``, ``visited``) beside ``max_nodes``.
        """
        self._hold_before_input(pid)
        self._elements = {}
        params = {
            "app_pid": pid,
            "search_key": search_key,
            "text": text,
            "title": exact.title,
            "identifier": exact.identifier,
            "description": exact.description,
            "visible_only": bool(visible_only),
            "direction": direction,
            "immediate_descendants_only": bool(immediate_descendants_only),
            "attributes": [str(item) for item in attributes],
            "include_actions": True,
            "max_nodes": max_nodes,
            "reset_elements": True,
            "messaging_timeout": None,
            "enhance": True,
            "action_deadline": None if single_attempt else deadline.expires_at,
        }
        last_details: dict[str, JSONValue] | None = None
        while True:
            if not single_attempt:
                deadline.check_dispatch(last_details)
            try:
                match = client.press(params)
            except MacOSError as exc:
                if exc.code != ErrorCode.ELEMENT_UNKNOWN.value:
                    raise
                last_details = {
                    "timeout": timeout,
                    "pid": pid,
                    "max_nodes": max_nodes,
                    **exc.details,
                }
                deadline.check_dispatch(last_details)
                time.sleep(min(interval, deadline.remaining()))
                continue
            return self._intern_native_match(match, client)

    def _describe_element(
        self,
        element: Any,
        element_index: int,
        *,
        attributes: Iterable[str],
        include_actions: bool,
    ) -> dict[str, Any]:
        requested = tuple(
            dict.fromkeys(("AXRole", *(str(item) for item in attributes)))
        )
        raw, _ = self._read_guarded(element, *_guarded_reads(requested))
        non_finite: list[str] = []
        node: dict[str, Any] = {
            "element_index": element_index,
            "role": self._lenient_json(raw, "AXRole", non_finite),
        }
        for source, target in _AX_NODE_MAPPING.items():
            if source not in requested:
                continue
            value = self._lenient_json(raw, source, non_finite)
            if value not in (None, "", [], {}):
                node[target] = value
        extra = {
            name: value
            for name in requested
            if name not in _AX_NODE_MAPPING and name != "AXRole"
            for value in (self._lenient_json(raw, name, non_finite),)
            if value not in (None, "", [], {})
        }
        if extra:
            node["attributes"] = extra
        if non_finite:
            node["non_finite"] = non_finite
        if include_actions:
            actions = self._actions(element)
            if actions:
                node["actions"] = actions
        return node

    def get(
        self, element_index: ElementRef, attribute: str = "AXValue", *, missing_ok: bool = False
    ) -> Any:
        """Read one attribute; missing_ok permits absence, never a failed read."""
        element = self._element(element_index)
        if not self._is_ax_element(element):
            try:
                return element.client.get(element, attribute)
            except MacOSError as exc:
                error = exc.details.get("ax_error")
                if missing_ok and isinstance(error, int) and _ax_absent(error):
                    return None
                raise
        error, value = AS.AXUIElementCopyAttributeValue(element, attribute, None)
        if missing_ok and _ax_absent(error):
            return None
        if error != _AX_SUCCESS:
            raise _ax_error(
                f"Read {attribute} from element {element_index}",
                error,
                element_index=element_index,
                attribute=attribute,
            )
        return self._jsonable(value)

    def get_attributes(
        self, element_index: ElementRef, attributes: Iterable[str]
    ) -> dict[str, Any | None]:
        """Read multiple raw AX attributes with Apple's batch API."""
        element = self._element(element_index)
        if not self._is_ax_element(element):
            return element.client.get_attributes(element, tuple(attributes))
        return {
            name: self._jsonable(value)
            for name, value in self._copy_attributes(element, attributes).items()
        }

    def ax_search(
        self,
        *,
        element_index: int | None = None,
        app: str | int | None = None,
        app_pid: int | None = None,
        search_key: str = "AXAnyTypeSearchKey",
        text: str | None = None,
        title: str | None = None,
        identifier: str | None = None,
        description: str | None = None,
        visible_only: bool = False,
        limit: int = -1,
        direction: str = "next",
        immediate_descendants_only: bool = False,
        attributes: Iterable[str] = _AX_ATTRIBUTES,
        include_actions: bool = True,
        max_nodes: int | None = None,
        reset_elements: bool = True,
        messaging_timeout: float | None = None,
        enhance: bool = True,
        field_text: bool = False,
    ) -> SearchMatches:
        """Search a Chromium/WebKit AX subtree, including virtualized nodes.

        ``text`` is the app's own substring search; with ``field_text`` it
        also finds a native text field by what it holds, as `state` prints
        it. ``title``,
        ``identifier`` and ``description`` are exact: a match must carry
        that attribute with exactly that value. With any of them set the
        app's search is asked for every candidate, or up to ``max_nodes``
        when given, which are then judged here. The result's ``complete``
        says whether it holds every match in scope.
        """
        exact = _ExactSelector.parse(
            title=title, identifier=identifier, description=description
        )
        attributes = tuple(str(item) for item in attributes)
        if exact.active and max_nodes is not None and max_nodes <= 0:
            raise MacOSError(
                "AX search max_nodes must be positive with an exact selector",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "max_nodes", "value": max_nodes},
            )
        if element_index is not None and (app is not None or app_pid is not None):
            raise MacOSError(
                "AX search element_index cannot be combined with app",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "element_index"},
            )
        if app is not None and app_pid is not None:
            raise MacOSError(
                "AX search accepts app or app_pid, not both",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "app_pid"},
            )

        role = _role_filter(search_key)
        if element_index is None and self._backend != "python" and role != "AXWindow":
            native_pid = app_pid if app_pid is not None else self._pid(app)
            if native_pid is None:
                raise MacOSError(
                    "AX search requires an app or a prior app snapshot",
                    code=ErrorCode.BAD_REQUEST,
                    details={"parameter": "app"},
                )
            client = self._acquire_native()
            if client is not None:
                if direction.casefold() not in {"next", "previous"}:
                    raise MacOSError(
                        "AX search direction must be 'next' or 'previous'",
                        code=ErrorCode.BAD_REQUEST,
                        details={"parameter": "direction", "value": direction},
                    )
                found = self._native_query(
                    client,
                    pid=native_pid,
                    search_key=search_key if role is None else "AXAnyTypeSearchKey",
                    text=text,
                    exact=exact,
                    visible_only=visible_only,
                    limit=limit if role is None else -1,
                    direction=direction.casefold(),
                    immediate_descendants_only=immediate_descendants_only,
                    attributes=attributes,
                    include_actions=include_actions,
                    max_nodes=max_nodes,
                    reset_elements=reset_elements,
                    messaging_timeout=messaging_timeout,
                    enhance=enhance,
                )
                return _with_pid(_in_closed_menus(
                    found if role is None else _of_role(found, role, limit), search_key
                ), native_pid, self)

        self._ensure_accessibility()
        if element_index is None:
            pid = app_pid if app_pid is not None else self._pid(app)
            if pid is None:
                raise MacOSError(
                    "AX search requires an app or a prior app snapshot",
                    code=ErrorCode.BAD_REQUEST,
                    details={"parameter": "app"},
                )
            root = self._application_element(
                pid,
                messaging_timeout=messaging_timeout,
                enhance=enhance,
            )
        else:
            pid = None
            root = self._local_element(element_index)
        if reset_elements:
            self._elements = {}

        directions = {
            "next": "AXDirectionNext",
            "previous": "AXDirectionPrevious",
        }
        try:
            ax_direction = directions[direction.casefold()]
        except KeyError as exc:
            raise MacOSError(
                "AX search direction must be 'next' or 'previous'",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "direction", "value": direction},
            ) from exc
        if role == "AXWindow" and element_index is None:
            return _with_pid(self._window_search(
                root,
                text=text,
                exact=exact,
                visible_only=visible_only,
                limit=limit,
                direction=direction,
                attributes=attributes,
                include_actions=include_actions,
            ), pid, self)
        # With an exact selector or a role Apple has no search key for,
        # the app's search only narrows; the judgement happens here, so
        # ask for every candidate (or the ``max_nodes`` given) and apply
        # ``limit`` after judging.
        judged = tuple(dict.fromkeys((*exact.attributes, *(() if role is None else ("AXRole",)))))
        requested_limit = (-1 if max_nodes is None else max_nodes) if judged else int(limit)
        predicate: dict[str, Any] = {
            "AXSearchKey": search_key if role is None else "AXAnyTypeSearchKey",
            "AXVisibleOnly": bool(visible_only),
            "AXResultsLimit": requested_limit,
            "AXDirection": ax_direction,
            "AXImmediateDescendantsOnly": bool(immediate_descendants_only),
        }
        if text is not None:
            predicate["AXSearchText"] = str(text)
        error, values = AS.AXUIElementCopyParameterizedAttributeValue(
            root, "AXUIElementsForSearchPredicate", predicate, None
        )
        if error == AS.kAXErrorParameterizedAttributeUnsupported:
            return _with_pid(_in_closed_menus(self._bounded_ax_search(
                root,
                search_key=search_key,
                text=text,
                exact=exact,
                visible_only=visible_only,
                limit=limit,
                direction=direction,
                immediate_descendants_only=immediate_descendants_only,
                attributes=attributes,
                include_actions=include_actions,
                max_nodes=max_nodes,
                labelled_by_value=_VALUE_LABELLED | _READABLE_FIELDS if field_text else _VALUE_LABELLED,
            ), search_key), pid, self)
        if error != _AX_SUCCESS:
            raise _ax_error("AXUIElementsForSearchPredicate", error, element_index=element_index)

        candidates = [
            element for element in values or [] if self._is_ax_element(element)
        ]
        described = tuple(dict.fromkeys((*attributes, *exact.attributes)))
        matches: list[dict[str, Any]] = []
        read_complete = True
        for element in candidates:
            if judged:
                raw = self._copy_attributes(element, judged)
                read_complete = read_complete and raw.conclusive
                if role is not None and raw.get("AXRole") != role:
                    continue
                fields = {
                    _AX_NODE_MAPPING[name]: self._jsonable(value)
                    for name, value in raw.items()
                    if name in _AX_NODE_MAPPING
                }
                if not exact.matches(fields):
                    continue
            index = self._remember_element(element)
            matches.append(
                self._describe_element(
                    element,
                    index,
                    attributes=described,
                    include_actions=include_actions,
                )
            )
        cut = 0 <= limit < len(matches)
        if cut:
            del matches[limit:]
        # The app returns at most ``requested_limit`` candidates and says
        # nothing more, so a full page may hide more; a short page is all
        # there was.
        complete = (
            requested_limit < 0 or len(candidates) < requested_limit
        ) and not cut and read_complete
        return _with_pid(_in_closed_menus(
            SearchMatches(matches, complete=complete, visited=len(candidates)), search_key
        ), pid, self)

    def _window_search(
        self,
        root: object,
        *,
        text: str | None,
        exact: _ExactSelector,
        visible_only: bool,
        limit: int,
        direction: str,
        attributes: Iterable[str],
        include_actions: bool,
    ) -> SearchMatches:
        """The windows of the app ``root`` is that match, from its list of
        them (``AXWindows``): an app's own search finds what its windows
        hold, not the windows. ``text`` is a substring of a window's title,
        description, or identifier, case ignored; ``visible_only`` leaves
        out a minimized window."""
        windows = [
            window
            for window in self._copy_attribute(root, "AXWindows", checked=True) or ()
            if self._is_ax_element(window)
        ]
        if direction.casefold() == "previous":
            windows.reverse()
        needle = text.casefold() if text is not None else None
        described = tuple(dict.fromkeys((*attributes, *exact.attributes)))
        result_limit = len(windows) if limit < 0 else int(limit)
        matches: list[dict[str, JSONValue]] = []
        read_complete = True
        cut = False
        for window in windows:
            raw = self._copy_attributes(
                window, ("AXMinimized", "AXTitle", "AXDescription", "AXIdentifier")
            )
            read_complete = read_complete and raw.conclusive
            fields = {
                _AX_NODE_MAPPING[name]: self._jsonable(value)
                for name, value in raw.items()
                if name in _AX_NODE_MAPPING
            }
            if (
                (visible_only and bool(raw.get("AXMinimized")))
                or (needle is not None and not any(
                    isinstance(value, str) and needle in value.casefold()
                    for value in fields.values()
                ))
                or not exact.matches(fields)
            ):
                continue
            if len(matches) >= result_limit:
                cut = True
                break
            matches.append(
                self._describe_element(
                    window,
                    self._remember_element(window),
                    attributes=described,
                    include_actions=include_actions,
                )
            )
        return SearchMatches(matches, complete=read_complete and not cut, visited=len(windows))

    def _bounded_ax_search(
        self,
        root: Any,
        *,
        search_key: str,
        text: str | None,
        exact: _ExactSelector,
        visible_only: bool,
        limit: int,
        direction: str,
        immediate_descendants_only: bool,
        attributes: Iterable[str],
        include_actions: bool,
        max_nodes: int | None,
        labelled_by_value: Container[str] = _VALUE_LABELLED,
    ) -> SearchMatches:
        """Search a small ordinary AX tree when optimized search is unavailable.

        The walk reads only what judging a node takes -- its role, whether
        it is hidden, and the requested attributes a match can rest on.
        A control of a role in ``labelled_by_value``, as a static text, reads
        as its value, so a text search reads that when needed even if the
        returned attributes omit values; a secure field's never. Each match is
        described afresh, so the remaining attributes cost nothing per node.
        A search for what is on screen (`_on_screen_only`) leaves out
        what closed menus hold. The walk numbers nodes into a table of its
        own; only matches get handles, as on the optimized path, so a search
        that keeps earlier handles grows the registry by what it returns.
        """
        if max_nodes is not None and max_nodes <= 0:
            raise MacOSError(
                "AX fallback max_nodes must be positive",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "max_nodes", "value": max_nodes},
            )
        role = _AX_SEARCH_ROLES.get(search_key, _role_filter(search_key))
        if role is None and search_key != "AXAnyTypeSearchKey":
            raise MacOSError(
                f"AX fallback does not support {search_key!r}",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"search_key": search_key},
            )
        result_limit = None if limit < 0 else int(limit)
        if result_limit == 0:
            return SearchMatches(complete=False, visited=0)

        needle = text.casefold() if text is not None else None
        attributes = tuple(str(item) for item in attributes)
        described = tuple(dict.fromkeys((*attributes, *exact.attributes)))
        traversal_attributes = tuple(
            dict.fromkeys(
                (
                    *(name for name in attributes if name in _AX_MATCH_ATTRIBUTES),
                    *exact.attributes,
                    "AXHidden",
                )
            )
        )
        held = self._elements
        try:
            snapshot = self._snapshot_tree(
                root,
                max_depth=1 if immediate_descendants_only else None,
                max_nodes=max_nodes,
                include_menu_bar=True,
                attributes=traversal_attributes,
                include_actions=False,
                include_settable=False,
                skip_unseen=_on_screen_only(visible_only, search_key),
            )
            walked = self._elements
        finally:
            self._elements = held
        nodes = snapshot.nodes[1:]
        if direction.casefold() == "previous":
            nodes.reverse()

        matches: list[dict[str, Any]] = []
        cut = False
        read_complete = True
        read_static_labels = needle is not None and "AXValue" not in traversal_attributes
        for node in nodes:
            if (
                (role is not None and node.get("role") != role)
                or (visible_only and bool(node.get("hidden")))
                or not exact.matches(node)
            ):
                continue
            values = tuple(node.get(_AX_NODE_MAPPING[name]) for name in _AX_MATCH_ATTRIBUTES)
            text_matches = needle is None or any(
                needle in str(value).casefold()
                for value in values
                if value not in (None, "")
            )
            if not text_matches and read_static_labels and node.get("role") in labelled_by_value:
                reading, unread = self._read_guarded(
                    walked[int(node["element_index"])],
                    () if node.get("role") in _VALUE_LABELLED else ("AXRole", "AXSubrole"), ("AXValue",),
                )
                read_complete = read_complete and reading.conclusive and not unread
                value = reading.get("AXValue")
                text_matches = needle is not None and value not in (None, "") and needle in str(value).casefold()
            if not text_matches:
                continue
            if result_limit is not None and len(matches) >= result_limit:
                cut = True
                break
            element = walked[int(node["element_index"])]
            matches.append(
                self._describe_element(
                    element,
                    self._remember_element(element),
                    attributes=described,
                    include_actions=include_actions,
                )
            )
        # A depth cut only matters when the walk was meant to go deep: an
        # immediate-descendants search stops at depth 1 by design.
        complete = (
            not cut
            and read_complete
            and not snapshot.node_cut
            and not snapshot.read_cut
            and (immediate_descendants_only or not snapshot.depth_cut)
        )
        return SearchMatches(matches, complete=complete, visited=len(snapshot.nodes))

    @staticmethod
    def _normalize_apps(
        apps: str | int | Iterable[str | int] | None,
    ) -> tuple[str, ...] | None:
        apps = validate_scope(app=None, all_apps=False, apps=apps, required=False)
        if apps is None:
            return None
        values = (apps,) if isinstance(apps, (str, int)) else apps
        return tuple(str(value).strip() for value in values)

    def _resolve_apps(self, selectors: tuple[str, ...] | None) -> list[dict[str, Any]]:
        if selectors is None:
            return self.list_apps()
        resolved: list[dict[str, Any]] = []
        seen: set[int] = set()
        for selector in selectors:
            _, info = self._resolve_app(selector)
            pid = int(info["pid"])
            if pid in seen:
                continue
            seen.add(pid)
            resolved.append(info)
        return resolved

    def _unanswered_pids(self, pids: Iterable[int]) -> frozenset[int]:
        """The apps among ``pids`` that cannot answer Accessibility now.

        A process that is not serving Accessibility -- a web content
        helper, a command-line tool registered as an app -- fails a search
        only after the full cross-app messaging timeout, every sweep, one
        after another. One cheap read of every app at once finds them in
        about one timeout together, so a sweep can skip them. The native
        backend asks its agent, which holds the Accessibility trust.
        """
        pids = tuple(pids)
        if self._backend != "python":
            client = self._acquire_native()
            if client is not None:
                return client.unanswered_apps(pids, _AX_CROSS_APP_MESSAGING_TIMEOUT)
        # PyObjC binds framework symbols lazily, and two threads binding
        # the same one at once can fail with KeyError: bind them here,
        # on one thread, before fanning out.
        create = AS.AXUIElementCreateApplication
        set_timeout = AS.AXUIElementSetMessagingTimeout
        copy_value = AS.AXUIElementCopyAttributeValue
        cannot_complete = AS.kAXErrorCannotComplete

        def silent(pid: int) -> bool:
            element = create(pid)
            set_timeout(element, _AX_CROSS_APP_MESSAGING_TIMEOUT)
            error, _ = copy_value(element, "AXRole", None)
            return error == cannot_complete

        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=_AX_PROBE_WORKERS) as pool:
            quiet = tuple(pool.map(silent, pids))
        return frozenset(pid for pid, is_silent in zip(pids, quiet, strict=True) if is_silent)

    @staticmethod
    def _onscreen_window_owners() -> frozenset[int]:
        """The pids that own a window on screen now."""
        values = AS.CGWindowListCopyWindowInfo(
            AS.kCGWindowListOptionOnScreenOnly, AS.kCGNullWindowID
        )
        return frozenset(int(value[AS.kCGWindowOwnerPID]) for value in values or ())

    @classmethod
    def _ax_scope(
        cls,
        *,
        app: str | int | None,
        all_apps: bool,
        apps: str | int | Iterable[str | int] | None,
        text: str | None,
        exact: _ExactSelector,
    ) -> tuple[tuple[str, ...] | None, bool]:
        apps = validate_scope(app=app, all_apps=all_apps, apps=apps, required=False)
        selectors = cls._normalize_apps(apps)
        cross_process = all_apps or selectors is not None
        if cross_process and not text and not exact.active:
            raise MacOSError(
                "Cross-app AX search requires non-empty text or an exact selector",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "text"},
            )
        return selectors, cross_process

    def _search_root(
        self,
        *,
        app: str | int | None,
        cross_process: bool,
        window_id: int | None,
        within: ElementRef | None,
    ) -> tuple[object, int] | None:
        """The element a wait or press scoped to one window or element
        searches under, and the process it belongs to; None when neither
        ``window_id`` nor ``within`` scopes it. ``window_id`` is the
        window server's number, as `windows` lists it, of a window of
        ``app`` (or of its owner, with no ``app``); ``within`` is a match
        or index, such as a sheet's, whose subtree alone is searched."""
        if window_id is None and within is None:
            return None
        if window_id is not None and within is not None:
            raise MacOSError(
                "Pass window_id or within, not both",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "within"},
            )
        if cross_process:
            raise MacOSError(
                "window_id and within scope a search to one app's window or element; "
                "they cannot be combined with all_apps or apps",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "window_id" if within is None else "within"},
            )
        if within is not None:
            root = self._local_element(within)
            pid = self._element_pid(within)
            if pid is None:
                raise MacOSError(
                    "Which app the within element is in is unknown; pass a match a search returned",
                    code=ErrorCode.BAD_REQUEST,
                    details={"parameter": "within"},
                )
            if app is not None and self._pid(app) != pid:
                raise MacOSError(
                    f"The within element is in process {pid}, not {app!r}",
                    code=ErrorCode.BAD_REQUEST,
                    details={"parameter": "within", "pid": pid},
                )
            return root, pid
        assert window_id is not None
        if app is None:
            app = self._described_window(window_id)["pid"]
        pid = self._pid(app)
        assert pid is not None
        return self._state_window(pid, window_id), pid

    def _scoped(
        self, matches: SearchMatches, pid: int, window_id: int | None
    ) -> SearchMatches:
        """``matches`` of a search under one window or element (`_search_root`),
        each naming its process and, under a window, that window's id, so a
        later run finds it again there (`_find_again`)."""
        if window_id is not None:
            for match in matches:
                match["window_id"] = window_id
        return _with_pid(matches, pid, self)

    def _match_window_id(self, match: Mapping[str, JSONValue]) -> int | None:
        """The window server's number for the window ``match``'s element
        sits in: the one it names, else the one Accessibility gives for its
        ``AXWindow``; None for an agent's handle or where neither says."""
        named = match.get("window_id")
        if isinstance(named, int) and not isinstance(named, bool):
            return named
        index = match.get("element_index")
        element = self._elements.get(index) if isinstance(index, int) else None
        if element is None or not self._is_ax_element(element):
            return None
        window = self._copy_attribute(element, "AXWindow")
        return None if window is None else self._ax_window_id(window)

    def ax_search_all(
        self,
        *,
        apps: str | int | Iterable[str | int] | None = None,
        search_key: str = "AXAnyTypeSearchKey",
        text: str | None = None,
        title: str | None = None,
        identifier: str | None = None,
        description: str | None = None,
        visible_only: bool = True,
        limit: int | None = None,
        direction: str = "next",
        immediate_descendants_only: bool = False,
        attributes: Iterable[str] = _AX_SAFE_ATTRIBUTES,
        include_actions: bool = False,
        max_nodes: int | None = None,
    ) -> SearchMatches:
        """Search selected running AX trees without activation.

        The result is ``complete`` only when every app was searched to
        completion and a ``limit`` given did not stop the sweep early. A broad
        sweep for what is on screen (`_on_screen_only`, no ``apps``)
        counts an app it cannot search as a gap only while the app has a
        window on screen; what such an app draws outside its windows -- a
        Dock tile, a menu bar extra -- goes unchecked. Explicit ``apps``
        failures raise; a broad sweep raises its first error only when no
        app was searched.
        """
        exact = _ExactSelector.parse(
            title=title, identifier=identifier, description=description
        )
        if self._backend == "python":
            self._ensure_accessibility()
        if not text and not exact.active:
            raise MacOSError(
                "Cross-app AX search requires non-empty text or an exact selector",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "text"},
            )
        if direction.casefold() not in {"next", "previous"}:
            raise MacOSError(
                "AX search direction must be 'next' or 'previous'",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "direction", "value": direction},
            )
        if max_nodes is not None and max_nodes <= 0:
            raise MacOSError(
                "AX fallback max_nodes must be positive",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "max_nodes", "value": max_nodes},
            )
        if limit is not None and limit <= 0:
            raise MacOSError(
                "Cross-app AX search limit must be positive",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "limit", "value": limit},
            )

        selectors = self._normalize_apps(apps)
        infos = self._resolve_apps(selectors)
        strict = selectors is not None
        on_screen = not strict and _on_screen_only(visible_only, search_key)
        # A broad sweep skips the apps that cannot answer instead of
        # waiting out each one's timeout.
        silent = (
            frozenset()
            if strict
            else self._unanswered_pids(int(info["pid"]) for info in infos)
        )
        # What an app shows lives in its windows on screen, so a sweep of
        # what is on screen loses nothing to an app without one, bar what
        # it draws elsewhere (see above).
        showing = self._onscreen_window_owners() if on_screen else frozenset()
        self._elements = {}
        matches = SearchMatches(complete=True, visited=0)
        first_error: MacOSError | None = None
        searched = False

        def unsearched(pid: int, error: MacOSError) -> None:
            nonlocal first_error
            if first_error is None:
                first_error = error
            if not on_screen or pid in showing:
                matches.complete = False
                matches.unanswered += 1

        for info in infos:
            remaining = None if limit is None else limit - len(matches)
            if remaining == 0:
                # Apps after this one were never searched.
                matches.complete = False
                break
            pid = int(info["pid"])
            if pid in silent:
                unsearched(pid, _ax_error("Read AXRole", AS.kAXErrorCannotComplete, pid=pid))
                continue
            try:
                app_matches = self.ax_search(
                    app_pid=pid,
                    search_key=search_key,
                    text=text,
                    title=title,
                    identifier=identifier,
                    description=description,
                    visible_only=visible_only,
                    limit=-1 if remaining is None else remaining,
                    direction=direction,
                    immediate_descendants_only=immediate_descendants_only,
                    attributes=attributes,
                    include_actions=include_actions,
                    max_nodes=max_nodes,
                    reset_elements=False,
                    messaging_timeout=_AX_CROSS_APP_MESSAGING_TIMEOUT,
                    enhance=False,
                )
            except AccessibilityPermissionError:
                raise
            except MacOSError as exc:
                if strict:
                    raise MacOSError(
                        f"AX search failed for {info['name']} ({info['pid']}): {exc}",
                        code=exc.code,
                        details={**exc.details, "app": info},
                    ) from exc
                unsearched(pid, exc)
                continue
            searched = True
            matches.complete = matches.complete and app_matches.complete
            if not app_matches.complete:
                matches.partial.append(info["name"])
            matches.visited += app_matches.visited
            for match in app_matches:
                match["app"] = dict(info)
                matches.append(match)
        if not searched and first_error is not None:
            raise first_error
        return matches

    def ax_query(
        self,
        *,
        app: str | int | None = None,
        all_apps: bool = False,
        apps: str | int | Iterable[str | int] | None = None,
        element_index: int | None = None,
        search_key: str = "AXAnyTypeSearchKey",
        text: str | None = None,
        title: str | None = None,
        identifier: str | None = None,
        description: str | None = None,
        visible_only: bool = True,
        limit: int | None = None,
        direction: str = "next",
        immediate_descendants_only: bool = False,
        attributes: Iterable[str] = _AX_SAFE_ATTRIBUTES,
        include_actions: bool = False,
        max_nodes: int | None = None,
    ) -> SearchMatches:
        """Search once under the scope rules `ax_wait` polls with.

        ``app`` -- or, with no scope, ``element_index`` or the last app --
        is one `ax_search`. ``all_apps=True`` or ``apps`` is one
        `ax_search_all`, whose matches name their owner under ``"app"``.
        Unset, ``limit`` and ``max_nodes`` cut nothing.
        """
        exact = _ExactSelector.parse(
            title=title, identifier=identifier, description=description
        )
        selectors, cross_process = self._ax_scope(
            app=app, all_apps=all_apps, apps=apps, text=text, exact=exact
        )
        if not cross_process:
            return self.ax_search(
                element_index=element_index,
                app=app,
                search_key=search_key,
                text=text,
                title=title,
                identifier=identifier,
                description=description,
                visible_only=visible_only,
                limit=-1 if limit is None else limit,
                direction=direction,
                immediate_descendants_only=immediate_descendants_only,
                attributes=attributes,
                include_actions=include_actions,
                max_nodes=max_nodes,
            )
        if element_index is not None:
            raise MacOSError(
                "AX search element_index cannot be combined with all_apps or apps",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "element_index"},
            )
        return self.ax_search_all(
            apps=selectors,
            search_key=search_key,
            text=text,
            title=title,
            identifier=identifier,
            description=description,
            visible_only=visible_only,
            limit=limit,
            direction=direction,
            immediate_descendants_only=immediate_descendants_only,
            attributes=attributes,
            include_actions=include_actions,
            max_nodes=max_nodes,
        )

    @staticmethod
    def _match_summary(match: dict[str, Any]) -> str:
        owner = match.get("app")
        app_name = (
            owner.get("name", "current app")
            if isinstance(owner, dict)
            else "current app"
        )
        role = str(match.get("role") or "AXUnknown")
        label = str(
            match.get("title")
            or match.get("description")
            or match.get("identifier")
            or "untitled"
        )
        summary = f"{app_name}: {role} {label!r}"
        frame = match.get("frame")
        if isinstance(frame, dict) and all(
            isinstance(frame.get(key), (int, float)) for key in ("x", "y", "width", "height")
        ):
            summary += " at ({x:.0f}, {y:.0f}) {width:.0f}x{height:.0f}".format(**frame)
        enabled = match.get("enabled")
        if isinstance(enabled, bool):
            summary += ", enabled" if enabled else ", disabled"
        return summary

    @staticmethod
    def _settle_tie(
        matches: SearchMatches,
        *,
        text: str | None,
        limit: int | None,
        strict: bool,
        actionable: bool,
    ) -> dict[str, JSONValue] | None:
        """The one match a tie of several settles on, when the search
        shows no other can be.

        Only a search no ``limit`` stopped (an unread match could tie
        too) and, under an exact selector (``strict``), a complete one
        can settle a tie. ``text`` is a substring search, so
        "Allow" also finds "Don't Allow": the one title or description
        equal to ``text`` -- whole and case-sensitive, like ``title=`` --
        wins first. For an action (``actionable``), the one enabled match
        among those labelled exactly ``text``, or among all matches when
        none is, wins next: a sheet can keep disabled twins of its "Done"
        button, and a press on one does nothing. The label decides first,
        so a disabled "Allow" is never traded for an enabled "Don't
        Allow". A title of the menu bar never competes with a control for an
        action: "File" in the menu a page opened is not the app's File menu,
        which `menu` opens. Anything else stays ambiguous.
        """
        if (limit is not None and len(matches) >= limit) or (strict and not matches.complete):
            return None
        candidates = list(matches)
        if actionable:
            candidates = [match for match in candidates if match.get("role") != "AXMenuBarItem"] or candidates
            if len(candidates) == 1:
                return candidates[0]
        if text:
            labelled = [
                match
                for match in candidates
                if text in (match.get("title"), match.get("description"))
            ]
            if len(labelled) == 1:
                return labelled[0]
            candidates = labelled or candidates
        if actionable:
            enabled = [match for match in candidates if match.get("enabled") is not False]
            if len(enabled) == 1:
                return enabled[0]
        return None

    def ax_wait(
        self,
        *,
        app: str | int | None = None,
        all_apps: bool = False,
        apps: str | int | Iterable[str | int] | None = None,
        search_key: str = "AXAnyTypeSearchKey",
        text: str | None = None,
        title: str | None = None,
        identifier: str | None = None,
        description: str | None = None,
        visible_only: bool = True,
        direction: str = "next",
        immediate_descendants_only: bool = False,
        attributes: Iterable[str] = _AX_SAFE_ATTRIBUTES,
        include_actions: bool = False,
        max_nodes: int | None = None,
        enhance: bool = True,
        timeout: float = 5.0,
        interval: float = 0.1,
        actionable: bool = False,
        several: bool = False,
        explain: bool = True,
        window_id: int | None = None,
        within: ElementRef | None = None,
    ) -> dict[str, Any]:
        """Wait for exactly one AX match and fail closed on ambiguity.

        ``several`` only asks whether anything matches: the first of
        several is returned, and ``text`` also finds a field by what it
        holds, as `state` prints it.

        ``window_id`` searches only that window of the app, and ``within``
        only under that element, as a sheet: identical buttons in two
        windows, or in a sheet and the window behind it, are told apart
        that way. Without either, an ambiguity error names each match's
        ``window_id``.

        With an exact selector (``title``/``identifier``/``description``),
        a single match requires a complete search to rule out a twin.
        Substring-only waits retain best-effort uniqueness within the
        returned results. When ``text`` finds several matches, the only
        one labelled exactly ``text`` wins, and for a caller about to act
        on the match (``actionable``) the only enabled one after that
        (see `_settle_tie`). A search the app did not answer in time
        (AXError -25204) is a poll that found nothing yet. A timeout in one
        app names the query and its poll count and, with ``explain``, what
        the app shows instead (`_wait_clues`). Between searches in one app
        the wait rests up to ``interval``, and searches again as soon as
        the app reports a change, though never sooner than the last
        search took, nor than half an ``interval`` while the app keeps
        changing (`AppChanges`).
        """
        exact = _ExactSelector.parse(
            title=title, identifier=identifier, description=description
        )
        selectors, cross_process = self._ax_scope(
            app=app,
            all_apps=all_apps,
            apps=apps,
            text=text,
            exact=exact,
        )
        if not math.isfinite(timeout) or timeout < 0:
            raise MacOSError(
                "AX wait timeout must be finite and non-negative",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "timeout", "value": timeout},
            )
        if not math.isfinite(interval) or interval <= 0:
            raise MacOSError(
                "AX wait interval must be finite and positive",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "interval", "value": interval},
            )
        scope = self._search_root(
            app=app, cross_process=cross_process, window_id=window_id, within=within
        )
        if scope is not None:
            app = scope[1]

        from ._ax_changes import AppChanges

        # Text is a substring search, so a wait for "Allow" also finds
        # "Don't Allow": reading every match lets `_settle_tie` settle
        # that tie from this one search. Without text, a second match
        # already proves ambiguity.
        limit = None if text else 2
        deadline = time.monotonic() + timeout
        polls = 0
        with AppChanges(interval) as changes:
            while True:
                polls += 1
                started = time.monotonic()
                try:
                    if cross_process:
                        matches = self.ax_search_all(
                            apps=selectors,
                            search_key=search_key,
                            text=text,
                            title=title,
                            identifier=identifier,
                            description=description,
                            visible_only=visible_only,
                            limit=limit,
                            direction=direction,
                            immediate_descendants_only=immediate_descendants_only,
                            attributes=attributes,
                            include_actions=include_actions,
                            max_nodes=max_nodes,
                        )
                    else:
                        matches = self.ax_search(
                            app=app if scope is None else None,
                            element_index=None if scope is None else self._remember_element(scope[0]),
                            search_key=search_key,
                            text=text,
                            title=title,
                            identifier=identifier,
                            description=description,
                            visible_only=visible_only,
                            limit=-1 if limit is None else limit,
                            direction=direction,
                            immediate_descendants_only=immediate_descendants_only,
                            attributes=attributes,
                            include_actions=include_actions,
                            max_nodes=max_nodes,
                            enhance=enhance,
                            field_text=several,
                        )
                        if scope is not None:
                            matches = self._scoped(matches, scope[1], window_id)
                except MacOSError as exc:
                    if not _did_not_answer(exc):
                        raise
                    matches = _unanswered_search()
                if several and matches:
                    return matches[0]
                if len(matches) == 1 and (matches.complete or not exact.active):
                    return matches[0]
                if len(matches) > 1:
                    settled = self._settle_tie(
                        matches,
                        text=text,
                        limit=limit,
                        strict=exact.active,
                        actionable=actionable,
                    )
                    if settled is not None:
                        return settled
                    windows = [self._match_window_id(match) for match in matches]
                    summary = "; ".join(
                        self._match_summary(match)
                        + ("" if number is None else f" in window_id {number}")
                        for match, number in zip(matches, windows, strict=True)
                    )
                    narrow = "" if scope is not None else "; pass window_id= or within= to pick one"
                    # More than one match is the caller's search criteria being too loose,
                    # not an unknown element -- and not worth retrying, since a second
                    # identical search will not resolve the ambiguity either. Mirrors the
                    # native agent's `PressCoordinator`, which reports the same condition as
                    # `bad_request` rather than `element.unknown` for exactly this reason.
                    raise MacOSError(
                        f"AX wait found {len(matches)} matches: {summary}{narrow}",
                        code=ErrorCode.BAD_REQUEST,
                        details={
                            "count": len(matches),
                            "matches": [
                                {
                                    "element_index": match.get("element_index"),
                                    "role": match.get("role"),
                                    "title": match.get("title"),
                                    "description": match.get("description"),
                                    "enabled": match.get("enabled"),
                                    "frame": match.get("frame"),
                                    "app": match.get("app"),
                                    "window_id": number,
                                }
                                for match, number in zip(matches, windows, strict=True)
                            ],
                        },
                    )

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    query = _wait_query(
                        app=app, search_key=search_key, text=text, title=title,
                        identifier=identifier, description=description,
                        visible_only=visible_only,
                    )
                    sought = ", ".join(
                        f"{name}={value!r}" for name, value in query.items() if name != "visible_only"
                    )
                    tally = f" for {sought or 'any element'} after {polls} searches in {timeout:g}s"
                    details: dict[str, JSONValue] = {"timeout": timeout, "polls": polls, "query": query}
                    if matches.complete:
                        message, note = "AX wait timed out without a match" + tally, ""
                    else:
                        message = (
                            "AX wait timed out before a complete search confirmed "
                            "a unique match" + tally
                            if matches
                            else "AX wait timed out without a match" + tally
                            + "; the last search was incomplete"
                        )
                        note, gaps = _search_gaps(matches, max_nodes)
                        details.update(gaps)
                    if explain and not cross_process and not matches and not matches.unanswered:
                        hint, clues = self._wait_clues(
                            app=app, search_key=search_key, text=text, title=title,
                            identifier=identifier, description=description,
                            visible_only=visible_only, max_nodes=max_nodes, enhance=enhance,
                        )
                        note += hint
                        details.update(clues)
                    raise MacOSError(message + note, code=ErrorCode.TIMEOUT, details=details)
                changes.follow(matches.pid)
                changes.rest(
                    min(interval, remaining), at_least=min(time.monotonic() - started, interval)
                )

    def _wait_clues(
        self,
        *,
        app: str | int | None,
        search_key: str,
        text: str | None,
        title: str | None,
        identifier: str | None,
        description: str | None,
        visible_only: bool,
        max_nodes: int | None,
        enhance: bool,
    ) -> tuple[str, dict[str, JSONValue]]:
        """What a wait in one app that found nothing could see instead, for
        its timeout to say: the same query matching off screen or as
        another role (``elsewhere``), and the on-screen labels nearest what
        it sought (``nearest``), so a caller tells "not drawn yet" from
        "wrong words" without a screenshot. A clue search that fails adds
        nothing; labels come from titles, descriptions, and static text,
        never from an editable field's value."""
        role = _role_filter(search_key) or _AX_SEARCH_ROLES.get(search_key)
        note = ""
        clues: dict[str, JSONValue] = {}

        def search(
            *,
            search_key: str = "AXAnyTypeSearchKey",
            text: str | None = None,
            title: str | None = None,
            identifier: str | None = None,
            description: str | None = None,
            visible_only: bool,
            attributes: tuple[str, ...],
        ) -> SearchMatches:
            try:
                return self.ax_search(
                    app=app, search_key=search_key, text=text, title=title,
                    identifier=identifier, description=description,
                    visible_only=visible_only, attributes=attributes,
                    include_actions=False, max_nodes=max_nodes,
                    enhance=enhance, reset_elements=False,
                )
            except MacOSError:
                return SearchMatches(complete=False, visited=0)

        sought = text or title or description or identifier
        if sought and (visible_only or search_key != "AXAnyTypeSearchKey"):
            wider = search(
                text=text, title=title, identifier=identifier, description=description,
                visible_only=False, attributes=("AXRole", "AXTitle", "AXDescription", "AXFrame"),
            )
            if wider:
                clues["elsewhere"] = [
                    {name: value for name, value in match.items() if name not in {"element_index", "pid"}}
                    for match in wider
                ]
                where = (
                    f"of another role than {role}" if role and all(match.get("role") != role for match in wider)
                    else "off screen, hidden, or of another role"
                )
                note += (
                    f"; the same query matches {len(wider)} element(s) {where}: "
                    + "; ".join(_clue_summary(match, sought) for match in wider)
                    + ". Scroll to or reveal it, or change the role"
                )
        if sought:
            import difflib

            labels: dict[str, str] = {}
            for key, attributes in (
                ("AXAnyTypeSearchKey", ("AXRole", "AXTitle", "AXDescription")),
                ("AXStaticTextSearchKey", ("AXRole", "AXValue")),
            ):
                for match in search(search_key=key, visible_only=True, attributes=attributes):
                    for field in ("title", "description", "value"):
                        label = match.get(field)
                        if isinstance(label, str) and label.strip():
                            labels.setdefault(label.strip(), str(match.get("role")))
            folded = {label.casefold(): label for label in labels}
            nearest = [
                folded[label]
                for label in difflib.get_close_matches(sought.casefold(), folded, n=max(len(folded), 1), cutoff=0.5)
            ]
            if nearest:
                clues["nearest"] = [{"role": labels[label], "label": label} for label in nearest]
                note += "; nearest on screen: " + ", ".join(
                    f"{labels[label]} {label!r}" for label in nearest
                )
        return note, clues

    def ax_wait_gone(
        self,
        *,
        app: str | int | None = None,
        all_apps: bool = False,
        apps: str | int | Iterable[str | int] | None = None,
        search_key: str = "AXAnyTypeSearchKey",
        text: str | None = None,
        title: str | None = None,
        identifier: str | None = None,
        description: str | None = None,
        visible_only: bool = True,
        direction: str = "next",
        immediate_descendants_only: bool = False,
        attributes: Iterable[str] = _AX_SAFE_ATTRIBUTES,
        max_nodes: int | None = None,
        enhance: bool = True,
        timeout: float = 5.0,
        interval: float = 0.1,
        window_id: int | None = None,
        within: ElementRef | None = None,
    ) -> None:
        """Wait for an AX match to be absent in two consecutive polls.
        ``text`` counts a field that holds it as a match, as `state` prints it.

        ``window_id`` and ``within`` look only in that window or under that
        element, as `ax_wait` does; once it is gone, so is the match.

        Only a complete empty search counts as an empty poll: a walk that
        ``max_nodes`` cut short before finding anything, or a search the
        app did not answer in time, says nothing about the part it did not
        reach, so it resets the count. While the match is there, the wait
        searches again as soon as its app reports a change, as `ax_wait`
        does; the confirming poll still comes a full ``interval`` after
        the first empty one.
        """
        exact = _ExactSelector.parse(
            title=title, identifier=identifier, description=description
        )
        selectors, cross_process = self._ax_scope(
            app=app,
            all_apps=all_apps,
            apps=apps,
            text=text,
            exact=exact,
        )
        if not math.isfinite(timeout) or timeout < 0:
            raise MacOSError(
                "AX wait timeout must be finite and non-negative",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "timeout", "value": timeout},
            )
        if not math.isfinite(interval) or interval <= 0:
            raise MacOSError(
                "AX wait interval must be finite and positive",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "interval", "value": interval},
            )
        scope = self._search_root(
            app=app, cross_process=cross_process, window_id=window_id, within=within
        )

        from ._ax_changes import AppChanges

        deadline = time.monotonic() + timeout
        empty_polls = 0
        with AppChanges(interval) as changes:
            while True:
                started = time.monotonic()
                try:
                    if cross_process:
                        matches = self.ax_search_all(
                            apps=selectors,
                            search_key=search_key,
                            text=text,
                            title=title,
                            identifier=identifier,
                            description=description,
                            visible_only=visible_only,
                            limit=1,
                            direction=direction,
                            immediate_descendants_only=immediate_descendants_only,
                            attributes=attributes,
                            max_nodes=max_nodes,
                        )
                    else:
                        matches = self.ax_search(
                            app=app if scope is None else None,
                            element_index=None if scope is None else self._remember_element(scope[0]),
                            search_key=search_key,
                            text=text,
                            title=title,
                            identifier=identifier,
                            description=description,
                            visible_only=visible_only,
                            limit=1,
                            direction=direction,
                            immediate_descendants_only=immediate_descendants_only,
                            attributes=attributes,
                            max_nodes=max_nodes,
                            enhance=enhance,
                            field_text=True,
                        )
                        if scope is not None:
                            matches = self._scoped(matches, scope[1], window_id)
                except ApplicationNotFoundError:
                    if app is not None or (selectors is not None and len(selectors) == 1):
                        return
                    raise
                except MacOSError as exc:
                    if scope is not None and exc.details.get("ax_error") == AS.kAXErrorInvalidUIElement:
                        return
                    if not _did_not_answer(exc):
                        raise
                    matches = _unanswered_search()

                empty_polls = empty_polls + 1 if not matches and matches.complete else 0
                if empty_polls >= 2:
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    message = (
                        "AX wait timed out before two consecutive empty polls "
                        "confirmed the match was gone"
                    )
                    details: dict[str, JSONValue] = {
                        "timeout": timeout,
                        "consecutive_empty_polls": empty_polls,
                    }
                    if not matches and not matches.complete:
                        note, gaps = _search_gaps(matches, max_nodes)
                        message += note
                        details.update(gaps)
                    raise MacOSError(message, code=ErrorCode.TIMEOUT, details=details)
                if not empty_polls:
                    changes.follow(matches.pid)
                changes.rest(
                    min(interval, remaining),
                    at_least=interval if empty_polls else min(time.monotonic() - started, interval),
                )

    def ax_press(
        self,
        *,
        app: str | int | None = None,
        all_apps: bool = False,
        apps: str | int | Iterable[str | int] | None = None,
        search_key: str = "AXAnyTypeSearchKey",
        text: str | None = None,
        title: str | None = None,
        identifier: str | None = None,
        description: str | None = None,
        visible_only: bool = True,
        direction: str = "next",
        immediate_descendants_only: bool = False,
        attributes: Iterable[str] = _AX_SAFE_ATTRIBUTES,
        max_nodes: int | None = None,
        timeout: float = 5.0,
        interval: float = 0.1,
        window_id: int | None = None,
        within: ElementRef | None = None,
        _deadline: _Deadline | None = None,
    ) -> dict[str, Any]:
        """Press one unique AX target and detect foreground activation.

        Uniqueness follows `ax_wait`, which ``window_id`` and ``within``
        scope to one window or element: an exact selector is pressed only
        once a complete search has shown its single match. The deadline
        includes app resolution, agent setup, search, and the focus reading.
        A raw zero timeout allows one attempt without retry; a deadline
        inherited from `mac.do` must still have time before dispatch.
        """
        exact = _ExactSelector.parse(
            title=title, identifier=identifier, description=description
        )
        selectors, cross_process = self._ax_scope(
            app=app, all_apps=all_apps, apps=apps, text=text, exact=exact
        )
        if not math.isfinite(timeout) or timeout < 0:
            raise MacOSError(
                "AX press timeout must be finite and non-negative",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "timeout", "value": timeout},
            )
        if not math.isfinite(interval) or interval <= 0:
            raise MacOSError(
                "AX press interval must be finite and positive",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "interval", "value": interval},
            )
        single_attempt = _deadline is None and timeout == 0
        deadline = _deadline if _deadline is not None else _Deadline(timeout, time.monotonic)
        targeted = not cross_process and window_id is None and within is None
        if targeted and self._backend != "python" and _role_filter(search_key) is None:
            if direction.casefold() not in {"next", "previous"}:
                raise MacOSError(
                    "AX search direction must be 'next' or 'previous'",
                    code=ErrorCode.BAD_REQUEST,
                    details={"parameter": "direction", "value": direction},
                )
            target_pid = self._pid(app)
            if target_pid is None:
                raise MacOSError(
                    "AX press requires app, all_apps=True, or apps",
                    code=ErrorCode.BAD_REQUEST,
                    details={"parameter": "app"},
                )
            client = self._acquire_native()
            if client is not None:
                # A single agent-side search-then-press request settles
                # this directly; a client-side ax_wait traversal first
                # would just be a second, redundant round trip for the
                # same uniqueness check the agent already performs.
                match = self._native_press(
                    client,
                    pid=target_pid,
                    search_key=search_key,
                    text=text,
                    exact=exact,
                    visible_only=visible_only,
                    direction=direction.casefold(),
                    immediate_descendants_only=immediate_descendants_only,
                    attributes=attributes,
                    max_nodes=max_nodes,
                    timeout=timeout,
                    deadline=deadline,
                    single_attempt=single_attempt,
                    interval=interval,
                )
                self._pulse_element_pointer(self._show_element_pointer(match))
                return match

        if not single_attempt:
            deadline.check_dispatch()
        try:
            match = self.ax_wait(
                app=app,
                all_apps=all_apps,
                apps=selectors,
                search_key=search_key,
                text=text,
                title=title,
                identifier=identifier,
                description=description,
                visible_only=visible_only,
                direction=direction,
                immediate_descendants_only=immediate_descendants_only,
                attributes=attributes,
                include_actions=True,
                max_nodes=max_nodes,
                timeout=deadline.remaining(),
                interval=interval,
                actionable=True,
                window_id=window_id,
                within=within,
            )
        except MacOSError as exc:
            # A wait that ran out found no one match, so nothing was
            # pressed; its reason says so (`ops._sent_nothing`).
            if exc.code != ErrorCode.TIMEOUT.value or "reason" in exc.details:
                raise
            raise MacOSError(
                f"{exc}; nothing was pressed", code=exc.code,
                details={**exc.details, "reason": "no_match"},
            ) from exc
        owner = match.get("app")
        target_pid = int(owner["pid"]) if isinstance(owner, dict) else self._pid(app)
        if target_pid is None:
            raise MacOSError(
                "AX press requires app, all_apps=True, or apps",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "app"},
            )

        # Guard only after `AXPress` has returned: an action that raised
        # keeps its own error, so `FocusChangedError` from here always means
        # the press landed (`ops._press_acted` relies on that).
        before = self._frontmost_app()
        if not single_attempt:
            deadline.check_dispatch()
        if self._press_or_click(match, target_pid) == "click":
            match["via"] = "click"
        self._guard_focus(before, target_pid, "AX press")
        return match

    def _press_or_click(self, element: ElementRef, pid: int) -> str:
        """Press ``element`` in process ``pid``: by ``AXPress`` ("press"),
        or, for one that exposes no ``AXPress`` -- refused before anything
        was sent -- by selecting it, for a row of an app behind the person's
        that takes it ("select": macOS drops most clicks there), else
        by a `click` at its center ("click"), with every guard
        a click keeps: the person's pause, an element still moving or
        covered, a point outside the app's windows. A press that returned
        an AX error is never clicked too: it may have run (`perform_action`
        names the click to send once a look shows it did not)."""
        try:
            self.perform_action(element, "AXPress")
        except MacOSError as exc:
            if exc.code != ErrorCode.UNSUPPORTED_OP.value or "available_actions" not in exc.details:
                raise
        else:
            return "press"
        if self._select_row(element, pid):
            return "select"
        self.click(element=element, app=pid)
        return "click"

    def _select_row(self, element: ElementRef, pid: int) -> bool:
        """Select ``element``, a list's or table's row, as a click on it would,
        when ``pid`` is behind the person's app; whether it reads selected."""
        front = self._frontmost_app()
        row = self._element(element)
        if (
            (front is not None and int(front["pid"]) == pid)
            or not self._is_ax_element(row)
            or self._copy_attribute(row, "AXRole") != "AXRow"
            or not self._settable(row, "AXSelected")
        ):
            return False
        AS.AXUIElementSetAttributeValue(row, "AXSelected", True)
        return self._copy_attribute(row, "AXSelected") is True

    def set(
        self, element_index: ElementRef, value: object, attribute: str = "AXValue", *, confirm: bool = False
    ) -> dict[str, JSONValue]:
        """Set ``attribute`` of one element to ``value`` and return what
        it reads now (`_read_back`), with its window and the app in front,
        so a caller sees an app that took the set differently, or not at
        all, without another read."""
        if attribute == "AXSelectedTextRange" and isinstance(value, Mapping):
            location, length = value.get("location"), value.get("length")
            if (
                set(value) != {"location", "length"}
                or not isinstance(location, int) or isinstance(location, bool)
                or not isinstance(length, int) or isinstance(length, bool)
                or location < 0 or length < 0 or location + length > (1 << 63) - 1
            ):
                raise MacOSError(
                    "AXSelectedTextRange requires nonnegative integer location and length",
                    code=ErrorCode.BAD_REQUEST,
                )
        element = self._element(element_index)
        pid = self._element_pid(element_index)
        if attribute in _FOCUS_ATTRIBUTES:
            if attribute == "AXFrontmost":
                self._require_agents_app(pid, "bringing it forward")
            self._yield_to_person(pid, f"setting {attribute}", forward=attribute == "AXFrontmost")
        if isinstance(value, str):
            self._refuse_secret_input(pid, "set")
        self._hold_before_input(pid)
        self._show_element_pointer(element_index)
        window_id = self._element_window_id(element)
        if not self._is_ax_element(element):
            element.client.set(element, attribute, value)
        else:
            if attribute == "AXSelectedTextRange" and isinstance(value, Mapping):
                value = AS.AXValueCreate(AS.kAXValueCFRangeType, (location, length))
            error = AS.AXUIElementSetAttributeValue(element, attribute, value)
            if error != _AX_SUCCESS:
                raise _ax_error(
                    f"Set {attribute} on element {element_index}",
                    error,
                    element_index=element_index,
                    attribute=attribute,
                )
            if attribute == "AXValue" and confirm:
                self._confirm_value(element)
        if attribute in ("AXValue", "AXSelectedText"):
            self._note_typed(pid, window_id, element)
        return {
            "attribute": attribute, **self._read_back(element_index, attribute),
            "pid": pid, "window_id": window_id, "frontmost": self._frontmost_app(),
        }

    def _confirm_value(self, element: object) -> None:
        if "AXConfirm" in self._actions(element):
            AS.AXUIElementPerformAction(element, "AXConfirm")

    def _read_back(self, element_index: ElementRef, attribute: str) -> dict[str, JSONValue]:
        """``attribute`` as one element reads after a set: ``value``, or
        ``value_withheld`` for a secure text field's value, which is never
        read, or ``read_failure`` when the read failed; the set itself
        stands either way."""
        try:
            if attribute in _SENSITIVE_ATTRIBUTES and _secure(
                self.get_attributes(element_index, ("AXRole", "AXSubrole"))
            ):
                return {"value_withheld": "secure text field"}
            return {"value": self.get(element_index, attribute, missing_ok=True)}
        except MacOSError as exc:
            return {"read_failure": str(exc)}

    def _element_window_id(self, element: object) -> int | None:
        """The window server's number for the window a resolved
        ``element`` lies in; None for an agent's handle or where
        Accessibility names none."""
        if not self._is_ax_element(element):
            return None
        return self._ax_window_id(self._copy_attribute(element, "AXWindow"))

    set_value = set

    def perform_action(
        self, element_index: ElementRef, action: str = "AXPress"
    ) -> dict[str, JSONValue]:
        """Perform ``action`` on one element and return the action that
        ran, the window the element lay in before it, and the app in front
        after it, which says whether the action brought its app forward."""
        element = self._element(element_index)
        normalized = _ACTION_ALIASES.get(action.casefold(), action)
        pid = self._element_pid(element_index)
        role_before = (
            self._copy_attribute(element, "AXRole")
            if normalized == "AXPress" and self._is_ax_element(element)
            else None
        )
        if normalized == "AXShowMenu" or (
            normalized == "AXPress"
            and role_before in _MENU_ROLES
            and not self._page_draws_menu(element)
        ):
            self._await_person_pause("opening a menu")
        elif normalized != "AXScrollToVisible":
            self._yield_to_person(pid, f"performing {normalized} in the app in front")
        self._hold_before_input(pid)
        pointer_ref = element_index
        window_id = self._element_window_id(element)

        def performed() -> dict[str, JSONValue]:
            return {"action": normalized, "pid": pid, "window_id": window_id, "frontmost": self._frontmost_app()}

        if not self._is_ax_element(element):
            marked = self._show_element_pointer(pointer_ref)
            element.client.perform(element, normalized)
            self._pulse_element_pointer(marked and normalized == "AXPress")
            return performed()
        # Fast path: try standard AXPress directly without paying an extra CopyActionNames Mach IPC first.
        fast_error: int | None = None
        fast_marked = False
        if normalized == "AXPress":
            fast_marked = self._show_element_pointer(pointer_ref)
            error = AS.AXUIElementPerformAction(element, normalized)
            if error == _AX_SUCCESS or (role_before is not None and self._gone_after_action(element, error)):
                self._pulse_element_pointer(fast_marked)
                return performed()
            fast_error = error
        available = self._actions(element)
        if normalized not in available:
            named = [item for item in available if _action_name(item).casefold() == normalized.casefold()]
            if len(named) == 1:
                normalized = named[0]
                fast_error = None
        if normalized not in available:
            button = self._action_button(element, normalized)
            if button is None:
                raise MacOSError(
                    f"Element {element_index} does not expose {normalized!r}; available actions: {available}",
                    code=ErrorCode.UNSUPPORTED_OP,
                    details={
                        "element_index": element_index,
                        "action": normalized,
                        "available_actions": available,
                    },
                )
            element, normalized = button, "AXPress"
            fast_error = None
            fast_marked = False
            if self._overlay.identity is not None:
                pointer_ref = self._remember_element(element)
        if fast_error is not None:
            error = fast_error
            if self._gone_after_action(element, error):
                self._pulse_element_pointer(fast_marked)
                return performed()
        else:
            marked = fast_marked or self._show_element_pointer(pointer_ref)
            error = AS.AXUIElementPerformAction(element, normalized)
            if error == _AX_SUCCESS or self._gone_after_action(element, error):
                self._pulse_element_pointer(marked and normalized == "AXPress")
                return performed()
        hints = []
        if error == AS.kAXErrorCannotComplete:
            hints.append(
                "an app often stops answering while the action opens a "
                "menu or dialog, so it may have taken effect: look before "
                "you retry"
            )
        details: dict[str, object] = {"element_index": element_index, "action": normalized}
        if normalized == "AXPress" and pid is not None:
            details["click"] = {"element": element_index, "app": pid}
            hints.append(
                "the press may have run, so nothing clicks for it; once a look shows "
                f"it did nothing, mac.click(element=<this element>, app={pid}) clicks its center"
            )
        raise _ax_error(
            f"Perform {normalized} on element {element_index}",
            error,
            hint="; ".join(hints) or None,
            **details,
        )

    def _action_button(self, element: object, name: str) -> object | None:
        """The one button among ``element``'s children that a notification
        shows for an action its app added, as "Snooze", called ``name``."""
        found = [
            child
            for child in self._copy_attribute(element, "AXChildren") or ()
            for values in (self._copy_attributes(child, ("AXRole", "AXIdentifier", "AXTitle", "AXDescription")),)
            if values["AXRole"] == "AXButton"
            and str(values["AXIdentifier"]).casefold() == _NOTIFICATION_BUTTON
            and _button_name(values["AXTitle"], values["AXDescription"]).casefold() == name.casefold()
        ]
        return found[0] if len(found) == 1 else None

    @staticmethod
    def _gone_after_action(element: object, error: int) -> bool:
        """Whether an action that answered ``error`` took its own element
        away, which only an action the app ran can do.

        An app that tears a control down while handling its action may
        answer for an element that no longer exists: Secretive's sheet
        Delete button deleted the key and closed the sheet, yet answered
        AXPress with -25205. When the element's ``AXRole`` -- which every
        live element has -- then reads as gone (-25202) or missing
        (-25205), the action ran. An element still there, or an app that
        does not answer the read, keeps the error. An action refused up
        front (the element was already gone, the action is unsupported,
        Accessibility is off) never qualifies.
        """
        if error not in (
            AS.kAXErrorFailure,
            AS.kAXErrorCannotComplete,
            AS.kAXErrorAttributeUnsupported,
        ):
            return False
        read, _value = AS.AXUIElementCopyAttributeValue(element, "AXRole", None)
        return read in (AS.kAXErrorInvalidUIElement, AS.kAXErrorAttributeUnsupported)

    def _menu_item(
        self, pid: int, steps: Sequence[str | None], *, bar: str
    ) -> dict[str, JSONValue]:
        """The item ``steps`` lead to in ``pid``'s ``bar`` -- its
        ``AXMenuBar``, or ``AXExtrasMenuBar`` for its status items -- as
        a search match. Each step must name exactly one item, by title or
        description (`_menu_label`), among the items under the step
        before; a ``None`` step takes the only item there.
        """
        node, _ = self._menu_node(pid, steps, bar=bar)
        return self._describe_element(
            node,
            self._remember_element(node),
            attributes=(
                "AXTitle", "AXDescription", "AXEnabled",
                "AXMenuItemCmdChar", "AXMenuItemCmdModifiers",
            ),
            include_actions=False,
        )

    def _menu_node(
        self, pid: int, steps: Sequence[str | None], *, bar: str
    ) -> tuple[object, list[str]]:
        """The element `_menu_item` describes, no steps being ``bar``
        itself, with the title or description of each item on the way."""
        root = self._application_element(pid, enhance=False)
        node = self._copy_attributes(root, (bar,), checked=True).get(bar)
        names: list[str] = []
        for depth, step in enumerate(steps):
            entries = self._menu_entries(node)
            found = entries if step is None else [
                entry for entry in entries if _menu_label(step) in self._menu_labels(entry)
            ]
            if len(found) != 1:
                raise MacOSError(
                    _menu_miss(pid, steps[:depth], step, len(found), bar),
                    code=ErrorCode.ELEMENT_UNKNOWN,
                    details={"pid": pid, "step": depth, "found": len(found)},
                )
            node = found[0]
            labels = self._copy_attributes(node, ("AXTitle", "AXDescription"))
            names.append(str(labels["AXTitle"] or labels["AXDescription"] or ""))
        return node, names

    def menus(self, app: str | int, path: str | None = None) -> list[dict[str, JSONValue]]:
        """The items of ``app``'s menu that ``path`` names, as in ``"Edit"``
        or ``"File > Export"``; with no ``path``, the menus in its menu bar.

        Each item has its ``title``, ``enabled``, ``checked`` (a check mark
        beside it), ``shortcut`` in `key`'s syntax when it has one,
        ``submenu`` when it opens one, and the ``path`` `do.menu` presses.
        Separators are left out. Nothing opens, and nothing is pressed.
        """
        self._ensure_accessibility()
        _, info = self._resolve_app(app)
        steps = [] if path is None else _menu_steps(path, least=1)
        node, names = self._menu_node(int(info["pid"]), steps, bar="AXMenuBar")
        items: list[dict[str, JSONValue]] = []
        for entry in self._menu_entries(node):
            values = self._copy_attributes(entry, _MENU_LISTING_ATTRIBUTES)
            title = values["AXTitle"] or values["AXDescription"]
            if not isinstance(title, str) or not title:
                continue
            item: dict[str, JSONValue] = {
                "title": title,
                "enabled": values["AXEnabled"] is not False,
                "checked": bool(values["AXMenuItemMarkChar"]),
                "path": " > ".join((*names, title)),
            }
            shortcut = _menu_shortcut(values["AXMenuItemCmdChar"], values["AXMenuItemCmdModifiers"])
            if shortcut is not None:
                item["shortcut"] = shortcut
            if values["AXChildren"]:
                item["submenu"] = True
            items.append(item)
        return items

    def menu_index(self, app: str | int, *, refresh: bool = False) -> dict[str, JSONValue]:
        """Every item of ``app``'s menu bar, its submenus' too, read through
        Accessibility with no menu opened, the Apple menu left out. Each
        has its ``path`` for `do.menu`, ``enabled``, ``shortcut`` when it
        has one, and ``submenu`` when it opens one.

        The index is kept per bundle ID, version, and build under
        ``menus/`` in the harness's data folder, readable only by this
        user, and read again when the app's version changes or with
        ``refresh``; ``cached`` says which, ``read_at`` when. It holds
        what the menus showed then, window titles and history included.
        """
        self._ensure_accessibility()
        from .menu_index import read_index

        return read_index(self, app, refresh=refresh).to_json()

    def menu_search(
        self, text: str, *, app: str | int, limit: int | None = None, refresh: bool = False
    ) -> list[dict[str, JSONValue]]:
        """Every item of ``app``'s menus that matches ``text``, or the best
        ``limit`` when given, from `menu_index`, best first: an exact title
        or path first, then a title
        ``text`` starts, then one holding all its words, then a path that
        does. Each is found again in the menu bar now and carries its
        ``enabled`` from there; a cached index that finds nothing, or an
        item the menus no longer hold, is read again first.
        `do.menu_search` chooses the best one.
        """
        self._ensure_accessibility()
        from .menu_index import search

        return search(self, app, text, limit=limit, refresh=refresh)

    def _menu_find(
        self, pid: int, text: str
    ) -> tuple[dict[str, JSONValue], dict[str, JSONValue]]:
        from .menu_index import find

        return find(self, pid, text)

    def sdef(self, app: str | int) -> dict[str, JSONValue]:
        """``app``'s AppleScript dictionary, what `script` can ask of it:
        its ``commands`` with their ``direct`` parameter, ``parameters``,
        and ``result``; its ``classes`` with ``properties`` (``access``
        ``r`` is read-only), ``elements``, and the commands each
        ``responds_to``; and its ``enumerations``. Read from the app's
        bundle, installed or running, without launching it; an app with no
        dictionary raises `unsupported_op`.
        """
        from .sdef import dictionary

        if isinstance(app, int):
            path = self._resolve_app(app)[1]["path"]
        else:
            path = str(self._application_url(app).path())
        if not path:
            raise MacOSError(
                f"Process {app} has no app bundle to read a scripting dictionary from",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"app": app},
            )
        return dictionary(Path(path))

    def notifications(self) -> list[dict[str, JSONValue]]:
        """The banners and alerts Notification Center shows on screen now.

        Each has the ``app`` that sent it, its ``title``, ``subtitle``,
        and ``body`` (None where it shows none as a text of its own; the
        ``description`` of its ``element`` joins them all), the
        ``actions`` it takes, an alert's buttons, as "Snooze", among them,
        and its ``element``, the match `ax.perform` takes in this run or
        a later one: ``ax.perform(note["element"], "Close")`` dismisses
        it and brings nothing forward, while "Show" and "AXPress" open
        the app that sent it. Reading opens nothing. A read Notification
        Center cut short raises `ax.error`: a banner it left out may be on
        screen, so read again.
        """
        self._ensure_accessibility()
        _, info = self._resolve_app(_NOTIFICATION_CENTER)
        pid = int(info["pid"])
        snapshot = self._snapshot_tree(
            self._application_element(pid, enhance=False),
            max_depth=None,
            max_nodes=None,
            include_menu_bar=False,
            extra_attributes=("AXStackingIdentifier",),
            include_settable=False,
        )
        if snapshot.node_cut or snapshot.depth_cut or snapshot.read_cut:
            raise MacOSError(
                "Notification Center did not read in full, so a banner may be missing; read again",
                code=ErrorCode.AX_ERROR,
                details={
                    "node_cut": snapshot.node_cut,
                    "depth_cut": snapshot.depth_cut,
                    "read_cut": snapshot.read_cut,
                    "read_failure": snapshot.read_failure,
                },
            )
        nodes = snapshot.nodes
        found: list[dict[str, JSONValue]] = []
        for position, node in enumerate(nodes):
            stacked = node.get("attributes", {}).get("AXStackingIdentifier")
            if node.get("subrole") not in _NOTIFICATION_SUBROLES and not stacked:
                continue
            children = []
            for child in nodes[position + 1:]:
                if child["depth"] <= node["depth"]:
                    break
                if child["depth"] == node["depth"] + 1:
                    children.append(child)
            app, texts = _notification_texts(str(node.get("description", "")), children)
            buttons = [
                name
                for child in children
                if child.get("role") == "AXButton"
                and str(child.get("identifier", "")).casefold() == _NOTIFICATION_BUTTON
                and (name := _button_name(child.get("title"), child.get("description")))
            ]
            element: dict[str, JSONValue] = {
                "element_index": node["element_index"],
                "pid": pid,
                **{key: node[key] for key in ("role", "subrole", "identifier", "description", "frame") if key in node},
            }
            found.append(
                {
                    "app": app,
                    **{part: texts.get(part) for part in _NOTIFICATION_TEXTS},
                    "actions": [*(_action_name(action) for action in node.get("actions", [])), *buttons],
                    "element": _OwnedMatch(element, self),
                }
            )
        return found

    def _menu_labels(self, item: object) -> set[str]:
        """``item``'s title and description as `_menu_label` compares them."""
        names = self._copy_attributes(item, ("AXTitle", "AXDescription")).values()
        return {_menu_label(name) for name in names if isinstance(name, str)}

    def _menu_entries(self, node: object) -> list[object]:
        """The items one level below ``node``: a menu bar's own, or those
        of the menu a menu bar item or menu item opens. An app without
        the bar asked for, ``None``, has none."""
        if node is None:
            return []
        children = list(
            self._copy_attributes(node, ("AXChildren",), checked=True).get("AXChildren") or ()
        )
        if len(children) == 1 and (
            self._copy_attributes(children[0], ("AXRole",)).get("AXRole") == "AXMenu"
        ):
            return self._menu_entries(children[0])
        return children

    def _menu_entry_at(self, node: object, position: int) -> object | None:
        """`_menu_entries`'s item ``position`` of ``node``, read alone: a
        day of Safari's History holds thousands of items, and reading
        them all took 335 ms where reading one took 1 ms. None when there
        is no such item."""
        if node is None or position < 0:
            return None
        error, first = AS.AXUIElementCopyAttributeValues(node, "AXChildren", 0, 2, None)
        if error != _AX_SUCCESS or not first:
            return None
        if len(first) == 1 and (
            self._copy_attributes(first[0], ("AXRole",)).get("AXRole") == "AXMenu"
        ):
            return self._menu_entry_at(first[0], position)
        error, found = AS.AXUIElementCopyAttributeValues(node, "AXChildren", position, 1, None)
        return found[0] if error == _AX_SUCCESS and found else None

    # --- windows and screenshots ----------------------------------------

    @staticmethod
    def _is_content_window(pid: int, value: Mapping[str, Any]) -> bool:
        """Whether a `CGWindowListCopyWindowInfo` entry is one of ``pid``'s
        windows in the everyday sense: on the normal layer and at least
        40pt on a side. A menu bar extra, tooltip, or helper surface is
        not, so `see` never captures one and posted input never routes
        to one over the window it was aimed at.
        """
        if int(value.get(AS.kCGWindowOwnerPID, -1)) != pid:
            return False
        if int(value.get(AS.kCGWindowLayer, -1)) != 0:
            return False
        bounds = value.get(AS.kCGWindowBounds) or {}
        return float(bounds.get("Width", 0)) >= 40 and float(bounds.get("Height", 0)) >= 40

    @staticmethod
    def _server_windows(*, on_screen_only: bool) -> Sequence[Mapping[str, object]]:
        """The window server's list, front to back: every window, or only
        those on screen now."""
        option = (
            AS.kCGWindowListOptionOnScreenOnly if on_screen_only else AS.kCGWindowListOptionAll
        )
        return AS.CGWindowListCopyWindowInfo(option, AS.kCGNullWindowID) or ()

    @staticmethod
    def _window_description(window_id: int) -> Mapping[str, object] | None:
        """The window server's entry for one window, or None once it is gone."""
        return next(iter(AS.CGWindowListCreateDescriptionFromArray([window_id]) or ()), None)

    @staticmethod
    def _window_entry(value: Mapping[str, object]) -> dict[str, JSONValue]:
        """One window as `windows` lists it, from its window server entry."""
        bounds = value.get(AS.kCGWindowBounds) or {}
        return {
            "window_id": int(value[AS.kCGWindowNumber]),
            "title": str(value.get(AS.kCGWindowName) or ""),
            "pid": int(value.get(AS.kCGWindowOwnerPID, -1)),
            "owner": str(value.get(AS.kCGWindowOwnerName) or ""),
            "layer": int(value.get(AS.kCGWindowLayer, 0)),
            "bounds": {
                "x": float(bounds.get("X", 0)),
                "y": float(bounds.get("Y", 0)),
                "width": float(bounds.get("Width", 0)),
                "height": float(bounds.get("Height", 0)),
            },
            "on_screen": bool(value.get(AS.kCGWindowIsOnscreen, False)),
            "alpha": float(value.get(AS.kCGWindowAlpha, 1.0)),
        }

    def windows(
        self, app: str | int | None = None, *, all_layers: bool = False
    ) -> list[dict[str, Any]]:
        """``app``'s windows, on screen and largest first; with no ``app``,
        every app's windows on screen now, front to back.

        Only a normal window of at least 40pt counts, the kind `see` and
        pointer input pick by themselves; ``all_layers`` adds menus,
        panels, the menu bar's items, and every other surface, any size,
        which `see` and pointer input reach through ``window_id``.
        """
        if app is None:
            return [
                self._window_entry(value)
                for value in self._server_windows(on_screen_only=True)
                if all_layers
                or self._is_content_window(int(value.get(AS.kCGWindowOwnerPID, -1)), value)
            ]
        _, info = self._resolve_app(app)
        pid = int(info["pid"])
        windows = [
            self._window_entry(value)
            for value in self._server_windows(on_screen_only=False)
            if (
                int(value.get(AS.kCGWindowOwnerPID, -1)) == pid
                if all_layers
                else self._is_content_window(pid, value)
            )
        ]
        return sorted(
            windows,
            key=lambda window: (
                not window["on_screen"],
                -(window["bounds"]["width"] * window["bounds"]["height"]),
                not bool(window["title"]),
            ),
        )

    def wait_for_window(
        self,
        app: str | int | None = None,
        *,
        title: str | None = None,
        timeout: float = 2.0,
        all_layers: bool = False,
    ) -> list[dict[str, Any]]:
        """Return ``windows(app)`` once it holds a window, polling until
        ``timeout``: one whose title holds ``title``, case ignored, when
        given, and any surface with ``all_layers``, as a SecurityAgent
        prompt needs. An untitled window off screen, a helper surface the
        app never shows, does not end the wait. An app not running yet has
        the same ``timeout`` to start.

        ``open -a`` returns before the app draws anything: TextEdit's first
        window appeared 335ms after launch and Notes' 792ms, so a capture
        issued straight after a launch finds nothing.
        """
        deadline = self._now() + max(0.0, timeout)
        while True:
            try:
                _, info = self._resolve_app(app)
                break
            except ApplicationNotFoundError as exc:
                remaining = deadline - self._now()
                if remaining <= 0:
                    raise ApplicationNotFoundError(
                        f"{exc}; it did not start within {timeout:g}s",
                        details={**exc.details, "timeout": timeout},
                    ) from exc
                self._pause(min(0.05, remaining))
        return self._wait_for_windows(
            info, timeout=timeout, deadline=deadline, title=title, all_layers=all_layers
        )

    @staticmethod
    def _now() -> float:
        """The monotonic clock the launch, quit, window, change, and person waits read."""
        return time.monotonic()

    @staticmethod
    def _pause(seconds: float) -> None:
        """The one sleep those waits take between looks."""
        time.sleep(seconds)

    def _wait_for_windows(
        self,
        info: dict[str, JSONValue],
        *,
        timeout: float,
        deadline: float | None = None,
        title: str | None = None,
        all_layers: bool = False,
    ) -> list[dict[str, Any]]:
        if deadline is None:
            deadline = self._now() + max(0.0, timeout)
        while True:
            pid = int(info["pid"])
            listed = self.windows(pid, all_layers=True) if all_layers else self.windows(pid)
            windows = listed if title is None else [
                window for window in listed
                if title.casefold() in str(window.get("title") or "").casefold()
            ]
            if any(window.get("on_screen") or window.get("title") for window in windows):
                return windows
            remaining = deadline - self._now()
            if remaining <= 0:
                if title is None:
                    raise _no_window_error(info, timeout=timeout)
                titles = [str(window.get("title") or "") for window in listed]
                raise MacOSError(
                    f"{info['name']} showed no window titled {title!r} within "
                    f"{timeout:g}s; its windows: {', '.join(map(repr, titles)) or 'none'}",
                    code=ErrorCode.TIMEOUT,
                    details={"app": info, "timeout": timeout, "title": title, "titles": titles},
                )
            self._pause(min(0.05, remaining))

    def _ready_windows(
        self,
        running: NSRunningApplication,
        info: dict[str, JSONValue],
        *,
        timeout: float,
        deadline: float | None = None,
    ) -> list[dict[str, JSONValue]]:
        """``info``'s windows, waiting only for an app young enough to
        still be drawing its first; an older app with none never will."""
        windows = self.windows(int(info["pid"]))
        if windows:
            return windows
        age = self._launched_seconds_ago(running)
        if age is None or age >= _LAUNCH_GRACE_SECONDS:
            surfaces = [
                window["window_id"]
                for window in self.windows(int(info["pid"]), all_layers=True)
                if window["on_screen"]
            ]
            raise _no_window_error(info, surfaces=surfaces)
        return self._wait_for_windows(info, timeout=timeout, deadline=deadline)

    def place(
        self,
        app: str | int | None = None,
        *,
        window_index: int = 0,
        window_id: int | None = None,
        x: float | None = None,
        y: float | None = None,
        width: float | None = None,
        height: float | None = None,
        display: int | None = None,
    ) -> dict[str, JSONValue]:
        """Move or resize window ``window_index`` of ``app``, or the window
        ``window_id`` names, through Accessibility, without bringing it
        forward, and return the frame the window reports afterwards.

        ``x`` and ``y`` are screen points from the top-left of ``display``
        (0 is the main one), or of the main display when none is given.
        Without them, a window that does not fit inside ``display`` is
        centered on it and any other keeps its place. A minimized window
        refuses, as does one its app will not let move or resize, before
        anything is written.
        """
        if (x is None) != (y is None):
            raise MacOSError(
                "give x and y together",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "x" if x is None else "y"},
            )
        self._ensure_accessibility()
        _, info = self._resolve_app(app)
        self._last_app = info
        target = self._app_window(info, window_id, window_index)
        window, before, minimized = self._ax_window(info, target, window_index)
        if minimized:
            raise MacOSError(
                f"{info['name']}'s window {target['window_id']} is minimized; restore it "
                "before placing it",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"window_index": window_index, "window_id": target["window_id"]},
            )
        size = (
            before["width"] if width is None else float(width),
            before["height"] if height is None else float(height),
        )
        area = self._screen_area(0 if display is None else display, None)[2]
        origin = (before["x"], before["y"])
        if x is not None and y is not None:
            origin = (area["x"] + float(x), area["y"] + float(y))
        elif display is not None and not (
            area["x"] <= origin[0] and origin[0] + size[0] <= area["x"] + area["width"]
            and area["y"] <= origin[1] and origin[1] + size[1] <= area["y"] + area["height"]
        ):
            origin = (
                area["x"] + max(0.0, (area["width"] - size[0]) / 2),
                area["y"] + max(0.0, (area["height"] - size[1]) / 2),
            )
        position = None if origin == (before["x"], before["y"]) else origin
        extent = None if size == (before["width"], before["height"]) else size
        refused = [
            verb
            for attribute, value, verb in (
                ("AXPosition", position, "moved"),
                ("AXSize", extent, "resized"),
            )
            if value is not None and not self._settable(window, attribute)
        ]
        if refused:
            raise MacOSError(
                f"{info['name']} does not let window {window_index} be "
                f"{' or '.join(refused)}",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"window_index": window_index, "window_id": target["window_id"]},
            )
        self._write_window(window, position=position, size=extent)
        after, _ = self._window_geometry(window)
        return {
            "app": info,
            "window_id": target["window_id"],
            "requested": {"x": origin[0], "y": origin[1], "width": size[0], "height": size[1]},
            "frame": after,
        }

    def _ax_window(
        self, info: dict[str, JSONValue], target: dict[str, JSONValue], window_index: int
    ) -> tuple[object, dict[str, float], bool]:
        """The AX element of ``target``, one of `windows`, with its frame
        and whether it is minimized: the one whose frame matches the window
        server's bounds, and among windows sharing those bounds, the one
        whose window number is ``target``'s. Twins it cannot tell apart
        refuse."""
        bounds = target["bounds"]
        found = []
        for window in self._ax_windows(int(info["pid"])):
            frame, minimized = self._window_geometry(window)
            if frame is not None and all(abs(frame[key] - bounds[key]) < 1 for key in bounds):
                found.append((window, frame, minimized))
        details = {"window_index": window_index, "window_id": target["window_id"]}
        if not found:
            raise MacOSError(
                f"{info['name']} shows no Accessibility window where window "
                f"{target['window_id']} is; a window on another Space cannot be reached",
                code=ErrorCode.UNSUPPORTED_OP,
                details=details,
            )
        if len(found) > 1:
            found = [
                match for match in found if self._ax_window_id(match[0]) == target["window_id"]
            ]
        if len(found) != 1:
            raise MacOSError(
                f"{info['name']} has other windows at window {target['window_id']}'s exact "
                "frame and Accessibility cannot tell which is it; nothing was changed",
                code=ErrorCode.UNSUPPORTED_OP,
                details=details,
            )
        return found[0]

    @staticmethod
    def _ax_window_id(window: object | None) -> int | None:
        """The window server's number for AX ``window``, None when there is
        no window, as for an element that lies in none, or it cannot be
        read."""
        number = ctypes.c_uint32()
        if window is None or _window_number is None or _window_number(
            objc.pyobjc_id(window), ctypes.byref(number)
        ) != _AX_SUCCESS:
            return None
        return number.value

    def _ax_windows(self, pid: int) -> list[object]:
        """The AX elements of ``pid``'s windows on this Space."""
        root = self._application_element(pid, enhance=False)
        return list(self._copy_attribute(root, "AXWindows", checked=True) or ())

    def _numbered_window(self, pid: int, window_id: int) -> object | None:
        """``pid``'s window that `windows` lists as ``window_id``: one of its
        windows, or a sheet on one, which the app's own list leaves out."""
        level = self._ax_windows(pid)
        while level:
            for window in level:
                if self._ax_window_id(window) == window_id:
                    return window
            level = [
                child for window in level for child in self._copy_attribute(window, "AXChildren") or ()
                if self._copy_attribute(child, "AXRole") == "AXSheet"
            ]
        return None

    def _picker(self, pid: int) -> object | None:
        """The open or save panel ``pid``'s keys go to, itself or through a
        sheet of its own such as Go to Folder; None when they go elsewhere."""
        window = self._copy_attribute(self._application_element(pid, enhance=False), "AXFocusedWindow")
        while window is not None:
            role, identifier = (self._copy_attribute(window, name) for name in ("AXRole", "AXIdentifier"))
            if identifier in (picker.OPEN, picker.SAVE):
                return window
            window = self._copy_attribute(window, "AXParent") if role == "AXSheet" else None
        return None

    def _open_panel(self, pid: int) -> object | None:
        """The panel ``pid`` shows to choose files in, if it shows one."""
        panel = self._picker(pid)
        return panel if panel is not None and self._copy_attribute(panel, "AXIdentifier") == picker.OPEN else None

    def _still_there(self, element: object) -> bool:
        """Whether ``element`` still answers for its role, as every live one does."""
        return self._copy_attribute(element, "AXRole") is not None

    def _choose_files(self, pid: int, panel: object, files: Sequence[Path], remaining: Callable[[], float]) -> None:
        """Choose ``files`` in the open ``panel`` of ``pid`` (`picker.choose`)."""

        def write(element: object, attribute: str, value: object) -> None:
            error = AS.AXUIElementSetAttributeValue(element, attribute, value)
            if error != _AX_SUCCESS:
                raise _ax_error(f"Set {attribute} in the file picker", error, attribute=attribute)

        def press(button: object) -> None:
            error = AS.AXUIElementPerformAction(button, "AXPress")
            if error != _AX_SUCCESS and not self._gone_after_action(button, error):
                raise _ax_error("Press Open in the file picker", error)

        with self._unheld_input(True):
            picker.choose(panel, files, picker.Hands(
                read=self._copy_attribute, write=write, press=press,
                key=lambda key: self.key(key, app=pid) and None,
                remaining=remaining, pause=self._pause,
            ))

    def _keys_taken_by(self, pid: int) -> int:
        """The process that sees keys meant for ``pid``: the one that draws
        its open or save panel while the keys go to that, else ``pid``."""
        return (picker.helper(pid) if self._picker(pid) is not None else None) or pid

    def _window_geometry(self, window: object) -> tuple[dict[str, float] | None, bool]:
        """``window``'s frame in screen points, None when it reports none,
        and whether it is minimized."""
        values = self._copy_attributes(
            window, ("AXPosition", "AXSize", "AXMinimized"), checked=True
        )
        minimized = bool(values["AXMinimized"])
        if values["AXPosition"] is None or values["AXSize"] is None:
            return None, minimized
        return {
            **self._jsonable(values["AXPosition"]),
            **self._jsonable(values["AXSize"]),
        }, minimized

    @staticmethod
    def _write_window(
        window: object,
        *,
        position: tuple[float, float] | None,
        size: tuple[float, float] | None,
    ) -> None:
        """Set ``window``'s AXPosition, then its AXSize, each only when given."""
        for attribute, kind, value in (
            ("AXPosition", AS.kAXValueCGPointType, position),
            ("AXSize", AS.kAXValueCGSizeType, size),
        ):
            if value is None:
                continue
            error = AS.AXUIElementSetAttributeValue(
                window, attribute, AS.AXValueCreate(kind, value)
            )
            if error != _AX_SUCCESS:
                raise _ax_error(f"Set the window's {attribute}", error, attribute=attribute)

    def _app_window(
        self, info: dict[str, JSONValue], window_id: int | None, window_index: int
    ) -> dict[str, JSONValue]:
        """`windows`' entry for the window ``window_id`` names, which
        ``info``'s app must own, else for its window ``window_index``."""
        if window_id is None:
            return self._indexed_window(self.windows(int(info["pid"])), window_index)
        target = self._described_window(window_id)
        self._require_owner(target, int(info["pid"]), str(info["name"]))
        return target

    def _window_button(
        self, pid: int, action: str, *, window_id: int | None, window_index: int
    ) -> tuple[int, dict[str, JSONValue]]:
        """The element index of the title bar button that does ``action``
        -- close, minimize, or zoom -- to ``pid``'s window ``window_id``,
        else its window ``window_index``, with that window's `windows`
        entry. A window without that button, or with it disabled, refuses."""
        attribute = _WINDOW_BUTTONS.get(action)
        if attribute is None:
            raise MacOSError(
                f"Window action must be one of {', '.join(_WINDOW_BUTTONS)}, not {action!r}",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "action", "value": action},
            )
        _, info = self._resolve_app(pid)
        target = self._app_window(info, window_id, window_index)
        window, _, minimized = self._ax_window(info, target, window_index)
        button = self._copy_attribute(window, attribute)
        if button is None or self._copy_attribute(button, "AXEnabled") is False or (
            minimized and action != "close"
        ):
            raise MacOSError(
                f"{info['name']}'s window {target['window_id']} has no {action} button "
                "to press" + (" while it is minimized" if minimized else ""),
                code=ErrorCode.UNSUPPORTED_OP,
                details={"action": action, "window_id": target["window_id"]},
            )
        return self._remember_element(button), target

    def _window_done(self, window: Mapping[str, JSONValue], action: str) -> bool:
        """Whether ``window``, a `windows` entry from before its title bar
        button was pressed, now shows ``action`` done: closed is gone or
        off screen, minimized is off screen, zoomed has a new frame."""
        value = self._window_description(int(window["window_id"]))
        if value is None:
            return action == "close"
        now = self._window_entry(value)
        if action == "zoom":
            return now["bounds"] != window["bounds"]
        return not now["on_screen"]

    def _window_sheet(self, button: int) -> dict[str, JSONValue] | None:
        """The sheet on the window whose title bar button is element
        ``button``: its description and its buttons' titles, in the order
        its tree holds them; None when no sheet is attached."""
        window = self._copy_attribute(self._element(button), "AXWindow")
        sheet = next(
            (
                child for child in self._copy_attribute(window, "AXChildren") or ()
                if self._copy_attribute(child, "AXRole") == "AXSheet"
            ),
            None,
        ) if window is not None else None
        if sheet is None:
            return None
        buttons: list[JSONValue] = []
        pending = [sheet]
        while pending:
            for child in self._copy_attribute(pending.pop(0), "AXChildren") or ():
                if self._copy_attribute(child, "AXRole") != "AXButton":
                    pending.append(child)
                elif title := self._copy_attribute(child, "AXTitle"):
                    buttons.append(str(title))
        description = self._copy_attribute(sheet, "AXDescription")
        return {"description": str(description) if description else None, "buttons": buttons}

    def _reveal_target(self, element: ElementRef, pid: int) -> tuple[int, int | None]:
        """The element index of ``element``, which must be ``pid``'s own,
        and of the scroll area that holds it, None when none does. An
        element no scroll area holds, and that cannot scroll itself into
        view, refuses."""
        from .native import _NativeHandle

        owner = self._element_pid(element)
        if owner not in (None, pid):
            raise MacOSError(
                f"The element is in process {owner}, not {pid}; name its own app",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "element", "pid": owner, "target_pid": pid},
            )
        node = self._element(element)
        if isinstance(node, _NativeHandle):
            node = self._local_twin(node, pid)
        area = self._copy_attribute(node, "AXParent")
        while area is not None and self._copy_attribute(area, "AXRole") != "AXScrollArea":
            area = self._copy_attribute(area, "AXParent")
        if area is None and "AXScrollToVisible" not in self._actions(node):
            raise MacOSError(
                "No scroll area holds the element, and it cannot scroll itself "
                "into view; it is already where its window shows it",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"parameter": "element"},
            )
        return self._remember_element(node), None if area is None else self._remember_element(area)

    def _local_twin(self, handle: _NativeHandle, pid: int) -> object:
        """The local AX element that the agent's ``handle`` names in
        ``pid``: the one element of its role and labels at its frame. The
        agent reads no element's parent, which finding a scroll area takes."""
        read = handle.client.get_attributes(
            handle, ("AXRole", "AXTitle", "AXIdentifier", "AXDescription", "AXFrame")
        )
        role = read.get("AXRole")
        same: list[dict[str, JSONValue]] = []
        if isinstance(role, str):
            title, identifier, description = (
                value if isinstance(value, str) and value else None
                for value in (read.get("AXTitle"), read.get("AXIdentifier"), read.get("AXDescription"))
            )
            found = self.ax_search(
                element_index=self._remember_element(self._application_element(pid)),
                search_key=_SEARCH_KEY_OF_ROLE.get(role, role),
                title=title,
                identifier=identifier,
                description=description,
                attributes=("AXRole", "AXFrame"),
                include_actions=False,
                reset_elements=False,
            )
            same = [
                match for match in found
                if match.get("role") == role and match.get("frame") == read.get("AXFrame")
            ]
        if len(same) != 1:
            raise MacOSError(
                f"Found {len(same)} {role} at the native agent's element's frame in "
                f"process {pid} where reveal needs exactly one; query it again",
                code=ErrorCode.ELEMENT_UNKNOWN,
                details={"pid": pid, "role": role, "found": len(same)},
            )
        return self._elements[int(same[0]["element_index"])]

    def _reveal(
        self, node: int, area: int | None, pid: int, deadline: _Deadline
    ) -> dict[str, JSONValue] | None:
        """Scroll element ``node`` into view -- by its own
        AXScrollToVisible when it has one, then by scrolling ``area``,
        its scroll area, toward it until its center is inside -- and
        return its frame once it is; None when it has no scroll area, a
        scroll stopped moving it, or the deadline passed first."""
        if "AXScrollToVisible" in self._actions(self._element(node)):
            self.perform_action(node, "AXScrollToVisible")
        view = area if area is not None else self._remember_element(
            self._copy_attribute(self._element(node), "AXWindow")
        )
        frame = self.get(node, "AXFrame")
        while True:
            bounds = self.get(view, "AXFrame")
            center = (frame["x"] + frame["width"] / 2, frame["y"] + frame["height"] / 2)
            middle = (bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2)
            if (
                bounds["x"] <= center[0] <= bounds["x"] + bounds["width"]
                and bounds["y"] <= center[1] <= bounds["y"] + bounds["height"]
            ):
                return frame
            if area is None or deadline.exhausted():
                return None
            self.scroll(
                round(middle[1] - center[1]), round(middle[0] - center[0]),
                app=pid, x=middle[0], y=middle[1], coordinate_space="screen",
            )
            self._pause(_CHANGE_SETTLE_SECONDS)
            moved = self.get(node, "AXFrame")
            if moved == frame:
                return None
            frame = moved

    def capture_screenshot(
        self,
        app: str | None = None,
        *,
        window_index: int = 0,
        path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Capture one window at its native pixel size, without the pointer."""
        return self._capture(
            app,
            window_index=window_index,
            path=path,
            max_width=None,
            max_height=None,
            show_pointer=False,
        )

    def see(
        self,
        app: str | int | None = None,
        *,
        window_index: int = 0,
        window_id: int | None = None,
        display: int | None = None,
        region: tuple[float, float, float, float] | None = None,
        path: str | Path | None = None,
        max_width: int = 1280,
        max_height: int = 1280,
        crop: tuple[float, float, float, float] | None = None,
        zoom: float = 1.0,
        show_pointer: bool = False,
        after_change: bool = False,
        timeout: float = 10.0,
        settle: float = _CHANGE_SETTLE_SECONDS,
        format: str | None = None,
    ) -> dict[str, Any]:
        """Capture a bounded window image; ``show_pointer`` draws the pointer onto it.

        The window is ``app``'s by ``window_index``, or any window, of any
        layer or owner, by ``window_id``. ``display`` (0 is the main one)
        or ``region`` (x, y, width, height in screen points) captures the
        screen there as it shows instead, every window composited; its
        ``bounds`` map ``coordinate_space="screenshot"`` input as a
        window's do, and its ``shows`` names the windows in the picture,
        the most visible first. ``after_change`` first waits up to ``timeout``
        seconds for the window to change from where `wait_change` would
        measure and hold still ``settle`` seconds; the result's
        ``changed`` and ``settled`` say whether it did each, and neither
        is an error here: the result then opens with a ``note``, "no
        change in 10s" or "changed but did not settle in 10s".
        The result's ``on_screen`` is the only freshness signal: an
        off-screen window (minimized, hidden, or on another Space) still
        renders, but from whatever the app last drew.

        ``crop`` (x, y, width, height in window points, the space
        ``coordinate_space="window"`` uses) captures only that part of the
        window. ``zoom`` draws the picture at that many times the screen's
        pixels per point, so small text reads; ``max_width`` and
        ``max_height`` still bound it. A cut or zoomed picture's
        ``bounds``, ``scale_x`` and ``scale_y`` describe it, so its pixels
        map back through ``screenshot=`` as any picture's do.
        """
        if max_width <= 0 or max_height <= 0:
            raise MacOSError(
                "max_width and max_height must be positive",
                code=ErrorCode.BAD_REQUEST,
                details={"max_width": max_width, "max_height": max_height},
            )
        if not math.isfinite(zoom) or zoom <= 0:
            raise MacOSError(
                f"zoom must be a positive number, not {zoom!r}",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "zoom", "value": zoom},
            )
        self._check_surface(
            app=app, window_index=window_index, window_id=window_id, display=display,
            region=region, crop=crop, after_change=after_change,
        )
        change = None
        if after_change:
            change = self._watch_change(
                app, window_index=window_index, window_id=window_id, region=None,
                by="pixels", timeout=timeout, settle=settle,
            )
        screenshot = self._capture(
            app,
            window_index=window_index,
            window_id=window_id,
            display=display,
            region=region,
            crop=crop,
            zoom=zoom,
            path=path,
            max_width=max_width,
            max_height=max_height,
            show_pointer=show_pointer,
            format=format,
        )
        if change is None:
            return screenshot
        since = change.get("baseline_note")
        if not change["changed"]:
            screenshot = {"note": f"no change in {timeout:g}s{f'; {since}' if since else ''}", **screenshot}
        elif not change["settled"]:
            screenshot = {"note": f"changed but did not settle in {timeout:g}s", **screenshot}
        screenshot.update(changed=change["changed"], settled=change["settled"])
        if since:
            screenshot.update(baseline_reason=change["baseline_reason"], baseline_note=since)
        return screenshot

    @staticmethod
    def _check_surface(
        *,
        app: str | int | None,
        window_index: int,
        window_id: int | None,
        display: int | None,
        region: tuple[float, float, float, float] | None,
        crop: tuple[float, float, float, float] | None = None,
        after_change: bool,
    ) -> None:
        """Refuse a `see` that names more than one thing to capture."""
        if display is not None and region is not None:
            problem = "pass display or region, not both: a region finds its own display"
            parameter = "region"
        elif (display is not None or region is not None) and (
            app is not None or window_id is not None or window_index != 0
        ):
            problem = (
                "display and region capture the screen as it shows, not one app's "
                "window; drop app, window_index, and window_id"
            )
            parameter = "display" if region is None else "region"
        elif (display is not None or region is not None) and after_change:
            problem = "after_change waits on one window; capture a display or region without it"
            parameter = "after_change"
        elif window_id is not None and window_index != 0:
            problem = "window_id names one window and window_index picks among an app's; pass one"
            parameter = "window_index"
        elif crop is not None and (display is not None or region is not None):
            problem = "crop cuts a window; region already names the part of the screen to capture"
            parameter = "crop"
        else:
            return
        raise MacOSError(problem, code=ErrorCode.BAD_REQUEST, details={"parameter": parameter})

    def _capture(
        self,
        app: str | int | None,
        *,
        window_index: int,
        path: str | Path | None,
        max_width: int | None,
        max_height: int | None,
        show_pointer: bool,
        window_id: int | None = None,
        display: int | None = None,
        region: tuple[float, float, float, float] | None = None,
        crop: tuple[float, float, float, float] | None = None,
        zoom: float = 1.0,
        format: str | None = None,
    ) -> dict[str, Any]:
        self._ensure_screen_recording()
        window: dict[str, JSONValue] | None = None
        running: NSRunningApplication | None = None
        info: dict[str, JSONValue] | None = None
        reframe = crop is not None or zoom != 1
        fit_width, fit_height = (None, None) if reframe else (max_width, max_height)
        window_bounds: dict[str, float] | None = None
        warning: str | None = None
        if display is not None or region is not None:
            index, display_id, frame, area = self._screen_area(display, region)
            output = _png_output(path, fmt=format)
            captured = self._screen_image(
                display_id, area, frame, max_width=fit_width, max_height=fit_height
            )
            screenshot: dict[str, Any] = {
                "path": str(output), "app": None, "pid": None, "window_id": None,
                "display": index, "shows": self._windows_in_area(area),
            }
        else:
            if window_id is None:
                running, info = self._resolve_app(app)
                windows = self._ready_windows(running, info, timeout=_LAUNCH_WINDOW_TIMEOUT)
                window = self._indexed_window(windows, window_index)
                warning = self._name_warning(
                    app,
                    int(info["pid"]),
                    window["window_id"] if window_index == 0 else None,
                    windows,
                )
            else:
                window, running, info = self._named_window(app, window_id)
            output = _png_output(path, fmt=format)
            captured = self._window_image(
                window["window_id"], max_width=fit_width, max_height=fit_height
            )
            screenshot = {
                "path": str(output),
                "app": info,
                "pid": info["pid"],
                "window_id": window["window_id"],
                "title": window["title"],
                "layer": window["layer"],
            }
        if warning is not None:
            screenshot["warning"] = warning
        if reframe:
            if window is not None:
                window_bounds = captured.bounds
            from .capture import reframed

            captured = reframed(
                captured, self._crop_area(captured.bounds, crop), zoom=zoom,
                max_width=max_width, max_height=max_height,
            )
        bounds = captured.bounds
        frontmost = self._frontmost_app()
        focus: dict[str, JSONValue] = {"frontmost": frontmost}
        if info is not None:
            focus["target_is_frontmost"] = (
                frontmost is not None and int(frontmost["pid"]) == int(info["pid"])
            )
        screenshot.update(
            width=captured.width,
            height=captured.height,
            bounds=bounds,
            scale_x=captured.width / bounds["width"],
            scale_y=captured.height / bounds["height"],
            on_screen=captured.on_screen,
            captured_at=captured.captured_at,
            virtual_pointer=None,
            focus=focus,
        )
        if window_bounds is not None:
            screenshot["window_bounds"] = window_bounds

        from .capture import draw_pointer, write_image

        image = captured.image
        if self._pointer_position is not None:
            pointer_x, pointer_y = self._pointer_position
            image_x, image_y, inside = self._image_point(screenshot, pointer_x, pointer_y)
            visible = self._overlay.visible
            screenshot["virtual_pointer"] = {
                "screen": {"x": pointer_x, "y": pointer_y},
                "image": {"x": image_x, "y": image_y},
                "inside": inside,
                "visible": visible,
            }
            if self._overlay.identity is not None:
                screenshot["virtual_pointer"]["agent_id"] = self._overlay.identity.agent_id
            if show_pointer and visible and inside:
                scale = (screenshot["scale_x"] + screenshot["scale_y"]) / 2
                image = draw_pointer(
                    image, image_x, image_y, scale, identity=self._overlay.identity
                )
        chosen_fmt = format or ("png" if output.suffix.lower() == ".png" else "auto")
        screenshot["mime_type"] = write_image(image, output, fmt=chosen_fmt)
        record = {key: screenshot[key] for key in _CAPTURE_RECORD_KEYS}
        if window_bounds is not None:
            record["window_bounds"] = window_bounds
        _record_path(output).write_text(json.dumps(record), encoding="utf-8")

        if window is not None:
            if running is not None:
                self._last_app = info
            if not reframe:
                seen = int(window["window_id"])
                first_of = int(info["pid"]) if window_id is None and window_index == 0 else None
                self._last_capture = _Picture(seen, captured, self._now(), int(info["pid"]), first_of)
                if self._before_input is not None and self._before_input.window_id == seen:
                    self._before_input = None
        self._last_screenshot = screenshot
        return screenshot

    def _named_window(
        self, app: str | int | None, window_id: int
    ) -> tuple[dict[str, JSONValue], NSRunningApplication, dict[str, JSONValue]]:
        """The window ``window_id`` names, whatever its layer, with the
        running app that owns it and that app's record; ``app``, when
        given, must be that owner."""
        window = self._described_window(window_id)
        if app is not None:
            running, info = self._resolve_app(app)
            self._require_owner(window, int(info["pid"]), str(info["name"]))
            return window, running, info
        try:
            running, info = self._resolve_app(window["pid"])
        except ApplicationNotFoundError:
            # The window server and other daemons own surfaces with no app record.
            owner = {"name": window["owner"], "bundle_id": None, "pid": window["pid"], "path": None}
            return window, None, owner
        return window, running, info

    def _described_window(self, window_id: int) -> dict[str, JSONValue]:
        """`windows`' entry for the window ``window_id`` names."""
        if type(window_id) is not int:
            raise MacOSError(
                f"window_id must be a window number from mac.windows(), not {window_id!r}",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "window_id"},
            )
        value = self._window_description(window_id)
        if value is None:
            raise MacOSError(
                f"Window {window_id} does not exist; it may have closed. "
                "mac.windows(all_layers=True) lists what is on screen",
                code=ErrorCode.ELEMENT_UNKNOWN,
                details={"window_id": window_id},
            )
        return self._window_entry(value)

    @staticmethod
    def _require_owner(window: Mapping[str, JSONValue], pid: int, name: str | None = None) -> None:
        """Refuse a window that ``pid``, the app the call targets, does not own."""
        if window["pid"] != pid:
            target = f"{name} (pid {pid})" if name else f"pid {pid}"
            raise MacOSError(
                f"Window {window['window_id']} belongs to {window['owner']} "
                f"(pid {window['pid']}), not {target}",
                code=ErrorCode.BAD_REQUEST,
                details={
                    "parameter": "window_id",
                    "window_id": window["window_id"],
                    "owner_pid": window["pid"],
                    "pid": pid,
                },
            )

    @staticmethod
    def _require_on_screen(window: Mapping[str, JSONValue]) -> None:
        """Refuse input to a window that is not on screen now."""
        if not window["on_screen"]:
            raise MacOSError(
                f"Window {window['window_id']} is not on screen (minimized, hidden, or on "
                "another Space); input there cannot land",
                code=ErrorCode.WINDOW_CHANGED,
                details={"window_id": window["window_id"], "reason": "off_screen"},
            )

    @staticmethod
    def _crop_area(
        window: dict[str, float], crop: tuple[float, float, float, float] | None
    ) -> dict[str, float]:
        """The screen area ``crop``, in points of the window at ``window``,
        covers; the whole window without one."""
        if crop is None:
            return window
        x, y, width, height = (float(value) for value in crop)
        if (
            width <= 0 or height <= 0 or x < 0 or y < 0
            or x + width > window["width"] or y + height > window["height"]
        ):
            raise MacOSError(
                f"crop {tuple(crop)} is not inside the window, which is "
                f"{window['width']:g} x {window['height']:g} points; crop is x, y, "
                "width, height in window points",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "crop", "crop": list(crop), "window": window},
            )
        return {"x": window["x"] + x, "y": window["y"] + y, "width": width, "height": height}

    def _screen_area(
        self, display: int | None, region: tuple[float, float, float, float] | None
    ) -> tuple[int, int, dict[str, float], dict[str, float]]:
        """For `see(display=)` or `see(region=)`: the display's index, its
        id, its frame in screen points, and the area to capture."""
        screens = self._displays()
        frames = [frame for _, frame in screens]
        if region is None:
            if type(display) is not int or not 0 <= display < len(screens):
                raise MacOSError(
                    f"display must be 0 to {len(screens) - 1} on this Mac "
                    f"(0 is the main one), not {display!r}",
                    code=ErrorCode.BAD_REQUEST,
                    details={"parameter": "display", "value": display, "displays": frames},
                )
            display_id, frame = screens[display]
            return display, display_id, frame, frame
        if len(region) != 4 or not all(
            type(value) in (int, float) and math.isfinite(value) for value in region
        ) or region[2] <= 0 or region[3] <= 0:
            raise MacOSError(
                "region is (x, y, width, height) in screen points, with width and height above 0",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "region", "value": list(region)},
            )
        x, y, width, height = (float(value) for value in region)
        for index, (display_id, frame) in enumerate(screens):
            if (
                frame["x"] <= x and x + width <= frame["x"] + frame["width"]
                and frame["y"] <= y and y + height <= frame["y"] + frame["height"]
            ):
                area = {"x": x, "y": y, "width": width, "height": height}
                return index, display_id, frame, area
        raise MacOSError(
            "region must lie inside one display; their frames in screen points are in "
            "details['displays']",
            code=ErrorCode.BAD_REQUEST,
            details={"parameter": "region", "value": list(region), "displays": frames},
        )

    @staticmethod
    def _displays() -> list[tuple[int, dict[str, float]]]:
        """Every active display, the main one first, with its frame."""
        from .capture import displays

        return displays()

    def _screen_image(
        self,
        display_id: int,
        area: dict[str, float],
        frame: dict[str, float],
        *,
        max_width: int | None,
        max_height: int | None,
    ) -> WindowCapture:
        """Render ``area`` of a display as it shows, without the virtual
        pointer. ``screencapture``, which renders for a process that does
        not own capture, cannot leave a window out as ScreenCaptureKit
        does, so the pointer's helper closes for it and the pointer shows
        again after."""
        from .capture import capture_screen, leaves_windows_out

        shown_at = None
        if self._overlay.running and not leaves_windows_out():
            shown_at = self._pointer_position if self._overlay.visible else None
            self._overlay.close()
        try:
            return capture_screen(
                display_id, area, frame, max_width=max_width, max_height=max_height,
                hide_pid=self._overlay.pid,
            )
        finally:
            if shown_at is not None:
                self._overlay.show(*shown_at)

    def _windows_in_area(self, area: Mapping[str, float]) -> list[dict[str, JSONValue]]:
        """The windows that show in screen ``area``, of every layer, front
        ones hiding those behind, each with the share of the area it
        covers, largest first. Desktop showing through counts for none,
        and the harness pointer, left out of the capture, for nothing."""
        left, top = area["x"], area["y"]
        right, bottom = left + area["width"], top + area["height"]
        windows = [
            window for window in self.windows(all_layers=True)
            if window["alpha"] > 0
            and window["layer"] >= 0
            and window["pid"] != self._overlay.pid
            and window["bounds"]["x"] < right
            and window["bounds"]["x"] + window["bounds"]["width"] > left
            and window["bounds"]["y"] < bottom
            and window["bounds"]["y"] + window["bounds"]["height"] > top
        ]
        counts = [0] * len(windows)
        for row in range(_AREA_SAMPLES):
            y = top + (row + 0.5) * area["height"] / _AREA_SAMPLES
            for column in range(_AREA_SAMPLES):
                x = left + (column + 0.5) * area["width"] / _AREA_SAMPLES
                for index, window in enumerate(windows):
                    bounds = window["bounds"]
                    if (
                        bounds["x"] <= x < bounds["x"] + bounds["width"]
                        and bounds["y"] <= y < bounds["y"] + bounds["height"]
                    ):
                        counts[index] += 1
                        break
        shown = sorted(
            ((count, index) for index, count in enumerate(counts) if count),
            key=lambda item: (-item[0], item[1]),
        )
        return [
            {
                "window_id": windows[index]["window_id"],
                "owner": windows[index]["owner"],
                "pid": windows[index]["pid"],
                "title": windows[index]["title"],
                "share": round(count / _AREA_SAMPLES**2, 2),
            }
            for count, index in shown
        ]

    def _window_image(
        self,
        window_id: int,
        *,
        max_width: int | None,
        max_height: int | None,
        size: tuple[int, int] | None = None,
    ) -> WindowCapture:
        """Render one window; the one capture `see` and `wait_change` take."""
        from .capture import capture_window

        return capture_window(
            window_id, max_width=max_width, max_height=max_height,
            catalog=self._capture_catalog, size=size,
        )

    @staticmethod
    def _indexed_window(
        windows: list[dict[str, JSONValue]], window_index: int
    ) -> dict[str, JSONValue]:
        try:
            return windows[window_index]
        except IndexError as exc:
            count = len(windows)
            held = (
                "no windows" if count == 0
                else "1 window (index 0)" if count == 1
                else f"{count} windows (indexes 0-{count - 1})"
            )
            raise MacOSError(
                f"No window at window_index {window_index}: window_index starts "
                f"at 0, and this app has {held}",
                code=ErrorCode.BAD_REQUEST,
                details={
                    "parameter": "window_index",
                    "value": window_index,
                    "count": count,
                },
            ) from exc

    def wait_change(
        self,
        app: str | int | None = None,
        *,
        window_index: int = 0,
        window_id: int | None = None,
        region: tuple[float, float, float, float] | None = None,
        by: str = "pixels",
        timeout: float = 30.0,
        settle: float = _CHANGE_SETTLE_SECONDS,
    ) -> dict[str, JSONValue]:
        """Return once ``app``'s window, or the one ``window_id`` names,
        looks different and has then held still for ``settle`` seconds,
        in place of a guessed sleep.

        The baseline is the newest picture of the window this process
        holds: its last `see`, where its last wait ended, or one taken
        just before an input that followed another input or came a second
        or more after that look; with none held, the newest one
        `before_input_store` kept from another instance. With none at all,
        it is the window as it looks now, and the result says so plainly:
        ``baseline_reason`` "no_picture" and a ``baseline_note``, which a
        timeout's message repeats. So it is too, with "checked_input",
        after an input whose postcondition checked its effect, which takes
        no picture. So a change the latest input made before this call still
        counts, and one an earlier input made does not. What changed by
        itself between a look and an input a second or more later, like a
        ticking clock, is left out until the next `see`; the result's
        ``ignored`` gives its square points. ``region`` (x, y, width,
        height in that `see`'s pixels) watches part of the window;
        ``by="ax"`` compares the app's accessibility text instead of
        pixels; a read the app cuts short is no look at all, and the
        result counts those in ``failed_reads`` with the last
        ``read_failure``. A blinking caret is no change. Raises TIMEOUT,
        with ``details["changed"]`` False, when nothing changed in time.
        """
        self._check_surface(
            app=app, window_index=window_index, window_id=window_id, display=None,
            region=None, after_change=True,
        )
        watched = self._watch_change(
            app, window_index=window_index, window_id=window_id, region=region, by=by,
            timeout=timeout, settle=settle,
        )
        if not watched["changed"]:
            failure = watched.get("read_failure")
            unread = "" if failure is None else (
                f"; {watched['failed_reads']} of {watched['polls'] + 1} reads of its"
                f" accessibility tree failed, the last with AXError {failure['ax_error']}"
            )
            since = f"; {watched['baseline_note']}" if "baseline_note" in watched else ""
            raise MacOSError(
                f"{watched['app']['name']} did not change in {timeout:g}s{unread}{since}",
                code=ErrorCode.TIMEOUT,
                details={**watched, "timeout": timeout},
            )
        return watched

    def _watch_change(
        self,
        app: str | int | None,
        *,
        window_index: int,
        window_id: int | None,
        region: tuple[float, float, float, float] | None,
        by: str,
        timeout: float,
        settle: float,
    ) -> dict[str, JSONValue]:
        if by not in ("pixels", "ax"):
            raise MacOSError(
                f"by must be 'pixels' or 'ax', not {by!r}",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "by", "value": by},
            )
        if not all(
            type(value) in (int, float) and math.isfinite(value) and value >= 0
            for value in (timeout, settle)
        ):
            raise MacOSError(
                "timeout and settle must be seconds, 0 or more",
                code=ErrorCode.BAD_REQUEST,
                details={"timeout": timeout, "settle": settle},
            )
        if region is not None and by == "ax":
            raise MacOSError(
                "region watches pixels; by='ax' compares the whole app's text",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "region"},
            )
        started = self._now()
        deadline = started + timeout
        if window_id is None:
            running, info = self._resolve_app(app)
        else:
            _window, running, info = self._named_window(app, window_id)
        watched: dict[str, JSONValue] = {"by": by, "app": info}
        if by == "ax":
            self._ensure_accessibility()
            pid = int(info["pid"])
            failures: list[JSONValue] = []
            changed, settled, polls = self._until_settled(
                lambda: self._ax_look(pid, failures), self._ax_look(pid, failures), operator.ne,
                look_now=False, deadline=deadline, settle=settle,
            )
            watched.update(baseline="now", baseline_reason="by_ax")
            if failures:
                watched.update(failed_reads=len(failures), read_failure=failures[-1])
        else:
            self._ensure_screen_recording()
            if window_id is None:
                windows = self._ready_windows(running, info, timeout=_LAUNCH_WINDOW_TIMEOUT)
                window_id = int(self._indexed_window(windows, window_index)["window_id"])
            pid = int(info["pid"])
            picture = self._held_picture(window_id)
            if self.before_input_store is not None:
                # Taken even when this instance holds its own: a later wait
                # elsewhere must not measure from before the change this one sees.
                kept = self.before_input_store.load(self._overlay.agent_id, window_id)
                picture = picture or kept
            fresh = picture is not None and picture.checked
            unpictured = fresh or (picture is None and pid in self._unpictured)
            framed = picture is not None and picture is self._last_capture
            look, baseline, threshold, ignored = self._pixel_looks(
                window_id, picture, region, framed=framed, fresh=fresh,
            )
            from .capture import changed_area

            changed, settled, polls = self._until_settled(
                look, baseline, lambda before, after: changed_area(before, after) >= threshold,
                look_now=picture is not None and not fresh, deadline=deadline, settle=settle,
            )
            self._unpictured.discard(pid)
            watched.update(
                baseline="now" if unpictured or picture is None else "see" if framed else "input",
                window_id=window_id,
            )
            if unpictured:
                watched["baseline_reason"] = "checked_input"
            elif picture is None:
                watched["baseline_reason"] = "no_picture"
            if ignored:
                watched["ignored"] = ignored
        reason = watched.get("baseline_reason")
        if isinstance(reason, str):
            watched["baseline_note"] = f"measured from when this wait began: {_NOW_BASELINE[reason]}"
        watched.update(
            changed=changed, settled=settled, polls=polls,
            elapsed_ms=round((self._now() - started) * 1000),
        )
        return watched

    def _pixel_looks(
        self,
        window_id: int,
        picture: _Picture | None,
        region: tuple[float, float, float, float] | None,
        *,
        framed: bool,
        fresh: bool = False,
    ) -> tuple[Callable[[], GrayPrint], GrayPrint, float, float]:
        """How `wait_change` looks at a window: a fresh print, the baseline
        print, the square points two prints must differ by to count, and
        the square points left out because they changed by themselves
        before the last input (`changing_cells`). The baseline is
        ``picture``, the one held of the window, else the window now;
        ``fresh`` takes it now in ``picture``'s pixels. ``framed`` when
        they are the last `see`'s pixels, the ones ``region`` names."""
        from .capture import blanked, changing_cells, gray_print

        if region is not None and not framed:
            raise MacOSError(
                "region is in the pixels of the last mac.see of this window; see it first",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "region", "window_id": window_id},
            )
        if picture is None:
            first = self._window_image(
                window_id, max_width=_CHANGE_BASELINE_SIZE, max_height=_CHANGE_BASELINE_SIZE
            )
        elif fresh:
            first = self._window_image(
                window_id, max_width=None, max_height=None,
                size=(picture.capture.width, picture.capture.height),
            )
        else:
            first = picture.capture
        size, bounds = (first.width, first.height), first.bounds
        crop = None if region is None else self._print_crop(region, *size)
        if crop is None:
            points = (bounds["width"], bounds["height"])
            width = min(_PRINT_MAX_WIDTH, first.width,
                        math.ceil(points[0] / _PRINT_POINTS_PER_PIXEL))
            threshold = _CHANGE_AREA
        else:
            points = (crop[2] * bounds["width"] / first.width,
                      crop[3] * bounds["height"] / first.height)
            width = min(_PRINT_MAX_WIDTH, math.ceil(crop[2]))
            threshold = min(_CHANGE_AREA, _CHANGE_REGION_SHARE * points[0] * points[1])
        height = max(1, round(width * points[1] / points[0]))

        def shrink(image: object) -> GrayPrint:
            return gray_print(image, width=width, height=height, points=points, crop=crop)

        still = None if picture is None else picture.still
        boxes: tuple[tuple[int, int, int, int], ...] = ()
        if still is not None and all((shot.width, shot.height) == size for shot in still):
            cell = max(1, round(_STILL_CELL_POINTS * width / points[0]))
            boxes = changing_cells(
                shrink(still[0].image), shrink(still[1].image), cell=cell,
                least=_STILL_LEAST_SHARE * threshold, most=_STILL_MOST,
            )
        ignored = sum((right - left) * (bottom - top) for left, top, right, bottom in boxes)

        def look() -> GrayPrint:
            captured = self._window_image(window_id, max_width=None, max_height=None, size=size)
            if picture is not None:
                # The next wait measures from here, not from a change this one saw.
                picture.capture, picture.taken, picture.acted = captured, self._now(), False
                picture.checked = False
            return blanked(shrink(captured.image), boxes)

        return look, blanked(shrink(first.image), boxes), threshold, round(
            ignored * points[0] * points[1] / (width * height)
        )

    @staticmethod
    def _print_crop(region: object, width: int, height: int) -> tuple[float, float, float, float]:
        """``region`` checked against a ``width`` x ``height`` screenshot."""
        values = tuple(region) if isinstance(region, (tuple, list)) else ()
        if len(values) != 4 or not all(
            type(value) in (int, float) and math.isfinite(value) for value in values
        ):
            raise MacOSError(
                "region must be (x, y, width, height) in the last see's pixels",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "region"},
            )
        x, y, w, h = (float(value) for value in values)
        if w < 1 or h < 1 or x < 0 or y < 0 or x + w > width or y + h > height:
            raise MacOSError(
                f"region must lie inside the {width}x{height} screenshot",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "region", "width": width, "height": height},
            )
        return x, y, w, h

    def _ax_look(self, pid: int, failures: list[JSONValue]) -> tuple[str, ...] | None:
        """``pid``'s accessibility text, one entry per element, for
        `wait_change(by="ax")`; the caller's element indexes stay valid.
        None when a read cut the tree short, its ``read_failure`` added
        to ``failures``."""
        held = self._elements
        try:
            snapshot = self._snapshot_tree(
                self._application_element(pid, enhance=False),
                max_depth=None, max_nodes=None, include_menu_bar=False,
                attributes=_AX_LOOK_ATTRIBUTES, include_actions=False,
                include_settable=False, skip_unseen=True,
            )
        finally:
            self._elements = held
        if snapshot.read_cut:
            failures.append(snapshot.read_failure)
            return None
        return tuple(
            json.dumps({key: value for key, value in node.items() if key != "element_index"},
                       sort_keys=True, ensure_ascii=False)
            for node in snapshot.nodes
        )

    def _until_settled(
        self,
        look: Callable[[], _Look | None],
        baseline: _Look | None,
        differs: Callable[[_Look, _Look], bool],
        *,
        look_now: bool,
        deadline: float,
        settle: float,
    ) -> tuple[bool, bool, int]:
        """Look until a look unlike ``baseline`` has held for ``settle``
        seconds or ``deadline`` passes: (changed, settled, looks taken).
        ``look_now`` takes the first look at once, for a baseline taken
        before the change could have happened. A look of None could not
        be read and counts for nothing; with a baseline of None, the
        first look read becomes it."""
        looks, previous, since = 0, baseline, None
        while True:
            if looks or not look_now:
                remaining = deadline - self._now()
                if remaining <= 0:
                    return since is not None, False, looks
                self._pause(min(_CHANGE_POLL_SECONDS, remaining))
            current = look()
            looks += 1
            if current is None:
                continue
            if baseline is None:
                baseline = previous = current
                continue
            now = self._now()
            if not differs(baseline, current):
                since = None
            elif since is None or differs(previous, current):
                since = now
            previous = current
            if since is not None and now - since >= settle:
                return True, True, looks

    def _held_picture(self, window_id: int) -> _Picture | None:
        """The picture this process holds of window ``window_id``."""
        return next(
            (
                picture for picture in (self._last_capture, self._before_input)
                if picture is not None and picture.window_id == window_id
            ),
            None,
        )

    def _hold_before_input(self, pid: int | None, window_id: int | None = None) -> None:
        """Picture the window an input to ``pid`` is about to reach --
        ``window_id``'s, else the app's first, the one a wait on the app
        watches. A wait for this input's effect then measures from just
        before it, not from after it already showed or from before an
        earlier input. A held picture is retaken at its own size, keeping
        a `see`'s in the pixels ``region`` names; a capture costs about
        40ms. When no input came since the held picture, from a `see` or
        a wait, the two pictures show what changes by itself, which the
        wait leaves out (`_Picture.still`) until the next `see`; when that
        picture is under `_STILL_GAP_SECONDS` old, the input takes none.
        An input naming only the app skips the window listing when that
        look was of the app's first window. Without Screen Recording, a
        window, or a capture it keeps what it held, and the input goes out
        regardless. An input inside `_checked_input` on its thread takes
        no picture: every held picture of ``pid``'s windows counts it as an
        input that may have changed them, and a wait on one measures from
        when it begins. Each picture an input is about to change goes to
        `before_input_store` too, when one is set."""
        if pid is None:
            return
        if self._checked_thread == threading.get_ident():
            for held in (self._last_capture, self._before_input):
                if held is not None and held.owner == pid:
                    held.acted = held.checked = True
            self._unpictured.add(pid)
            return
        if self._unheld_thread == threading.get_ident():
            for held in (self._last_capture, self._before_input):
                if held is not None and held.owner == pid:
                    held.acted = True
            return
        self._unpictured.discard(pid)
        try:
            first_of = None
            picture = None
            if window_id is None:
                picture = next(
                    (
                        picture for picture in (self._last_capture, self._before_input)
                        if picture is not None and picture.first_of == pid and not picture.acted
                    ),
                    None,
                )
                if picture is None:
                    windows = self.windows(pid)
                    if not windows:
                        return
                    window_id, first_of = int(windows[0]["window_id"]), pid
            if picture is None:
                picture = self._held_picture(window_id)
            if picture is None:
                self._ensure_screen_recording()
                picture = self._before_input = _Picture(window_id, self._window_image(
                    window_id, max_width=_CHANGE_BASELINE_SIZE, max_height=_CHANGE_BASELINE_SIZE
                ), self._now(), pid, first_of, acted=True)
            elif not picture.acted and self._now() - picture.taken < _STILL_GAP_SECONDS:
                picture.acted = True
            else:
                earlier = None if picture.acted else picture.capture
                picture.acted = True
                self._ensure_screen_recording()
                picture.capture = self._window_image(
                    picture.window_id, max_width=None, max_height=None,
                    size=(picture.capture.width, picture.capture.height),
                )
                picture.taken = self._now()
                picture.checked = False
                if earlier is not None:
                    picture.still = (earlier, picture.capture)
        except MacOSError:
            return
        if self.before_input_store is not None:
            self.before_input_store.save(self._overlay.agent_id, picture.window_id, picture)

    # --- direct visual and keyboard input -------------------------------

    def _pid(self, app: str | int | None) -> int | None:
        if app is None and self._last_app is None:
            return None
        _, info = self._resolve_app(app)
        self._last_app = info
        return int(info["pid"])

    def _pictures_acted(self) -> None:
        """Count an activation or a script as an input to every held
        picture: each can change how any window looks, so two pictures
        around it no longer show only what changes by itself."""
        for picture in (self._last_capture, self._before_input):
            if picture is not None:
                picture.acted = True

    @contextmanager
    def _checked_input(self, checked: bool) -> Iterator[None]:
        """Inputs inside take no picture before them when ``checked``:
        their caller confirms the effect by a postcondition on the app's
        text, so the 40 to 1000ms capture would buy nothing."""
        outer = self._checked_thread
        if checked:
            self._checked_thread = threading.get_ident()
        try:
            yield
        finally:
            self._checked_thread = outer

    @contextmanager
    def _unheld_input(self, unheld: bool) -> Iterator[None]:
        """Suppress `_hold_before_input` captures during intermediate batch
        steps or headless reads while still marking held pictures as acted."""
        outer = self._unheld_thread
        if unheld:
            self._unheld_thread = threading.get_ident()
        try:
            yield
        finally:
            self._unheld_thread = outer

    def _input_pid(self, app: str | int | None, window_id: int | None, what: str) -> int:
        """The pid pointer input goes to: ``app``'s, else the owner's of
        the window ``window_id`` names, else the last app's."""
        if app is None and window_id is not None:
            app = self._described_window(window_id)["pid"]
        pid = self._pid(app)
        if pid is None:
            raise MacOSError(
                f"{what} requires an app or prior app snapshot",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "app"},
            )
        _resume(pid)
        return pid

    def _keyboard_window(self, pid: int, window_id: int | None, in_front: bool) -> int | None:
        """The window ``pid``'s keyboard input goes to: ``window_id``'s,
        made the app's key window first when it is not, else the app's
        focused window, None where accessibility cannot name it. Behind
        another app, where focus records reach it (`_focus_window`), a
        focused window holding no focused control is made key again too:
        LibreOffice, never made active, shows its document that way and
        drops every key until it is. Not while the app shows a menu, whose
        keys those are: making a window key closes it."""
        if window_id is not None:
            self._keyboard_target(pid, window_id)
        focused = self._focused_window_id(pid)
        target = focused if window_id is None else window_id
        if target is None:
            return None
        records = not in_front and _focus.available()
        if focused != target or (records and self._focused_control(pid) is None and not _focus.menus(pid)):
            self._focus_window(pid, target, focused, records=records)
        return target

    def _focused_control(self, pid: int) -> object | None:
        """``pid``'s focused element as accessibility names it, None for none."""
        return self._copy_attribute(self._application_element(pid, enhance=False), "AXFocusedUIElement")

    def _keyboard_target(self, pid: int, window_id: int) -> None:
        """Refuse keys meant for ``window_id`` unless ``pid`` owns it and it is on screen."""
        window = self._described_window(window_id)
        self._require_owner(window, pid)
        self._require_on_screen(window)

    def _guard_keyboard_window(self, pid: int, window_id: int, sent: int, total: int) -> None:
        """Stop typing once ``pid``'s keys go to a window accessibility
        names other than ``window_id``: something that does not wait its
        turn, a person's click or the app itself, moved them there."""
        focused = self._focused_window_id(pid)
        if focused is not None and focused != window_id:
            details: dict[str, JSONValue] = {
                "operation": "typing",
                "target_pid": pid,
                "window_id": window_id,
                "focused_window_id": focused,
                "characters_sent": sent,
            }
            if not sent:
                details["reason"] = "focus_moved_before_dispatch"
            raise FocusChangedError(
                f"Keys to pid {pid} moved from window {window_id} to window {focused} "
                f"after {sent} of {total} characters; stopped",
                details=details,
            )

    def _focused_window_id(self, pid: int) -> int | None:
        """The window ``pid``'s keys go to, None when accessibility cannot say."""
        focused = self._copy_attribute(
            self._application_element(pid, enhance=False), "AXFocusedWindow"
        )
        return None if focused is None else self._ax_window_id(focused)

    def _focused_element(self, pid: int, window_id: int | None) -> int | None:
        """The index of the element ``pid``'s keys go to, None when
        accessibility cannot name one or they go to a window other than
        ``window_id``."""
        if window_id is not None and self._focused_window_id(pid) != window_id:
            return None
        focused = self._copy_attribute(
            self._application_element(pid, enhance=False), "AXFocusedUIElement"
        )
        return None if focused is None else self._remember_element(focused)

    def _focus_takes_single_keys(self, pid: int) -> bool:
        """Whether accessibility names ``pid``'s keyboard focus as a control
        outside `TEXT_INPUT_ROLES`. A focus it cannot name is not one:
        Chrome names none until its tree is built, and took packed text
        exactly."""
        focused = self._copy_attribute(
            self._application_element(pid, enhance=False), "AXFocusedUIElement"
        )
        role = None if focused is None else self._copy_attribute(focused, "AXRole")
        return role is not None and role not in TEXT_INPUT_ROLES

    def _focus_window(self, pid: int, window_id: int, current: int | None, *, records: bool) -> None:
        """Make ``window_id`` the window ``pid``'s keys go to. With
        ``records``, for an app behind the person's, as a click in it would,
        without raising a window: WindowServer's focus records, sent to the
        app alone, move its key window from ``current``
        (`_focus.make_key`), and setting the app's ``AXFocusedWindow`` is
        the way left where they do not take; raising it would put it over
        the person's window. Otherwise, for the app in front, where the
        person sees what takes their keys, or where the records are not
        there, it is made main and raised among the app's own windows."""
        if not records:
            window = self._numbered_window(pid, window_id)
            if window is not None:
                AS.AXUIElementSetAttributeValue(window, "AXMain", True)
                AS.AXUIElementPerformAction(window, "AXRaise")
                deadline = self._now() + 0.5
                while self._focused_window_id(pid) != window_id and self._now() < deadline:
                    self._pause(0.02)

        def settled(within: float) -> bool:
            deadline = self._now() + within
            while self._now() < deadline and not (
                self._focused_window_id(pid) == window_id and self._focused_control(pid) is not None
            ):
                self._pause(0.04)
            return self._focused_window_id(pid) == window_id

        # The records go out twice at most: an app still handling the first
        # set takes the second.
        if records and not any(
            _focus.make_key(window_id, current if attempt == 0 else self._focused_window_id(pid))
            and settled(_KEY_WINDOW_SECONDS)
            for attempt in range(2)
        ):
            window = self._numbered_window(pid, window_id)
            if window is not None:
                AS.AXUIElementSetAttributeValue(
                    self._application_element(pid, enhance=False), "AXFocusedWindow", window
                )
                settled(_KEY_WINDOW_SECONDS / 2)
        focused = self._focused_window_id(pid)
        if focused != window_id:
            raise MacOSError(
                f"Keys to pid {pid} go to window {focused}, and accessibility could not "
                f"make window {window_id} the one that takes them; nothing was sent. "
                f"A mac.click in window {window_id} focuses it as a person would",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"pid": pid, "window_id": window_id, "focused_window_id": focused},
            )

    def _keyboard_result(
        self,
        app: str | int | None,
        pid: int,
        window_id: int | None,
        *,
        named_window: bool,
        in_front: bool,
    ) -> dict[str, JSONValue]:
        """What `key` and `type` report: the window that took the keys,
        whether its app was in front, and what to do when it was not."""
        result: dict[str, JSONValue] = {
            "pid": pid,
            "window_id": window_id,
            "target_is_frontmost": in_front,
        }
        if not in_front:
            watch = f"window_id={window_id}" if window_id is not None else str(pid)
            result["note"] = (
                f"pid {pid} was in the background, where some apps ignore posted keys: "
                f"mac.wait_change({watch}) says whether the window changed, and "
                f"mac.activate({pid}) first brings it forward"
            )
        warning = self._name_warning(app, pid, None if named_window else window_id)
        if warning is not None:
            result["warning"] = warning
        return result

    def _hit(
        self, pid: int, point: tuple[float, float]
    ) -> tuple[object | None, dict[str, JSONValue] | None]:
        """What accessibility finds in ``pid`` at screen ``point``: the
        element and its role, title, and description; None for both where
        the app shows it nothing, as a game that draws its own buttons."""
        root = self._application_element(pid, messaging_timeout=0.5, enhance=False)
        error, element = AS.AXUIElementCopyElementAtPosition(root, point[0], point[1], None)
        if error != _AX_SUCCESS or element is None:
            return None, None
        values = self._copy_attributes(element, ("AXRole", "AXTitle", "AXDescription"))
        return element, {
            name: str(values.get(attribute)) if values.get(attribute) else None
            for name, attribute in (
                ("role", "AXRole"), ("title", "AXTitle"), ("description", "AXDescription")
            )
        }

    def _pieces(self, pid: int, window_id: int | None) -> int | None:
        """How many buttons and images a window of ``pid`` holds, or None when
        it did not read: a file pasted into a chat or a note shows up as one."""
        held = self._elements
        try:
            snapshot = self._snapshot_tree(
                self._state_window(pid, window_id), max_depth=None, max_nodes=None, include_menu_bar=False,
                attributes=("AXRole",), include_actions=False, include_settable=False, skip_unseen=True,
            )
        except MacOSError:
            return None
        finally:
            self._elements = held
        return sum(node.get("role") in ("AXButton", "AXImage") for node in snapshot.nodes)

    def _page_draws_menu(self, element: object) -> bool:
        """Whether ``element`` opens a menu a web page draws inside its own
        window, which takes no keyboard focus: a pop up button in a page that
        holds no value. One that does is a ``<select>``, whose menu is macOS's."""
        if self._copy_attribute(element, "AXValue") not in (None, ""):
            return False
        node = element
        while node is not None:
            if self._copy_attribute(node, "AXRole") == "AXWebArea":
                return True
            node = self._copy_attribute(node, "AXParent")
        return False

    def _within(self, element: object, ancestor: object) -> bool:
        """Whether ``element`` is ``ancestor`` or lies inside it."""
        node = element
        while node is not None:
            if node == ancestor:
                return True
            node = self._copy_attribute(node, "AXParent")
        return False

    def _stands_in(self, found: object, aimed: object) -> bool:
        """Whether a hit test's ``found``, or the element that directly holds
        it, stands in for ``aimed``: of its role and its very frame.
        Chromium answers a hit test with element objects of its own, equal to
        none the tree walk gave: an Electron button came back as another
        ``AXButton`` of its frame and no title, around the text found.
        Nothing looser counts: an element that merely holds the aimed frame,
        or one like a holder of the aimed element, can be a dialog or a
        backdrop over it."""
        role = self._copy_attribute(aimed, "AXRole")
        frame = self._jsonable(self._copy_attribute(aimed, "AXFrame"))
        return isinstance(frame, dict) and any(
            node is not None and self._copy_attribute(node, "AXRole") == role
            and self._jsonable(self._copy_attribute(node, "AXFrame")) == frame
            for node in (found, self._copy_attribute(found, "AXParent"))
        )

    @staticmethod
    def _post(event: Any, pid: int | None) -> None:
        if pid is None:
            raise MacOSError(
                "Input requires an app or prior app snapshot",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "app"},
            )
        AS.CGEventPostToPid(pid, event)

    def _target_window(
        self, pid: int, point: tuple[float, float], window_id: int | None = None
    ) -> _TargetWindow:
        """Find the frontmost on-screen window of ``pid`` under ``point``,
        or check the one ``window_id`` names.

        Only a window `windows` would list counts by itself, so input
        routes to a window `see` can capture and never to a same-app
        tooltip or helper surface over it; a menu, popover, or panel
        takes input only when ``window_id`` names it. ``origin`` is the
        window's top-left screen point, which ``_route_to_window`` needs
        to express each event in window coordinates. Other apps' windows
        over the point do not matter: input posted to a pid only ever
        reaches that pid, so the covered window is still the one the
        event lands in.
        """
        if _set_window_location is None:
            raise MacOSError(
                "This macOS build lacks CGEventSetWindowLocation, so posted "
                "mouse input cannot be routed to a window",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"symbol": "CGEventSetWindowLocation"},
            )
        x, y = point
        if window_id is not None:
            window = self._described_window(window_id)
            self._require_owner(window, pid)
            bounds = window["bounds"]
            self._require_on_screen(window)
            if not (
                bounds["x"] <= x < bounds["x"] + bounds["width"]
                and bounds["y"] <= y < bounds["y"] + bounds["height"]
            ):
                raise MacOSError(
                    f"Screen point ({x:.0f}, {y:.0f}) is outside window {window_id}; "
                    "input there cannot land",
                    code=ErrorCode.BAD_REQUEST,
                    details={"window_id": window_id, "point": {"x": x, "y": y}, "bounds": bounds},
                )
            return _TargetWindow(window_id, (bounds["x"], bounds["y"]))
        for value in self._server_windows(on_screen_only=True):
            if not self._is_content_window(pid, value):
                continue
            bounds = value.get(AS.kCGWindowBounds) or {}
            left = float(bounds.get("X", 0))
            top = float(bounds.get("Y", 0))
            if (
                left <= x < left + float(bounds.get("Width", 0))
                and top <= y < top + float(bounds.get("Height", 0))
            ):
                return _TargetWindow(int(value[AS.kCGWindowNumber]), (left, top))
        raise MacOSError(
            f"No on-screen window of pid {pid} contains screen point "
            f"({x:.0f}, {y:.0f}); pointer input there cannot land. A menu or "
            f"panel there takes it once window_id names it: mac.windows({pid}, "
            "all_layers=True) lists them",
            code=ErrorCode.BAD_REQUEST,
            details={"pid": pid, "point": {"x": x, "y": y}},
        )

    @staticmethod
    def _route_to_window(
        event: Any, window: _TargetWindow, point: tuple[float, float]
    ) -> None:
        """Bind a mouse or scroll ``event`` at screen ``point`` to ``window``."""
        AS.CGEventSetIntegerValueField(event, _CG_EVENT_WINDOW_NUMBER, window.window_id)
        left, top = window.origin
        _set_window_location(
            objc.pyobjc_id(event), _CGPoint(point[0] - left, point[1] - top)
        )

    def _use_screenshot(self, screenshot: str | Path | None) -> None:
        """Map this call's screenshot coordinates through the PNG
        ``screenshot`` names, as if `see` had just taken it: its app
        becomes the one a call without ``app`` targets."""
        if screenshot is None:
            return
        record = {**_capture_record(screenshot), "path": str(Path(screenshot).expanduser())}
        self._last_screenshot = record
        if record["app"] is not None:
            self._last_app = record["app"]

    def _pictured_window(self, window_id: int | None, coordinate_space: str) -> int | None:
        """``window_id``, else the window shown in the picture coordinates
        were read off, so input lands in the window seen there and not in
        another of the app's windows over it or a surface beside it."""
        if window_id is not None or coordinate_space == "screen" or self._last_screenshot is None:
            return window_id
        return self._last_screenshot["window_id"]

    def _screen_point(
        self,
        x: float,
        y: float,
        coordinate_space: str,
        *,
        pid: int | None = None,
        bounded: bool = True,
    ) -> tuple[float, float]:
        """Resolve a coordinate to a screen point, bound to ``pid`` when given.

        Every caller aiming at an app (``click``, ``drag``, ``scroll``,
        ``move``, an AX hit test in one app) passes its ``pid``, so a
        window/screenshot-relative coordinate computed from a screenshot of
        one app is never applied to another, nor to a window that has moved
        since. A hit test across all apps has no ``pid`` and skips both
        checks. A display or region screenshot belongs to no app: it maps
        any app's coordinates, and it has no window that could move.
        ``bounded`` refuses a screenshot point outside the picture, which
        only a drag's end may name.
        """
        if coordinate_space == "screen":
            return float(x), float(y)
        if self._last_screenshot is None:
            raise MacOSError(
                "No screenshot in this run to map window or screenshot "
                "coordinates through: pass screenshot= the PNG path an earlier "
                "mac.see() printed, call mac.see() first, or pass "
                "coordinate_space='screen'",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "screenshot", "coordinate_space": coordinate_space},
            )
        shot = self._last_screenshot
        if pid is not None and shot["pid"] is not None and int(shot["pid"]) != int(pid):
            raise MacOSError(
                f"Last screenshot targets pid {shot['pid']}, not the pid {pid} "
                "this action targets; take a fresh screenshot for this app or "
                "pass coordinate_space='screen'",
                code=ErrorCode.BAD_REQUEST,
                details={
                    "parameter": "coordinate_space",
                    "screenshot_pid": int(shot["pid"]),
                    "target_pid": int(pid),
                },
            )
        if pid is not None and shot["window_id"] is not None:
            self._require_window_unchanged(shot)
        bounds = shot["bounds"]
        if coordinate_space == "screenshot":
            width, height = float(shot["width"]), float(shot["height"])
            if bounded and not (0 <= float(x) < width and 0 <= float(y) < height):
                raise MacOSError(
                    f"({float(x):g}, {float(y):g}) is outside the picture, which is "
                    f"{width:g} x {height:g} pixels; read the point off that picture "
                    "at its own size",
                    code=ErrorCode.BAD_REQUEST,
                    details={
                        "parameter": "x/y",
                        "point": {"x": float(x), "y": float(y)},
                        "width": width,
                        "height": height,
                    },
                )
            x = float(x) / float(shot["scale_x"])
            y = float(y) / float(shot["scale_y"])
        elif coordinate_space != "window":
            raise MacOSError(
                "coordinate_space must be 'screenshot', 'window', or 'screen'",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "coordinate_space", "value": coordinate_space},
            )
        return bounds["x"] + float(x), bounds["y"] + float(y)

    def _require_window_unchanged(self, shot: dict[str, Any]) -> None:
        """Refuse screenshot coordinates once their window moved or left the screen.

        A coordinate taken from a screenshot is only meaningful while the
        window still sits where the screenshot saw it. A closed, moved,
        resized, minimized, or other-Space window gets a fresh ``see()``
        instead of a click that lands somewhere else or nowhere.
        """
        window_id = int(shot["window_id"])
        current = self._window_description(window_id)
        if current is None:
            raise MacOSError(
                f"Window {window_id} from the last screenshot is gone; "
                "take a fresh screenshot",
                code=ErrorCode.WINDOW_CHANGED,
                details={"window_id": window_id, "reason": "closed"},
            )
        raw = current.get(AS.kCGWindowBounds) or {}
        bounds = {
            "x": float(raw.get("X", 0)),
            "y": float(raw.get("Y", 0)),
            "width": float(raw.get("Width", 0)),
            "height": float(raw.get("Height", 0)),
        }
        was = shot.get("window_bounds", shot["bounds"])
        if bounds != was:
            raise MacOSError(
                f"Window {window_id} moved or resized since the last screenshot; "
                "take a fresh screenshot",
                code=ErrorCode.WINDOW_CHANGED,
                details={
                    "window_id": window_id,
                    "reason": "moved",
                    "was": was,
                    "now": bounds,
                },
            )
        if not bool(current.get(AS.kCGWindowIsOnscreen, False)):
            raise MacOSError(
                f"Window {window_id} is not on screen (minimized, hidden, or on "
                "another Space); input at its coordinates cannot land",
                code=ErrorCode.WINDOW_CHANGED,
                details={"window_id": window_id, "reason": "off_screen"},
            )

    @staticmethod
    def _image_point(
        shot: dict[str, Any], screen_x: float, screen_y: float
    ) -> tuple[float, float, bool]:
        """Map a screen point into ``shot``'s image pixels; the flag says it lands inside."""
        bounds = shot["bounds"]
        image_x = (screen_x - float(bounds["x"])) * float(shot["scale_x"])
        image_y = (screen_y - float(bounds["y"])) * float(shot["scale_y"])
        inside = 0 <= image_x < float(shot["width"]) and 0 <= image_y < float(
            shot["height"]
        )
        return image_x, image_y, inside

    def _pointer_info(self, *, pid: int | None = None) -> dict[str, object] | None:
        """Describe the current virtual pointer position.

        ``pid``, when given, is the OS process id the caller's action just
        targeted. ``self._last_screenshot`` only ever describes one specific
        app's window; a caller that already bound its own action to a
        different app (``click``, a non-screen ``move``) must never have
        ``image``/``inside`` silently computed against a screenshot of that
        *other* app, since those pixel coordinates would be meaningless (or
        worse, misleadingly plausible) for the app the caller actually
        targeted. Passing no ``pid`` (``show_pointer``, a screen-space
        ``move``, which target no particular app at all) keeps reporting
        against whatever screenshot happens to be retained, if any -- there
        is no other app identity to compare it against.
        """
        if self._pointer_position is None:
            return None
        screen_x, screen_y = self._pointer_position
        result: dict[str, object] = {"screen": {"x": screen_x, "y": screen_y}}
        if self._overlay.identity is not None:
            result["agent_id"] = self._overlay.identity.agent_id
        shot = self._last_screenshot
        if shot is not None and (
            pid is None or shot["pid"] is None or int(shot["pid"]) == int(pid)
        ):
            image_x, image_y, inside = self._image_point(shot, screen_x, screen_y)
            result["image"] = {"x": image_x, "y": image_y}
            result["inside"] = inside
        return result

    def _show_element_pointer(self, element: ElementRef) -> bool:
        if self._overlay.identity is None:
            return False
        frame = element.get("frame") if isinstance(element, Mapping) else None
        if frame is None:
            try:
                frame = self.get(element, "AXFrame", missing_ok=True)
            except MacOSError:
                return False
        if not isinstance(frame, Mapping):
            return False
        coordinates = tuple(frame.get(key) for key in ("x", "y", "width", "height"))
        if not all(
            isinstance(value, (int, float)) and math.isfinite(value)
            for value in coordinates
        ):
            return False
        x, y, width, height = coordinates
        if width <= 0 or height <= 0:
            return False
        self._pointer_position = (x + width / 2, y + height / 2)
        with suppress(OSError):
            self._overlay.move(*self._pointer_position)
            return True
        return False

    def _pulse_element_pointer(self, marked: bool) -> None:
        if marked:
            with suppress(OSError):
                self._overlay.click()

    def move(
        self,
        x: float,
        y: float,
        *,
        app: str | None = None,
        screenshot: str | Path | None = None,
        coordinate_space: str = "screenshot",
        duration: float = 0.16,
    ) -> dict[str, Any]:
        """Animate the virtual pointer without moving the physical cursor.

        ``coordinate_space="screen"`` stays app-free, exactly like every
        other screen-space call in this file. Any other space converts
        through ``self._last_screenshot``, and that screenshot belongs to
        exactly one app -- so this requires ``app`` (or a prior app
        snapshot, exactly like ``click``/``drag``/``scroll``) to bind the
        conversion to, rather than silently reusing whatever screenshot
        ``self._last_screenshot`` last happened to hold regardless of
        which app it actually came from. ``screenshot`` names an earlier
        `see`'s PNG to convert through instead.
        """
        self._use_screenshot(screenshot)
        pid = None
        if coordinate_space != "screen":
            pid = self._pid(app)
            if pid is None:
                raise MacOSError(
                    "Move requires an app or prior app snapshot for "
                    "screenshot/window coordinates, or pass coordinate_space='screen'",
                    code=ErrorCode.BAD_REQUEST,
                    details={"parameter": "app"},
                )
        self._pointer_position = self._screen_point(x, y, coordinate_space, pid=pid)
        self._overlay.move(*self._pointer_position, duration=duration)
        pointer = self._pointer_info(pid=pid)
        assert pointer is not None
        return pointer

    def show_pointer(self) -> dict[str, Any]:
        if self._pointer_position is None:
            raise MacOSError(
                "Move the virtual pointer before showing it",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "pointer_position"},
            )
        self._overlay.show(*self._pointer_position)
        pointer = self._pointer_info()
        assert pointer is not None
        return pointer

    def hide_pointer(self) -> None:
        self._overlay.hide()

    def activate(
        self, app: str | int | None = None, *, timeout: float = 0.5
    ) -> dict[str, Any]:
        """Ask macOS to bring ``app`` frontmost and report what actually happened.

        Since macOS 14 activation is a request the system may decline.
        AppKit's request comes first; when ``app`` is not frontmost after
        ``timeout`` seconds and the person at this Mac has not used the
        keyboard or mouse since its wait, one Accessibility request sets
        the app's ``AXFrontmost``, the route System Events takes, and the
        frontmost app is observed for up to ``timeout`` again. Wine
        declined every AppKit request and took the Accessibility one in 19ms.
        ``activated`` says whether either took and ``via`` which:
        ``appkit`` or ``accessibility``, None when neither did. Nothing
        here retries further -- a request both routes decline means the
        person at the keyboard has priority, so hand off instead of
        asking again. While someone uses the keyboard or mouse, it waits
        for them to pause first, and with no pause in 2.5s it raises
        `timeout`, having asked nothing.
        """
        running, info = self._resolve_app(app)
        pid = int(info["pid"])
        self._require_agents_app(pid, f"bringing {info['name']} forward")
        self._yield_to_person(pid, f"bringing {info['name']} forward", forward=True)
        previous = self._frontmost_app()
        started = time.monotonic()
        # Sent first, so the agent screen companion takes the activation for
        # the agent's, not for the person typing at the Mac.
        activity.action(self._overlay.agent_id, "activate", app_pid=pid)
        running.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
        frontmost, activated = self._await_frontmost(pid, timeout)
        via = "appkit" if activated else None
        if (
            not activated
            and self._since_person() >= _PERSON_PAUSE_SECONDS
            and self.is_accessibility_trusted()
        ):
            AS.AXUIElementSetAttributeValue(
                AS.AXUIElementCreateApplication(pid), "AXFrontmost", True
            )
            frontmost, activated = self._await_frontmost(pid, timeout)
            via = "accessibility" if activated else None
        self._last_app = info
        self._pictures_acted()
        result = {
            "app": info,
            "activated": activated,
            "via": via,
            "previous": self._mark_owned(previous),
            "frontmost": self._mark_owned(frontmost),
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        }
        warning = self._name_warning(app, pid)
        if warning is not None:
            result["warning"] = warning
        return result

    def _await_frontmost(
        self, pid: int, timeout: float
    ) -> tuple[dict[str, JSONValue] | None, bool]:
        """The frontmost app once it is ``pid``, else when ``timeout``
        seconds have passed, and whether it is ``pid``."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            frontmost = self._frontmost_app()
            if frontmost is not None and int(frontmost["pid"]) == pid:
                return frontmost, True
            if time.monotonic() >= deadline:
                return frontmost, False
            time.sleep(0.02)

    def frontmost(self) -> dict[str, JSONValue] | None:
        """The app in front now: its name, bundle ID, pid, and path;
        ``harness_owned`` when it is this process or its pointer helper."""
        return self._mark_owned(self._frontmost_app())

    def _mark_owned(self, app: dict[str, JSONValue] | None) -> dict[str, JSONValue] | None:
        """``app`` flagged ``harness_owned`` when it is this process or
        the pointer helper it started, so a focus report never passes the
        harness's own Python off as an app the person brought forward."""
        if app is not None and app.get("pid") in (os.getpid(), self._overlay.pid):
            return {**app, "harness_owned": True}
        return app

    def launch(
        self, app: str, *, timeout: float = _LAUNCH_SECONDS, window: bool = True,
        arguments: Sequence[str] = (),
    ) -> dict[str, JSONValue]:
        """Start ``app`` without bringing it forward; return once it shows a
        window, and an Electron app the page in it.

        ``app`` is a name, bundle ID, or ``.app`` path. A copy already
        running from that bundle is used, not started again.
        ``window=False`` returns once the process runs, for an app that
        never shows a window; a menu bar app with none fails pointing at
        `do.status_item`. Only `activate` brings an app forward.
        ``arguments`` go to a copy this starts, never to one already running.
        """
        started = self._now()
        deadline = started + max(0.0, timeout)
        url = self._application_url(app)
        running = self._running_copy(url)
        launched = running is None
        if running is None:
            running = self._open_application(url, timeout=timeout, window=window, arguments=arguments)
        info = self._app_info(running)
        while info["pid"] == -1:
            # macOS can list an app before it has a process (Device Hub).
            remaining = deadline - self._now()
            if remaining <= 0:
                raise MacOSError(
                    f"{info['name']} was still launching after {timeout:g}s",
                    code=ErrorCode.TIMEOUT,
                    details={"app": info, "timeout": timeout},
                )
            self._pause(min(0.05, remaining))
            running = self._running_copy(url) or running
            info = self._app_info(running)
        windows: list[dict[str, JSONValue]] = []
        try:
            if window and launched:
                windows = self._wait_for_windows(info, timeout=timeout, deadline=deadline)
                if _runs_electron(int(info["pid"])):
                    self._await_page(int(info["pid"]), deadline)
            elif window:
                windows = self._ready_windows(running, info, timeout=timeout, deadline=deadline)
        except MacOSError as exc:
            timed_out = exc.code == ErrorCode.TIMEOUT.value
            if not (timed_out or exc.code == ErrorCode.ELEMENT_UNKNOWN.value):
                raise
            if exc.details.get("window_ids") or running.activationPolicy() != _ACCESSORY_POLICY:
                raise
            raise _no_window_error(
                info, timeout=timeout if timed_out else None, menu_bar=True
            ) from None
        self._last_app = info
        return {
            "app": info,
            "launched": launched,
            "windows": windows,
            "frontmost": self._mark_owned(self._frontmost_app()),
            "elapsed_ms": round((self._now() - started) * 1000),
        }

    def _await_page(self, pid: int, deadline: float) -> None:
        """Rest until the page of a starting Electron app holds something, or
        ``deadline``: its window comes seconds before, empty but for the title
        bar, and a chat read then had no chats."""
        while self._now() < deadline:
            held = self._elements
            try:
                nodes = self._snapshot_tree(
                    self._state_window(pid, None), max_depth=None, max_nodes=None, include_menu_bar=False,
                    attributes=("AXRole",), include_actions=False, include_settable=False, skip_unseen=True,
                ).nodes
            except MacOSError:
                nodes = []  # it is still starting
            finally:
                self._elements = held
            page = next((at for at, node in enumerate(nodes) if node.get("role") == "AXWebArea"), None)
            if page is not None and page + 1 < len(nodes) and int(nodes[page + 1]["depth"]) > int(nodes[page]["depth"]):
                return
            self._pause(0.1)

    def quit(
        self, app: str | int, *, timeout: float = 10.0, force: bool = False
    ) -> dict[str, JSONValue]:
        """Ask ``app`` to quit, as its Quit menu item would; return once it exited.

        Quit only an app this task opened. ``force=True`` ends it at once
        and loses unsaved work.
        """
        running, info = self._resolve_exact(app, verb="quit")
        started = self._now()
        if not (running.forceTerminate() if force else running.terminate()):
            raise MacOSError(
                f"{info['name']} refused the request to quit",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"app": info, "forced": force},
            )
        deadline = started + max(0.0, timeout)
        while not self._exited(int(info["pid"])):
            remaining = deadline - self._now()
            if remaining <= 0:
                raise MacOSError(
                    f"{info['name']} did not quit within {timeout:g}s; it may be "
                    f"asking to save: mac.see({info['pid']}) shows it. force=True "
                    "quits without saving",
                    code=ErrorCode.TIMEOUT,
                    details={"app": info, "timeout": timeout, "forced": force},
                )
            self._pause(min(0.05, remaining))
        if self._last_app is not None and self._last_app["pid"] == info["pid"]:
            self._last_app = None
        return {
            "app": info,
            "forced": force,
            "elapsed_ms": round((self._now() - started) * 1000),
        }

    def relaunch(
        self, app: str | int, *, timeout: float = _LAUNCH_SECONDS, window: bool = True,
        arguments: Sequence[str] = (),
    ) -> dict[str, JSONValue]:
        """Quit ``app`` and start the same bundle again, or start it if closed.

        The copy that was running is the one started again, so a fresh
        build relaunches from its own path, not from /Applications.
        """
        try:
            _, info = self._resolve_exact(app, verb="relaunch")
        except ApplicationNotFoundError:
            if not isinstance(app, str):
                raise
            return {**self.launch(app, timeout=timeout, window=window, arguments=arguments), "previous_pid": None}
        if not info["path"]:
            raise MacOSError(
                f"{info['name']} has no app bundle to start again",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"app": info},
            )
        self.quit(int(info["pid"]), timeout=timeout)
        # Launch Services refuses to start the app ("a miscellaneous error
        # occurred") until it too has let go of the copy that ended.
        deadline = self._now() + timeout
        while self._still_listed(int(info["pid"])) and self._now() < deadline:
            self._pause(0.02)
        result = self.launch(info["path"], timeout=timeout, window=window, arguments=arguments)
        return {**result, "previous_pid": info["pid"]}

    def _resolve_exact(
        self, app: str | int, *, verb: str
    ) -> tuple[NSRunningApplication, dict[str, JSONValue]]:
        """`_resolve_app`, refusing a partial name match: quitting "Notes"
        must never end "NotesHelper" because Notes itself is closed."""
        running, info = self._resolve_app(app)
        if isinstance(app, str):
            identities = (info["pid"], info["name"], info["bundle_id"], info["path"])
            if app.casefold() not in {str(value).casefold() for value in identities if value}:
                raise ApplicationNotFoundError(
                    f"No running application is named exactly {app!r}; the nearest "
                    f"is {info['name']} (pid {info['pid']}). Pass its pid to {verb} it",
                    details={"query": app, "nearest": info},
                )
        return running, info

    @staticmethod
    def _application_url(app: str) -> NSURL:
        """The installed bundle ``app`` names: a ``.app`` path, a bundle ID,
        or a name as Launch Services knows it."""
        if not isinstance(app, str) or not app.strip():
            raise MacOSError(
                "launch takes an app name, bundle ID, or .app path",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "app", "value": repr(app)},
            )
        path = Path(app).expanduser()
        if path.suffix == ".app" and path.is_dir():
            return NSURL.fileURLWithPath_(str(path.resolve()))
        workspace = NSWorkspace.sharedWorkspace()
        url = workspace.URLForApplicationWithBundleIdentifier_(app)
        if url is None:
            found = workspace.fullPathForApplication_(app)
            url = NSURL.fileURLWithPath_(found) if found else None
        if url is None:
            raise ApplicationNotFoundError(
                f"No installed application matches {app!r}; pass its name, "
                "bundle ID, or .app path",
                details={"query": app},
            )
        return url

    @classmethod
    def _running_copy(cls, url: NSURL) -> NSRunningApplication | None:
        """The running process started from the bundle at ``url``, if any.
        AppKit goes on listing an app for a moment after its process ended,
        and it is no copy then; one listed before it has a process (pid -1) is."""
        bundle = str(url.path())
        copies = [
            running
            for running in cls._running_applications()
            if not running.isTerminated()
            and running.bundleURL() is not None
            and str(running.bundleURL().path()) == bundle
            and ((pid := int(running.processIdentifier())) <= 0 or not cls._exited(pid))
        ]
        if len(copies) > 1:
            pids = [int(running.processIdentifier()) for running in copies]
            raise MacOSError(
                f"{len(copies)} copies of {bundle} are running (pids "
                f"{', '.join(map(str, pids))}); pass one pid to the next call",
                code=ErrorCode.APP_AMBIGUOUS,
                details={"query": bundle, "pids": pids},
            )
        return copies[0] if copies else None

    def _require_agents_app(self, pid: int, doing: str) -> None:
        """Refuse ``doing`` on a Mac that keeps the agents' screen when
        agent-display neither started nor claimed ``pid`` for agents: the
        app is the person's, and it would happen on his screen."""
        if _door() and not _claimed_for_agents(pid):
            raise MacOSError(
                f"pid {pid} is the person's app: agent-display neither started nor claimed it "
                f"for agents, so {doing} would happen on his screen. Nothing was done. "
                "mac.launch starts a closed app on the Agents display as the agents'; "
                "his apps take background input only",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"pid": pid, "reason": "not_agents_app"},
            )

    def _open_application(
        self, url: NSURL, *, timeout: float, window: bool = True, arguments: Sequence[str] = (),
    ) -> NSRunningApplication:
        """Start the bundle at ``url`` without bringing it forward and return
        its running process. On a Mac that keeps the agents' screen
        (`_door`) agent-display starts it, waits up to ``timeout`` for its
        first window when ``window``, puts its windows on the Agents display
        and claims it for the agent session above this process; elsewhere
        (a VM guest, a Mac without agent-display) Launch Services starts it."""
        if not _door():
            return self._launch_services(url, timeout=timeout, arguments=arguments)
        bundle = str(url.path())
        executable = shutil.which("agent-display") or str(_HOME / ".local" / "bin" / "agent-display")
        command = [
            executable, "launch", "--app", bundle, "--display", "Agents",
            "--timeout", f"{timeout if window else 0:g}",
        ]
        if arguments:
            if any(" " in each for each in arguments):
                raise MacOSError(
                    "agent-display starts apps only with arguments that hold no space",
                    code=ErrorCode.UNSUPPORTED_OP, details={"arguments": list(arguments)},
                )
            command += ["--args", " ".join(arguments)]
        try:
            done = subprocess.run(command, capture_output=True, text=True, check=False)
        except OSError as exc:
            raise MacOSError(
                f"This Mac keeps the agents' screen, where apps start only through "
                f"`agent-display launch`, and {executable} could not run: {exc.strerror}",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"path": bundle, "agent_display": executable},
            ) from None
        try:
            reply = json.loads(done.stdout)
        except ValueError:
            reply = {"error": (done.stderr or done.stdout).strip() or f"it exited {done.returncode}"}
        if done.returncode != 0 or "error" in reply or not isinstance(reply.get("pid"), int):
            raise MacOSError(
                f"agent-display could not start {bundle}: {reply.get('error', reply)}",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"path": bundle, "exit_status": done.returncode},
            )
        running, _ = self._resolve_app(int(reply["pid"]))
        return running

    @staticmethod
    def _launch_services(
        url: NSURL, *, timeout: float, documents: Sequence[NSURL] = (), arguments: Sequence[str] = ()
    ) -> NSRunningApplication:
        """Ask Launch Services to start the bundle at ``url``, or hand
        the copy running ``documents``, files or links, to open, without
        bringing it forward, and return its running process. Launch
        Services answers on its own queue, so no run loop turn is needed."""
        opened = threading.Event()
        outcome: list[tuple[NSRunningApplication | None, object]] = []

        def finished(running: NSRunningApplication | None, error: object) -> None:
            outcome.append((running, error))
            opened.set()

        configuration = NSWorkspaceOpenConfiguration.configuration()
        configuration.setActivates_(False)
        if arguments:
            configuration.setArguments_(list(arguments))
        workspace = NSWorkspace.sharedWorkspace()
        if documents:
            workspace.openURLs_withApplicationAtURL_configuration_completionHandler_(
                list(documents), url, configuration, finished,
            )
        else:
            workspace.openApplicationAtURL_configuration_completionHandler_(
                url, configuration, finished
            )
        bundle = str(url.path())
        if not opened.wait(max(0.0, timeout)):
            raise MacOSError(
                f"macOS did not {'hand the files to' if documents else 'start'} "
                f"{bundle} within {timeout:g}s",
                code=ErrorCode.TIMEOUT,
                details={"path": bundle, "timeout": timeout},
            )
        running, error = outcome[0]
        if running is None:
            reason = str(error.localizedDescription()) if error is not None else "no reason given"
            raise MacOSError(
                f"macOS could not open {bundle}: {reason}",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"path": bundle},
            )
        return running

    def _open_documents(self, pid: int, documents: Sequence[Path | str], *, timeout: float) -> int:
        """Hand ``documents``, files or links, to the running app ``pid`` to
        open, as a drop on its Dock icon does, leaving it where it is; the pid Launch
        Services gave them to, which with two copies of the app running
        can be the other one."""
        running, info = self._resolve_app(pid)
        bundle = running.bundleURL()
        if bundle is None:
            raise MacOSError(
                f"{info['name']} has no app bundle to open files with",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"app": info},
            )
        urls = [
            NSURL.fileURLWithPath_(str(each)) if isinstance(each, Path) else NSURL.URLWithString_(each)
            for each in documents
        ]
        return int(self._launch_services(bundle, timeout=timeout, documents=urls).processIdentifier())

    def _script_through_door(self, source: str, *, timeout: float | None) -> None:
        """Before ``source`` runs on a Mac that keeps the agents' screen,
        start each app it addresses that is not running through
        agent-display (`_open_application`), where AppleScript would start
        it on the person's screen, within the script's ``timeout`` or, with
        none, `_LAUNCH_SECONDS`; refuse a script that brings forward an
        app agents do not own, or starts an app with a shell ``open``."""
        if not _door():
            return
        if _SHELL_OPEN_APP.search(source):
            raise MacOSError(
                "The script starts an app with a shell `open`, outside agent-display's "
                "door, on the person's screen. Nothing ran. mac.launch(app) starts it on the "
                "Agents display first",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"reason": "shell_open"},
            )
        named = (self._application_url(match[1] or match[2]) for match in _SCRIPT_APPS.finditer(source))
        targets = list({str(url.path()): url for url in named}.values())
        running = [self._running_copy(url) for url in targets]
        if _SCRIPT_FORWARD.search(source):
            if not targets:
                raise MacOSError(
                    "The script brings an app forward, but names no app this check can find "
                    '(tell application "Name" or Application("Name")), so it could be the '
                    "person's. Nothing ran. Name the app in the script",
                    code=ErrorCode.UNSUPPORTED_OP,
                    details={"reason": "unnamed_forward"},
                )
            for app in running:
                if app is not None:
                    self._require_agents_app(int(app.processIdentifier()), "bringing it forward")
        for url, app in zip(targets, running, strict=True):
            if app is None:
                self._open_application(
                    url, timeout=_LAUNCH_SECONDS if timeout is None else timeout,
                    window=_has_windows(Path(str(url.path()))),
                )

    @staticmethod
    def _general_pasteboard() -> Board:
        """The pasteboard cmd+v pastes from."""
        return general()

    def _window_documents(self, pid: int) -> list[str]:
        """The file URLs ``pid``'s windows on this Space say they show."""
        return [
            str(document)
            for window in self._ax_windows(pid)
            if (document := self._copy_attribute(window, "AXDocument")) is not None
        ]

    @staticmethod
    def _application_with_pid(pid: int) -> Any | None:
        """AppKit's direct pid lookup, which can miss a live app."""
        return NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)

    @staticmethod
    def _exited(pid: int) -> bool:
        """Whether ``pid`` has left the kernel's process table. AppKit's pid
        lookup is no witness: it can miss an app that is still running."""
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:  # alive, owned by another user
            return False
        return False

    @staticmethod
    def _validate_button(button: str) -> str:
        button = button.casefold()
        if button not in _BUTTONS:
            raise MacOSError(
                f"Unknown mouse button {button!r}",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "button", "value": button},
            )
        return button

    @staticmethod
    def _validate_clicks(clicks: int) -> int:
        """``clicks`` as a count from 1 to `_MAX_CLICKS`: macOS has no
        gesture past a triple click, and every extra one is two more
        posted events and a 60ms wait."""
        if isinstance(clicks, bool) or not isinstance(clicks, int) or not 1 <= clicks <= _MAX_CLICKS:
            raise MacOSError(
                f"clicks must be a count from 1 to {_MAX_CLICKS}, not {clicks!r}",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "clicks", "value": clicks, "limit": _MAX_CLICKS},
            )
        return clicks

    @staticmethod
    def _modifier_flags(modifiers: str | Iterable[str] | None) -> int:
        """The event flags ``modifiers`` holds down during a pointer input:
        none, one name, names joined by ``+`` (``"cmd+shift"``), or a list
        of names, each of ``cmd``, ``shift``, ``alt``/``option`` or
        ``ctrl``/``control`` as `key` names them."""
        if modifiers is None:
            return 0
        names = modifiers.split("+") if isinstance(modifiers, str) else list(modifiers)
        flags = 0
        for name in names:
            flag = _MODIFIER_FLAGS.get(name.casefold()) if isinstance(name, str) else None
            if flag is None:
                raise MacOSError(
                    f"Unsupported modifier {name!r}; modifiers are cmd, shift, alt/option and ctrl/control",
                    code=ErrorCode.BAD_REQUEST,
                    details={"parameter": "modifiers", "value": str(name)},
                )
            flags |= flag
        return flags

    def _pointer_aim(
        self,
        x: float | None,
        y: float | None,
        element: ElementRef | None,
        *,
        app: str | int | None,
        window_id: int | None,
        screenshot: str | Path | None,
        coordinate_space: str,
    ) -> tuple[int, tuple[float, float] | None, int | None]:
        """The pid a pointer input aimed at ``x``, ``y`` or ``element``
        goes to, its screen point -- None for an element, whose point
        `_aimed_window` reads once the app's input is held -- and the
        window it names."""
        validate_click_aim(x, y, element)
        if element is not None:
            owner = self._element_pid(element) if app is None else app
            return self._input_pid(owner, window_id, "Pointer input"), None, window_id
        assert x is not None and y is not None
        self._use_screenshot(screenshot)
        pid = self._input_pid(app, window_id, "Pointer input")
        point = self._screen_point(x, y, coordinate_space, pid=pid)
        return pid, point, self._pictured_window(window_id, coordinate_space)

    def _own_window(self, element: ElementRef, window_id: int | None) -> int | None:
        """The window a click on ``element`` goes to: the one it lies in,
        which may be a panel, popover or sheet over the app's ordinary
        window. ``window_id`` counts where Accessibility names none, and
        naming another is refused."""
        own = None if names_text_line(element) else self._element_window_id(self._element(element))
        if own is not None and window_id is not None and own != window_id:
            raise MacOSError(
                f"The element lies in window {own}, not window {window_id}; leave window_id out",
                code=ErrorCode.BAD_REQUEST, details={"window_id": window_id, "element_window_id": own},
            )
        return own or window_id

    def _require_in_place(self, x: float, y: float, coordinate_space: str) -> None:
        """Refuse a click at ``x``, ``y`` of the last picture where what it shows
        there has moved up or down in the window since: a chat list that put
        another chat on top opened the wrong one."""
        shot = self._last_screenshot
        if coordinate_space != "screenshot" or shot is None or shot["window_id"] is None or not Path(str(shot.get("path"))).is_file():
            return
        from .capture import slid
        from .tour import load

        try:
            earlier = load(Path(str(shot["path"])))
            now = self._window_image(
                int(shot["window_id"]), max_width=int(shot["width"]), max_height=int(shot["height"])
            )
        except MacOSError:
            return
        # A cut or zoomed picture is of another part or size than the window's.
        if now.bounds != shot["bounds"]:
            return
        if moved := slid(earlier, now.image, x, y):
            raise MacOSError(
                f"What that picture shows at ({x:g}, {y:g}) has moved to ({x:g}, {y + moved:g}) since, so "
                "nothing was clicked; look again, or press it by its label",
                code=ErrorCode.WINDOW_CHANGED,
                details={"reason": "moved_since_picture", "x": x, "y": y + moved},
            )

    def _aimed_window(
        self, pid: int, point: tuple[float, float] | None, element: ElementRef | None, window_id: int | None
    ) -> tuple[tuple[float, float], _TargetWindow]:
        """The point and window a pointer input aimed by `_pointer_aim`
        lands in, holding ``pid``'s input: an element's center once it
        holds still, refused where another element covers it."""
        if element is not None:
            point = self._element_point(element, pid)
            window_id = self._own_window(element, window_id)
        assert point is not None
        window = self._target_window(pid, point, window_id)
        if element is not None:
            self._require_uncovered(element, pid, point, window.window_id)
        return point, window

    def click(
        self,
        x: float | None = None,
        y: float | None = None,
        *,
        element: ElementRef | None = None,
        app: str | int | None = None,
        window_id: int | None = None,
        screenshot: str | Path | None = None,
        button: str = "left",
        clicks: int = 1,
        coordinate_space: str = "screenshot",
        modifiers: str | Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Send one raw coordinate click to an app PID; never guess an AX action.

        The result carries ``window_id``: the window of ``app`` the click
        was routed to. A menu, popover, or panel takes the click only when
        ``window_id`` names it. The click still reaches that window when
        another app is frontmost, but AppKit passes a plain first click on
        an inactive app's view only where that view accepts first mouse;
        elsewhere it is dropped, and ``activate`` first is the cure.
        ``screenshot`` names the PNG of an earlier `see`, maybe from an
        earlier run, whose pixels ``x`` and ``y`` are; a point outside that
        picture is refused, and the click goes to the window it shows.

        ``element``, a match or index a search returned, aims the click
        instead of ``x`` and ``y``: at the center of the element's frame
        once it holds still, in the element's own process -- for a
        control that ignores ``AXPress``, as a SwiftUI row can. An element
        still moving after half a second, or one where accessibility finds
        another element over its center, is refused and nothing is clicked.
        So is a point of a picture whose place now shows something else while
        what was there stands further up or down (`_require_in_place`).
        A line `text` read aims at the center of its box once that box,
        captured again, still reads the line in the same window, unmoved;
        otherwise nothing is clicked. ``modifiers`` (``"cmd"``,
        ``"shift"``, ``"cmd+shift"`` or a list) are held on every event of
        the click, as a shift-click or command-click.

        With ``app`` in front, the click first waits for the person at
        this Mac to pause their own keyboard and mouse input; with no
        pause in 2.5s it raises `timeout`, having sent nothing.
        """
        validate_click_aim(x, y, element)
        self._ensure_accessibility()
        self._ensure_post_events()
        button = self._validate_button(button)
        clicks = self._validate_clicks(clicks)
        flags = self._modifier_flags(modifiers)
        pid, aimed, window_id = self._pointer_aim(
            x, y, element, app=app, window_id=window_id, screenshot=screenshot,
            coordinate_space=coordinate_space,
        )
        with app_input(pid, _INPUT_WAIT):
            self._yield_to_person(pid, "a click in the app in front")
            if element is None:
                self._require_in_place(x, y, coordinate_space)
            point, window = self._aimed_window(pid, aimed, element, window_id)
            in_front = self._post_click(
                pid, point, window, button=button, clicks=clicks, modifiers=flags
            )
        activity.action(self._overlay.agent_id, "click", app_pid=pid, window_id=window.window_id)
        return self._pointer_result(
            app, pid, window.window_id, in_front=in_front,
            background="AppKit passes a first click only to a view that accepts first "
            "mouse, so this one may have been dropped",
        )

    def _pointer_result(
        self, app: str | int | None, pid: int, window_id: int, *, in_front: bool, background: str
    ) -> dict[str, object]:
        """What a pointer input reports: the virtual pointer, the window it
        went to, whether its app was in front, and, when it was not, what
        ``background`` says may have been lost there and how to tell."""
        pointer = self._pointer_info(pid=pid)
        assert pointer is not None
        pointer["window_id"] = window_id
        pointer["target_is_frontmost"] = in_front
        if not in_front:
            pointer["note"] = (
                f"pid {pid} was in the background, where {background}: "
                f"mac.wait_change(window_id={window_id}) says whether the window changed, "
                f"and mac.activate({pid}) first brings it forward"
            )
        warning = self._name_warning(app, pid)
        if warning is not None:
            pointer["warning"] = warning
        return pointer

    def _element_pid(self, element: ElementRef) -> int | None:
        """The process ``element`` runs in: the pid a match names, or a
        local element's own. None for an agent's handle, which names no
        process, so the click goes where any click without one goes."""
        if isinstance(element, Mapping):
            named = element.get("pid")
            return named if isinstance(named, int) else None
        resolved = self._element(element)
        if not self._is_ax_element(resolved):
            return None
        error, pid = AS.AXUIElementGetPid(resolved, None)
        return int(pid) if error == _AX_SUCCESS else None

    def _element_point(
        self, element: ElementRef, pid: int, *, within: float = _STILL_SECONDS
    ) -> tuple[float, float]:
        """The center of ``element``'s frame once it holds still, in
        screen points, for a click posted to process ``pid``, which must
        be the element's own: a click meant for one app never lands in
        another app's window that happens to lie under the same point.

        The frame is read again a display frame later, and again until
        two readings agree, for at most `_STILL_SECONDS` and never past
        ``within`` seconds. An element still moving then is refused, and
        nothing is clicked. One that shows only a sliver, as Chromium
        reports a control scrolled all but out of view, is scrolled into
        view first (``AXScrollToVisible``): the center of the sliver lay on
        the field above Rillwatch's Save button. A line `text` read aims at
        the center of its box, which `_require_uncovered` reads again."""
        owner = self._element_pid(element)
        if owner not in (None, pid):
            raise MacOSError(
                f"The element is in process {owner}, not {pid}; aim the click at its own app",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "element", "pid": owner, "target_pid": pid},
            )
        if is_text_match(element):
            frame = element["frame"]
            return frame["x"] + frame["width"] / 2, frame["y"] + frame["height"] / 2
        if not isinstance(element, int):
            element = self._remember_element(self._element(element))
        bound = min(_STILL_SECONDS, within)

        def still(settled: float) -> dict[str, float] | None:
            frame = self.get(element, "AXFrame")
            while True:
                self._pause(max(0.0, min(_FRAME_SECONDS, settled - self._now())))
                again = self.get(element, "AXFrame")
                if again == frame:
                    return frame
                if self._now() >= settled:
                    raise MacOSError(
                        f"The element was still moving after {bound:.2f}s; nothing was clicked",
                        code=ErrorCode.TIMEOUT,
                        details={"reason": "still_moving", "frame": again},
                    )
                frame = again

        frame = still(self._now() + bound)
        resolved = self._element(element)
        if (
            frame and 0 < min(frame["width"], frame["height"]) < _SLIVER_POINTS
            and self._is_ax_element(resolved) and "AXScrollToVisible" in self._actions(resolved)
        ):
            AS.AXUIElementPerformAction(resolved, "AXScrollToVisible")
            frame = still(self._now() + bound)
        if not frame or frame["width"] <= 0 or frame["height"] <= 0:
            raise MacOSError(
                f"The element has no area on screen to click: its frame is {frame}",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"frame": frame},
            )
        return frame["x"] + frame["width"] / 2, frame["y"] + frame["height"] / 2

    def _require_uncovered(
        self, element: ElementRef, pid: int, point: tuple[float, float], window_id: int
    ) -> None:
        """Refuse a click on ``element`` at ``point`` where accessibility
        finds, in window ``window_id`` the click is routed to, an element
        that neither holds nor lies inside it. One found in another of
        the app's windows, as a floating panel over a document or the
        front window over a named one behind it, takes no click routed
        here, and a center where the app names nothing keeps the click.
        Chromium's first answer can be cached or approximate; asking
        starts an asynchronous refresh (``CachingAsyncHitTest`` in
        browser_accessibility_manager.cc). Check the refreshed answer
        even when the first one matched. A line `text` read is checked
        by its pixels instead (`_require_text_unchanged`)."""
        if is_text_match(element):
            self._require_text_unchanged(element, window_id)
            return
        aimed = self._element(element)
        if not self._is_ax_element(aimed):
            return
        found, hit = self._hit(pid, point)
        matched = hit is None or self._within(found, aimed) or self._within(aimed, found) or self._stands_in(found, aimed)
        if not matched or _is_chromium_app(pid):
            self._pause(_HIT_AGAIN_SECONDS)
            found, hit = self._hit(pid, point)
            matched = hit is None or self._within(found, aimed) or self._within(aimed, found) or self._stands_in(found, aimed)
        if matched:
            return
        found_window = self._ax_window_id(self._copy_attribute(found, "AXWindow"))
        if found_window is not None and found_window != window_id:
            return
        named = hit["title"] or hit["description"]
        raise MacOSError(
            f"Accessibility finds {hit['role']}{f' {named!r}' if named else ''} at the "
            "element's center, not the element; nothing was clicked",
            code=ErrorCode.UNSUPPORTED_OP,
            details={"point": {"x": point[0], "y": point[1]}, "found": hit},
        )

    def _require_text_unchanged(self, match: Match, window_id: int) -> None:
        """Refuse a click on a line `text` read unless the click goes to
        the window it was read in, that window has neither moved nor
        resized, and the line's box, captured and read again now, still
        shows its text."""
        if window_id != match.get("window_id"):
            raise MacOSError(
                f"The click would go to window {window_id}, not window "
                f"{match.get('window_id')} the text was read in; nothing was clicked",
                code=ErrorCode.WINDOW_CHANGED,
                details={"reason": "other_window", "window_id": window_id},
            )
        self._ensure_screen_recording()
        captured = self._window_image(window_id, max_width=None, max_height=None)
        if captured.bounds != match.get("window"):
            raise MacOSError(
                "The window moved or resized since its text was read; read it again; "
                "nothing was clicked",
                code=ErrorCode.WINDOW_CHANGED,
                details={"reason": "moved", "was": match.get("window"), "now": captured.bounds},
            )
        frame = match["frame"]
        margin = frame["height"] / 2
        from .capture import reframed

        box = reframed(
            captured,
            {
                "x": frame["x"] - margin, "y": frame["y"] - margin,
                "width": frame["width"] + 2 * margin, "height": frame["height"] + 2 * margin,
            },
            zoom=1, max_width=None, max_height=None,
        )
        lines = recognize(box.image, box.bounds)
        if not still_reads(match, lines):
            now = " ".join(line["text"] for line in lines)
            raise MacOSError(
                f"The line read {match['text']!r}, and its box now reads {now!r}; read "
                "the window again; nothing was clicked",
                code=ErrorCode.ELEMENT_UNKNOWN,
                details={"reason": "text_changed", "was": match["text"], "now": now},
            )

    def _post_click(
        self,
        pid: int,
        point: tuple[float, float],
        window: _TargetWindow,
        *,
        button: str,
        clicks: int,
        modifiers: int = 0,
    ) -> bool:
        """Post ``clicks`` presses of ``button`` at screen ``point``, each
        routed to ``window`` with the ``modifiers`` flags held, and say
        whether ``pid`` was frontmost then.
        ``click`` resolves those three for a raw call; ``mac.do.click``
        resolves them itself, before it reserves anything, and hands them
        over so the window it reports is the one the events carry. With
        ``pid`` in front, it posts nothing unless the person at this Mac
        is still pausing, as the click waited for before it aimed."""
        with app_input(pid, _INPUT_WAIT):
            self._hold_before_input(pid, window.window_id)
            focus_before = self._frontmost_app()
            if focus_before is not None and int(focus_before["pid"]) == pid:
                self._await_person_pause("a click in the app in front", wait=0.0)
            self._pointer_position = point
            self._overlay.move(*point)
            down_type, up_type, _ = _MOUSE_EVENTS[button]
            gesture = _gesture()
            for click_count in range(1, clicks + 1):
                for event_type in (down_type, up_type):
                    self._post_mouse(
                        pid, window, button, event_type, point, gesture, click_state=click_count,
                        flags=modifiers,
                    )
                    time.sleep(0.01 if event_type == down_type else 0.005)
                self._guard_focus(focus_before, pid, "click")
        self._overlay.click()
        return focus_before is not None and int(focus_before["pid"]) == pid

    def _post_mouse(
        self,
        pid: int,
        window: _TargetWindow,
        button: str,
        event_type: int,
        point: tuple[float, float],
        gesture: int,
        *,
        click_state: int | None = None,
        flags: int = 0,
    ) -> None:
        """Create one ``button`` mouse event of ``event_type`` at screen
        ``point``, holding the modifier ``flags``, bind it to ``window``,
        mark it as part of ``gesture`` (`_gesture`), and post it to ``pid``."""
        event = AS.CGEventCreateMouseEvent(
            self._pointer_source, event_type, point, _BUTTONS[button]
        )
        self._route_to_window(event, window, point)
        AS.CGEventSetIntegerValueField(event, _CG_EVENT_GESTURE, gesture)
        if click_state is not None:
            AS.CGEventSetIntegerValueField(event, AS.kCGMouseEventClickState, click_state)
        # Said even when none is held: the source goes on giving every later
        # event the modifiers of the last one posted.
        AS.CGEventSetFlags(event, flags)
        self._post(event, pid)

    def hover(
        self,
        x: float | None = None,
        y: float | None = None,
        *,
        element: ElementRef | None = None,
        app: str | int | None = None,
        window_id: int | None = None,
        screenshot: str | Path | None = None,
        coordinate_space: str = "screenshot",
    ) -> dict[str, object]:
        """Post one mouse-moved event to ``app``'s window at ``x``, ``y``,
        or at ``element``'s center, as `click` aims, without moving the
        physical pointer: what a view shows under a resting pointer, a
        tooltip, a hover menu or a web page's ``:hover``, shows for it.
        It waits for the person's pause as a click does, routes to the
        window under the point (or the one ``window_id`` names), refuses
        a covered element, and stops with `FocusChangedError` if the app
        comes forward. The result is `click`'s."""
        self._ensure_accessibility()
        self._ensure_post_events()
        pid, aimed, window_id = self._pointer_aim(
            x, y, element, app=app, window_id=window_id, screenshot=screenshot,
            coordinate_space=coordinate_space,
        )
        with app_input(pid, _INPUT_WAIT):
            self._yield_to_person(pid, "hovering in the app in front")
            point, window = self._aimed_window(pid, aimed, element, window_id)
            self._hold_before_input(pid, window.window_id)
            focus_before = self._frontmost_app()
            if focus_before is not None and int(focus_before["pid"]) == pid:
                self._await_person_pause("hovering in the app in front", wait=0.0)
            self._pointer_position = point
            self._overlay.move(*point)
            self._post_mouse(pid, window, "left", AS.kCGEventMouseMoved, point, _gesture())
            self._guard_focus(focus_before, pid, "hover")
        activity.action(self._overlay.agent_id, "hover", app_pid=pid, window_id=window.window_id)
        return self._pointer_result(
            app, pid, window.window_id,
            in_front=focus_before is not None and int(focus_before["pid"]) == pid,
            background="some views follow the pointer only in the active app",
        )

    def drag(
        self,
        from_x: float,
        from_y: float,
        to_x: float,
        to_y: float,
        *,
        app: str | int | None = None,
        window_id: int | None = None,
        screenshot: str | Path | None = None,
        button: str = "left",
        coordinate_space: str = "screenshot",
        duration: float = 0.25,
        steps: int = 12,
        modifiers: str | Iterable[str] | None = None,
    ) -> dict[str, object]:
        """Drag ``button`` from one point to another in ``app``, every
        event routed to the window that took the mouse-down and holding
        ``modifiers`` as `click` does, as an option-drag copies. The
        result is `click`'s, with the ``start`` screen point."""
        self._ensure_accessibility()
        self._ensure_post_events()
        button = self._validate_button(button)
        flags = self._modifier_flags(modifiers)
        self._use_screenshot(screenshot)
        pid = self._input_pid(app, window_id, "Pointer input")
        start = self._screen_point(from_x, from_y, coordinate_space, pid=pid)
        end = self._screen_point(to_x, to_y, coordinate_space, pid=pid, bounded=False)
        # AppKit keeps a drag on the window that took the mouse-down, so
        # every event is routed there even once the point leaves it.
        window = self._target_window(
            pid, start, self._pictured_window(window_id, coordinate_space)
        )
        with app_input(pid, _INPUT_WAIT):
            self._yield_to_person(pid, "a drag in the app in front")
            self._hold_before_input(pid, window.window_id)
            focus_before = self._frontmost_app()
            self._pointer_position = start
            self._overlay.move(*start, duration=0)
            self._overlay.move(*end, duration=duration)
            down_type, up_type, drag_type = _MOUSE_EVENTS[button]
            gesture = _gesture()

            def post(event_type: int, point: tuple[float, float]) -> None:
                self._post_mouse(pid, window, button, event_type, point, gesture, flags=flags)

            post(down_type, start)
            self._pointer_position = end
            for index in range(1, max(1, steps) + 1):
                ratio = index / max(1, steps)
                post(
                    drag_type,
                    (
                        start[0] + (end[0] - start[0]) * ratio,
                        start[1] + (end[1] - start[1]) * ratio,
                    ),
                )
                time.sleep(max(0.0, duration) / max(1, steps))
            post(up_type, end)
            self._guard_focus(focus_before, pid, "drag")
        activity.action(self._overlay.agent_id, "drag", app_pid=pid, window_id=window.window_id)
        result = self._pointer_result(
            app, pid, window.window_id,
            in_front=focus_before is not None and int(focus_before["pid"]) == pid,
            background="a view of an inactive app may take the first mouse-down as a click "
            "that only activates it, so this drag may not have moved anything",
        )
        result["start"] = {"x": start[0], "y": start[1]}
        return result

    def scroll(
        self,
        delta_y: int,
        delta_x: int = 0,
        *,
        app: str | int | None = None,
        window_id: int | None = None,
        screenshot: str | Path | None = None,
        unit: str = "pixel",
        x: float | None = None,
        y: float | None = None,
        coordinate_space: str = "screenshot",
    ) -> dict[str, JSONValue]:
        """Scroll ``app`` at ``x``/``y``; with no point, at the center of the
        window ``window_id`` names, else of the window in ``app``'s last
        screenshot or the one ``screenshot`` names, else of ``app``'s
        frontmost window.

        A scroll event only lands in the window it is routed to, so the
        point decides which window scrolls; there is no app-wide scroll.
        The result names that window, whether the app was in front, and
        ``scrolled``: whether the scroll bars of the scroll area under the
        point moved (`_scroll_bars`), None where accessibility shows none;
        False is a view already at its end, or one that did not take the
        scroll. ``scroll_position`` is where its bars then stand, 0 to 1.
        """
        self._ensure_accessibility()
        self._ensure_post_events()
        units = {
            "pixel": AS.kCGScrollEventUnitPixel,
            "line": AS.kCGScrollEventUnitLine,
        }
        try:
            scroll_unit = units[unit]
        except KeyError as exc:
            raise MacOSError(
                "Scroll unit must be 'pixel' or 'line'",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "unit", "value": unit},
            ) from exc
        if (x is None) != (y is None):
            raise MacOSError(
                "Provide both x and y when targeting a scroll point",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "x/y"},
            )
        self._use_screenshot(screenshot)
        pid = self._input_pid(app, window_id, "Scroll input")
        if (x is None or y is None) and window_id is not None:
            bounds = self._described_window(window_id)["bounds"]
            x, y = bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2
            coordinate_space = "screen"
        elif x is None or y is None:
            shot = self._last_screenshot
            if shot is not None and shot["pid"] == pid:
                bounds = shot["bounds"]
                x, y = bounds["width"] / 2, bounds["height"] / 2
                coordinate_space = "window"
            else:
                front = next(
                    (
                        value.get(AS.kCGWindowBounds) or {}
                        for value in self._server_windows(on_screen_only=True)
                        if self._is_content_window(pid, value)
                    ),
                    None,
                )
                if front is None:
                    raise MacOSError(
                        f"Scroll needs a point, and process {pid} shows no window to "
                        "scroll the center of: pass x/y, window_id= from "
                        "mac.windows(all_layers=True), or screenshot= of an earlier see",
                        code=ErrorCode.BAD_REQUEST,
                        details={"parameter": "x/y", "pid": pid},
                    )
                x = float(front.get("X", 0)) + float(front.get("Width", 0)) / 2
                y = float(front.get("Y", 0)) + float(front.get("Height", 0)) / 2
                coordinate_space = "screen"
        point = self._screen_point(x, y, coordinate_space, pid=pid)
        window = self._target_window(
            pid, point, self._pictured_window(window_id, coordinate_space)
        )
        with app_input(pid, _INPUT_WAIT):
            self._hold_before_input(pid, window.window_id)
            self._pointer_position = point
            self._overlay.move(*point)

            focus_before = self._frontmost_app()

            maximum = 100 if unit == "pixel" else 10
            y_steps = _split_scroll_delta(delta_y, maximum)
            x_steps = _split_scroll_delta(delta_x, maximum)
            count = max(len(y_steps), len(x_steps))
            y_steps.extend([0] * (count - len(y_steps)))
            x_steps.extend([0] * (count - len(x_steps)))

            area = self._scroll_area(pid, point)
            before = None if area is None else self._scroll_position(area)
            for step_y, step_x in zip(y_steps, x_steps, strict=True):
                event = AS.CGEventCreateScrollWheelEvent(
                    self._event_source, scroll_unit, 2, int(step_y), int(step_x)
                )
                AS.CGEventSetLocation(event, point)
                self._route_to_window(event, window, point)
                # As in `_post_mouse`: a command-click before it made it zoom.
                AS.CGEventSetFlags(event, 0)
                self._post(event, pid)
                time.sleep(0.01)
                self._guard_focus(focus_before, pid, "scroll")
        activity.action(self._overlay.agent_id, "scroll", app_pid=pid, window_id=window.window_id)
        after = before
        if area is not None and before is not None:
            settled = self._now() + _SCROLL_WATCH_SECONDS
            while (after := self._scroll_position(area)) == before and self._now() < settled:
                self._pause(_FRAME_SECONDS)
        return {
            "pid": pid,
            "window_id": window.window_id,
            "target_is_frontmost": focus_before is not None and int(focus_before["pid"]) == pid,
            "point": {"x": point[0], "y": point[1]},
            "scrolled": None if before is None else after != before,
            "scroll_position": after,
        }

    def _scroll_area(self, pid: int, point: tuple[float, float]) -> object | None:
        """The scroll area accessibility finds at screen ``point`` in
        ``pid``, or holding what it finds there; None where it names none."""
        node, _ = self._hit(pid, point)
        while node is not None:
            if self._copy_attribute(node, "AXRole") == "AXScrollArea":
                return node
            node = self._copy_attribute(node, "AXParent")
        return None

    def _scroll_position(self, area: object) -> dict[str, float] | None:
        """Where ``area``'s vertical and horizontal scroll bars stand, each
        0 at the top or left to 1 at the end; None where it shows neither."""
        position: dict[str, float] = {}
        for name, attribute in (("vertical", "AXVerticalScrollBar"), ("horizontal", "AXHorizontalScrollBar")):
            bar = self._copy_attribute(area, attribute)
            value = None if bar is None else self._copy_attribute(bar, "AXValue")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                position[name] = float(value)
        return position or None

    def type(
        self, text: str, *, app: str | int | None = None, window_id: int | None = None
    ) -> dict[str, JSONValue]:
        """Type ``text`` into ``app`` as keyboard events.

        When ``app`` is frontmost the text goes in packed: each key event
        carries a run of up to `_TYPE_CHUNK_UNITS` UTF-16 units, split
        only between code points, with no pause between events. 128
        characters land in about 30ms that way instead of 1.6s, exact in
        TextEdit, Notes, Safari and Chrome (280 of 280 trials). An
        inactive app, or one whose keyboard focus accessibility names as
        something other than a text field, text area or combo box when
        typing starts, gets one event pair per character with a 10ms
        pause: a background Chrome drops every event carrying more than
        one unit, and Calculator's keypad reads one key per event.
        Newline, carriage return and tab always travel alone as Return
        and Tab key events, so the app sees the key rather than a pasted
        character.

        ``window_id`` names the window to type into, and its owner is the
        app: it becomes the app's focused window first, as a click on it
        would make it, without bringing the app forward. The result names
        the window that took the keys, None where accessibility cannot
        say, and whether the app was in front. In the background, typing
        stops with `FocusChangedError` before the next character once the
        app's keys go to another window.

        With ``app`` in front, the text first waits for the person at this
        Mac to pause their own keyboard and mouse input; with no pause in
        2.5s it raises `timeout`, having sent nothing.
        """
        self._ensure_accessibility()
        self._ensure_post_events()
        pid = self._input_pid(app, window_id, "Keyboard input")
        with app_input(pid, _INPUT_WAIT):
            self._yield_to_person(pid, "typing into the app in front")
            self._refuse_secret_input(pid, "type")
            self._hold_before_input(pid, window_id)
            focus_before = self._frontmost_app()
            in_front = focus_before is not None and int(focus_before["pid"]) == pid
            target = self._keyboard_window(pid, window_id, in_front)
            packed = in_front and not self._focus_takes_single_keys(pid)
            taker = self._keys_taken_by(pid)
            sent = 0
            for chunk in _typing_chunks(text, packed=packed):
                if not in_front and target is not None:
                    self._guard_keyboard_window(pid, target, sent, len(text))
                if packed and chunk not in _KEY_ONLY_CHARACTERS:
                    keycode, flags = 0, 0
                else:
                    keycode, flags = _character_key(chunk)
                down = AS.CGEventCreateKeyboardEvent(self._event_source, keycode, True)
                up = AS.CGEventCreateKeyboardEvent(self._event_source, keycode, False)
                length = len(chunk.encode("utf-16-le")) // 2
                AS.CGEventKeyboardSetUnicodeString(down, length, chunk)
                AS.CGEventKeyboardSetUnicodeString(up, length, chunk)
                AS.CGEventSetFlags(down, flags)
                AS.CGEventSetFlags(up, flags)
                self._post(down, taker)
                self._post(up, taker)
                sent += len(chunk)
                if not packed:
                    time.sleep(0.01)
                if not in_front:
                    # A frontmost app took focus already, so the guard that
                    # stops when the target steals it has nothing to catch.
                    self._guard_focus(focus_before, pid, "typing")
            self._note_typed(pid, target, self._focused_control(pid))
        activity.action(self._overlay.agent_id, "type", app_pid=pid, window_id=target)
        return self._keyboard_result(
            app, pid, target, named_window=window_id is not None, in_front=in_front
        )

    def _running_app_with_pid(self, pid: int) -> Any | None:
        """The running app with ``pid``: AppKit's direct lookup, then the
        workspace list for a live app that lookup missed."""
        if pid is None:
            return None
        running = self._application_with_pid(pid)
        if running is not None:
            return running
        return next(
            (app for app in self._running_applications() if int(app.processIdentifier()) == pid),
            None,
        )

    def _refuse_secret_input(self, pid: int, operation: str) -> None:
        """Refuse text or keys for ``pid`` when it is an app in
        `_SECRET_KEEPERS`, or while any app, ``pid`` included, holds secure
        keyboard entry: a password field or prompt there has the person's
        keys, so text sent now could land in it, and no event tap could see
        what went where. Raises `unsupported_op` having sent nothing. While
        the owner's allowance holds (`secret_input_allowed`), the first two
        are not refused; text that would land in another app's password
        field still is."""
        running = self._running_app_with_pid(pid)
        bundle_id = running.bundleIdentifier() if running is not None else None
        allowed = secret_input_allowed()
        if not allowed and bundle_id is not None and str(bundle_id) in _SECRET_KEEPERS:
            raise MacOSError(
                f"{operation} refuses to send text to {bundle_id}, which holds passwords or "
                "asks for them; nothing was sent: ask the person at this Mac to do this step",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"reason": "secret_keeper_app", "operation": operation,
                         "pid": pid, "bundle_id": str(bundle_id)},
            )
        holder = _secure_input_holder()
        if holder is None:
            return
        if holder == pid and allowed:
            return
        if holder == pid:
            raise MacOSError(
                f"{operation} refuses to send text while the app it targets holds secure "
                "keyboard entry: a password field or prompt in it has focus. Nothing was "
                "sent: ask the person at this Mac to do this step",
                code=ErrorCode.UNSUPPORTED_OP,
                details={"reason": "secure_input_in_app", "operation": operation, "pid": pid,
                         "holder_pid": holder},
            )
        owner = self._running_app_with_pid(holder)
        name = owner.localizedName() if owner is not None else None
        raise MacOSError(
            f"{operation} refuses to send text while {name or f'process {holder}'} holds secure "
            "keyboard entry: a password field or prompt there has the person's keys. Nothing "
            "was sent: try again once it is done",
            code=ErrorCode.UNSUPPORTED_OP,
            details={"reason": "secure_input_elsewhere", "operation": operation, "pid": pid,
                     "holder_pid": holder, "holder": str(name) if name else None},
        )

    @staticmethod
    def _validate_key(key: str) -> None:
        _parse_key(key)

    def _shortcut_types(self, key: str) -> bool:
        """Whether `key` would press ``key`` as named: it parses, and a
        one-character key's keycode, a U.S. position, types that character
        on the keyboard layout in use. On a French layout the keycode of
        U.S. ``a`` types ``q``, so ``cmd+a`` would arrive as Quit."""
        try:
            keycode, _ = _parse_key(key)
        except MacOSError:
            return False
        base = _split_key(key)[1].casefold()
        if len(base) != 1:
            return True
        event = AS.CGEventCreateKeyboardEvent(self._event_source, keycode, True)
        _, typed = AS.CGEventKeyboardGetUnicodeString(event, 4, None, None)
        return typed.casefold() == _SHIFTED_CHARACTERS.get(base, base)

    def key(
        self,
        key: str,
        *,
        app: str | int | None = None,
        window_id: int | None = None,
        repeat: int = 1,
    ) -> dict[str, JSONValue]:
        """Press ``key``, with any modifiers it names, in ``app``,
        ``repeat`` times while the modifiers stay held.

        A key is a name from `_KEYCODES` (``return``, ``page-down``,
        ``f5``, ``slash``) or one character, after any of ``cmd``,
        ``shift``, ``alt``/``option`` and ``ctrl``/``control`` joined by
        ``+`` or ``-``: ``cmd+-``, ``cmd+shift+-`` and ``cmd+?`` (Shift
        added) all press, as every shortcut `menus` lists does.

        ``window_id`` names the window to press it in, as `type` takes it;
        the result, and the wait for the person while ``app`` is in front,
        are the same as `type`'s. In the background, presses stop with
        `FocusChangedError` once the app comes forward."""
        self._ensure_accessibility()
        self._ensure_post_events()
        keycode, parsed_modifiers = _parse_key(key)
        repeat = validate_repeat(repeat)
        pid = self._input_pid(app, window_id, "Keyboard input")
        with app_input(pid, _INPUT_WAIT):
            self._yield_to_person(pid, f"pressing {key} in the app in front")
            self._refuse_secret_input(pid, "key")
            self._hold_before_input(pid, window_id)
            focus_before = self._frontmost_app()
            in_front = focus_before is not None and int(focus_before["pid"]) == pid
            target = self._keyboard_window(pid, window_id, in_front)
            taker = self._keys_taken_by(pid)
            active_flags = 0
            pressed: list[tuple[int, int]] = []
            try:
                for modifier_keycode, modifier_flag in parsed_modifiers:
                    active_flags |= modifier_flag
                    event = AS.CGEventCreateKeyboardEvent(
                        self._event_source, modifier_keycode, True
                    )
                    AS.CGEventSetFlags(event, active_flags)
                    self._post(event, taker)
                    pressed.append((modifier_keycode, modifier_flag))
                    time.sleep(0.005)

                for pressing in range(repeat):
                    if pressing and not in_front:
                        self._guard_focus(focus_before, pid, f"key {key!r}")
                    down = AS.CGEventCreateKeyboardEvent(self._event_source, keycode, True)
                    up = AS.CGEventCreateKeyboardEvent(self._event_source, keycode, False)
                    AS.CGEventSetFlags(down, active_flags)
                    AS.CGEventSetFlags(up, active_flags)
                    self._post(down, taker)
                    self._post(up, taker)
            finally:
                for modifier_keycode, modifier_flag in reversed(pressed):
                    active_flags &= ~modifier_flag
                    event = AS.CGEventCreateKeyboardEvent(
                        self._event_source, modifier_keycode, False
                    )
                    AS.CGEventSetFlags(event, active_flags)
                    self._post(event, taker)
            time.sleep(0.01)
            self._guard_focus(focus_before, pid, f"key {key!r}")
            self._note_typed(pid, target, self._focused_control(pid))
        activity.action(self._overlay.agent_id, "key", app_pid=pid, window_id=target, key=key)
        return self._keyboard_result(
            app, pid, target, named_window=window_id is not None, in_front=in_front
        )

    # --- Apple Events escape hatch --------------------------------------

    def script(
        self, source: str, *, language: str = "AppleScript", timeout: float | None = None
    ) -> str:
        """Run ``source`` with osascript and return what it printed. It runs
        until it ends; pass ``timeout`` to stop one that may wait on an
        app's dialog or a permission prompt."""
        self._script_through_door(source, timeout=timeout)
        self._pictures_acted()
        target = _SCRIPT_APPS.search(source)
        app = (target[1] or target[2]) if target else None
        try:
            result = subprocess.run(
                ["/usr/bin/osascript", "-l", language, "-"],
                input=source,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            activity.script(self._overlay.agent_id, app, failed=True)
            addressed = f"{app} " if app else "the app it addresses "
            raise MacOSError(
                f"The script did not finish within {timeout:g}s and was stopped. "
                f"{addressed}may be showing a dialog, or macOS may be asking "
                "whether this terminal may control it: mac.windows(all_layers=True) "
                "lists both. Pass a longer timeout= for a script that runs long",
                code=ErrorCode.TIMEOUT,
                details={"timeout": timeout, "language": language},
            ) from None
        activity.script(self._overlay.agent_id, app, failed=result.returncode != 0)
        if result.returncode != 0:
            raise MacOSError(
                (result.stderr or result.stdout).strip(),
                code=ErrorCode.AX_ERROR,
                details={"returncode": result.returncode, "language": language},
            )
        return result.stdout.rstrip("\n")
