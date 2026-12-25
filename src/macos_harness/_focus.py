"""The person's window while the harness works in another app.

Input posted to an app's pid never activates it, but what it sets off can
still reach the person's window, and WindowServer has a private SkyLight
call to undo or avoid each:

- Keys go to an app's key window. `make_key` moves it inside the app with
  WindowServer's own focus records, sent to that app alone, so nothing is
  raised; a LibreOffice that was never active takes no keys until its
  window gets them.
- An app that is not active and opens a menu -- a pop-up button's, a web
  page's ``<select>`` -- or starts a drag session steals key focus for it
  (``SLPSStealKeyFocusReturningID``), and opening the menu lifts its window
  group over the person's window. After this process's press, click or
  drag, the theft is handed back by its id once the menu is on screen and
  their window put back on top; the menu stays open and its items take a
  press. With no window of the app under the pointer, where no click of
  theirs could have opened that menu, a tap on the person's app drops the
  notice that would make their window resign key.
- Some apps make themselves active on input: GnuCash on any click, Safari
  at times when a field of its page is set. `give_back` returns the front
  to the app that had it when the input began, if the watch saw no other
  app in front between and the person did nothing at all since it began.
- A menu any agent's input opened is noted for every harness process
  (`foreign_menu`); input to an app showing another menu waits for it.

The person at this Mac always wins: a switch, click, key, menu or typing of
theirs is never undone, dropped or redirected. So this module acts only on
what this process's own input to an app behind theirs set off, while it is
in flight or for `_CAUSE_SECONDS` after, and only when nothing says the
person acted since it began: a listen-only tap on the session's input notes
their events as they come (`_on_person_input`), and the HID system's idle
clocks are read again past their lag. The person is the app WindowServer
has in front as the input begins. Whatever is not certain is left alone,
and so is an app any harness process brings forward itself
(`allow_front`).

The ideas and the record layouts come from Cua Driver
(github.com/trycua/cua, libs/cua-driver, MIT; its focus records after
yabai), measured again on macOS 27.2 against BenchSentinel before they were
written here. Every call is resolved once; on a macOS without them
`available` is False, the guard does nothing and the callers keep their
old paths.
"""

from __future__ import annotations

import contextlib
import ctypes
import math
import os
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from ._paths import user_temp_dir

try:
    import ApplicationServices as AS
    from CoreFoundation import (
        CFMachPortCreateRunLoopSource,
        CFMachPortInvalidate,
        CFRunLoopAddSource,
        CFRunLoopGetCurrent,
        CFRunLoopRunInMode,
        kCFRunLoopCommonModes,
        kCFRunLoopDefaultMode,
    )
except ImportError:  # pragma: no cover - exercised on non-macOS hosts
    AS = None  # type: ignore[assignment]

_SKYLIGHT_PATH = "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight"
_SERVICES_PATH = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"

# A WindowServer event record: 0xF8 bytes, the window number at 0x3C.
_RECORD_SIZE = 0xF8
# Kind 0x0D moves focus inside the app it is posted to, by the byte at
# 0x8A: focus (1) or defocus (2). Kinds 0x01 and 0x02, marked by 0x3A and
# 0x20-0x2F, are the pair that makes a window AppKit's key window.
_FOCUS_KIND = 0x0D
_FOCUS, _DEFOCUS = 0x01, 0x02
_MAKE_KEY_KINDS = (0x01, 0x02)
# LibreOffice dropped about half the switches when the records came
# without a pause between them (Cua Driver, measured on LibreOffice 26.8).
_RECORD_SETTLE = 0.12
# The window layer of an open menu.
_MENU_LAYER = 101
# `SLPSSetFrontProcessWithOptions`: a front request the person made
# (kCPSUserGenerated), which lets AppKit make the named window key.
_USER_GENERATED = 0x200
# What AppKit passes `SLPSStealKeyFocusReturningID` to open a menu in an
# app that is not active.
_STEAL_OPTIONS = 0xC80

