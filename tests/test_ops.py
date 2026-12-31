"""Hermetic contract tests for the receipted ``mac.do`` surface."""

from __future__ import annotations

import contextlib
import copy
import gc
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import ClassVar, NamedTuple

import pytest

from macos_harness import activity, receipt_log
from macos_harness._input_lock import app_input
from macos_harness.errors import (
    ApplicationNotFoundError,
    ErrorCode,
    FocusChangedError,
    MacOSError,
)
from macos_harness.macos import MacOS, _AppIdentity
from macos_harness.ops import Operations
from macos_harness.receipts import (
    Acted,
    Executor,
    OperationError,
    Outcome,
    Receipt,
    canonical_json,
    canonicalize,
    equals,
    gone,
    present,
)


class FakeAX:
    _ALIASES: ClassVar[dict[str, str]] = {
        "any": "AXAnyTypeSearchKey",
        "button": "AXButtonSearchKey",
        "checkbox": "AXCheckBoxSearchKey",
        "textfield": "AXTextFieldSearchKey",
    }

    def _search_key(self, search_key: str | None, role: str | None) -> str:
        if search_key is not None and role is not None:
            raise MacOSError("Pass role or search_key, not both", code=ErrorCode.BAD_REQUEST)
        if role is None:
            return search_key or "AXAnyTypeSearchKey"
        normalized = role.casefold().replace(" ", "").replace("-", "").replace("_", "")
        try:
            return self._ALIASES[normalized]
        except KeyError as exc:
            raise MacOSError("Unsupported role", code=ErrorCode.BAD_REQUEST) from exc


class _Window(NamedTuple):
    window_id: int
    origin: tuple[float, float]


class FakeHost:
    def __init__(self) -> None:
        self._backend = "python"
        self._native_client: object | None = None
        self.ax = FakeAX()
        self.identity = _AppIdentity(41, "com.example.demo", 1000.0, "Demo", None)
        self.process_running = True
        self.process_error: MacOSError | None = None
        self.app_info: dict[str, object] = {
            "pid": 41,
            "name": "Demo",
            "bundle_id": "com.example.demo",
        }
        self.match: dict[str, object] = {
            "element_index": 7,
            "role": "AXButton",
            "title": "Save",
            "description": None,
            "identifier": "save",
            "actions": ["AXPress"],
            "app": self.app_info,
        }
        self.wait_results: deque[dict[str, object] | MacOSError] = deque()
        self.wait_calls: list[dict[str, object]] = []
        self.gone_calls: list[dict[str, object]] = []
        self.gone_error: MacOSError | None = None
        self.value: object = False
        self.get_results: deque[object | MacOSError] = deque()
        self.set_error: MacOSError | None = None
        self.action_error: BaseException | None = None
        self.key_error: BaseException | None = None
        self.validation_error: MacOSError | None = None
        self.guard_error: FocusChangedError | None = None
        self.person_error: MacOSError | None = None
        self.action_hook: Callable[[], None] | None = None
        self.key_hook: Callable[[], None] | None = None
        self.wait_hook: Callable[[], None] | None = None
        self.toggle_on_press = False
        self.action_calls = 0
        self.set_calls = 0
        self.key_calls: list[tuple[str, str | int | None]] = []
        self.key_repeats: list[int] = []
        self.validated_keys: list[str] = []
        self.ensure_accessibility_calls = 0
        self.ensure_post_events_calls = 0
        self.guard_focus_calls = 0
        self.press_calls: list[dict[str, object]] = []
        self.press_results: deque[dict[str, object] | BaseException] = deque()
        self.press_hook: Callable[[], None] | None = None
        # A `MacOSError` queued here is raised by that `_focus_sample` call.
        self.focus_samples: deque[dict[str, object] | MacOSError] = deque()
        self.focus_hook: Callable[[], None] | None = None
        self.frontmost_hook: Callable[[], None] | None = None
        self.focus_sample: dict[str, object] = {
            "frontmost_pid": 41,
            "window": "Untitled",
            "focused": {"role": "AXTextArea", "value": "old", "selected_range": {"location": 3, "length": 0}},
        }
        self.focus_sample_calls = 0
        self.click_calls: list[dict[str, object]] = []
        self.click_error: BaseException | None = None
        self.element_clicks: list[tuple[object, int]] = []
        self.element_click_error: MacOSError | None = None
        self.type_calls: list[tuple[str, str | int | None]] = []
        self.type_error: BaseException | None = None
        self.screen_point_error: MacOSError | None = None
        self.screen_point_calls: list[dict[str, object]] = []
        self.target_window_error: MacOSError | None = None
        self.target_window_calls: list[tuple[int, tuple[float, float], int | None]] = []
        self.screenshots_used: list[object] = []
        self.keyboard_target_error: MacOSError | None = None
        self.keyboard_targets: list[tuple[int, int]] = []
        self.keyboard_windows: list[int | None] = []
        self.elements: dict[int, object] = {7: object(), 9: object()}
        # Each `_focused_element` call takes the next index; none left is None.
        self.keyboard_focus: deque[int | None] = deque()
        # `_refuse_secret_input` raises this from its check numbered
        # ``secret_refused_from`` on, counting from 0.
        self.secret_refusal: MacOSError | None = None
        self.secret_refused_from = 0
        self.secret_checks: list[tuple[int, str]] = []

    def _resolve_app(self, query: str | int | None) -> tuple[object, dict[str, object]]:
        if query is None:
            raise MacOSError("missing app", code=ErrorCode.BAD_REQUEST)
        return object(), dict(self.app_info)

    def _process_identity(self, query: str | int) -> _AppIdentity:
        if self.process_error is not None:
            raise self.process_error
        if not self.process_running:
            raise ApplicationNotFoundError("App exited")
        return self.identity

    def _identity_from_info(self, info: dict[str, object]) -> _AppIdentity:
        return self._process_identity(info["pid"])

    def exit(self) -> None:
        self.process_running = False

    _same_process = MacOS._same_process
    _observe_process = MacOS._observe_process
    _press_or_click = MacOS._press_or_click
    _modifier_flags = staticmethod(MacOS._modifier_flags)

    def click(self, *, element: int | Mapping[str, object], app: int) -> None:
        """`MacOS.click` aimed at an element: recorded, or ``element_click_error`` raised."""
        if self.element_click_error is not None:
            raise self.element_click_error
        self.element_clicks.append((element, app))

    def _ensure_accessibility(self) -> None:
        self.ensure_accessibility_calls += 1

    def _ensure_post_events(self) -> None:
        self.ensure_post_events_calls += 1

    def _validate_key(self, key: str) -> None:
        self.validated_keys.append(key)
        if self.validation_error is not None:
            raise self.validation_error

    def _require_agents_app(self, pid: int, doing: str) -> None:
        del pid, doing

    def _script_through_door(self, source: str, *, timeout: float) -> None:
        del source, timeout

    def _validate_button(self, button: str) -> str:
        if button.casefold() not in {"left", "right", "middle"}:
            raise MacOSError(
                f"Unknown mouse button {button!r}",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "button", "value": button},
            )
        return button.casefold()

    def _validate_clicks(self, clicks: int) -> int:
        if not 1 <= clicks <= 3:
            raise MacOSError(
                f"clicks must be a count from 1 to 3, not {clicks!r}",
                code=ErrorCode.BAD_REQUEST,
                details={"parameter": "clicks", "value": clicks, "limit": 3},
            )
        return clicks

    def _use_screenshot(self, screenshot: object) -> None:
        self.screenshots_used.append(screenshot)

    def _screen_point(
        self, x: float, y: float, coordinate_space: str, *, pid: int | None = None
    ) -> tuple[float, float]:
        self.screen_point_calls.append(
            {"x": x, "y": y, "coordinate_space": coordinate_space, "pid": pid}
        )
        if self.screen_point_error is not None:
            raise self.screen_point_error
        if coordinate_space == "screen":
            return float(x), float(y)
        return float(x) + 100.0, float(y) + 200.0

    def _require_in_place(self, x: float, y: float, coordinate_space: str) -> None:
        return None

    def _pictured_window(self, window_id: int | None, coordinate_space: str) -> int | None:
        return window_id

    def _target_window(
        self, pid: int, point: tuple[float, float], window_id: int | None = None
    ) -> _Window:
        """The app's window under ``point``, or the one ``window_id`` names."""
        self.target_window_calls.append((pid, point, window_id))
        if self.target_window_error is not None:
            raise self.target_window_error
        return _Window(7 if window_id is None else window_id, (100.0, 200.0))

    def _focus_sample(self, pid: int) -> dict[str, object]:
        assert pid == 41
        self.focus_sample_calls += 1
        if self.focus_hook is not None:
            self.focus_hook()
        if self.focus_samples:
            sample = self.focus_samples.popleft()
            if isinstance(sample, MacOSError):
                raise sample
            self.focus_sample = sample
        return copy.deepcopy(self.focus_sample)

    def _frontmost_app(self) -> dict[str, object]:
        if self.frontmost_hook is not None:
            self.frontmost_hook()
        return dict(self.app_info)

    def _guard_focus(
        self,
        before: dict[str, object] | None,
        target_pid: int,
        operation: str,
    ) -> None:
        del before, target_pid, operation
        self.guard_focus_calls += 1
        if self.guard_error is not None:
            raise self.guard_error

    def _yield_to_person(self, pid: int | None, operation: str, *, forward: bool = False) -> None:
        del pid, operation, forward
        if self.person_error is not None:
            raise self.person_error

    def _checked_input(self, checked: bool) -> contextlib.AbstractContextManager[None]:
        del checked
        return contextlib.nullcontext()

    def _unheld_input(self, unheld: bool) -> contextlib.AbstractContextManager[None]:
        del unheld
        return contextlib.nullcontext()

    def _element(self, element_index: int | Mapping[str, object]) -> object:
        if isinstance(element_index, Mapping):
            element_index = int(element_index["element_index"])
        return self.elements[element_index]

    def _element_pid(self, element: int | Mapping[str, object]) -> int | None:
        named = element.get("pid") if isinstance(element, Mapping) else None
        return named if isinstance(named, int) else None

    def _remember_element(self, element: object) -> int:
        for index, held in self.elements.items():
            if held is element:
                return index
        index = max(self.elements, default=0) + 1
        self.elements[index] = element
        return index

    def _refuse_secret_input(self, pid: int, operation: str) -> None:
        self.secret_checks.append((pid, operation))
        if self.secret_refusal is not None and len(self.secret_checks) > self.secret_refused_from:
            raise self.secret_refusal

    def _focused_element(self, pid: int, window_id: int | None) -> int | None:
        assert pid == 41
        del window_id
        return self.keyboard_focus.popleft() if self.keyboard_focus else None

    def _is_ax_element(self, value: object) -> bool:
        del value
        return True

    def ax_wait(self, **kwargs: object) -> dict[str, object]:
        self.wait_calls.append(dict(kwargs))
        if self.wait_hook is not None:
            self.wait_hook()
        cross_app = kwargs.get("all_apps") or kwargs.get("apps") is not None
        exact = any(kwargs.get(name) for name in ("title", "identifier", "description"))
        if cross_app and kwargs.get("text") is None and not exact:
            raise MacOSError(
                "Cross-app AX search requires non-empty text or an exact selector",
                code=ErrorCode.BAD_REQUEST,
            )
        if self.wait_results:
            result = self.wait_results.popleft()
            if isinstance(result, MacOSError):
                raise result
            return dict(result)
        return dict(self.match)

    def ax_wait_gone(self, **kwargs: object) -> None:
        self.gone_calls.append(dict(kwargs))
        if self.gone_error is not None:
            raise self.gone_error

    def ax_press(self, **kwargs: object) -> dict[str, object]:
        self.press_calls.append(dict(kwargs))
        if self.press_hook is not None:
            self.press_hook()
        if self.press_results:
            result = self.press_results.popleft()
            if isinstance(result, BaseException):
                raise result
            return dict(result)
        return dict(self.match)

    def get(self, element_index: int, attribute: str = "AXValue") -> object:
        assert element_index == 7
        assert attribute
        if self.get_results:
            result = self.get_results.popleft()
            if isinstance(result, MacOSError):
                raise result
            return result
        return self.value

    def set(self, element_index: int, value: object, attribute: str = "AXValue") -> None:
        assert element_index == 7
        assert attribute
        self.set_calls += 1
        if self.set_error is not None:
            raise self.set_error
        self.value = value

    def perform_action(self, element_index: int | Mapping[str, object], action: str = "AXPress") -> None:
        if isinstance(element_index, Mapping):
            element_index = int(element_index["element_index"])
        assert element_index == 7
        assert action == "AXPress"
        self.action_calls += 1
        if self.action_hook is not None:
            self.action_hook()
        if self.action_error is not None:
            raise self.action_error
        if self.toggle_on_press:
            self.value = not bool(self.value)

    def key(
        self, key: str, *, app: str | int | None = None, window_id: int | None = None, repeat: int = 1
    ) -> None:
        self.key_calls.append((key, app))
        self.key_repeats.append(repeat)
        self.keyboard_windows.append(window_id)
        if self.key_hook is not None:
            self.key_hook()
        if self.key_error is not None:
            raise self.key_error

    def _post_click(
        self,
        pid: int,
        point: tuple[float, float],
        window: _Window,
        *,
        button: str,
        clicks: int,
        modifiers: int = 0,
    ) -> None:
        self.click_calls.append(
            {"pid": pid, "point": point, "window_id": window.window_id, "button": button, "clicks": clicks}
            | ({"modifiers": modifiers} if modifiers else {})
        )
        if self.click_error is not None:
            raise self.click_error

    def type(self, text: str, *, app: str | int | None = None, window_id: int | None = None) -> None:
        self.type_calls.append((text, app))
        self.keyboard_windows.append(window_id)
        if self.type_error is not None:
            raise self.type_error

    def _keyboard_target(self, pid: int, window_id: int) -> None:
        self.keyboard_targets.append((pid, window_id))
        if self.keyboard_target_error is not None:
            raise self.keyboard_target_error


def _exit_script(returncode: int = 0, *, stdout: bytes = b"", stderr: bytes = b"") -> str:
    """A tiny, fully-controlled child: drain stdin, write ``stdout``/
    ``stderr``, exit ``returncode``. `PopenFactory` execs this (or a
    caller-supplied variant) in place of the literal ``osascript``/
    ``osacompile`` ``command[0]``, so `_run_osascript`'s real pipe
    draining and process handling run against a genuine subprocess.
    """
    return (
        "import sys\n"
        "sys.stdin.buffer.read()\n"
        f"sys.stdout.buffer.write({stdout!r})\n"
        f"sys.stderr.buffer.write({stderr!r})\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stderr.buffer.flush()\n"
        f"sys.exit({returncode})\n"
    )


def _flood_script(total_bytes: int) -> str:
    """A child that writes exactly ``total_bytes`` of ``b"x"`` to stdout in
    64KiB chunks, then exits 0 -- proving `_run_osascript` hashes and
    counts a large stream correctly without ever buffering all of it.
    """
    return (
        "import sys\n"
        f"total = {total_bytes}\n"
        "chunk = b'x' * 65536\n"
        "written = 0\n"
        "while written < total:\n"
        "    n = min(len(chunk), total - written)\n"
        "    sys.stdout.buffer.write(chunk[:n])\n"
        "    written += n\n"
        "sys.stdout.buffer.flush()\n"
        "sys.exit(0)\n"
    )


def _hang_with_descendant_script(marker_path: Path) -> str:
    """A child that spawns a real grandchild (``/bin/sleep 60``, left in
    the *same* process group since it never calls ``setsid`` itself),
    writes that grandchild's pid to ``marker_path``, then also hangs --
    proving a `run` timeout kills the *entire* process group, not just
    the direct ``osascript`` child.
    """
    return (
        "import subprocess, sys, time\n"
        f"marker = {str(marker_path)!r}\n"
        "child = subprocess.Popen(['/bin/sleep', '60'])\n"
        "with open(marker, 'w') as f:\n"
        "    f.write(str(child.pid))\n"
        "time.sleep(60)\n"
    )


class PopenFactory:
    """A `_Spawner` for hermetic ``run`` tests.

    Each call execs a real, small, fully-controlled Python subprocess
    (``sys.executable -c <script>``) in place of the literal
    ``command[0]`` -- a real child with real OS pipes and its own real
    process group -- instead of hand-faking `Popen`'s surface, so
    `_run_osascript`'s actual draining, deadline, and process-group-kill
    logic all run against a genuine subprocess. ``command``/kwargs for
    every call are still recorded in `.calls`, for assertions against
    exactly what `Operations.run` itself built.
    """

    def __init__(self, scripts: Sequence[str] = (), *, error: OSError | None = None) -> None:
        self.scripts = deque(scripts)
        self.calls: list[tuple[list[str], dict[str, object]]] = []
        self.error = error

    def __call__(self, command: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        self.calls.append((list(command), dict(kwargs)))
        if self.error is not None:
            raise self.error
        script = self.scripts.popleft() if self.scripts else _exit_script()
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)  # type: ignore[call-overload]


class RaisingWaitProcess:
    """A `_Process` double whose `wait` always raises -- the one
    deterministic way to exercise `_run_osascript`'s own unexpected-
    failure cleanup path (its ``except (RuntimeError, OSError)``, and
    `_abandon`'s own ``except (subprocess.TimeoutExpired,
    ProcessLookupError)`` reap), without depending on a genuine,
    unrepeatable OS-level race. `ProcessLookupError` is itself a
    realistic `wait()` failure -- the same race `_abandon`'s reap is
    built to tolerate: the process already reaped elsewhere. `pid` is a
    made-up, never-real process id, so `_kill_process_group`'s
    `os.killpg` calls are harmless no-ops (`ProcessLookupError`, caught)
    rather than signaling anything real.
    """

    def __init__(self) -> None:
        self.pid = 2**31 - 1
        self.returncode: int | None = None
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self.wait_calls = 0

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        self.wait_calls += 1
        raise ProcessLookupError("unexpected wait failure")

    def kill(self) -> None:
        pass


class RaisingWaitSpawner:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, object]]] = []
        self.process = RaisingWaitProcess()

    def __call__(self, command: list[str], **kwargs: object) -> RaisingWaitProcess:
        self.calls.append((list(command), dict(kwargs)))
        return self.process


