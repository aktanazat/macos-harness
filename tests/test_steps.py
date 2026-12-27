"""Contract tests for ``mac.do.steps``: what it sends, and what it never sends."""

from __future__ import annotations

import inspect
import shutil
from pathlib import Path

import pytest
from test_ops import FakeHost

from macos_harness.errors import ErrorCode, MacOSError
from macos_harness.ops import Operations
from macos_harness.state import AppState, Read


class _StepsHost(FakeHost):
    """`FakeHost` with the focused-window reads a steps run makes around its steps."""

    def __init__(self) -> None:
        super().__init__()
        self._elements: dict[int, object] = {}

    def state(self, app: str | int) -> AppState:
        lines = {1: f'[1] text "{len(self.press_calls)} pressed"'}
        return AppState(
            "", {}, complete=True, lines=lines, seen={}, shows=lines, on_show=None,
            owner=lambda _: None, latest=lambda: Read(lines, {}, True), marks={}, known={}, window_id=5,
        )

    def _state_window(self, pid: int, window_id: int | None) -> object:
        return object()

    def _ax_window_id(self, window: object) -> int | None:
        return None


def test_steps_sends_nothing_after_a_step_whose_dispatch_is_uncertain() -> None:
    host = _StepsHost()
    host.press_results.extend([dict(host.match), MacOSError("press timed out", code=ErrorCode.TIMEOUT)])

    result = Operations(host, _sleep=lambda _seconds: None).steps(
        [{"op": "press", "text": "Save"}] * 3, app="Demo"
    )
    assert isinstance(result.strip, tuple)
    shutil.rmtree(result.strip[-1].parent)

    assert (result.status, result.stopped_at, len(host.press_calls)) == ("stopped", 1, 2)


def test_steps_returns_what_ran_when_a_later_step_fails_with_a_plain_python_error() -> None:
    host = _StepsHost()

    result = Operations(host, _sleep=lambda _seconds: None).steps(
        [{"op": "press", "text": "1"}, {"op": "type", "text": 5}, {"op": "press", "text": "2"}], app="Demo"
    )
    assert isinstance(result.strip, tuple)
    shutil.rmtree(result.strip[-1].parent)

    assert (result.status, result.stopped_at, len(host.press_calls)) == ("stopped", 1, 1)


def test_steps_matches_every_step_to_its_verb_before_sending_the_first() -> None:
    host = _StepsHost()
    operations = Operations(host, _sleep=lambda _seconds: None)

    with pytest.raises(MacOSError, match=r"steps\[1\] does not fit press"):
        operations.steps([{"op": "press", "text": "Save"}, {"op": "press", "txt": "Save"}], app="Demo")

    assert host.press_calls == []


def test_steps_stops_at_a_type_step_refused_under_secure_input() -> None:
    host = _StepsHost()
    host.secret_refusal = MacOSError(
        "type refuses to send text while the app it targets holds secure keyboard entry",
        code=ErrorCode.UNSUPPORTED_OP,
        details={"reason": "secure_input_in_app", "operation": "type", "pid": 41, "holder_pid": 41},
    )

    result = Operations(host, _sleep=lambda _seconds: None).steps(
        [{"op": "type", "text": "dummy"}, {"op": "key", "key": "return"}], app="Demo"
    )
    if isinstance(result.strip, tuple):
        shutil.rmtree(result.strip[-1].parent)

    assert (result.status, result.stopped_at) == ("stopped", 0)
    assert result.receipts[0].error["details"]["reason"] == "secure_input_in_app"
    assert (host.type_calls, host.key_calls) == ([], [])


def test_a_steps_control_is_found_on_its_turn_after_the_steps_before_it() -> None:
    """Found before the first step, it could be another row's by the time it was pressed."""
    host = _StepsHost()
    pressed_when_found: list[int] = []

    def find() -> dict[str, object]:
        pressed_when_found.append(len(host.press_calls))
        raise MacOSError("[4] changed since your last look", code=ErrorCode.ELEMENT_UNKNOWN)

    result = Operations(host, _sleep=lambda _seconds: None).steps(
        [{"op": "press", "text": "1"}, {"op": "press", "element": find}, {"op": "press", "text": "2"}], app="Demo"
    )
    assert isinstance(result.strip, tuple)
    shutil.rmtree(result.strip[-1].parent)

    assert (pressed_when_found, result.stopped_at, len(host.press_calls)) == ([1], 1, 1)


