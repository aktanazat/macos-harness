"""The screen tour: what counts as a change, how far a page scrolls, what a build is compared with."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import Quartz
from test_maps import _HOUSE, _House

import macos_harness.macos as macos_module
from macos_harness import capture, tour, worker
from macos_harness.errors import MacOSError
from macos_harness.macos import _TreeSnapshot
from macos_harness.maps import Guide, Look
from macos_harness.state import AppState, Read
from macos_harness.tour import Shot


def _picture(path: Path, *marks: tuple[int, int, int, int, int], size: tuple[int, int] = (200, 120)) -> Path:
    """A gray window with ``marks`` (left, top, width, height, gray) on it."""
    context = Quartz.CGBitmapContextCreate(
        None, *size, 8, 0, Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB), Quartz.kCGImageAlphaPremultipliedFirst,
    )
    for left, top, width, height, gray in ((0, 0, *size, 200), *marks):
        Quartz.CGContextSetRGBFillColor(context, gray / 255, gray / 255, gray / 255, 1)
        Quartz.CGContextFillRect(context, Quartz.CGRectMake(left, size[1] - top - height, width, height))
    capture.write_png(Quartz.CGBitmapContextCreateImage(context), path)
    return path


def _changes(tmp_path: Path, old: list[tuple[int, ...]], new: list[tuple[int, ...]], **shot: object) -> tour.Change | None:
    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    _picture(before / "1.png", *old)
    _picture(after / "1.png", *new)
    rest = {"moving": [[]], "says": [[]], "bars": [[]]}
    return tour.compared(Shot("Home", "", ["1.png"], **rest), Shot("Home", "", ["1.png"], **{**rest, **shot}), before, after)


@pytest.mark.parametrize(("old", "new"), [
    ((40, 40, 30, 20, 60), (41, 40, 30, 20, 60)),  # moved by one pixel
    ((40, 40, 30, 20, 60), (40, 40, 30, 20, 64)),  # a slightly different gray
    ((40, 40, 1, 1, 200), (40, 40, 1, 1, 60)),  # one pixel
])
def test_a_change_a_person_could_miss_is_found_where_it_is(tmp_path: Path, old: tuple[int, ...], new: tuple[int, ...]) -> None:
    change = _changes(tmp_path, [old], [new])

    [(_, _, [((left, top, right, bottom), _said)])] = change.pages
    assert (left <= 40 < right, top <= 40 < bottom) == (True, True)


def test_two_pictures_of_one_screen_are_no_change(tmp_path: Path) -> None:
    assert _changes(tmp_path, [(40, 40, 30, 20, 60)], [(40, 40, 30, 20, 60)]) is None


def test_what_moves_by_itself_is_no_change_and_what_changed_beside_it_is(tmp_path: Path) -> None:
    clock = [[x, y] for x in range(2) for y in range(2)]

    change = _changes(tmp_path, [(4, 4, 8, 8, 10)], [(4, 4, 8, 8, 90), (150, 90, 9, 9, 10)], moving=[clock])

    [(_, _, places)] = change.pages
    assert places == [((144, 88, 160, 104), "")]


def test_a_word_changed_out_of_sight_is_a_change_and_a_count_is_not() -> None:
    def words(label: str) -> list[str]:
        return [line for _, line in tour.words(Look([
            {"depth": 0, "role": "AXWindow", "title": "App"}, {"depth": 1, "role": "AXButton", "title": label},
        ]))]

    assert tour.reworded(words("Inbox (3)"), words("Inbox (12)")) == []
    assert tour.reworded(words("Digest, now"), words("Digest, 12m")) == []
    assert tour.reworded(words("Inbox"), words("Mail")) == ["- button Inbox", "+ button Mail"]


def _state(*nodes: tuple[int, str, float, float]) -> AppState:
    """A window read as ``nodes``: depth, role, top and height, all 100 wide."""
    return AppState(
        "", {}, complete=True, lines={}, seen={}, shows=(), on_show=None, owner=lambda _: None,
        latest=lambda: Read({}, {}, True), marks={}, known={},
        nodes=[{"depth": depth, "role": role, "frame": {"x": 0.0, "y": top, "width": 100.0, "height": height}}
               for depth, role, top, height in nodes],
    )


def test_a_page_is_scrolled_until_its_last_control_shows_and_a_list_inside_it_does_not_count() -> None:
    page = [(0, "AXWindow", 0.0, 100.0), (1, "AXScrollArea", 0.0, 100.0), (2, "AXButton", 0.0, 20.0)]
    inner = [(2, "AXScrollArea", 20.0, 40.0), (3, "AXRow", 20.0, 4000.0)]

    assert tour.scrolling(_state(*page, *inner)) is None
    assert tour.scrolling(_state(*page, *inner, (2, "AXButton", 130.0, 20.0))).below == 50
    assert tour.scrolling(_state(*page, *inner, (2, "AXButton", 900.0, 20.0))).step == 90


def test_a_new_count_is_told_apart_from_a_change_of_the_design(tmp_path: Path) -> None:
    said = {"says": [[[30, 30, 90, 70, "button Inbox, 12"]]]}
    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    _picture(before / "1.png")
    _picture(after / "1.png", (40, 40, 8, 8, 60), (150, 90, 8, 8, 60))
    old = Shot("Home", "", ["1.png"], moving=[[]], bars=[[]], says=[[[30, 30, 90, 70, "button Inbox, 9"]]])

    change = tour.compared(old, Shot("Home", "", ["1.png"], moving=[[]], bars=[[]], **said), before, after)

    assert change.counts == ["button Inbox, 12"]
    assert [box for _, _, places in change.pages for box, _ in places] == [(144, 88, 160, 104)]


def test_a_scroll_bar_fading_is_no_change_and_a_small_mark_on_its_edge_is(tmp_path: Path) -> None:
    bar = {"bars": [[184, 0, 200, 120]]}

    change = _changes(tmp_path, [], [(188, 8, 6, 60, 60), (188, 100, 6, 6, 60), (40, 8, 6, 60, 60)], **bar)

    assert [box for _, _, places in change.pages for box, _ in places] == [(40, 8, 48, 72), (184, 96, 200, 112)]


def test_a_changed_word_is_never_taken_for_a_new_count(tmp_path: Path) -> None:
    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    _picture(before / "1.png")
    _picture(after / "1.png", (40, 40, 8, 8, 60))
    rest = {"moving": [[]], "bars": [[]]}
    old = Shot("Home", "", ["1.png"], says=[[[30, 30, 90, 70, "button Inbox, 9"]]], **rest)
    new = Shot("Home", "", ["1.png"], says=[[[30, 30, 90, 70, "button Mail, 9"]]], **rest)

    change = tour.compared(old, new, before, after)

    assert (change.counts, len(change.pages)) == ([], 1)


def test_a_longer_page_and_another_size_are_both_said_and_shown(tmp_path: Path) -> None:
    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    _picture(before / "1.png")
    _picture(after / "1.png", size=(200, 130))
    _picture(after / "2.png", size=(200, 130))
    old = Shot("Home", "", ["1.png"], says=[[]], moving=[[]], bars=[[]])
    new = Shot("Home", "", ["1.png", "2.png"], says=[[], []], moving=[[], []], bars=[[], []])

    change = tour.compared(old, new, before, after)

    assert change.notes == ["1 pages long before, 2 now", "1.png: 200x120 pixels before, 200x130 now, so not compared by pixel"]
    assert {page.name for page in change.added} == {"1.png", "2.png"}


def test_a_change_is_told_as_what_moved_was_resized_or_changed_color(tmp_path: Path) -> None:
    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    # At two pixels a point: a button drawn 1 point lower and 2 wider, and a text drawn lighter where it stood.
    _picture(before / "1.png", (20, 20, 8, 8, 60), (120, 60, 8, 8, 20))
    _picture(after / "1.png", (20, 22, 8, 8, 60), (120, 60, 8, 8, 90))
    rest = {"moving": [[]], "bars": [[]], "scale": 2.0}
    old = Shot("Home", "", ["1.png"], says=[[[10, 10, 50, 40, "button Go"], [110, 50, 140, 80, "staticText Hi"]]], **rest)
    new = Shot("Home", "", ["1.png"], says=[[[10, 12, 54, 42, "button Go"], [110, 50, 140, 80, "staticText Hi"]]], **rest)

    change = tour.compared(old, new, before, after)

    assert change.measured == ["moved 1 down, 2 wider: button Go", "staticText Hi: text #141414 to #5A5A5A"]


def test_one_change_of_a_sidebar_is_told_once_with_its_screens(tmp_path: Path) -> None:
    changes = []
    for name, left in (("Home", 8), ("Tasks", 8), ("People", 8), ("Notes", 40), ("Shared", 40)):
        (tmp_path / name).mkdir()
        was, now = _picture(tmp_path / name / "a.png"), _picture(tmp_path / name / "b.png", (left, 8, 8, 8, 60))
        changes.append(tour.Change(Shot(name, ""), [(was, now, [((left, 8, left + 8, 16), "")])], []))

    [(_, _, _, _, _, screens)] = tour.together(changes)

    assert screens == ["Home", "Tasks", "People"]
    assert [change.shot.name for change in changes if change.pages] == ["Notes", "Shared"]


# --- whole tours, of an app that draws what it says ---------------------


class _Drawn(_House):
    """The house, drawn: ``paint`` adds marks to a page's picture, ``long`` says
    how tall a page is in its 100-point scroll area, and a start gives its look."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.list_screens(tmp_path, {
            "screens": [{"name": name, "link": f"house://{name.lower()}"} for name in ("Home", "Tasks", "People")],
            "looks": {"light": ["-Look", "light"], "dark": ["-Look", "dark"]},
        })
        self.doors |= {"house://home": "home", "house://tasks": "tasks", "house://people": "people"}
        (self.bundle / "Contents/MacOS").mkdir()
        self.built("first")
        self.paint: dict[tuple[str, str], tuple[int, ...]] = {}
        self.long: dict[str, float] = {}
        self.bar = True
        # Points at the end of a long page that hold nothing.
        self.empty = 0.0
        # How far above the view rows are made, and what a long page is made of.
        self.near, self.role = 1e9, "AXButton"
        self.arguments: tuple[str, ...] = ()
        self.offset, self.started = 0.0, time.time() + 60
        # The app's process, 0 when closed, and the starts so far.
        self.pid, self.starts = 7, 0
        # The look it will not start in, and the one whose start fails once it is up.
        self.refuses, self.late = "", ""

    def built(self, program: str) -> None:
        (self.bundle / "Contents/MacOS/House").write_text(program)

    def _bundle_info(self, path: str | None) -> dict[str, object]:
        return {"CFBundleExecutable": "House"}

    def _bundle_version(self, path: str | None) -> tuple[str, str]:
        return "1.0", "1"

    def status(self, app: object) -> dict[str, object]:
        return {"app": {**super().status(app)["app"], "pid": self.pid}}

    def _exited(self, pid: int) -> bool:
        return pid != self.pid

    def _running_copy(self, url: object) -> SimpleNamespace | None:
        return SimpleNamespace(processIdentifier=lambda: self.pid) if self.pid else None

    def relaunch(self, app: int | str, *, window: bool, arguments: tuple[str, ...]) -> dict[str, object]:
        if isinstance(app, int) and app != self.pid:
            raise MacOSError(f"No running application matches {app}")
        self.pid = 0
        if self.refuses == "all" or (self.refuses and arguments[-1:] == (self.refuses,)):
            raise MacOSError(f"the app did not start with {list(arguments)}")
        self.starts += 1
        self.pid, self.arguments, self.offset = 7 + self.starts, tuple(arguments), 0.0
        if self.late and arguments[-1:] == (self.late,):
            raise MacOSError("no room on the display")
        return {"app": {"pid": self.pid}}

    def scroll(self, by: int, **_: object) -> dict[str, object]:
        reach = max(0.0, self.long.get(self.now, 0.0) - 100.0)
        was, self.offset = self.offset, min(reach, max(0.0, self.offset - by))
        if not self.bar:
            return {"scrolled": None}
        return {"scrolled": self.offset != was, "scroll_position": {"vertical": self.offset / reach if reach else 0.0}}

    def _scroll_position(self, area: object) -> dict[str, float] | None:
        reach = max(0.0, self.long.get(self.now, 0.0) - 100.0)
        return {"vertical": self.offset / reach} if self.bar and reach else None

    def _snapshot_tree(self, root: int, **_: object) -> _TreeSnapshot:
        nodes = [dict(node) for node in _HOUSE[self.now]]
        tall = self.long.get(self.now, 0.0)
        if tall:
            made = tall if self.role != "AXButton" else min(tall - self.empty - 20.0 if self.empty else tall, self.offset + 150.0)
            first = max(0.0, self.offset - self.near)
            nodes += [
                {"depth": 1, "role": "AXScrollArea", "frame": {"x": 0.0, "y": 20.0, "width": 200.0, "height": 100.0}},
                {"depth": 2, "role": self.role, "title": "first", "frame": {"x": 0.0, "y": 20.0 + first - self.offset, "width": 100.0, "height": 20.0}},
                {"depth": 2, "role": self.role, "title": "last", "frame": {"x": 0.0, "y": made - self.offset, "width": 100.0, "height": 20.0}},
            ]
        return _TreeSnapshot(
            [{**node, "element_index": self._remember_element(object())} for node in nodes], node_cut=False, depth_cut=False, read_cut=False,
        )

    def _window_image(self, window: int, **_: object) -> SimpleNamespace:
        mark = self.paint.get((self.now, self.arguments[-1] if self.arguments else ""))
        path = _picture(self.memory_dir / "window.png", *([mark] if mark else []), (0, 0, 8, 1 + int(self.offset) % 100, 10))
        return SimpleNamespace(image=tour.load(path), width=200, height=120, bounds={"x": 0.0, "y": 0.0, "width": 200.0, "height": 120.0})


