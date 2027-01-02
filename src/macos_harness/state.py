"""Compact window state for agents: one line per control, ids that hold
across runs, and after the first look only what changed.

`MacOS.state` walks one window and hands the nodes here. Lines read
``[12] button "All Clear"``; unlabeled layout containers are folded into
their children, and controls scrolled out of the window are left out.
Each control's id comes from its window and its path in that window's
tree, remembered per agent and process in the user's temporary
directory, so the id a program saw in one run names the same control in
the next, and no id names controls in two windows; a control whose label
changes in place in the window, as Calculator's "All Clear" turning
"Clear", keeps its id. The text an agent reads becomes its last look: a
named agent's next look returns the lines that changed since, or the
whole window when that is shorter.

An id is handed out only for the control the agent last saw under it. Most
ids go by a place among siblings, which a control inserted, removed or
replaced hands to another, and the line may read the same. So each line
carries a mark of what it belongs to (`Line.mark`), kept with what the agent
saw: a table row's is everything in the row. An id whose line or mark differs
now is refused until the agent reads again. Only a control that names alone
lead to, one of its role and label in the window, keeps its id through a new
value, selection or enabled flag. One of its role and label that lies in
unnamed groups, held by no list or row of data, keeps its id while what is
around it reads the same but for the values of text fields this agent typed
into or set since its last look (`field_key`): a web page in Electron nests
every field in some, and typing into one changed what was around all the
others, while a heading, a text or a value someone else changed still
refuses. A text that only says how long ago something was, as a chat's "2m",
turns by itself and counts as unchanged.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from collections.abc import Callable, Container, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from .errors import ErrorCode, MacOSError
from .receipts import JSONValue

# One node of `MacOS._snapshot_tree`'s walk.
Node = Mapping[str, JSONValue]
# One line of a look: id, rendered text, outside the window.
Look = list[tuple[int, str, bool]]
# Each line's slot in a look, with its id and key part (`build_lines`).
Slots = dict[str, tuple[int, str]]

# Layout containers that carry nothing an agent reads or acts on unless
# they are labeled or selected.
_FOLDED_ROLES = frozenset({
    "AXGroup", "AXSplitGroup", "AXScrollArea", "AXLayoutArea", "AXUnknown", "AXCell", "AXStaticText",
})
# Holders a window has as part of its frame: names still lead through one.
_FRAMES = frozenset({"AXWindow", "AXSheet", "AXToolbar", "AXSplitGroup", "AXScrollArea", "AXTabGroup", "AXWebArea"})
# Holders of data, each telling its controls from the next one's by what is in it.
DATA_ROLES = frozenset({"AXRow", "AXOutlineRow", "AXCell"})
# Holders of items like these, a web page's list items being groups.
_COLLECTIONS = frozenset({"AXList", "AXOutline", "AXTable", "AXGrid", "AXBrowser"})
# Roles of a control whose value is what was typed into it, and which takes
# a key event's text whole, as the text system inserts it. Other keyboard
# focus may take one key per event: Calculator's keypad kept only the "1"
# of a packed "12+34=" (36 of 36).
TEXT_INPUT_ROLES = frozenset({"AXTextField", "AXTextArea", "AXComboBox"})
# What only holds or captions a control that reads the same: a "Save" button's text.
_AROUND_CONTROLS = _FOLDED_ROLES | _FRAMES | DATA_ROLES | {"AXImage", "AXHeading"}
# What moves by itself, or by scrolling, and tells no holder from another.
_RESTLESS = frozenset({"AXScrollBar", "AXValueIndicator", "AXProgressIndicator", "AXBusyIndicator"})
# The mark of a control that names alone lead to; what follows it, for one
# that lies in unnamed groups, digests what is around it but the values of
# the text fields there an agent can name, then lists those by field.
_NAMED_ALONE = "!"
# Between that digest and the list of values by field.
_VALUES = "|"
# What a mark starts with when no holder on the way to its control has its
# like beside it, and none is a row of data: nothing there can trade places.
_ONLY_PLACE = "~"
# Shown with their value; their arrows and pages are left out (`mac.scroll`).
_LEAF_ROLES = frozenset({"AXScrollBar"})
# A query match's subtree is shown with it when it is at most this many lines.
_SMALL_SUBTREE = 8
_WHOLE = "diff=False prints the whole window"
# A text that is only an age, as a chat list or a feed writes it: it turns by
# itself every minute.
_AGE = re.compile(
    r"(?:just )?now|\d+\s?(?:s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?|d|days?|w|wks?|weeks?)(?: ago)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Line:
    id: int
    depth: int
    text: str
    haystack: str
    node: Node
    # What tells this control from another in its place: that its name does,
    # or a digest of all that the holder it goes by contains.
    mark: str

    def render(self) -> str:
        return "  " * self.depth + self.text


class AppState:
    """What `MacOS.state` returns: printable text, and the match each id
    on it names, ready for ``click(element=)``, ``ax.perform`` or ``ax.set``.
    Reading the text makes it the agent's last look; ``shows`` are the ids
    whose lines it shows, ``owner`` names the window of an id that is not in
    this one, and ``latest`` reads the window's newest read in this process,
    which may have found an id's line changed since this one. ``window_id``
    is the window's id, None where Accessibility gives it none. ``marks``
    are the lines' marks (`Line.mark`), and ``known`` the mark each id had
    when this agent last saw it. ``outside`` are the ids of controls scrolled
    out of the window. ``nodes`` is the walk it was made from, and
    ``typed`` the text fields this agent typed into or set since its last
    look (`field_key`)."""

    __slots__ = (
        "_known", "_latest", "_lines", "_matches", "_on_show", "_owner", "_seen", "_shown", "_shows", "_text",
        "_typed", "complete", "marks", "nodes", "outside", "tree_rev", "window_id",
    )

    def __init__(
        self,
        text: str,
        matches: Mapping[int, Node],
        *,
        complete: bool,
        lines: Mapping[int, str],
        seen: Mapping[int, str],
        shows: Container[int],
        on_show: Callable[[], None] | None,
        owner: Callable[[int], int | None],
        latest: Callable[[], Read],
        window_id: int | None = None,
        marks: Mapping[int, str],
        known: Mapping[int, str],
        nodes: Sequence[Node] = (),
        typed: Container[str] = frozenset(),
        outside: frozenset[int] = frozenset(),
        tree_rev: int = 0,
    ) -> None:
        self.marks = marks
        self.outside = outside
        self.tree_rev = tree_rev
        self._typed = typed
        self.nodes = nodes
        self._known = known
        self._text = text
        self.complete = complete
        self.window_id = window_id
        self._matches = matches
        self._lines = lines
        self._seen = seen
        self._shows = shows
        self._on_show = on_show
        self._owner = owner
        self._latest = latest
        self._shown = False

    @property
    def lines(self) -> Mapping[int, str]:
        """Each id's line, in window order, scrolled out of view or not.
        Reading it leaves the last look as it was."""
        return self._lines

    @property
    def first(self) -> bool:
        """Whether the agent had not looked at this window before."""
        return not self._seen

    @property
    def text(self) -> str:
        if not self._shown:
            self._shown = True
            if self._on_show is not None:
                self._on_show()
        return self._text

    def __str__(self) -> str:
        return self.text

    __repr__ = __str__

    def __getitem__(self, element_id: int) -> Node:
        try:
            match = self._matches[element_id]
        except KeyError:
            window = self._owner(element_id)
            raise KeyError(
                f"[{element_id}] is not in this window's state; read mac.state again" if window is None else
                f"[{element_id}] names a control in window_id {window}, not in this window; "
                f"pick it from mac.state(..., window_id={window})"
            ) from None
        latest = self._latest()
        mine, newest = self._lines[element_id].strip(), latest.lines.get(element_id, "").strip()
        if latest.lines is not self._lines and (newest or latest.complete) and not self._same(
            element_id, mine, newest, latest.marks,
        ):
            raise MacOSError(
                f"[{element_id}] changed since this state was read: it was {mine}, now {newest or 'gone'}. "
                "Read and print mac.state again, then pick again.",
                code=ErrorCode.ELEMENT_UNKNOWN,
                details={"id": element_id, "was": mine, "now": newest},
            )
        if self._shown and element_id in self._shows:
            return match
        was, now = self._seen.get(element_id, "").strip(), self._lines[element_id].strip()
        if not self._same(element_id, now, was, self._known):
            change = (
                f"is in no look you read at this window; it is now {now}" if not was else
                "cannot be told from another like it, since part of the window around it did not read. "
                "Name it by its text, or click it in a picture"
                if was == now and not (self.marks.get(element_id) and self._known.get(element_id)) else
                f"changed since your last look: it was {was}, now {now}" if was != now else
                f"reads the same, but what is around it changed since your last look, so it may be another {now}"
            )
            raise MacOSError(
                f"[{element_id}] {change}. Print this state, then pick again.",
                code=ErrorCode.ELEMENT_UNKNOWN,
                details={"id": element_id, "was": was, "now": now},
            )
        return match

    def labelled(self, label: str, role: str | None = None) -> list[int]:
        """The ids whose lines show ``label`` as their whole label, leaving out
        what holds or captions a control that shows it too."""
        found = []
        for element_id, line in self._lines.items():
            _id, _, shown = line.strip().partition(" ")
            kind, _, rest = shown.partition(" ")
            if f"{rest} ".startswith(f"{_quote(label)} ") and role in (None, kind, f"AX{kind[:1].upper()}{kind[1:]}"):
                found.append(element_id)
        return [
            element_id for element_id in found if self._matches[element_id].get("role") not in _AROUND_CONTROLS
        ] or found

    def stands(self, element_id: int, earlier: AppState) -> Node | None:
        """The match for ``element_id`` when its line reads as in ``earlier``
        and its place is one no other control can take, though something else
        around it changed. Whether it is still the same element is for the
        caller, who held on to it, to say."""
        marks = self.marks.get(element_id, ""), earlier.marks.get(element_id, "")
        if all(mark.removeprefix(_NAMED_ALONE).startswith(_ONLY_PLACE) for mark in marks) and (
            self._lines[element_id].strip() == earlier.lines[element_id].strip()
        ):
            return self._matches[element_id]
        return None

    def _same(self, element_id: int, here: str, there: str, marks: Mapping[int, str]) -> bool:
        """Whether ``element_id`` names one control in this read, as line
        ``here``, and in the one that gave it ``there`` and ``marks``."""
        mark = self.marks.get(element_id)
        if not mark or not self._alike(mark, marks.get(element_id, "")):
            return False
        if here == there or not mark.startswith(_NAMED_ALONE):
            return here == there
        named, still = _NAMED.match(here), _NAMED.match(there)
        return named is not None and still is not None and named[1] == still[1]

    def _alike(self, mark: str, other: str) -> bool:
        """Whether two marks vouch for one control: equal, or the marks of
        one lying in unnamed groups whose surroundings read the same but for
        values of text fields this agent typed into or set since its last
        look."""
        if mark == other:
            return True
        if not (mark.startswith(_NAMED_ALONE) and other.startswith(_NAMED_ALONE)):
            return False
        around, _, values = mark.partition(_VALUES)
        was, _, were = other.partition(_VALUES)
        if around != was:
            return False
        now, then = dict(_fields(values)), dict(_fields(were))
        return all(now.get(key) == then.get(key) or key in self._typed for key in now.keys() | then.keys())

    def __contains__(self, element_id: object) -> bool:
        return element_id in self._matches


def field_key(role: str, label: str) -> str:
    """What names a text field of ``role`` and ``label``, the one of them in
    its window, in a mark's list of values and in what an agent typed."""
    return hashlib.blake2b(f"{role}\x1f{label}".encode("utf-8", "replace"), digest_size=6).hexdigest()


