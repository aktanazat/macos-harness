"""The watch over the person's app while input goes to an app behind it,
driven by a fake front app and a fake clock: what the person did always
stands, and only what this process's own input set off is undone."""

from __future__ import annotations

import math
import threading
import time as real_time
from collections.abc import Callable

import pytest

import macos_harness._focus as focus_module

PERSON, TARGET, OTHER = 7, 42, 9


class _Clock:
    """Monotonic and wall time that move only when something sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.wall = real_time.time() - 1.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.wall + self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


class _Tap:
    def stop(self) -> None:
        return None


class _Watched:
    """A guarded period of input to TARGET behind PERSON's app, with a
    session tap that heard nothing, clocks that saw nothing and the pointer
    over another app's window."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path, front: Callable[[float], int | None]) -> None:
        self.clock = _Clock()
        self.state = focus_module._State()
        self.state.hearing = _Tap()
        self.pressing = False
        self.pointed = PERSON
        self.given: list[tuple[int, int, int | None]] = []
        monkeypatch.setattr(focus_module, "_SKY", object())
        monkeypatch.setattr(focus_module, "_state", self.state)
        monkeypatch.setattr(focus_module, "time", self.clock)
        monkeypatch.setattr(focus_module, "front_pid", lambda: front(self.clock.now))
        monkeypatch.setattr(focus_module, "_since", lambda kinds: math.inf)
        monkeypatch.setattr(focus_module, "person_pressing", lambda: self.pressing)
        monkeypatch.setattr(focus_module, "under_pointer", lambda: self.pointed)
        monkeypatch.setattr(focus_module, "_intents", lambda: str(tmp_path))
        monkeypatch.setattr(
            focus_module, "put_back", lambda target, person, window: self.given.append((target, person, window)) or True,
        )

    def period(self, *, menus: bool = True) -> focus_module._Guarded:
        held = focus_module._Guarded(
            0, 0.0, self.clock.time(), focus_module._CAUSE_SECONDS, PERSON, 100, self.pointed, menus, PERSON,
        )
        self.state.guarded[TARGET] = held
        return held


class _Theft:
    """The person's app told it lost key focus to TARGET."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, watched: _Watched) -> None:
        self.handed: list[int] = []
        monkeypatch.setattr(focus_module, "_notice", lambda event_type, event: (True, TARGET))
        monkeypatch.setattr(focus_module, "_hand_back", lambda thief, held, noticed: self.handed.append(thief))
        monkeypatch.setattr(focus_module.threading, "Thread", _Inline)

    def tell(self) -> object:
        return focus_module._on_person_notice(None, focus_module._NOTICE_TYPE, "notice", None)


class _Inline:
    """A thread that runs its target when started."""

    def __init__(self, target, args=(), **kwargs) -> None:
        self.target, self.args = target, args

    def start(self) -> None:
        self.target(*self.args)


def _armable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let `guarding` arm without SkyLight, taps or a watch thread."""
    monkeypatch.setattr(focus_module, "_SKY", object())
    monkeypatch.setattr(focus_module, "_front_window", lambda pid: 100)
    monkeypatch.setattr(focus_module, "_start_tap", lambda pid, create: None)
    monkeypatch.setattr(focus_module, "_watch", lambda target: None)


def test_a_guard_watches_for_a_moment_after_its_input_and_no_longer(monkeypatch, tmp_path) -> None:
    """The watch ran 2.5 s after each input, long past anything the input
    set off, and undid what the person did in that time."""
    watched = _Watched(monkeypatch, tmp_path, lambda now: PERSON)
    _armable(monkeypatch)

    with focus_module.guarding(TARGET, menus=True):
        watched.clock.sleep(0.3)
        assert focus_module._live(TARGET) is not None
    watched.clock.sleep(focus_module._CAUSE_SECONDS)

    assert focus_module._live(TARGET) is None


@pytest.mark.parametrize("on_a_thread", [False, True], ids=["the caller's thread", "another thread"])
def test_the_person_is_the_app_in_front_as_the_guard_arms(monkeypatch, tmp_path, on_a_thread: bool) -> None:
    """The person cmd-tabbed to the agent's target while its focus records
    took a second; armed with the app read before, Calculator, the guard
    put Calculator back over their switch. A target already in front arms
    nothing, from any thread."""
    watched = _Watched(monkeypatch, tmp_path, lambda now: TARGET)
    _armable(monkeypatch)
    seen: list[object] = []

    def arm() -> None:
        with focus_module.guarding(TARGET, menus=True) as front:
            seen.append((front, dict(watched.state.guarded)))

    if on_a_thread:
        thread = threading.Thread(target=arm)
        thread.start()
        thread.join()
    else:
        arm()

    assert seen == [(TARGET, {})]


