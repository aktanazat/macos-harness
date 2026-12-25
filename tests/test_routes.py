"""Route contracts through real Operations and an in-memory app."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_ops import FakeHost, FormHost, _SleepClock

from macos_harness import (
    Acted,
    ErrorCode,
    HandoffReason,
    HumanHandoff,
    MacOSError,
    OperationError,
    Outcome,
    Present,
    equals,
    gone,
    present,
)
from macos_harness.controls import Accessibility
from macos_harness.macos import _AX_SEARCH_ROLES, MacOS, _AppIdentity
from macos_harness.ops import Operations
from macos_harness.routes import Routes, _bound, _Input, _Locator, _told, _Tree

_APP = "com.example.demo"


class RouteHost(FakeHost):
    def __init__(self) -> None:
        super().__init__()
        self.clock = _SleepClock()
        self.do = Operations(self, _monotonic=self.clock.monotonic, _sleep=self.clock.sleep)
        self.route = Routes(self)
        self.identity = _AppIdentity(41, _APP, 1000.0, "Demo", None)
        self.version = ("1", "10")
        self.page = 0
        self.pressed_pages: list[int] = []
        self.stuck_at: int | None = None
        self.replace_at: int | None = None
        self.goal_error: MacOSError | None = None
        self.enhanced = False
        self.identity_delay = 0.0

    def _process_identity(self, query: str | int) -> _AppIdentity:
        return self.identity

    def _same_process(self, expected: _AppIdentity) -> bool:
        self.clock.sleep(self.identity_delay)
        return MacOS._same_process(self, expected)

    def _bundle_version(self, path: str | None) -> tuple[str | None, str | None]:
        return self.version

    def _validate_key(self, key: str) -> None:
        MacOS._validate_key(key)

    def ax_wait(self, **kwargs: object) -> dict[str, object]:
        self.wait_calls.append(dict(kwargs))
        if kwargs.get("enhance", True):
            self.enhanced = True
        identifier = kwargs.get("identifier")
        if identifier == "page-3" and self.goal_error is not None:
            raise self.goal_error
        if identifier not in (f"page-{self.page}", f"next-{self.page}", "value"):
            timeout = kwargs.get("timeout", 0.0)
            self.clock.sleep(timeout)
            raise MacOSError("No matching control", code=ErrorCode.TIMEOUT,
                             details={"timeout": timeout})
        return {**self.match, "identifier": identifier, "title": identifier}

    def ax_press(self, **kwargs: object) -> dict[str, object]:
        match = self.ax_wait(**kwargs)
        self.perform_action(7)
        return match

    def perform_action(self, element_index: int, action: str = "AXPress") -> None:
        super().perform_action(element_index, action)
        self.pressed_pages.append(self.page)
        if self.page != self.stuck_at:
            self.page += 1
        if self.page == self.replace_at:
            self.identity = self.identity._replace(launched_at=2000.0)

    def handoff(self, *, reason: HandoffReason | str, app: str | int) -> HumanHandoff:
        return HumanHandoff(reason=HandoffReason(reason), target_is_frontmost=app == self.identity.pid)


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RouteHost:
    monkeypatch.setenv("MACOS_HARNESS_HOME", str(tmp_path))
    return RouteHost()


def record_navigation(host: RouteHost) -> Path:
    with host.route.record("navigate", app=_APP,
                           entry=present(role="button", identifier="page-0"),
                           goal=present(role="button", identifier="page-3")) as rec:
        for page in range(3):
            rec.press(role="button", identifier=f"next-{page}",
                      postcondition=present(role="button", identifier=f"page-{page + 1}"))
    host.page = 0
    host.pressed_pages.clear()
    host.enhanced = False
    return rec.path


def test_route_keeps_the_mutating_failure_and_never_attempts_the_next_step(host: RouteHost) -> None:
    record_navigation(host)
    host.stuck_at = 1

    result = host.route.run("navigate", app=_APP)

    assert result.status == "diverged"
    assert result.at == "steps[1]"
    assert host.pressed_pages == [0, 1]
    assert [receipt.outcome for receipt in result.steps_run] == [Outcome.DONE, Outcome.FAILED]
    assert result.steps_run[-1].acted is Acted.YES
    assert result.steps_run[-1].error == result.error


def test_route_cannot_cross_to_a_replacement_process_with_the_same_pid(host: RouteHost) -> None:
    record_navigation(host)
    host.replace_at = 1

    result = host.route.run("navigate", app=_APP)

    assert result.status == "diverged"
    assert result.error["details"]["reason"] == "process_changed"
    assert host.pressed_pages == [0]
    assert len(result.steps_run) == 1
    assert result.steps_run[0].acted is Acted.YES


def test_caught_recording_failure_preserves_the_existing_route(host: RouteHost) -> None:
    path = record_navigation(host)
    original = path.read_bytes()
    host.goal_error = MacOSError("Arrival check refused", code=ErrorCode.AX_ERROR)

    with (
        pytest.raises(MacOSError, match="failed or empty recording"),
        host.route.record("navigate", app=_APP,
                          entry=present(role="button", identifier="page-0"),
                          goal=present(role="button", identifier="page-2")) as rec,
    ):
        rec.press(role="button", identifier="next-0",
                  postcondition=present(role="button", identifier="page-1"))
        with pytest.raises(OperationError, match="Arrival check refused"):
            rec.press(role="button", identifier="next-1",
                      postcondition=present(role="button", identifier="page-3"))

    assert path.read_bytes() == original
    assert host.pressed_pages == [0, 1]
    assert [receipt.outcome for receipt in rec.receipts] == [Outcome.DONE, Outcome.FAILED]


def test_a_bad_later_step_is_rejected_before_the_first_mutation(host: RouteHost) -> None:
    path = record_navigation(host)
    data = json.loads(path.read_text())
    data["steps"][2] = {"verb": "set", "target": data["steps"][2]["target"],
                        "value": ["not", "a", "value"], "attribute": "AXValue", "expect": None}
    path.write_text(json.dumps(data))

    result = host.route.run("navigate", app=_APP)

    assert result.status == "invalid"
    assert result.error["details"]["field"] == "value"
    assert host.pressed_pages == []
    assert result.steps_run == ()


def test_a_watched_secret_step_stops_the_run_for_the_person_before_later_steps(host: RouteHost) -> None:
    path = record_navigation(host)
    data = json.loads(path.read_text())
    data["steps"][1] = {"verb": "secret", "target": data["steps"][1]["target"], "expect": None}
    path.write_text(json.dumps(data))

    result = host.route.run("navigate", app=_APP)

    assert result.status == "handoff"
    assert result.at == "steps[1]"
    assert result.handoff == HumanHandoff(reason=HandoffReason.AUTHENTICATION_REQUIRED,
                                          target_is_frontmost=True)
    assert host.pressed_pages == [0]


def test_caught_bad_value_recording_attempt_does_not_replace_a_saved_route(host: RouteHost) -> None:
    path = record_navigation(host)
    original = path.read_bytes()

    with (
        pytest.raises(MacOSError, match="failed or empty recording"),
        host.route.record("navigate", app=_APP,
                          entry=present(role="button", identifier="page-0"),
                          goal=present(role="button", identifier="page-0")) as rec,
        pytest.raises(MacOSError, match="only boolean and numeric"),
    ):
        rec.set(["not", "a", "value"], role="button", identifier="value")

    assert path.read_bytes() == original
    assert host.value is False


@pytest.mark.parametrize("refused", [
    lambda rec: rec.fill("unknown", identifier="page-0"),
    lambda rec: rec.toggle("yes", role="button", identifier="value"),
])
def test_a_recording_goes_on_after_a_step_refused_before_sending(
    host: RouteHost, refused: Callable[[object], object],
) -> None:
    with host.route.record("navigate", app=_APP,
                           entry=present(role="button", identifier="page-0"),
                           goal=present(role="button", identifier="page-1")) as rec:
        with pytest.raises(MacOSError):
            refused(rec)
        assert host.pressed_pages == []
        rec.press(role="button", identifier="next-0",
                  postcondition=present(role="button", identifier="page-1"))

    assert host.pressed_pages == [0]
    assert rec.path is not None and rec.path.exists()


def test_dry_run_checks_only_current_targets_without_enabling_accessibility(host: RouteHost) -> None:
    record_navigation(host)

    result = host.route.run("navigate", app=_APP, dry_run=True)

    assert result.status == "planned"
    assert host.page == 0
    assert host.pressed_pages == []
    assert host.enhanced is False
    assert result.steps_run == ()


def test_an_already_satisfied_goal_does_not_repeat_navigation(host: RouteHost) -> None:
    record_navigation(host)
    host.page = 3

    result = host.route.run("navigate", app=_APP)

    assert result.status == "already"
    assert result.steps_run == ()
    assert host.pressed_pages == []


def record_dismissal(host: RouteHost) -> Path:
    with host.route.record("dismiss", app=_APP,
                           entry=present(role="button", identifier="page-0"),
                           goal=gone(role="button", identifier="page-3")) as rec:
        rec.press(role="button", identifier="next-0",
                  postcondition=present(role="button", identifier="page-1"))
    host.page = 0
    host.pressed_pages.clear()
    host.enhanced = False
    return rec.path


@pytest.mark.parametrize(
    ("route", "record", "code", "details"),
    [
        ("navigate", record_navigation, ErrorCode.TIMEOUT, {"timeout": 0.0, "complete": False}),
        ("navigate", record_navigation, ErrorCode.AX_ERROR, {"ax_error": -25204}),
        # One empty poll saw the match absent, but the confirming second poll never
        # ran: absence is unconfirmed, so the route may not replay its presses.
        ("dismiss", record_dismissal, ErrorCode.TIMEOUT,
         {"timeout": 0.1, "consecutive_empty_polls": 1}),
    ],
)
def test_an_unobserved_goal_cannot_authorize_navigation(
    host: RouteHost,
    route: str,
    record: Callable[[RouteHost], Path],
    code: ErrorCode,
    details: dict[str, object],
) -> None:
    record(host)
    refused = MacOSError("Goal read refused", code=code, details=details)
    host.goal_error = refused
    host.gone_error = refused

    result = host.route.run(route, app=_APP)

    assert result.status == "diverged"
    assert result.at == "goal"
    assert result.error["code"] == code
    assert result.check.verified is False
    assert host.pressed_pages == []


def test_slow_identity_observation_cannot_extend_the_route_deadline(host: RouteHost) -> None:
    record_navigation(host)
    host.identity_delay = 0.06

    result = host.route.run("navigate", app=_APP, timeout=0.05)

    assert result.status == "diverged"
    assert result.error["details"]["reason"] == "deadline_exhausted_before_dispatch"
    assert host.pressed_pages == []


class FormRouteHost(FormHost):
    def __init__(self) -> None:
        super().__init__()
        self.identity = _AppIdentity(41, _APP, 1000.0, "Demo", None)
        self.clock = _SleepClock()
        self.do = Operations(self, _monotonic=self.clock.monotonic, _sleep=self.clock.sleep)
        self.route = Routes(self)

    def _process_identity(self, query: str | int) -> _AppIdentity:
        return self.identity

    def _same_process(self, expected: _AppIdentity) -> bool:
        return MacOS._same_process(self, expected)

    def _bundle_version(self, path: str | None) -> tuple[str | None, str | None]:
        return None, None


@pytest.fixture
def form_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FormRouteHost:
    monkeypatch.setenv("MACOS_HARNESS_HOME", str(tmp_path))
    return FormRouteHost()


def record_form(host: FormRouteHost) -> Path:
    with host.route.record("domain", app=_APP,
                           inputs={"domain": "recorded-domain-canary.invalid"},
                           entry=present(role="text field", identifier="domain"),
                           goal=equals(role="button", title="Check", attribute="AXEnabled", value=True)) as rec:
        rec.fill("domain", identifier="domain")
    return rec.path


def test_form_replay_uses_new_inputs_when_the_previous_goal_still_holds(form_host: FormRouteHost) -> None:
    record_form(form_host)

    result = form_host.route.run("domain", app=_APP, inputs={"domain": "new-domain.invalid"})

    assert form_host.model == "new-domain.invalid"
    assert result.status == "done"
    assert result.steps_run[0].verified is True


def test_recorded_forms_do_not_persist_the_entered_text(form_host: FormRouteHost) -> None:
    path = record_form(form_host)

    assert form_host.model == "recorded-domain-canary.invalid"
    assert "recorded-domain-canary.invalid" not in path.read_text()
    assert form_host.route.list(app=_APP)[0]["inputs"] == ["domain"]


class _BusyFormRouteHost(FormRouteHost):
    """A form whose person at the Mac keeps using it through the next
    ``busy`` waits for them, each the full 2.5 s on the route's clock."""

    def __init__(self) -> None:
        super().__init__()
        self.busy = 0
        self.refusals = 0

    def _yield_to_person(
        self, pid: int | None, operation: str, *, forward: bool = False, press: bool = False,
        closes_menus: bool = False,
    ) -> None:
        if self.refusals < self.busy:
            self.refusals += 1
            self.clock.sleep(2.5)
            raise MacOSError(
                "Someone is using this Mac's keyboard or mouse",
                code=ErrorCode.TIMEOUT,
                details={"reason": "person_active"},
            )


