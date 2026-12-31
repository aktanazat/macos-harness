"""`mac.state` ids across runs: a later run's look at the same window
names each control by the id an earlier run printed, even after its label
changed in place, its diff lists only the controls whose text changed, no
id names controls in two windows, and an id whose line the agent has not
seen as it is now, or a newer read found changed, is refused rather than
handed to another control."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from macos_harness.errors import ErrorCode
from macos_harness.macos import MacOS, MacOSError, _TreeSnapshot
from macos_harness.state import (
    AppState,
    Line,
    Memory,
    Read,
    Reads,
    build_lines,
    diff,
    field_key,
    project,
)

_WINDOW = {"x": 0.0, "y": 0.0, "width": 230.0, "height": 400.0}


def _calculator(shown: str, title: str, clear: str = "All Clear", last: str | None = None) -> list[dict[str, object]]:
    """Calculator's keypad window as `_snapshot_tree` walks it. The app
    writes the shown number into the result's identifier too, calls its
    clear button Clear while a number is typed, and after = shows the last
    expression in a scroll area of its own above the result's."""
    nodes: list[dict[str, object]] = [{"depth": 0, "role": "AXWindow", "title": title}]
    if last is not None:
        nodes += [
            {"depth": 1, "role": "AXScrollArea", "identifier": "StandardResultView"},
            {"depth": 2, "role": "AXStaticText", "description": "Last Expression", "value": last},
        ]
    nodes += [
        {"depth": 1, "role": "AXScrollArea", "identifier": f"StandardInputView;value:{shown}"},
        {"depth": 2, "role": "AXStaticText", "description": "Edit field", "value": shown},
        {"depth": 1, "role": "AXButton", "description": clear},
        {"depth": 1, "role": "AXButton", "description": "7"},
        {"depth": 1, "role": "AXButton", "description": "Equals"},
    ]
    return [{"element_index": index, **node} for index, node in enumerate(nodes)]


def _files(*names: str) -> list[dict[str, object]]:
    """A list of unlabeled rows, each holding a file name, as Finder's."""
    nodes: list[dict[str, object]] = [{"element_index": 0, "depth": 0, "role": "AXWindow"}]
    for name in names:
        nodes.append({"element_index": len(nodes), "depth": 1, "role": "AXRow"})
        nodes.append({"element_index": len(nodes), "depth": 2, "role": "AXTextField", "value": name})
    return nodes


_ON = {"x": 0.0, "y": 50.0, "width": 50.0, "height": 20.0}
_OFF = {"x": 0.0, "y": -100.0, "width": 50.0, "height": 20.0}


def _toolbar(*buttons: str, outside: str = "") -> list[dict[str, object]]:
    """A window's toolbar of buttons; the one named ``outside`` lies above
    the window, scrolled out of it."""
    nodes: list[dict[str, object]] = [{"depth": 0, "role": "AXWindow", "title": "Mail"}, {"depth": 1, "role": "AXToolbar"}]
    nodes += [
        {"depth": 2, "role": "AXButton", "description": label, "frame": _OFF if label == outside else _ON}
        for label in buttons
    ]
    return [{"element_index": index, **node} for index, node in enumerate(nodes)]


def _look(tmp_path, nodes, window: str = "window") -> list[tuple[int, str]]:
    """A printed look, remembered as `MacOS.state` remembers it."""
    with Memory.locked(tmp_path, "agent", 4512, 1.5) as memory:
        held = memory.window(window)
        lines, offscreen, memory.next_id, slots = build_lines(nodes, held.ids, memory.next_id, _WINDOW, held.slots, window)
        look = [(line.id, line.render(), out) for line, out in zip(lines, offscreen, strict=True)]
        memory.remember(window, look, slots, {line.id: line.mark for line in lines})
    return [(element_id, text) for element_id, text, _ in look]


def test_a_later_run_diffs_a_changed_value_under_the_id_it_printed(tmp_path) -> None:
    first = _look(tmp_path, _calculator("42", "Calculator"))
    second = _look(tmp_path, _calculator("28", "Calculator — 28"))

    assert diff(first, second, set()) == (
        "Changes since your last look (~ changed, + added; diff=False prints the whole window):\n"
        '~[1] window "Calculator — 28"\n'
        '~  [2] staticText "Edit field" = "28"'
    )


def test_a_button_relabelled_in_place_keeps_its_id_both_ways(tmp_path) -> None:
    cleared = _look(tmp_path, _calculator("0", "Calculator"))
    typed = _look(tmp_path, _calculator("7", "Calculator", clear="Clear"))
    again = _look(tmp_path, _calculator("0", "Calculator"))

    assert diff(cleared, typed, set()) == (
        "Changes since your last look (~ changed, + added; diff=False prints the whole window):\n"
        '~  [2] staticText "Edit field" = "7"\n'
        '~  [3] button "Clear"'
    )
    assert diff(typed, again, set()) == (
        "Changes since your last look (~ changed, + added; diff=False prints the whole window):\n"
        '~  [2] staticText "Edit field" = "0"\n'
        '~  [3] button "All Clear"'
    )


def test_a_relabelled_button_keeps_its_id_in_the_next_look(tmp_path) -> None:
    _look(tmp_path, _toolbar("All Clear", "7"))
    typed = _look(tmp_path, _toolbar("Clear", "7"))

    assert _look(tmp_path, _toolbar("Clear", "7")) == typed