# The notice WindowServer sends the app that loses key focus: event type
# 21, subtype (field 64) 0x4000, with the thief's pid in field 73.
_NOTICE_TYPE = 21
_NOTICE_SUBTYPE_FIELD = 64
_NOTICE_THIEF_FIELD = 73
_LOST_KEY_FOCUS = 0x4000
# How long after this process's input ends a theft or a front change still
# counts as its doing: GnuCash came forward 34-362 ms after a click, and a
# pop-up's menu opens from a perform AppKit runs just after the press.
_CAUSE_SECONDS = 0.5
# The HID system's idle clocks noted a person's event 0.2-0.4 s after it
# came and dated it up to 0.3 s early (macOS 27.2, in a virtual Mac): they
# are read again this long after what they vouch for, and an event they
# date this long before an input began counts as during it.
_CLOCK_SLACK = 0.5
# The session tap heard a person's event 5-90 ms after it came: it has
# listened this long before `pressed_near` trusts it alone.
_HEARING_SECONDS = 0.1
# A press's menu showed 0.09-0.18 s after it (macOS 27.2): a click to an
# app under the pointer waits this long after the person's press, and then
# for the menu (`pressed_near`).
_PRESS_SETTLE_SECONDS = 0.3
_WATCH_SECONDS = 0.02
# A stopped tap's thread notices within one turn of its run loop.
_TAP_TURN_SECONDS = 0.25
# How long a release waits for the thief's menu window: released before it
# is on screen, AppKit orders the menu's window group to the front again.
_MENU_WAIT_SECONDS = 0.15
_MENU_POLL_SECONDS = 0.005
# The driver's own theft, taken only to learn the target's theft id, is
# hidden from the target this long, or AppKit closes the menu it opened.
_LOOKUP_SECONDS = 0.5
# Ids taken between the target's theft and this process's own, by others.
_ID_SLACK = 4
# How long `put_back` waits for WindowServer to show the person's app in front.
_FRONT_WAIT_SECONDS = 0.3
# A switch of the person's lands after their last input to it: Spotlight's
# 0.18 s after Return, and WindowServer showed the app they left in front
# again for a moment 0.38 s after it (macOS 27.2). The front goes back only
# when they did nothing for this long before the input began either.
_SWITCH_SECONDS = 1.0
# Where every harness process of this user notes an app it brings forward
# itself (`allow_front`), a file per pid, and a menu an agent's input opened
# (`foreign_menu`), a file per menu window.
_INTENTS_DIR = "macos-harness-front"
# A note written this long before a watched input began still counts.
_INTENT_SLACK = 0.1


def _function(library: ctypes.CDLL | None, name: str, restype: object, *argtypes: object) -> object | None:
    if library is None:
        return None
    try:
        function = getattr(library, name)
    except AttributeError:
        return None
    function.restype = restype
    function.argtypes = argtypes
    return function


def _library(path: str) -> ctypes.CDLL | None:
    try:
        return ctypes.CDLL(path)
    except OSError:
        return None


class _Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


@dataclass(frozen=True)
class _SkyLight:
    main_connection: object
    window_owner: object
    connection_psn: object
    post_record: object
    front_process: object
    process_pid: object
    set_front: object
    steal_key_focus: object
    release_key_focus: object
    window_at: object
    connection_pid: object


def _resolve() -> _SkyLight | None:
    if AS is None:
        return None
    sky, services = _library(_SKYLIGHT_PATH), _library(_SERVICES_PATH)
    u32, i32, ptr = ctypes.c_uint32, ctypes.c_int32, ctypes.c_void_p
    functions = (
        _function(sky, "CGSMainConnectionID", u32),
        _function(sky, "SLSGetWindowOwner", i32, u32, u32, ctypes.POINTER(u32)),
        _function(sky, "SLSGetConnectionPSN", i32, u32, ptr),
        _function(sky, "SLPSPostEventRecordTo", i32, ptr, ptr),
        _function(sky, "_SLPSGetFrontProcess", i32, ptr),
        _function(services, "GetProcessPID", i32, ptr, ctypes.POINTER(i32)),
        _function(sky, "SLPSSetFrontProcessWithOptions", i32, ptr, u32, u32),
        _function(sky, "SLPSStealKeyFocusReturningID", i32, u32, u32, ctypes.POINTER(i32)),
        _function(sky, "SLPSReleaseKeyFocusWithID", i32, i32),
        _function(
            sky, "SLSFindWindowAndOwner", i32, u32, i32, i32, i32, ctypes.POINTER(_Point), ctypes.POINTER(_Point),
            ctypes.POINTER(u32), ctypes.POINTER(u32),
        ),
        _function(sky, "SLSConnectionGetPID", i32, u32, ctypes.POINTER(i32)),
    )
    return None if any(function is None for function in functions) else _SkyLight(*functions)


_SKY = _resolve()

