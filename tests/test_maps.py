"""The app map: which presses it keeps as ways, and what `Guide.go` sends."""

from __future__ import annotations

import gzip
import json
import random
from pathlib import Path

import pytest

from macos_harness import maps, worker
from macos_harness.errors import MacOSError
from macos_harness.macos import MacOS, _TreeSnapshot
from macos_harness.maps import Guide, Look, Map, leads

# Every page of a real app with made-up data, as Accessibility gave them; "Tasks"
# opens on its "I owe" tab, so those two are one screen.
_PAGES = json.loads(gzip.decompress((Path(__file__).parent / "data/sona-pages.json.gz").read_bytes()))
_ONE_SCREEN = {"Tasks", "Tasks > I owe"}


@pytest.mark.parametrize("seed", range(20))
def test_every_page_of_a_real_app_is_a_screen_of_its_own_in_whatever_order_they_are_learned(seed: int) -> None:
    looks = {name: Look(nodes, 2 if name.startswith("Settings") else 1) for name, nodes in _PAGES.items()}
    order = list(looks)
    random.Random(seed).shuffle(order)
    learned = Map()
    for before, name in zip([order[-1], *order], order, strict=False):
        learned.learn(looks[before], "link", f"sona://{name}", name, looks[name])

    taken_for = {name: learned.find(look.view) for name, look in looks.items()}

    assert None not in taken_for.values()
    alike = {frozenset(b for b in looks if taken_for[b] is taken_for[a]) for a in looks}
    assert [set(names) for names in alike if len(names) > 1] == [_ONE_SCREEN]


_FRAME = {"x": 0.0, "y": 0.0, "width": 100.0, "height": 20.0}


def _look(title: str = "App", tab: str = "", controls: str = "", heading: str = "", window: int = 1) -> Look:
    """A window with tabs of which ``tab`` is chosen, ``controls`` and a ``heading``."""
    nodes: list[dict[str, object]] = [{"depth": 0, "role": "AXWindow", "title": title}, {"depth": 1, "role": "AXToolbar"}]
    nodes += [{"depth": 2, "role": "AXButton", "title": each, "selected": each == tab, "frame": _FRAME} for each in _TABS]
    nodes += [{"depth": 1, "role": "AXCheckBox", "title": each, "frame": _FRAME} for each in controls.split()]
    nodes += [{"depth": 1, "role": "AXHeading", "description": heading}] if heading else []
    return Look(nodes, window)


_TABS = ("Home", "Tasks", "Light", "Dark")


@pytest.mark.parametrize(("label", "before", "after", "how"), [
    ("About", _look("Settings"), _look("About"), "named"),
    ("Tasks", _look(tab="Home", controls="a b c d"), _look(tab="Tasks", controls="e f g h"), "chosen"),
    ("Settings…", _look(), _look("Vocabulary", window=2), "opened"),
    # An option, not a tab: the choice moved and the screen stayed.
    ("Dark", _look(tab="Light", controls="a b c d"), _look(tab="Dark", controls="a b c d"), None),
    # Something opened, and nothing says that is all the press did.
    ("Forget this device", _look(), _look("Devices", window=2), None),
    ("Capture current app", _look(), _look("Rules", window=2), None),
    # A label that does something, even when a screen of its name opens.
    ("Delete", _look(), _look("Delete", window=2), None),
    ("New Message", _look(), _look("New Message", window=2), None),
    ("Record…", _look(), _look("Shortcut", window=2), None),
    # The page already said the name.
    ("Sync", _look(controls="a b", heading="Sync"), _look(controls="c d", heading="Sync"), None),
])
def test_a_press_is_a_way_only_when_the_screen_shows_that_going_there_is_all_it_did(
    label: str, before: Look, after: Look, how: str | None,
) -> None:
    assert leads(before.view, after.view, label) == how


# --- going, in an app that answers presses ------------------------------