@pytest.fixture
def busy_form_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _BusyFormRouteHost:
    monkeypatch.setenv("MACOS_HARNESS_HOME", str(tmp_path))
    return _BusyFormRouteHost()


@pytest.mark.parametrize(
    ("busy", "status", "refusals", "model"),
    [
        (2, "done", 2, "new-domain.invalid"),
        (100, "diverged", 3, "recorded-domain-canary.invalid"),
    ],
    ids=["person-pauses", "route-time-runs-out"],
)
def test_replay_tries_a_step_again_while_the_person_at_the_mac_keeps_it_back(
    busy_form_host: _BusyFormRouteHost, busy: int, status: str, refusals: int, model: str,
) -> None:
    record_form(busy_form_host)
    busy_form_host.busy = busy

    result = busy_form_host.route.run("domain", app=_APP, timeout=6.0,
                                      inputs={"domain": "new-domain.invalid"})

    assert (result.status, busy_form_host.refusals, busy_form_host.model) == (status, refusals, model)


def test_a_recording_goes_on_after_a_step_the_person_at_the_mac_kept_back(
    busy_form_host: _BusyFormRouteHost,
) -> None:
    busy_form_host.busy = 1
    with busy_form_host.route.record("domain", app=_APP, inputs={"domain": "recorded.invalid"},
                                     entry=present(role="text field", identifier="domain"),
                                     goal=equals(role="button", title="Check", attribute="AXEnabled",
                                                 value=True)) as rec:
        with pytest.raises(OperationError):
            rec.fill("domain", identifier="domain")
        rec.fill("domain", identifier="domain")

    assert [receipt.acted for receipt in rec.receipts] == [Acted.NO, Acted.YES]
    assert rec.path is not None and rec.path.exists()