def _fields(values: str) -> Iterator[tuple[str, str]]:
    """The (field, value digest) pairs a mark lists after `_VALUES`."""
    for pair in filter(None, values.split(";")):
        key, _, value = pair.partition("=")
        yield key, value


# A line's role and label, after its id: `_line_text`'s second and third
# parts, the label quoted as `_quote` writes it.
_NAMED = re.compile(r'\s*\[\d+\] (\S+ "(?:[^"\\]|\\.)*")')


class Read(NamedTuple):
    """One `MacOS.state` read of a window: its lines, their marks, and
    whether it listed the whole window."""

    lines: Mapping[int, str]
    marks: Mapping[int, str]
    complete: bool


class Reads:
    """The newest `MacOS.state` read of every window this process read."""

    def __init__(self) -> None:
        self._reads: dict[tuple[int, str], Read] = {}

    def latest(self, window: tuple[int, str], read: Read) -> Callable[[], Read]:
        """Make ``read`` ``window``'s newest; return what gives the newest later."""
        self._reads[window] = read
        return lambda: self._reads.get(window, read)


class _Parent(NamedTuple):
    key: str
    # Printed depth of its children.
    depth: int
    outside: bool
    children_left_out: bool
    # Label of the nearest printed ancestor, itself included.
    said: str
    in_menu: bool
    # Whether names alone, and no place among siblings, lead here.
    steady: bool
    # The node whose contents tell a control under here from its like: the
    # outermost data holder, else the outermost unnamed one, else the nearest
    # that names lead to.
    block: int
    settled: bool
    # The parts of the window's frame passed on the way here from ``block``.
    frames: tuple[int, ...]
    # Each holder on the way here, outermost first: its node, and what
    # `build_lines` counts its like beside it by.
    holders: tuple[tuple[int, tuple[str, str]], ...]
    # Whether a list, table or grid holds it (`_COLLECTIONS`).
    listed: bool = False