def _ops(
    *,
    spawn: PopenFactory | None = None,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    wall_clock: Callable[[], float] | None = None,
) -> tuple[FakeHost, Operations]:
    host = FakeHost()
    kwargs: dict[str, object] = {"_sleep": sleep if sleep is not None else lambda _seconds: None}
    if spawn is not None:
        kwargs["_spawn"] = spawn
    if monotonic is not None:
        kwargs["_monotonic"] = monotonic
    if wall_clock is not None:
        kwargs["_wall_clock"] = wall_clock
    return host, Operations(host, **kwargs)


def _failed(call: Callable[[], object]) -> OperationError:
    with pytest.raises(OperationError) as caught:
        call()
    return caught.value


def _value_summary(value: object) -> dict[str, object]:
    """Mirrors ``ops._value_summary``: the exact ``{"type", "length",
    "sha256"}`` shape a `set`/`toggle` receipt's ``request``/``observed``/
    error ``details`` value should reduce to, never the raw value
    itself."""
    text = canonical_json(canonicalize(value))
    return {
        "type": type(value).__name__,
        "length": len(text),
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def _delayed_clock(
    calls_before_jump: int, *, start: float = 100.0, jump_to: float = 1_000_000.0
) -> Callable[[], float]:
    """A fake monotonic clock that reads ``start`` for the first
    ``calls_before_jump`` calls, then freezes at ``jump_to`` forever.

    Simulates one operation's shared deadline running out mid-flight
    (between its own ``calls_before_jump``-th and next monotonic read)
    while leaving a *subsequent* operation on the same `Operations` --
    which gets its own fresh `_Deadline` starting from whatever the
    clock reads at that point, and every read after that is the same
    frozen ``jump_to`` -- a full, unexhausted budget of its own.
    """
    calls = 0

    def _monotonic() -> float:
        nonlocal calls
        calls += 1
        return start if calls <= calls_before_jump else jump_to

    return _monotonic


class _SleepClock:
    """A monotonic clock that only advances inside ``sleep``: every read
    between two sleeps returns the same instant, so a polling loop's
    deadline arithmetic depends on the sleeps it asked for and never on
    how many times it happened to read the clock."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_operations_weak_host_matches_other_child_surfaces() -> None:
    host, operations = _ops()
    del host
    gc.collect()

    with pytest.raises(MacOSError) as caught:
        operations.recall("missing")

    assert caught.value.code == ErrorCode.UNSUPPORTED_OP


def test_operations_used_from_a_different_pid_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulates the one thing a real ``fork()`` would do: hand this
    object to a "process" whose pid no longer matches the one that
    constructed it. Mirrors
    `test_client_used_from_a_different_pid_fails_closed` in
    `test_native_protocol.py` -- the creator pid is monkeypatched
    directly instead of really forking the test runner."""
    host, operations = _ops()
    monkeypatch.setattr(operations, "_creator_pid", operations._creator_pid + 1)

    calls: list[Callable[[], object]] = [
        lambda: operations.press(app="Demo", text="Save"),
        lambda: operations.set("x", app="Demo", text="Field"),
        lambda: operations.toggle(True, app="Demo", text="Enabled"),
        lambda: operations.key("return", app="Demo"),
        lambda: operations.recall("missing"),
    ]
    for call in calls:
        with pytest.raises(MacOSError, match="fork boundary") as caught:
            call()
        assert caught.value.code == ErrorCode.UNSUPPORTED_OP

    assert host.wait_calls == []
    assert host.action_calls == 0
    assert host.set_calls == 0
    assert host.key_calls == []
    assert host.press_calls == []


def test_ledger_is_scoped_to_one_operations_instance() -> None:
    """A ``once`` token reserved on one `Operations` is invisible to a
    second, independent `Operations` -- even one built on the very same
    host -- since each instance gets its own fresh ``_Ledger`` with no
    cross-instance or cross-process sharing."""
    host = FakeHost()
    first = Operations(host)
    second = Operations(host)

    first_receipt = first.press(app="Demo", text="Save", once="shared-token")

    assert first_receipt.outcome is Outcome.DONE
    assert first_receipt.replayed is False

    second_receipt = second.press(app="Demo", text="Save", once="shared-token")

    assert second_receipt.outcome is Outcome.DONE
    assert second_receipt.replayed is False
    assert len(host.press_calls) == 2


def test_ax_mutations_require_exactly_one_scope() -> None:
    _host, operations = _ops()

    with pytest.raises(MacOSError, match="exactly one"):
        operations.press(text="Save")
    with pytest.raises(MacOSError, match="exactly one"):
        operations.set("x", app="Demo", all_apps=True, text="Save")
    with pytest.raises(MacOSError, match="exactly one"):
        operations.toggle(True, app="Demo", apps=["Other"], text="Save")


@pytest.mark.parametrize("bad_app", ["", 0, -5])
def test_ax_mutations_reject_empty_or_nonpositive_app_selector(bad_app: object) -> None:
    host, operations = _ops()

    calls: list[Callable[[], object]] = [
        lambda: operations.press(app=bad_app, text="Save"),
        lambda: operations.set("x", app=bad_app, text="Field"),
        lambda: operations.toggle(True, app=bad_app, text="Enabled"),
        lambda: operations.key("return", app=bad_app),
    ]
    for call in calls:
        with pytest.raises(MacOSError) as caught:
            call()
        assert caught.value.code == ErrorCode.BAD_REQUEST

    assert host.wait_calls == []
    assert host.action_calls == 0
    assert host.set_calls == 0
    assert host.key_calls == []
    assert host.press_calls == []


def test_apps_iterable_rejects_empty_or_nonpositive_items_after_materializing_once() -> None:
    host, operations = _ops()
    yielded: list[object] = []

    def apps() -> Iterator[str]:
        for value in ("Demo", "", "Other"):
            yielded.append(value)
            yield value

    with pytest.raises(MacOSError) as caught:
        operations.press(apps=apps(), text="Save")

    assert caught.value.code == ErrorCode.BAD_REQUEST
    # Materialized exactly once (by `_freeze_apps`), not re-iterated by
    # the item validation that runs after it.
    assert yielded == ["Demo", "", "Other"]
    assert host.wait_calls == []


def test_apps_generator_is_materialized_once_and_reused() -> None:
    host, operations = _ops()
    yielded: list[str] = []

    def apps() -> Iterator[str]:
        for name in ("Demo", "Other"):
            yielded.append(name)
            yield name

    receipt = operations.press(apps=apps(), text="Save", dry_run=True)

    assert yielded == ["Demo", "Other"]
    scope = receipt.request["scope"]
    assert scope["apps"] == ("Demo", "Other")
    assert host.wait_calls[0]["apps"] == ("Demo", "Other")
    assert receipt.verified is False


def test_cross_app_scope_forwards_fail_closed_text_rule() -> None:
    _host, operations = _ops()

    error = _failed(lambda: operations.press(all_apps=True))

    assert error.code == ErrorCode.BAD_REQUEST
    assert error.receipt.acted is Acted.NO


def test_press_dry_run_does_not_dispatch_or_reserve_token() -> None:
    host, operations = _ops()

    planned = operations.press(app="Demo", text="Save", once="press-1", dry_run=True)
    done = operations.press(app="Demo", text="Save", once="press-1")

    assert planned.outcome is Outcome.PLANNED
    assert planned.acted is Acted.NO
    assert planned.verified is False
    assert done.outcome is Outcome.DONE
    assert host.action_calls == 0
    assert len(host.press_calls) == 1


def test_press_replay_does_not_resolve_again() -> None:
    host, operations = _ops()
    original = operations.press(app="Demo", text="Save", once="replay")
    host.press_results.append(MacOSError("target is gone", code=ErrorCode.TIMEOUT))

    replay = operations.press(app="Demo", text="Save", once="replay")

    assert original.replayed is False
    assert replay.replayed is True
    assert len(host.press_calls) == 1


def test_press_verifies_gone_with_inherited_scope() -> None:
    host, operations = _ops()

    receipt = operations.press(
        app="Demo",
        text="Save",
        postcondition=gone("Save", role="button"),
    )

    assert receipt.outcome is Outcome.DONE
    assert receipt.verified is True
    assert host.gone_calls[0]["app"] == "Demo"
    assert host.gone_calls[0]["search_key"] == "AXButtonSearchKey"


def test_press_exact_selectors_reach_the_dispatch_the_receipt_and_the_postcondition() -> None:
    """An exact selector is part of what was asked, so it must reach the
    press, be recorded in the receipt (a replay with a different exact
    selector is a different request), and reach the wait that verifies
    the postcondition."""
    host, operations = _ops()

    receipt = operations.press(
        app="Demo",
        text="Save",
        title="Save",
        identifier="_NS:9",
        postcondition=present(identifier="_NS:10", description="Saved"),
    )

    assert receipt.outcome is Outcome.DONE
    assert host.press_calls[0]["title"] == "Save"
    assert host.press_calls[0]["identifier"] == "_NS:9"
    assert host.press_calls[0]["description"] is None
    assert receipt.request["title"] == "Save"
    assert receipt.request["identifier"] == "_NS:9"
    assert receipt.request["description"] is None
    assert receipt.request["postcondition"]["text"] is None
    assert receipt.request["postcondition"]["identifier"] == "_NS:10"
    assert receipt.request["postcondition"]["description"] == "Saved"
    assert host.wait_calls[0]["identifier"] == "_NS:10"
    assert host.wait_calls[0]["description"] == "Saved"
    assert host.wait_calls[0]["text"] is None


def test_press_gone_postcondition_with_only_an_exact_selector_is_verified() -> None:
    host, operations = _ops()

    receipt = operations.press(
        app="Demo",
        text="Save",
        postcondition=gone(title="Save", role="button"),
    )

    assert receipt.verified is True
    assert host.gone_calls[0]["title"] == "Save"
    assert host.gone_calls[0]["text"] is None


@pytest.mark.parametrize("field", ["title", "identifier", "description"])
def test_press_rejects_an_empty_exact_selector_before_dispatch(field: str) -> None:
    host, operations = _ops()

    with pytest.raises(MacOSError, match=f"{field} must be a non-empty str") as exc_info:
        operations.press(app="Demo", text="Save", **{field: ""})

    assert exc_info.value.code == ErrorCode.BAD_REQUEST
    assert host.press_calls == []


def test_press_exact_selector_alone_satisfies_a_cross_app_search() -> None:
    host, operations = _ops()

    receipt = operations.press(all_apps=True, identifier="_NS:9")

    assert receipt.outcome is Outcome.DONE
    assert host.wait_calls[0]["text"] is None
    assert host.wait_calls[0]["identifier"] == "_NS:9"


def test_press_focus_failure_is_finalized_and_never_redispatched() -> None:
    host, operations = _ops()
    host.press_results.append(FocusChangedError("focus moved"))

    first = _failed(lambda: operations.press(app="Demo", text="Save", once="focus"))
    second = _failed(lambda: operations.press(app="Demo", text="Save", once="focus"))

    assert first.code == ErrorCode.FOCUS_CHANGED
    assert first.receipt.acted is Acted.YES
    assert second.receipt.replayed is True
    assert len(host.press_calls) == 1


def test_press_verification_failure_is_finalized_without_redispatch() -> None:
    host, operations = _ops()
    host.gone_error = MacOSError("still present", code=ErrorCode.TIMEOUT)

    first = _failed(
        lambda: operations.press(
            app="Demo",
            text="Save",
            postcondition=gone("Save", role="button"),
            once="verify",
        )
    )
    second = _failed(
        lambda: operations.press(
            app="Demo",
            text="Save",
            postcondition=gone("Save", role="button"),
            once="verify",
        )
    )

    assert first.receipt.acted is Acted.YES
    assert first.receipt.verified is False
    assert second.receipt.replayed is True
    assert len(host.press_calls) == 1


def test_press_atomic_pre_dispatch_failure_is_replayed_not_redispatched_on_same_once() -> None:
    """Unlike the old resolve-then-dispatch pipeline, an atomic
    ``ax_press`` reserves its ``once`` token *before* the call, so even
    a resolution-only failure is already on record after the first
    attempt: a second call with the same token replays that failure
    instead of dispatching a fresh search."""
    host, operations = _ops()
    host.press_results.append(MacOSError("no AXPress action", code=ErrorCode.UNSUPPORTED_OP))

    error = _failed(lambda: operations.press(app="Demo", text="Save", once="retryable"))
    replay = _failed(lambda: operations.press(app="Demo", text="Save", once="retryable"))

    assert error.receipt.acted is Acted.NO
    assert error.receipt.replayed is False
    assert replay.receipt.replayed is True
    assert len(host.press_calls) == 1


def test_press_malformed_owner_pid_fails_without_burning_once_token() -> None:
    """Only reachable for `apps`/`all_apps` scope now: a single, explicit
    `app` dispatches atomically through `ax_press`, which resolves its
    own target pid internally (see `test_press_atomic_*` above)."""
    host, operations = _ops()
    host.match["app"] = {**host.app_info, "pid": "not-a-pid"}

    error = _failed(lambda: operations.press(apps=["Demo"], text="Save", once="bad-pid"))
    host.match["app"] = dict(host.app_info)
    receipt = operations.press(apps=["Demo"], text="Save", once="bad-pid")

    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    assert error.receipt.once == "bad-pid"
    assert receipt.outcome is Outcome.DONE
    assert receipt.replayed is False
    assert host.action_calls == 1


def test_press_deadline_exhausted_before_dispatch_fails_without_acting_or_burning_token() -> None:
    host, operations = _ops(monotonic=_delayed_clock(1))

    error = _failed(
        lambda: operations.press(app="Demo", text="Save", once="deadline-press", timeout=5.0)
    )

    assert error.receipt.outcome is Outcome.FAILED
    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    assert error.receipt.error["code"] == ErrorCode.TIMEOUT.value
    assert error.receipt.error["details"]["reason"] == "deadline_exhausted_before_dispatch"
    assert host.press_calls == []

    # The earlier deadline failure never reserved the once token (it
    # returned before the ledger's `reserve()` call), so a fresh
    # attempt with the same token -- and a clock that has stopped
    # advancing, so this second call's own deadline is unexhausted --
    # dispatches normally instead of colliding with a stuck reservation.
    receipt = operations.press(app="Demo", text="Save", once="deadline-press")

    assert receipt.outcome is Outcome.DONE
    assert receipt.replayed is False
    assert len(host.press_calls) == 1


def test_press_gone_postcondition_deadline_exhausted_fails_without_polling() -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    host.press_hook = lambda: clock.sleep(5.0)

    error = _failed(
        lambda: operations.press(
            app="Demo",
            text="Save",
            postcondition=gone("Save", role="button"),
            once="gone-deadline",
            timeout=5.0,
        )
    )

    assert error.receipt.acted is Acted.YES
    assert error.receipt.changed is None
    assert error.receipt.verified is False
    assert error.receipt.error["code"] == ErrorCode.TIMEOUT.value
    assert error.receipt.error["details"]["reason"] == "deadline_exhausted_before_verification"
    assert host.gone_calls == []
    assert len(host.press_calls) == 1


def test_press_changed_is_none_without_a_verified_postcondition_true_once_verified() -> None:
    host, operations = _ops()

    no_postcondition = operations.press(app="Demo", text="Save")
    assert no_postcondition.changed is None

    verified = operations.press(app="Demo", text="Save", postcondition=gone("Save", role="button"))
    assert verified.outcome is Outcome.DONE
    assert verified.changed is True

    host.gone_error = MacOSError("still present", code=ErrorCode.TIMEOUT)
    failed_verify = _failed(
        lambda: operations.press(app="Demo", text="Save", postcondition=gone("Save", role="button"))
    )
    assert failed_verify.receipt.changed is None


def test_press_equals_polls_the_attribute_until_it_reads_the_expected_value() -> None:
    sleeps: list[float] = []
    host, operations = _ops(sleep=sleeps.append)
    host.get_results.extend([[], ["Inbox"], ["Inbox", "Sent"]])

    receipt = operations.press(
        app="Demo",
        text="Save",
        postcondition=equals(
            "Mailboxes",
            search_key="AXTableSearchKey",
            value=["Inbox", "Sent"],
            attribute="AXSelectedRows",
            interval=0.02,
        ),
    )

    assert receipt.outcome is Outcome.DONE
    assert receipt.verified is True
    assert receipt.changed is True
    assert sleeps == [0.02, 0.02]
    assert [call["text"] for call in host.wait_calls] == ["Mailboxes"] * 3
    assert host.wait_calls[-1]["app"] == "Demo"
    assert host.wait_calls[-1]["search_key"] == "AXTableSearchKey"
    assert receipt.request["postcondition"]["attribute"] == "AXSelectedRows"
    assert receipt.observed["attribute"] == "AXSelectedRows"
    assert receipt.observed["value"] == _value_summary(["Inbox", "Sent"])


def test_press_equals_fails_at_the_deadline_with_summaries_and_never_the_value() -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    host.get_results.extend(["hunter2"] * 4)
    host.value = "hello"

    error = _failed(
        lambda: operations.press(
            app="Demo",
            text="Save",
            postcondition=equals(
                "Name", role="textfield", value="hello", timeout=0.3, interval=0.125
            ),
        )
    )

    assert error.receipt.acted is Acted.YES
    assert error.receipt.verified is False
    assert error.receipt.changed is None
    assert error.receipt.error["code"] == ErrorCode.TIMEOUT.value
    assert error.receipt.error["details"]["attribute"] == "AXValue"
    assert error.receipt.error["details"]["expected"] == _value_summary("hello")
    assert error.receipt.error["details"]["observed"] == _value_summary("hunter2")
    assert error.receipt.duration_s == pytest.approx(0.3)
    assert max(clock.sleeps) <= 0.125
    assert [call["text"] for call in host.wait_calls] == ["Name"] * 4
    assert "hunter2" not in json.dumps(error.receipt.to_json())


def test_once_token_distinguishes_equals_postconditions_by_expected_value() -> None:
    host, operations = _ops()
    host.value = "a"
    operations.key(
        "return", app="Demo", once="same", postcondition=equals("Name", role="textfield", value="a")
    )

    with pytest.raises(MacOSError) as caught:
        operations.key(
            "return", app="Demo", once="same", postcondition=equals("Name", role="textfield", value="b")
        )

    assert caught.value.code == ErrorCode.BAD_REQUEST
    assert len(host.key_calls) == 1


def test_press_changed_is_none_for_ambiguous_or_focus_changed_dispatch_failures() -> None:
    host, operations = _ops()
    host.press_results.append(FocusChangedError("focus moved"))
    focus_failure = _failed(lambda: operations.press(app="Demo", text="Save"))
    assert focus_failure.receipt.changed is None

    host2, operations2 = _ops()
    host2.press_results.append(MacOSError("press failed", code=ErrorCode.AX_ERROR))
    ambiguous_failure = _failed(lambda: operations2.press(app="Demo", text="Save"))
    assert ambiguous_failure.receipt.changed is None


# --- press(): atomic dispatch through MacOS.ax_press, single explicit app -


@pytest.mark.parametrize("backend", ["python", "native", "auto"])
def test_press_targeted_app_dispatches_through_ax_press_only(backend: str) -> None:
    host, operations = _ops()
    host._backend = backend

    receipt = operations.press(app="Demo", text="Save")

    assert receipt.outcome is Outcome.DONE
    assert len(host.press_calls) == 1
    assert host.wait_calls == []
    assert host.action_calls == 0
    assert host.guard_focus_calls == 0


def test_press_non_targeted_scopes_still_resolve_then_dispatch() -> None:
    host, operations = _ops()

    all_apps_receipt = operations.press(all_apps=True, text="Save")
    apps_receipt = operations.press(apps=["Demo"], text="Save")
    dry_run_receipt = operations.press(app="Demo", text="Save", dry_run=True)

    assert all_apps_receipt.outcome is Outcome.DONE
    assert apps_receipt.outcome is Outcome.DONE
    assert dry_run_receipt.outcome is Outcome.PLANNED
    assert host.press_calls == []
    assert len(host.wait_calls) == 3
    assert host.action_calls == 2


def test_press_atomic_reserves_once_token_before_dispatching() -> None:
    host, operations = _ops()
    seen: list[str] = []

    def observe() -> None:
        status, op, _receipt = operations._ledger.peek("order")
        seen.append(status)
        assert op == "press"

    host.press_hook = observe

    operations.press(app="Demo", text="Save", once="order")

    assert seen == ["in_flight"]


def test_press_element_presses_the_held_match_and_refuses_another_apps() -> None:
    host, operations = _ops()
    own = {**host.match, "pid": 41}

    foreign = _failed(lambda: operations.press(app="Demo", element={**own, "pid": 99}))
    unowned = _failed(lambda: operations.press(app="Demo", element=dict(host.match)))
    receipt = operations.press(app="Demo", element=own)

    assert foreign.receipt.acted is Acted.NO
    assert unowned.receipt.acted is Acted.NO
    assert receipt.outcome is Outcome.DONE
    assert receipt.acted is Acted.YES
    assert host.action_calls == 1
    assert host.press_calls == []
    assert host.wait_calls == []


@pytest.mark.parametrize("op", ["set", "toggle"])
def test_set_and_toggle_element_act_on_the_held_match_and_refuse_another_apps(op: str) -> None:
    """Only press took element=, so a route holding the one control it
    meant had to search again for set and toggle."""
    host, operations = _ops()
    host.toggle_on_press = True
    own = {"element_index": 7, "role": "AXCheckBox", "title": "Wi-Fi", "pid": 41}

    def act(element: dict[str, object]) -> Receipt:
        return operations.set(True, app="Demo", element=element) if op == "set" else operations.toggle(
            True, app="Demo", element=element
        )

    foreign = _failed(lambda: act({**own, "pid": 99}))
    receipt = act(own)

    assert (foreign.receipt.acted, foreign.receipt.changed) == (Acted.NO, False)
    assert (receipt.outcome, receipt.acted, host.value) == (Outcome.DONE, Acted.YES, True)
    assert receipt.request["element"]["title"] == "Wi-Fi"
    assert host.wait_calls == []


def test_fill_element_fills_the_held_field_without_searching() -> None:
    host, operations = _form_ops()

    receipt = operations.fill("example.org", app="Demo", element={"element_index": 7, "pid": 41})

    assert (receipt.outcome, host.model, host.wait_calls) == (Outcome.DONE, "example.org", [])


@pytest.mark.parametrize(
    "call",
    [
        lambda do: do.press(app="Demo", element={"element_index": 7, "pid": 41}, window_id=5),
        lambda do: do.set(True, app="Demo", element={"element_index": 7, "pid": 41}, title="Wi-Fi"),
        lambda do: do.toggle(True, element={"element_index": 7, "pid": 41}),
        lambda do: do.fill("x", app="Demo", element={"element_index": 7, "pid": 41}, role="text field"),
    ],
    ids=["press+window", "set+title", "toggle-no-app", "fill+role"],
)
def test_a_held_element_beside_a_search_is_refused_before_anything_resolves(call) -> None:
    host, operations = _ops()

    with pytest.raises(MacOSError) as refused:
        call(operations)

    assert (refused.value.code, refused.value.details["parameter"]) == (ErrorCode.BAD_REQUEST.value, "element")
    assert (host.wait_calls, host.press_calls, host.action_calls) == ([], [], 0)


@pytest.mark.parametrize(
    ("call", "searched", "reads"),
    [
        (lambda do: do.press("Save", app="Demo", window_id=5), "press_calls", "text"),
        (lambda do: do.press("Save", app="Demo", window_id=5, dry_run=True), "wait_calls", "text"),
        (lambda do: do.set(True, app="Demo", text="Wi-Fi", window_id=5), "wait_calls", False),
        (lambda do: do.toggle(True, app="Demo", text="Wi-Fi", window_id=5), "wait_calls", False),
        (lambda do: do.fill("x", app="Demo", window_id=5), "wait_calls", "text"),
    ],
    ids=["press", "press-dry-run", "set", "toggle", "fill"],
)
def test_do_verbs_search_only_the_window_they_name(call, searched: str, reads: object) -> None:
    host, operations = _form_ops()
    host.toggle_on_press = True
    host.value = reads

    receipt = call(operations)

    assert [found["window_id"] for found in getattr(host, searched)] == [5]
    assert receipt.request["window_id"] == 5


_SHEET = {"element_index": 9, "pid": 41, "role": "AXSheet"}


@pytest.mark.parametrize(
    ("call", "searched", "reads"),
    [
        (lambda do: do.press("Save", app="Demo", within=_SHEET), "press_calls", "text"),
        (lambda do: do.set(True, app="Demo", text="Wi-Fi", within=_SHEET), "wait_calls", False),
        (lambda do: do.toggle(True, app="Demo", text="Wi-Fi", within=_SHEET), "wait_calls", False),
        (lambda do: do.fill("x", app="Demo", within=_SHEET), "wait_calls", "text"),
    ],
    ids=["press", "set", "toggle", "fill"],
)
def test_do_verbs_search_only_under_the_element_they_name(call, searched: str, reads: object) -> None:
    host, operations = _form_ops()
    host.toggle_on_press = True
    host.value = reads

    receipt = call(operations)

    assert [found["within"] for found in getattr(host, searched)] == [_SHEET]
    assert receipt.request["within"]["role"] == "AXSheet"


def test_toggle_refuses_a_control_that_reads_text_without_pressing_it() -> None:
    """On a pop up button reading "Large" it pressed, and opened the menu."""
    host, operations = _ops()
    host.value = "Large"
    error = _failed(lambda: operations.toggle(False, app="Demo", text="Size"))
    assert (error.code, error.receipt.acted, host.action_calls) == (ErrorCode.UNSUPPORTED_OP, Acted.NO, 0)


def test_press_atomic_focus_changed_is_acted_yes() -> None:
    host, operations = _ops()
    host.press_results.append(FocusChangedError("focus moved"))

    error = _failed(lambda: operations.press(app="Demo", text="Save"))

    assert error.code == ErrorCode.FOCUS_CHANGED
    assert error.receipt.acted is Acted.YES
    assert error.receipt.outcome is Outcome.FAILED
    assert len(host.press_calls) == 1


@pytest.mark.parametrize(
    "code", [ErrorCode.ELEMENT_UNKNOWN, ErrorCode.BAD_REQUEST, ErrorCode.UNSUPPORTED_OP]
)
def test_press_atomic_classifies_pre_dispatch_codes_as_acted_no(code: ErrorCode) -> None:
    host, operations = _ops()
    host.press_results.append(MacOSError("no match", code=code))

    error = _failed(lambda: operations.press(app="Demo", text="Save"))

    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    assert error.receipt.error["code"] == code.value


def test_known_predispatch_press_timeout_keeps_the_once_token_available() -> None:
    host, operations = _ops()
    host.press_results.append(MacOSError(
        "deadline exhausted before dispatch", code=ErrorCode.TIMEOUT,
        details={"reason": "deadline_exhausted_before_dispatch"},
    ))

    error = _failed(lambda: operations.press(app="Demo", title="Save", once="late"))

    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False

    receipt = operations.press(app="Demo", title="Save", once="late")
    assert receipt.outcome is Outcome.DONE
    assert receipt.replayed is False


@pytest.mark.parametrize(
    "press",
    [
        lambda do, match: do.press(app="Demo", title="Save", once="save"),
        lambda do, match: do.press(app="Demo", element={**match, "pid": 41}, once="save"),
        lambda do, match: do.press(apps=["Demo"], title="Save", once="save"),
        lambda do, match: do.toggle(True, app="Demo", text="Enabled"),
    ],
    ids=["found-and-pressed", "held-match", "across-apps", "toggle"],
)
def test_a_press_the_person_at_the_mac_kept_back_sent_nothing(
    press: Callable[[Operations, dict[str, object]], Receipt],
) -> None:
    host, operations = _ops()
    host.toggle_on_press = True
    refusal = MacOSError(
        "Someone is using this Mac's keyboard or mouse",
        code=ErrorCode.TIMEOUT,
        details={"reason": "person_active"},
    )
    host.press_results.append(refusal)
    host.action_error = refusal

    error = _failed(lambda: press(operations, host.match))
    host.press_results.clear()
    host.action_error = None
    retry = press(operations, host.match)

    assert (error.receipt.acted, error.receipt.changed) == (Acted.NO, False)
    assert (retry.outcome, retry.replayed) == (Outcome.DONE, False)


@pytest.mark.parametrize("code", [ErrorCode.AX_ERROR, ErrorCode.TIMEOUT])
def test_press_atomic_classifies_other_codes_as_acted_unknown(code: ErrorCode) -> None:
    host, operations = _ops()
    host.press_results.append(MacOSError("ambiguous outcome", code=code))

    error = _failed(lambda: operations.press(app="Demo", text="Save", once="uncertain"))

    assert error.receipt.acted is Acted.UNKNOWN
    assert error.receipt.changed is None
    replay = _failed(lambda: operations.press(app="Demo", text="Save", once="uncertain"))
    assert replay.receipt.replayed is True
    assert replay.receipt.acted is Acted.UNKNOWN
    assert len(host.press_calls) == 1


def test_set_is_convergent_and_reads_back_changed_value() -> None:
    host, operations = _ops()
    host.value = "old"

    changed = operations.set("new", app="Demo", text="Field")
    already = operations.set("new", app="Demo", text="Field")

    assert changed.outcome is Outcome.DONE
    assert changed.acted is Acted.YES
    assert changed.observed == _value_summary("new")
    assert changed.changed is True
    assert changed.verified is False
    assert already.outcome is Outcome.ALREADY
    assert already.acted is Acted.NO
    assert already.changed is False
    assert already.verified is False
    assert host.set_calls == 1


@pytest.mark.parametrize(("held", "value", "sent"), [
    pytest.param("1", 16, "16", id="a whole number into a text field"),
    pytest.param("1", 1248.6, "1248.6", id="a decimal into a text field"),
    pytest.param("1", 22.0, "22", id="a whole decimal into a text field"),
    pytest.param(0.5, 0.75, 0.75, id="a number into a slider"),
])
def test_set_gives_an_attribute_a_value_of_the_kind_it_holds(held, value, sent) -> None:
    """A number set on a text field as a number failed with -25201."""
    host, operations = _ops()
    host.value = held

    receipt = operations.set(value, app="Demo", text="Field")

    assert (receipt.outcome, host.value) == (Outcome.DONE, sent)


def test_set_post_dispatch_read_failure_returns_failed_receipt() -> None:
    host, operations = _ops()
    host.get_results.extend(("old", MacOSError("readback failed", code=ErrorCode.AX_ERROR)))

    error = _failed(lambda: operations.set("new", app="Demo", text="Field"))

    assert error.receipt.acted is Acted.YES
    assert error.receipt.observed == _value_summary("old")
    assert error.receipt.changed is None
    assert host.set_calls == 1


def test_set_waits_for_a_lagging_readback_without_setting_twice() -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    host.get_results.extend(("old", "old", "old", "new"))

    receipt = operations.set("new", app="Demo", text="Field", interval=0.05)

    assert receipt.outcome is Outcome.DONE
    assert receipt.acted is Acted.YES
    assert receipt.changed is True
    assert receipt.observed == _value_summary("new")
    assert host.set_calls == 1
    assert clock.sleeps == [0.05, 0.05]


def test_set_reports_failed_convergence_at_the_deadline() -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    host.get_results.extend(["old"] + ["other"] * 4)

    error = _failed(
        lambda: operations.set("new", app="Demo", text="Field", timeout=0.3, interval=0.125)
    )

    assert error.receipt.acted is Acted.YES
    assert error.receipt.error["code"] == ErrorCode.AX_ERROR.value
    assert error.receipt.observed == _value_summary("other")
    assert error.receipt.changed is True
    assert error.receipt.duration_s == pytest.approx(0.3)
    assert host.set_calls == 1
    assert not host.get_results


def test_toggle_is_convergent_and_presses_only_when_needed() -> None:
    host, operations = _ops()
    host.toggle_on_press = True

    changed = operations.toggle(True, app="Demo", text="Enabled")
    already = operations.toggle(True, app="Demo", text="Enabled")

    assert changed.outcome is Outcome.DONE
    assert changed.observed == _value_summary(True)
    assert changed.changed is True
    assert already.outcome is Outcome.ALREADY
    assert already.changed is False
    assert host.action_calls == 1


def test_toggle_post_dispatch_read_failure_returns_failed_receipt() -> None:
    host, operations = _ops()
    host.get_results.extend((False, MacOSError("readback failed", code=ErrorCode.AX_ERROR)))

    error = _failed(lambda: operations.toggle(True, app="Demo", text="Enabled"))

    assert error.receipt.acted is Acted.YES
    assert error.receipt.observed == _value_summary(False)
    assert error.receipt.changed is None
    assert host.action_calls == 1


@pytest.mark.parametrize(
    ("act", "start"),
    [
        pytest.param(lambda operations: operations.press(app="Demo", text="Save"), None, id="press"),
        pytest.param(lambda operations: operations.set("new", app="Demo", text="Field"), "old", id="set"),
        pytest.param(lambda operations: operations.toggle(True, app="Demo", text="Enabled"), False, id="toggle"),
    ],
)
def test_input_verbs_find_a_control_past_5000_nodes_by_default(act, start) -> None:
    """press, set and toggle searched 5,000 nodes for their control, so
    one further down an app's tree was never found."""
    host, operations = _ops()
    host.value = start
    host.toggle_on_press = True
    finds, presses = host.ax_wait, host.ax_press

    def past_node_5000(search):
        def bounded(**kwargs):
            if kwargs.get("max_nodes") is not None and kwargs["max_nodes"] < 5_100:
                raise MacOSError("not found in the nodes searched", code=ErrorCode.TIMEOUT)
            return search(**kwargs)

        return bounded

    host.ax_wait, host.ax_press = past_node_5000(finds), past_node_5000(presses)

    receipt = act(operations)

    assert receipt.outcome is Outcome.DONE


def test_toggle_malformed_owner_pid_returns_failed_receipt_without_raising_valueerror() -> None:
    host, operations = _ops()
    host.match["app"] = {**host.app_info, "pid": "not-a-pid"}

    error = _failed(lambda: operations.toggle(True, app="Demo", text="Enabled"))

    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    assert host.action_calls == 0


def test_set_deadline_exhausted_before_dispatch_fails_without_acting() -> None:
    host, operations = _ops(monotonic=_delayed_clock(2))
    host.value = "old"

    error = _failed(lambda: operations.set("new", app="Demo", text="Field", timeout=5.0))

    assert error.receipt.outcome is Outcome.FAILED
    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    assert error.receipt.error["code"] == ErrorCode.TIMEOUT.value
    assert error.receipt.error["details"]["reason"] == "deadline_exhausted_before_dispatch"
    assert host.set_calls == 0


def test_toggle_deadline_exhausted_before_dispatch_fails_without_acting() -> None:
    host, operations = _ops(monotonic=_delayed_clock(2))
    host.value = False

    error = _failed(lambda: operations.toggle(True, app="Demo", text="Enabled", timeout=5.0))

    assert error.receipt.outcome is Outcome.FAILED
    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    assert error.receipt.error["code"] == ErrorCode.TIMEOUT.value
    assert error.receipt.error["details"]["reason"] == "deadline_exhausted_before_dispatch"
    assert host.action_calls == 0

@pytest.mark.parametrize(
    "invoke",
    [
        lambda operations: operations.press(
            all_apps=True, identifier="save", once="late-focus", timeout=0.05
        ),
        lambda operations: operations.toggle(
            True, app="Demo", identifier="save", timeout=0.05
        ),
    ],
    ids=["press", "toggle"],
)
def test_slow_frontmost_read_cannot_authorize_a_late_action(
    invoke: Callable[[Operations], Receipt],
) -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    host.frontmost_hook = lambda: clock.sleep(0.06)
    host.toggle_on_press = True

    error = _failed(lambda: invoke(operations))

    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    assert error.code == ErrorCode.TIMEOUT
    assert error.receipt.error["details"]["reason"] == "deadline_exhausted_before_dispatch"
    assert host.value is False
    assert host.action_calls == 0

    host.frontmost_hook = None
    completed = invoke(operations)
    assert completed.outcome is Outcome.DONE
    assert completed.replayed is False
    assert host.value is True
    assert host.action_calls == 1


def test_set_receipt_never_contains_the_raw_secret_value() -> None:
    host, operations = _ops()
    host.value = "old-value"
    secret = "correct horse battery staple"

    receipt = operations.set(secret, app="Demo", text="Password")

    blob = repr(receipt.to_json())
    assert secret not in blob
    assert receipt.request["value"] == _value_summary(secret)
    assert receipt.observed == _value_summary(secret)
    assert host.value == secret  # the real value still reached the host


def test_set_convergence_failure_error_never_contains_the_raw_secret_value() -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    host.get_results.extend(["old"] + ["still-old"] * 4)
    secret = "super-secret-password"

    error = _failed(
        lambda: operations.set(
            secret, app="Demo", text="Password", timeout=0.3, interval=0.125
        )
    )

    blob = repr(error.receipt.to_json()) + repr(error.to_json())
    assert secret not in blob
    assert "still-old" not in blob
    assert error.receipt.error["details"]["requested"] == _value_summary(secret)
    assert error.receipt.error["details"]["observed"] == _value_summary("still-old")


def test_toggle_waits_for_a_lagging_readback_without_pressing_twice() -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    host.get_results.extend((False, False, True))

    receipt = operations.toggle(True, app="Demo", text="Enabled", interval=0.05)

    assert receipt.outcome is Outcome.DONE
    assert receipt.changed is True
    assert receipt.observed == _value_summary(True)
    assert host.action_calls == 1
    assert clock.sleeps == [0.05]


def test_toggle_receipt_uses_value_summaries_not_raw_booleans() -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    host.get_results.extend([False] * 5)

    error = _failed(
        lambda: operations.toggle(
            True, app="Demo", text="Enabled", timeout=0.3, interval=0.125
        )
    )

    assert error.receipt.request["desired"] == _value_summary(True)
    assert error.receipt.error["code"] == ErrorCode.AX_ERROR.value
    assert error.receipt.error["details"]["requested"] == _value_summary(True)
    assert error.receipt.error["details"]["observed"] == _value_summary(False)
    assert error.receipt.changed is False
    assert error.receipt.duration_s == pytest.approx(0.3)
    assert host.action_calls == 1


def test_run_dry_run_compiles_only_and_does_not_reserve() -> None:
    factory = PopenFactory([_exit_script(0), _exit_script(0)])
    _host, operations = _ops(spawn=factory)

    planned = operations.run("return 1", once="script", dry_run=True)
    done = operations.run("return 1", once="script")

    compile_command, compile_kwargs = factory.calls[0]
    run_command, run_kwargs = factory.calls[1]
    assert compile_command[0] == "/usr/bin/osacompile"
    assert run_command == ["/usr/bin/osascript", "-l", "AppleScript", "-"]
    assert compile_kwargs["shell"] is False
    assert compile_kwargs["start_new_session"] is True
    assert run_kwargs["shell"] is False
    assert planned.outcome is Outcome.PLANNED
    assert planned.acted is Acted.NO
    assert planned.verified is False
    assert planned.changed is False
    assert done.outcome is Outcome.DONE
    assert done.executor is Executor.SCRIPT


def test_run_dry_run_failure_never_reserves_or_dispatches() -> None:
    factory = PopenFactory([_exit_script(1, stderr=b"syntax error")])
    _host, operations = _ops(spawn=factory)

    error = _failed(lambda: operations.run("bad syntax", once="compile-fail", dry_run=True))

    assert error.receipt.outcome is Outcome.FAILED
    assert error.receipt.acted is Acted.NO
    assert len(factory.calls) == 1

    # dry_run never touches the once ledger: a fresh, non-dry-run call
    # reusing the same token dispatches for real instead of replaying or
    # colliding with an unfinished reservation.
    receipt = operations.run("return 1", once="compile-fail")

    assert receipt.outcome is Outcome.DONE
    assert receipt.replayed is False


def test_run_passes_argv_without_shell_new_session_and_redacts_source_and_args() -> None:
    factory = PopenFactory([_exit_script(0, stdout=b"ok")])
    _host, operations = _ops(spawn=factory)
    source = "on run argv\n" + ('set secret to "x"\n' * 20) + "end run"
    argv = ["a; touch /tmp/no", "$(whoami)", "quoted value", "swordfish-secret"]

    receipt = operations.run(source, args=argv)

    command, kwargs = factory.calls[0]
    request = receipt.request
    source_summary = request["source"]
    args_summary = request["args"]
    assert command == ["/usr/bin/osascript", "-l", "AppleScript", "-", *argv]
    assert kwargs["shell"] is False
    assert kwargs["start_new_session"] is True
    assert kwargs["text"] is False
    assert source not in repr(request)
    assert "secret" not in repr(request)
    assert source_summary == {
        "sha256": hashlib.sha256(source.encode()).hexdigest(),
        "length": len(source),
    }
    assert "head" not in source_summary
    assert args_summary == tuple(
        {"sha256": hashlib.sha256(item.encode()).hexdigest(), "length": len(item)} for item in argv
    )
    for item in argv:
        assert item not in repr(request)
        assert item not in repr(receipt)
    assert "swordfish-secret" not in str(receipt.to_json())
    assert receipt.outcome is Outcome.DONE
    assert receipt.observed["stdout"] == {
        "bytes": 2,
        "sha256": hashlib.sha256(b"ok").hexdigest(),
    }


def test_run_output_flood_is_hashed_without_text_by_default() -> None:
    total = 3_000_000
    factory = PopenFactory([_flood_script(total)])
    _host, operations = _ops(spawn=factory)

    receipt = operations.run("return 1", timeout=15.0)

    stdout = receipt.observed["stdout"]
    assert stdout["bytes"] == total
    assert stdout["sha256"] == hashlib.sha256(b"x" * total).hexdigest()
    assert "text" not in stdout


def test_run_capture_output_keeps_all_the_text() -> None:
    """Captured output was cut to 8,000 characters."""
    factory = PopenFactory([_flood_script(40_000)])
    _host, operations = _ops(spawn=factory)

    receipt = operations.run("return 1", capture_output=True)

    stdout = receipt.observed["stdout"]
    assert stdout["bytes"] == 40_000
    assert stdout["text"] == "x" * 40_000


def test_run_without_a_timeout_lets_the_script_run_to_its_end() -> None:
    """`run` stopped every script at 5 s unless the caller passed a longer
    timeout; one now runs until it ends. Each clock reading here is 10 s
    after the last, so any default deadline has passed by dispatch."""
    readings = iter(range(0, 10**9, 10))
    slow = "import sys, time\nsys.stdin.buffer.read()\ntime.sleep(0.3)\nsys.exit(0)\n"
    factory = PopenFactory([slow])
    _host, operations = _ops(spawn=factory, monotonic=lambda: float(next(readings)))

    receipt = operations.run("return 1")

    assert receipt.outcome is Outcome.DONE
    assert receipt.observed["returncode"] == 0


def test_run_secrets_stay_out_of_receipt_by_default() -> None:
    factory = PopenFactory([_exit_script(0, stdout=b"password123", stderr=b"leaked-secret")])
    _host, operations = _ops(spawn=factory)

    receipt = operations.run("return 1")

    observed = receipt.observed
    assert "text" not in observed["stdout"]
    assert "text" not in observed["stderr"]
    assert observed["stdout"]["bytes"] == len(b"password123")
    assert observed["stderr"]["bytes"] == len(b"leaked-secret")
    assert "password123" not in repr(receipt)
    assert "leaked-secret" not in repr(receipt)


def test_run_nonzero_exit_is_acted_yes_failed_and_replays() -> None:
    factory = PopenFactory([_exit_script(1, stderr=b"boom")])
    _host, operations = _ops(spawn=factory)

    first = _failed(lambda: operations.run("return 1", once="nonzero"))

    assert first.receipt.outcome is Outcome.FAILED
    assert first.receipt.acted is Acted.YES
    assert first.receipt.changed is None
    assert first.code == ErrorCode.AX_ERROR
    assert "boom" not in str(first)
    assert first.receipt.observed["returncode"] == 1
    assert "text" not in first.receipt.observed["stderr"]

    second = _failed(lambda: operations.run("return 1", once="nonzero"))

    assert second.receipt.replayed is True
    assert len(factory.calls) == 1


def test_run_capture_output_includes_failure_text_when_opted_in() -> None:
    factory = PopenFactory([_exit_script(1, stderr=b"boom")])
    _host, operations = _ops(spawn=factory)

    error = _failed(lambda: operations.run("return 1", capture_output=True))

    assert "boom" in str(error)
    assert error.receipt.observed["stderr"]["text"] == "boom"


def test_run_timeout_kills_entire_process_group_including_descendant(tmp_path: Path) -> None:
    marker_path = tmp_path / "grandchild.pid"
    factory = PopenFactory([_hang_with_descendant_script(marker_path)])
    _host, operations = _ops(spawn=factory)

    error = _failed(lambda: operations.run("repeat", once="timeout-group", timeout=1.0))

    assert error.code == ErrorCode.TIMEOUT
    assert error.receipt.acted is Acted.UNKNOWN
    assert error.receipt.changed is None
    assert len(factory.calls) == 1

    poll_deadline = time.monotonic() + 5.0
    grandchild_pid: int | None = None
    while time.monotonic() < poll_deadline:
        if marker_path.exists():
            content = marker_path.read_text().strip()
            if content:
                grandchild_pid = int(content)
                break
        time.sleep(0.05)
    assert grandchild_pid is not None, "grandchild never started"

    poll_deadline = time.monotonic() + 5.0
    dead = False
    while time.monotonic() < poll_deadline:
        try:
            os.kill(grandchild_pid, 0)
        except ProcessLookupError:
            dead = True
            break
        time.sleep(0.05)
    assert dead, "grandchild survived the process-group kill"

    replay = _failed(lambda: operations.run("repeat", once="timeout-group", timeout=1.0))

    assert replay.receipt.replayed is True
    assert len(factory.calls) == 1


def test_run_spawn_failure_is_finalized_without_retry() -> None:
    factory = PopenFactory(error=OSError("missing osascript"))
    _host, operations = _ops(spawn=factory)

    first = _failed(lambda: operations.run("return 1", once="spawn"))
    second = _failed(lambda: operations.run("return 1", once="spawn"))

    assert first.receipt.acted is Acted.NO
    assert first.receipt.changed is False
    assert first.code == ErrorCode.AX_ERROR
    assert second.receipt.replayed is True
    assert len(factory.calls) == 1


def test_run_unexpected_exception_during_dispatch_is_cleaned_up_and_replayable() -> None:
    spawner = RaisingWaitSpawner()
    _host, operations = _ops(spawn=spawner)

    first = _failed(lambda: operations.run("return 1", once="base-exc"))

    assert first.receipt.outcome is Outcome.FAILED
    assert first.receipt.acted is Acted.UNKNOWN
    assert first.receipt.changed is None
    assert first.code == ErrorCode.AX_ERROR
    assert spawner.process.wait_calls == 2

    second = _failed(lambda: operations.run("return 1", once="base-exc"))

    assert second.receipt.replayed is True
    assert len(spawner.calls) == 1


def test_run_thread_start_failure_closes_pipes_and_keeps_a_terminal_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processes: list[subprocess.Popen[bytes]] = []

    class RecordingFactory(PopenFactory):
        def __call__(self, command: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
            process = super().__call__(command, **kwargs)
            processes.append(process)
            return process

    factory = RecordingFactory()
    _host, operations = _ops(spawn=factory)
    start = threading.Thread.start
    attempts = 0

    def fail_second(thread: threading.Thread) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise RuntimeError("dummy thread allocation failure")
        start(thread)

    try:
        with monkeypatch.context() as fault:
            fault.setattr(threading.Thread, "start", fail_second)
            first = _failed(lambda: operations.run("return 1", once="partial-workers"))

        assert first.receipt.outcome is Outcome.FAILED
        assert first.receipt.acted is Acted.UNKNOWN
        assert first.code == ErrorCode.AX_ERROR
        assert operations.history() == (first.receipt,)
        process = processes[0]
        assert process.poll() is not None
        assert all(pipe is not None and pipe.closed for pipe in (process.stdin, process.stdout, process.stderr))

        recalled = _failed(lambda: operations.recall("partial-workers"))
        replayed = _failed(lambda: operations.run("return 1", once="partial-workers"))
        assert recalled.receipt == first.receipt.replayed_as()
        assert replayed.receipt == first.receipt.replayed_as()
        assert len(factory.calls) == 1
    finally:
        for process in processes:
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()


@pytest.mark.parametrize(
    "source,args,detail",
    [
        ("ok\x00bad", (), "source"),
        ("ok\udcffbad", (), "source"),
        ("return 1", ("bad\x00arg",), "args"),
        ("return 1", ("bad\udcffarg",), "args"),
    ],
)
def test_run_rejects_malformed_input_before_spawn_or_reservation(
    source: str, args: tuple[str, ...], detail: str
) -> None:
    factory = PopenFactory()
    _host, operations = _ops(spawn=factory)

    with pytest.raises(MacOSError) as caught:
        operations.run(source, args=args, once="bad-input")

    assert caught.value.code == ErrorCode.BAD_REQUEST
    assert caught.value.details["parameter"] == detail
    assert factory.calls == []

    # The once token was never reserved by the rejected call: a fresh,
    # valid call reusing the same token dispatches normally instead of
    # being treated as a collision or an unfinished reservation.
    receipt = operations.run("return 1", once="bad-input")

    assert receipt.outcome is Outcome.DONE
    assert receipt.replayed is False


def test_run_sends_source_and_args_of_any_size() -> None:
    """`run` refused a source over 262,144 characters, more than 256 args,
    and an arg over 65,536 characters; only the OS bounds them now."""
    factory = PopenFactory()
    _host, operations = _ops(spawn=factory)
    args = (*(f"a{i}" for i in range(256)), "y" * 65_537)

    receipt = operations.run("x" * 262_145, args=args)

    assert receipt.outcome is Outcome.DONE
    assert factory.calls[0][0][-len(args):] == list(args)


def test_run_rejects_invalid_language_before_spawn_or_reservation() -> None:
    factory = PopenFactory()
    _host, operations = _ops(spawn=factory)

    with pytest.raises(MacOSError) as caught:
        operations.run("return 1", language="bash", once="bad-language")

    assert caught.value.code == ErrorCode.BAD_REQUEST
    assert caught.value.details["parameter"] == "language"
    assert factory.calls == []

    with pytest.raises(MacOSError) as nul_caught:
        operations.run("return 1", language="AppleScript\x00", once="bad-language")

    assert nul_caught.value.code == ErrorCode.BAD_REQUEST
    assert nul_caught.value.details["parameter"] == "language"
    assert factory.calls == []

    # Neither rejected call ever reserved the once token: a fresh, valid
    # call reusing the same token dispatches normally instead of being
    # treated as a collision or an unfinished reservation.
    receipt = operations.run("return 1", once="bad-language")

    assert receipt.outcome is Outcome.DONE
    assert receipt.replayed is False


def test_run_changed_is_true_only_when_postcondition_verified() -> None:
    host, operations = _ops(spawn=PopenFactory([_exit_script(0), _exit_script(0), _exit_script(0)]))

    no_postcondition = operations.run("return 1")

    assert no_postcondition.outcome is Outcome.DONE
    assert no_postcondition.changed is None
    assert no_postcondition.verified is False

    verified = operations.run("return 1", postcondition=gone("Saved", app="Demo"))

    assert verified.outcome is Outcome.DONE
    assert verified.changed is True
    assert verified.verified is True

    host.gone_error = MacOSError("still there", code=ErrorCode.AX_ERROR)
    failed_to_verify = _failed(lambda: operations.run("return 1", postcondition=gone("Saved", app="Demo")))

    assert failed_to_verify.receipt.outcome is Outcome.FAILED
    assert failed_to_verify.receipt.changed is None
    assert failed_to_verify.receipt.verified is False


def test_run_requires_explicit_postcondition_scope_before_dispatch() -> None:
    factory = PopenFactory()
    _host, operations = _ops(spawn=factory)

    with pytest.raises(MacOSError, match="no scope"):
        operations.run("return 1", postcondition=present("Saved"))

    assert factory.calls == []


def test_key_dry_run_validates_resolves_and_does_not_reserve() -> None:
    host, operations = _ops()

    planned = operations.key("cmd+s", app="Demo", once="key", dry_run=True)
    done = operations.key("cmd+s", app="Demo", once="key")

    assert planned.outcome is Outcome.PLANNED
    assert planned.verified is False
    assert host.validated_keys == ["cmd+s", "cmd+s"]
    assert host.key_calls == [("cmd+s", 41)]
    assert done.outcome is Outcome.DONE
    assert done.changed is None


def test_key_repeat_presses_the_key_that_many_times_in_one_call() -> None:
    host, operations = _ops()

    receipt = operations.key("down", app="Demo", repeat=4)

    assert (receipt.outcome, host.key_calls, host.key_repeats) == (Outcome.DONE, [("down", 41)], [4])
    assert receipt.request["repeat"] == 4


def test_key_refuses_a_repeat_that_is_no_count_before_anything_resolves() -> None:
    host, operations = _ops()

    with pytest.raises(MacOSError) as refused:
        operations.key("down", app="Demo", repeat=0)

    assert (refused.value.code, host.key_calls, host.ensure_accessibility_calls) == (
        ErrorCode.BAD_REQUEST.value, [], 0
    )


def test_key_replay_skips_validation_and_resolution() -> None:
    host, operations = _ops()
    original = operations.key("return", app="Demo", once="key-replay")
    host.validation_error = MacOSError("must not validate", code=ErrorCode.BAD_REQUEST)

    replay = operations.key("return", app="Demo", once="key-replay")

    assert original.replayed is False
    assert original.changed is None
    assert replay.replayed is True
    assert host.validated_keys == ["return"]
    assert host.key_calls == [("return", 41)]


def test_key_focus_failure_is_finalized_and_replayed() -> None:
    host, operations = _ops()
    host.key_error = FocusChangedError("focus moved")

    first = _failed(lambda: operations.key("return", app="Demo", once="key-focus"))
    second = _failed(lambda: operations.key("return", app="Demo", once="key-focus"))

    assert first.code == ErrorCode.FOCUS_CHANGED
    assert first.receipt.acted is Acted.YES
    assert first.receipt.changed is None
    assert second.receipt.replayed is True
    assert len(host.key_calls) == 1


def test_key_malformed_owner_pid_fails_without_burning_once_token() -> None:
    host, operations = _ops()
    host.app_info["pid"] = "not-a-pid"

    error = _failed(lambda: operations.key("return", app="Demo", once="bad-pid-key"))
    host.app_info["pid"] = 41
    receipt = operations.key("return", app="Demo", once="bad-pid-key")

    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    assert receipt.outcome is Outcome.DONE
    assert receipt.replayed is False
    assert host.key_calls == [("return", 41)]


def test_key_deadline_exhausted_before_dispatch_fails_without_acting_or_burning_token() -> None:
    host, operations = _ops(monotonic=_delayed_clock(1))

    error = _failed(
        lambda: operations.key("return", app="Demo", once="deadline-key", timeout=5.0)
    )

    assert error.receipt.outcome is Outcome.FAILED
    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    assert error.receipt.error["code"] == ErrorCode.TIMEOUT.value
    assert error.receipt.error["details"]["reason"] == "deadline_exhausted_before_dispatch"
    assert host.key_calls == []
    # A spent budget never spends AX time on the app either.
    assert host.focus_sample_calls == 0

    receipt = operations.key("return", app="Demo", once="deadline-key")

    assert receipt.outcome is Outcome.DONE
    assert receipt.replayed is False
    assert host.key_calls == [("return", 41)]


def test_key_sends_nothing_while_another_run_sends_the_app_input(hold_app_input) -> None:
    host, operations = _ops()
    holder = hold_app_input(41)

    error = _failed(lambda: operations.key("return", app="Demo", once="busy", timeout=0.2))
    assert holder.stdin is not None
    holder.stdin.close()
    holder.wait(timeout=5)
    retry = operations.key("return", app="Demo", once="busy")

    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    assert error.receipt.error["code"] == ErrorCode.TIMEOUT.value
    assert error.receipt.error["details"]["reason"] == "app_input_busy"
    assert retry.outcome is Outcome.DONE
    assert retry.replayed is False
    assert host.key_calls == [("return", 41)]


def test_key_sends_nothing_when_the_apps_input_lock_will_not_open(tmp_path) -> None:
    """A link where the lock file goes, which the lock never follows,
    leaves the app's input unguarded."""
    (tmp_path / "macos-harness-input-41.lock").symlink_to(tmp_path / "elsewhere")
    host, operations = _ops()

    error = _failed(lambda: operations.key("return", app="Demo", timeout=0.2))

    assert error.receipt.acted is Acted.NO
    assert error.receipt.error["code"] == ErrorCode.AX_ERROR.value
    assert error.receipt.error["details"]["reason"] == "app_input_lock_unavailable"
    assert host.key_calls == []


def test_other_runs_send_the_app_input_while_a_key_waits_on_its_postcondition(app_input_free) -> None:
    """A postcondition can wait out the whole deadline, and while it did,
    every other run's input to the app waited too."""
    host, operations = _ops()
    free: list[bool] = []
    host.wait_hook = lambda: free.append(app_input_free(41))

    receipt = operations.key("return", app="Demo", postcondition=present(identifier="save"))

    assert receipt.outcome is Outcome.DONE
    assert free == [True]


def test_key_and_type_go_to_the_window_they_name() -> None:
    """Keys go to whichever window the app has focused, and another run
    may have focused its own window since, so a run names the window it
    means; the raw verb makes it the focused one before sending."""
    host, operations = _ops()

    pressed = operations.key("return", app="Demo", window_id=9)
    typed = operations.type("hi", app="Demo", window_id=9)

    assert host.keyboard_targets == [(41, 9), (41, 9)]
    assert host.keyboard_windows == [9, 9]
    assert [receipt.target["window_id"] for receipt in (pressed, typed)] == [9, 9]
    assert [receipt.request["window_id"] for receipt in (pressed, typed)] == [9, 9]


def test_type_naming_a_window_the_app_cannot_type_in_sends_nothing() -> None:
    host, operations = _ops()
    host.keyboard_target_error = MacOSError(
        "Window 9 belongs to Other (pid 7), not pid 41", code=ErrorCode.BAD_REQUEST
    )

    error = _failed(lambda: operations.type("hi", app="Demo", window_id=9))

    assert error.code == ErrorCode.BAD_REQUEST
    assert error.receipt.acted is Acted.NO
    assert host.type_calls == []


def test_a_call_holding_an_apps_input_takes_it_again_to_send_more() -> None:
    """``mac.do`` holds the app's input while dispatch sends it through
    the raw verbs, which take that input themselves."""
    with app_input(41, 0.05), app_input(41, 0.05):
        pass


_INPUT_FORK_SCRIPT = r'''
import os
import sys
import threading

import macos_harness._input_lock as input_lock
from macos_harness.errors import MacOSError

input_lock.user_temp_dir = lambda: sys.argv[1]
taken, release = threading.Event(), threading.Event()


def hold():
    with input_lock.app_input(41, 1):
        taken.set()
        release.wait(5)


holder = threading.Thread(target=hold)
holder.start()
taken.wait(5)
go_read, go_write = os.pipe()
child = os.fork()
if child == 0:
    os.close(go_write)
    os.read(go_read, 1)
    try:
        with input_lock.app_input(41, 1):
            pass
    except MacOSError:
        os._exit(1)
    os._exit(0)
os.close(go_read)
release.set()
holder.join(5)
try:
    with input_lock.app_input(41, 0.2):
        print("parent took the input", flush=True)
except MacOSError as error:
    print("parent", error.details["reason"], flush=True)
os.write(go_write, b"g")
_, status = os.waitpid(child, 0)
print("child exit", os.waitstatus_to_exitcode(status), flush=True)
'''


def test_a_child_forked_while_a_thread_holds_an_apps_input_keeps_none_of_it(tmp_path) -> None:
    """The child's copy of the lock file kept the app's input locked after
    the parent let go, and its copy of the thread lock belonged to a
    thread it does not have. The fork runs in an interpreter of its own,
    whose only other thread is the holder, as the fork tests in
    test_macos.py do."""
    result = subprocess.run(
        [sys.executable, "-c", _INPUT_FORK_SCRIPT, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["parent took the input", "child exit 0"]


def test_key_changed_is_none_without_a_verified_postcondition_or_on_ambiguous_failure() -> None:
    host, operations = _ops()
    no_postcondition = operations.key("return", app="Demo")
    assert no_postcondition.changed is None

    host.key_error = FocusChangedError("focus moved")
    focus_failure = _failed(lambda: operations.key("return", app="Demo"))
    assert focus_failure.receipt.changed is None

    host2, operations2 = _ops()
    host2.key_error = MacOSError("key failed", code=ErrorCode.AX_ERROR)
    ambiguous_failure = _failed(lambda: operations2.key("return", app="Demo"))
    assert ambiguous_failure.receipt.changed is None


def test_key_changed_is_true_once_a_postcondition_verifies() -> None:
    _host, operations = _ops()

    receipt = operations.key("return", app="Demo", postcondition=gone("Save", role="button"))

    assert receipt.outcome is Outcome.DONE
    assert receipt.changed is True


def test_key_reports_changed_when_the_focus_sample_moves() -> None:
    host, operations = _ops()
    before = copy.deepcopy(host.focus_sample)
    after = copy.deepcopy(before)
    after["focused"]["value"] = "olx"
    after["focused"]["selected_range"] = {"location": 4, "length": 0}
    host.focus_samples.extend([before, after])

    receipt = operations.key("x", app="Demo")

    assert receipt.changed is True
    assert receipt.verified is False
    focus = receipt.observed["focus"]
    assert focus["changed"] == ("focused.selected_range", "focused.value")
    assert focus["before"]["focused"]["value"] == _value_summary("old")
    assert focus["after"]["focused"]["value"] == _value_summary("olx")
    assert receipt.observed["postcondition"] is None
    assert "olx" not in canonical_json(receipt.to_json())


def test_input_verb_polls_focus_until_the_effect_shows() -> None:
    slept: list[float] = []
    host, operations = _ops(sleep=slept.append)
    before = copy.deepcopy(host.focus_sample)
    landed = copy.deepcopy(before)
    landed["window"] = "Renamed"
    # Dispatch reading, then three unchanged readings before the effect.
    host.focus_samples.extend([before, *(copy.deepcopy(before) for _ in range(3)), landed])

    late = operations.key("return", app="Demo")

    assert slept == [0.01] * 3
    assert host.focus_sample_calls == 5
    assert late.changed is True
    assert late.observed["focus"]["changed"] == ("window",)


def test_input_verb_gives_up_on_focus_100ms_after_dispatch() -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    before = copy.deepcopy(host.focus_sample)
    host.focus_samples.extend([before, *(copy.deepcopy(before) for _ in range(20))])
    readings: list[float] = []

    def reading() -> None:
        # A focus reading of Calculator took 3ms.
        readings.append(clock.now)
        clock.now += 0.003

    host.focus_hook = reading

    still = operations.key("cmd+s", app="Demo")

    dispatched = readings[1]
    assert readings[-1] - dispatched == pytest.approx(0.1)
    assert len(readings) == 10
    assert still.changed is None
    assert still.observed["focus"]["changed"] == ()


@pytest.mark.parametrize("reading_seconds", [0.05, 0.12])
def test_input_verb_sees_a_focus_effect_62ms_after_dispatch_when_readings_are_slow(
    reading_seconds: float,
) -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    before = copy.deepcopy(host.focus_sample)
    landed = copy.deepcopy(before)
    landed["window"] = "Renamed"
    host.focus_samples.extend([before, *(copy.deepcopy(before) for _ in range(20))])
    readings: list[float] = []

    def reading() -> None:
        readings.append(clock.now)
        if len(readings) > 1 and clock.now - readings[1] >= 0.062:
            host.focus_samples.appendleft(landed)
        clock.now += reading_seconds

    host.focus_hook = reading

    late = operations.key("return", app="Demo")

    assert late.changed is True
    assert late.observed["focus"]["changed"] == ("window",)


def test_input_verb_clips_focus_polling_to_the_remaining_deadline() -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    before = copy.deepcopy(host.focus_sample)
    host.focus_samples.extend([before, *(copy.deepcopy(before) for _ in range(20))])

    still = operations.key("cmd+s", app="Demo", timeout=0.025)

    assert still.outcome is Outcome.DONE
    assert clock.sleeps == pytest.approx([0.01, 0.01, 0.005])
    assert host.focus_sample_calls == 5
    assert still.changed is None
    assert host.key_calls == [("cmd+s", 41)]


def test_input_verb_refuses_to_dispatch_when_the_focus_sample_spends_the_deadline() -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    delays = deque([0.06])

    def slow_app() -> None:
        if delays:
            clock.now += delays.popleft()

    host.focus_hook = slow_app

    error = _failed(
        lambda: operations.key("return", app="Demo", timeout=0.05, once="late")
    )

    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    assert error.receipt.error["code"] == ErrorCode.TIMEOUT.value
    assert error.receipt.error["details"]["reason"] == "deadline_exhausted_before_dispatch"
    assert host.key_calls == []
    assert host.focus_sample_calls == 1

    receipt = operations.key("return", app="Demo", timeout=0.05, once="late")

    assert receipt.outcome is Outcome.DONE
    assert receipt.replayed is False
    assert host.key_calls == [("return", 41)]


def test_input_verb_reserves_the_once_token_after_the_focus_sample_and_before_dispatch() -> None:
    host, operations = _ops()
    before = copy.deepcopy(host.focus_sample)
    landed = copy.deepcopy(before)
    landed["window"] = "Renamed"
    host.focus_samples.extend([before, landed])
    seen: list[str] = []

    def observe() -> None:
        status, _op, _receipt = operations._ledger.peek("order")
        seen.append(status)

    host.focus_hook = observe
    host.key_hook = observe

    operations.key("return", app="Demo", once="order")

    # The before-sample sees no reservation, the dispatch and the
    # after-sample both see it in flight.
    assert seen == ["unknown", "in_flight", "in_flight"]


def test_input_verb_verifies_an_explicit_postcondition_without_waiting_on_focus() -> None:
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    before = copy.deepcopy(host.focus_sample)
    host.focus_samples.extend([before, *(copy.deepcopy(before) for _ in range(20))])
    host.get_results.extend(["old", "ready"])

    receipt = operations.key(
        "return",
        app="Demo",
        timeout=0.025,
        postcondition=equals("Status", value="ready", interval=0.01),
    )

    assert receipt.outcome is Outcome.DONE
    assert receipt.verified is True
    assert receipt.changed is True
    assert clock.sleeps == [0.01]
    assert host.focus_sample_calls == 2
    assert receipt.observed["focus"]["changed"] == ()
    assert host.key_calls == [("return", 41)]


def test_input_verb_survives_a_failed_focus_reading() -> None:
    """The focus witness must never fail -- or strand the token of -- the
    input it observes: a failed reading leaves the receipt without a
    witness, not without a dispatch."""
    slept: list[float] = []
    host, operations = _ops(sleep=slept.append)
    host.focus_samples.append(MacOSError("bad geometry", code=ErrorCode.AX_ERROR))

    receipt = operations.key("return", app="Demo", once="blind")

    assert receipt.outcome is Outcome.DONE
    assert receipt.acted is Acted.YES
    assert receipt.changed is None
    focus = receipt.observed["focus"]
    assert focus["before"] is None
    assert focus["changed"] == ()
    # The one reading after dispatch is still reported: it is a witness
    # of the end state, just not of a change.
    assert focus["after"]["window"] == "Untitled"
    assert host.focus_sample_calls == 2
    assert host.key_calls == [("return", 41)]
    assert slept == []
    assert operations.recall("blind").replayed is True

    # A reading that fails mid-poll is skipped, and polling goes on.
    before = copy.deepcopy(host.focus_sample)
    landed = copy.deepcopy(before)
    landed["window"] = "Renamed"
    host.focus_samples.extend(
        [before, MacOSError("bad geometry", code=ErrorCode.AX_ERROR), landed]
    )
    late = operations.key("return", app="Demo")

    assert late.changed is True
    assert late.observed["focus"]["changed"] == ("window",)
    assert slept == [0.01]


def test_input_verb_polls_a_refused_focus_reading_to_the_deadline_and_reports_no_witness() -> None:
    """An app whose AX tree stops answering after the input lands (the
    focused element went away, the app is busy) gets the same polling
    budget as a slow one, and the receipt then says so: no after-reading,
    no change claimed, the dispatch and its token untouched."""
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    refused = MacOSError(
        "Read AXFocusedUIElement failed with AXError -25204", code=ErrorCode.AX_ERROR
    )
    host.focus_samples.extend([copy.deepcopy(host.focus_sample), *(refused for _ in range(4))])

    receipt = operations.key("return", app="Demo", timeout=0.025, once="deaf")

    assert receipt.outcome is Outcome.DONE
    assert receipt.acted is Acted.YES
    assert receipt.changed is None
    assert receipt.verified is False
    focus = receipt.observed["focus"]
    assert focus["before"]["window"] == "Untitled"
    assert focus["after"] is None
    assert focus["changed"] == ()
    assert clock.sleeps == pytest.approx([0.01, 0.01, 0.005])
    assert host.focus_sample_calls == 5
    assert operations.recall("deaf").replayed is True
    assert host.key_calls == [("return", 41)]


def test_click_resolves_the_point_before_dispatch_and_posts_to_that_window() -> None:
    host, operations = _ops()

    planned = operations.click(10, 20, app="Demo", dry_run=True)
    done = operations.click(10, 20, app="Demo", button="Right", clicks=2)

    assert planned.outcome is Outcome.PLANNED
    assert planned.target["point"] == {"x": 110.0, "y": 220.0}
    assert planned.target["window_id"] == 7
    assert done.executor is Executor.INPUT
    assert done.acted is Acted.YES
    assert done.target["window_id"] == 7
    assert host.click_calls == [
        {"pid": 41, "point": (110.0, 220.0), "window_id": 7, "button": "right", "clicks": 2}
    ]
    assert host.screen_point_calls[-1] == {"x": 10, "y": 20, "coordinate_space": "screenshot", "pid": 41}
    assert host.target_window_calls[-1] == (41, (110.0, 220.0), None)


def test_click_holds_its_modifiers_and_records_them() -> None:
    host, operations = _ops()

    receipt = operations.click(10, 20, app="Demo", modifiers="cmd+shift")

    flags = MacOS._modifier_flags("cmd+shift")
    assert flags and [call.get("modifiers") for call in host.click_calls] == [flags]
    assert receipt.request["modifiers"] == "cmd+shift"


def test_click_with_window_id_posts_to_the_named_menu_or_panel() -> None:
    """A menu or panel takes a click only when the caller names it."""
    host, operations = _ops()

    done = operations.click(10, 20, app="Demo", window_id=25)

    assert host.target_window_calls == [(41, (110.0, 220.0), 25)]
    assert done.target["window_id"] == 25
    assert host.click_calls[0]["window_id"] == 25


def test_click_maps_through_the_screenshot_it_names() -> None:
    """A PNG from an earlier `see` reaches the host before the point maps,
    and the receipt records which image the coordinates came from."""
    host, operations = _ops()

    done = operations.click(10, 20, app="Demo", screenshot="/tmp/earlier.png")

    assert host.screenshots_used == ["/tmp/earlier.png"]
    assert done.request["screenshot"] == "/tmp/earlier.png"


def test_click_rejects_more_than_a_triple_click_before_reserving_the_token() -> None:
    host, operations = _ops()

    error = _failed(lambda: operations.click(10, 20, app="Demo", clicks=4, once="quad"))

    assert error.code == ErrorCode.BAD_REQUEST
    assert error.receipt.acted is Acted.NO
    assert host.click_calls == []
    assert host.focus_sample_calls == 0
    with pytest.raises(MacOSError, match="Unknown once token"):
        operations.recall("quad")


def test_type_rejects_malformed_text_before_reserving_the_token() -> None:
    host, operations = _ops()

    malformed = _failed(lambda: operations.type("ab\udc80", app="Demo", once="lone"))

    assert malformed.code == ErrorCode.BAD_REQUEST
    assert malformed.receipt.error["details"]["parameter"] == "text"
    assert host.type_calls == []
    assert host.focus_sample_calls == 0
    with pytest.raises(MacOSError, match="Unknown once token 'lone'"):
        operations.recall("lone")


def test_click_over_none_of_the_apps_windows_fails_before_anything_is_posted() -> None:
    host, operations = _ops()
    host.target_window_error = MacOSError("no window there", code=ErrorCode.BAD_REQUEST)

    error = _failed(lambda: operations.click(10, 20, app="Demo"))

    assert error.code == ErrorCode.BAD_REQUEST
    assert error.receipt.acted is Acted.NO
    assert "point" not in error.receipt.target
    assert host.click_calls == []
    assert host.focus_sample_calls == 0


def test_click_with_a_stale_screenshot_fails_before_anything_is_posted() -> None:
    host, operations = _ops()
    host.screen_point_error = MacOSError("window moved", code=ErrorCode.WINDOW_CHANGED)

    error = _failed(lambda: operations.click(10, 20, app="Demo"))

    assert error.code == ErrorCode.WINDOW_CHANGED
    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    assert host.click_calls == []
    assert host.focus_sample_calls == 0


def test_click_rejects_an_unknown_button_without_resolving_a_point() -> None:
    host, operations = _ops()

    error = _failed(lambda: operations.click(10, 20, app="Demo", button="sideways"))

    assert error.code == ErrorCode.BAD_REQUEST
    assert error.receipt.acted is Acted.NO
    assert host.screen_point_calls == []
    assert host.click_calls == []


def test_type_receipt_never_carries_the_text() -> None:
    host, operations = _ops()
    before = copy.deepcopy(host.focus_sample)
    after = copy.deepcopy(before)
    after["focused"]["value"] = "oldhunter2"
    host.focus_samples.extend([before, after])

    receipt = operations.type("hunter2", app="Demo", once="secret")
    replay = operations.type("hunter2", app="Demo", once="secret")

    assert host.type_calls == [("hunter2", 41)]
    assert receipt.request["text"] == _value_summary("hunter2")
    assert receipt.changed is True
    assert replay.replayed is True
    assert "hunter2" not in canonical_json(receipt.to_json())
    assert "hunter2" not in canonical_json(replay.to_json())


def test_type_failure_after_dispatch_is_acted_unknown() -> None:
    host, operations = _ops()
    host.type_error = MacOSError("post failed", code=ErrorCode.AX_ERROR)

    error = _failed(lambda: operations.type("abc", app="Demo"))

    assert error.receipt.acted is Acted.UNKNOWN
    assert error.receipt.changed is None
    assert host.focus_sample_calls == 1


@pytest.mark.parametrize("verb", ["key", "type"])
def test_keys_go_nowhere_once_focus_moved_to_another_element(verb: str) -> None:
    host, operations = _ops()

    def send() -> Receipt:
        if verb == "key":
            return operations.key("cmd+s", app="Demo", once="save")
        return operations.type("hello", app="Demo", once="save")

    host.keyboard_focus.extend([7, 9])
    error = _failed(send)
    host.keyboard_focus.extend([7, 7])
    retry = send()

    assert error.code == ErrorCode.FOCUS_CHANGED
    assert error.receipt.error["details"]["reason"] == "focus_moved_before_dispatch"
    assert error.receipt.acted is Acted.NO
    assert retry.replayed is False
    assert len(host.key_calls) + len(host.type_calls) == 1


@pytest.mark.parametrize("verb", ["key", "type"])
def test_keys_go_nowhere_while_the_person_at_the_mac_never_pauses(verb: str) -> None:
    host, operations = _ops()

    def send() -> Receipt:
        if verb == "key":
            return operations.key("cmd+s", app="Demo", once="save")
        return operations.type("hello", app="Demo", once="save")

    host.person_error = MacOSError(
        "Someone is using this Mac's keyboard or mouse",
        code=ErrorCode.TIMEOUT,
        details={"reason": "person_active"},
    )
    error = _failed(send)
    host.person_error = None
    retry = send()

    assert error.receipt.error["details"]["reason"] == "person_active"
    assert error.receipt.acted is Acted.NO
    assert retry.replayed is False
    assert len(host.key_calls) + len(host.type_calls) == 1


class FormHost(FakeHost):
    def __init__(self) -> None:
        super().__init__()
        self.value = "doubleclick.net"
        self.model = ""
        self.other_value = "untouched"
        self.focused = False
        # None for a control that reports no such attribute, as TextEdit's text area.
        self.enabled: bool | None = True
        self.subrole = "AXUnknown"
        self.selection = {"location": 0, "length": 0}
        self.selects_all = True
        self.lose_focus = False
        self.reject_text = False
        self.match.update(role="AXTextField", title="Domain", identifier="domain")

    def ax_wait(self, **kwargs: object) -> dict[str, object]:
        match = super().ax_wait(**kwargs)
        if kwargs.get("search_key") == "AXButtonSearchKey":
            match.update(element_index=8, role="AXButton", title="Check")
        return match

    def get(
        self, element_index: int, attribute: str = "AXValue", *, missing_ok: bool = False
    ) -> object:
        if element_index == 8:
            return bool(self.model)
        if attribute == "AXValue":
            assert self.subrole != "AXSecureTextField", "a secure value was read"
            return self.value
        if attribute == "AXEnabled" and self.enabled is None and not missing_ok:
            raise MacOSError("AXError -25205", code=ErrorCode.AX_ERROR)
        return {
            "AXRole": "AXTextField", "AXSubrole": self.subrole,
            "AXEnabled": self.enabled, "AXFocused": self.focused,
            "AXSelectedTextRange": self.selection,
        }[attribute]

    def set(self, element_index: int, value: object, attribute: str = "AXValue") -> None:
        if attribute == "AXFocused":
            self.focused = bool(value)
        elif attribute == "AXSelectedTextRange":
            if self.selects_all and self.focused:
                assert isinstance(value, dict)
                self.selection = value
            if self.lose_focus:
                self.focused = False
        else:
            super().set(element_index, value, attribute)

    def key(
        self, key: str, *, app: str | int | None = None, window_id: int | None = None, repeat: int = 1
    ) -> None:
        if key == "backspace":
            self.type("", app=app)
        else:
            super().key(key, app=app, window_id=window_id, repeat=repeat)

    def type(self, text: str, *, app: str | int | None = None, window_id: int | None = None) -> None:
        if self.reject_text:
            return
        if not self.focused:
            self.other_value += text
        elif self.selection == {"location": 0, "length": len(self.value.encode("utf-16-le")) // 2}:
            self.value = self.model = text
        else:
            self.value += text
            self.model = self.value


def _form_ops() -> tuple[FormHost, Operations]:
    host = FormHost()
    clock = _SleepClock()
    return host, Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)


class _ReadBackHost(FormHost):
    """A form that, once typed into, notes on each read of its value
    whether another harness run could send the app input then."""

    def __init__(self, app_input_free: Callable[[int], bool]) -> None:
        super().__init__()
        self.app_input_free = app_input_free
        self.typed = False
        self.input_free: list[bool] = []

    def get(
        self, element_index: int, attribute: str = "AXValue", *, missing_ok: bool = False
    ) -> object:
        if self.typed and attribute == "AXValue":
            self.input_free.append(self.app_input_free(41))
        return super().get(element_index, attribute, missing_ok=missing_ok)

    def type(self, text: str, *, app: str | int | None = None, window_id: int | None = None) -> None:
        super().type(text, app=app, window_id=window_id)
        self.typed = True


def test_other_runs_send_the_app_input_while_fill_reads_its_value_back(app_input_free) -> None:
    host = _ReadBackHost(app_input_free)
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)

    receipt = operations.fill("example.org", app="Demo", identifier="domain")

    assert receipt.outcome is Outcome.DONE
    assert host.input_free
    assert all(host.input_free)


def test_type_sends_text_of_any_length_whole() -> None:
    """`do.type` refused text over 4,096 characters; no macOS limit stood
    behind that, so the text is typed whole."""
    host, operations = _form_ops()
    host.focused = True
    host.selection = {"location": len(host.value), "length": 0}
    host.keyboard_focus.extend([7, 7])
    text = "a" * 5000

    receipt = operations.type(text, app="Demo")

    assert host.value == "doubleclick.net" + text
    assert receipt.verified is True


def test_type_is_verified_once_the_focused_field_shows_the_text() -> None:
    host, operations = _form_ops()
    host.focused = True
    host.selection = {"location": len(host.value), "length": 0}
    host.keyboard_focus.extend([7, 7])

    receipt = operations.type(".au", app="Demo")

    assert host.value == "doubleclick.net.au"
    assert receipt.verified is True
    assert receipt.to_json()["observed"]["input"] == {"landed": True}


def test_type_stays_unverified_and_is_never_repeated_when_the_field_misses_the_text() -> None:
    host, operations = _form_ops()
    host.selection = {"location": len(host.value), "length": 0}
    host.keyboard_focus.extend([7, 7])

    receipt = operations.type(".au", app="Demo", timeout=0.5)

    assert (host.value, host.other_value) == ("doubleclick.net", "untouched.au")
    assert receipt.outcome is Outcome.DONE
    assert receipt.verified is False
    assert "input" not in receipt.to_json()["observed"]


class _EditorHost(FormHost):
    """A spreadsheet cell: typing goes to an editor that takes keyboard
    focus, and the cell shows the text only once it is committed."""

    def type(self, text: str, *, app: str | int | None = None, window_id: int | None = None) -> None:
        self.typed = text


def test_type_stops_waiting_once_keyboard_focus_left_a_field_that_kept_its_text() -> None:
    host = _EditorHost()
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)
    host.focused = True
    host.selection = {"location": len(host.value), "length": 0}
    host.keyboard_focus.extend([7, 7, 9])

    receipt = operations.type("12", app="Demo", timeout=5.0)

    assert (receipt.outcome, receipt.verified) == (Outcome.DONE, False)
    assert sum(clock.sleeps) < 1.0


class _CurlingHost(FormHost):
    """A form whose app curls each straight quote typed into it, as
    macOS smart quotes do."""

    def type(self, text: str, *, app: str | int | None = None, window_id: int | None = None) -> None:
        super().type(text.replace("'", "\u2019"), app=app, window_id=window_id)


def test_type_stops_waiting_once_its_field_holds_other_text_still() -> None:
    host = _CurlingHost()
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)
    host.focused = True
    host.selection = {"location": len(host.value), "length": 0}
    host.keyboard_focus.extend([7, 7])

    receipt = operations.type(" it's", app="Demo", timeout=5.0)

    assert host.value == "doubleclick.net it\u2019s"
    assert receipt.verified is False
    assert "input" not in receipt.to_json()["observed"]
    assert sum(clock.sleeps) < 1.0


def test_type_of_the_text_its_selection_holds_is_never_verified_by_the_field() -> None:
    """Typed over a selection of itself, text leaves the field as it was,
    so keys the app dropped read the same as keys it took."""
    host, operations = _form_ops()
    host.focused = True
    host.selection = {"location": 0, "length": len(host.value)}
    host.reject_text = True
    host.keyboard_focus.extend([7, 7])

    receipt = operations.type(host.value, app="Demo", timeout=0.5)

    assert receipt.verified is False
    assert "input" not in receipt.to_json()["observed"]


@pytest.mark.parametrize(("verb", "slow"), [("key", "focus"), ("type", "focus"), ("type", "value")])
def test_keyboard_prechecks_that_exhaust_the_budget_send_nothing_and_keep_once(verb: str, slow: str) -> None:
    clock = _SleepClock()

    class SlowHost(FormHost):
        def __init__(self) -> None:
            super().__init__()
            self.delay_reads = True
            self.focus_reads = 0

        def _focused_element(self, pid: int, window_id: int | None = None) -> int | None:
            self.focus_reads += 1
            if self.delay_reads and slow == "focus" and self.focus_reads == 2:
                clock.sleep(0.06)
            return super()._focused_element(pid, window_id)

        def get(self, index: int, attribute: str = "AXValue", *, missing_ok: bool = False) -> object:
            if self.delay_reads and slow == "value" and attribute == "AXValue":
                clock.sleep(0.06)
            return super().get(index, attribute, missing_ok=missing_ok)

    host = SlowHost()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)
    host.focused = True
    host.selection = {"location": len(host.value), "length": 0}
    host.keyboard_focus.extend([7, 7])
    operation = operations.key if verb == "key" else operations.type
    with pytest.raises(OperationError) as caught:
        operation("x", app="Demo", timeout=0.05, once="slow-precheck")
    assert caught.value.receipt.acted is Acted.NO
    assert caught.value.receipt.error["details"]["reason"] == "deadline_exhausted_before_dispatch"
    assert host.value == "doubleclick.net"
    assert host.key_calls == []

    host.delay_reads = False
    host.keyboard_focus.extend([7, 7])
    receipt = operation("x", app="Demo", timeout=0.05, once="slow-precheck")
    assert receipt.acted is Acted.YES
    assert receipt.replayed is False
    if verb == "type":
        assert host.value == "doubleclick.netx"
    else:
        assert host.key_calls == [("x", 41)]



