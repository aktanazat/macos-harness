"""Choosing files in an app's open panel, and what an agent is told of one.

`_Panel` answers as the real one did on macOS 27.0: keys reach only its helper
process, Go to Folder selects any file at all, a file of another kind refuses a
selection, icon view names only the files on screen, and the app gets files in
the order they were selected.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_maps import _House
from test_ops import FakeHost

import macos_harness.macos as macos_module
from macos_harness import picker, steps
from macos_harness.errors import MacOSError
from macos_harness.macos import MacOS
from macos_harness.ops import Operations


class _Element:
    def __init__(self, role: str, identifier: str | None = None, *children: _Element, **values: object) -> None:
        self.values = {"AXRole": role, "AXIdentifier": identifier, "AXChildren": list(children), **values}


def _url(path: Path) -> SimpleNamespace:
    return SimpleNamespace(path=lambda: str(path))


class _Panel:
    """An open panel over real files. ``took`` is what its app got, in order."""

    def __init__(self, *, view: str = "ListView", kind: str = "", several: bool = True, folders: bool = False) -> None:
        self.view, self.kind, self.several, self.folders = view, kind, several, folders
        self.shown: list[Path] = []
        self.picked: list[_Element] = []
        self.took: list[Path] | None = None
        self.now = 0.0
        self.read = 0
        self.order: Callable[[Path], object] = lambda path: path.name
        self.go_to: _Element | None = None
        self.button = _Element("AXButton", "OKButton", AXEnabled=False)
        self.root = _Element("AXSheet", picker.OPEN)
        self._show([])

    def hands(self) -> picker.Hands:
        return picker.Hands(
            read=self._read, write=self._write, press=self._press, key=self._key,
            remaining=lambda: 10.0 - self.now, pause=self._pause,
        )

    def _pause(self, seconds: float) -> None:
        self.now += seconds

    def _show(self, files: Sequence[Path]) -> None:
        self.shown = sorted(files, key=self.order)
        self.rows = [
            _Element("AXRow", None, _Element("AXCell", None, _Element("AXImage"), _Element("AXTextField", AXURL=_url(path))),
                     AXIndex=at, path=path)
            for at, path in enumerate(self.shown)
        ]
        self.picked = []

    def _read(self, element: _Element, attribute: str) -> object | None:
        self.read += 1
        if element is self.root and attribute == "AXChildren":
            sidebar = _Element("AXOutline", "sidebar", _Element("AXRow"))
            files = _Element({"ListView": "AXOutline"}.get(self.view, "AXList"), self.view)
            body = _Element("AXSplitGroup", None, sidebar, _Element("AXScrollArea", None, files), self.button)
            return [body, *([self.go_to] if self.go_to is not None else [])]
        if element.values["AXIdentifier"] == "ListView" and attribute in ("AXRows", "AXSelectedRows"):
            return list(self.rows if attribute == "AXRows" else self.picked)
        if element is self.button and attribute == "AXEnabled":
            return bool(self.picked)
        return element.values.get(attribute)

    def _write(self, element: _Element, attribute: str, value: object) -> None:
        if attribute == "AXSelectedRows":
            taken = [row for row in value if self._takes(row.values["path"])]
            kept = [row for row in self.picked if row in taken]
            self.picked = [*kept, *(row for row in taken if row not in kept)][: None if self.several else 1]
        else:
            element.values[attribute] = value

    def _takes(self, path: Path) -> bool:
        return self.folders if path.is_dir() else path.name.endswith(self.kind)

    def _key(self, key: str) -> None:
        views = {"cmd+1": "IconView", "cmd+2": "ListView", "cmd+3": "ColumnView"}
        if key == "cmd+shift+g":
            self.go_to = _Element("AXSheet", "GoToWindow", _Element("AXTextField", "PathTextField"))
        elif key == "return" and self.go_to is not None:
            path = Path(str(self.go_to.values["AXChildren"][0].values["AXValue"]))
            self.go_to = None
            self._show(list((path if path.is_dir() else path.parent).iterdir()))
            self.picked = [row for row in self.rows if row.values["path"] == path]
        elif key in views:
            self.view = views[key]

    def _press(self, element: _Element) -> None:
        assert element is self.button and self.picked
        self.took = [row.values["path"] for row in self.picked]


def _made(folder: Path, *names: str) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_text(name)
    return [folder / name for name in names]


@pytest.mark.parametrize("view", ["ListView", "IconView", "ColumnView"])
def test_the_app_gets_the_named_files_in_the_order_asked_and_keeps_its_view(tmp_path: Path, view: str) -> None:
    files = _made(tmp_path / ".hidden" / "фото", "3.jpg", "1.jpg", "2.jpg", "other.jpg")
    panel = _Panel(view=view)

    picker.choose(panel.root, files[:3], panel.hands())

    assert panel.took == files[:3]
    assert panel.view == view


def test_a_file_the_app_greyed_out_is_refused_though_go_to_folder_selects_it(tmp_path: Path) -> None:
    [text, _] = _made(tmp_path, "notes.txt", "a.png")
    panel = _Panel(kind=".png")

    with pytest.raises(MacOSError, match="does not select notes.txt: not a kind of file it takes. Nothing was chosen"):
        picker.choose(panel.root, [text], panel.hands())
    assert panel.took is None


def test_a_picker_of_one_file_given_two_takes_neither(tmp_path: Path) -> None:
    panel = _Panel(several=False)

    with pytest.raises(MacOSError, match="or it takes one at a time"):
        picker.choose(panel.root, _made(tmp_path, "a.png", "b.png"), panel.hands())
    assert panel.took is None


def test_a_folder_is_chosen_itself_not_what_is_in_it(tmp_path: Path) -> None:
    _made(tmp_path / "album", "a.png")
    panel = _Panel(folders=True)

    picker.choose(panel.root, [tmp_path / "album"], panel.hands())

    assert panel.took == [tmp_path / "album"]


def test_a_hard_link_beside_a_file_is_not_taken_for_it(tmp_path: Path) -> None:
    [wanted] = _made(tmp_path, "z.txt")
    os.link(wanted, tmp_path / "a.txt")
    panel = _Panel()

    picker.choose(panel.root, [wanted], panel.hands())

    assert panel.took == [wanted]


def test_files_far_apart_in_a_folder_of_thousands_are_found_without_reading_it_through(tmp_path: Path) -> None:
    files = _made(tmp_path, *(f"f{n:04}" for n in range(3000)))
    panel = _Panel()

    picker.choose(panel.root, [files[2100], files[7]], panel.hands())

    assert panel.took == [files[2100], files[7]]
    assert panel.read < 300  # a row each would be some 9,000


def test_a_panel_sorted_by_something_else_than_name_still_yields_the_files(tmp_path: Path) -> None:
    files = _made(tmp_path, *(f"f{n}" for n in range(40)))
    panel = _Panel()
    panel.order = lambda path: path.name[::-1]

    picker.choose(panel.root, [files[31], files[2]], panel.hands())

    assert panel.took == [files[31], files[2]]


def test_files_of_two_folders_are_refused_with_the_way_around(tmp_path: Path) -> None:
    files = _made(tmp_path / "a", "1.jpg") + _made(tmp_path / "b", "2.jpg")

    with pytest.raises(MacOSError, match="one folder at a time.*Copy them into one folder first"):
        Operations(FakeHost()).choose_files(files, app="Demo")


class _Keys(MacOS):
    """An app whose keys go to ``focused``; ``sent`` is who got each key event."""

    def __init__(self, focused: _Element) -> None:
        super().__init__()
        self.focused, self.sent = focused, []

    def _ensure_accessibility(self) -> None: ...
    def _ensure_post_events(self) -> None: ...
    def _refuse_secret_input(self, pid: int, operation: str) -> None: ...
    def _hold_before_input(self, pid: int | None, window_id: int | None = None) -> None: ...
    def _keyboard_window(self, pid: int, window_id: int | None, in_front: bool) -> int:
        return 5

    def _guard_keyboard_window(self, pid: int, window_id: int, sent: int, total: int) -> None: ...

    def _input_pid(self, app: object, window_id: int | None, what: str) -> int:
        return 41

    def _frontmost_app(self) -> dict[str, object]:
        return {"pid": 9}

    def _application_element(self, pid: int, *, enhance: bool = True) -> _Element:
        return _Element("AXApplication", AXFocusedWindow=self.focused)

    def _copy_attribute(self, element: _Element, attribute: str, *, checked: bool = False) -> object | None:
        return element.values.get(attribute)

    def _name_warning(self, query: object, pid: int, window_id: int | None = None) -> None:
        return None

    def _post(self, event: object, pid: int | None) -> None:
        self.sent.append(pid)


@pytest.mark.parametrize(("where", "taker"), [
    ("panel", 77),
    ("go to folder", 77),  # a sheet of the panel's own
    ("window", 41),
    ("another sheet", 41),
])
@pytest.mark.parametrize("send", [lambda mac: mac.key("cmd+shift+g", app=41), lambda mac: mac.type("/tmp", app=41)], ids=["key", "type"])
def test_keys_for_a_file_picker_go_to_the_process_that_draws_it(
    monkeypatch: pytest.MonkeyPatch, where: str, taker: int, send: Callable[[MacOS], object],
) -> None:
    """Sent to the app itself, cmd+shift+g in Signal's picker did nothing, twice."""
    window = _Element("AXWindow")
    panel = _Element("AXSheet", picker.SAVE, AXParent=window)
    focused = {
        "panel": panel, "go to folder": _Element("AXSheet", "GoToWindow", AXParent=panel),
        "window": window, "another sheet": _Element("AXSheet", "confirm", AXParent=window),
    }[where]
    monkeypatch.setattr(picker, "helper", lambda pid: {41: 77}[pid])
    mac = _Keys(focused)

    send(mac)

    assert set(mac.sent) == {taker}