class _Control(NamedTuple):
    node: Node
    key: str
    part: str
    slot: str
    depth: int
    outside: bool
    # Whether names alone lead here: no unnamed holder on the way.
    steady: bool
    # Whether its name can tell it from every other control once no other
    # bears it: named, and held by no list or row of data, whose items its
    # name does not tell apart.
    lone: bool
    holds: bool
    # The holder it goes by, and the way there.
    by: _Parent


def _role(node: Node) -> str:
    role = str(node.get("role") or "AXUnknown").removeprefix("AX")
    return role[:1].lower() + role[1:]


def _label(node: Node) -> str:
    for key in ("title", "description"):
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return value
    value = node.get("value")
    if node.get("role") == "AXStaticText" and isinstance(value, str) and value.strip():
        return value
    subrole = node.get("subrole")
    return str(subrole).removeprefix("AX") if node.get("role") == "AXButton" and isinstance(subrole, str) else ""


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _line_text(node: Node, element_id: int) -> str:
    parts = [f"[{element_id}]", _role(node)]
    label = _label(node)
    if label:
        parts.append(_quote(label))
    match node.get("value"):
        case bool() | int() as number:
            parts.append(f"= {int(number)}")
        case float() as number:
            parts.append(f"= {number:g}")
        case str() as text if text and text != label:
            parts.append("= " + _quote(text))
        case _ if "placeholder" in node:
            parts.append("placeholder " + _quote(str(node["placeholder"])))
    flags = [
        name for name, on in (
            ("disabled", node.get("enabled") is False),
            ("selected", node.get("selected") is True),
        ) if on
    ]
    if flags:
        parts.append(f"({', '.join(flags)})")
    return " ".join(parts)