def test_other_runs_send_the_app_input_while_type_reads_its_text_back(app_input_free) -> None:
    host = _ReadBackHost(app_input_free)
    host.focused = True
    host.selection = {"location": len(host.value), "length": 0}
    host.keyboard_focus.extend([7, 7])
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)

    receipt = operations.type(".au", app="Demo")

    assert receipt.to_json()["observed"]["input"] == {"landed": True}
    assert host.input_free
    assert all(host.input_free)


def test_fill_updates_the_app_model_even_when_visible_text_matches() -> None:
    host, operations = _form_ops()
    receipt = operations.fill(
        "doubleclick.net", app="Demo", identifier="domain",
        postcondition=equals(title="Check", role="button", attribute="AXEnabled", value=True),
    )
    assert host.model == "doubleclick.net"
    assert receipt.outcome is Outcome.DONE
    assert receipt.verified is True
    assert "doubleclick.net" not in canonical_json(receipt.to_json())


def test_fill_takes_a_field_that_does_not_say_whether_it_is_enabled() -> None:
    host, operations = _form_ops()
    host.enabled = None
    assert operations.fill("new", app="Demo").outcome is Outcome.DONE
    assert host.model == "new"


def test_fill_clears_a_field_containing_non_bmp_text() -> None:
    host, operations = _form_ops()
    host.value = "a\U0001f600b"
    receipt = operations.fill("", app="Demo")
    assert host.value == ""
    assert host.model == ""
    assert receipt.verified is True