def test_a_relabelled_button_shown_beside_its_old_label_takes_its_own_id(tmp_path) -> None:
    _look(tmp_path, _toolbar("All Clear", "7"))
    _look(tmp_path, _toolbar("Clear", "7"))
    ids = [element_id for element_id, _ in _look(tmp_path, _toolbar("Clear", "All Clear"))]

    assert sorted(ids) == sorted(set(ids))


def test_a_new_control_in_the_place_of_one_that_moved_takes_a_new_id(tmp_path) -> None:
    cleared = _look(tmp_path, _calculator("0", "Calculator"))
    totalled = _look(tmp_path, _calculator("5", "Calculator", last="2 + 3"))

    assert diff(cleared, totalled, set()) == (
        "Changes since your last look (~ changed, + added; diff=False prints the whole window):\n"
        "Removed: [2]\n"
        '+  [6] staticText "Last Expression" = "2 + 3"\n'
        '+  [7] staticText "Edit field" = "5"'
    )


def _state(
    lines: list[tuple[int, str]], seen: list[tuple[int, str]], shows: set[int] | None = None,
    marks: dict[int, str] | None = None, known: dict[int, str] | None = None,
) -> AppState:
    """A read listing ``lines`` by an agent that last saw ``seen``: each by a
    control that names alone lead to, unless ``marks`` and ``known`` say else."""
    read = dict(lines)
    marks = dict.fromkeys(read, "!") if marks is None else marks
    return AppState(
        "", {element_id: {"element_index": element_id} for element_id, _ in lines}, complete=True,
        lines=read, seen=dict(seen), shows=read if shows is None else shows, on_show=None,
        owner=lambda _: None, latest=lambda: Read(read, marks, True), marks=marks,
        known=dict.fromkeys(dict(seen), "!") if known is None else known,
    )


def test_an_id_that_moved_to_another_row_is_refused_until_the_state_is_read(tmp_path) -> None:
    shown = _look(tmp_path, _files("Invoice.pdf", "Report.pdf"))
    report = next(element_id for element_id, line in shown if "Report.pdf" in line)
    state = _state(_look(tmp_path, _files("Alpha.pdf", "Invoice.pdf", "Report.pdf")), shown)

    with pytest.raises(MacOSError) as raised:
        state[report]
    assert raised.value.code == ErrorCode.ELEMENT_UNKNOWN
    assert raised.value.details["was"] == f'[{report}] textField = "Report.pdf"'

    str(state)
    assert state[report] == {"element_index": report}


@pytest.mark.parametrize(
    ("history", "seen"),
    [
        ([_toolbar("Archive", "Reply"), _toolbar("Delete", "Reply", outside="Delete")], "Archive"),
        (
            [_toolbar("Archive", "Reply"), _toolbar("Delete", "Reply"), _toolbar("Archive", "Reply", outside="Archive")],
            "Delete",
        ),
    ],
    ids=["replaced outside", "relabelled back outside"],
)
def test_an_id_never_takes_another_label_outside_the_window(tmp_path, history, seen) -> None:
    """A look lists no line outside the window, so an id that took another
    label there would press a control the agent never saw it name."""
    looks = [_look(tmp_path, nodes) for nodes in history]
    pressed = next(element_id for element_id, line in looks[-2] if f'"{seen}"' in line)
    state = _state(_look(tmp_path, history[-1]), looks[-1])

    with pytest.raises(KeyError, match="not in this window's state"):
        state[pressed]


def test_a_relabel_seen_in_one_window_lends_its_id_to_no_other(tmp_path) -> None:
    archive = next(element_id for element_id, line in _look(tmp_path, _toolbar("Archive", "Reply"), "100") if '"Archive"' in line)
    _look(tmp_path, _toolbar("Delete", "Reply"), "100")
    _look(tmp_path, _toolbar("Archive", "Reply"), "100")
    reopened = _state(_look(tmp_path, _toolbar("Delete", "Reply"), "101"), [])

    with pytest.raises(KeyError, match="not in this window's state"):
        reopened[archive]


def test_the_same_controls_in_two_windows_take_different_ids(tmp_path) -> None:
    """An id printed from one document window must not name the same
    button in another."""
    first = _look(tmp_path, _toolbar("Archive", "Reply"), "100")
    second = _look(tmp_path, _toolbar("Archive", "Reply"), "101")

    assert {element_id for element_id, _ in first} & {element_id for element_id, _ in second} == set()


@pytest.mark.parametrize("seen", [[(4, '[4] button "Forward"')], []], ids=["changed since seen", "never seen"])
def test_a_printed_query_vouches_only_for_the_lines_it_shows(seen) -> None:
    """A query print shows a few lines; an id it left out is checked
    against the agent's earlier looks as if nothing had been printed."""
    state = _state([(3, '[3] button "Archive"'), (4, '[4] button "Reply"')], seen, shows={3})

    str(state)

    assert state[3] == {"element_index": 3}
    with pytest.raises(MacOSError) as raised:
        state[4]
    assert raised.value.code == ErrorCode.ELEMENT_UNKNOWN


