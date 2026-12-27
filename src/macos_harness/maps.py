"""A map of each app's screens, learned from what agents do anyway.

`worker.observed` reads an app's window before and after every action. When a
press showed another screen, `learn` keeps the step: which control, and which
screen it led to. `Map.way` then finds the steps from the screen shown now to
one an agent names, and `worker.goto` sends them, checking each screen on the
way (`mac_goto`).

Only going somewhere is ever kept. A control that sends, deletes, creates,
records or changes a setting is not a way to a screen, so nothing here presses
one; what cannot be told apart from such a control is left out.

The file keeps the names of what agents pressed to get somewhere. Everything
else a window says is kept as a digest, which is all that comparing needs.

An app may list its own screens with a link to each, in ``screens.json`` in its
Resources: ``{"screens": [{"name": "Vocabulary", "in": "Settings", "link":
"sona://settings/vocabulary"}]}``.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
from collections import Counter, deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from ._ax_changes import AppChanges
from ._paths import config_dir
from .errors import ErrorCode, MacOSError
from .receipts import JSONValue
from .routes import _area, _loosened
from .state import DATA_ROLES, AppState

if TYPE_CHECKING:
    from .macos import MacOS

Node = Mapping[str, JSONValue]

_SCHEMA = 1
# What shows over a window and belongs to the screen then.
_OVER = frozenset({"AXSheet", "AXPopover"})
# Ancestors that say where a control is even without a label.
_PLACES = frozenset({
    "AXToolbar", "AXTabGroup", "AXOutline", "AXTable", "AXList", "AXSplitGroup", "AXSheet", "AXPopover", "AXWebArea",
    "AXRow",
})
_WAYS = frozenset({"AXButton", "AXLink", "AXRow", "AXCell"})
_TABS = frozenset({"AXTabGroup", "AXToolbar"})
_STRUCTURAL = ("AXToolbar", "AXTabGroup", "AXOutline")
# Words of a label that does something, whatever screen shows after it. A label
# with one is never a way, even when a screen of that very name opened (`leads`).
_DEEDS = frozenset(
    [
        "accept", "activate", "add", "agree", "allow", "apply", "approve", "archive", "authorize",
        "block", "book", "buy", "call", "cancel", "charge", "check", "checkout", "claim", "clean",
        "clear", "complete", "compose", "confirm", "connect", "copy", "create", "cut", "deactivate",
        "decline", "delete", "deny", "deploy", "disable", "discard", "disconnect", "download",
        "duplicate", "empty", "enable", "enroll", "erase", "execute", "export", "finish", "forward",
        "grant", "import", "install", "invite", "join", "leave", "log", "login", "logout", "mark",
        "merge", "move", "mute", "new", "order", "paste", "pause", "pay", "pin", "play", "post",
        "print", "proceed", "publish", "purchase", "quit", "rebuild", "record", "redeem", "redo",
        "refund", "register", "remove", "rename", "reply", "report", "reserve", "reset", "restart",
        "restore", "revert", "revoke", "run", "save", "send", "share", "shut", "sign", "start",
        "stop", "submit", "subscribe", "sync", "test", "transfer", "trash", "trigger", "undo",
        "uninstall", "unpair", "unsubscribe", "update", "upgrade", "upload", "wipe",
    ]
)
# A step in a map is one of these: anything else would be sent as it stands.
_VERBS = frozenset({"press", "click", "menu", "link"})
# Password managers of any version, besides `macos._SECRET_KEEPERS`.
_PRIVATE = ("com.agilebits.", "com.1password.", "com.bitwarden.", "com.lastpass.", "org.keepassxc.")
# How much two looks at one screen may differ. Its title and the chosen place in
# the app are compared first. `_LOOSE` is of what is not on most screens of its
# window, so a sidebar they share says nothing.
_CLOSE = 0.3
_LOOSE = 0.5
# How much of a window's controls must differ for a new screen in it.
_ELSEWHERE = 0.25


def said(text: object) -> str:
    """A label as people name it: without case, dots at the end or odd spaces."""
    return " ".join(str(text or "").replace("…", " ").rstrip(". ").split()).casefold()


def _digest(text: str) -> str:
    return hashlib.blake2b(text.encode(), digest_size=8).hexdigest()


def _label(node: Node) -> str:
    for key in ("title", "description"):
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


@dataclass(frozen=True)
class View:
    """What tells one look at an app's window from a look at another screen."""

    # The window's title, its numbers and dates freed, and what lies over it.
    title: str
    # In each group of controls that shows one as chosen, which one, both as digests.
    chosen: Mapping[str, str]
    # Its headings and its controls outside rows of data, each with where it is, as digests.
    marks: frozenset[str]
    # Its title and headings, as `said`.
    names: frozenset[str]
    # Every chosen control, as `said`.
    picked: frozenset[str] = frozenset()
    window_id: int | None = None
    # Whether a menu, a sheet or a dialog is open: it asks something, and what
    # is under it is not the screen's to press.
    passing: bool = False

    def says(self, name: str) -> bool:
        """Whether its title, a heading or a chosen control is ``name`` as
        `said`, or a form of that word: the page "Archive" is headed "Archived"."""
        return name in self.picked or any(
            each == name or (len(name) >= 4 and each.startswith(name) and len(each) - len(name) <= 2) for each in self.names
        )