def _screen(title: str, *buttons: str, chosen: str = "", heading: str = "", over: str = "") -> list[dict[str, object]]:
    """A window with a sidebar of ``buttons`` and a page saying ``heading``, a sheet ``over`` it."""
    frame = _FRAME
    nodes: list[dict[str, object]] = [{"depth": 0, "role": "AXWindow", "title": title}, {"depth": 1, "role": "AXSplitGroup"}]
    nodes += [{"depth": 2, "role": "AXButton", "title": label, "selected": label == chosen, "frame": frame} for label in buttons]
    nodes += [{"depth": 2, "role": "AXHeading", "description": heading, "frame": frame}]
    nodes += [{"depth": 2, "role": "AXCheckBox", "title": f"{heading} option {n}", "frame": frame} for n in range(4)]
    nodes += [{"depth": 1, "role": "AXSheet", "description": over}] if over else []
    return nodes


_SIDEBAR = ("Home", "Tasks", "People", "Settings…", "Delete all")
_HOUSE = {
    "home": _screen("App", *_SIDEBAR, chosen="Home", heading="Home"),
    "tasks": _screen("App", *_SIDEBAR, chosen="Tasks", heading="Tasks"),
    "people": _screen("App", *_SIDEBAR, chosen="People", heading="People"),
    "rules": _screen("App", "Leave rules", heading="Rules"),
    "people, asking": _screen("App", *_SIDEBAR, chosen="People", heading="People", over="Discard your changes?"),
    "loading": _screen("App", *_SIDEBAR, heading="Loading"),
    "home, syncing": [*_screen("App", *_SIDEBAR, chosen="Home", heading="Home"), {"depth": 1, "role": "AXButton", "title": "Syncing"}],
    "settings, general": _screen("Settings", "Settings…", "General", "Vocabulary", chosen="General", heading="General"),
    "settings, vocabulary": _screen("Settings", "Settings…", "General", "Vocabulary", chosen="Vocabulary", heading="Vocabulary"),
}


class _House(MacOS):
    """`MacOS` over one app of four screens: ``doors`` says where a press of a
    label leads, and ``pressed`` keeps every label pressed."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(agent_id="agent")
        self.now = "home"
        self.doors = {
            "Home": "home", "Tasks": "tasks", "People": "people", "Settings…": "settings, general",
            "General": "settings, general", "Vocabulary": "settings, vocabulary",
        }
        self.bundle: Path | None = None
        self.bundle_id = "com.example.house"
        self.pressed: list[str] = []
        self.memory_dir = tmp_path
        house = self

        class _Do:
            def press(self, *, element: dict[str, object], app: int) -> None:
                label = str(element["title"])
                house.pressed.append(label)
                house.now = house.doors.get(label, house.now)

        self.do = _Do()

    def status(self, app: object) -> dict[str, object]:
        return {"app": {"pid": 7, "path": self.bundle and str(self.bundle), "name": "House", "bundle_id": self.bundle_id}}

    def windows(self, app: object, **_: object) -> list[dict[str, object]]:
        return [{"window_id": self._window(), "on_screen": True, "layer": 0}]

    def _window(self) -> int:
        return 2 if self.now.startswith("settings") else 1

    def _running_applications(self) -> list[object]:
        return []

    def _frontmost_app(self) -> None:
        return None

    def _open_documents(self, pid: int, links: list[str], *, timeout: float) -> int:
        self.pressed += links
        self.now = self.doors.get(links[0], self.now)
        return pid

    def list_screens(self, tmp_path: Path, listed: object) -> None:
        """Give the app a bundle that lists its screens."""
        self.bundle = tmp_path / "House.app"
        (self.bundle / "Contents/Resources").mkdir(parents=True)
        (self.bundle / "Contents/Resources/screens.json").write_text(json.dumps(listed))

    def _ensure_accessibility(self) -> None:
        return None

    def _resolve_app(self, query: object) -> tuple[None, dict[str, object]]:
        return None, {"pid": 7, "name": "House"}

    def _state_window(self, pid: int, window_id: int | None) -> int:
        return self._window()

    def _window_geometry(self, window: int) -> tuple[None, bool]:
        return None, False

    def _snapshot_tree(self, root: int, **_: object) -> _TreeSnapshot:
        nodes = [{**node, "element_index": self._remember_element(object())} for node in _HOUSE[self.now]]
        return _TreeSnapshot(nodes, node_cut=False, depth_cut=False, read_cut=False)

    def _memory_place(self, pid: int) -> tuple[Path, str, int, float]:
        return self.memory_dir, "agent", pid, 1.5

    def _ax_window_id(self, window: int) -> int:
        return window

    def do_by_hand(self, guide: Guide, label: str) -> None:
        """An agent's own press, as the worker tells the guide of it."""
        before = self.state(7)
        self.now = self.doors.get(label, self.now)
        guide.learn(before, {
            "op": "press", "outcome": "done", "target": {"role": "AXButton", "title": label},
        }, self.state(7))