@pytest.mark.parametrize(
    ("seen", "now"),
    [
        ('[4] checkBox "Wi-Fi" = 0', '[4] checkBox "Wi-Fi" = 1'),
        ('[4] textField "To" = "ann"', '[4] textField "To" = "ann@example.com"'),
        ('[4] row "Inbox"', '[4] row "Inbox" (selected)'),
        ('[4] button "Send" (disabled)', '[4] button "Send"'),
        ('[4] button "Say \\"hi\\""', '[4] button "Say \\"hi\\"" (disabled)'),
    ],
    ids=["value", "text", "selection", "enabled", "quoted label"],
)
def test_a_labeled_control_whose_state_alone_changed_keeps_its_id(seen, now) -> None:
    """A checkbox the agent last saw off and now reads on was refused until
    the agent printed the window again, though its label proves it is the
    same control."""
    state = _state([(4, now)], [(4, seen)], shows=set())
    read_earlier = AppState(
        "", {4: {"element_index": 4}}, complete=True, lines={4: seen}, seen={4: seen}, shows={4},
        on_show=None, owner=lambda _: None, latest=lambda: Read({4: now}, {4: "!"}, True), marks={4: "!"}, known={4: "!"},
    )
    str(read_earlier)

    assert state[4] == {"element_index": 4}
    assert read_earlier[4] == {"element_index": 4}


@pytest.mark.parametrize(
    ("seen", "now"),
    [
        ('[4] textField = "Report.pdf"', '[4] textField = "Invoice.pdf"'),
        ('[4] button "Reply"', '[4] button "Forward"'),
        ('[4] button "Reply"', '[4] menuButton "Reply"'),
        ('[4] button "Save"', '[4] button "Save as"'),
    ],
    ids=["unlabeled", "label", "role", "longer label"],
)
def test_a_control_whose_role_or_label_changed_or_that_has_none_is_refused(seen, now) -> None:
    state = _state([(4, now)], [(4, seen)], shows=set())
    read_earlier = AppState(
        "", {4: {"element_index": 4}}, complete=True, lines={4: seen}, seen={4: seen}, shows={4},
        on_show=None, owner=lambda _: None, latest=lambda: Read({4: now}, {4: "!"}, True),
        marks={4: "!"}, known={4: "!"},
    )
    str(read_earlier)

    for picked in (state, read_earlier):
        with pytest.raises(MacOSError) as raised:
            picked[4]
        assert raised.value.code == ErrorCode.ELEMENT_UNKNOWN


def _inbox(*names: str, inside: int) -> list[dict[str, object]]:
    """Unlabeled rows of mail, the first ``inside`` of them inside the
    window and the rest scrolled out of it."""
    nodes: list[dict[str, object]] = [{"depth": 0, "role": "AXWindow", "title": "Inbox"}]
    for place, name in enumerate(names):
        frame = {**_ON, "y": 50.0 + 30 * place} if place < inside else _OFF
        nodes += [
            {"depth": 1, "role": "AXRow", "frame": frame},
            {"depth": 2, "role": "AXTextField", "value": name, "frame": frame},
        ]
    return nodes


class _Mail(MacOS):
    """`MacOS` over one app whose `state` reads ``trees`` (window to nodes,
    as `_snapshot_tree` walks them) where it would read the screen; unless
    ``numbered``, the window server numbers none of its windows."""

    def __init__(self, tmp_path: Path, trees: dict[int, list[dict[str, object]]], *, numbered: bool = True) -> None:
        super().__init__(agent_id="agent")
        self.trees = trees
        self.memory_dir = tmp_path
        self.numbered = numbered

    def _ensure_accessibility(self) -> None:
        return None

    def _resolve_app(self, query: str | int | None) -> tuple[None, dict[str, object]]:
        return None, {"pid": 4512, "name": "Mail"}

    def _state_window(self, pid: int, window_id: int | None) -> int | None:
        return window_id

    def _window_geometry(self, window: int) -> tuple[dict[str, float], bool]:
        return _WINDOW, False

    def _snapshot_tree(self, root: int, **_: object) -> _TreeSnapshot:
        nodes = [{**node, "element_index": self._remember_element(object())} for node in self.trees[root]]
        return _TreeSnapshot(nodes, node_cut=False, depth_cut=False, read_cut=False)

    def _memory_place(self, pid: int) -> tuple[Path, str | None, int, float]:
        return self.memory_dir, "agent", pid, 1.5

    def _ax_window_id(self, window: int) -> int | None:
        return window if self.numbered else None


def _id(text: str, label: str) -> int:
    return int(re.findall(rf"^ *\[(\d+)\] .*{re.escape(label)}", text, re.MULTILINE)[0])


def test_a_print_vouches_for_no_line_it_left_outside_the_window(tmp_path) -> None:
    """A row a query showed stays usable while its line holds; once a row
    inserted above hands its id to another, a whole print that lists the
    row only as outside the window refuses it, and so does the next run."""
    windows = {100: _inbox("Alice", "Bob", "Carol", "Dave", inside=2)}
    mac = _Mail(tmp_path, windows)
    dave = _id(str(mac.state("Mail", window_id=100, query="Dave")), '"Dave"')
    str(mac.state("Mail", window_id=100, diff=False))

    assert mac.state("Mail", window_id=100)[dave]["role"] == "AXTextField"

    windows[100] = _inbox("Eve", "Alice", "Bob", "Carol", "Dave", inside=2)
    whole = mac.state("Mail", window_id=100, diff=False)
    str(whole)

    for state in (whole, mac.state("Mail", window_id=100)):
        with pytest.raises(MacOSError, match='it was .*"Dave", now .*"Carol"'):
            state[dave]


def test_a_whole_look_shows_no_line_it_left_outside_the_window(tmp_path) -> None:
    """A whole print only counts the controls outside the window, so the
    agent has seen none of their lines."""
    _look(tmp_path, _toolbar("Archive", "Reply", outside="Reply"))

    with Memory.locked(tmp_path, "agent", 4512, 1.5) as memory:
        seen = memory.seen("window").values()

    assert [line for line in seen if '"Reply"' in line] == []
    assert [line for line in seen if '"Archive"' in line] != []