@pytest.mark.parametrize(("failure", "code"), [
    ("selection", ErrorCode.TIMEOUT),
    ("focus", ErrorCode.FOCUS_CHANGED),
])
def test_fill_leaves_text_untouched_when_it_cannot_replace_safely(failure: str, code: ErrorCode) -> None:
    """A fill that typed nothing said acted=unknown, or yes, so a caller
    could not tell it apart from one that typed."""
    host, operations = _form_ops()
    host.selects_all = failure != "selection"
    host.lose_focus = failure == "focus"
    error = _failed(lambda: operations.fill("replacement", app="Demo", timeout=0.1, once="fill"))
    assert error.code == code
    assert (error.receipt.acted, error.receipt.changed) == (Acted.NO, False)
    assert error.details["reason"] == "nothing_typed"
    assert host.value == "doubleclick.net"
    assert host.other_value == "untouched"
    assert host.model == ""


def test_a_fill_that_typed_nothing_frees_its_once_token() -> None:
    host, operations = _form_ops()
    host.selects_all = False
    _failed(lambda: operations.fill("replacement", app="Demo", timeout=0.1, once="fill"))
    host.selects_all = True

    retried = operations.fill("replacement", app="Demo", timeout=0.1, once="fill")

    assert (retried.replayed, retried.outcome, host.model) == (False, Outcome.DONE, "replacement")