@pytest.mark.parametrize("failure", ["missing", "unknown", "control-character"])
def test_bad_form_inputs_stop_before_earlier_navigation(host: RouteHost, failure: str) -> None:
    path = record_navigation(host)
    data = json.loads(path.read_text())
    data["steps"].append({"verb": "fill", "parameter": "domain", "expect": None,
                          "target": {"role": "text field", "field": "identifier", "value": "domain"}})
    path.write_text(json.dumps(data))
    inputs = {} if failure == "missing" else {"domain": "new-domain.invalid"}
    if failure == "unknown":
        inputs["unknown"] = "unused"
    elif failure == "control-character":
        inputs["domain"] += "\n"

    result = host.route.run("navigate", app=_APP, inputs=inputs)

    assert result.status == "invalid"
    assert result.error["code"] == ErrorCode.BAD_REQUEST
    assert host.page == 0
    assert result.steps_run == ()


def test_a_route_runs_as_long_as_its_steps_take_without_a_timeout(host: RouteHost) -> None:
    """A route stopped at 30 s unless the caller passed a longer timeout;
    here each look at the app's identity takes 4 s."""
    record_navigation(host)
    host.identity_delay = 4.0

    result = host.route.run("navigate", app=_APP)

    assert result.status == "done"
    assert host.pressed_pages == [0, 1, 2]


def test_a_recording_lasts_as_long_as_its_steps_take_without_a_timeout(host: RouteHost) -> None:
    """A recording stopped at 30 s unless the caller passed a longer
    timeout."""
    host.identity_delay = 40.0

    assert record_navigation(host).exists()


def test_a_route_holds_any_number_of_steps(host: RouteHost) -> None:
    """A recording refused its 65th step, and a definition past 64 steps
    would not load."""
    with host.route.record("long", app=_APP,
                           entry=present(role="button", identifier="page-0"),
                           goal=present(role="button", identifier="page-70")) as rec:
        for page in range(70):
            rec.press(role="button", identifier=f"next-{page}",
                      postcondition=present(role="button", identifier=f"page-{page + 1}"))
    host.page = 0
    host.pressed_pages.clear()

    result = host.route.run("long", app=_APP)

    assert result.status == "done"
    assert host.pressed_pages == list(range(70))


def test_a_route_file_of_any_size_saves_and_loads(host: RouteHost) -> None:
    """A definition past 1 MiB would neither save nor load."""
    host.identity = host.identity._replace(name="Demo " + "x" * (1024 * 1024))
    path = record_navigation(host)

    result = host.route.run("navigate", app=_APP)

    assert path.stat().st_size > 1024 * 1024
    assert result.status == "done"