def test_a_state_read_earlier_refuses_an_id_a_newer_read_found_changed(tmp_path) -> None:
    windows = {100: _inbox("Alice", "Bob", inside=9)}
    mac = _Mail(tmp_path, windows)
    first = mac.state("Mail", window_id=100, diff=False)
    bob, inbox = _id(str(first), '"Bob"'), _id(str(first), 'window "Inbox"')

    windows[100] = _inbox("Eve", "Alice", "Bob", inside=9)
    mac.state("Mail", window_id=100)

    assert first[inbox]["role"] == "AXWindow"
    with pytest.raises(MacOSError, match="changed since this state was read") as raised:
        first[bob]
    assert raised.value.code == ErrorCode.ELEMENT_UNKNOWN


def test_two_windows_without_a_window_number_take_different_ids(tmp_path) -> None:
    windows = {
        number: [
            {"depth": 0, "role": "AXWindow", "subrole": "AXStandardWindow", "title": title},
            {"depth": 1, "role": "AXButton", "description": "Send"},
        ]
        for number, title in ((100, "Draft A"), (200, "Draft B"))
    }
    mac = _Mail(tmp_path, windows, numbered=False)
    send = _id(str(mac.state("Mail", window_id=100)), '"Send"')

    with pytest.raises(KeyError, match="not in this window's state"):
        mac.state("Mail", window_id=200)[send]


def test_a_long_value_prints_whole(tmp_path) -> None:
    """A value past 300 characters was cut in its line."""
    value = "v" * 400
    nodes = [
        {"element_index": 0, "depth": 0, "role": "AXWindow", "title": "Notes"},
        {"element_index": 1, "depth": 1, "role": "AXTextArea", "description": "Body", "value": value},
    ]

    look = _look(tmp_path, nodes)

    assert any(line.endswith(f'= "{value}"') for _, line in look)


def test_the_last_look_at_every_window_is_kept(tmp_path) -> None:
    """Only the last eight windows' looks were kept, so a ninth window's
    look made the first one's lines unseen again."""
    first = _look(tmp_path, _toolbar("Archive", "Reply 0"), window="window-0")
    for index in range(1, 9):
        _look(tmp_path, _toolbar("Archive", f"Reply {index}"), window=f"window-{index}")

    with Memory.locked(tmp_path, "agent", 4512, 1.5) as memory:
        seen = memory.seen("window-0")

    assert set(seen.values()) == {line for _, line in first}


def test_lines_glimpsed_in_every_window_are_kept(tmp_path) -> None:
    """Lines seen outside a whole look were kept for eight windows."""
    with Memory.locked(tmp_path, "agent", 4512, 1.5) as memory:
        for index in range(9):
            memory.glance(f"window-{index}", {1: f'[1] button "Reply {index}"'}, {1: "!"})

    with Memory.locked(tmp_path, "agent", 4512, 1.5) as memory:
        assert memory.seen("window-0") == {1: '[1] button "Reply 0"'}


def test_what_text_showed_in_every_window_is_kept(tmp_path) -> None:
    """What `mac.text` showed was kept for eight windows."""
    with Memory.locked(tmp_path, "agent", 4512, 1.5) as memory:
        for index in range(9):
            memory.remember_text(f"window-{index}", {"1": {"text": f"line {index}"}})

    with Memory.locked(tmp_path, "agent", 4512, 1.5) as memory:
        assert memory.window("window-0").texts == {"1": {"text": "line 0"}}


def test_every_id_survives_a_save(tmp_path) -> None:
    """Only the newest 20,000 ids survived a save, so the controls named
    first lost theirs."""
    look = _look(tmp_path, _toolbar(*(f"Button {index}" for index in range(20_001))))
    first = next(element_id for element_id, line in look if '"Button 0"' in line)

    with Memory.locked(tmp_path, "agent", 4512, 1.5) as memory:
        assert first in memory.window("window").ids.values()


def test_a_read_still_sees_its_windows_newest_read_after_many_windows() -> None:
    """Reads were kept for the last eight windows, so an earlier state of
    a window read again took its own stale read for the newest."""
    reads = Reads()
    first = reads.latest((4512, "window-0"), Read({1: "old"}, {}, True))
    reads.latest((4512, "window-0"), Read({1: "new"}, {}, True))
    for index in range(1, 9):
        reads.latest((4512, f"window-{index}"), Read({1: "other"}, {}, True))

    assert first().lines == {1: "new"}


def _count_reads(monkeypatch) -> list[tuple[Path, int]]:
    """Every file `Path.read_text` reads from now on, with its length."""
    reads: list[tuple[Path, int]] = []
    read_text = Path.read_text

    def counted(path: Path, *args: object, **kwargs: object) -> str:
        text = read_text(path, *args, **kwargs)
        reads.append((path, len(text)))
        return text

    monkeypatch.setattr(Path, "read_text", counted)
    return reads


def test_a_look_reads_only_its_own_window_however_many_were_seen(tmp_path, monkeypatch) -> None:
    """Each look read the whole memory, every window the agent had seen, so
    every call slowed as an agent saw more windows."""
    windows = {number: _inbox(f"Sender {number}", "Bob", inside=2) for number in range(1, 1_001)}
    mac = _Mail(tmp_path, windows)
    for number in windows:
        mac.state("Mail", window_id=number)
    stored = sum(path.stat().st_size for path in tmp_path.rglob("*") if path.is_file())
    reads = _count_reads(monkeypatch)

    mac.state("Mail", window_id=500)

    windows_read = [path for path, _ in reads if path.parent.name == "windows"]
    assert len(windows_read) == 1
    assert sum(size for _, size in reads) * 100 < stored