def _key_part(node: Node) -> str:
    """What names a control among its siblings: its role and label, never
    its value. Not its identifier either: Calculator writes the shown
    number into one (``StandardInputView;value:28``). A window's title
    follows its content, so a window goes by its role alone."""
    names = [node.get(key) for key in ("title", "description")] if node.get("role") != "AXWindow" else []
    label = next((name for name in names if isinstance(name, str) and name), "")
    return f"{node.get('role')}:{node.get('subrole', '')}:{label}"


def _outside(frame: object, window: Mapping[str, float] | None) -> bool:
    if window is None or not isinstance(frame, Mapping):
        return False
    try:
        x, y, width, height = (float(frame[key]) for key in ("x", "y", "width", "height"))
    except (KeyError, TypeError, ValueError):
        return False
    if width <= 0 or height <= 0:
        return False
    return (
        x + width <= window["x"] or x >= window["x"] + window["width"]
        or y + height <= window["y"] or y >= window["y"] + window["height"]
    )


def build_lines(
    nodes: Sequence[Node],
    ids: dict[str, int],
    next_id: int,
    window_frame: Mapping[str, float] | None,
    last: Mapping[str, tuple[int, str]],
    window: str,
    *,
    unread: Container[int] = (),
    cut: bool = False,
) -> tuple[list[Line], list[bool], int, Slots]:
    """Lines for ``nodes`` (a depth-first walk of ``window``), whether each
    lies outside ``window_frame``, the next free id, and each line's slot (a
    digest of its parent, its role, and how many of that role come before
    it there) with its id and key part.

    A control takes the id ``ids`` holds for its key, its window and path,
    else the id that held its slot in ``last``, the slots of the window's
    last printed look: under the same label, or under another so long as
    the control lies in the window, no control here still bears the old
    label, as one that moved does, and none claims the id by its key.
    Otherwise it takes a new id, saved in ``ids``. Outside the window, where
    a diff shows no change, a control never takes an id the last look showed
    under another label.

    ``unread`` are the nodes whose children did not read, and ``cut`` says the
    walk stopped after the last one. What either may have left out could tell
    two controls apart, so a mark it touches is empty and vouches for none."""
    root = _Parent(window, 0, False, False, "", False, True, 0, False, (), ())
    controls: list[_Control] = []
    stack: list[_Parent] = []
    siblings: dict[tuple[str, str], int] = {}
    kinds: dict[tuple[str, str], int] = {}
    for at, node in enumerate(nodes):
        depth = int(node["depth"])
        del stack[depth:]
        parent = stack[-1] if stack else root
        part = _key_part(node)
        ordinal = siblings.get((parent.key, part), 0)
        siblings[(parent.key, part)] = ordinal + 1
        kind = f"{node.get('role')}:{node.get('subrole', '')}"
        position = kinds.get((parent.key, kind), 0)
        kinds[(parent.key, kind)] = position + 1
        key = f"{parent.key}/{part}#{ordinal}"
        # An open menu is on screen even where it runs past its window.
        in_menu = parent.in_menu or node.get("role") == "AXMenu"
        listed = parent.listed or node.get("role") in _COLLECTIONS
        outside = not in_menu and (parent.outside or _outside(node.get("frame"), window_frame))
        label = _label(node)
        named = any(isinstance(node.get(name), str) and node[name].strip() for name in ("title", "description"))
        leads = parent.steady and (named or node.get("role") in _FRAMES)
        holds = node.get("role") in DATA_ROLES
        if holds and not parent.settled:
            block, settled = at, True
        elif parent.settled or not parent.steady:
            block, settled = parent.block, parent.settled
        else:
            block, settled = at, False
        holders = (*parent.holders, (at, (parent.key, part)))
        frames = () if block == at else (*parent.frames, at) if node.get("role") in _FRAMES else parent.frames
        folded = parent.children_left_out or (
            node.get("role") in _FOLDED_ROLES
            and not node.get("selected")
            and (
                not any(node.get(name) for name in ("title", "description", "value"))
                # SwiftUI often nests a text in a text of the same words.
                or (label == parent.said and node.get("value") in (None, "", label))
            )
        )
        if folded:
            stack.append(parent._replace(
                key=key, outside=outside, in_menu=in_menu, steady=leads, block=block, settled=settled, frames=frames,
                holders=holders, listed=listed,
            ))
            continue
        slot = hashlib.blake2b(f"{parent.key}/{kind}@{position}".encode(), digest_size=8).hexdigest()
        controls.append(_Control(
            node, key, part, slot, parent.depth, outside, parent.steady and named,
            named and not (parent.listed or parent.settled or holds), holds,
            parent._replace(block=block) if holds else parent,
        ))
        stack.append(_Parent(key, parent.depth + 1, outside, node.get("role") in _LEAF_ROLES, label, in_menu,
                             leads, block, settled, frames, holders, listed))
    was = {element_id: part for element_id, part in last.values()}
    claimed: list[int | None] = []
    for control in controls:
        element_id = ids.get(control.key)
        if element_id is not None and control.outside and was.get(element_id, control.part) != control.part:
            element_id = None
        claimed.append(element_id)
    taken = {element_id for element_id in claimed if element_id is not None}
    parts = {control.part for control in controls}
    bearers = Counter((control.node.get("role"), _label(control.node)) for control in controls)
    fields = {
        pair for pair, count in bearers.items() if count == 1 and pair[0] in TEXT_INPUT_ROLES and pair[1].strip()
    }
    contents = _Contents(nodes, unread, cut, fields)
    lines: list[Line] = []
    offscreen: list[bool] = []
    slots: Slots = {}
    for control, element_id in zip(controls, claimed, strict=True):
        if element_id is None:
            held = last.get(control.slot)
            if held is not None and held[0] not in taken and (
                held[1] == control.part or not (control.outside or held[1] in parts)
            ):
                element_id = held[0]
            else:
                element_id, next_id = next_id, next_id + 1
                ids[control.key] = element_id
        slots[control.slot] = (element_id, control.part)
        node = control.node
        text = _line_text(node, element_id)
        full_value = node.get("value") if isinstance(node.get("value"), str) else ""
        only = bearers[node.get("role"), _label(node)] == 1
        if control.steady and only:
            mark = _NAMED_ALONE if contents.lists(control.by.block) else ""
        elif control.lone and only:
            around = contents.digest(*_region(control, siblings), typed=False)
            mark = _NAMED_ALONE + around if around else ""
        else:
            mark = contents.digest(*_region(control, siblings))
        lines.append(Line(element_id, control.depth, text, f"{text} {full_value}".lower(), node, mark))
        offscreen.append(control.outside)
    return lines, offscreen, next_id, slots