@pytest.mark.parametrize("restriction", ["secure", "disabled"])
def test_fill_refuses_restricted_fields_before_reading_or_focusing(restriction: str) -> None:
    host, operations = _form_ops()
    host.subrole = "AXSecureTextField" if restriction == "secure" else "AXUnknown"
    host.enabled = restriction != "disabled"
    error = _failed(lambda: operations.fill("replacement", app="Demo"))
    assert error.code == ErrorCode.UNSUPPORTED_OP
    assert error.receipt.acted is Acted.NO
    assert host.focused is False
    assert host.value == "doubleclick.net"


def test_fill_replay_preserves_later_user_edits() -> None:
    host, operations = _form_ops()
    operations.fill("replacement", app="Demo", once="form")
    host.value = host.model = "manual edit"
    receipt = operations.fill("replacement", app="Demo", once="form")
    assert receipt.replayed is True
    assert host.value == "manual edit"
    assert host.model == "manual edit"


def test_fill_fails_when_the_app_drops_the_text() -> None:
    host, operations = _form_ops()
    host.reject_text = True
    error = _failed(lambda: operations.fill("replacement", app="Demo", timeout=0.1))
    assert error.code == ErrorCode.TIMEOUT
    assert error.receipt.verified is False
    assert host.value == "doubleclick.net"