# PyObjC loads a framework's names on first use, and two threads loading
# the same one at once fail (KeyError in objc._lazyimport): the names the
# tap and watch threads use are loaded here, on the importing thread.
if AS is not None:
    for _name in (
        "AXUIElementCopyAttributeValue", "AXUIElementCreateApplication", "AXUIElementCreateSystemWide",
        "AXUIElementGetPid", "AXUIElementPerformAction",
        "AXUIElementSetMessagingTimeout", "CGEventGetIntegerValueField", "CGEventSourceSecondsSinceLastEventType",
        "CGEventCreate", "CGEventGetLocation", "CGEventSourceButtonState", "CGEventTapCreate",
        "CGEventTapCreateForPid", "CGEventTapEnable", "CGWindowListCopyWindowInfo",
        "kCGEventSourceStateHIDSystemState", "kCGEventTapDisabledByTimeout", "kCGEventTapDisabledByUserInput",
        "kCGEventTapOptionDefault", "kCGEventTapOptionListenOnly", "kCGHeadInsertEventTap", "kCGSessionEventTap",
        "kCGWindowListExcludeDesktopElements", "kCGWindowListOptionOnScreenAboveWindow",
        "kCGWindowListOptionOnScreenOnly",
    ):
        getattr(AS, _name)
    _PERSON_EVENTS = tuple(getattr(AS, name) for name in (
        "kCGEventKeyDown", "kCGEventKeyUp", "kCGEventFlagsChanged", "kCGEventMouseMoved", "kCGEventScrollWheel",
        "kCGEventLeftMouseDown", "kCGEventLeftMouseUp", "kCGEventLeftMouseDragged",
        "kCGEventRightMouseDown", "kCGEventRightMouseUp", "kCGEventRightMouseDragged",
        "kCGEventOtherMouseDown", "kCGEventOtherMouseUp", "kCGEventOtherMouseDragged",
        "kCGEventTabletPointer", "kCGEventTabletProximity",
    ))
    _PRESSES = (AS.kCGEventLeftMouseDown, AS.kCGEventRightMouseDown, AS.kCGEventOtherMouseDown)


def available() -> bool:
    """Whether this macOS has every SkyLight call this module uses."""
    return _SKY is not None


def _psn(window_id: int) -> ctypes.Array | None:
    """The process serial number of the app that owns ``window_id``."""
    assert _SKY is not None
    owner = ctypes.c_uint32()
    psn = (ctypes.c_uint32 * 2)()
    if _SKY.window_owner(_SKY.main_connection(), window_id, ctypes.byref(owner)) or not owner.value:
        return None
    return None if _SKY.connection_psn(owner.value, psn) else psn


def _record(window_id: int, kind: int, direction: int | None = None) -> ctypes.Array:
    record = (ctypes.c_uint8 * _RECORD_SIZE)()
    record[0x04] = _RECORD_SIZE
    record[0x08] = kind
    record[0x3C:0x40] = list(window_id.to_bytes(4, "little"))
    if direction is not None:
        record[0x8A] = direction
    else:
        record[0x3A] = 0x10
        record[0x20:0x30] = [0xFF] * 16
    return record


def _post(psn: ctypes.Array, record: ctypes.Array) -> bool:
    assert _SKY is not None
    return _SKY.post_record(psn, record) == 0


def make_key(window_id: int, current: int | None) -> bool:
    """Ask the app that owns ``window_id`` to make it its key window, as a
    click on it would, without activating the app or raising a window:
    a defocus record for its key window ``current``, a focus record for
    ``window_id``, then the make-key pair, all posted to that app alone.
    False when a record could not be posted; whether the app took them is
    the caller's to read back."""
    if _SKY is None:
        return False
    psn = _psn(window_id)
    if psn is None:
        return False
    posted = True
    if current is not None:
        posted &= _post(psn, _record(current, _FOCUS_KIND, _DEFOCUS))
        time.sleep(_RECORD_SETTLE)
    posted &= _post(psn, _record(window_id, _FOCUS_KIND, _FOCUS))
    time.sleep(_RECORD_SETTLE)
    for kind in _MAKE_KEY_KINDS:
        posted &= _post(psn, _record(window_id, kind))
    return posted


def _on_screen() -> list[dict]:
    return list(AS.CGWindowListCopyWindowInfo(
        AS.kCGWindowListOptionOnScreenOnly | AS.kCGWindowListExcludeDesktopElements, 0,
    ) or ())


def menus(pid: int) -> set[int]:
    """The numbers of ``pid``'s menu windows on screen; a tooltip or a
    drag's window, higher up, is none."""
    return {
        int(row["kCGWindowNumber"]) for row in _on_screen()
        if row.get("kCGWindowOwnerPID") == pid and row.get("kCGWindowLayer", 0) == _MENU_LAYER
    }


def front_pid() -> int | None:
    """The pid WindowServer has in front now, from any thread. `NSWorkspace`
    learns of an app that made itself active only once the main run loop
    turns, which took about a second in a background service and never
    came on another thread."""
    if _SKY is None:
        return None
    psn = (ctypes.c_uint32 * 2)()
    pid = ctypes.c_int32()
    if _SKY.front_process(psn) or _SKY.process_pid(psn, ctypes.byref(pid)) or pid.value <= 0:
        return None
    return pid.value