def test_watching_lasts_until_the_person_stops_it_by_default(
    host: RouteHost, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A watch ended on its own after 300 s. Starting one needs a real
    event tap, so this reads what `watch` is asked for."""
    asked: dict[str, object] = {}
    monkeypatch.setattr("macos_harness.watch.watch", lambda routes, name, **options: asked.update(options))

    host.route.watch("navigate", app=_APP, entry=present(role="button", identifier="page-0"),
                     goal=present(role="button", identifier="page-3"))

    assert asked["timeout"] is None


# --- an app of controls, for the steps that act on one control -----------


class _Node:
    """One control of `_Desk`'s app: its accessibility attributes by AX
    name, its frame, its children, and what pressing or clicking it does."""

    def __init__(self, role: str, *children: _Node, frame: tuple[float, float, float, float] = (10, 10, 80, 20),
                 press: Callable[[], None] | None = None, click: Callable[[], None] | None = None,
                 **attributes: object) -> None:
        self.role = role
        self.children = list(children)
        self.parent: _Node | None = None
        for child in children:
            child.parent = self
        self.frame = dict(zip(("x", "y", "width", "height"), map(float, frame), strict=True))
        self.press = press
        self.click = click
        self.attributes = attributes

    def add(self, *children: _Node) -> None:
        for child in children:
            child.parent = self
            self.children.append(child)


_FIELDS = {"title": "AXTitle", "description": "AXDescription", "identifier": "AXIdentifier",
           "subrole": "AXSubrole", "placeholder": "AXPlaceholderValue"}
# What MacOS.ax_wait matches exactly; the rest only a walk of the tree reads.
_EXACT = {"title", "description", "identifier"}


class _Desk(FakeHost):
    """The app the operations reach through the host interface: a window
    "Demo" of `_Node`s, the menu items in ``menus`` and what a menu search
    finds. Each press, click, key, typed text and pick goes on ``log`` and
    shows as the title of the static text ``last``."""

    def __init__(self, *controls: _Node) -> None:
        super().__init__()
        self.clock = _SleepClock()
        self.do = Operations(self, _monotonic=self.clock.monotonic, _sleep=self.clock.sleep)
        self.route = Routes(self)
        self.identity = _AppIdentity(41, _APP, 1000.0, "Demo", None)
        self.ax = SimpleNamespace(_search_key=Accessibility._search_key)
        self.log: list[str] = []
        self.last = _Node("AXStaticText", AXIdentifier="last", AXTitle="start")
        self.window = _Node("AXWindow", self.last, *controls, frame=(0, 0, 800, 600), AXTitle="Demo")
        self.app = _Node("AXApplication", self.window)
        self.menus: dict[tuple[str, tuple[str | None, ...]], str] = {
            ("AXMenuBar", ("File", "New Note")): "new note",
            ("AXExtrasMenuBar", (None,)): "opened status item",
            ("AXExtrasMenuBar", (None, "Open Demo")): "opened demo",
        }
        self.searches: dict[str, list[tuple[str, ...]]] = {"new note": [("File", "New Note")]}
        self.aimed: _Node | None = None
        self.opening = 0
        # How many next searches the app cuts short, as one just woken does.
        self.cut_short = 0

    def did(self, what: str) -> None:
        self.log.append(what)
        self.last.attributes["AXTitle"] = what

    def button(self, what: str, **attributes: object) -> _Node:
        return _Node("AXButton", press=lambda: self.did(what), **attributes)

    # identity and person

    def _process_identity(self, query: str | int) -> _AppIdentity:
        return self.identity

    def _bundle_version(self, path: str | None) -> tuple[str | None, str | None]:
        return "1", "10"

    def handoff(self, *, reason: HandoffReason | str, app: str | int) -> HumanHandoff:
        return HumanHandoff(reason=HandoffReason(reason), target_is_frontmost=app == self.identity.pid)

    # the tree

    def _walk(self) -> list[tuple[_Node, int]]:
        found: list[tuple[_Node, int]] = []
        pending = [(self.app, 0)]
        while pending:
            node, depth = pending.pop()
            found.append((node, depth))
            pending.extend((child, depth + 1) for child in reversed(node.children))
        return found

    def _index(self, node: _Node) -> int:
        return self._remember_element(node)

    def _shown(self, node: _Node) -> bool:
        frame = node.frame
        if frame["width"] <= 0 or frame["height"] <= 0:
            return False
        holder = node.parent
        while holder is not None:
            if holder.role in ("AXScrollArea", "AXWindow"):
                outer = holder.frame
                if not (frame["y"] < outer["y"] + outer["height"] and outer["y"] < frame["y"] + frame["height"]):
                    return False
            holder = holder.parent
        return True

    def _match(self, node: _Node) -> dict[str, object]:
        return {"element_index": self._index(node), "pid": 41, "role": node.role, "frame": dict(node.frame),
                "app": dict(self.app_info), "actions": ["AXPress"] if node.press else [],
                **{field: node.attributes.get(attribute) for field, attribute in _FIELDS.items()}}

    def get_app_state(self, app: int, **options: object) -> dict[str, object]:
        nodes = [{**self._match(node), "depth": depth} for node, depth in self._walk()]
        return {"nodes": nodes, "coverage": {"complete": True}}

    def _candidates(self, query: Mapping[str, object]) -> list[_Node]:
        key = str(query.get("search_key", "AXAnyTypeSearchKey"))
        role = None if key == "AXAnyTypeSearchKey" else _AX_SEARCH_ROLES.get(key, key)
        return [node for node, _ in self._walk()
                if (role is None or node.role == role)
                and all(node.attributes.get(attribute) == query[field]
                        for field, attribute in _FIELDS.items()
                        if field in _EXACT and query.get(field) is not None)
                and (not query.get("visible_only", True) or self._shown(node))]

    def ax_wait(self, **query: object) -> dict[str, object]:
        if set(query) & (set(_FIELDS) - _EXACT):
            raise TypeError("ax_wait searches by title, identifier and description only")
        if self.cut_short:
            self.cut_short -= 1
            self.clock.sleep(0.1)
            raise MacOSError("The search was cut short", code=ErrorCode.TIMEOUT,
                             details={"timeout": float(query.get("timeout", 5.0)), "complete": False})
        found = self._candidates(query)
        if len(found) > 1:
            raise MacOSError(f"AX wait found {len(found)} matches", code=ErrorCode.BAD_REQUEST,
                             details={"count": len(found)})
        if not found:
            timeout = float(query.get("timeout", 5.0))
            self.clock.sleep(timeout)
            raise MacOSError("No matching control", code=ErrorCode.TIMEOUT,
                             details={"timeout": timeout, "polls": 1, "query": {}})
        return self._match(found[0])

    def ax_wait_gone(self, **query: object) -> None:
        if self._candidates(query):
            timeout = float(query.get("timeout", 5.0))
            self.clock.sleep(timeout)
            raise MacOSError("Still there", code=ErrorCode.TIMEOUT,
                             details={"timeout": timeout, "consecutive_empty_polls": 0})

    def ax_press(self, **query: object) -> dict[str, object]:
        match = self.ax_wait(**query)
        self.perform_action(int(match["element_index"]))
        return match

    def _element(self, element_index: int | Mapping[str, object]) -> object:
        if isinstance(element_index, Mapping):
            element_index = int(element_index["element_index"])
        return self.elements[element_index]

    def _element_pid(self, element: int | Mapping[str, object]) -> int | None:
        return 41

    def perform_action(self, element_index: int | Mapping[str, object], action: str = "AXPress") -> None:
        node = self._element(element_index)
        if node.press is None:
            raise MacOSError("The control has no AXPress", code=ErrorCode.UNSUPPORTED_OP)
        node.press()

    def get(self, element_index: int | Mapping[str, object], attribute: str = "AXValue") -> object:
        return self._element(element_index).attributes.get(attribute)

    def set(self, element_index: int | Mapping[str, object], value: object, attribute: str = "AXValue") -> None:
        node = self._element(element_index)
        node.attributes[attribute] = value
        self.log.append(f"set {node.attributes.get('AXIdentifier') or node.attributes.get('AXTitle')} {value}")

    # pointer, scrolling and windows

    def _element_point(self, element: object, pid: int, *, within: float) -> tuple[float, float]:
        self.aimed = self._element(element)
        frame = self.aimed.frame
        return frame["x"] + frame["width"] / 2, frame["y"] + frame["height"] / 2

    def _own_window(self, element: object, window_id: int | None) -> None:
        return None

    def _require_uncovered(self, element: object, pid: int, point: object, window_id: int) -> None:
        return None

    def _post_click(self, pid: int, point: tuple[float, float], window: object, *, button: str,
                    clicks: int, **options: object) -> None:
        assert self.aimed is not None
        action = self.aimed.click or self.aimed.press
        if action is not None:
            action()

    def _reveal_target(self, element: object, pid: int) -> tuple[int, int | None]:
        node = self._element(element)
        area = node.parent
        while area is not None and area.role != "AXScrollArea":
            area = area.parent
        return self._index(node), None if area is None else self._index(area)

    def _reveal(self, node: int, area: int | None, pid: int, deadline: object) -> dict[str, object]:
        shown = self.elements[node]
        if area is not None:
            shown.frame["y"] = self.elements[area].frame["y"] + 5
        self.log.append(f"revealed {shown.attributes.get('AXTitle')}")
        return dict(shown.frame)

    def windows(self, app: object = None, **options: object) -> list[dict[str, object]]:
        """The window server's list, which for ``opening`` more reads
        still has each window where it started to open from."""
        shift = 30.0 if self.opening else 0.0
        self.opening = max(0, self.opening - 1)
        return [{"window_id": 7000 + index, "title": window.attributes.get("AXTitle"),
                 "bounds": {**window.frame, "y": window.frame["y"] + shift}}
                for index, window in enumerate(self.app.children)]

    def _window_button(self, pid: int, action: str, *, window_id: int | None,
                       window_index: int) -> tuple[int, dict[str, object]]:
        entry = next(entry for entry in self.windows() if entry["window_id"] == window_id)
        window = self.app.children[int(entry["window_id"]) - 7000]

        def close() -> None:
            self.app.children.remove(window)
            self.log.append(f"{action} {window.attributes.get('AXTitle')}")

        return self._index(_Node("AXButton", press=close)), entry

    def _window_done(self, window: Mapping[str, object], action: str) -> bool:
        return all(entry["title"] != window["title"] for entry in self.windows())

    def _window_sheet(self, button: int) -> None:
        return None

    # menus, keys and text

    def _menu_item(self, pid: int, steps: Sequence[str | None], *, bar: str) -> dict[str, object]:
        what = self.menus.get((bar, tuple(steps)))
        if what is None:
            raise MacOSError("No such menu item", code=ErrorCode.ELEMENT_UNKNOWN)
        item = _Node("AXMenuItem", press=lambda: self.did(what), AXTitle=steps[-1])
        return {**self._match(item), "enabled": True}

    def _menu_find(self, pid: int, text: str) -> tuple[dict[str, object], dict[str, object]]:
        paths = self.searches.get(text.casefold(), [])
        if len(paths) != 1:
            raise MacOSError(f"{len(paths)} menu items match {text!r}",
                             code=ErrorCode.BAD_REQUEST if paths else ErrorCode.ELEMENT_UNKNOWN,
                             details={"count": len(paths)})
        return self._menu_item(pid, paths[0], bar="AXMenuBar"), {"steps": list(paths[0])}

    def key(self, key: str, *, app: str | int | None = None, window_id: int | None = None,
            **options: object) -> None:
        self.did(f"key {key}")

    def type(self, text: str, *, app: str | int | None = None, window_id: int | None = None,
             **options: object) -> None:
        self.did(f"typed {text}")


def _said(what: str) -> Present:
    return present(role="AXStaticText", title=what)


def _desk_route(desk: _Desk, name: str, record: Callable[[object], object], *,
                goal: object, inputs: dict[str, str] | None = None) -> dict[str, object]:
    """Record ``name`` from the app's start, put the app back, and return the
    saved file's contents."""
    with desk.route.record(name, app=_APP, entry=_said("start"), goal=goal, inputs=inputs) as rec:
        record(rec)
    desk.last.attributes["AXTitle"] = "start"
    desk.log.clear()
    return json.loads(rec.path.read_text())


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., _Desk]:
    monkeypatch.setenv("MACOS_HARNESS_HOME", str(tmp_path))
    return _Desk