class Look:
    """One read window: its `View`, and its controls by where they are."""

    def __init__(self, nodes: Sequence[Node], window_id: int | None = None) -> None:
        self.nodes = nodes
        self.places: list[str] = []
        self.rows: list[bool] = []
        panes: Counter[int] = Counter()
        open_: list[int] = []
        titles, names, marks = [], set(), set()
        chosen: dict[str, list[str]] = {}
        passing = False
        for at, node in enumerate(nodes):
            depth = int(node["depth"])
            while open_ and int(nodes[open_[-1]]["depth"]) >= depth:
                open_.pop()
            parent = open_[-1] if open_ else None
            open_.append(at)
            role, label = str(node.get("role") or ""), _label(node)
            if parent is None:
                self.places.append("")
                self.rows.append(False)
                titles.append(_loosened(label))
                names.add(said(label))
                passing |= node.get("subrole") in ("AXDialog", "AXSystemDialog") or role == "AXSheet"
                continue
            above = nodes[parent]
            here = self.places[parent]
            if parent and (above.get("role") in _PLACES or _label(above)):
                named = "" if above.get("role") in DATA_ROLES else _loosened(_label(above))
                here = f"{here}/{above.get('role')}:{named}"
            if above.get("role") == "AXSplitGroup":
                # A sidebar and the page beside it hold the same kinds of controls.
                here = f"{here}#{panes[parent]}"
                panes[parent] += 1
            self.places.append(here)
            self.rows.append(self.rows[parent] or role in DATA_ROLES)
            passing |= role == "AXSheet" or (role == "AXMenu" and _area(node.get("frame")))
            if role in _OVER:
                titles.append(f"{role}:{_loosened(label)}")
            if role == "AXHeading" or (role == "AXStaticText" and depth <= 1):
                names.add(said(_loosened(label or str(node.get("value") or ""))))
            if node.get("selected") is True and nodes[parent].get("selected") is not True:
                group = f"{here}/{role}"
                chosen.setdefault(group, []).append(said(label or self._first_label(at)))
            if label and not self.rows[at] and role != "AXStaticText":
                marks.add(self.mark(at))
        names.discard("")
        self.view = View(
            _digest("\n".join(titles)), {_digest(group): _digest(" + ".join(filter(None, each))) for group, each in chosen.items()},
            frozenset(marks), frozenset(names), frozenset(each for group in chosen.values() for each in group if each),
            window_id, passing,
        )

    @classmethod
    def of(cls, state: AppState) -> Look:
        return cls(state.nodes, state.window_id)

    def _first_label(self, at: int) -> str:
        for node in self.nodes[at + 1:]:
            if int(node["depth"]) <= int(self.nodes[at]["depth"]):
                break
            if label := _label(node) or node.get("value") if node.get("role") == "AXStaticText" else _label(node):
                return str(label)
        return ""

    def mark(self, at: int) -> str:
        """Where a control is and what it is called, the same in every look."""
        node = self.nodes[at]
        label = _label(node)
        return _digest(f"{self.places[at]}|{node.get('role')}|{label if self.rows[at] else _loosened(label)}")

    def group(self, at: int) -> str:
        """The group a control is in, as `View.chosen` names groups."""
        place = self.places[at]
        # A sidebar's button sits in the row that is chosen.
        in_row = place.rpartition("/")[2].partition("#")[0] == "AXRow:"
        return _digest(place.rpartition(":")[0] if in_row else f"{place}/{self.nodes[at].get('role')}")

    def label(self, at: int) -> str:
        return _label(self.nodes[at])

    def at(self, mark: str) -> int | None:
        """The one control ``mark`` names now."""
        found = [at for at, node in enumerate(self.nodes) if at and _label(node) and self.mark(at) == mark]
        return found[0] if len(found) == 1 else None

    def pressed(self, target: Mapping[str, JSONValue]) -> int | None:
        """The one control a receipt's ``target`` names in this look."""
        keys = ("role", "title", "description", "identifier")
        named = [target.get(key) or None for key in keys]
        found = [at for at, node in enumerate(self.nodes) if [node.get(key) or None for key in keys] == named]
        return found[0] if len(found) == 1 else None

    def is_way(self, at: int) -> bool:
        """Whether the control is of a kind that can lead somewhere: a button,
        a link, a tab or a sidebar's row, and no row of data or non-tab list
        item, whose label is a message, card or person's name."""
        node = self.nodes[at]
        role = node.get("role")
        place = self.places[at]
        is_tab = any(f"/{tabs}:" in place for tabs in _TABS) or node.get("subrole") == "AXTabButton"
        if "/AXList:" in place and not is_tab:
            return False
        if role == "AXRadioButton":
            return is_tab
        return role in _WAYS and (not self.rows[at] or ("/AXOutline:" in place and "/AXTable:" not in place))


def _differ(one: frozenset[str], other: frozenset[str]) -> float:
    every = one | other
    return len(one ^ other) / len(every) if every else 0.0


def moved_groups(before: View, after: View, name: str | None = None) -> set[str]:
    """The groups whose chosen one changed between two looks, to ``name`` when given."""
    return {
        group for group, now in after.chosen.items()
        if before.chosen.get(group) not in (None, now) and (name is None or _digest(name) == now)
    }