def _raise_window(pid: int) -> bool:
    """Raise ``pid``'s focused window among the windows on screen: the
    person's own app ordering its own window, which moves neither its
    activation nor key focus."""
    app = AS.AXUIElementCreateApplication(pid)
    AS.AXUIElementSetMessagingTimeout(app, 0.5)
    error, window = AS.AXUIElementCopyAttributeValue(app, "AXFocusedWindow", None)
    return error == 0 and window is not None and AS.AXUIElementPerformAction(window, "AXRaise") == 0


def _top(windows: list[dict], pid: int) -> int | None:
    """Where ``pid``'s frontmost ordinary window stands in ``windows``,
    front to back, as WindowServer lists them."""
    return next(
        (
            place for place, window in enumerate(windows)
            if window.get("kCGWindowOwnerPID") == pid and window.get("kCGWindowLayer", 0) == 0
            and float((window.get("kCGWindowBounds") or {}).get("Width", 0)) > 1
            and float((window.get("kCGWindowBounds") or {}).get("Height", 0)) > 1
        ),
        None,
    )


def _front_window(pid: int) -> int | None:
    """The number of ``pid``'s frontmost ordinary window on screen."""
    windows = _on_screen()
    place = _top(windows, pid)
    return None if place is None else int(windows[place]["kCGWindowNumber"])


def _above(window: int | None) -> list[dict]:
    """The windows over ``window``, front to back, menus included: a
    handful, where the whole screen's list taken every few milliseconds
    slowed the caller's own reads. Every window when ``window`` is None."""
    if window is None:
        return _on_screen()
    return list(AS.CGWindowListCopyWindowInfo(
        AS.kCGWindowListOptionOnScreenAboveWindow | AS.kCGWindowListExcludeDesktopElements, window,
    ) or ())


def _over(target: int, window: int | None) -> bool:
    """Whether an ordinary window of ``target`` is over ``window``."""
    return window is not None and _top(_above(window), target) is not None


def under_pointer() -> int | None:
    """The pid owning the window a click at the pointer would reach, as
    WindowServer routes it: the topmost one there that takes clicks, never
    one hidden behind it, nor the Dock's screen-wide window that only shows
    its icons. None where WindowServer cannot say."""
    if _SKY is None:
        return None
    point = AS.CGEventGetLocation(AS.CGEventCreate(None))
    at, inside = _Point(point.x, point.y), _Point()
    window, connection, pid = ctypes.c_uint32(), ctypes.c_uint32(), ctypes.c_int32()
    if _SKY.window_at(
        _SKY.main_connection(), 0, 1, 0, ctypes.byref(at), ctypes.byref(inside),
        ctypes.byref(window), ctypes.byref(connection),
    ) or not window.value or _SKY.connection_pid(connection.value, ctypes.byref(pid)) or pid.value <= 0:
        return None
    return pid.value




def seconds_since_person() -> float:
    """Seconds since the person at this Mac last pressed a key or used a
    mouse, trackpad, or tablet. macOS counts an event posted to one process,
    the only way any harness run sends input, under `kCGAnyInputEventType`
    but never under its own type (measured on macOS 27), so these clocks of
    each type leave every harness run's input out."""
    return _since(_PERSON_EVENTS)


def _since(kinds: tuple[int, ...]) -> float:
    return min(AS.CGEventSourceSecondsSinceLastEventType(AS.kCGEventSourceStateHIDSystemState, kind) for kind in kinds)


def _person_acted(since: float, *, presses: bool = False) -> bool:
    """Whether the person may have done anything since monotonic time
    ``since`` (with ``presses``, pressed a mouse button): the session tap
    heard them, or was not there to hear, or the HID clocks date an event
    of theirs at most `_CLOCK_SLACK` before it."""
    if _state.hearing is None or _state.deaf_since >= since - _CLOCK_SLACK:
        return True
    if (_state.heard_press if presses else _state.heard) >= since:
        return True
    return time.monotonic() - _since(_PRESSES if presses else _PERSON_EVENTS) >= since - _CLOCK_SLACK


def person_pressing() -> bool:
    """Whether the person holds a mouse button down now: the HID system
    knows at once, where its clocks and the session tap lag, and input
    posted to a pid never holds one."""
    return any(
        AS.CGEventSourceButtonState(AS.kCGEventSourceStateHIDSystemState, button) for button in (0, 1, 2)
    )