def _ageless(node: Node, ages: Container[str]) -> Node:
    """``node`` without the age it shows, one of ``ages``, nor the one its
    label ends in, as a web page's group is labelled with all it holds."""
    if node.get("role") == "AXStaticText":
        return {"role": "AXStaticText"} if _label(node) in ages else node
    said, _, last = _label(node).rpartition(" ")
    return {**node, "title": said, "description": said} if said and last in ages else node


def _region(control: _Control, siblings: Mapping[tuple[str, str], int]) -> tuple[int, tuple[int, ...] | None]:
    """The holder whose contents tell ``control`` from its like, and the parts
    of the window's frame on the way to it, or None where every part inside
    counts: in a row of data, and in a holder with its like beside it, as two
    editor panes are, named the same or not at all, until their text is read."""
    if control.holds or control.by.settled:
        return control.by.block, None
    twin = next((at for at, like in control.by.holders if siblings[like] > 1), None)
    return (control.by.block, control.by.frames) if twin is None else (twin, None)


class _Contents:
    """Digests of what holders in one walk contain, each worked out once.
    ``fields`` are the (role, label) of the text fields an agent can name,
    the one of each in the window."""

    def __init__(
        self, nodes: Sequence[Node], unread: Container[int], cut: bool, fields: Container[tuple[str, str]] = (),
    ) -> None:
        self._nodes = nodes
        self._unread = unread
        self._cut = cut
        self._fields = fields
        self._digests: dict[tuple[int, tuple[int, ...] | None, bool], str] = {}

    def lists(self, holder: int) -> bool:
        """Whether the walk saw every child of ``holder``."""
        return holder not in self._unread and not (self._cut and self._after(holder) == len(self._nodes))

    def digest(self, holder: int, frames: tuple[int, ...] | None, *, typed: bool = True) -> str:
        """All that ``holder`` contains, or "" when the walk may have missed
        some. Of a window's other scroll areas, toolbars and web pages, those
        not among ``frames``, only that they are there: a page that changes
        does not move the toolbar's buttons. All of it counts where
        ``frames`` is None (`_region`). Without ``typed``, the values of the
        text fields an agent can name are left out of the digest and listed
        after it by field (`_VALUES`, `field_key`)."""
        found = self._digests.get((holder, frames, typed))
        if found is None:
            found = self._digests[holder, frames, typed] = self._digest(holder, frames, typed)
        return found

    def _digest(self, holder: int, frames: tuple[int, ...] | None, typed: bool) -> str:
        top = int(self._nodes[holder]["depth"])
        total = hashlib.blake2b(digest_size=8)
        values: list[str] = []
        at, end = holder, self._after(holder)
        if self._cut and end == len(self._nodes):
            return ""
        ages = {
            _label(node) for node in self._nodes[holder:end]
            if node.get("role") == "AXStaticText" and _AGE.fullmatch(_label(node).strip())
        }
        while at < end:
            node = self._nodes[at]
            role, depth = node.get("role"), int(node["depth"]) - top
            if frames is not None and at != holder and role in _FRAMES and at not in frames:
                total.update(f"{depth} {role}\n".encode())
                at = self._after(at)
                continue
            if at in self._unread:
                return ""
            # A window's title follows its content, as a document's or a tab's.
            # A bare layout group says nothing, and some come and go by themselves.
            bare = role in _FOLDED_ROLES and role not in DATA_ROLES and not _label(node) and not node.get("value")
            if not typed and (role, _label(node)) in self._fields:
                value = node.get("value")
                digest = hashlib.blake2b(str(value if value is not None else "").encode("utf-8", "replace"), digest_size=6)
                values.append(f"{field_key(str(role), _label(node))}={digest.hexdigest()}")
                node = {name: value for name, value in node.items() if name != "value"}
            if not bare and role not in _RESTLESS and role != "AXWindow":
                total.update(f"{depth} {_line_text(_ageless(node, ages) if ages else node, 0)}\n".encode("utf-8", "replace"))
            at += 1
        found = ("" if frames is None else _ONLY_PLACE) + total.hexdigest()
        return found if typed else found + _VALUES + ";".join(sorted(values))

    def _after(self, holder: int) -> int:
        """Where the walk leaves ``holder``."""
        top = int(self._nodes[holder]["depth"])
        at = holder + 1
        while at < len(self._nodes) and int(self._nodes[at]["depth"]) > top:
            at += 1
        return at