@pytest.fixture
def drawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Drawn:
    mac = _Drawn(tmp_path)
    monkeypatch.setattr(macos_module, "_process_start_time", lambda pid: mac.started)
    monkeypatch.setattr(tour, "_BETWEEN", 0.0)
    return mac


def _tour(mac: _Drawn, **how: object) -> dict[str, object]:
    return tour.run(Guide(mac, "House"), **how)


def test_a_change_only_the_dark_look_shows_is_the_one_told_and_the_app_is_left_as_it_starts(drawn: _Drawn) -> None:
    _tour(drawn, looks=["light", "dark"])
    drawn.built("second")
    drawn.paint["tasks", "dark"] = (40, 40, 2, 2, 90)

    reply = _tour(drawn, looks=["light", "dark"])

    assert (reply["screens"], reply["changed"], len(reply["sheets"])) == (6, ["Tasks (dark)"], 1)
    assert drawn.arguments == ()


def test_a_tour_of_one_screen_leaves_the_builds_others_to_compare_with(drawn: _Drawn) -> None:
    _tour(drawn)
    _tour(drawn, screens=["Home"])
    drawn.built("second")
    drawn.paint["people", ""] = (40, 40, 2, 2, 90)

    reply = _tour(drawn)

    assert (reply["changed"], reply["new"], reply["gone"]) == (["People"], [], [])