def _on_person_input(proxy, event_type, event, refcon):
    """The session tap: notes when the person's input last came. Input this
    or any harness process posts to a pid never passes it."""
    now = time.monotonic()
    if event_type in (AS.kCGEventTapDisabledByTimeout, AS.kCGEventTapDisabledByUserInput):
        _state.deaf_since = now
        tap = _state.hearing
        if tap is not None:
            AS.CGEventTapEnable(tap.port, True)
        return event
    _state.heard = now
    if event_type in _PRESSES:
        _state.heard_press = now
    return event


def _intents() -> str:
    return os.path.join(user_temp_dir(), _INTENTS_DIR)


def allow_front(pid: int) -> None:
    """This process is about to bring ``pid`` forward itself: the guards
    every harness process of this user has running leave what that app does
    alone. Where SkyLight is missing no guard runs to read it."""
    if _SKY is None:
        return
    os.makedirs(_intents(), exist_ok=True)
    path = os.path.join(_intents(), str(pid))
    with open(path, "a"):
        pass
    os.utime(path)


def _wanted_elsewhere(target: int, since: float) -> bool:
    """Whether a harness process noted ``target`` as one it brings forward
    since wall-clock time ``since`` (`allow_front`)."""
    try:
        return os.stat(os.path.join(_intents(), str(target))).st_mtime >= since - _INTENT_SLACK
    except OSError:
        return False


def put_back(target: int, person: int, window: int | None) -> bool:
    """Give ``person``'s app the front back from ``target``, which made
    itself active: ``window``, its frontmost window as the input began, is
    made frontmost and key again, as by a front request the person made,
    and raised over ``target``'s windows. That window, not the one in front
    now: a full-screen window's Space was left when ``target`` came
    forward. True once WindowServer shows ``person`` in front; False
    without touching anything when ``target`` is no longer there."""
    if _SKY is None or front_pid() != target:
        return front_pid() == person
    number = window
    psn = None if number is None else _psn(number)
    if psn is None:
        return False
    _SKY.set_front(psn, number, _USER_GENERATED)
    for kind in _MAKE_KEY_KINDS:
        _post(psn, _record(number, kind))
    _raise_window(person)
    end = time.monotonic() + _FRONT_WAIT_SECONDS
    while (front := front_pid()) != person and time.monotonic() < end:
        time.sleep(0.005)
    return front == person


def give_back(target: int) -> bool:
    """Give the front back from ``target``, which came forward during or
    just after this process's input to it, to the app that had the front
    when that input began; True once it has it. Decided once a watched
    period, after the HID clocks' lag, and only when the watch saw no other
    app in front between, no harness process noted the target as one it
    brings forward (`allow_front`), and the person did nothing at all since
    `_SWITCH_SECONDS` before the input began, where a switch of theirs may
    still be landing: any of those leaves the front where it is."""
    with _state.lock:
        held = _state.guarded.get(target)
        if held is None:
            return False
        deciding = held.decided is None
        if deciding:
            held.decided = threading.Event()
        decided = held.decided
    if not deciding:
        decided.wait()
        return held.given
    try:
        time.sleep(_CLOCK_SLACK)
        held.given = (
            front_pid() == target
            and held.last_front == held.person
            and not person_pressing()
            and not _person_acted(held.since - _SWITCH_SECONDS)
            and not _wanted_elsewhere(target, held.since_wall)
            and put_back(target, held.person, held.window)
        )
    finally:
        decided.set()
    return held.given


def _release_theft() -> bool:
    """Release the key-focus theft a guarded target just made. Theft ids
    come from one counter for the whole session, and only the thief learns
    its own, so this process steals key focus itself, which takes the next
    id, lets it go, and releases the newest live theft below it."""
    assert _SKY is not None
    with _state.lock:
        _state.lookup_until = time.monotonic() + _LOOKUP_SECONDS
    own = ctypes.c_int32()
    if _SKY.steal_key_focus(_SKY.main_connection(), _STEAL_OPTIONS, ctypes.byref(own)) or not own.value:
        return False
    _SKY.release_key_focus(own.value)
    return _newest_below(own.value, _SKY.release_key_focus) is not None


def _newest_below(own: int, release) -> int | None:
    """The newest theft id below ``own`` that ``release`` let go (0 for a
    live one), trying `_ID_SLACK` ids back for thefts others took between."""
    return next(
        (theft for back in range(1, _ID_SLACK + 1) if (theft := own - back) and release(theft) == 0),
        None,
    )


def _notice(event_type: int, event: object) -> tuple[bool, int]:
    """Whether a tapped event tells its app it lost key focus, and the thief."""
    if event_type != _NOTICE_TYPE or event is None:
        return False, 0
    lost = AS.CGEventGetIntegerValueField(event, _NOTICE_SUBTYPE_FIELD) == _LOST_KEY_FOCUS
    return lost, int(AS.CGEventGetIntegerValueField(event, _NOTICE_THIEF_FIELD))