def _elsewhere(before: View | None, after: View) -> bool:
    """Whether a window shows another screen than ``before``, not the same one changed."""
    return (
        before is None or before.title != after.title or before.chosen != after.chosen
        or _differ(before.marks, after.marks) >= _ELSEWHERE
    )


def _words(label: str) -> set[str]:
    return set(re.findall(r"[^\W\d_]+", label.casefold()))


def _is_deed(word: str) -> bool:
    """Whether `word` (or its `-s`/`-ed`/`-ing` verb stem) names a mutating action."""
    if word in _DEEDS:
        return True
    candidates: list[str] = []
    if word.endswith("ies") and len(word) > 4:
        candidates.append(word[:-3] + "y")
    if word.endswith("es") and len(word) > 3:
        candidates.append(word[:-2])
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        candidates.append(word[:-1])
    if word.endswith("ied") and len(word) > 4:
        candidates.append(word[:-3] + "y")
    if word.endswith("ed") and len(word) > 3:
        candidates.extend((word[:-2], word[:-1]))
        if len(word) >= 5 and word[-3] == word[-4]:
            candidates.append(word[:-3])
    if word.endswith("ing") and len(word) > 4:
        candidates.extend((word[:-3], word[:-3] + "e"))
        if len(word) >= 6 and word[-4] == word[-5]:
            candidates.append(word[:-4])
    return any(stem in _DEEDS for stem in candidates)


def leads(before: View, after: View, label: str) -> str | None:
    """How ``label``'s press shows that all it did was go somewhere: ``named``
    when the screen now says its name and did not before; ``chosen`` when it is
    now the chosen one of a group and the screen changed with it, as a tab's
    does and an option's does not; ``opened`` when it ends in dots, which on a
    Mac says it asks before it does anything, and another window opened.
    None for everything else, and for a label with a word that does something:
    no list of such words is whole, so none of the three rests on that alone."""
    words, name = _words(label), said(label)
    if not words or any(_is_deed(word) for word in words):
        return None
    moved = before.title != after.title or before.window_id != after.window_id
    if moved_groups(before, after, name) and (moved or _differ(before.marks, after.marks) >= _ELSEWHERE):
        return "chosen"
    if name in after.names - before.names:
        return "named"
    return "opened" if before.window_id != after.window_id and label.rstrip().endswith(("…", "...")) else None


@dataclass
class Screen:
    id: int
    title: str
    chosen: dict[str, str]
    marks: frozenset[str]
    names: list[str] = field(default_factory=list)

    def shown(self) -> str:
        return self.names[0] if self.names else ""


@dataclass
class Hop:
    """One step to a screen: press the control `Look.mark` gives as ``what``,
    choose the menu item at that path, or open that link."""

    verb: str
    what: str
    label: str
    # The screen it leads to; a link the app lists has none until it was opened.
    to: int | None
    # Screens it was pressed on.
    sources: list[int] = field(default_factory=list)
    # Times in a row its control was not there.
    failed: int = 0
    # The group its control is in, as `Look.group` gives it.
    group: str = ""
    # How this step was recognized: chosen, opened, named, link, or menu.
    how: str = ""
    # Whether this step lives in structural navigation (chosen, menu, link, or toolbar/tabs/outline).
    structural: bool = False

    def __post_init__(self) -> None:
        if self.verb not in _VERBS:
            raise ValueError(f"no step is a {self.verb!r}")
        if not self.how and self.verb in ("link", "menu"):
            self.how = self.verb
        if self.how in ("chosen", "menu", "link") or self.verb in ("menu", "link"):
            self.structural = True

    @property
    def is_structural(self) -> bool:
        return self.structural or self.how in ("chosen", "menu", "link") or self.verb in ("menu", "link")

    def told(self) -> str:
        return f"{'open' if self.verb == 'link' else self.verb} {json.dumps(self.label, ensure_ascii=False)}"