def test_an_id_finds_its_window_by_one_record(tmp_path, monkeypatch) -> None:
    """Finding the window an id came from read every id the agent held."""
    windows = {number: _inbox(f"Sender {number}", "Bob", inside=2) for number in range(1, 1_001)}
    mac = _Mail(tmp_path, windows)
    sender = _id(str(mac.state("Mail", window_id=1)), '"Sender 1"')
    for number in range(2, 1_001):
        mac.state("Mail", window_id=number)
    reads = _count_reads(monkeypatch)

    with Memory.locked(tmp_path, "agent", 4512, 1.5) as memory:
        window = memory.window_of(sender)

    assert window == "1"
    assert len([path for path, _ in reads if path.parent.name == "windows"]) == 1


def test_ids_continue_after_those_an_older_harness_handed_out(tmp_path) -> None:
    """An older harness kept one file a process; its ids must not name
    other controls now, so new ids start after its last."""
    agent = hashlib.sha256(b"agent").hexdigest()[:16]
    (tmp_path / agent).mkdir()
    (tmp_path / agent / "4512-1.500000.json").write_text(json.dumps({"next_id": 40, "ids": {"old/x#0": 39}}))

    look = _look(tmp_path, _toolbar("Archive"))

    assert min(element_id for element_id, _ in look) == 40


def _tasks(*tasks: tuple[str, int]) -> list[dict[str, object]]:
    nodes: list[dict[str, object]] = [
        {"depth": 0, "role": "AXWindow", "title": "Tasks"}, {"depth": 1, "role": "AXTable", "title": "Today"},
    ]
    for name, done in tasks:
        nodes += [
            {"depth": 2, "role": "AXRow"},
            {"depth": 3, "role": "AXCheckBox", "title": "Done", "value": done},
            {"depth": 3, "role": "AXStaticText", "value": name},
        ]
    return nodes


def _wifi(on: int) -> list[dict[str, object]]:
    return [
        {"depth": 0, "role": "AXWindow", "title": "Settings"}, {"depth": 1, "role": "AXToolbar"},
        {"depth": 2, "role": "AXCheckBox", "title": "Wi-Fi", "value": on},
    ]


def _sharing(*services: int) -> list[dict[str, object]]:
    """A named group of check boxes that share a label, each on or off."""
    return [
        {"depth": 0, "role": "AXWindow", "title": "Settings"}, {"depth": 1, "role": "AXGroup", "title": "Sharing"},
        *({"depth": 2, "role": "AXCheckBox", "title": "Enabled", "value": on} for on in services),
    ]


class _Agent:
    """An agent's looks at one window: `see` prints it, `state` reads it without printing."""

    def __init__(self) -> None:
        self.ids: dict[str, int] = {}
        self.lines: dict[int, str] = {}
        self.known: dict[int, str] = {}

    def see(self, nodes: list[dict[str, object]], *, limit: int | None = None) -> dict[str, int]:
        """Each line's id by its words, once the agent read the window, or its first ``limit`` nodes."""
        read = self._read(nodes, limit)
        self.lines = {line.id: line.text for line in read}
        self.known = {line.id: line.mark for line in read}
        return {line.text.partition(" ")[2]: line.id for line in reversed(read)}

    def state(
        self, nodes: list[dict[str, object]], *, limit: int | None = None, typed: tuple[str, ...] = (),
    ) -> AppState:
        """The window read now, ``typed`` naming the text fields this agent
        typed into since its last look."""
        read = self._read(nodes, limit)
        lines, marks = {line.id: line.text for line in read}, {line.id: line.mark for line in read}
        return AppState(
            "", {line.id: line.node for line in read}, complete=True, lines=lines, seen=self.lines, shows=(),
            on_show=None, owner=lambda _id: None, latest=lambda: Read(lines, marks, True), marks=marks,
            known=self.known, typed=frozenset(field_key("AXTextField", label) for label in typed),
        )

    def _read(self, nodes: list[dict[str, object]], limit: int | None) -> list[Line]:
        return build_lines(
            nodes[:limit], self.ids, len(self.ids) + 1, None, {}, "1", cut=limit is not None and limit < len(nodes),
        )[0]


_RENT, _MOM = ("Pay rent", 0), ("Call mom", 0)


@pytest.mark.parametrize("picked", ["row", 'checkBox "Done" = 0'], ids=["the row", "its check box"])
@pytest.mark.parametrize(("before", "now"), [
    pytest.param([_RENT], [("Delete account", 0), _RENT], id="a row inserted above"),
    pytest.param([_RENT], [("Delete account", 0)], id="the only row replaced"),
    pytest.param([_RENT, _MOM], [_MOM], id="removed"),
    pytest.param([_RENT, _MOM], [_MOM, ("New task", 0)], id="removed as another was added"),
])
def test_an_id_in_a_table_is_refused_once_its_place_holds_another_task(before, now, picked: str) -> None:
    agent = _Agent()
    task = agent.see(_tasks(*before))[picked]
    with pytest.raises(MacOSError, match="since your last look"):
        agent.state(_tasks(*now))[task]