def test_only_the_two_newest_builds_tours_are_kept(drawn: _Drawn) -> None:
    folders = []
    for build in ("first", "second", "third"):
        drawn.built(build)
        folders += [Path(str(_tour(drawn)["folder"])) for _ in range(2)]

    assert [folder.exists() for folder in folders] == [False, False, False, True, False, True]


def test_a_tour_that_reaches_nothing_keeps_nothing(drawn: _Drawn) -> None:
    kept = Path(str(_tour(drawn)["folder"]))

    with pytest.raises(MacOSError, match="No screen was reached.*(?s:.)*No known screen is called 'Hmoe'"):
        _tour(drawn, screens=["Hmoe"])

    assert [path for path in kept.parent.iterdir() if path.is_dir()] == [kept]


def test_a_long_page_is_pictured_to_its_end_and_put_back(drawn: _Drawn) -> None:
    drawn.long["home"] = 400.0
    drawn.offset = 50.0
    drawn.doors["house://home"] = "home"

    reply = _tour(drawn, screens=["Home"])

    # 100 points show, 90 a page, 300 hidden.
    assert reply["pages"] == 5
    assert drawn.offset == 50.0


def test_a_page_ending_in_empty_space_is_pictured_to_where_its_bar_ends(drawn: _Drawn) -> None:
    """Its last points held no control, so a page looked at its end 40 points early."""
    drawn.long["home"], drawn.empty = 140.0, 40.0

    assert _tour(drawn, screens=["Home"])["pages"] == 2