def diff(old: Sequence[tuple[int, str]], new: Sequence[tuple[int, str]], present: Container[int]) -> str | None:
    """`changes` since the agent's last look, under their header."""
    if list(old) == list(new):
        return f"No changes since your last look; {_WHOLE}."
    lines = changes(old, new, present)
    if lines is None:
        return None
    return "\n".join([f"Changes since your last look (~ changed, + added; {_WHOLE}):", *lines])


def changes(old: Sequence[tuple[int, str]], new: Sequence[tuple[int, str]], present: Container[int]) -> list[str] | None:
    """The change from ``old`` to ``new`` lines in the window, keyed by
    id: removed ids, then each changed (``~``) or added (``+``) line. An id
    still ``present``, as one scrolled out of the window, is not removed.
    None where the ids both hold moved, which a list of changes cannot say."""
    before, after = dict(old), dict(new)
    if [i for i, _ in old if i in after] != [i for i, _ in new if i in before]:
        return None
    out = []
    removed = sorted(i for i in before if i not in after and i not in present)
    if removed:
        out.append("Removed: " + _ranges(removed))
    for element_id, line in new:
        if element_id not in before:
            out.append("+" + line)
        elif before[element_id] != line:
            out.append("~" + line)
    return out


def _ranges(ids: Sequence[int]) -> str:
    spans: list[list[int]] = []
    for element_id in ids:
        if spans and element_id == spans[-1][1] + 1:
            spans[-1][1] = element_id
        else:
            spans.append([element_id, element_id])
    return ", ".join(f"[{a}]" if a == b else f"[{a}]-[{b}]" for a, b in spans)


def matching(haystacks: Sequence[str], query: str) -> list[int]:
    """The indexes of the lowercase ``haystacks`` that match ``query``: as
    `_holding` finds them, else those with any of its words."""
    words = _words(query)
    return _holding(haystacks, query) or [i for i, text in enumerate(haystacks) if any(word in text for word in words)]


def project(lines: Sequence[Line], query: str) -> tuple[list[str], set[int]]:
    """What a ``query`` answers, header first, and the ids it shows: the lines
    that hold it whole, or else all its words, with their ancestors and small
    subtrees; or else those with some of its words, each once (`_loosely`)."""
    label = json.dumps(query, ensure_ascii=False)
    matched = _holding([line.haystack for line in lines], query)
    if not matched:
        return _loosely(lines, query)
    keep: set[int] = set()
    for index in matched:
        keep.add(index)
        depth = lines[index].depth
        for back in range(index - 1, -1, -1):
            if lines[back].depth < depth:
                keep.add(back)
                depth = lines[back].depth
        end = index + 1
        while end < len(lines) and lines[end].depth > lines[index].depth:
            end += 1
        if end - index - 1 <= _SMALL_SUBTREE:
            keep.update(range(index + 1, end))
        if end == index + 1 and end < len(lines) and lines[end].depth == lines[index].depth:
            keep.add(end)
    shown = [line for i, line in enumerate(lines) if i in keep]
    whole = any(query.strip().lower() in line.haystack for line in shown)
    header = (
        f"Query {label}{'' if whole else ' is in no line whole; all its words are'}: "
        f"{len(shown)} of {len(lines)} lines (matches, their ancestors, small subtrees)."
    )
    return [header, *(line.render() for line in shown)], {line.id for line in shown}


def _words(query: str) -> list[str]:
    """The words of ``query`` that tell a line from another: three or more letters."""
    return list(dict.fromkeys(word for word in re.split(r"\W+", query.lower()) if len(word) >= 3))


def _holding(haystacks: Sequence[str], query: str) -> list[int]:
    """The indexes of the lowercase ``haystacks`` that hold ``query`` whole, else all its words."""
    phrase, words = query.strip().lower(), _words(query)
    return [i for i, text in enumerate(haystacks) if phrase and phrase in text] or [
        i for i, text in enumerate(haystacks) if words and all(word in text for word in words)
    ]