def _steps(mac: _House, guide: Guide, *labels: str) -> None:
    """A batch, as the worker tells the guide of one: all sent, then learned."""
    looks = [mac.state(7)]
    for label in labels:
        mac.now = mac.doors[label]
        looks.append(mac.state(7))
    for before, label, after in zip(looks, labels, looks[1:], strict=False):
        receipt = {"op": "press", "outcome": "done", "target": {"role": "AXButton", "title": label}}
        guide.learn(before, receipt, after, sure=False)


@pytest.fixture
def house(tmp_path: Path) -> tuple[_House, Guide]:
    mac = _House(tmp_path)
    guide = Guide(mac, "House")
    for label in ("Tasks", "People", "Home"):
        mac.do_by_hand(guide, label)
    return mac, guide


def test_a_screen_reached_by_hand_once_is_one_call_away_for_every_agent(house) -> None:
    mac, _ = house
    mac.now = "people"

    arrival = Guide(mac, "House").go("tasks")

    assert (arrival.ok, mac.now, mac.pressed) == (True, "tasks", ["Tasks"])


def test_a_screen_behind_another_window_of_the_app_is_told_with_how_to_look_at_it(house) -> None:
    """A plain look at the app is of the window in front, and agents took it for the page they went to."""
    mac, _ = house
    mac.windows = lambda app, **_: [{"window_id": each, "on_screen": True, "layer": 0} for each in (9, 1)]
    mac._state_window = lambda pid, window_id: window_id or 1

    behind = worker.go(worker.Session(), mac, 7, {"screen": "Tasks"})["text"]
    del mac.windows
    front = worker.go(worker.Session(), mac, 7, {"screen": "People"})["text"]

    assert "covers it; the text below is this one's, read all the same, and other calls reach it with window_id 1" in behind
    assert "covers it" not in front


def _long_sidebar(mac: _House) -> None:
    """Many controls every screen shows, so how one screen differs from the last reads shorter than it."""
    read = mac._snapshot_tree

    def longer(root: int, **how: object) -> _TreeSnapshot:
        tree = read(root, **how)
        tree.nodes[2:2] = [
            {"depth": 2, "role": "AXCheckBox", "title": f"Pinned {n} " + "and a long caption " * 12, "frame": _FRAME, "element_index": mac._remember_element(object())}
            for n in range(3)
        ]
        return tree

    mac._snapshot_tree = longer


@pytest.fixture
def long_house(tmp_path: Path) -> _House:
    mac = _House(tmp_path)
    _long_sidebar(mac)
    guide = Guide(mac, "House")
    for label in ("Tasks", "People", "Home"):
        mac.do_by_hand(guide, label)
    str(mac.state(7))  # a first look, so the next reads come as differences
    return mac


def test_screens_visited_in_one_call_each_read_whole_with_what_all_show_printed_once(long_house: _House) -> None:
    """Agents asked to quote each page read them again whole when a page came as its difference from the last."""
    mac = long_house

    text = worker.go(worker.Session(), mac, 7, {"screen": "Tasks", "then": ["People", "Home"]})["text"]

    for heading in ("Tasks", "People", "Home"):
        assert f'heading "{heading}"' in text
        assert f'checkBox "{heading} option 0"' in text
    for shared in ('button "Delete all"', 'checkBox "Pinned 2 '):
        assert len([line for line in text.split("\n") if shared in line]) == 1
    assert text.index("Delete all") < text.index("Tasks in")
    assert text.count('House window "App" (window_id 1)') == 4
    assert "Changes since" not in text and '"after": "see"' not in text