class Map:
    """One app's screens and the steps between them."""

    def __init__(self, saved: Mapping[str, JSONValue] | None = None) -> None:
        saved = saved or {}
        self.groups: set[str] = set(saved.get("groups") or ())
        self.screens: dict[int, Screen] = {
            int(each["id"]): Screen(int(each["id"]), each["title"], dict(each["chosen"]), frozenset(each["marks"]), list(each["names"]))
            for each in saved.get("screens") or ()
        }
        self.hops: list[Hop] = [Hop(**each) for each in saved.get("hops") or ()]
        for hop in self.hops:
            if not isinstance(hop.sources, list) or not {hop.to, *hop.sources} <= {None, *self.screens}:
                raise ValueError(f"a step goes to or from a screen the map does not keep: {hop.what}")

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "schema": _SCHEMA, "groups": sorted(self.groups),
            "screens": [
                {"id": each.id, "title": each.title, "chosen": each.chosen, "marks": sorted(each.marks), "names": each.names}
                for each in self.screens.values()
            ],
            "hops": [vars(each) for each in self.hops],
        }

    # --- recognizing ----------------------------------------------------

    def same(self, view: View, screen: Screen) -> bool:
        """Whether ``view`` is a look at ``screen``: the same window, the same
        choice in every group known to lead somewhere, and much the same
        controls. Rows, counts and settings may differ."""
        if not self._placed(view, screen):
            return False
        if _differ(view.marks, screen.marks) <= _CLOSE:
            return True
        beside = [each.marks for each in self.screens.values() if each.title == screen.title]
        counts = Counter(mark for marks in beside for mark in marks)
        shared = {mark for mark, count in counts.items() if count > max(1, len(beside) / 2)}
        return _differ(view.marks - shared, screen.marks - shared) <= _LOOSE

    def _placed(self, view: View, screen: Screen) -> bool:
        return view.title == screen.title and all(
            view.chosen.get(group) == screen.chosen.get(group) for group in self.groups
        )

    def find(self, view: View, *, by_name: bool = True) -> Screen | None:
        """The screen ``view`` shows. ``by_name`` also takes one rebuilt since, or
        first seen before it was drawn whole, by a title or heading of its name."""
        alike = [screen for screen in self.screens.values() if self.same(view, screen)] or [
            screen for screen in self.screens.values()
            if by_name and screen.names and said(screen.shown()) in view.names and self._placed(view, screen)
        ]
        return min(alike, key=lambda screen: _differ(view.marks, screen.marks), default=None)

    def note(self, view: View, name: str | None = None, *, loosely: bool = False) -> Screen:
        """The screen ``view`` shows, made or brought up to date. ``loosely``
        when ``name`` is what opened it and may be no name of its own, as
        "Settings…" opens the page shown last."""
        screen = self.find(view)
        if screen is None:
            screen = Screen(max(self.screens, default=0) + 1, view.title, {}, frozenset())
            self.screens[screen.id] = screen
        screen.chosen, screen.marks = dict(view.chosen), view.marks
        if name and said(name) not in map(said, screen.names):
            screen.names.insert(len(screen.names) if loosely else 0, name.strip().rstrip("….").strip())
        return screen

    # --- learning -------------------------------------------------------

    def _tell_apart(self, link: str, view: View) -> None:
        """Two of an app's links lead to two screens. When ``view``, where
        ``link`` led, would be taken for another's, the groups in which they
        chose differently are what tells this app's screens apart."""
        screen = self.find(view)
        if screen is not None and any(
            hop.verb == "link" and hop.what != link and hop.to == screen.id for hop in self.hops
        ):
            self.groups |= {
                group for group, now in view.chosen.items() if screen.chosen.get(group) not in (None, now)
            }

    def knows(self, before: Look, verb: str, what: str | int, after: Look) -> bool:
        """Whether this very step is kept already, from the screen it was taken on."""
        key = before.mark(what) if verb in ("press", "click") else str(what)
        source, goal = self.find(before.view), self.find(after.view)
        return source is not None and goal is not None and any(
            (hop.verb, hop.what, hop.to, hop.failed) == (verb, key, goal.id, 0) and source.id in hop.sources for hop in self.hops
        )

    def learn(self, before: Look, verb: str, what: str | int, label: str, after: Look, *, sure: bool = True) -> bool:
        """Keep one step an agent took, when it only led somewhere. ``sure``
        is False for a step inside a batch, whose window may still have been
        changing from the one before it."""
        if before.view.passing or after.view.passing:
            return False
        if verb in ("press", "click") and (not before.is_way(what) or before.at(before.mark(what)) != what):
            return False
        # An app's own link to a screen does nothing but go there.
        how = "link" if verb == "link" else leads(before.view, after.view, label)
        if how is None or (how == "opened" and not sure):
            return False
        hop_how = "menu" if verb == "menu" else how
        is_structural = (
            hop_how in ("chosen", "menu", "link")
            or (verb in ("press", "click") and any(f"/{kind}:" in before.places[what] for kind in _STRUCTURAL))
        )
        self.groups |= moved_groups(before.view, after.view, None if verb == "link" else said(label))
        key = before.mark(what) if verb in ("press", "click") else str(what)
        if verb == "link":
            self._tell_apart(key, after.view)
        source = self.note(before.view)
        goal = self.note(after.view, label, loosely=how == "opened")
        if goal is source:
            return False
        for hop in self.hops:
            if (hop.verb, hop.what) == (verb, key):
                if hop.to != goal.id:
                    hop.to, hop.sources = goal.id, []
                hop.failed = 0
                hop.how = hop_how
                hop.structural = hop.structural or is_structural
                if source.id not in hop.sources:
                    hop.sources.append(source.id)
                return True
        self.hops.append(
            Hop(
                verb, key, label, goal.id, [source.id],
                group=before.group(what) if verb in ("press", "click") else "",
                how=hop_how, structural=is_structural,
            )
        )
        return True

    def arrived(self, hop: Hop, before: Look, after: Look) -> None:
        """Note that ``hop`` led to the screen ``after`` shows, as that screen looks now."""
        if hop.verb == "link":
            # All that a link changes in the window it opens its screen in is where it is.
            self.groups |= moved_groups(before.view, after.view)
            self._tell_apart(hop.what, after.view)
        mine = next((each for each in self.hops if (each.verb, each.what) == (hop.verb, hop.what)), None)
        if mine is not None:
            screen = self.screens.get(hop.to) if hop.to is not None else None
            mine.to, mine.failed = self.note(after.view, screen.shown() if screen else hop.label.rpartition(" > ")[2]).id, 0

    def failed(self, hop: Hop) -> None:
        """Note that ``hop``'s control was not there; twice running, forget it:
        the agent that finds another way teaches that one."""
        hop.failed += 1
        if hop.failed >= 2 and hop.verb != "link":
            self.hops.remove(hop)

    def merge_links(self, listed: Sequence[Mapping[str, str]]) -> None:
        """The screens the app itself lists, as steps that work from anywhere."""
        links = {each["link"]: each for each in listed}
        self.hops = [hop for hop in self.hops if hop.verb != "link" or hop.what in links]
        known = {hop.what: hop for hop in self.hops if hop.verb == "link"}
        for link, each in links.items():
            label = f"{each['in']} > {each['name']}" if each.get("in") else each["name"]
            if link in known:
                known[link].label = label
            else:
                self.hops.append(Hop("link", link, label, None, how="link", structural=True))

    # --- finding the way --------------------------------------------------

    def listing(self) -> list[str]:
        """Every screen there is a way to, as an agent can name it."""
        links = [hop.label for hop in self.hops if hop.verb == "link"]
        led = {hop.to for hop in self.hops if hop.verb != "link"} - {hop.to for hop in self.hops if hop.verb == "link"}
        return sorted({*links, *(self.name(self.screens[each]) for each in led)} - {""})

    def structural_listing(self) -> list[str]:
        """Screens reached via structural navigation (`chosen`, `menu`, `link`,
        or `AXToolbar`/`AXTabGroup`/`AXOutline`), excluding heuristic `named`
        content buttons."""
        links = [hop.label for hop in self.hops if hop.verb == "link"]
        led = {
            hop.to for hop in self.hops if hop.verb != "link" and hop.to is not None and hop.is_structural
        } - {hop.to for hop in self.hops if hop.verb == "link"}
        return sorted({*links, *(self.name(self.screens[each]) for each in led if each in self.screens)} - {""})

    def name(self, screen: Screen) -> str:
        """What `listing` calls ``screen``: its name, after that of a screen it is
        reached from or with a number when another screen has it too."""
        name = screen.shown()
        if not name:
            return ""
        alike = [each.id for each in self.screens.values() if each.shown() == name]
        full = {each: self._full(self.screens[each]) for each in alike}
        if len(alike) == 1:
            return name
        if list(full.values()).count(full[screen.id]) == 1:
            return full[screen.id]
        return f"{name} ({sorted(alike).index(screen.id) + 1})"

    def _full(self, screen: Screen) -> str:
        sources = [self.screens[each].shown() for hop in self.hops if hop.to == screen.id for each in hop.sources]
        return " > ".join([*[each for each in sources if each][:1], screen.shown()])

    def goals(self, wanted: str) -> list[Hop | Screen]:
        """What ``wanted`` names: by its whole name first, then by a part of
        it, then by its words. Several mean it names none."""
        every: list[tuple[list[str], Hop | Screen]] = []
        linked = set()
        for hop in self.hops:
            if hop.verb == "link":
                linked.add(hop.to)
                inside, _, name = hop.label.rpartition(" > ")
                every.append(([hop.label] if inside else [name], hop))
        led = {hop.to for hop in self.hops if hop.verb != "link"}
        every += [
            ([*screen.names, self._full(screen)], screen)
            for screen in self.screens.values() if screen.id in led - linked
        ]
        name = said(wanted)
        words = _words(name)
        exact = [goal for _, goal in every if isinstance(goal, Screen) and said(self.name(goal)) == name]
        if len(exact) == 1 and self.name(exact[0]) != exact[0].shown():
            return exact
        tests = (
            lambda names: name in map(said, names),
            lambda names: any(said(each).endswith(f"> {name}") for each in names),
            lambda names: any(name in said(each) for each in names),
            lambda names: any(words <= _words(each) for each in names) if words else False,
        )
        for test in tests:
            if found := [goal for names, goal in every if test(names)]:
                return found
        return []

    def _open_on(self, hop: Hop, screen: Screen) -> bool:
        """Whether ``screen`` has what ``hop`` presses: it was there when last
        seen, or belongs to a sidebar or tab row that shows there."""
        return (
            hop.verb in ("menu", "link") or hop.what in screen.marks or screen.id in hop.sources
            or (hop.group in self.groups and hop.group in screen.chosen)
        )

    def way(self, here: Look, goal: Screen, hops: Sequence[Hop] | None = None) -> list[Hop] | None:
        """The fewest steps from the look ``here`` to ``goal``, of ``hops`` or all."""
        now = self.find(here.view, by_name=False)
        if now is goal:
            return []
        # One that failed last time is tried after those that did not.
        every = sorted((hop for hop in (self.hops if hops is None else hops) if hop.to is not None), key=lambda each: each.failed)
        queue: deque[tuple[Screen | None, list[Hop]]] = deque([(None, [])])
        seen = {now.id if now else None}
        while queue:
            at, path = queue.popleft()
            for hop in every:
                if hop.to in seen:
                    continue
                if at is None and hop.verb in ("press", "click"):
                    # What shows now can be asked directly.
                    if here.at(hop.what) is None:
                        continue
                elif at is not None and not self._open_on(hop, at):
                    continue
                if hop.to == goal.id:
                    return [*path, hop]
                seen.add(hop.to)
                queue.append((self.screens[hop.to], [*path, hop]))
        return None