def test_the_guard_watches_over_the_app_in_front_as_it_arms(monkeypatch, tmp_path) -> None:
    watched = _Watched(monkeypatch, tmp_path, lambda now: OTHER)
    _armable(monkeypatch)

    with focus_module.guarding(TARGET, menus=True) as front:
        held = watched.state.guarded[TARGET]

    assert (front, held.person, held.last_front) == (OTHER, OTHER, OTHER)


def test_each_input_is_judged_from_its_own_start(monkeypatch, tmp_path) -> None:
    """The person clicked during one input and stopped; the next, begun
    while the first one's moment still ran, opened a menu. Judged from the
    first input's start, their old click made the menu look like theirs,
    and it kept their keys."""
    watched = _Watched(monkeypatch, tmp_path, lambda now: PERSON)
    theft = _Theft(monkeypatch, watched)
    monkeypatch.setattr(focus_module, "_since", lambda kinds: watched.clock.now - 0.02)
    _armable(monkeypatch)

    with focus_module.guarding(TARGET, menus=True):
        watched.clock.sleep(0.02)
        watched.state.heard = watched.state.heard_press = watched.clock.now
        watched.clock.sleep(0.08)
    watched.clock.sleep(0.45)
    with focus_module.guarding(TARGET, menus=True):
        watched.clock.sleep(0.1)
        told = theft.tell()

    assert (told, theft.handed) == (None, [TARGET])


def test_a_guard_arms_nothing_where_skylight_is_missing(monkeypatch, tmp_path) -> None:
    watched = _Watched(monkeypatch, tmp_path, lambda now: PERSON)
    monkeypatch.setattr(focus_module, "_SKY", None)

    with focus_module.guarding(TARGET, menus=True) as front:
        assert (front, watched.state.guarded) == (None, {})


@pytest.mark.parametrize(("pressed", "holding", "pointed", "after", "menus", "told", "handed"), [
    pytest.param(None, False, PERSON, 0.2, True, None, [TARGET], id="a menu the agent's press opened"),
    pytest.param(0.1, False, PERSON, 0.2, True, "notice", [], id="the person pressed a mouse button since"),
    pytest.param(None, True, PERSON, 0.2, True, "notice", [], id="the person holds a mouse button down"),
    pytest.param(None, False, TARGET, 0.2, True, "notice", [TARGET],
                 id="the pointer is on the target: the notice stands, the theft still goes back"),
    pytest.param(None, False, None, 0.2, True, "notice", [TARGET],
                 id="WindowServer cannot say what is under the pointer"),
    pytest.param(None, False, PERSON, 0.2 + focus_module._CAUSE_SECONDS, True, "notice", [],
                 id="the input's moment had passed"),
    pytest.param(None, False, PERSON, 0.2, False, "notice", [], id="the agent only sent keys"),
])
def test_the_person_keeps_key_focus_only_through_a_menu_this_process_opened(
    monkeypatch, tmp_path, pressed: float | None, holding: bool, pointed: int | None, after: float, menus: bool,
    told: object, handed: list[int],
) -> None:
    """The person right-clicked the app the agent worked in, and their own
    menu lost the keyboard: their keys went into their document. Their
    press, held 50 ms, could end before the menu's notice came and reach
    the session tap after it."""
    watched = _Watched(monkeypatch, tmp_path, lambda now: PERSON)
    theft = _Theft(monkeypatch, watched)
    watched.pressing = holding
    watched.pointed = pointed
    watched.period(menus=menus)
    if pressed is not None:
        watched.state.heard = watched.state.heard_press = pressed
    watched.clock.sleep(after)

    assert (theft.tell(), theft.handed) == (told, handed)