@pytest.mark.parametrize("bar", [True, False])
def test_a_page_that_never_ends_does(drawn: _Drawn, bar: bool) -> None:
    drawn.long["home"], drawn.bar = 900.0, bar

    def more(by: int, **_: object) -> dict[str, object]:
        drawn.long["home"] += 90.0
        assert drawn.long["home"] < 9000.0
        return _Drawn.scroll(drawn, by)

    drawn.scroll = more

    assert _tour(drawn, screens=["Home"])["pages"] < 20


def test_a_tour_cut_short_in_the_dark_puts_the_look_back_and_keeps_nothing(drawn: _Drawn) -> None:
    def cut(window: int, **_: object) -> None:
        if drawn.arguments[-1:] == ("dark",):
            raise KeyboardInterrupt
        return _Drawn._window_image(drawn, window)

    drawn._window_image = cut

    with pytest.raises(KeyboardInterrupt):
        _tour(drawn, looks=["light", "dark"])

    assert drawn.arguments == ()
    assert [path for path in (tour.config_dir() / "tours").glob("*/*") if path.is_dir()] == []


def test_an_app_that_does_not_start_in_a_look_is_started_plainly_and_why_is_told(drawn: _Drawn) -> None:
    drawn.refuses = "dark"

    with pytest.raises(MacOSError, match=r"the app did not start with \['-Look', 'dark'\]"):
        _tour(drawn, looks=["light", "dark"])

    assert (drawn.pid != 0, drawn.arguments) == (True, ())


def test_a_start_that_fails_once_the_app_is_up_does_not_leave_it_dark(drawn: _Drawn) -> None:
    drawn.late = "dark"

    with pytest.raises(MacOSError, match="no room on the display"):
        _tour(drawn, looks=["light", "dark"])

    assert (drawn.pid != 0, drawn.arguments) == (True, ())