def test_one_screen_gone_to_is_read_whole_after_a_look_at_another(long_house: _House) -> None:
    mac = long_house

    text = worker.go(worker.Session(), mac, 7, {"screen": "Tasks"})["text"]

    assert 'checkBox "Pinned 0 ' in text and 'checkBox "Tasks option 0"' in text and "Changes since" not in text
    assert "Every screen below" not in text  # one screen shares nothing with another


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("why", ["unseen", "not in the window", "another window"])
def test_an_id_refused_before_anything_is_sent_comes_back_with_the_window_to_pick_from(house, batch: bool, why: str) -> None:
    """Agents read the window again after every refused id, a turn each: 80 in the Cua bench runs."""
    mac, _ = house
    str(mac.state(7))
    mac.now = "tasks"
    option = next(number for number, line in mac.state(7).lines.items() if "Tasks option 0" in line)
    pressed, window = {"unseen": (option, None), "not in the window": (999, None), "another window": (option, 1)}[why]
    if why == "another window":
        mac._state_window = lambda pid, window_id: window_id or 2  # the front window is another one, 2
    sent: list[object] = []
    mac.do.steps = lambda calls, app: sent.append(calls)
    step = {"state_id": pressed, **({"window_id": window} if window else {})}

    with pytest.raises(worker.Unpicked) as refused:
        if batch:
            worker.batch(worker.Session(), mac, 7, {"steps": [{"op": "press", **step}]})
        else:
            worker.observed(mac, 7, window, "changes", lambda states: worker.targeted(mac, 7, dict(step), states))

    assert sent == [] and mac.pressed == []
    assert "pick again" in refused.value.changes and f'[{option}] checkBox "Tasks option 0"' in refused.value.changes
    assert worker.held(mac, 7, option, window)["title"] == "Tasks option 0"


@pytest.mark.parametrize(("verb", "args"), [("state", {}), ("goto", {"screen": "Tasks"})])
def test_a_call_looks_for_its_app_by_name_once(house, verb: str, args: dict[str, object]) -> None:
    """Each look for an app by name walks every running app, 15 ms; an action did it five or six times."""
    mac, _ = house
    asked: list[object] = []
    status, resolve = mac.status, mac._resolve_app
    mac.status = lambda app: (asked.append(app), status(app))[1]
    mac._resolve_app = lambda app: (asked.append(app), resolve(app))[1]
    session = worker.Session(macs={"agent": mac})

    worker.run(session, {"verb": verb, "app": "House", "agent_id": "agent", "args": args})

    assert [app for app in asked if isinstance(app, str)] == ["House"]