@pytest.mark.parametrize(("moved", "told"), [
    pytest.param(False, None, id="the person did nothing: the pointer as the input began counts"),
    pytest.param(True, "notice", id="the person moved the mouse since: the pointer now counts"),
])
def test_a_menu_lifting_its_window_under_the_pointer_opened_no_menu_of_the_persons(
    monkeypatch, tmp_path, moved: bool, told: object,
) -> None:
    """With the pointer resting on the person's window and Safari's behind
    it, the agent's menu lifted Safari's window under the pointer as it
    opened: read then, the menu passed for one the person's click could
    have opened, and their keys went into it."""
    watched = _Watched(monkeypatch, tmp_path, lambda now: PERSON)
    theft = _Theft(monkeypatch, watched)
    watched.period()
    watched.pointed = TARGET
    if moved:
        watched.state.heard = 0.1
    watched.clock.sleep(0.2)

    assert (theft.tell(), theft.handed) == (told, [TARGET])


@pytest.mark.parametrize("bring", [
    pytest.param(lambda tmp_path: focus_module.allow_front(TARGET), id="this process"),
    pytest.param(lambda tmp_path: (tmp_path / str(TARGET)).touch(), id="another harness process"),
])
def test_an_app_a_harness_process_brings_forward_keeps_the_key_focus_it_takes(
    monkeypatch, tmp_path, bring: Callable[[object], object],
) -> None:
    """An agent activated the app one had just clicked; the person's old
    window kept the keys the activation gave the app."""
    watched = _Watched(monkeypatch, tmp_path, lambda now: PERSON)
    theft = _Theft(monkeypatch, watched)
    watched.period()
    bring(tmp_path)
    watched.clock.sleep(0.2)

    assert (theft.tell(), theft.handed) == ("notice", [])


def test_a_note_for_another_app_leaves_the_guard_on(monkeypatch, tmp_path) -> None:
    """Another agent's script noted every app as brought forward, and the
    person's typing went into this agent's menu."""
    watched = _Watched(monkeypatch, tmp_path, lambda now: PERSON)
    theft = _Theft(monkeypatch, watched)
    watched.period()
    focus_module.allow_front(OTHER)
    watched.clock.sleep(0.2)

    assert (theft.tell(), theft.handed) == (None, [TARGET])


@pytest.mark.parametrize(("pressed", "lag", "holding", "pointed", "released"), [
    pytest.param(None, 0.08, False, PERSON, 1, id="nobody pressed: the theft goes back at once"),
    pytest.param(None, 0.08, False, TARGET, 1, id="the pointer on the target and nobody pressed: it goes back"),
    pytest.param(0.05, 0.08, False, TARGET, 0, id="the person pressed just before the menu came: it may be theirs"),
    pytest.param(0.05, 0.3, False, TARGET, 0, id="the tap heard that press only 0.3 s after it"),
    pytest.param(None, 0.08, True, PERSON, 0, id="the person holds a mouse button down"),
    pytest.param(0.05, 0.08, False, PERSON, 1, id="the pointer on another app: no press of theirs opened it"),
])
def test_a_theft_goes_back_only_once_the_person_cannot_have_opened_the_menu(
    monkeypatch, tmp_path, pressed: float | None, lag: float, holding: bool, pointed: int, released: int,
) -> None:
    """The person's press reached the session tap up to 90 ms after it
    came, and a right-click of theirs on the app the agent worked in lost
    its menu the keyboard: their typing went on in their document. With the
    pointer over the person's window and the target's behind it, the
    agent's menu kept their keys for good."""
    watched = _Watched(monkeypatch, tmp_path, lambda now: PERSON)
    watched.pressing = holding
    watched.pointed = pointed
    held = watched.period()
    releases: list[int] = []
    monkeypatch.setattr(focus_module, "_above", lambda window: [{"kCGWindowOwnerPID": TARGET, "kCGWindowLayer": 101}])
    monkeypatch.setattr(focus_module, "_over", lambda target, window: False)
    monkeypatch.setattr(focus_module, "_release_theft", lambda: releases.append(1) or True)
    monkeypatch.setattr(focus_module, "menus", lambda pid: {500})
    real_sleep = watched.clock.sleep

    def sleep(seconds: float) -> None:
        real_sleep(seconds)
        if pressed is not None and watched.clock.now >= pressed + lag:
            watched.state.heard = watched.state.heard_press = pressed

    monkeypatch.setattr(watched.clock, "sleep", sleep)

    focus_module._hand_back(TARGET, held, 0.1)

    assert len(releases) == released


def _forward_at(moment: float, before: int = PERSON) -> Callable[[float], int]:
    return lambda now: TARGET if now >= moment else before