def test_what_stopped_a_tour_is_told_even_when_the_app_will_not_start_again(drawn: _Drawn) -> None:
    def broken(window: int, **_: object) -> None:
        drawn.refuses = "all"
        raise KeyboardInterrupt

    drawn._window_image = broken

    with pytest.raises(KeyboardInterrupt):
        _tour(drawn, looks=["light"])


def test_a_tour_stopped_while_it_puts_the_look_back_still_leaves_the_app_running(drawn: _Drawn) -> None:
    start, stops = drawn.relaunch, [True]

    def stopped(app: int | str, *, window: bool, arguments: tuple[str, ...]) -> dict[str, object]:
        if not arguments and stops:
            stops.pop()
            drawn.pid = 0
            raise KeyboardInterrupt
        return start(app, window=window, arguments=arguments)

    drawn.relaunch = stopped

    with pytest.raises(KeyboardInterrupt):
        _tour(drawn, looks=["light"])

    assert (drawn.pid != 0, drawn.arguments) == (True, ())


def test_what_a_cut_short_tour_left_goes_with_the_next_and_another_copys_stays(drawn: _Drawn) -> None:
    root = Path(str(_tour(drawn)["folder"])).parent
    own, other = (root / f"com.example.house{name}-20261224-010203-abc" for name in ("", "-dev"))
    own.mkdir()
    other.mkdir()

    _tour(drawn)

    assert (own.exists(), other.exists()) == (False, True)


def test_a_signed_bundles_seal_tells_its_builds_apart(drawn: _Drawn) -> None:
    seal = drawn.bundle / "Contents/_CodeSignature/CodeResources"
    seal.parent.mkdir()
    seal.write_text("first")
    _tour(drawn)
    seal.write_text("second")
    drawn.paint["people", ""] = (40, 40, 2, 2, 90)

    assert _tour(drawn)["changed"] == ["People"]


def test_a_first_tour_shows_its_screens(drawn: _Drawn) -> None:
    [sheet] = _tour(drawn)["sheets"]

    assert Path(sheet).stat().st_size


def test_a_build_with_other_resources_alone_is_another_build(drawn: _Drawn) -> None:
    """An Electron app's program is the same in every build; its pages are a resource."""
    (drawn.bundle / "Contents/Resources/app.asar").write_text("first")
    _tour(drawn)
    (drawn.bundle / "Contents/Resources/app.asar").write_text("second")
    drawn.paint["people", ""] = (40, 40, 2, 2, 90)

    assert _tour(drawn)["changed"] == ["People"]


def test_a_build_made_while_a_tour_runs_is_not_kept(drawn: _Drawn) -> None:
    def build(window: int, **_: object) -> SimpleNamespace:
        drawn.built("second")
        return _Drawn._window_image(drawn, window)

    drawn._window_image = build

    with pytest.raises(MacOSError, match="built again during the tour"):
        _tour(drawn)


def test_a_test_copy_is_compared_with_its_own_last_build_before_another_copys(drawn: _Drawn) -> None:
    _tour(drawn)
    drawn.built("other")
    drawn.bundle_id = "com.example.house.other"
    _tour(drawn)
    drawn.built("second")
    drawn.bundle_id = "com.example.house"
    drawn.paint["people", ""] = (40, 40, 2, 2, 90)

    assert "(com.example.house-2" in _tour(drawn)["text"]


def test_a_tour_of_some_screens_does_not_call_the_others_gone_and_names_every_changed_one(drawn: _Drawn) -> None:
    _tour(drawn)
    drawn.built("second")
    for name in ("home", "tasks", "people"):
        drawn.paint[name, ""] = (40, 40, 2, 2, 90)

    assert _tour(drawn, screens=["Home"])["gone"] == []
    assert _tour(drawn)["changed"] == ["Home", "People", "Tasks"]


def test_a_tall_mark_on_the_edge_of_a_page_not_yet_scrolled_is_a_change(drawn: _Drawn) -> None:
    drawn.long["home"] = 400.0
    _tour(drawn, screens=["Home"])
    drawn.built("second")
    drawn.paint["home", ""] = (190, 30, 6, 60, 90)

    assert _tour(drawn, screens=["Home"])["changed"] == ["Home"]


def test_a_list_that_makes_only_the_rows_near_the_view_is_pictured_from_its_top(drawn: _Drawn) -> None:
    drawn.long["home"], drawn.offset, drawn.near = 500.0, 200.0, 50.0
    seen: list[float] = []
    picture = drawn._window_image

    def looked(window: int, **how: object) -> SimpleNamespace:
        seen.append(drawn.offset)
        return picture(window, **how)

    drawn._window_image = looked
    _tour(drawn, screens=["Home"])

    assert (seen[0], drawn.offset) == (0.0, 200.0)