def test_an_id_in_a_table_still_works_after_a_change_in_another_row() -> None:
    agent = _Agent()
    task = agent.see(_tasks(_RENT, _MOM))['checkBox "Done" = 0']
    assert agent.state(_tasks(_RENT, ("Call mom", 1)))[task]["title"] == "Done"


@pytest.mark.parametrize("twin", [0, 1], ids=["reading the same", "reading otherwise"])
def test_an_id_is_refused_once_its_twin_in_a_named_group_took_its_place(twin: int) -> None:
    agent = _Agent()
    box = agent.see(_sharing(0, twin))['checkBox "Enabled" = 0']
    with pytest.raises(MacOSError, match="since your last look"):
        agent.state(_sharing(twin))[box]


def test_a_control_that_names_alone_lead_to_keeps_its_id_through_a_new_value() -> None:
    agent = _Agent()
    box = agent.see(_wifi(0))['checkBox "Wi-Fi" = 0']
    assert agent.state(_wifi(1))[box]["value"] == 1


def test_a_nameless_button_is_refused_once_the_toolbar_around_it_changed() -> None:
    def toolbar(*labels: str | None) -> list[dict[str, object]]:
        return [{"depth": 0, "role": "AXWindow"}, {"depth": 1, "role": "AXToolbar"},
                *({"depth": 2, "role": "AXButton", "title": label} for label in labels)]

    agent = _Agent()
    button = agent.see(toolbar(None, "Save"))["button"]
    assert agent.state(toolbar(None, "Save"))[button]["role"] == "AXButton"
    with pytest.raises(MacOSError, match="since your last look"):
        agent.state(toolbar(None, None, "Save"))[button]


def test_a_new_title_a_moved_scroll_bar_and_an_empty_group_refuse_no_id() -> None:
    """Calculator's window gains and loses a group with nothing in it, untouched."""

    def page(title: str, at: float) -> list[dict[str, object]]:
        return [{"depth": 0, "role": "AXWindow", "title": title}, {"depth": 1, "role": "AXButton"},
                {"depth": 1, "role": "AXScrollBar", "value": at}, *([{"depth": 1, "role": "AXGroup"}] * (at > 0.5))]

    agent = _Agent()
    button = agent.see(page("Draft", 0.1))["button"]
    assert agent.state(page("Draft, edited", 0.9))[button]["role"] == "AXButton"


def test_two_reads_cut_short_inside_a_row_never_pass_an_id_to_another_row() -> None:
    """Each stopped after its second row's check box, before the text that names the task."""
    agent = _Agent()
    agent.see(_tasks(_RENT, _MOM), limit=7)
    second = max(element_id for element_id, line in agent.lines.items() if "Done" in line)
    with pytest.raises(MacOSError, match="part of the window around it did not read"):
        agent.state(_tasks(("New task", 0), _RENT), limit=7)[second]


@pytest.mark.parametrize("split", [False, True], ids=["in one group", "in a group of its own"])
@pytest.mark.parametrize("button", ['button "Reload"', "button"], ids=["named", "nameless"])
def test_a_page_that_changes_leaves_the_browsers_own_buttons_usable(split: bool, button: str) -> None:
    def browser(*headlines: str) -> list[dict[str, object]]:
        return [
            {"depth": 0, "role": "AXWindow", "title": headlines[0]}, {"depth": 1, "role": "AXGroup"},
            *([{"depth": 2, "role": "AXGroup"}] * split), {"depth": 3, "role": "AXToolbar"},
            {"depth": 4, "role": "AXButton", "title": "Reload"}, {"depth": 4, "role": "AXButton"},
            *([{"depth": 2, "role": "AXGroup"}] * split), {"depth": 3, "role": "AXWebArea"},
            *({"depth": 4, "role": "AXLink", "title": line} for line in headlines),
        ]

    agent = _Agent()
    seen = agent.see(browser("Storm nears", "Markets fall"))[button]
    assert agent.state(browser("Storm passes", "Markets rise", "Sport"))[seen]["role"] == "AXButton"


def _editor(*files: str, wrapped: bool, name: str | None) -> list[dict[str, object]]:
    """Panes side by side, with the same ``name`` or none, told apart only by the text inside each."""
    at = 3 if wrapped else 2
    nodes: list[dict[str, object]] = [
        {"depth": 0, "role": "AXWindow", "title": "Editor"}, {"depth": 1, "role": "AXSplitGroup"},
        *([{"depth": 2, "role": "AXGroup"}] * wrapped),
    ]
    for file in files:
        nodes += [
            {"depth": at, "role": "AXGroup", "description": name},
            {"depth": at + 1, "role": "AXButton", "title": "Close"},
            {"depth": at + 1, "role": "AXScrollArea"}, {"depth": at + 2, "role": "AXTextArea", "value": file},
        ]
    return nodes


@pytest.mark.parametrize("wrapped", [False, True], ids=["panes in the split", "panes in a group in it"])
@pytest.mark.parametrize("now", [("contract",), ("contract", "notes")], ids=["one closed", "one closed, one opened"])
@pytest.mark.parametrize("name", [None, "Editor"], ids=["nameless", "named the same"])
def test_a_panes_button_is_refused_once_the_neighbouring_pane_took_its_place(
    now, wrapped: bool, name: str | None
) -> None:
    agent = _Agent()
    close = agent.see(_editor("draft", "contract", wrapped=wrapped, name=name))['button "Close"']
    with pytest.raises(MacOSError, match="since your last look"):
        agent.state(_editor(*now, wrapped=wrapped, name=name))[close]