def test_the_watch_gives_the_front_back_from_a_target_that_came_forward_after_input(monkeypatch, tmp_path) -> None:
    """GnuCash makes itself active on any click, Safari at times when a
    field of its page is set; the person's app stayed behind until they
    took the front back themselves."""
    watched = _Watched(monkeypatch, tmp_path, _forward_at(0.2))
    watched.period()

    focus_module._watch(TARGET)

    assert watched.given == [(TARGET, PERSON, 100)]


class _Fronts:
    """WindowServer's SkyLight calls, noting the window each front request names."""

    def __init__(self) -> None:
        self.requested: list[int] = []

    def set_front(self, psn, window: int, options: int) -> int:
        self.requested.append(window)
        return 0


def test_the_front_goes_back_to_the_window_the_person_had_as_the_input_began(monkeypatch) -> None:
    """The person's document was full screen; the target coming forward
    left its Space, and the front went back to another window of theirs,
    on the desktop."""
    fronts = _Fronts()
    answers = iter([TARGET, PERSON])
    monkeypatch.setattr(focus_module, "_SKY", fronts)
    monkeypatch.setattr(focus_module, "front_pid", lambda: next(answers, PERSON))
    monkeypatch.setattr(focus_module, "_front_window", lambda pid: 1059)
    monkeypatch.setattr(focus_module, "_psn", lambda window: "psn")
    monkeypatch.setattr(focus_module, "_post", lambda psn, record: True)
    monkeypatch.setattr(focus_module, "_raise_window", lambda pid: True)

    assert focus_module.put_back(TARGET, PERSON, 1298)
    assert fronts.requested == [1298]


def _typed_meanwhile(watched: _Watched, monkeypatch: pytest.MonkeyPatch) -> None:
    watched.state.heard = 0.1


def _switched_just_before(watched: _Watched, monkeypatch: pytest.MonkeyPatch) -> None:
    # Spotlight's Return, 0.4 s before the input began; the app they left
    # showed in front again for a moment as the input began.
    watched.state.heard = -0.4


def _clocks_saw_them(watched: _Watched, monkeypatch: pytest.MonkeyPatch) -> None:
    # The clocks date the event 0.2 s before the input began, as late and
    # early as they were seen in a virtual Mac.
    monkeypatch.setattr(focus_module, "_since", lambda kinds: watched.clock.now + 0.2)


def _nobody_listening(watched: _Watched, monkeypatch: pytest.MonkeyPatch) -> None:
    watched.state.hearing = None


def _holding_a_button(watched: _Watched, monkeypatch: pytest.MonkeyPatch) -> None:
    watched.pressing = True


def _another_process_brings_it_forward(watched: _Watched, monkeypatch: pytest.MonkeyPatch) -> None:
    focus_module.allow_front(TARGET)


def _nothing(watched: _Watched, monkeypatch: pytest.MonkeyPatch) -> None:
    return None


@pytest.mark.parametrize(("front", "meanwhile"), [
    pytest.param(_forward_at(0.2), _typed_meanwhile, id="the person typed since the input began"),
    pytest.param(_forward_at(0.2), _switched_just_before, id="the person switched just before the input began"),
    pytest.param(_forward_at(0.2), _clocks_saw_them, id="the HID clocks saw the person around then"),
    pytest.param(_forward_at(0.2), _nobody_listening, id="nothing listened to the person's input"),
    pytest.param(_forward_at(0.2), _holding_a_button, id="the person holds a mouse button down"),
    pytest.param(lambda now: TARGET if now >= 0.2 else OTHER if now >= 0.1 else PERSON, _nothing,
                 id="another app was in front between"),
    pytest.param(_forward_at(0.2), _another_process_brings_it_forward,
                 id="another harness process brings the target forward"),
    pytest.param(_forward_at(0.8), _nothing, id="it came forward after the input's moment"),
])
def test_the_watch_leaves_a_front_it_cannot_be_sure_this_process_moved(
    monkeypatch, tmp_path, front: Callable[[float], int], meanwhile,
) -> None:
    """The watch put the person's app back over their own switch to the
    app the agent worked in, by cmd-tab, a click or Spotlight, and over an
    activation another harness process asked for."""
    watched = _Watched(monkeypatch, tmp_path, front)
    watched.period()
    meanwhile(watched, monkeypatch)

    focus_module._watch(TARGET)

    assert watched.given == []