def test_a_long_list_of_rows_is_pictured_at_both_ends_and_named(drawn: _Drawn) -> None:
    drawn.long["home"], drawn.role = 90_000.0, "AXRow"

    reply = _tour(drawn, screens=["Home"])

    assert reply["pages"] == 2
    assert "Long lists, pictured at their start and end: Home" in reply["text"]


def test_a_copy_running_from_before_the_last_build_is_not_pictured_as_that_build(drawn: _Drawn) -> None:
    drawn.started = time.time() - 60

    with pytest.raises(MacOSError, match="was built again after this copy started"):
        _tour(drawn)


def test_a_second_tour_of_the_same_app_is_refused_while_one_runs(drawn: _Drawn) -> None:
    with tour.alone(Guide(drawn, "House")), pytest.raises(MacOSError, match="Another agent is touring House"):
        _tour(drawn)


def test_a_tour_of_another_format_is_no_baseline(drawn: _Drawn) -> None:
    folder = Path(str(_tour(drawn)["folder"]))
    about = json.loads((folder / "tour.json").read_text())
    (folder / "tour.json").write_text(json.dumps({**about, "schema": 0}))
    drawn.built("second")

    assert "no tour of another build" in _tour(drawn)["text"]


def test_one_window_is_pictured_page_by_page_to_its_end_and_put_back_in_one_call(drawn: _Drawn) -> None:
    """Agents scrolled and looked a page a turn: 53 such runs in the logs since September."""
    drawn.long["home"] = 400.0
    drawn.offset = 50.0

    reply = worker.visit(worker.Session(), drawn, 7, {"here": True})

    assert drawn.offset == 50.0
    assert reply["image"] == reply["sheets"][0] and Path(reply["image"]).exists()
    assert reply["text"].index("button first") < reply["text"].index("button last")


def test_a_feed_that_loads_more_once_its_end_shows_is_said_to_have_more(drawn: _Drawn) -> None:
    """A web feed grew by 20 items after its last page was pictured, and the reply called that its end."""
    drawn.long["home"] = 400.0
    scroll, read = drawn.scroll, drawn._snapshot_tree
    ended: list[int] = []
    grown: list[int] = []

    def feed(by: int, **how: object) -> dict[str, object]:
        sent = scroll(by, **how)
        if drawn.offset >= 300.0:
            ended.append(1)
        elif ended:
            grown.append(1)  # its new rows came while the tour went back up
        return sent

    def tree(root: int, **how: object) -> _TreeSnapshot:
        snapshot = read(root, **how)
        if grown:
            snapshot.nodes.append({"depth": 1, "role": "AXButton", "title": "Item 99", "element_index": drawn._remember_element(object())})
        return snapshot

    drawn.scroll, drawn._snapshot_tree = feed, tree
    reply = worker.visit(worker.Session(), drawn, 7, {"here": True})

    assert "loaded 1 more lines once its end showed" in reply["text"] and "button Item 99" in reply["text"]


def test_one_window_is_not_pictured_while_another_agent_tours_the_app(drawn: _Drawn) -> None:
    """Two at once would each scroll and leave the pages the other is picturing."""
    drawn.long["home"] = 400.0
    with tour.alone(Guide(drawn, 7)), pytest.raises(MacOSError, match="Another agent is touring"):
        worker.visit(worker.Session(), drawn, 7, {"here": True})
    assert drawn.offset == 0.0


def test_one_window_takes_no_screens_or_looks(drawn: _Drawn) -> None:
    with pytest.raises(MacOSError, match="takes no screens"):
        worker.visit(worker.Session(), drawn, 7, {"here": True, "screens": ["Home"]})


@pytest.mark.parametrize("held", ["watch", "recording"])
def test_one_window_is_not_scrolled_while_the_person_works_or_a_route_records(drawn: _Drawn, held: str) -> None:
    session = worker.Session(macs={"agent": drawn})
    getattr(session, "watches" if held == "watch" else "recordings")["agent"] = SimpleNamespace(name="by-hand")
    drawn.long["home"] = 400.0

    with pytest.raises(MacOSError, match="by-hand|recording"):
        worker.run(session, {"verb": "tour", "app": 7, "agent_id": "agent", "args": {"here": True}})
    assert drawn.offset == 0.0


def _seeing(drawn: _Drawn) -> None:
    """The drawn house with `MacOS.see` and its change checks working on its pictures."""
    drawn.windows = lambda app, **_: [{"window_id": 1, "on_screen": True, "layer": 0, "title": "App", "pid": 7, "owner": "House"}]
    drawn._ready_windows = lambda running, info, timeout: drawn.windows(7)
    drawn._ensure_screen_recording = lambda: None
    drawn._described_window = lambda window_id: drawn.windows(7)[0]
    image = drawn._window_image
    drawn._window_image = lambda window, **how: SimpleNamespace(**vars(image(window, **how)), on_screen=True, captured_at=time.time())