def _note_menus(pid: int, numbers: set[int]) -> None:
    """Note the menu windows ``numbers`` of ``pid`` as ones an agent's input
    opened, for every harness process of this user (`foreign_menu`)."""
    os.makedirs(_intents(), exist_ok=True)
    for menu in numbers:
        with open(os.path.join(_intents(), f"menu-{pid}-{menu}"), "a"):
            pass


def foreign_menu(pid: int) -> bool:
    """Whether ``pid`` shows a menu no agent's input opened, the person's or
    the app's own: input to it would close that menu or act in it. Notes of
    menus no longer on screen go. Never where SkyLight is missing, as
    nothing notes the agents' menus there."""
    if _SKY is None:
        return False
    shown = menus(pid)
    prefix = f"menu-{pid}-"
    try:
        names = [name for name in os.listdir(_intents()) if name.startswith(prefix)]
    except OSError:
        names = []
    noted = set()
    for name in names:
        menu = int(name.removeprefix(prefix))
        if menu in shown:
            noted.add(menu)
        else:
            with contextlib.suppress(OSError):
                os.remove(os.path.join(_intents(), name))
    return bool(shown - noted)


def pressed_near(pid: int) -> bool:
    """Whether the person may have just pressed a mouse button on a window
    of ``pid``, whose menu may be about to show: a click at the pointer
    reaches one and a press came within `_PRESS_SETTLE_SECONDS`, by the
    session tap once it has listened `_HEARING_SECONDS`, else by the HID
    clock. The tap stays on from this first look. Never where SkyLight is
    missing."""
    if _SKY is None or under_pointer() != pid:
        return False
    with _state.arming:
        _start_hearing()
    now = time.monotonic()
    if _state.hearing is not None and now - max(_state.hearing_since, _state.deaf_since) >= _HEARING_SECONDS:
        return now - _state.heard_press < _PRESS_SETTLE_SECONDS
    return _since(_PRESSES) < _PRESS_SETTLE_SECONDS


def keyboard_elsewhere(pid: int) -> int | None:
    """The app holding the keyboard when it is neither the one in front nor
    ``pid``, as Spotlight's panel or a menu open in a third app does: a
    mouse press posted to ``pid`` closed either, as a click elsewhere would
    (macOS 27.2). None otherwise, and where SkyLight is missing."""
    front = front_pid()
    if front is None:
        return None
    error, app = AS.AXUIElementCopyAttributeValue(AS.AXUIElementCreateSystemWide(), "AXFocusedApplication", None)
    if error or app is None:
        return None
    error, focused = AS.AXUIElementGetPid(app, None)
    return None if error or focused in (front, pid) else focused


@dataclass
class _Tap:
    """An event tap served by its own run-loop thread until stopped."""

    pid: int
    port: object
    stopped: threading.Event = field(default_factory=threading.Event)

    def stop(self) -> None:
        AS.CGEventTapEnable(self.port, False)
        CFMachPortInvalidate(self.port)
        self.stopped.set()


@dataclass
class _Guarded:
    """One guarded target: inputs to it in flight, when the first began
    (monotonic and wall clock), when the period ends, the app in front then
    and its front window, the app a click at the pointer reached then
    (`under_pointer`), whether a press, click or drag that may open a menu
    was among them, the last app the watch saw in front that was not the
    target, and `give_back`'s decision."""

    leases: int
    since: float
    since_wall: float
    until: float
    person: int
    window: int | None
    pointed: int | None
    menus: bool
    last_front: int
    decided: threading.Event | None = None
    given: bool = False


@dataclass
class _State:
    lock: threading.Lock = field(default_factory=threading.Lock)
    # Held while taps start, so two inputs never start two for one app.
    arming: threading.Lock = field(default_factory=threading.Lock)
    person_tap: _Tap | None = None
    target_taps: dict[int, _Tap] = field(default_factory=dict)
    guarded: dict[int, _Guarded] = field(default_factory=dict)
    lookup_until: float = 0.0
    # The session tap and when it started, when the person's input last
    # came, a mouse button last went down, and when the tap last went deaf
    # (`_person_acted`, `pressed_near`).
    hearing: _Tap | None = None
    hearing_since: float = math.inf
    heard: float = -math.inf
    heard_press: float = -math.inf
    deaf_since: float = -math.inf


_state = _State()


def _reset_after_fork() -> None:
    """A forked child has none of the tap threads: it starts unguarded."""
    global _state
    _state = _State()


os.register_at_fork(after_in_child=_reset_after_fork)


