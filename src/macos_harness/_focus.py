"""The person's window while the harness works in another app.

Keys posted to an app's pid go to its key window. `make_key` moves it
inside the app with WindowServer's own focus records, sent to that app
alone, so no window is raised over the person's; a LibreOffice that was
never active takes no keys until its window gets them.

The record layouts come from Cua Driver (github.com/trycua/cua,
libs/cua-driver, MIT; its focus records after yabai), measured again on
macOS 27.2 against BenchSentinel before they were written here. Every call
is resolved once; on a macOS without them `available` is False and the
callers keep their old paths.
"""

from __future__ import annotations

import ctypes
import time
from dataclasses import dataclass

try:
    import ApplicationServices as AS
except ImportError:  # pragma: no cover - exercised on non-macOS hosts
    AS = None  # type: ignore[assignment]

_SKYLIGHT_PATH = "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight"

# A WindowServer event record: 0xF8 bytes, the window number at 0x3C.
_RECORD_SIZE = 0xF8
# Kind 0x0D moves focus inside the app it is posted to, by the byte at
# 0x8A: focus (1) or defocus (2). Kinds 0x01 and 0x02, marked by 0x3A and
# 0x20-0x2F, are the pair that makes a window AppKit's key window.
_FOCUS_KIND = 0x0D
_FOCUS, _DEFOCUS = 0x01, 0x02
_MAKE_KEY_KINDS = (0x01, 0x02)
# LibreOffice dropped about half the switches when the records came
# without a pause between them (Cua Driver, measured on LibreOffice 26.8);
# native AppKit/Electron apps accept WindowServer focus records in ~15 ms.
_LIBREOFFICE_SETTLE = 0.12
_RECORD_SETTLE = 0.015
# The window layer of an open menu.
_MENU_LAYER = 101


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


@dataclass(frozen=True)
class _SkyLight:
    main_connection: object
    window_owner: object
    connection_psn: object
    post_record: object


def _resolve() -> _SkyLight | None:
    if AS is None:
        return None
    sky = _library(_SKYLIGHT_PATH)
    u32, i32, ptr = ctypes.c_uint32, ctypes.c_int32, ctypes.c_void_p
    functions = (
        _function(sky, "CGSMainConnectionID", u32),
        _function(sky, "SLSGetWindowOwner", i32, u32, u32, ctypes.POINTER(u32)),
        _function(sky, "SLSGetConnectionPSN", i32, u32, ptr),
        _function(sky, "SLPSPostEventRecordTo", i32, ptr, ptr),
    )
    return None if any(function is None for function in functions) else _SkyLight(*functions)


_SKY = _resolve()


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


def _settle_for(window_id: int) -> float:
    """Return 120 ms for LibreOffice windows (which drop fast focus records)
    and 15 ms for standard AppKit/Electron windows."""
    if _SKY is None:
        return _RECORD_SETTLE
    try:
        rows = AS.CGWindowListCopyWindowInfo(AS.kCGWindowListOptionIncludingWindow, window_id) or ()
        if rows:
            owner = str(rows[0].get("kCGWindowOwnerName") or "").casefold()
            if "libreoffice" in owner or "soffice" in owner:
                return _LIBREOFFICE_SETTLE
    except (AttributeError, KeyError, TypeError, ValueError):
        return _RECORD_SETTLE
    return _RECORD_SETTLE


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
    settle = _settle_for(window_id)
    posted = True
    if current is not None:
        posted &= _post(psn, _record(current, _FOCUS_KIND, _DEFOCUS))
        time.sleep(settle)
    posted &= _post(psn, _record(window_id, _FOCUS_KIND, _FOCUS))
    time.sleep(settle)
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