def test_a_sheet_is_found_by_the_window_id_that_lists_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """mac_windows listed the picker's id, and mac_key, mac_press and mac_state all refused it."""
    deeper = _Element("AXSheet", number=3)
    sheet = _Element("AXSheet", None, _Element("AXGroup"), deeper, number=2)
    mac = _Keys(_Element("AXWindow"))
    monkeypatch.setattr(mac, "_ax_windows", lambda pid: [_Element("AXWindow", None, _Element("AXButton"), sheet, number=1)])
    monkeypatch.setattr(mac, "_ax_window_id", lambda window: window.values["number"])

    assert [mac._state_window(41, number) for number in (2, 3)] == [sheet, deeper]
    with pytest.raises(MacOSError, match="no Accessibility window 4"):
        mac._state_window(41, 4)


def test_reading_a_picker_leaves_out_the_files_not_on_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    """A column of ten thousand files took over a minute to read, at every action."""
    rows = [_Element("AXRow", AXTitle=f"row {n}") for n in range(50)]
    listing = _Element("AXOutline", "ListView", *rows, AXVisibleRows=rows[:3])
    # Out of a picker every row is read: a query finds those scrolled away.
    other = _Element("AXOutline", "messages", *rows, AXVisibleRows=rows[:3])
    root = _Element("AXWindow", None, other, _Element("AXSheet", picker.OPEN, _Element("AXSplitGroup", None, listing)))
    mac = _Keys(root)
    monkeypatch.setattr(mac, "_is_ax_element", lambda value: isinstance(value, _Element))
    monkeypatch.setattr(mac, "_copy_attributes", lambda element, names, **_: macos_module._AttributeValues(
        ((name, element.values.get(name)) for name in names), failures=(),
    ))
    # Each row is one object in two lists here, as no real one is.
    listing.values["AXVisibleRows"] = [_Element("AXRow", AXTitle=f"file {n}") for n in range(3)]

    read = mac._snapshot_tree(root, max_depth=None, max_nodes=None, include_menu_bar=False, include_actions=False,
                              include_settable=False, skip_unseen=True, attributes=("AXTitle",)).nodes

    named = [str(node.get("title")) for node in read if node["role"] == "AXRow"]
    assert (sum(name.startswith("row") for name in named), sum(name.startswith("file") for name in named)) == (50, 3)