def _page(room: str, attendees: str) -> list[dict[str, object]]:
    """An Electron page: an event editor nested in unnamed groups, beside a
    column it has its like in."""
    return [
        {"depth": 0, "role": "AXWindow", "title": "Daymark Calendar"},
        {"depth": 1, "role": "AXWebArea", "title": "Daymark Calendar"},
        {"depth": 2, "role": "AXGroup"},
        {"depth": 3, "role": "AXHeading", "title": "Events"},
        {"depth": 2, "role": "AXGroup"},
        {"depth": 3, "role": "AXGroup", "title": "Calendar event editor"},
        {"depth": 4, "role": "AXGroup"},
        {"depth": 5, "role": "AXTextField", "title": "Room", "value": room},
        {"depth": 4, "role": "AXGroup"},
        {"depth": 5, "role": "AXTextField", "title": "Attendees", "value": attendees},
    ]


@pytest.mark.parametrize(("now", "typed"), [
    pytest.param(("Juniper", "Ann"), ("Attendees",), id="typed into the field beside it"),
    pytest.param(("Sable", "Pax"), ("Room",), id="typed into it"),
])
def test_a_field_of_a_pages_form_keeps_its_id_through_typing_in_the_form(now, typed) -> None:
    """Every field after the first an agent filled was refused as one whose
    surroundings had changed."""
    agent = _Agent()
    room = agent.see(_page("Juniper", "Pax"))['textField "Room" = "Juniper"']
    assert agent.state(_page(*now), typed=typed)[room]["title"] == "Room"


def _user_form(name: str, email: str) -> list[dict[str, object]]:
    """A web app's Edit user form, the record only in its fields' values."""
    return [
        {"depth": 0, "role": "AXWindow", "title": "Admin"}, {"depth": 1, "role": "AXWebArea", "title": "Admin"},
        {"depth": 2, "role": "AXGroup"}, {"depth": 3, "role": "AXHeading", "title": "Edit user"},
        {"depth": 3, "role": "AXTextField", "title": "Name", "value": name},
        {"depth": 3, "role": "AXTextField", "title": "Email", "value": email},
        {"depth": 3, "role": "AXGroup"}, {"depth": 4, "role": "AXButton", "title": "Delete user"},
    ]


def _draft(to: str) -> list[dict[str, object]]:
    """A mail draft: who it goes to is a text field's value."""
    return [
        {"depth": 0, "role": "AXWindow", "title": "New Message"},
        {"depth": 1, "role": "AXWebArea", "title": "New Message"},
        {"depth": 2, "role": "AXGroup"}, {"depth": 3, "role": "AXTextField", "title": "To", "value": to},
        {"depth": 3, "role": "AXTextField", "title": "Subject", "value": "Q3 numbers"},
        {"depth": 3, "role": "AXGroup"}, {"depth": 4, "role": "AXButton", "title": "Send"},
    ]


@pytest.mark.parametrize(("seen", "now", "typed", "words", "kept"), [
    pytest.param(_user_form("Guest 42", "g42@example.com"), _user_form("Owner", "owner@example.com"), (),
                 'button "Delete user"', False, id="the form moved to another user"),
    pytest.param(_user_form("Guest 42", "g42@example.com"), _user_form("Owner", "g42@example.com"), ("Email",),
                 'button "Delete user"', False, id="a field it did not type into changed"),
    pytest.param(_user_form("Guest 42", "g42@example.com"), _user_form("Guest 43", "g42@example.com"), ("Name",),
                 'button "Delete user"', True, id="the agent typed into the field that changed"),
    pytest.param(_draft("ann@example.com"), _draft("bob@example.com"), (), 'button "Send"', False,
                 id="someone else changed the To field"),
    pytest.param(_draft("ann@example.com"), _draft("bob@example.com"), ("To",), 'button "Send"', True,
                 id="the agent typed the To field"),
])
def test_a_kept_id_lets_only_the_values_this_agent_typed_change_around_it(
    seen: list[dict[str, object]], now: list[dict[str, object]], typed: tuple[str, ...], words: str, kept: bool,
) -> None:
    """With every text field's value left out, a kept id pressed Delete user
    once the form had moved to another user, and Send once someone else had
    changed To."""
    agent = _Agent()
    element = agent.see(seen)[words]
    current = agent.state(now, typed=typed)
    if kept:
        assert current[element]["title"] == words.split('"')[1]
    else:
        with pytest.raises(MacOSError, match="since your last look"):
            current[element]


def _record(heading: str, text: str) -> list[dict[str, object]]:
    """A web app's record view: unnamed groups, one Delete user button."""
    return [
        {"depth": 0, "role": "AXWindow", "title": "Admin"}, {"depth": 1, "role": "AXWebArea", "title": "Admin"},
        {"depth": 2, "role": "AXGroup"}, {"depth": 3, "role": "AXHeading", "title": heading},
        {"depth": 3, "role": "AXStaticText", "value": text}, {"depth": 3, "role": "AXGroup"},
        {"depth": 4, "role": "AXButton", "title": "Delete user"},
    ]


def _question(text: str) -> list[dict[str, object]]:
    """A web page's confirm dialog, an unnamed group, with one OK button."""
    return [
        {"depth": 0, "role": "AXWindow", "title": "Mail"}, {"depth": 1, "role": "AXWebArea", "title": "Mail"},
        {"depth": 2, "role": "AXGroup"}, {"depth": 3, "role": "AXStaticText", "value": text},
        {"depth": 3, "role": "AXButton", "title": "OK"},
    ]