def test_a_click_step_round_trips_and_clicks_nothing_once_its_control_is_gone(desk: Callable[..., _Desk]) -> None:
    app = desk()
    canvas = _Node("AXImage", click=lambda: app.did("drew"), AXDescription="Canvas")
    app.window.add(canvas)
    saved = _desk_route(app, "draw", lambda rec: rec.click(role="image", description="Canvas",
                                                            postcondition=_said("drew")), goal=_said("drew"))

    done = app.route.run("draw", app=_APP)
    app.window.children.remove(canvas)
    app.last.attributes["AXTitle"] = "start"
    diverged = app.route.run("draw", app=_APP)

    assert saved["steps"][0]["verb"] == "click"
    assert (done.status, [receipt.op for receipt in done.steps_run]) == ("done", ["click"])
    assert (diverged.status, diverged.at, app.log) == ("diverged", "steps[0]", ["drew"])


def test_a_reveal_step_scrolls_its_control_into_view_before_the_press(desk: Callable[..., _Desk]) -> None:
    app = desk()
    far = app.button("pressed far", AXTitle="Far")
    far.frame["y"] = 900
    area = _Node("AXScrollArea", far, frame=(0, 100, 800, 200))
    app.window.add(area)

    def record(rec: object) -> None:
        rec.reveal(role="button", title="Far")
        rec.press(role="button", title="Far", postcondition=_said("pressed far"))

    saved = _desk_route(app, "far", record, goal=_said("pressed far"))
    far.frame["y"] = 900
    done = app.route.run("far", app=_APP)
    area.children.remove(far)
    app.last.attributes["AXTitle"] = "start"
    diverged = app.route.run("far", app=_APP)

    assert [step["verb"] for step in saved["steps"]] == ["reveal", "press"]
    assert (done.status, app.log[:2]) == ("done", ["revealed Far", "pressed far"])
    assert (diverged.status, diverged.at, len(app.log)) == ("diverged", "steps[0]", 2)


def test_a_window_step_closes_the_one_window_of_its_title(desk: Callable[..., _Desk]) -> None:
    app = desk()
    gone_window = gone(role="window", title="Demo")
    saved = _desk_route(app, "close", lambda rec: rec.window("close", title="Demo"), goal=gone_window)
    app.app.add(app.window)
    done = app.route.run("close", app=_APP)
    twin = _Node("AXWindow", frame=(0, 0, 800, 600), AXTitle="Demo")
    app.app.add(app.window, twin)
    diverged = app.route.run("close", app=_APP)

    assert saved["steps"][0] | {"expect": None} == {
        "verb": "window", "action": "close", "expect": None,
        "target": {"role": "AXWindow", "field": "title", "value": "Demo"}}
    assert (done.status, app.log) == ("done", ["close Demo"])
    assert (diverged.status, diverged.at, app.log) == ("diverged", "steps[0]", ["close Demo"])


def test_a_window_step_waits_for_a_window_still_opening_to_settle(desk: Callable[..., _Desk]) -> None:
    """TextEdit's new window read one frame through Accessibility and
    another in the window server's list as it opened."""
    app = desk()
    _desk_route(app, "close", lambda rec: rec.window("close", title="Demo"), goal=gone(role="window", title="Demo"))
    app.app.add(app.window)
    app.opening = 3

    result = app.route.run("close", app=_APP)

    assert (result.status, app.log) == ("done", ["close Demo"])


def _refuse_typing(app: _Desk) -> None:
    app.secret_refusal = MacOSError("Secure input is on", code=ErrorCode.UNSUPPORTED_OP,
                                    details={"reason": "secure_input_elsewhere"})


@pytest.mark.parametrize(
    ("record", "verb", "what", "breaks"),
    [
        (lambda rec: rec.status_item("Open Demo", postcondition=_said("opened demo")), "status_item",
         "opened demo", lambda app: app.menus.pop(("AXExtrasMenuBar", (None, "Open Demo")))),
        (lambda rec: rec.menu_search("New Note", postcondition=_said("new note")), "menu_search",
         "new note", lambda app: app.searches["new note"].append(("Note", "New Note"))),
        (lambda rec: rec.menu("File > New Note", postcondition=_said("new note")), "menu",
         "new note", lambda app: app.menus.pop(("AXMenuBar", ("File", "New Note")))),
        (lambda rec: rec.type("hello", postcondition=_said("typed hello")), "type", "typed hello",
         _refuse_typing),
    ],
    ids=["status-item", "menu-search", "menu", "type"],
)
def test_menu_status_item_and_typed_steps_round_trip_and_stop_where_the_app_changed(
    desk: Callable[..., _Desk], record: Callable[[object], object], verb: str, what: str,
    breaks: Callable[[_Desk], object],
) -> None:
    app = desk()
    saved = _desk_route(app, "steps", record, goal=_said(what))

    done = app.route.run("steps", app=_APP)
    app.last.attributes["AXTitle"] = "start"
    app.log.clear()
    breaks(app)
    diverged = app.route.run("steps", app=_APP)

    assert saved["steps"][0]["verb"] == verb
    assert (done.status, [receipt.op for receipt in done.steps_run]) == ("done", [verb])
    assert (diverged.status, diverged.at, app.log) == ("diverged", "steps[0]", [])