# --- files --------------------------------------------------------------


def family(bundle_id: str, executable: str | None) -> str:
    """The name a map is kept under: one for every build of an app, whose test
    copies often run under a bundle id of their own."""
    stem = ".".join(bundle_id.split(".")[:3]).casefold()
    return re.sub(r"[^A-Za-z0-9._-]", "_", f"{stem}-{executable or 'app'}")


def private(bundle_id: str, info: Mapping[str, object]) -> bool:
    """Whether an app gets no map: one that keeps passwords, and a browser,
    whose screens are the pages a person reads."""
    from .macos import _SECRET_KEEPERS

    schemes = {
        str(scheme).casefold() for kind in info.get("CFBundleURLTypes") or () if isinstance(kind, Mapping)
        for scheme in kind.get("CFBundleURLSchemes") or ()
    }
    return bundle_id in _SECRET_KEEPERS or bundle_id.casefold().startswith(_PRIVATE) or "https" in schemes


def _path(name: str) -> Path:
    return config_dir() / "maps" / f"{name}.json"


def load(name: str) -> Map:
    """The map kept under ``name``. One that does not read is begun again: it
    holds nothing that using the app does not teach."""
    try:
        saved = json.loads(_path(name).read_text())
        return Map(saved) if saved["schema"] == _SCHEMA else Map()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return Map()