@pytest.mark.parametrize("after", ["changes", "film"])
def test_an_action_whose_only_effect_is_pixels_is_told_so_filmed_or_not(drawn: _Drawn, after: str) -> None:
    """A filmed frame once became the picture the change check measured from, so a click that worked was told as dropped."""
    _seeing(drawn)
    str(drawn.state(7))
    time.sleep(1.1)  # the agent's last picture is old, as between turns

    def click(states: dict) -> dict[str, object]:
        drawn._hold_before_input(7)
        drawn.paint["home", ""] = (60, 40, 30, 30, 40)
        return {"summary": "click sent", "receipt": {"op": "click", "target": {"app": {"pid": 7}}, "request": {}}}

    reply = worker.observed(drawn, 7, None, after, click)

    assert "picture did" in reply["text"] and "drops most clicks" not in reply["text"]
    if after == "film":
        sheet = reply["text"].rpartition("on one sheet: ")[2].rstrip(".")
        assert Path(sheet).exists() and len(list(Path(sheet).parent.glob("[0-9].png"))) == 3


@pytest.mark.parametrize("draws", [True, False])
def test_a_picture_after_an_action_waits_for_the_window_to_draw_it(drawn: _Drawn, tmp_path: Path, draws: bool) -> None:
    """Signal's controls said five photos were sent; the picture beside them still showed them waiting to be."""
    _seeing(drawn)
    before = Path(drawn.see(7)["path"])
    painting = threading.Timer(0.4, lambda: drawn.paint.__setitem__(("home, syncing", ""), (60, 40, 30, 30, 40)))

    def send(states: dict) -> dict[str, object]:
        drawn._hold_before_input(7)
        drawn.now = "home, syncing"
        if draws:
            painting.start()
        return {"summary": "key sent", "receipt": {"op": "key", "target": {"app": {"pid": 7}}, "request": {}}}

    reply = worker.observed(drawn, 7, None, "see", send)

    places, _ = tour.compare(before, Path(reply["image"]), tmp_path)
    assert bool(places) == draws
    assert ("trust mac_state over this picture" in reply["text"]) != draws


def test_a_filmed_batch_comes_back_with_before_and_after_on_one_sheet(drawn: _Drawn, monkeypatch: pytest.MonkeyPatch) -> None:
    """Agents took a picture, acted, and took another 564 times since September, a turn each."""
    _seeing(drawn)
    taken: list[str] = []
    image = drawn._window_image
    drawn._window_image = lambda window, **how: (taken.append(drawn.now), image(window, **how))[1]

    def steps(mac: object, app: object, values: object, looks: object) -> dict[str, object]:
        drawn.now = "tasks"
        return {"steps": {"receipts": [], "status": "done", "changes": ""}, "summary": "1 steps done"}

    monkeypatch.setattr(worker, "steps", steps)
    reply = worker.batch(worker.Session(), drawn, 7, {"steps": [{"op": "press", "title": "Tasks"}], "after": "film"})

    assert taken[0] == "home" and taken[-1] == "tasks"
    assert reply["image"] in reply["text"] and Path(reply["image"]).exists()


def _closing(drawn: _Drawn) -> list[int]:
    """The drawn house whose window goes away with the input, as Send, Save or Close does."""
    _seeing(drawn)
    closed: list[int] = []
    image, seen = drawn._window_image, drawn.see

    def shoot(window: int, **how: object) -> object:
        if closed:
            raise MacOSError("window 1 is gone")
        return image(window, **how)

    def see(app: object, **how: object) -> dict[str, object]:
        if closed:
            raise MacOSError("window 1 is gone")
        return seen(app, **how)

    drawn._window_image, drawn.see = shoot, see
    return closed


@pytest.mark.parametrize("after", ["film", "see"])
def test_an_action_that_closes_its_window_still_comes_back_with_its_receipt(drawn: _Drawn, after: str) -> None:
    """A picture of the closed window raised, and the agent, given no receipt, might press Send again."""
    closed = _closing(drawn)

    def send(states: dict) -> dict[str, object]:
        closed.append(1)
        return {"summary": "press sent", "receipt": {"op": "press", "target": {"app": {"pid": 7}}, "request": {}}}

    reply = worker.observed(drawn, 7, None, after, send)

    assert reply["receipt"]["op"] == "press" and reply["text"].startswith("press sent")
    assert ("Not pictured: just after (window 1 is gone), settled" if after == "film" else "No picture after it: window 1 is gone") in reply["text"]