class _PersonResumesTyping(FormHost):
    """A form whose person at the Mac starts again once fill has focused
    the field and selected its text, so fill's own keys are refused."""

    def __init__(self) -> None:
        super().__init__()
        self.typing_attempts = 0

    def type(self, text: str, *, app: str | int | None = None, window_id: int | None = None) -> None:
        self.typing_attempts += 1
        raise MacOSError(
            "Someone is using this Mac's keyboard or mouse",
            code=ErrorCode.TIMEOUT,
            details={"reason": "person_active"},
        )


@pytest.mark.parametrize("value", ["replacement", ""], ids=["typing", "clearing"])
def test_fill_refused_after_it_selected_the_text_keeps_its_token(value: str) -> None:
    """The field was focused and its text selected before the person
    resumed, so the fill acted: its token replays that failure rather
    than taking the field again."""
    host = _PersonResumesTyping()
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)

    error = _failed(lambda: operations.fill(value, app="Demo", once="form"))
    retry = _failed(lambda: operations.fill(value, app="Demo", once="form"))

    assert error.receipt.acted is Acted.YES
    assert error.receipt.error["details"]["reason"] == "person_active"
    assert (host.focused, host.value) == (True, "doubleclick.net")
    assert (retry.receipt.replayed, host.typing_attempts) == (True, 1)


def test_once_collision_rejects_different_request_without_dispatch() -> None:
    host, operations = _ops()
    operations.key("return", app="Demo", once="same")

    with pytest.raises(MacOSError) as caught:
        operations.key("escape", app="Demo", once="same")

    assert caught.value.code == ErrorCode.BAD_REQUEST
    assert len(host.key_calls) == 1


def test_concurrent_duplicate_reports_in_progress_without_redispatch() -> None:
    host, operations = _ops()
    entered = threading.Event()
    release = threading.Event()
    result: list[object] = []

    def block() -> None:
        entered.set()
        assert release.wait(timeout=1.0)

    def dispatch() -> None:
        result.append(operations.press(app="Demo", text="Save", once="race"))

    host.press_hook = block
    worker = threading.Thread(target=dispatch)
    worker.start()
    assert entered.wait(timeout=1.0)

    duplicate = _failed(lambda: operations.press(app="Demo", text="Save", once="race"))
    recalled = _failed(lambda: operations.recall("race"))
    release.set()
    worker.join(timeout=1.0)

    assert worker.is_alive() is False
    assert duplicate.receipt.acted is Acted.UNKNOWN
    assert recalled.receipt.acted is Acted.UNKNOWN
    assert len(host.press_calls) == 1
    assert len(result) == 1
    assert not isinstance(result[0], BaseException)