def test_a_form_is_filled_in_one_batch_each_field_set_as_mac_set_sets_it() -> None:
    """Agents filled forms field by field, a turn or more each: 76 forms in the logs since September."""
    from types import SimpleNamespace

    from macos_harness import worker

    sent: list[list[dict[str, object]]] = []

    def steps(calls: list[dict[str, object]], app: str) -> SimpleNamespace:
        sent.append(calls)
        return SimpleNamespace(to_json=dict, __str__=lambda self: "done")

    mac = SimpleNamespace(do=SimpleNamespace(steps=steps))
    form = [
        {"op": "set", "text": "Name", "value": "Pier Survey"},
        {"op": "set", "text": "Notes", "value": "one\ntwo"},
        {"op": "set", "text": "Urgent", "value": True},
        {"op": "set", "text": "Seats", "value": 4},
    ]
    worker.steps(mac, "Form", {"steps": form}, {})

    assert [(call["op"], call.get("value", call.get("desired"))) for call in sent[0]] == [
        ("fill", "Pier Survey"), ("set", "one\ntwo"), ("toggle", True), ("set", 4),
    ]
    for call in sent[0]:
        arguments = {key: value for key, value in call.items() if key != "op"}
        inspect.signature(getattr(Operations, call["op"])).bind(None, app="Form", **arguments)


def test_a_form_step_with_no_value_stops_the_batch_before_anything_is_sent() -> None:
    from types import SimpleNamespace

    from macos_harness import worker

    mac = SimpleNamespace(do=SimpleNamespace(steps=lambda calls, app: pytest.fail("sent")))
    with pytest.raises(MacOSError, match=r"steps\[1\] sets no value"):
        worker.steps(mac, "Form", {"steps": [{"op": "set", "text": "Name", "value": "Ann"}, {"op": "set", "text": "Notes"}]}, {})


def test_steps_captures_at_most_one_before_picture_and_suppresses_intermediate_hold_captures() -> None:
    import contextlib

    host = _StepsHost()
    pictures: list[int] = []
    unheld_flags: list[bool] = []
    current_unheld = False

    @contextlib.contextmanager
    def unheld_input(unheld: bool):
        nonlocal current_unheld
        prev = current_unheld
        current_unheld = unheld
        try:
            yield
        finally:
            current_unheld = prev

    host._ax_window_id = lambda window: 5  # type: ignore[method-assign]
    host._window_image = lambda window_id, **kwargs: (pictures.append(window_id), "pic")[1]  # type: ignore[attr-defined]
    host._unheld_input = unheld_input  # type: ignore[attr-defined]
    orig_ax_press = host.ax_press

    def tracked_press(**kwargs: object) -> dict[str, object]:
        unheld_flags.append(current_unheld)
        return orig_ax_press(**kwargs)

    host.ax_press = tracked_press  # type: ignore[method-assign]
    result = Operations(host, _sleep=lambda _seconds: None).steps(
        [{"op": "press", "text": "A"}, {"op": "press", "text": "B"}, {"op": "press", "text": "C"}], app="Demo"
    )

    assert result.ok
    assert pictures == [5]
    assert unheld_flags == [True, True, False]


def test_steps_string_set_falls_back_from_unfocused_fill_to_set_and_annotates_unsettable() -> None:
    from types import SimpleNamespace

    from test_ops import FormHost, _SleepClock

    from macos_harness import worker

    class _BatchFormHost(FormHost):
        def __init__(self, *, accepts_set: bool) -> None:
            super().__init__()
            self._elements: dict[int, object] = {}
            self.accepts_set = accepts_set

        def _frontmost_app(self) -> dict[str, object]:
            return {"name": "Other", "pid": 999}

        def set(self, index: int, value: object, attribute: str = "AXValue") -> None:
            if attribute == "AXFocused":
                return
            if attribute == "AXValue" and not self.accepts_set:
                return
            super().set(index, value, attribute)

        def state(self, app: str | int) -> AppState:
            lines = {1: f'[1] textField "Domain" = "{self.value}"'}
            return AppState(
                "", {}, complete=True, lines=lines, seen={}, shows=lines, on_show=None,
                owner=lambda _: None, latest=lambda: Read(lines, {}, True), marks={}, known={}, window_id=5,
            )

        def _state_window(self, pid: int, window_id: int | None) -> object:
            return object()

        def _ax_window_id(self, window: object) -> int | None:
            return None

    clock = _SleepClock()
    host = _BatchFormHost(accepts_set=True)
    mac = SimpleNamespace(do=Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep))
    ok = worker.steps(mac, "Demo", {"steps": [{"op": "set", "identifier": "domain", "value": "pier-survey.org"}]}, {})

    assert ok["steps"]["status"] == "done"
    assert host.value == "pier-survey.org"
    assert "set through Accessibility" in ok["summary"]
    assert ok["steps"]["duration_s"] <= 0.2

    webkit_clock = _SleepClock()
    webkit = _BatchFormHost(accepts_set=False)
    webkit_mac = SimpleNamespace(do=Operations(webkit, _monotonic=webkit_clock.monotonic, _sleep=webkit_clock.sleep))
    failed = worker.steps(webkit_mac, "Demo", {"steps": [{"op": "set", "identifier": "domain", "value": "pier-survey.org"}]}, {})
    if isinstance(failed["steps"]["strip"], list) and failed["steps"]["strip"]:
        shutil.rmtree(Path(failed["steps"]["strip"][-1]).parent)

    assert failed["steps"]["status"] == "stopped"
    assert "took no keyboard focus" in failed["steps"]["error"]["message"]
    assert failed["steps"]["duration_s"] <= 0.5