@pytest.mark.parametrize("after", ["film", "see"])
def test_a_batch_that_closes_its_window_still_comes_back_with_what_it_did(drawn: _Drawn, after: str, monkeypatch: pytest.MonkeyPatch) -> None:
    closed = _closing(drawn)

    def steps(mac: object, app: object, values: object, looks: object) -> dict[str, object]:
        closed.append(1)
        return {"steps": {"receipts": [], "status": "done", "changes": ""}, "summary": "2 steps done"}

    monkeypatch.setattr(worker, "steps", steps)
    reply = worker.batch(worker.Session(), drawn, 7, {"steps": [{"op": "press", "title": "Send"}], "after": after})

    assert reply["text"].startswith("2 steps done") and "window 1 is gone" in reply["text"]


@pytest.mark.parametrize(("mark", "said"), [
    ((60, 40, 10, 10, 90), "differs from"),
    (None, "no place differs"),
])
def test_a_picture_compared_with_an_earlier_one_says_where_they_differ(tmp_path: Path, mark: tuple[int, ...] | None, said: str) -> None:
    """Agents pictured two windows back to back and compared them by eye, 65 times since September."""
    earlier = _picture(tmp_path / "a.png")
    now = _picture(tmp_path / "b.png", *([mark] if mark else []))
    mac = SimpleNamespace(see=lambda app, **how: {"path": str(now), "window_id": 3})

    reply = worker.read_window(worker.Session(), mac, "App", {"against": str(earlier)})

    assert said in reply["text"]
    assert reply["image"] == str(now)  # the picture clicks are measured on, never the sheet
    if mark is not None:
        assert "x 56-72, y 40-56" in reply["text"] and "not to click on" in reply["text"]


def test_pictures_of_two_sizes_are_shown_side_by_side(tmp_path: Path) -> None:
    earlier = _picture(tmp_path / "a.png", size=(100, 60))
    now = _picture(tmp_path / "b.png")
    mac = SimpleNamespace(see=lambda app, **how: {"path": str(now)})

    assert "different sizes" in worker.read_window(worker.Session(), mac, "App", {"against": str(earlier)})["text"]


def test_a_picture_is_never_compared_with_a_path_that_is_not_absolute() -> None:
    mac = SimpleNamespace(see=lambda app, **how: pytest.fail("pictured"))
    with pytest.raises(MacOSError, match="absolute path"):
        worker.read_window(worker.Session(), mac, "App", {"against": "a.png"})


def test_unparameterized_tour_visits_only_structural_screens_never_heuristic_named_content_buttons(
    drawn: _Drawn,
) -> None:
    """Heuristic 'named' content buttons in a page body stay reachable by mac_goto,
    but unparameterized mac_tour only auto-tours structural navigation."""
    (drawn.bundle / "Contents/Resources/screens.json").write_text(json.dumps({"screens": []}))

    def tree(root: int, **how: object) -> _TreeSnapshot:
        frame = {"x": 0.0, "y": 0.0, "width": 80.0, "height": 20.0}
        chosen = {"home": "Home", "tasks": "Tasks"}.get(drawn.now, "")
        heading = drawn.now.capitalize()
        nodes: list[dict[str, object]] = [
            {"depth": 0, "role": "AXWindow", "title": "App"},
            {"depth": 1, "role": "AXToolbar"},
            {"depth": 2, "role": "AXButton", "title": "Home", "selected": chosen == "Home", "frame": frame},
            {"depth": 2, "role": "AXButton", "title": "Tasks", "selected": chosen == "Tasks", "frame": frame},
            {"depth": 1, "role": "AXGroup"},
            {"depth": 2, "role": "AXHeading", "description": heading, "frame": frame},
            *({"depth": 2, "role": "AXButton", "title": f"{heading} item {n}", "frame": frame} for n in range(4)),
        ]
        if drawn.now == "home":
            nodes.append({"depth": 2, "role": "AXButton", "title": "Rules", "frame": frame})
        return _TreeSnapshot(
            [{**node, "element_index": drawn._remember_element(object())} for node in nodes],
            node_cut=False, depth_cut=False, read_cut=False,
        )

    drawn._snapshot_tree = tree  # type: ignore[method-assign]
    drawn.doors["Rules"] = "rules"
    guide = Guide(drawn, "House")
    drawn.do_by_hand(guide, "Tasks")
    drawn.now = "home"
    drawn.do_by_hand(guide, "Rules")
    drawn.now = "home"
    drawn.pressed.clear()

    assert guide.names() == ["Rules", "Tasks"]
    assert guide.tour_names() == ["Tasks"]

    reply = tour.run(guide)
    assert reply["screens"] == 1
    assert drawn.pressed == ["Tasks"]