def test_typed_text_from_an_input_is_saved_by_name_and_typed_from_each_run(desk: Callable[..., _Desk]) -> None:
    app = desk()
    saved = _desk_route(app, "search", lambda rec: rec.type(parameter="query",
                                                            postcondition=present(role="AXStaticText", identifier="last")),
                        goal=present(role="AXStaticText", identifier="last"),
                        inputs={"query": "recorded-query-canary"})

    result = app.route.run("search", app=_APP, inputs={"query": "harbor"})
    refused = app.route.run("search", app=_APP)

    assert "recorded-query-canary" not in json.dumps(saved)
    assert saved["steps"][0]["parameter"] == "query"
    assert app.route.list(app=_APP)[0]["inputs"] == ["query"]
    assert (result.status, app.log) == ("done", ["typed harbor"])
    assert refused.status == "invalid"


def test_set_puts_text_in_a_field_and_hands_a_secure_field_to_the_person(desk: Callable[..., _Desk]) -> None:
    app = desk()
    name = _Node("AXTextField", AXIdentifier="name", AXValue="")
    password = _Node("AXTextField", AXIdentifier="password", AXSubrole="AXSecureTextField", AXValue="")
    app.window.add(name, password)
    with app.route.record("name", app=_APP, entry=_said("start"), inputs={"name": "recorded-name-canary"},
                          goal=present(role="text field", identifier="name")) as rec:
        rec.set(parameter="name", role="text field", identifier="name")
        with pytest.raises(MacOSError, match="secure field"):
            rec.set("hunter2", role="text field", identifier="password")
    data = json.loads(rec.path.read_text())
    data["steps"].append({**data["steps"][0], "target": {"role": "text field", "field": "identifier",
                                                          "value": "password"}})
    rec.path.write_text(json.dumps(data))

    result = app.route.run("name", app=_APP, inputs={"name": "Ada"})

    assert "hunter2" not in rec.path.read_text() and "recorded-name-canary" not in rec.path.read_text()
    assert (result.status, result.at, name.attributes["AXValue"], password.attributes["AXValue"]) == (
        "handoff", "steps[1]", "Ada", "")


def test_set_chooses_a_pop_up_item_and_does_nothing_when_it_already_reads_it(desk: Callable[..., _Desk]) -> None:
    app = desk()

    def open_menu() -> None:
        def item(title: str) -> _Node:
            def choose() -> None:
                popup.attributes["AXValue"] = title
                popup.children.clear()
                app.did(f"chose {title}")
            return _Node("AXMenuItem", press=choose, AXTitle=title)
        popup.add(_Node("AXMenu", item("Light"), item("Dark")))
        app.log.append("opened")

    popup = _Node("AXPopUpButton", press=open_menu, AXTitle="Theme", AXValue="Light")
    app.window.add(popup)
    saved = _desk_route(app, "theme", lambda rec: rec.set(parameter="theme", role="pop up button", title="Theme"),
                        goal=present(role="pop up button", title="Theme"), inputs={"theme": "Dark"})
    popup.attributes["AXValue"] = "Light"

    done = app.route.run("theme", app=_APP, inputs={"theme": "Dark"})
    chosen = list(app.log)
    app.log.clear()
    app.last.attributes["AXTitle"] = "start"
    again = app.route.run("theme", app=_APP, inputs={"theme": "Dark"})
    missing = app.route.run("theme", app=_APP, inputs={"theme": "Sepia"})

    assert saved["steps"][0]["parameter"] == "theme"
    assert (done.status, chosen, popup.attributes["AXValue"]) == ("done", ["opened", "chose Dark"], "Dark")
    assert (again.status, [receipt.op for receipt in again.steps_run]) == ("done", ["expect"])
    assert (missing.status, app.log, popup.attributes["AXValue"]) == ("diverged", ["opened"], "Dark")


def _deletes(app: _Desk) -> tuple[_Node, _Node]:
    account = _Node("AXGroup", app.button("deleted account", AXTitle="Delete"), AXTitle="Account")
    device = _Node("AXGroup", app.button("deleted device", AXTitle="Delete"), AXTitle="Device")
    app.window.add(account, device)
    return account, device


def test_a_label_inside_a_named_control_finds_its_one_twin_and_refuses_two(desk: Callable[..., _Desk]) -> None:
    app = desk()
    _deletes(app)
    with pytest.raises(OperationError, match="2 matches"):
        app.do.press(role="button", title="Delete", app=41)
    saved = _desk_route(app, "account", lambda rec: rec.press(
        role="button", title="Delete", within={"role": "group", "title": "Account"},
        postcondition=_said("deleted account")), goal=_said("deleted account"))

    done = app.route.run("account", app=_APP)
    app.last.attributes["AXTitle"] = "start"
    app.log.clear()
    app.window.add(_Node("AXGroup", app.button("deleted second account", AXTitle="Delete"), AXTitle="Account"))
    refused = app.route.run("account", app=_APP)

    assert saved["steps"][0]["target"]["within"] == {"role": "group", "field": "title", "value": "Account"}
    assert (done.status, done.steps_run[0].acted) == ("done", Acted.YES)
    assert (refused.status, refused.error["code"], app.log) == ("diverged", ErrorCode.BAD_REQUEST, [])


@pytest.mark.parametrize(
    ("now", "status", "pressed"),
    [("Inbox (12)", "done", ["opened inbox"]), ("Inbox (3)", "done", ["opened inbox"]),
     ("Outbox (3)", "diverged", [])],
    ids=["count-changed", "same-count", "other-label"],
)
def test_a_loose_label_lets_its_numbers_change(desk: Callable[..., _Desk], now: str, status: str,
                                               pressed: list[str]) -> None:
    app = desk()
    inbox = app.button("opened inbox", AXTitle="Inbox (3)")
    app.window.add(inbox)
    _desk_route(app, "inbox", lambda rec: rec.press(role="button", title="Inbox (3)", loose=True,
                                                    postcondition=_said("opened inbox")),
                goal=_said("opened inbox"))
    inbox.attributes["AXTitle"] = now

    result = app.route.run("inbox", app=_APP, timeout=1)

    assert (result.status, app.log) == (status, pressed)


def test_a_loose_label_matching_two_controls_presses_neither(desk: Callable[..., _Desk]) -> None:
    app = desk()
    app.window.add(app.button("opened inbox", AXTitle="Inbox (3)"))
    _desk_route(app, "inbox", lambda rec: rec.press(role="button", title="Inbox (3)", loose=True,
                                                    postcondition=_said("opened inbox")),
                goal=_said("opened inbox"))
    app.window.add(app.button("opened other inbox", AXTitle="Inbox (40)"))

    result = app.route.run("inbox", app=_APP)

    assert (result.status, result.error["code"], app.log) == ("diverged", ErrorCode.BAD_REQUEST, [])


def test_a_position_among_its_role_presses_that_one_and_refuses_once_the_count_changes(
    desk: Callable[..., _Desk],
) -> None:
    app = desk()
    toolbar = _Node("AXGroup", *(app.button(f"tool {index}") for index in range(3)), AXTitle="Toolbar")
    app.window.add(toolbar)
    saved = _desk_route(app, "tool", lambda rec: rec.press(
        role="button", within={"role": "group", "title": "Toolbar"}, index=1,
        postcondition=_said("tool 1")), goal=_said("tool 1"))

    done = app.route.run("tool", app=_APP)
    app.last.attributes["AXTitle"] = "start"
    app.log.clear()
    toolbar.add(app.button("tool 3"))
    refused = app.route.run("tool", app=_APP, timeout=1)

    assert saved["steps"][0]["target"]["position"] == {"index": 1, "of": 3}
    assert (done.status, done.steps_run[0].acted) == ("done", Acted.YES)
    assert (refused.status, refused.at, app.log) == ("diverged", "steps[0]", [])