def test_dispatch_lock_serializes_concurrent_different_once_tokens() -> None:
    host, operations = _ops()
    first_dispatching = threading.Event()
    release_first = threading.Event()

    def block_first_dispatch() -> None:
        first_dispatching.set()
        assert release_first.wait(timeout=1.0)

    host.press_hook = block_first_dispatch
    first_worker = threading.Thread(
        target=lambda: operations.press(app="Demo", text="Save", once="lock-a")
    )
    first_worker.start()
    assert first_dispatching.wait(timeout=1.0)
    assert len(host.press_calls) == 1

    second_worker = threading.Thread(
        target=lambda: operations.press(app="Demo", text="Save", once="lock-b")
    )
    second_worker.start()

    # The first call already dispatched once and is now blocked mid-
    # dispatch, still holding `_dispatch_lock`. A second, differently-
    # tokened call must not even be able to start its own dispatch until
    # the first releases the lock -- proving the lock serializes every
    # mutating call on this one `Operations`, not just same-token
    # replays (already covered by
    # `test_concurrent_duplicate_reports_in_progress_without_redispatch`).
    second_worker.join(timeout=0.2)
    assert second_worker.is_alive() is True
    assert len(host.press_calls) == 1

    release_first.set()
    first_worker.join(timeout=1.0)
    second_worker.join(timeout=1.0)

    assert first_worker.is_alive() is False
    assert second_worker.is_alive() is False
    assert len(host.press_calls) == 2


def test_unexpected_interruption_leaves_incomplete_reservation() -> None:
    host, operations = _ops()
    host.press_results.append(RuntimeError("interrupted"))

    with pytest.raises(RuntimeError, match="interrupted"):
        operations.press(app="Demo", text="Save", once="incomplete")
    duplicate = _failed(
        lambda: operations.press(app="Demo", text="Save", once="incomplete")
    )
    recalled = _failed(lambda: operations.recall("incomplete"))

    assert duplicate.receipt.acted is Acted.UNKNOWN
    assert recalled.receipt.op == "recall"
    assert recalled.receipt.acted is Acted.UNKNOWN
    assert len(host.press_calls) == 1


def test_recall_returns_completed_receipt_as_replay() -> None:
    _host, operations = _ops()
    original = operations.press(app="Demo", text="Save", once="done")

    replay = operations.recall("done")

    assert replay.op == original.op
    assert replay.once == "done"
    assert replay.replayed is True


def test_recall_rejects_unknown_token() -> None:
    _host, operations = _ops()

    with pytest.raises(MacOSError) as caught:
        operations.recall("unknown")

    assert caught.value.code == ErrorCode.BAD_REQUEST


# --- defect regressions: timing validation, set-value canonicalization, ---
# --- guard-masking, and the timed-out kill/reap race -----------------------


@pytest.mark.parametrize("bad_timeout", [float("nan"), float("inf"), float("-inf")])
def test_operation_timeout_rejects_non_finite_before_dispatch(bad_timeout: float) -> None:
    factory = PopenFactory()
    host, operations = _ops(spawn=factory)

    calls: list[Callable[[], object]] = [
        lambda: operations.press(app="Demo", text="Save", timeout=bad_timeout),
        lambda: operations.set("new", app="Demo", text="Field", timeout=bad_timeout),
        lambda: operations.toggle(True, app="Demo", text="Enabled", timeout=bad_timeout),
        lambda: operations.key("return", app="Demo", timeout=bad_timeout),
        lambda: operations.run("return 1", timeout=bad_timeout),
    ]
    for call in calls:
        with pytest.raises(MacOSError) as caught:
            call()
        assert caught.value.code == ErrorCode.BAD_REQUEST
        assert caught.value.details["parameter"] == "timeout"

    assert host.wait_calls == []
    assert host.action_calls == 0
    assert host.press_calls == []
    assert host.set_calls == 0
    assert host.key_calls == []
    assert factory.calls == []


@pytest.mark.parametrize("bad_interval", [float("nan"), float("inf"), 0.0, -0.5])
def test_operation_interval_rejects_non_finite_or_non_positive_before_dispatch(
    bad_interval: float,
) -> None:
    factory = PopenFactory()
    host, operations = _ops(spawn=factory)

    calls: list[Callable[[], object]] = [
        lambda: operations.press(app="Demo", text="Save", interval=bad_interval),
        lambda: operations.set("new", app="Demo", text="Field", interval=bad_interval),
        lambda: operations.toggle(True, app="Demo", text="Enabled", interval=bad_interval),
    ]
    for call in calls:
        with pytest.raises(MacOSError) as caught:
            call()
        assert caught.value.code == ErrorCode.BAD_REQUEST
        assert caught.value.details["parameter"] == "interval"

    assert host.wait_calls == []
    assert host.action_calls == 0
    assert host.press_calls == []
    assert host.set_calls == 0
    assert host.key_calls == []
    assert factory.calls == []


def test_operation_timing_validation_precedes_once_reservation() -> None:
    host, operations = _ops()

    with pytest.raises(MacOSError) as caught:
        operations.press(app="Demo", text="Save", once="timing", timeout=float("nan"))
    assert caught.value.code == ErrorCode.BAD_REQUEST

    # The once token was never reserved by the rejected call: a fresh, valid
    # call reusing the same token dispatches normally instead of being
    # rejected as a collision or replayed as an unfinished reservation.
    receipt = operations.press(app="Demo", text="Save", once="timing")

    assert receipt.outcome is Outcome.DONE
    assert receipt.replayed is False
    assert len(host.press_calls) == 1


def test_set_rejects_non_json_safe_value_before_any_host_effect() -> None:
    host, operations = _ops()

    with pytest.raises(MacOSError) as caught:
        operations.set(float("nan"), app="Demo", text="Field")

    assert caught.value.code == ErrorCode.BAD_REQUEST
    assert caught.value.details["parameter"] == "value"
    assert host.wait_calls == []
    assert host.set_calls == 0


def test_set_dispatches_the_callers_raw_value_not_the_canonicalized_copy() -> None:
    host, operations = _ops()
    host.value = []
    raw_value = [1, 2, 3]

    receipt = operations.set(raw_value, app="Demo", text="Field")

    assert receipt.outcome is Outcome.DONE
    assert host.value is raw_value
    assert receipt.request["value"] == _value_summary((1, 2, 3))


def test_set_dispatch_failure_is_ambiguous_not_confirmed() -> None:
    host, operations = _ops()
    host.set_error = MacOSError("set failed", code=ErrorCode.AX_ERROR)

    error = _failed(lambda: operations.set("new", app="Demo", text="Field"))

    assert error.receipt.outcome is Outcome.FAILED
    assert error.receipt.acted is Acted.UNKNOWN
    assert error.receipt.changed is None
    assert host.set_calls == 1


class _FocusPullingHost(FakeHost):
    """Another app is in front until an `AXFocused` set brings Demo (pid 41)
    forward, as a real app does; the real guard judges it."""

    _guard_focus = MacOS._guard_focus

    def __init__(self) -> None:
        super().__init__()
        self.front: dict[str, object] = {"pid": 99, "name": "Notes", "bundle_id": "com.apple.Notes"}

    def set(self, element_index: int, value: object, attribute: str = "AXValue") -> None:
        super().set(element_index, value, attribute)
        if attribute == "AXFocused" and value is True:
            self.front = dict(self.app_info)

    def _frontmost_app(self) -> dict[str, object]:
        return dict(self.front)


def test_set_that_pulls_the_app_forward_reports_the_focus_change() -> None:
    host = _FocusPullingHost()
    operations = Operations(host, _sleep=lambda _seconds: None)

    error = _failed(lambda: operations.set(True, app="Demo", text="Field", attribute="AXFocused"))

    assert error.code == ErrorCode.FOCUS_CHANGED
    assert error.receipt.acted is Acted.YES
    assert host.set_calls == 1


def test_press_action_failure_is_ambiguous_not_confirmed() -> None:
    host, operations = _ops()
    host.press_results.append(MacOSError("press failed", code=ErrorCode.AX_ERROR))

    error = _failed(lambda: operations.press(app="Demo", text="Save", once="press-fail"))

    assert error.code == ErrorCode.AX_ERROR
    assert error.receipt.acted is Acted.UNKNOWN
    assert len(host.press_calls) == 1


def test_press_guard_never_masks_a_failed_action() -> None:
    """Only reachable for `apps`/`all_apps` scope now: a single, explicit
    `app` press dispatches atomically through `ax_press`, which owns its
    own dispatch-then-guard ordering (see `test_press_atomic_*` above)."""
    host, operations = _ops()
    host.action_error = MacOSError("press failed", code=ErrorCode.AX_ERROR)
    host.guard_error = FocusChangedError("focus moved")

    error = _failed(lambda: operations.press(apps=["Demo"], text="Save"))

    assert error.code == ErrorCode.AX_ERROR
    assert error.receipt.acted is Acted.UNKNOWN
    assert host.action_calls == 1
    assert host.guard_focus_calls == 0


def test_toggle_action_failure_is_ambiguous_not_confirmed() -> None:
    host, operations = _ops()
    host.action_error = MacOSError("press failed", code=ErrorCode.AX_ERROR)

    error = _failed(lambda: operations.toggle(True, app="Demo", text="Enabled"))

    assert error.receipt.acted is Acted.UNKNOWN
    assert host.action_calls == 1


def test_toggle_guard_never_masks_a_failed_action() -> None:
    host, operations = _ops()
    host.action_error = MacOSError("press failed", code=ErrorCode.AX_ERROR)
    host.guard_error = FocusChangedError("focus moved")

    error = _failed(lambda: operations.toggle(True, app="Demo", text="Enabled"))

    assert error.code == ErrorCode.AX_ERROR
    assert error.receipt.acted is Acted.UNKNOWN
    assert error.receipt.changed is None
    assert host.action_calls == 1
    assert host.guard_focus_calls == 0


def test_key_dispatch_failure_is_ambiguous_not_confirmed() -> None:
    host, operations = _ops()
    host.key_error = MacOSError("key failed", code=ErrorCode.AX_ERROR)

    error = _failed(lambda: operations.key("return", app="Demo"))

    assert error.receipt.acted is Acted.UNKNOWN
    assert len(host.key_calls) == 1


def test_receipt_times_cover_the_action_and_survive_replay() -> None:
    clock = _SleepClock()
    host, operations = _ops(
        monotonic=clock.monotonic, sleep=clock.sleep, wall_clock=clock.monotonic
    )
    host.press_hook = lambda: clock.sleep(0.25)

    original = operations.press(app="Demo", identifier="save", once="stamp")
    clock.sleep(60.0)
    repeated = operations.press(app="Demo", identifier="save", once="stamp")
    recalled = operations.recall("stamp")

    assert original.started_at == "1970-01-01T00:01:40.000+00:00"
    assert original.finished_at == "1970-01-01T00:01:40.250+00:00"
    assert original.duration_s == 0.25
    assert repeated.to_json() == {**original.to_json(), "replayed": True}
    assert recalled.to_json() == repeated.to_json()
    assert operations.history() == (original,)


def test_expect_timestamps_include_observation_time() -> None:
    clock = _SleepClock()
    host, operations = _ops(
        monotonic=clock.monotonic, sleep=clock.sleep, wall_clock=clock.monotonic
    )
    host.wait_hook = lambda: clock.sleep(0.5)

    receipt = operations.expect(present(app="Demo", identifier="save"))

    assert receipt.started_at == "1970-01-01T00:01:40.000+00:00"
    assert receipt.finished_at == "1970-01-01T00:01:40.500+00:00"
    assert receipt.duration_s == 0.5


def test_history_keeps_failures_in_completion_order_when_wall_time_moves_back() -> None:
    wall = _SleepClock()
    host, operations = _ops(wall_clock=wall.monotonic)
    completed = operations.set(True, app="Demo", identifier="save")
    wall.now = 50.0
    host.set_error = MacOSError("read-only control", code=ErrorCode.AX_ERROR)

    failed = _failed(lambda: operations.set(False, app="Demo", identifier="save"))

    assert failed.code == ErrorCode.AX_ERROR
    assert failed.receipt.finished_at < completed.finished_at
    assert operations.history() == (completed, failed.receipt)


def test_history_keeps_every_receipt_and_its_once_token() -> None:
    """History kept only the latest 256 receipts; it keeps all of them,
    and a once token still replays the receipt it first finished."""
    host, operations = _ops()

    def toggle() -> None:
        host.value = not bool(host.value)

    host.press_hook = toggle
    original = operations.press(app="Demo", identifier="save", once="retained")
    checks = [operations.expect(present(app="Demo", identifier="save")) for _ in range(300)]

    replay = operations.press(app="Demo", identifier="save", once="retained")

    assert operations.history() == (original, *checks)
    assert replay.to_json() == {**original.to_json(), "replayed": True}
    assert host.value is True


def test_exit_evidence_preserves_a_failed_press_and_its_original_identity() -> None:
    host, operations = _ops()
    failure = MacOSError("App stopped answering", code=ErrorCode.AX_ERROR)
    host.press_results.append(failure)
    host.press_hook = host.exit

    failed = _failed(lambda: operations.press(app="Demo", identifier="save", once="exit"))

    assert failed.receipt.error == failure.to_json()
    assert failed.receipt.acted is Acted.UNKNOWN
    assert failed.receipt.target["app"]["pid"] == 41
    assert failed.receipt.process == {"pid": 41, "launched_at": 1000.0, "state": "exited"}
    host.process_running = True
    host.identity = host.identity._replace(launched_at=2000.0)
    recalled = _failed(lambda: operations.recall("exit"))
    assert recalled.receipt.process == failed.receipt.process


def test_unconfirmed_exit_is_a_failure_without_reclassifying_the_input() -> None:
    host, operations = _ops()
    host.key_hook = host.exit

    failed = _failed(lambda: operations.key("return", app="Demo"))

    assert failed.code == ErrorCode.APP_EXITED
    assert failed.receipt.acted is Acted.YES
    assert failed.receipt.verified is False
    assert failed.receipt.process["state"] == "exited"


def test_expected_disappearance_succeeds_even_when_the_app_exits() -> None:
    host, operations = _ops()
    host.key_hook = host.exit

    receipt = operations.key("cmd+q", app="Demo", postcondition=gone(role="button", identifier="save"))

    assert receipt.outcome is Outcome.DONE
    assert receipt.verified is True
    assert receipt.process["state"] == "exited"


def test_failed_lifetime_observation_does_not_fail_a_successful_action() -> None:
    host, operations = _ops()

    def lose_metadata() -> None:
        host.process_error = MacOSError("No metadata", code=ErrorCode.UNSUPPORTED_OP)

    host.key_hook = lose_metadata

    receipt = operations.key("return", app="Demo")

    assert receipt.outcome is Outcome.DONE
    assert receipt.acted is Acted.YES
    assert receipt.process["state"] == "unknown"
    assert receipt.process["error"]["code"] == ErrorCode.UNSUPPORTED_OP


def _receipt_log(tmp_path: Path) -> Path:
    return tmp_path / "Library" / "Logs" / "macos-harness" / "receipts.jsonl"


def test_receipt_log_records_each_receipt_without_the_typed_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(receipt_log.ENV, "1")
    host, operations = _ops(wall_clock=lambda: 1_760_000_000.0)

    operations.type("hunter2", app="Demo")
    host.type_error = MacOSError("could not type hunter2", code=ErrorCode.AX_ERROR)
    _failed(lambda: operations.type("hunter2", app="Demo"))

    text = _receipt_log(tmp_path).read_text(encoding="utf-8")
    lines = [json.loads(line) for line in text.splitlines()]
    assert [(line["op"], line["outcome"], line["acted"]) for line in lines] == [
        ("type", "done", "yes"),
        ("type", "failed", "unknown"),
    ]
    assert lines[0]["time"] == "2025-10-09T08:53:20.000+00:00"
    assert lines[0]["app"] == {"name": "Demo", "bundle_id": "com.example.demo", "pid": 41}
    assert lines[1]["error"] == {"code": "ax.error"}
    assert "hunter2" not in text


def test_receipt_log_names_the_app_of_a_press_that_never_found_its_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(receipt_log.ENV, "1")
    _host, operations = _ops()

    _failed(lambda: operations.press("Missing", app="Demo", role="button", timeout=0))

    line = json.loads(_receipt_log(tmp_path).read_text(encoding="utf-8"))
    assert (line["op"], line["outcome"], line["app"]) == ("press", "failed", "Demo")


