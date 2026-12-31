"""Files chosen in an app's open panel, with the app left behind the person's.

macOS draws every open and save panel in a helper process of the app that shows
it. Accessibility reads the panel as the app's own, but the panel never sees a
key posted to the app: ``cmd+shift+g`` sent to Signal did nothing, and sent to
its helper opened Go to Folder at once (macOS 27.0). `helper` finds that
process, and `choose` drives the panel a person would: Go to Folder, the rows
of the files, Open.

It selects in list view, switching there and back with the panel's own cmd+1,
cmd+2 and cmd+3: icon view lists only the files on screen, and one selection
set there or in column view did not always take. Links gathered from several
folders into one do not help: the panel selects one link at a time.
"""

from __future__ import annotations

import os
import re
import subprocess
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

try:
    from Foundation import NSString
except ImportError:  # pragma: no cover - exercised on non-macOS hosts
    NSString = None  # type: ignore[assignment]

from .errors import ErrorCode, MacOSError

OPEN, SAVE = "open-panel", "save-panel"
_SERVICE = "com.apple.appkit.xpc.openAndSavePanelService"
_RUNNING = re.compile(rf"^\s*([1-9]\d*)\s+\S+\s+{re.escape(_SERVICE)}\s*$", re.MULTILINE)
_LIST = "ListView"
# Each view's identifier, and the panel's key that shows it.
_VIEWS = {"IconView": "cmd+1", _LIST: "cmd+2", "ColumnView": "cmd+3"}
_GO_TO, _PATH = "GoToWindow", "PathTextField"
# What lists files or places: no control of the panel's own lies inside one.
_LISTS = frozenset({"AXOutline", "AXTable", "AXList", "AXBrowser"})
_POLL_SECONDS = 0.02
# A selection showed in the panel within 5 ms of being set, and Open turned
# on with it; one that has not by now was refused.
_TAKES_SECONDS = 1.0
_Found = TypeVar("_Found")


def helper(pid: int) -> int | None:
    """The process that draws ``pid``'s open and save panels, from launchd's
    list of the services it started for that app; None when it runs none."""
    listed = subprocess.run(
        ["/bin/launchctl", "print", f"pid/{pid}"], capture_output=True, text=True, check=False,
    )
    found = _RUNNING.search(listed.stdout)
    return None if found is None else int(found[1])


@dataclass(frozen=True)
class Hands:
    """How `choose` reads and works the panel: ``read`` an attribute of an
    element (None for none), ``write`` one, ``press`` a button, send a ``key``
    to the panel, and the time left."""

    read: Callable[[object, str], object | None]
    write: Callable[[object, str, object], None]
    press: Callable[[object], None]
    key: Callable[[str], None]
    remaining: Callable[[], float]
    pause: Callable[[float], None]

    def children(self, element: object) -> Sequence[object]:
        return self.read(element, "AXChildren") or ()

    def child(self, element: object, identifier: str) -> object | None:
        return next((each for each in self.children(element) if self.read(each, "AXIdentifier") == identifier), None)

    def part(self, element: object, identifier: str) -> object | None:
        """The part of the panel under ``element`` that bears ``identifier``."""
        for each in self.children(element):
            if self.read(each, "AXIdentifier") == identifier:
                return each
            if self.read(each, "AXRole") not in _LISTS and (found := self.part(each, identifier)) is not None:
                return found
        return None

    def until(self, look: Callable[[], _Found | None], seconds: float | None = None) -> _Found | None:
        """What ``look`` finds, looked for until it does, or None once the
        time left, or ``seconds`` of it, has passed."""
        end = self.remaining() - seconds if seconds is not None else 0.0
        while True:
            if found := look():
                return found
            if self.remaining() <= max(0.0, end):
                return None
            self.pause(_POLL_SECONDS)


def choose(panel: object, files: Sequence[Path], hands: Hands) -> None:
    """Select ``files``, absolute and in one folder, in the open ``panel`` and
    press Open once it shows exactly those selected. One it does not take
    raises with the panel left open, nothing chosen."""
    _go_to(panel, files[0].parent if files[0].is_dir() else files[0], hands)
    view = hands.until(lambda: next((name for name in _VIEWS if hands.part(panel, name) is not None), None))
    if view != _LIST:
        hands.key(_VIEWS[_LIST])
    try:
        listing = hands.until(lambda: hands.part(panel, _LIST))
        if listing is None:
            raise _refused("The picker did not show its list view", ErrorCode.TIMEOUT)
        _select(listing, files, hands)
    finally:
        # Its view is the person's choice for this app, kept between panels.
        if view is not None and view != _LIST:
            hands.key(_VIEWS[view])
            hands.until(lambda: hands.part(panel, view) is not None, _TAKES_SECONDS)
    button = hands.part(panel, "OKButton")
    if button is None or not hands.until(lambda: hands.read(button, "AXEnabled"), _TAKES_SECONDS):
        raise _refused(f"The picker does not take {_named(files)}: its Open button stays off")
    hands.press(button)