@pytest.mark.parametrize(
    ("kind", "now", "status"),
    [("present", "12 unread", "done"), ("present", "no mail", "diverged"),
     ("gone", "no mail", "done"), ("gone", "12 unread", "diverged")],
)
def test_a_loose_goal_inside_a_named_control_checks_the_one_control_it_finds(
    desk: Callable[..., _Desk], kind: str, now: str, status: str,
) -> None:
    app = desk()
    counter = _Node("AXStaticText", AXTitle="3 unread")
    app.window.add(_Node("AXGroup", counter, AXTitle="Mail"),
                   _Node("AXGroup", _Node("AXStaticText", AXTitle="9 unread"), AXTitle="Chat"),
                   app.button("refreshed", AXTitle="Refresh"))
    goal = getattr(app.route, kind)(role="static text", title="3 unread", loose=True,
                                    within={"role": "group", "title": "Mail"}, timeout=1)
    refresh = {"present": "12 unread", "gone": "no mail"}[kind]
    app.window.children[-1].press = lambda: counter.attributes.update(AXTitle=refresh)
    saved = _desk_route(app, "mail", lambda rec: rec.press(role="button", title="Refresh",
                                                           postcondition=goal), goal=goal)
    counter.attributes["AXTitle"] = "3 unread" if kind == "gone" else "no mail"
    app.window.children[-1].press = lambda: counter.attributes.update(AXTitle=now)

    result = app.route.run("mail", app=_APP)

    assert saved["goal"]["target"] == {"role": "static text", "field": "title", "value": "3 unread",
                                       "loose": True, "within": {"role": "group", "field": "title", "value": "Mail"}}
    assert (result.status, result.check.op) == (status, "expect")


def test_list_names_a_route_file_that_does_not_load_and_lists_the_rest(host: RouteHost) -> None:
    folder = record_navigation(host).parent
    (folder / "broken.json").write_text("{not json")
    (folder / "Bad Name.json").write_text("{}")

    listed = host.route.list(app=_APP)

    assert [(entry["name"], entry.get("error", {}).get("code")) for entry in listed] == [
        ("Bad Name", ErrorCode.BAD_REQUEST), ("broken", ErrorCode.BAD_REQUEST), ("navigate", None)]


# A route file as the harness saved it before clicks, reveals, windows,
# status items, menu searches and flexible matching.
_SAVED_BEFORE = {
    "schema": 1, "name": "older", "app": _APP,
    "recorded": {"at": "2026-12-01T10:00:00.000+00:00", "app_name": "Demo", "version": "1", "build": "10"},
    "entry": {"kind": "present", "target": {"role": "AXStaticText", "field": "title", "value": "start"},
              "timeout": None, "interval": 0.1, "visible_only": True},
    "goal": {"kind": "present", "target": {"role": "AXStaticText", "field": "title", "value": "typed hi"},
             "timeout": None, "interval": 0.1, "visible_only": True},
    "steps": [
        {"verb": "press", "target": {"role": "button", "field": "title", "value": "Go"},
         "expect": {"kind": "present", "target": {"role": "AXStaticText", "field": "title", "value": "went"},
                    "timeout": None, "interval": 0.1, "visible_only": True}},
        {"verb": "toggle", "target": {"role": "checkbox", "field": "identifier", "value": "keep"},
         "value": True, "attribute": "AXValue", "expect": None},
        {"verb": "set", "target": {"role": "AXTextField", "field": "identifier", "value": "name"},
         "value": True, "attribute": "AXFocused",
         "expect": {"kind": "equals", "target": {"role": "AXTextField", "field": "identifier", "value": "name"},
                    "timeout": None, "interval": 0.1, "visible_only": True, "attribute": "AXFocused",
                    "value": True}},
        {"verb": "key", "key": "cmd+n",
         "expect": {"kind": "present", "target": {"role": "AXStaticText", "field": "title", "value": "key cmd+n"},
                    "timeout": None, "interval": 0.1, "visible_only": True}},
        {"verb": "menu", "path": "File > New Note",
         "expect": {"kind": "present", "target": {"role": "AXStaticText", "field": "title", "value": "new note"},
                    "timeout": None, "interval": 0.1, "visible_only": True}},
        {"verb": "type", "text": "hi", "expect": None},
    ],
}


def test_a_route_saved_before_these_steps_still_loads_and_runs(desk: Callable[..., _Desk]) -> None:
    app = desk()
    keep = _Node("AXCheckBox", AXIdentifier="keep", AXValue=False)
    keep.press = lambda: keep.attributes.update(AXValue=True)
    app.window.add(app.button("went", AXTitle="Go"), keep, _Node("AXTextField", AXIdentifier="name"))
    folder = app.route._path("older", _APP).parent
    folder.mkdir(parents=True)
    (folder / "older.json").write_text(json.dumps(_SAVED_BEFORE))

    result = app.route.run("older", app=_APP)

    assert (result.status, result.error) == ("done", None)
    assert app.log == ["went", "set name True", "key cmd+n", "new note", "typed hi"]
    assert keep.attributes["AXValue"] is True


def test_set_toggle_and_fill_act_on_the_one_control_inside_a_named_one(desk: Callable[..., _Desk]) -> None:
    app = desk()
    billing = _Node("AXTextField", AXTitle="Name", AXValue="")
    shipping = _Node("AXTextField", AXTitle="Name", AXValue="")
    gift = _Node("AXCheckBox", AXTitle="Gift", AXValue=False)
    gift.press = lambda: gift.attributes.update(AXValue=not gift.attributes["AXValue"])
    app.window.add(_Node("AXGroup", billing, AXTitle="Billing"),
                   _Node("AXGroup", shipping, _Node("AXCheckBox", AXTitle="Gift", AXValue=False),
                         AXTitle="Shipping"),
                   _Node("AXGroup", gift, AXTitle="Wrapping"))
    shipped = {"role": "group", "title": "Shipping"}
    with app.route.record("ship", app=_APP, entry=_said("start"), inputs={"name": "Ada"},
                          goal=present(role="AXStaticText", identifier="last")) as rec:
        rec.set(parameter="name", role="text field", title="Name", within=shipped)
        rec.toggle(True, role="check box", title="Gift", within={"role": "group", "title": "Wrapping"})
    shipping.attributes["AXValue"] = ""
    gift.attributes["AXValue"] = False

    result = app.route.run("ship", app=_APP, inputs={"name": "Grace"})

    assert (result.status, result.error) == ("done", None)
    assert (billing.attributes["AXValue"], shipping.attributes["AXValue"], gift.attributes["AXValue"]) == (
        "", "Grace", True)


def test_a_place_inside_a_group_names_nothing_once_a_second_group_has_that_label() -> None:
    def group(buttons: int) -> list[dict[str, object]]:
        return [{"depth": 1, "role": "AXGroup", "title": "Account"}, *({"depth": 2, "role": "AXButton"},) * buttons]

    place = _Locator("AXButton", within=_Locator("AXGroup", "title", "Account"), position=(0, 2))
    window = {"depth": 0, "role": "AXWindow", "title": "Settings"}
    one = _Tree([window, *group(2)], True)
    two = _Tree([window, *group(3), *group(2)], True)

    assert one.find(place, lambda role: role) == [2]
    assert two.find(place, lambda role: role) == []