def _live(pid: int) -> _Guarded | None:
    """``pid``'s guarded period while an input to it is in flight or just ended."""
    with _state.lock:
        held = _state.guarded.get(pid)
        return held if held is not None and (held.leases > 0 or time.monotonic() < held.until) else None


def _on_person_notice(proxy, event_type, event, refcon):
    """The person's app is told it lost key focus to a guarded target while
    this process's press, click or drag to it is in flight or just ended,
    the person pressed no mouse button since, and no harness process brings
    the target forward (`allow_front`): hand the theft back once the menu
    is up (`_hand_back`). With no window of the target under the pointer,
    where no click of theirs could have opened the menu, the notice is
    dropped too, so their window never resigns key."""
    if event_type in (AS.kCGEventTapDisabledByTimeout, AS.kCGEventTapDisabledByUserInput):
        tap = _state.person_tap
        if tap is not None:
            AS.CGEventTapEnable(tap.port, True)
        return event
    lost, thief = _notice(event_type, event)
    held = _live(thief) if lost else None
    if (
        held is None or not held.menus or person_pressing() or _person_acted(held.since, presses=True)
        or _wanted_elsewhere(thief, held.since_wall)
    ):
        return event
    threading.Thread(target=_hand_back, args=(thief, held, time.monotonic()), daemon=True).start()
    return None if _out_of_reach(thief, held) else event


def _on_target_notice(proxy, event_type, event, refcon):
    """A guarded target is told it lost key focus to this process, which
    took it only to learn the target's theft id: AppKit would close the
    menu on that notice."""
    if event_type in (AS.kCGEventTapDisabledByTimeout, AS.kCGEventTapDisabledByUserInput):
        for tap in list(_state.target_taps.values()):
            AS.CGEventTapEnable(tap.port, True)
        return event
    lost, thief = _notice(event_type, event)
    if lost and thief == os.getpid() and time.monotonic() < _state.lookup_until:
        return None
    return event


def _out_of_reach(thief: int, held: _Guarded) -> bool:
    """Whether a click of the person's at the pointer would reach a window
    of another app than ``thief``, so none of theirs opened its menu just
    now. As the pointer stood when the input began, unless they did
    anything since: a menu lifts its app's windows over theirs as it opens,
    and read then, the target's window lay under a pointer resting on the
    person's (2 of 2 tries)."""
    found = under_pointer() if _person_acted(held.since) else held.pointed
    return found is not None and found != thief


def _hand_back(thief: int, held: _Guarded, noticed: float) -> None:
    """Once the thief's menu is on screen, note it as an agent's
    (`foreign_menu`), hand the theft back and put the person's window back
    over the thief's, which opening a menu lifts. A press of theirs since
    the input began or a button they hold leaves all of it alone: the menu
    may be theirs. Unless a click at the pointer would reach none of the
    thief's windows, where no click of theirs could open it, the session
    tap and the HID clocks are first given their lag, `_CLOCK_SLACK`, to
    show a press that came just before, as a menu of the person's wins over
    the agent's: the tap heard presses up to 90 ms late, a loaded Mac later
    still. Their keys meanwhile go to the menu, as they would to one of
    theirs."""
    end = noticed + _MENU_WAIT_SECONDS
    while time.monotonic() < end and not any(
        row.get("kCGWindowOwnerPID") == thief and row.get("kCGWindowLayer", 0) >= _MENU_LAYER
        for row in _above(held.window)
    ):
        time.sleep(_MENU_POLL_SECONDS)
    if not _out_of_reach(thief, held):
        time.sleep(max(0.0, noticed + _CLOCK_SLACK - time.monotonic()))
    if _person_acted(held.since, presses=True) or person_pressing():
        return
    opened = menus(thief)
    _release_theft()
    if _over(thief, held.window):
        _raise_window(held.person)
    _note_menus(thief, opened)


def _start_tap(pid: int, create: Callable[[], object]) -> _Tap | None:
    """Start the tap ``create`` makes. It is made here, so it is in place
    when this returns: an event that comes before its thread runs waits for
    it, where waiting for the thread held up each first input."""
    port = create()
    source = None if port is None else CFMachPortCreateRunLoopSource(None, port, 0)
    if source is None:
        return None
    AS.CGEventTapEnable(port, True)
    tap = _Tap(pid, port)

    def run() -> None:
        CFRunLoopAddSource(CFRunLoopGetCurrent(), source, kCFRunLoopCommonModes)
        while not tap.stopped.is_set():
            CFRunLoopRunInMode(kCFRunLoopDefaultMode, _TAP_TURN_SECONDS, False)

    threading.Thread(target=run, name=f"macos-harness-focus-{pid}", daemon=True).start()
    return tap