def _go_to(panel: object, path: Path, hands: Hands) -> None:
    """Show ``path`` in the panel by its Go to Folder: a folder's contents, or
    a file selected in its folder. This reaches hidden folders too."""
    sheet = hands.child(panel, _GO_TO)
    if sheet is None:
        hands.key("cmd+shift+g")
        sheet = hands.until(lambda: hands.child(panel, _GO_TO))
    field = None if sheet is None else hands.child(sheet, _PATH)
    if field is None:
        raise _refused("The picker did not open its Go to Folder", ErrorCode.TIMEOUT)
    hands.write(field, "AXValue", str(path))
    if hands.read(field, "AXValue") != str(path):
        raise _refused("The picker's Go to Folder did not take the path")
    hands.key("return")
    if not hands.until(lambda: hands.child(panel, _GO_TO) is None):
        raise _refused(f"The picker's Go to Folder did not go to {path}", ErrorCode.TIMEOUT)


def _select(listing: object, files: Sequence[Path], hands: Hands) -> None:
    """Make the rows of ``files`` the selection, and see that it is."""
    wanted = {_identity(path): path for path in files}
    found: dict[tuple[int, int, str], object] = {}

    def look() -> bool:
        rows = hands.read(listing, "AXRows") or ()
        for identity, path in wanted.items():
            at = _place(rows, path, identity, hands)
            if at is not None:
                found[identity] = rows[at]
        if len(found) == len(wanted):
            return True
        chosen = hands.read(listing, "AXSelectedRows") or ()
        start = hands.read(chosen[0], "AXIndex") if chosen else 0
        # Go to Folder selected the first one, and the others lie mostly near it.
        for at in sorted(range(len(rows)), key=lambda at: abs(at - start)):
            path = _row_path(rows[at], hands)
            identity = None if path is None else _identity(path)
            if identity in wanted:
                found[identity] = rows[at]
            if len(found) == len(wanted) or hands.remaining() <= 0:
                break
        return len(found) == len(wanted)

    if not hands.until(look):
        missing = [path for identity, path in wanted.items() if identity not in found]
        hidden = any(path.name.startswith(".") for path in missing)
        raise _refused(
            f"The picker lists no {_named(missing)} in {missing[0].parent}"
            + (" (cmd+shift+. shows hidden files in it)" if hidden else ""),
            ErrorCode.TIMEOUT, missing=[str(path) for path in missing],
        )

    def selected() -> set[object]:
        return {hands.read(row, "AXIndex") for row in hands.read(listing, "AXSelectedRows") or ()}

    # Go to Folder selects, and Open then takes, even a file the app greyed out
    # as not its kind; selected afresh, such a row is refused.
    hands.write(listing, "AXSelectedRows", [])
    hands.until(lambda: not selected(), _TAKES_SECONDS)
    # The app gets the files in the order they joined the selection.
    rows: list[object] = []
    for identity, path in wanted.items():
        rows.append(found[identity])
        places = {hands.read(row, "AXIndex") for row in rows}
        hands.write(listing, "AXSelectedRows", rows)
        if not hands.until(lambda places=places: selected() == places, _TAKES_SECONDS):
            raise _refused(
                f"The picker does not select {path.name}: not a kind of file it takes"
                + (", or it takes one at a time" if len(rows) > 1 else "")
            )


def _place(rows: Sequence[object], path: Path, identity: object, hands: Hands) -> int | None:
    """Which of ``rows`` is ``path``'s, when they are sorted by name as the
    panel first shows them, or None: reading a row takes over a millisecond,
    and a folder of thousands took ten seconds to read through."""
    low, high = 0, len(rows)
    name = NSString.stringWithString_(path.name)
    while low < high:
        at = (low + high) // 2
        shown = _row_path(rows[at], hands)
        if shown is None:
            return None
        order = name.localizedStandardCompare_(shown.name)
        if order == 0:
            return at if _identity(shown) == identity else None
        low, high = (low, at) if order < 0 else (at + 1, high)
    return None


def _row_path(row: object, hands: Hands) -> Path | None:
    """The file a list view row stands for."""
    for cell in hands.children(row):
        # Its icon comes first, and names no file.
        for each in reversed(hands.children(cell)):
            url = hands.read(each, "AXURL")
            if url is not None:
                path = url.path()
                return None if path is None else Path(str(path))
    return None


def _identity(path: Path) -> tuple[int, int, str] | None:
    """What tells ``path`` from any other file: its file number, and its name,
    which a hard link beside it does not share; None once it is gone. Accents
    may be composed or not, and letter case may differ."""
    try:
        held = os.lstat(path)
    except OSError:
        return None
    return held.st_dev, held.st_ino, unicodedata.normalize("NFC", path.name).casefold()


def _named(files: Sequence[Path]) -> str:
    return files[0].name if len(files) == 1 else f"{len(files)} files ({', '.join(path.name for path in files)})"


def _refused(why: str, code: ErrorCode = ErrorCode.UNSUPPORTED_OP, **details: object) -> MacOSError:
    return MacOSError(f"{why}. Nothing was chosen, and the picker is still open", code=code, details=details)