# What only holds others: its label, on a web page, is all that they say.
_HOLDERS = _FRAMES | DATA_ROLES | _COLLECTIONS | {"AXGroup"}


def _loosely(lines: Sequence[Line], query: str) -> tuple[list[str], set[int]]:
    """A ``query`` of whose words no line has all: each line that has some,
    most first, without its surroundings, and lines that read alike once: a
    chat has a "Download Attachment" for every photo ever sent. A word counts
    where it stands alone, else where one begins with it, else anywhere, so
    "open" finds a button and not every file named openbenchmarks."""
    label = json.dumps(query, ensure_ascii=False)
    hits: dict[int, set[str]] = {}
    absent = []
    for word in _words(query):
        for pattern in (rf"\b{re.escape(word)}\b", rf"\b{re.escape(word)}", re.escape(word)):
            if found := [i for i, line in enumerate(lines) if re.search(pattern, line.haystack)]:
                break
        for i in found:
            hits.setdefault(i, set()).add(word)
        if not found:
            absent.append(json.dumps(word, ensure_ascii=False))
    if not hits:
        return [f"Query {label} matched nothing among {len(lines)} controls; omit query to see the window."], set()
    above: list[int] = []
    told = dict(hits)
    for i, line in enumerate(lines):
        while above and lines[above[-1]].depth >= line.depth:
            above.pop()
        for holder in above if i in hits else ():
            # A control speaks for the text in it, and what is in a holder for the holder.
            if lines[holder].node.get("role") in _HOLDERS:
                if hits.get(holder, set()) <= hits[i]:
                    told.pop(holder, None)
            elif hits[i] <= hits.get(holder, set()):
                told.pop(i, None)
        above.append(i)
    alike: dict[str, list[int]] = {}
    for i in sorted(told, key=lambda i: (-len(told[i]), i)):
        alike.setdefault(lines[i].text.partition(" ")[2], []).append(lines[i].id)
    nowhere = f"; nothing has {', '.join(absent)}" if absent else ""
    header = (
        f"Query {label} is in no line, nor are all its words in one{nowhere}. "
        f"{len(alike)} different lines have some, of {len(lines)}:"
    )
    return [header, *(
        f"[{ids[0]}] {said}" + (f"  (also {_ranges(ids[1:])})" if ids[1:] else "") for said, ids in alike.items()
    )], {number for ids in alike.values() for number in ids}


# One id's record in ``ids.idx``: its window's digest and a newline.
_RECORD = 33


def _digest(window: str) -> str:
    return hashlib.blake2b(window.encode(), digest_size=16).hexdigest()


def _replace(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, suffix=".tmp") as handle:
        handle.write(text)
    os.replace(handle.name, path)


@dataclass
class _Window:
    """One window's part of an agent's memory: its controls' ids by key,
    its last whole look and that look's slots, the lines of it seen outside
    that look (``glances``), the mark each id had when the agent last saw
    it (``marks``), what `MacOS.text` last showed of it (``texts``), and the
    text fields the agent typed into or set since that look (``typed``,
    `field_key`)."""

    key: str
    ids: dict[str, int]
    look: Look | None
    slots: Slots
    glances: dict[int, str]
    marks: dict[int, str]
    texts: dict[str, JSONValue]
    typed: list[str]
    dirty: bool = False

    @classmethod
    def read(cls, key: str, saved: Mapping[str, JSONValue]) -> _Window:
        look = saved.get("look")
        return cls(
            key,
            {str(name): int(element_id) for name, element_id in dict(saved.get("ids") or {}).items()},
            None if look is None else [(int(i), str(line), bool(out)) for i, line, out in look],
            {slot: (int(i), str(part)) for slot, (i, part) in dict(saved.get("slots") or {}).items()},
            {int(i): str(line) for i, line in dict(saved.get("glances") or {}).items()},
            {int(i): str(mark) for i, mark in dict(saved.get("marks") or {}).items()},
            dict(saved.get("texts") or {}),
            [str(key) for key in saved.get("typed") or ()],
        )

    def text(self) -> str:
        # json.dump writes token by token: twice as slow on a big window.
        return json.dumps({
            "window": self.key, "ids": self.ids, "look": self.look, "slots": self.slots,
            "glances": self.glances, "marks": self.marks, "texts": self.texts, "typed": self.typed,
        })