def _newer(path: Path) -> bool:
    """Whether a later harness wrote the map, which this one must leave alone."""
    try:
        return int(json.loads(path.read_text())["schema"]) > _SCHEMA
    except (OSError, ValueError, KeyError, TypeError):
        return False


@contextmanager
def opened(name: str) -> Iterator[Map]:
    """An app's map, held against other agents until the block ends, then
    saved when it changed."""
    path = _path(name)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        held = load(name)
        was = json.dumps(held.to_json())
        yield held
        text = json.dumps(held.to_json(), ensure_ascii=False)
        if json.dumps(held.to_json()) != was and not _newer(path):
            with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, suffix=".tmp") as handle:
                handle.write(text)
            os.replace(handle.name, path)
    finally:
        os.close(lock)


@dataclass(frozen=True)
class Listed:
    """What an app's bundle says of itself in ``screens.json``: its screens, and
    the launch arguments that start it in one look, such as dark."""

    screens: tuple[Mapping[str, str], ...] = ()
    looks: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    @classmethod
    def of(cls, bundle: str | None) -> Listed:
        if bundle is None:
            return cls()
        try:
            found = json.loads((Path(bundle) / "Contents/Resources/screens.json").read_text())
            return cls(
                tuple(
                    {"name": str(each["name"]), "link": str(each["link"]), "in": str(each.get("in") or "")}
                    for each in found["screens"]
                ),
                {str(name): tuple(map(str, arguments)) for name, arguments in (found.get("looks") or {}).items()},
            )
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise MacOSError(
                f"{bundle} lists its screens in a file that does not read: {type(exc).__name__}: {exc}",
                code=ErrorCode.BAD_REQUEST,
            ) from exc


# --- going there --------------------------------------------------------

# How long a screen may take to show after the step that leads to it.
_ARRIVES = 10.0
_REST = 0.1
# How long a window that shows none of what was expected must hold still to count
# as having shown something else, and not as still being drawn.
_SETTLED = 0.6
# How long a screen a step was just learned for may take to be drawn whole.
_DRAWN = 2.0


@dataclass(frozen=True)
class Arrival:
    """Where `Guide.go` ended: ``ok`` when the screen asked for shows, else
    ``why`` not, in the window ``window_id``."""

    ok: bool
    name: str
    steps: tuple[str, ...]
    seconds: float
    window_id: int | None
    why: str = ""