@pytest.mark.parametrize(
    ("labels", "status", "pressed"),
    [(["Select, Urgent, Todo, Call the harbor master, Today"], "done", ["opened task"]),
     (["Urgent, In progress, Call the harbor master, Tomorrow"], "done", ["opened task"]),
     (["Urgent, Todo, Call the harbor master, Today", "Low, Todo, Call the harbor master again"], "diverged", [])],
    ids=["label-grew-a-prefix", "other-parts-changed", "two-labels-hold-it"],
)
def test_a_label_part_finds_the_one_control_whose_label_holds_it(
    desk: Callable[..., _Desk], labels: list[str], status: str, pressed: list[str],
) -> None:
    app = desk()
    row = app.button("opened task", AXDescription="Urgent, Todo, Call the harbor master, Today")
    app.window.add(row)
    saved = _desk_route(app, "task", lambda rec: rec.press(
        role="button", description="Call the harbor master", contains=True,
        postcondition=_said("opened task")), goal=_said("opened task"))
    row.attributes["AXDescription"] = labels[0]
    app.window.add(*(app.button("opened other task", AXDescription=label) for label in labels[1:]))

    result = app.route.run("task", app=_APP, timeout=1)

    assert saved["steps"][0]["target"]["contains"] is True
    assert (result.status, app.log) == (status, pressed)


def test_a_field_named_only_by_its_placeholder_is_clicked_and_typed_into(desk: Callable[..., _Desk]) -> None:
    app = desk()
    field = _Node("AXTextField", click=lambda: app.did("focused find"), AXPlaceholderValue="Find a page")
    app.window.add(field)

    def record(rec: object) -> None:
        rec.click(role="text field", placeholder="Find a page", postcondition=_said("focused find"))
        rec.type(parameter="page", postcondition=present(role="AXStaticText", identifier="last"))

    saved = _desk_route(app, "find", record, goal=present(role="AXStaticText", identifier="last"),
                        inputs={"page": "Agents"})
    result = app.route.run("find", app=_APP, inputs={"page": "Privacy"})

    assert saved["steps"][0]["target"] == {"role": "text field", "field": "placeholder", "value": "Find a page"}
    assert (result.status, app.log) == ("done", ["focused find", "typed Privacy"])


def test_a_label_an_input_names_is_filled_in_by_each_run_and_saved_by_name(desk: Callable[..., _Desk]) -> None:
    app = desk()
    app.window.add(app.button("opened harbor", AXTitle="Harbor Redesign"),
                   app.button("opened pier", AXTitle="Pier Lighting"))
    project = app.route.input("project")

    def record(rec: object) -> None:
        rec.press(role="button", title=project, postcondition=present(role="AXStaticText", identifier="last"))

    saved = _desk_route(app, "open", record, goal=app.route.present(role="button", title=project),
                        inputs={"project": "Harbor Redesign"})
    result = app.route.run("open", app=_APP, inputs={"project": "Pier Lighting"})
    missing = app.route.run("open", app=_APP, inputs={"project": "Bridge Works"}, timeout=1)

    assert saved["steps"][0]["target"]["value"] == {"input": "project"}
    assert "Harbor Redesign" not in json.dumps(saved)
    assert app.route.list(app=_APP)[0]["inputs"] == ["project"]
    assert (result.status, result.error, missing.status, app.log) == ("done", None, "diverged", ["opened pier"])


def test_a_goal_reads_the_text_a_run_named_and_fails_on_any_other(desk: Callable[..., _Desk]) -> None:
    app = desk()
    app.window.add(_Node("AXPopUpButton", AXTitle="Theme", AXValue="Light"), app.button("applied", AXTitle="Apply"))
    goal = app.route.equals(app.route.input("theme"), role="pop up button", title="Theme")
    saved = _desk_route(app, "theme", lambda rec: rec.press(role="button", title="Apply",
                        postcondition=_said("applied")), goal=goal, inputs={"theme": "Light"})

    met = app.route.run("theme", app=_APP, inputs={"theme": "Light"}, timeout=1)
    app.last.attributes["AXTitle"] = "start"
    unmet = app.route.run("theme", app=_APP, inputs={"theme": "Dark"}, timeout=1)

    assert saved["goal"]["value"] == {"input": "theme"}
    assert (met.status, unmet.status, unmet.at) == ("done", "diverged", "goal")


def test_a_goal_look_cut_short_by_a_slow_app_looks_again_and_then_runs(desk: Callable[..., _Desk]) -> None:
    app = desk(app_button := _Node("AXButton", AXTitle="Open"))
    app_button.press = lambda: app.did("opened")
    _desk_route(app, "open", lambda rec: rec.press(role="button", title="Open", postcondition=_said("opened")),
                goal=_said("opened"))
    app.last.attributes["AXTitle"] = "start"
    app.log.clear()
    app.cut_short = 2

    result = app.route.run("open", app=_APP, timeout=5)

    assert (result.status, app.log) == ("done", ["opened"])


@pytest.mark.parametrize("text", ["", "  "], ids=["empty", "blank"])
def test_an_input_that_names_a_control_must_say_something(text: str) -> None:
    """An empty one is a part of every label, so it pressed the only button there was."""
    target = _Locator("AXButton", "title", _Input("project"), contains=True)
    with pytest.raises(MacOSError, match="project names a control"):
        _bound(target, {"project": text})


def test_a_label_an_input_names_cannot_be_loose() -> None:
    with pytest.raises(MacOSError, match="cannot free the numbers"):
        _Locator("AXButton", "title", _Input("project"), loose=True)


@pytest.mark.parametrize(("step", "said"), [
    ({"verb": "press", "target": {"role": "button", "field": "title", "value": "Create"}}, 'press "Create"'),
    ({"verb": "press", "target": {"role": "button", "field": "title", "value": {"input": "project"}}}, "press <project>"),
    ({"verb": "fill", "target": {"role": "text field", "field": "title", "value": "Title"}, "parameter": "project"},
     'fill "Title" <project>'),
    ({"verb": "toggle", "target": {"role": "check box", "field": "title", "value": "Sync"}, "value": False},
     'toggle "Sync" false'),
    ({"verb": "key", "key": "cmd+k"}, "key cmd+k"),
    ({"verb": "type", "text": "8F3K-29QX"}, "type (9 characters)"),
    ({"verb": "set", "target": {"role": "text area", "field": "title", "value": "Note"}, "value": "Dear Dr. Lee"},
     'set "Note" (12 characters)'),
    ({"verb": "menu_search", "text": "Export"}, 'menu search "Export"'),
    ({"verb": "menu", "path": "File > Export"}, 'menu "File > Export"'),
])
def test_a_saved_step_is_told_in_words(step: dict[str, object], said: str) -> None:
    """Agents did saved flows by hand because a name alone did not say what
    one did; text a person typed while it was recorded stays out of it."""
    assert _told(step) == said