@pytest.mark.parametrize("verb", ["see", "tour", "launch", "windows", "script", "sdef", "route"])
def test_a_call_that_may_start_the_app_or_warn_of_a_copy_keeps_its_name(house, verb: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A tour starts the app again and launch one not running; see by name warns of a second copy, by pid it cannot."""
    mac, _ = house
    given: list[object] = []
    monkeypatch.setitem(worker.READS, verb, lambda session, mac, app, values: (given.append(app), {"text": ""})[1])
    monkeypatch.setattr(worker, "route", lambda session, mac, agent, app, values: (given.append(app), {})[1])
    monkeypatch.setattr(worker, "shown_route", lambda reply: {**reply, "text": ""})
    args = {"action": "list"} if verb == "route" else {"source": "1"} if verb == "script" else {}

    worker.run(worker.Session(macs={"agent": mac}), {"verb": verb, "app": "House", "agent_id": "agent", "args": args})

    assert given == ["House"]


def test_going_where_the_app_already_is_sends_nothing(house) -> None:
    mac, guide = house

    assert guide.go("Home").ok
    assert mac.pressed == []


def test_an_unknown_name_sends_nothing_and_names_what_there_is(house) -> None:
    mac, guide = house

    with pytest.raises(MacOSError, match="Nothing was sent. House has: Home, People, Tasks"):
        guide.go("Calendar")
    assert mac.pressed == []


def test_a_press_that_does_something_is_never_kept(house) -> None:
    mac, guide = house
    mac.doors["Delete all"] = "rules"

    mac.do_by_hand(guide, "Delete all")

    assert guide.names() == ["Home", "People", "Tasks"]


def test_a_way_that_leads_elsewhere_stops_there_and_is_kept_as_leading_there(house) -> None:
    mac, guide = house
    mac.doors["Tasks"] = "people"

    first = guide.go("Tasks")

    assert (first.ok, mac.now, mac.pressed) == (False, "people", ["Tasks"])
    assert guide.names() == ["Home", "People"]


def test_a_way_whose_control_is_gone_is_forgotten_the_second_time(house) -> None:
    mac, guide = house
    read = mac._snapshot_tree

    def without_tasks(root: int, **how: object) -> object:
        """The button shows until it is about to be pressed."""
        tree = read(root, **how)
        mac.reads = getattr(mac, "reads", 0) + 1
        if mac.reads % 2 == 0:
            tree.nodes[:] = [node for node in tree.nodes if node.get("title") != "Tasks"]
        return tree

    mac._snapshot_tree = without_tasks
    for _ in range(2):
        mac.reads = 0
        assert guide.go("Tasks").steps == ()

    assert guide.names() == ["Home", "People"]


def test_a_way_too_slow_for_a_short_wait_is_kept(house) -> None:
    mac, guide = house
    del mac.doors["Tasks"]

    for _ in range(3):
        assert guide.go("Tasks", timeout=0.1).ok is False

    assert guide.names() == ["Home", "People", "Tasks"]


def test_a_step_that_shows_another_known_screen_goes_on_from_there(house) -> None:
    """Settings opens on the page shown last, so its button leads to any of them."""
    mac, guide = house
    mac.doors["Settings…"] = "settings, vocabulary"
    for label in ("Settings…", "General", "Vocabulary"):
        mac.do_by_hand(guide, label)
    mac.now, mac.doors["Settings…"] = "home", "settings, general"

    arrival = guide.go("Vocabulary")

    assert (arrival.ok, mac.now, mac.pressed) == (True, "settings, vocabulary", ["Settings…", "Vocabulary"])
    for _ in range(3):
        mac.now = "home"
        assert guide.go("Vocabulary").ok


def test_nothing_is_pressed_under_an_open_sheet(house) -> None:
    mac, guide = house
    mac.now = "people, asking"

    arrival = guide.go("Tasks")

    assert (arrival.ok, arrival.steps, mac.pressed) == (False, (), [])


_LISTED = {"screens": [
    {"name": "General", "in": "Settings", "link": "house://general"},
    {"name": "Vocabulary", "in": "Settings", "link": "house://vocabulary"},
]}


def test_a_link_that_opens_another_page_is_no_arrival(tmp_path: Path) -> None:
    mac = _House(tmp_path)
    mac.list_screens(tmp_path, _LISTED)
    mac.doors["house://vocabulary"] = "settings, general"

    assert Guide(mac, "House").go("Vocabulary").ok is False

    mac.now, mac.doors["house://vocabulary"] = "home", "settings, vocabulary"
    assert Guide(mac, "House").go("Vocabulary").ok is True


def test_a_link_the_app_ignores_is_no_arrival_and_takes_no_screens_name(house, tmp_path: Path) -> None:
    """The page changed a little by itself, and Home was kept as Vocabulary."""
    mac, _ = house
    mac.list_screens(tmp_path, _LISTED)
    mac.doors["house://vocabulary"] = "home, syncing"
    guide = Guide(mac, "House")

    assert guide.go("Vocabulary").ok is False
    assert "Home" in guide.names()


@pytest.mark.parametrize("meanwhile", ["loading", "home, syncing"])
def test_a_way_to_a_page_that_loads_slowly_is_kept(house, meanwhile: str) -> None:
    mac, guide = house
    mac.doors["Tasks"] = meanwhile

    for _ in range(2):
        mac.now = "home"
        assert guide.go("Tasks").ok is False

    assert "Tasks" in guide.names()


def test_a_window_that_does_not_read_after_a_press_does_not_lose_where_it_led(house) -> None:
    mac, guide = house
    read, failing = mac.state, [True]

    def state(app: int, **how: object) -> object:
        if mac.now == "tasks" and failing:
            failing.pop()
            raise MacOSError("no window to read")
        return read(app, **how)

    mac.state = state

    assert guide.go("Tasks").ok


def test_a_row_of_data_is_no_screen(house) -> None:
    """A conversation's label is what someone wrote."""
    row = [{"depth": 0, "role": "AXWindow", "title": "Messages"}, {"depth": 1, "role": "AXList"},
           {"depth": 2, "role": "AXCell", "description": "Dana, are the results back?"}]

    assert Look(row).is_way(2) is False


def test_a_link_is_not_sent_while_a_second_copy_could_take_it(tmp_path: Path) -> None:
    mac = _House(tmp_path)
    mac.list_screens(tmp_path, _LISTED)
    copy = type("App", (), {"bundleIdentifier": lambda self: "com.example.house"})
    mac._running_applications = lambda: [copy(), copy()]

    assert Guide(mac, "House").go("Vocabulary").ok is False
    assert mac.pressed == []


def test_each_step_of_a_batch_is_kept_with_the_screen_it_showed(house) -> None:
    mac, guide = house

    _steps(mac, guide, "Tasks", "People", "Home")
    mac.now = "people"

    assert guide.go("Tasks").ok
    assert mac.pressed == ["Tasks"]


@pytest.mark.parametrize("broken", ["map", "screens"])
def test_a_file_that_does_not_read_never_makes_a_sent_action_look_failed(tmp_path: Path, broken: str) -> None:
    mac = _House(tmp_path)
    if broken == "screens":
        mac.list_screens(tmp_path, {"screens": [{"name": "General"}]})
    else:
        (maps.config_dir() / "maps").mkdir(parents=True)
        (maps.config_dir() / "maps/com.example.house-app.json").write_text('{"schema": 1, "screens": [{"id": 1}]}')
    before, mac.now = mac.state(7), "tasks"
    receipt = {"op": "press", "outcome": "done", "target": {"role": "AXButton", "title": "Tasks"}}

    worker.learned(worker.Session(), mac, 7, before, {"receipt": receipt}, mac.state(7))

    mac.now = "home"
    if broken == "map":
        assert Guide(mac, "House").go("Tasks").ok


def test_what_a_window_says_stays_out_of_the_file_but_for_the_names_pressed(house, tmp_path: Path) -> None:
    [kept] = (maps.config_dir() / "maps").glob("*.json")
    text = kept.read_text()

    assert "People" in text
    assert "option" not in text and "Delete all" not in text and "App" not in text


def test_a_password_managers_windows_are_never_kept(tmp_path: Path) -> None:
    mac = _House(tmp_path)
    mac.status = lambda app: {"app": {"pid": 7, "path": None, "name": "Passwords", "bundle_id": "com.apple.Passwords"}}
    guide = Guide(mac, "Passwords")

    mac.do_by_hand(guide, "Tasks")

    assert guide.names() == []
    assert not (maps.config_dir() / "maps").exists()


def test_non_tab_axlist_children_are_never_ways_while_tab_group_list_tabs_are() -> None:
    """User data cards rendered as AXButton/AXLink inside AXList must never be saved in maps/*.json."""
    cards = Look([
        {"depth": 0, "role": "AXWindow", "title": "Notes"},
        {"depth": 1, "role": "AXList"},
        {"depth": 2, "role": "AXButton", "title": "Dana: Q4 salary review"},
    ])
    tabs = Look([
        {"depth": 0, "role": "AXWindow", "title": "Settings"},
        {"depth": 1, "role": "AXTabGroup"},
        {"depth": 2, "role": "AXList"},
        {"depth": 3, "role": "AXButton", "title": "General"},
    ])

    assert cards.is_way(2) is False
    assert tabs.is_way(3) is True


@pytest.mark.parametrize("label", [
    "Checkout", "Deploy", "Deploying", "Deployed", "Deploys",
    "Syncing", "Refund", "Transfer", "Redeem", "Claiming",
    "Book", "Reserve", "Enroll", "Register", "Complete",
    "Finishes", "Proceed", "Executing", "Trigger", "Clean",
    "Wiping", "Restored", "Revert", "Rebuilding", "Upgrades",
    "Updating", "Charged", "Stopped",
])
def test_mutating_deed_verbs_and_their_ing_ed_s_inflections_are_never_ways(label: str) -> None:
    assert leads(_look("Home"), _look(label, window=2), label) is None