class Guide:
    """The map of one running app, for one agent's `MacOS`."""

    def __init__(self, mac: MacOS, app: str | int) -> None:
        about = mac.status(app)["app"]
        self.mac = mac
        self.pid = int(about["pid"])
        self.path = about["path"]
        self.app_name = about["name"]
        self.bundle = str(about["bundle_id"])
        info = mac._bundle_info(self.path)
        self.known = isinstance(about["bundle_id"], str) and not private(self.bundle, info)
        self.family = family(self.bundle, info.get("CFBundleExecutable")) if self.known else ""

    @cached_property
    def listed(self) -> Listed:
        return Listed.of(self.path) if self.known else Listed()

    def names(self) -> list[str]:
        """The screens `go` can reach, as an agent names them."""
        return self._current().listing() if self.known else []

    def tour_names(self) -> list[str]:
        """Structural navigation screens safe for an unparameterized `mac_tour`."""
        return self._current().structural_listing() if self.known else []

    def _current(self) -> Map:
        held = load(self.family)
        held.merge_links(self.listed.screens)
        return held

    # --- learning -------------------------------------------------------

    def learn(self, before: AppState, receipt: Mapping[str, JSONValue], after: AppState, *, sure: bool = True) -> None:
        """Keep the step a finished action's ``receipt`` names, when all it did
        was show another screen. ``sure`` is False inside a batch, where the
        next step has already changed what a second look would show."""
        target = receipt.get("target")
        if not self.known or receipt.get("outcome") != "done" or not isinstance(target, Mapping):
            return
        verb = {"press": "press", "click": "click", "menu": "menu", "menu_search": "menu"}.get(str(receipt.get("op")))
        if verb is None or (before.window_id == after.window_id and dict(before.lines) == dict(after.lines)):
            return
        request = receipt.get("request")
        if verb == "click" and isinstance(request, Mapping) and (
            request.get("button") not in (None, "left") or request.get("clicks") not in (None, 1) or request.get("modifiers")
        ):
            return
        first, last = Look.of(before), Look.of(after)
        if verb == "menu":
            what: str | int | None = str(target.get("path") or "") or None
            label = str(what or "").rpartition(" > ")[2]
        else:
            what = first.pressed(target)
            label = "" if what is None else first.label(what)
        if what is None or not label:
            return
        # Most actions lead nowhere, and most that do are known: only a new one is
        # worth a second look and a write.
        if leads(first.view, last.view, label) is None or load(self.family).knows(first, verb, what, last):
            return
        if sure:
            last = self._still(after, last)
        with opened(self.family) as held:
            held.learn(first, verb, what, label, last, sure=sure)

    def _still(self, state: AppState, look: Look) -> Look:
        """The window once two reads of it agree on all but its words: a page's
        title often shows before the page does."""
        end = time.monotonic() + _DRAWN
        while time.monotonic() < end:
            time.sleep(_REST)
            try:
                now = Look.of(self.mac.state(self.pid, window_id=state.window_id))
            except MacOSError:
                break
            same = (now.view.title, now.view.chosen, now.view.marks) == (look.view.title, look.view.chosen, look.view.marks)
            look = now
            if same:
                break
        return look

    # --- going ------------------------------------------------------------

    def _windows(self) -> Iterator[Look]:
        """The app's windows as they read now, the focused one first; none
        when all are closed, which its own links still open."""
        shown = [each for each in self.mac.windows(self.pid) if each["on_screen"] and each["layer"] == 0]
        if not shown:
            return
        first = Look.of(self.mac.state(self.pid))
        yield first
        for window in shown:
            if window["window_id"] != first.view.window_id:
                try:
                    yield Look.of(self.mac.state(self.pid, window_id=window["window_id"]))
                except MacOSError:
                    continue

    def _seen(self) -> list[Look]:
        """`_windows`, or none when a read failed: a window opening or closing
        after a step does that, and the step was sent."""
        try:
            return list(self._windows())
        except MacOSError:
            return []

    def _send(self, hop: Hop, window_id: int | None, sent: list[str]) -> None:
        do = self.mac.do
        if hop.verb == "link":
            front = self.mac._frontmost_app()
            self.mac._require_agents_app(self.pid, "opening its link")
            sent.append(hop.told())
            took = self.mac._open_documents(self.pid, [hop.what], timeout=_ARRIVES)
            self.mac._guard_focus(front, self.pid, "opening its link")
            if took != self.pid:
                raise MacOSError(f"Launch Services gave the link to pid {took}, not {self.pid}", code=ErrorCode.UNSUPPORTED_OP)
        elif hop.verb == "menu":
            sent.append(hop.told())
            do.menu(hop.what, app=self.pid)
        else:
            # Each read numbers the elements anew, so the control comes from one made now.
            look = Look.of(self.mac.state(self.pid, window_id=window_id))
            at = look.at(hop.what)
            if at is None:
                raise _Gone(f"No one control here is {hop.label!r} any more", code=ErrorCode.ELEMENT_UNKNOWN)
            sent.append(hop.told())
            getattr(do, hop.verb)(element=self.mac._match(look.nodes[at], self.pid, window_id), app=self.pid)

    def _links_work(self) -> bool:
        """Whether a link reaches this very app: Launch Services picks among
        copies that share a bundle id by itself."""
        try:
            self.mac._require_agents_app(self.pid, "opening its link")
        except MacOSError:
            return False
        return sum(str(app.bundleIdentifier()) == self.bundle for app in self.mac._running_applications()) <= 1

    def _landed(self, held: Map, hop: Hop, was: Mapping[int | None, View], end: float, changes: AppChanges) -> tuple[Look | None, bool]:
        """The window ``hop`` changed, and whether it shows where ``hop`` leads:
        it looks as that screen did, or newly says its name. Another screen
        counts once it holds still; no window when none changed."""
        screen = held.screens.get(hop.to) if hop.to is not None else None
        name = said((screen and screen.shown()) or hop.label.rpartition(" > ")[2])
        # Two listed screens may share a name, as a page and its settings do: then
        # a window that says it already may be the other one's.
        shared = sum(said(each["name"]) == name for each in self.listed.screens) > 1
        soon = time.monotonic() + _SETTLED
        still: tuple[View, float] | None = None
        says: Look | None = None
        while True:
            changed = None
            for look in self._seen():
                view, before = look.view, was.get(look.view.window_id)
                if screen is not None and held.same(view, screen):
                    return look, True
                if not view.passing and view.says(name):
                    if before is None or not before.says(name):
                        return look, True
                    says = says or look
                if before is None or (before.title, before.chosen, before.marks) != (view.title, view.chosen, view.marks):
                    changed = changed or look
            now = time.monotonic()
            if changed is None:
                still = None
            elif still is None or still[0] != changed.view:
                still = (changed.view, now)
            elif now - still[1] >= _SETTLED:
                return changed, False
            if now >= end or (changed is None and says is not None and not shared and now >= soon):
                # It said the name all along: the screen was shown already.
                return (changed, False) if changed is not None else (says, says is not None)
            changes.rest(_REST, at_least=0.0)

    def go(self, wanted: str, *, timeout: float = _ARRIVES) -> Arrival:
        """Show the screen ``wanted`` names, by the fewest known steps, each
        checked. A step that shows another known screen goes on from there; one
        that shows anything else stops it there."""
        began = time.monotonic()
        end = began + timeout
        held = self._current() if self.known else Map()
        goals = held.goals(wanted)
        if len(goals) != 1:
            said_so = f"{len(goals)} screens are called {wanted!r}" if goals else f"No known screen is called {wanted!r}"
            raise MacOSError(
                f"{said_so}. Nothing was sent. {self.app_name} has: {', '.join(held.listing()) or 'none known yet'}",
                code=ErrorCode.BAD_REQUEST,
            )
        goal = goals[0]
        name = goal.label if isinstance(goal, Hop) else held.name(goal)
        links = self._links_work()
        sent: list[str] = []
        tried: set[tuple[str, str]] = set()

        def ended(ok: bool, window: int | None, why: str = "") -> Arrival:
            return Arrival(ok, name, tuple(sent), time.monotonic() - began, window, why)

        while True:
            windows = self._seen() if sent else list(self._windows())
            while sent and not windows and time.monotonic() < end:
                time.sleep(_REST)
                windows = self._seen()
            screen = held.screens.get(goal.to) if isinstance(goal, Hop) else held.screens.get(goal.id)
            hops = [hop for hop in held.hops if (links or hop.verb != "link") and (hop.verb, hop.what) not in tried]
            plans: list[tuple[list[Hop], Look]] = []
            was: dict[int | None, View] = {}
            for look in windows:
                if look.view.passing:
                    return ended(False, look.view.window_id, "a menu, sheet or dialog is open, and answering it is up to you")
                was[look.view.window_id] = look.view
                path = held.way(look, screen, hops) if screen is not None else None
                if path == []:
                    return ended(True, look.view.window_id)
                if path is None and isinstance(goal, Hop) and goal in hops:
                    path = [goal]
                if path is not None:
                    plans.append((path, look))
            if not was and isinstance(goal, Hop) and goal in hops:
                plans.append(([goal], Look(())))
            if not plans:
                window = next(iter(was), None)
                why = "no known way leads there from here. Go there by hand once and the way is kept"
                return ended(False, window, f"{sent[-1]} leads elsewhere now, and {why}" if sent else why)
            path, before = min(plans, key=lambda plan: len(plan[0]))
            hop = path[0]
            tried.add((hop.verb, hop.what))
            with AppChanges(_REST) as changes:
                changes.follow(self.pid)
                try:
                    self._send(hop, before.view.window_id, sent)
                except _Gone as exc:
                    self._missed(hop)
                    return ended(False, before.view.window_id, str(exc))
                except MacOSError as exc:
                    return ended(False, before.view.window_id, str(exc))
                look, there = self._landed(held, hop, was, end, changes)
            last = len(path) == 1
            if look is None:
                return ended(False, before.view.window_id, f"{hop.told()} changed nothing in {timeout:g}s")
            known = held.find(look.view, by_name=False)
            unnamed = (
                not there and last and hop.verb == "link" and known in (None, screen) and not self._other_listed(look.view, hop)
                and _elsewhere(was.get(look.view.window_id), look.view)
            )
            if there or unnamed:
                with opened(self.family) as saved:
                    saved.merge_links(self.listed.screens)
                    saved.arrived(hop, before, look)
                if last:
                    note = "the page does not say that name, so check that it is the one" if unnamed else ""
                    return ended(True, look.view.window_id, note)
            elif known in (None, held.find(before.view, by_name=False)):
                # It may still be loading, behind the page it was sent from too, so the way is kept.
                return ended(False, look.view.window_id, f"{hop.told()} did not show it, or not yet")
            elif hop.verb != "link":
                # It leads there now, as a button that opens the page shown last does.
                with opened(self.family) as saved:
                    for each in saved.hops:
                        if (each.verb, each.what) == (hop.verb, hop.what) and known.id in saved.screens:
                            each.to, each.failed = known.id, 0
            held = self._current()
            goal = next((each for each in held.hops if isinstance(goal, Hop) and (each.verb, each.what) == (goal.verb, goal.what)), goal)

    def _other_listed(self, view: View, hop: Hop) -> bool:
        """Whether a window's title or heading is the name of another screen the app lists."""
        names = {said(each["name"]) for each in self.listed.screens if each["link"] != hop.what}
        return bool(names & view.names)

    def _missed(self, hop: Hop) -> None:
        with opened(self.family) as held:
            for each in held.hops:
                if (each.verb, each.what) == (hop.verb, hop.what):
                    held.failed(each)
                    return


class _Gone(MacOSError):
    """A step's control is not there: the map is out of date."""