class Memory:
    """One agent's ids and last looks for one process, kept in the user's
    temporary directory a file per window, so a call reads only the windows
    it touches however many the agent has seen. A window's file holds its
    `_Window`; ``next_id`` holds the next free id, and ``ids.idx`` each id's
    window, a fixed-width record per id read by seeking to it.
    `Memory.locked` opens it."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        (directory / "windows").mkdir(parents=True, exist_ok=True)
        try:
            self.next_id = int((directory / "next_id").read_text())
        except (OSError, ValueError):
            self.next_id = self._older_next_id()
        self._first_new_id = self.next_id
        # Each window read this call; dirty windows are written once in save() without double-JSON serializing reads.
        self._windows: dict[str, _Window] = {}

    def _older_next_id(self) -> int:
        """The next free id an older harness kept in its one file for this
        process, so no id it handed out names another control now."""
        try:
            return int(json.loads(self.directory.with_name(f"{self.directory.name}.json").read_text())["next_id"])
        except (OSError, ValueError, KeyError, TypeError):
            return 1

    @classmethod
    @contextmanager
    def locked(cls, directory: Path, agent_id: str | None, pid: int, started: float) -> Iterator[Memory]:
        """The memory, held against other processes until the block ends,
        then saved."""
        agent = hashlib.sha256((agent_id or "").encode()).hexdigest()[:16]
        place = directory / agent / f"{pid}-{started:.6f}"
        place.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(f"{place}.json.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            memory = cls(place)
            yield memory
            memory.save()
        finally:
            os.close(fd)

    def window(self, key: str) -> _Window:
        """``key``'s part of the memory, read from its own file once a call."""
        held = self._windows.get(key)
        if held is None:
            try:
                saved = json.loads((self.directory / "windows" / f"{_digest(key)}.json").read_text())
            except (OSError, ValueError):
                saved = {}
            held = self._windows[key] = _Window.read(key, saved)
        return held

    def remember(self, window: str, look: Look, slots: Slots, marks: Mapping[int, str]) -> None:
        """Make ``look`` this agent's last whole look at ``window``. A control
        it left outside the window keeps what the agent saw of it before."""
        seen = self.seen(window)
        held = self.window(window)
        new_marks = {
            **{element_id: held.marks[element_id] for element_id in seen if element_id in held.marks},
            **{element_id: marks[element_id] for element_id, _, out in look if not out},
        }
        new_glances = {element_id: seen[element_id] for element_id, _, out in look if out and element_id in seen}
        if held.look != look or held.slots != slots or held.marks != new_marks or held.glances != new_glances or held.typed:
            held.marks = new_marks
            held.look = look
            held.slots = slots
            held.glances = new_glances
            held.typed = []
            held.dirty = True

    def typed_into(self, window: str, field: str) -> None:
        """Note that this agent typed into or set ``field`` (`field_key`) of
        ``window``, until its next whole look there."""
        held = self.window(window)
        if field not in held.typed:
            held.typed = [*held.typed, field]
            held.dirty = True

    def glance(self, window: str, lines: Mapping[int, str], marks: Mapping[int, str]) -> None:
        """Make ``lines`` (id to line), with their ``marks``, what this agent
        last saw of those ids in ``window``, until a whole look there shows
        them."""
        held = self.window(window)
        new_marks = {**held.marks, **{element_id: marks[element_id] for element_id in lines}}
        new_glances = {**held.glances, **lines}
        if held.marks != new_marks or held.glances != new_glances:
            held.marks = new_marks
            held.glances = new_glances
            held.dirty = True

    def seen(self, window: str) -> dict[int, str]:
        """Each id's line as this agent last saw it in ``window``: as its last
        whole look listed it, or as a later or earlier look showed it while
        that one left it outside the window."""
        held = self.window(window)
        return {**{element_id: line for element_id, line, out in held.look or () if not out}, **held.glances}

    def window_of(self, element_id: int) -> str | None:
        """The window whose control holds ``element_id``: the one its record
        in ``ids.idx`` names."""
        if element_id < 1:
            return None
        try:
            fd = os.open(self.directory / "ids.idx", os.O_RDONLY | os.O_CLOEXEC)
        except FileNotFoundError:
            return None
        try:
            record = os.pread(fd, _RECORD, (element_id - 1) * _RECORD)
        finally:
            os.close(fd)
        digest = record.decode("ascii", "replace").strip()
        if len(digest) != _RECORD - 1:
            return None
        try:
            window = json.loads((self.directory / "windows" / f"{digest}.json").read_text()).get("window")
        except (OSError, ValueError):
            return None
        return window if isinstance(window, str) else None

    def remember_text(self, window: str, lines: Mapping[str, JSONValue]) -> None:
        """Make ``lines`` (id to match) what this agent last saw of each of
        those ids in ``window``; ids not among them keep what it saw before."""
        held = self.window(window)
        new_texts = {**held.texts, **lines}
        if held.texts != new_texts:
            held.texts = new_texts
            held.dirty = True

    def save(self) -> None:
        """Write the windows this call changed, a record for each id it
        handed out, and the next free id."""
        index: int | None = None
        try:
            for held in self._windows.values():
                has_new_ids = self.next_id != self._first_new_id and any(
                    element_id >= self._first_new_id for element_id in held.ids.values()
                )
                if not held.dirty and not has_new_ids:
                    continue
                text = held.text()
                _replace(self.directory / "windows" / f"{_digest(held.key)}.json", text)
                held.dirty = False
                record = f"{_digest(held.key)}\n".encode()
                for element_id in held.ids.values():
                    if element_id >= self._first_new_id:
                        if index is None:
                            index = os.open(self.directory / "ids.idx", os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC, 0o600)
                        os.pwrite(index, record, (element_id - 1) * _RECORD)
        finally:
            if index is not None:
                os.close(index)
        if self.next_id != self._first_new_id:
            _replace(self.directory / "next_id", str(self.next_id))