def _notice_tap(pid: int, callback) -> Callable[[], object]:
    return lambda: AS.CGEventTapCreateForPid(
        pid, AS.kCGHeadInsertEventTap, AS.kCGEventTapOptionDefault, 1 << _NOTICE_TYPE, callback, None,
    )


def _hearing_tap() -> object:
    mask = 0
    for kind in _PERSON_EVENTS:
        mask |= 1 << kind
    return AS.CGEventTapCreate(
        AS.kCGSessionEventTap, AS.kCGHeadInsertEventTap, AS.kCGEventTapOptionListenOnly, mask, _on_person_input, None,
    )


def _start_hearing() -> None:
    """Start the session tap unless it runs; the caller holds ``arming``.
    Once started it runs for the life of the process (`pressed_near`)."""
    if _state.hearing is not None:
        return
    _state.deaf_since = -math.inf
    hearing = _start_tap(0, _hearing_tap)
    with _state.lock:
        _state.hearing = hearing
        _state.hearing_since = time.monotonic()


def _arm(target: int, menus: bool) -> tuple[int | None, bool]:
    """The app WindowServer has in front, read now, and whether a lease on
    ``target`` was taken: unless that app is the target, this process or
    unknown, take one, start the session tap and the taps on that app and
    ``target``, and start the target's watch when none runs. An input that
    begins once every earlier one ended starts a period of its own, judged
    from its own start."""
    with _state.arming:
        person = front_pid()
        if person is None or person in (target, os.getpid()):
            return person, False
        held = _state.guarded.get(target)
        joins = held is not None and held.person == person and held.leases > 0
        window, pointed = (held.window, held.pointed) if joins else (_front_window(person), under_pointer())
        with _state.lock:
            held = _state.guarded.get(target)
            watching = held is not None
            if held is None or held.person != person or held.leases <= 0:
                now = time.monotonic()
                held = _state.guarded[target] = _Guarded(
                    held.leases if held is not None else 0, now, time.time(), now, person, window, pointed, menus,
                    person,
                )
            held.leases += 1
            held.menus |= menus
            old = _state.person_tap
            replace = old is None or old.pid != person
            need_target = target not in _state.target_taps
        _start_hearing()
        if replace:
            if old is not None:
                old.stop()
            tap = _start_tap(person, _notice_tap(person, _on_person_notice))
            with _state.lock:
                _state.person_tap = tap
        if need_target and (tap := _start_tap(target, _notice_tap(target, _on_target_notice))) is not None:
            with _state.lock:
                _state.target_taps[target] = tap
    if not watching:
        threading.Thread(target=_watch, args=(target,), name="macos-harness-focus-watch", daemon=True).start()
    return person, True


def _disarm(target: int) -> None:
    with _state.lock:
        held = _state.guarded[target]
        held.leases -= 1
        held.until = time.monotonic() + _CAUSE_SECONDS


def _watch(target: int) -> None:
    """While input of this process goes to ``target`` and for
    `_CAUSE_SECONDS` after, note the app in front whenever it is not the
    target, and hand the target's coming forward to `give_back`. Then stop
    the notice taps nothing needs any more; the session tap stays."""
    while True:
        with _state.lock:
            held = _state.guarded.get(target)
            if held is None or (held.leases <= 0 and time.monotonic() >= held.until):
                if _state.guarded.get(target) is held:
                    _state.guarded.pop(target, None)
                stale = [_state.target_taps.pop(target)] if target in _state.target_taps else []
                if not _state.guarded and _state.person_tap is not None:
                    stale.append(_state.person_tap)
                    _state.person_tap = None
                break
        front = front_pid()
        if front == target:
            if held.decided is None:
                give_back(target)
        elif front is not None and held.decided is None:
            with _state.lock:
                held.last_front = front
        time.sleep(_WATCH_SECONDS)
    for tap in stale:
        tap.stop()


@contextlib.contextmanager
def guarding(target: int, *, menus: bool) -> Iterator[int | None]:
    """Watch over the app WindowServer has in front as this begins, the
    person's, while input goes to ``target`` behind it and for
    `_CAUSE_SECONDS` after: the front given back if the target makes itself
    active (`give_back`), and with ``menus``, for a press, click or drag,
    their key focus kept through a menu or drag the target opens. Yields
    that app's pid, None where WindowServer cannot say. Nothing is armed
    for a target already in front, where the person's input goes to it
    anyway, or where SkyLight is not there; the input then goes exactly as
    before."""
    if _SKY is None:
        yield None
        return
    person, armed = _arm(target, menus)
    try:
        yield person
    finally:
        if armed:
            _disarm(target)