def _shows(house: _House, monkeypatch: pytest.MonkeyPatch, *nodes: dict[str, object]) -> object:
    import test_maps

    monkeypatch.setitem(test_maps._HOUSE, "shown", list(nodes))
    house.now = "shown"
    monkeypatch.setattr(house, "_window", lambda: 9)
    monkeypatch.setattr(house, "_window_geometry", lambda window: ({"x": 0.0, "y": 0.0, "width": 100.0, "height": 100.0}, False))
    return house.state(7)


def test_a_press_that_opens_a_picker_says_how_to_choose_in_it_and_lists_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It printed 690 lines: every file in the person's Documents."""
    house = _House(tmp_path)
    before = house.state(7)
    after = _shows(house, monkeypatch, {"depth": 0, "role": "AXSheet", "description": "open", "identifier": picker.OPEN},
                   {"depth": 1, "role": "AXTextField", "value": "private diary.txt"})

    said = steps.change_text(before, after, "this action")

    assert "mac_choose_files" in said and "window_id 9" in said
    assert "diary" not in said


def test_another_window_coming_forward_is_shown_as_far_as_it_is_in_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    house = _House(tmp_path)
    before = house.state(7)
    after = _shows(
        house, monkeypatch, {"depth": 0, "role": "AXWindow", "title": "Log"},
        {"depth": 1, "role": "AXButton", "title": "Clear", "frame": {"x": 0.0, "y": 10.0, "width": 9.0, "height": 9.0}},
        {"depth": 1, "role": "AXButton", "title": "Far below", "frame": {"x": 0.0, "y": 900.0, "width": 9.0, "height": 9.0}},
    )

    said = steps.change_text(before, after, "this action")

    assert '"Clear"' in said and "Far below" not in said
    assert "1 more controls lie outside the window" in said


def test_a_query_no_line_holds_whole_says_so(tmp_path: Path) -> None:
    """"Go to folder" came back as 158 lines of folders, as though it were on screen."""
    house = _House(tmp_path)

    assert "is in no line whole" in str(house.state(7, query="Delete people"))
    assert "is in no line whole" not in str(house.state(7, query="Delete all"))