@pytest.mark.parametrize(("seen", "now", "words"), [
    pytest.param(_record("Guest 42", "guest42@example.com"), _record("Owner", "owner@example.com"),
                 'button "Delete user"', id="another record behind the same layout"),
    pytest.param(_question("Mark message as read?"), _question("Delete all 3,112 messages?"), 'button "OK"',
                 id="another question in the same dialog"),
])
def test_the_one_button_of_its_label_is_refused_once_the_text_around_it_changed(
    seen: list[dict[str, object]], now: list[dict[str, object]], words: str
) -> None:
    """A kept id pressed Delete user on another record, and OK under another question."""
    agent = _Agent()
    element = agent.see(seen)[words]
    with pytest.raises(MacOSError, match="since your last look"):
        agent.state(now)[element]


def _chat(age: str, said: str, row_age: str = "Now") -> list[dict[str, object]]:
    """A chat's page: its list, one message with its age, and a message box no label names."""
    return [
        {"depth": 0, "role": "AXWindow", "title": "Chat"}, {"depth": 1, "role": "AXWebArea", "title": "Chat"},
        {"depth": 2, "role": "AXGroup", "title": "Chats"},
        {"depth": 3, "role": "AXRow"}, {"depth": 4, "role": "AXStaticText", "value": "Mom"},
        {"depth": 4, "role": "AXStaticText", "value": row_age},
        {"depth": 3, "role": "AXGroup", "title": f"{said} {age}"},
        {"depth": 4, "role": "AXStaticText", "value": said}, {"depth": 4, "role": "AXStaticText", "value": age},
        {"depth": 3, "role": "AXTextArea", "value": "Message"},
    ]


@pytest.mark.parametrize(("now", "kept"), [
    pytest.param(_chat("3m", "Let's see", row_age="1m"), True, id="only the ages turned"),
    pytest.param(_chat("2m", "See you at 5m"), False, id="another message"),
    pytest.param(_chat("2m", "Let's see 5m"), False, id="a message that ends like an age"),
])
def test_an_unnamed_box_keeps_its_id_while_only_ages_around_it_turn(now, kept: bool) -> None:
    """A message box was refused as another one each time a chat's "2m" became "3m"."""
    agent = _Agent()
    box = agent.see(_chat("2m", "Let's see"))['textArea = "Message"']
    if kept:
        assert agent.state(now)[box]["role"] == "AXTextArea"
    else:
        with pytest.raises(MacOSError, match="since your last look"):
            agent.state(now)[box]


def _items(*names: str) -> list[dict[str, object]]:
    """A page's list whose items are groups, each with its own Delete button."""
    nodes: list[dict[str, object]] = [
        {"depth": 0, "role": "AXWindow", "title": "Tasks"}, {"depth": 1, "role": "AXWebArea", "title": "Tasks"},
        {"depth": 2, "role": "AXList"},
    ]
    for name in names:
        nodes += [{"depth": 3, "role": "AXGroup"}, {"depth": 4, "role": "AXStaticText", "value": name},
                  {"depth": 4, "role": "AXButton", "title": "Delete"}]
    return nodes


def test_the_one_button_of_its_label_in_a_list_is_refused_once_another_item_took_its_place() -> None:
    agent = _Agent()
    delete = agent.see(_items("Pay rent"))['button "Delete"']
    with pytest.raises(MacOSError, match="since your last look"):
        agent.state(_items("Delete account"))[delete]


def _photos() -> list[Line]:
    photo = [
        {"depth": 3, "role": "AXGroup", "description": "Image attached to message Download Attachment Open this attachment"},
        {"depth": 4, "role": "AXButton", "title": "Download Attachment"},
        {"depth": 5, "role": "AXStaticText", "value": "Download Attachment"},
    ]
    nodes = [
        {"depth": 0, "role": "AXWindow", "title": "Signal"}, {"depth": 1, "role": "AXWebArea"},
        {"depth": 2, "role": "AXGroup", "title": "Messages"}, *photo * 40,
        {"depth": 2, "role": "AXTextField", "description": "Message"},
        {"depth": 2, "role": "AXPopUpButton", "title": "Add attachment or poll"},
        {"depth": 2, "role": "AXButton", "title": "openattachments-old.txt"},
    ]
    return build_lines([{"element_index": index, **node} for index, node in enumerate(nodes)], {}, 1, None, {}, "1")[0]


def test_a_query_none_of_whose_lines_has_every_word_lists_each_like_line_once() -> None:
    """"Remove attachment" printed 26 KB of a chat that had no such button:
    every photo ever sent, with all around it."""
    body, ids = project(_photos(), "Remove attachment")

    assert 'nothing has "remove"' in body[0]
    assert [line.partition("] ")[2].partition("  (also")[0] for line in body[1:]] == [
        'button "Download Attachment"', 'popUpButton "Add attachment or poll"',
    ]
    assert len(ids) == 41


def test_a_query_of_several_labels_finds_each_most_words_first() -> None:
    body, _ = project(_photos(), "Download poll add")

    assert 'popUpButton "Add attachment or poll"' in body[1]
    assert 'button "Download Attachment"' in body[2]
    assert len(body) == 3


@pytest.mark.parametrize(("query", "header"), [
    pytest.param("attachment or poll", ": 4 of", id="whole"),
    pytest.param("poll attachment", "is in no line whole; all its words are", id="every word"),
    pytest.param("zebra crossing", "matched nothing", id="none"),
])
def test_a_query_says_how_well_it_matched(query: str, header: str) -> None:
    body, _ = project(_photos(), query)

    assert header in body[0]