def test_activity_names_the_app_and_key_but_never_the_typed_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        path = os.path.join(directory, "activity.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        listener.bind(path)
        listener.settimeout(2)
        monkeypatch.setattr(activity, "socket_path", lambda: path)
        _host, operations = _ops()

        operations.type("hunter2", app="Demo")
        operations.key("q", app="Demo")
        operations.key("cmd+k", app="Demo")

        sent = [json.loads(listener.recv(4096)) for _ in range(3)]
        listener.close()
    assert [(m["op"], m["source"], m["app_pid"], m["key"]) for m in sent] == [
        ("type", "receipt", 41, None),
        ("key", "receipt", 41, None),
        ("key", "receipt", 41, "cmd+k"),
    ]
    assert "hunter2" not in json.dumps(sent)


def test_activity_send_survives_text_utf8_cannot_encode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An app can report a label holding a lone surrogate; the action has
    already happened, so the report must neither raise nor go missing."""
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        path = os.path.join(directory, "activity.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        listener.bind(path)
        listener.settimeout(2)
        monkeypatch.setattr(activity, "socket_path", lambda: path)

        activity.action(None, "key", app_pid=41, key="cmd+A\ud800B")

        sent = json.loads(listener.recv(4096))
        listener.close()
    assert (sent["op"], sent["app_pid"]) == ("key", 41)


def test_receipt_log_is_off_unless_enabled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(receipt_log.ENV, raising=False)
    _host, operations = _ops()

    operations.key("return", app="Demo")

    assert not (tmp_path / "Library").exists()


def test_receipt_log_keeps_every_line_past_the_old_rotation_size(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The log moved itself aside at 5 MiB, and the next move dropped
    those records; it keeps growing now."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(receipt_log.ENV, "1")
    log = _receipt_log(tmp_path)
    log.parent.mkdir(parents=True)
    earlier = b'{"op":"earlier"}\n' * (5 * 1024 * 1024 // 17 + 1)
    log.write_bytes(earlier)
    _host, operations = _ops()

    operations.key("return", app="Demo")

    assert not log.with_name("receipts.jsonl.1").exists()
    written = log.read_bytes()
    assert written.startswith(earlier)
    assert json.loads(written[len(earlier):])["op"] == "key"


def test_receipt_log_keeps_whole_labels_and_app_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Labels and app names were cut at 120 characters."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(receipt_log.ENV, "1")
    host, operations = _ops()
    title = "Save " + "x" * 200
    app = "Demo " + "y" * 200
    host.match["title"] = title

    def toggle() -> None:
        host.value = not bool(host.value)

    host.press_hook = toggle
    operations.press(app="Demo", identifier="save")
    _failed(lambda: operations.press("Missing", app=app, role="button", timeout=0))

    pressed, missed = (json.loads(line) for line in _receipt_log(tmp_path).read_text(encoding="utf-8").splitlines())
    assert pressed["target"]["title"] == title
    assert missed["app"] == app


def test_a_receipt_appends_to_a_log_of_any_length_without_reading_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """With no rotation the log grows for good, so a receipt must cost one
    appended line however long it is: no line of it is read."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(receipt_log.ENV, "1")
    log = _receipt_log(tmp_path)
    log.parent.mkdir(parents=True)
    log.write_bytes(b'{"op":"earlier"}\n' * 200_000)
    modes: list[int] = []
    real_open = os.open

    def watched(path: object, flags: int, *args: object, **kwargs: object) -> int:
        if Path(str(path)) == log:
            modes.append(flags & os.O_ACCMODE)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(receipt_log.os, "open", watched)
    _host, operations = _ops()

    operations.key("return", app="Demo")

    assert modes == [os.O_WRONLY]
    with log.open("rb") as written:
        written.seek(-4096, os.SEEK_END)
        assert json.loads(written.read().splitlines()[-1])["op"] == "key"


def test_receipt_log_rolls_back_a_short_write_without_losing_prior_records(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import warnings

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(receipt_log.ENV, "1")
    _host, operations = _ops()
    first = operations.key("return", app="Demo")
    log = _receipt_log(tmp_path)
    before = log.read_bytes()
    prior_rows = [json.loads(line) for line in before.splitlines()]
    write = os.write

    def short_write(fd: int, data: bytes) -> int:
        return write(fd, data[:21])

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        with monkeypatch.context() as fault:
            fault.setattr(receipt_log.os, "write", short_write)
            second = operations.key("escape", app="Demo")

    assert second.outcome is Outcome.DONE
    assert operations.history() == (first, second)
    assert log.read_bytes() == before
    assert [json.loads(line) for line in log.read_bytes().splitlines()] == prior_rows
    assert any(
        issubclass(warning.category, RuntimeWarning)
        and "receipt log not written" in str(warning.message)
        for warning in caught
    )

    operations.press("Save", app="Demo")
    assert [json.loads(line)["op"] for line in log.read_bytes().splitlines()] == ["key", "press"]


@pytest.fixture
def clipboard() -> Iterator[object]:
    """A private pasteboard holding the user's clipboard."""
    from AppKit import NSPasteboard

    private = NSPasteboard.pasteboardWithUniqueName()
    private.clearContents()
    private.setString_forType_("the user's clipboard", "public.utf8-plain-text")
    yield private
    private.releaseGlobally()


class _PasteHost(FormHost):
    """A form whose app pastes from ``board``."""

    def __init__(self, board: object) -> None:
        super().__init__()
        self.board = board
        self.focused = True

    def _general_pasteboard(self) -> object:
        return self.board


class _StopsAnsweringOnPaste(_PasteHost):
    """A form whose app stops answering accessibility once cmd+v arrives,
    as one that is busy or stopped does before it reads the clipboard."""

    def __init__(self, board: object) -> None:
        super().__init__(board)
        self.answering = True

    def key(
        self, key: str, *, app: str | int | None = None, window_id: int | None = None, repeat: int = 1
    ) -> None:
        super().key(key, app=app, window_id=window_id)
        self.answering = key != "cmd+v"

    def get(
        self, element_index: int, attribute: str = "AXValue", *, missing_ok: bool = False
    ) -> object:
        if not self.answering:
            raise MacOSError("The app did not answer", code=ErrorCode.AX_ERROR)
        return super().get(element_index, attribute, missing_ok=missing_ok)


def test_a_paste_the_app_never_answered_leaves_its_payload_for_the_app(clipboard) -> None:
    host = _StopsAnsweringOnPaste(clipboard)
    host.keyboard_focus.extend([7, 7, 7])
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)

    error = _failed(lambda: operations.paste(html="<b>pasted</b>", app="Demo", timeout=2.0))

    assert error.receipt.error["details"]["reason"] == "paste_not_seen"
    assert dict(error.receipt.error["details"]["pasteboard"]) == {
        "restored": False, "reason": "paste_still_pending",
    }
    assert "public.html" in clipboard.types()


class _StopsAnsweringAfterPasting(_PasteHost):
    """A form whose app shows the paste once, then stops answering
    accessibility before its text could be seen holding still."""

    def __init__(self, board: object) -> None:
        super().__init__(board)
        self.reads_left: int | None = None

    def key(
        self, key: str, *, app: str | int | None = None, window_id: int | None = None, repeat: int = 1
    ) -> None:
        super().key(key, app=app, window_id=window_id)
        if key == "cmd+v":
            self.value, self.reads_left = "pasted", 1

    def get(
        self, element_index: int, attribute: str = "AXValue", *, missing_ok: bool = False
    ) -> object:
        if self.reads_left is not None:
            if self.reads_left == 0:
                raise MacOSError("The app did not answer", code=ErrorCode.AX_ERROR)
            self.reads_left -= 1
        return super().get(element_index, attribute, missing_ok=missing_ok)


def test_a_paste_the_app_showed_puts_the_clipboard_back_though_it_stopped_answering(clipboard) -> None:
    host = _StopsAnsweringAfterPasting(clipboard)
    host.keyboard_focus.extend([7, 7, 7])
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)

    error = _failed(lambda: operations.paste(html="<b>pasted</b>", app="Demo", timeout=2.0))

    assert error.receipt.error["details"]["reason"] == "paste_not_seen"
    assert error.receipt.error["details"]["pasteboard"]["restored"] is True
    assert clipboard.stringForType_("public.utf8-plain-text") == "the user's clipboard"


class _ChatHost(_PasteHost):
    """A chat whose message box stays empty when files are pasted, and whose
    window shows ``attached`` more buttons and images for them."""

    def __init__(self, board: object, attached: int) -> None:
        super().__init__(board)
        self.pieces, self.attached = 12, attached

    def _pieces(self, pid: int, window_id: int | None) -> int:
        return self.pieces

    def key(
        self, key: str, *, app: str | int | None = None, window_id: int | None = None, repeat: int = 1
    ) -> None:
        super().key(key, app=app, window_id=window_id)
        self.pieces += self.attached


def test_pasted_files_are_done_once_the_window_shows_them_beside_an_unchanged_box(clipboard, tmp_path) -> None:
    """Pasting photos into a chat waited out its whole 90 seconds and then failed, with every photo attached."""
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"jpeg")
    host = _ChatHost(clipboard, attached=3)
    host.keyboard_focus.extend([7, 7, 7])
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)

    receipt = operations.paste(files=[photo], app="Demo", timeout=90.0)

    assert receipt.observed["input"]["pasteboard"]["restored"] is True
    assert sum(clock.sleeps) < 2
    assert clipboard.stringForType_("public.utf8-plain-text") == "the user's clipboard"


def test_pasted_files_no_window_shows_fail_and_name_the_picker(clipboard, tmp_path) -> None:
    letter = tmp_path / "letter.pdf"
    letter.write_bytes(b"pdf")
    host = _ChatHost(clipboard, attached=0)
    host.keyboard_focus.extend([7, 7, 7])
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)

    error = _failed(lambda: operations.paste(files=[letter], app="Demo", timeout=2.0))

    assert error.receipt.error["details"]["reason"] == "paste_not_seen"
    assert "choose_files" in error.receipt.error["message"]
    assert clipboard.stringForType_("public.utf8-plain-text") == "the user's clipboard"


_HOLD_PASTEBOARD = (
    "import fcntl, os, sys\n"
    "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
    "fcntl.flock(fd, fcntl.LOCK_EX)\n"
    "print('held', flush=True)\n"
    "sys.stdin.read()\n"
)


def test_a_paste_waits_for_another_runs_paste_and_touches_nothing(clipboard, tmp_path) -> None:
    host = _PasteHost(clipboard)
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)
    host.keyboard_focus.extend([7, 7, 7])
    untouched = clipboard.changeCount()
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD_PASTEBOARD, str(tmp_path / "macos-harness-pasteboard.lock")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "held\n"

        error = _failed(lambda: operations.paste("pasted", app="Demo", timeout=0.2))
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=5)
        assert holder.stdout is not None
        holder.stdout.close()

    assert error.receipt.acted is Acted.NO
    assert error.receipt.error["details"]["reason"] == "pasteboard_busy"
    assert clipboard.changeCount() == untouched
    assert clipboard.stringForType_("public.utf8-plain-text") == "the user's clipboard"
    assert ("cmd+v", 41) not in host.key_calls


class _AnotherCopyTakesFiles(FakeHost):
    def _open_documents(self, pid: int, documents: Sequence[Path], *, timeout: float) -> int:
        del documents, timeout
        return pid + 1

    def _window_documents(self, pid: int) -> list[str]:
        del pid
        return []


def test_open_files_fails_when_another_copy_of_the_app_took_them(tmp_path) -> None:
    host = _AnotherCopyTakesFiles()
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)
    document = tmp_path / "note.txt"
    document.write_text("note")

    error = _failed(lambda: operations.open_files([document], app="Demo", timeout=1.0))

    assert error.receipt.acted is Acted.YES
    assert error.receipt.error["details"]["reason"] == "another_copy_took_files"
    assert error.receipt.error["details"]["took"] == 42


def _secure_input_elsewhere(operation: str) -> MacOSError:
    return MacOSError(
        f"{operation} refuses to send text while 1Password holds secure keyboard entry",
        code=ErrorCode.UNSUPPORTED_OP,
        details={"reason": "secure_input_elsewhere", "operation": operation, "pid": 41,
                 "holder_pid": 77, "holder": "1Password"},
    )


@pytest.mark.parametrize("dry_run", [False, True], ids=["run", "dry-run"])
def test_type_under_secure_input_elsewhere_sends_nothing_and_frees_its_token(dry_run: bool) -> None:
    host, operations = _ops()
    host.secret_refusal = _secure_input_elsewhere("type")

    error = _failed(lambda: operations.type("hunter2", app="Demo", once="t", dry_run=dry_run))

    assert error.code == ErrorCode.UNSUPPORTED_OP
    assert error.receipt.acted is Acted.NO
    assert error.receipt.error["details"]["reason"] == "secure_input_elsewhere"
    assert host.secret_checks == [(41, "type")]
    assert host.type_calls == []
    with pytest.raises(MacOSError, match="Unknown once token 't'"):
        operations.recall("t")


def test_type_refused_by_the_typing_itself_is_acted_no_and_frees_its_token() -> None:
    """Secure entry that starts after prepare stops `MacOS.type` before
    any key; the receipt says nothing was sent."""
    host, operations = _ops()
    host.type_error = _secure_input_elsewhere("type")

    error = _failed(lambda: operations.type("hunter2", app="Demo", once="t"))

    assert error.receipt.acted is Acted.NO
    assert error.receipt.changed is False
    with pytest.raises(MacOSError, match="Unknown once token 't'"):
        operations.recall("t")


def _secure_input_in_app(operation: str) -> MacOSError:
    return MacOSError(
        f"{operation} refuses to send text while the app it targets holds secure keyboard entry",
        code=ErrorCode.UNSUPPORTED_OP,
        details={"reason": "secure_input_in_app", "operation": operation, "pid": 41,
                 "holder_pid": 41},
    )


@pytest.mark.parametrize("refused_from", [0, 1], ids=["prepare", "dispatch"])
def test_key_under_secure_input_sends_nothing_and_frees_its_token(refused_from: int) -> None:
    host, operations = _ops()
    host.secret_refusal = _secure_input_in_app("key")
    host.secret_refused_from = refused_from

    error = _failed(lambda: operations.key("cmd+v", app="Demo", once="k"))

    assert error.code == ErrorCode.UNSUPPORTED_OP
    assert error.receipt.acted is Acted.NO
    assert error.receipt.error["details"]["reason"] == "secure_input_in_app"
    assert host.secret_checks == [(41, "key")] * (refused_from + 1)
    assert host.key_calls == []
    with pytest.raises(MacOSError, match="Unknown once token 'k'"):
        operations.recall("k")


def test_type_refused_because_the_app_itself_holds_secure_input_is_acted_no() -> None:
    host, operations = _ops()
    host.type_error = _secure_input_in_app("type")

    error = _failed(lambda: operations.type("dummy", app="Demo", once="t"))

    assert error.receipt.acted is Acted.NO
    assert error.receipt.error["details"]["reason"] == "secure_input_in_app"
    with pytest.raises(MacOSError, match="Unknown once token 't'"):
        operations.recall("t")


@pytest.mark.parametrize("refused_from", [0, 1], ids=["prepare", "dispatch"])
def test_fill_refused_by_a_secret_keeper_never_focuses_the_field(refused_from: int) -> None:
    host, operations = _form_ops()
    host.secret_refusal = MacOSError(
        "fill refuses to send text to com.1password.1password",
        code=ErrorCode.UNSUPPORTED_OP,
        details={"reason": "secret_keeper_app", "operation": "fill", "pid": 41,
                 "bundle_id": "com.1password.1password"},
    )
    host.secret_refused_from = refused_from

    error = _failed(lambda: operations.fill("replacement", app="Demo", once="f"))

    assert error.receipt.acted is Acted.NO
    assert error.receipt.error["details"]["reason"] == "secret_keeper_app"
    assert host.secret_checks == [(41, "fill")] * (refused_from + 1)
    assert host.focused is False
    assert host.value == "doubleclick.net"
    with pytest.raises(MacOSError, match="Unknown once token 'f'"):
        operations.recall("f")


class _SecureInputOnAtTyping(FormHost):
    """A form whose typing is refused once fill has focused the field and
    selected its text: secure entry turned on in another app between."""

    def type(self, text: str, *, app: str | int | None = None, window_id: int | None = None) -> None:
        raise _secure_input_elsewhere("type")


def test_fill_refused_at_typing_after_selecting_the_text_keeps_its_token() -> None:
    host = _SecureInputOnAtTyping()
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)

    error = _failed(lambda: operations.fill("replacement", app="Demo", once="f"))

    assert error.code == ErrorCode.UNSUPPORTED_OP
    assert error.receipt.acted is Acted.YES
    assert error.receipt.error["details"]["reason"] == "secure_input_elsewhere"
    assert error.receipt.error["details"]["stage"] == "typing"
    assert (host.focused, host.value) == (True, "doubleclick.net")
    assert _failed(lambda: operations.fill("replacement", app="Demo", once="f")).receipt.replayed


@pytest.mark.parametrize("refused_from", [0, 1], ids=["prepare", "dispatch"])
def test_paste_under_secure_input_elsewhere_never_touches_the_clipboard(
    clipboard, refused_from: int,
) -> None:
    host = _PasteHost(clipboard)
    host.keyboard_focus.extend([7, 7, 7])
    host.secret_refusal = _secure_input_elsewhere("paste")
    host.secret_refused_from = refused_from
    clock = _SleepClock()
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)
    untouched = clipboard.changeCount()

    error = _failed(lambda: operations.paste("pasted", app="Demo", once="p"))

    assert error.receipt.acted is Acted.NO
    assert error.receipt.error["details"]["reason"] == "secure_input_elsewhere"
    assert host.secret_checks == [(41, "paste")] * (refused_from + 1)
    assert host.key_calls == []
    assert clipboard.changeCount() == untouched
    assert clipboard.stringForType_("public.utf8-plain-text") == "the user's clipboard"
    with pytest.raises(MacOSError, match="Unknown once token 'p'"):
        operations.recall("p")


def test_unfocused_fill_fails_fast_within_three_focus_checks() -> None:
    """An app behind others ignores AXFocused; fill fails in <=0.15s (3 checks) instead of 5.0s."""
    clock = _SleepClock()
    host = FormHost()
    host.focusable = False

    def set_without_focus(index: int, value: object, attribute: str = "AXValue") -> None:
        if attribute == "AXFocused":
            return
        FormHost.set(host, index, value, attribute)

    host.set = set_without_focus  # type: ignore[method-assign]
    host._frontmost_app = lambda: {"name": "Other", "pid": 999}  # type: ignore[method-assign]
    focus_reads = 0
    orig_get = host.get

    def counted_get(index: int, attribute: str = "AXValue", *, missing_ok: bool = False) -> object:
        nonlocal focus_reads
        if attribute == "AXFocused":
            focus_reads += 1
            return False
        return orig_get(index, attribute, missing_ok=missing_ok)

    host.get = counted_get  # type: ignore[method-assign]
    operations = Operations(host, _monotonic=clock.monotonic, _sleep=clock.sleep)

    error = _failed(lambda: operations.fill("replacement", app="Demo", timeout=5.0, interval=0.05))

    assert error.code == ErrorCode.TIMEOUT
    assert error.details["stage"] == "field focus"
    assert error.details["reason"] == "nothing_typed"
    assert focus_reads == 3
    assert error.receipt.duration_s <= 0.15


def test_set_fails_fast_when_axvalue_never_moves_from_initial_reading() -> None:
    """WebKit accepts AXValue with kAXErrorSuccess and keeps its old text; set stops at 0.25s instead of 5.0s."""
    clock = _SleepClock()
    host, operations = _ops(monotonic=clock.monotonic, sleep=clock.sleep)
    host.get_results.extend(["old"] * 20)

    error = _failed(lambda: operations.set("new", app="Demo", text="Field", timeout=5.0, interval=0.05))

    assert error.receipt.acted is Acted.YES
    assert error.receipt.changed is False
    assert error.receipt.duration_s == pytest.approx(0.25)
    assert host.set_calls == 1