@pytest.mark.parametrize(("pressed", "foreign"), [
    pytest.param(None, False, id="an agent's press opened it"),
    pytest.param(0.05, True, id="the person pressed just before it came"),
])
def test_a_menu_an_agent_opened_holds_no_agent_back(monkeypatch, tmp_path, pressed: float | None, foreign: bool) -> None:
    """A menu one call's press opened left every later call's input to
    that app, Escape included, waiting out 2.5 s and failing, each call
    being its own process."""
    watched = _Watched(monkeypatch, tmp_path, lambda now: PERSON)
    watched.pointed = TARGET
    monkeypatch.setattr(focus_module, "_SKY", object())
    monkeypatch.setattr(focus_module, "_above", lambda window: [{"kCGWindowOwnerPID": TARGET, "kCGWindowLayer": 101}])
    monkeypatch.setattr(focus_module, "_over", lambda target, window: False)
    monkeypatch.setattr(focus_module, "_release_theft", lambda: True)
    monkeypatch.setattr(focus_module, "_on_screen", lambda: [
        {"kCGWindowOwnerPID": TARGET, "kCGWindowLayer": 101, "kCGWindowNumber": 500},
        {"kCGWindowOwnerPID": TARGET, "kCGWindowLayer": 0, "kCGWindowNumber": 100},
    ])
    if pressed is not None:
        watched.state.heard = watched.state.heard_press = pressed
    held = watched.period()

    focus_module._hand_back(TARGET, held, 0.1)
    monkeypatch.setattr(focus_module, "_state", focus_module._State())

    assert (focus_module.foreign_menu(TARGET), focus_module.foreign_menu(OTHER)) == (foreign, False)


def test_a_note_goes_once_its_menu_closed(monkeypatch, tmp_path) -> None:
    """A closed menu's note let a menu the person opened later, which took
    the same window number, pass for an agent's."""
    monkeypatch.setattr(focus_module, "_SKY", object())
    monkeypatch.setattr(focus_module, "_intents", lambda: str(tmp_path))
    focus_module._note_menus(TARGET, {500})
    monkeypatch.setattr(focus_module, "_on_screen", list)
    assert not focus_module.foreign_menu(TARGET)
    monkeypatch.setattr(focus_module, "_on_screen", lambda: [
        {"kCGWindowOwnerPID": TARGET, "kCGWindowLayer": 101, "kCGWindowNumber": 500},
    ])

    assert focus_module.foreign_menu(TARGET)


def test_a_tooltip_or_a_drag_window_is_no_menu_to_wait_for(monkeypatch, tmp_path) -> None:
    """A tooltip the agent's hover showed, or the window of its own drag,
    would hold its next input as if the person had a menu open there."""
    monkeypatch.setattr(focus_module, "_SKY", object())
    monkeypatch.setattr(focus_module, "_intents", lambda: str(tmp_path))
    monkeypatch.setattr(focus_module, "_on_screen", lambda: [
        {"kCGWindowOwnerPID": TARGET, "kCGWindowLayer": 200, "kCGWindowNumber": 600},
        {"kCGWindowOwnerPID": TARGET, "kCGWindowLayer": 500, "kCGWindowNumber": 601},
    ])

    assert not focus_module.foreign_menu(TARGET)


@pytest.mark.parametrize(("pointed", "listening", "pressed", "clock", "near"), [
    pytest.param(PERSON, 1.0, 0.95, math.inf, False, id="a click at the pointer reaches another app"),
    pytest.param(TARGET, 1.0, 0.95, math.inf, True, id="the tap heard a press 50 ms ago"),
    pytest.param(TARGET, 1.0, 0.5, math.inf, False, id="the press was long enough ago for its menu to show"),
    pytest.param(TARGET, 0.05, -math.inf, 0.1, True, id="the tap just started: the HID clock saw a press"),
    pytest.param(TARGET, 0.05, -math.inf, math.inf, False, id="the tap just started: the HID clock saw none"),
])
def test_a_click_holds_for_a_press_of_the_persons_on_the_app_until_its_menu_shows(
    monkeypatch, tmp_path, pointed: int, listening: float, pressed: float, clock: float, near: bool,
) -> None:
    """The agent's click reached Safari between the person's right-click
    there and the menu it opened, which then never showed."""
    watched = _Watched(monkeypatch, tmp_path, lambda now: PERSON)
    monkeypatch.setattr(focus_module, "_SKY", object())
    monkeypatch.setattr(focus_module, "_since", lambda kinds: clock)
    watched.pointed = pointed
    watched.clock.now = 1.0
    watched.state.hearing_since = 1.0 - listening
    watched.state.heard_press = pressed

    assert focus_module.pressed_near(TARGET) == near
