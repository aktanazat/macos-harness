"""One warm process that runs one agent's typed calls on one app, in order.

`service.Service` starts these and keeps one loaded ahead of need. A call comes
as a JSON line on stdin and its reply goes back as one on stdout, so a call that
hangs holds up only its own agent and app, and cancelling it ends only this
process. What an agent built up outlives the process: ids on disk
(`state.Memory`), the window's look before its last input in the service
(`client.HeldPictures`).

After a call that sends input the reply says what changed in the app, so the
agent need not spend another turn looking.
"""

from __future__ import annotations

import contextlib
import json
import os
import plistlib
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Protocol, runtime_checkable

from . import client
from ._ax_changes import AppChanges
from .errors import ErrorCode, MacOSError
from .macos import MacOS, ServicePictures, _safe_start_us
from .maps import Arrival, Guide, Look
from .receipts import (
    OperationError,
    Receipt,
    equals,
    gone,
    present,
)
from .routes import _area, _Recorder
from .state import AppState, Line, Memory, project
from .steps import change_text, picker_hint
from .tools import BY_VERB, EVERYTHING, SELECTORS
from .watch import RouteWatch, locate

# The fields a route finds a control by, in the order mac.state labels it.
NAMES = ("title", "description", "identifier")
DATA = {
    "find_files": {"query", "name", "kind", "content", "onlyin", "limit", "timeout"},
    "file_info": {"path"},
    "shortcuts": set(),
    "read_defaults": {"domain", "key", "current_host"},
    "query_sqlite": {"path", "sql", "params", "immutable"},
    "wait_file": {"path", "contains", "since", "timeout"},
}
ACTION_STEP_OPS = {"press", "click", "type", "key", "set", "menu", "paste", "open_files", "choose_files", "expect"}
STEP_OPS = ACTION_STEP_OPS | {"goto", "state"}
SCRIPTABLE = "This app is scriptable: prefer one mac_script to a series of clicks"
# An input's first visible effect came within 62 ms in 360 trials (`ops`), and a
# sheet or view that animates in follows within a quarter second. An app that
# then keeps changing, as a playing video does, is read after a second.
_FIRST_CHANGE = 0.25
_QUIET = 0.035
_BUSY = 1.0
# A line as `state` writes it: its id, role and label, its value, its flags.
_VALUE = re.compile(r'^([~+]? *\[(\d+)\] \S+(?: "(?:[^"\\]|\\.)*")?(?: placeholder| =)? )?("(?:[^"\\]|\\.)*")(.*)$')
# A reply to an action quotes this much of a long text, and all of any part that
# changed; `mac_state` always reads the whole.
_QUOTED = 200
_AROUND = 40
_SHOWN = re.compile(r"^[~+]?( *\[(\d+)\] .*)$", re.MULTILINE)


@dataclass
class Recording:
    name: str
    context: contextlib.AbstractContextManager[_Recorder]
    recorder: _Recorder
    steps: int = 0

    def drop(self, reason: MacOSError) -> None:
        self.context.__exit__(type(reason), reason, reason.__traceback__)


@dataclass
class Watching:
    name: str
    handle: RouteWatch


@dataclass
class Session:
    macs: dict[str, MacOS] = field(default_factory=dict)
    scriptable: dict[tuple[MacOS, str | int], bool] = field(default_factory=dict)
    recordings: dict[str, Recording] = field(default_factory=dict)
    watches: dict[str, Watching] = field(default_factory=dict)
    # Each agent's own MacOS, with the bundle id of an app whose saved flows it was told of.
    told: set[tuple[MacOS, str]] = field(default_factory=set)
    guides: dict[tuple[MacOS, int], Guide] = field(default_factory=dict)
    # Persistent AXObservers keyed by (pid, start_us) so actions avoid 28 Mach IPCs of observer setup/teardown per call.
    observers: dict[tuple[int, int], AppChanges] = field(default_factory=dict)
    # Whether each call is a session of its own, which only an agent's saved last look outlives.
    single: bool = False

    def holding(self) -> bool:
        # A recording lives in this process until mac_route save or cancel,
        # and a watch saves its route only at mac_route stop.
        return bool(self.recordings or self.watches)


def arguments(values: dict[str, object], allowed: set[str]) -> dict[str, object]:
    unknown = values.keys() - allowed
    if unknown:
        raise MacOSError(
            f"Unknown arguments: {', '.join(sorted(unknown))}. It takes {', '.join(sorted(allowed))}",
            code=ErrorCode.BAD_REQUEST,
        )
    return {key: value for key, value in values.items() if value is not None}


def postcondition(expect: dict[str, object], timeout: object = None):
    state = expect.get("state")
    allowed = SELECTORS | {"state"}
    if state == "equals":
        allowed |= {"value", "attribute"}
    values = arguments(expect, allowed)
    values.pop("state", None)
    if timeout is not None:
        values["timeout"] = timeout
    if state == "present":
        return present(**values)
    if state == "gone":
        return gone(**values)
    if state == "equals":
        if "value" not in values:
            raise MacOSError("An equals expectation requires value", code=ErrorCode.BAD_REQUEST)
        return equals(**values)
    raise MacOSError(f"Unknown expectation state: {state!r}", code=ErrorCode.BAD_REQUEST)


def condition(mac: MacOS, expect: object, what: str, timeout: object = None) -> object:
    """A route's condition: a role and one label, exact, or with its numbers
    free to change (``loose``), a part of it (``contains``), or inside a named
    control (``within``)."""
    if not isinstance(expect, dict):
        raise MacOSError(f"{what} is required", code=ErrorCode.BAD_REQUEST)
    values = arguments(expect, {
        "state", "role", *NAMES, "placeholder", "loose", "contains", "within", "value", "attribute",
    })
    state = values.pop("state", None)
    if timeout is not None:
        values["timeout"] = timeout
    if state == "equals":
        return mac.route.equals(values.pop("value", None), **values)
    if state not in ("present", "gone"):
        raise MacOSError(f"Unknown expectation state: {state!r}", code=ErrorCode.BAD_REQUEST)
    return getattr(mac.route, state)(**values)


def annotated(exc: MacOSError, note: str) -> MacOSError:
    message = f"{str(exc).rstrip('.')}. {note}"
    if isinstance(exc, OperationError):
        return OperationError(message, receipt=exc.receipt, code=exc.code, details=exc.details)
    return MacOSError(message, code=exc.code, details=exc.details)


def scriptable(path: object) -> bool:
    if not isinstance(path, str):
        return False
    try:
        with Path(path, "Contents", "Info.plist").open("rb") as source:
            info = plistlib.load(source)
    except (OSError, ValueError):
        return False
    return isinstance(info, dict) and (
        str(info.get("NSAppleScriptEnabled")).lower() in ("1", "true", "yes")
        or bool(info.get("OSAScriptingDefinition"))
    )


class Unpicked(MacOSError):
    """An id refused before anything was sent."""


def held(mac: MacOS, app: str | int, state_id: object, window_id: object = None, states: dict | None = None):
    states = {} if states is None else states
    if window_id not in states:
        states.clear()
        states[window_id] = mac.state(app, window_id=window_id)
    try:
        return states[window_id][state_id]
    except KeyError as exc:
        raise Unpicked(exc.args[0], code=ErrorCode.ELEMENT_UNKNOWN, details={"window_id": window_id}) from None
    except MacOSError as exc:
        if exc.code != ErrorCode.ELEMENT_UNKNOWN.value:
            raise
        raise Unpicked(str(exc), code=exc.code, details={**exc.details, "window_id": window_id}) from None


def repick(before: AppState | MacOSError) -> str | None:
    """The window as this agent has not yet seen it, printed with an id it
    refused, so it picks again from this reply rather than reading again."""
    if not isinstance(before, AppState):
        return None
    return f"Nothing was sent. The window now; pick again from it:\n{before.text}"


@runtime_checkable
class _DirectAXReader(Protocol):
    _elements: dict[int, object]

    def _is_ax_element(self, value: object) -> bool: ...
    def _element_window_id(self, element: object) -> int | None: ...
    def _copy_attributes(
        self, element: object, attributes: Sequence[str], *, checked: bool = False,
    ) -> Mapping[str, object]: ...


@runtime_checkable
class _ScrollBar(Protocol):
    value: float

    def set_value(self, value: float) -> None: ...


def _direct_still(mac: object, state_id: int, window_id: object, start: AppState, element: object) -> object | None:
    """Verify a held `AXUIElementRef`'s direct identity attributes in <1ms when
    its `window_id` still exists, skipping a full-window `mac.state()` walk."""
    target_window = window_id if window_id is not None else start.window_id
    if target_window is None:
        return None
    mark = start.marks.get(state_id, "")
    if not (mark == "!" or mark.startswith("!~")):
        return None
    initial = start._matches.get(state_id)
    if (
        initial is None
        or not (initial.get("title") or initial.get("description") or initial.get("identifier"))
        or not isinstance(mac, _DirectAXReader)
        or not mac._is_ax_element(element)
    ):
        return None
    try:
        if mac._element_window_id(element) != target_window:
            return None
        attrs = mac._copy_attributes(element, ("AXRole", "AXTitle", "AXDescription", "AXIdentifier", "AXEnabled"))
    except MacOSError:
        return None
    failures = attrs.failures if hasattr(attrs, "failures") else ()
    if "AXRole" in failures or attrs.get("AXRole") != initial.get("role") or attrs.get("AXEnabled") is False:
        return None
    for ax_key, match_key in (("AXTitle", "title"), ("AXDescription", "description"), ("AXIdentifier", "identifier")):
        if ax_key in failures or (attrs.get(ax_key) or None) != (initial.get(match_key) or None):
            return None
    if initial.get("element_index") is not None:
        mac._elements.setdefault(int(initial["element_index"]), element)
    return initial


def still(
    mac: MacOS, app: str | int, state_id: int, window_id: object, start: AppState, element: object,
    seen: Callable[[AppState], None] = lambda _state: None,
) -> object:
    """The control a batch's step names, on that step's turn: by a direct <1ms
    attribute check on `element` when its window still exists, else by a full
    `mac.state` walk."""
    fast = _direct_still(mac, state_id, window_id, start, element)
    if fast is not None:
        return fast
    now = mac.state(app, window_id=window_id)
    seen(now)
    try:
        return now[state_id]
    except (KeyError, MacOSError) as exc:
        match = now.stands(state_id, start) if state_id in now else None
        if match is not None and mac._element(match) == element:
            return match
        if isinstance(exc, KeyError):
            raise MacOSError(exc.args[0], code=ErrorCode.ELEMENT_UNKNOWN) from None
        raise


def labelled(
    mac: MacOS, app: str | int, values: dict[str, object], seen: Callable[[AppState], None] = lambda _state: None,
) -> object:
    """The one control whose label is ``title``, found in the text `mac_state`
    prints, so any label an agent reads there is one it can give. Two that
    share it, or a window that did not read whole, are refused."""
    label, role, window_id = str(values.pop("title")), values.pop("role", None), values.pop("window_id", None)
    end = time.monotonic() + float(values.get("timeout") or 5.0)
    while True:
        state = mac.state(app, window_id=window_id)
        found = state.labelled(label, role)
        if len(found) > 1:
            # Printed, so that the id the agent picks from it is one it has seen.
            shown = mac.state(app, window_id=window_id, query=label).text
            raise MacOSError(
                f"{len(found)} controls are labelled {label!r}; press the state_id of the one you mean.\n{shown}",
                code=ErrorCode.BAD_REQUEST,
            )
        if found and state.complete:
            seen(state)
            return state._matches[found[0]]
        if time.monotonic() >= end:
            raise MacOSError(
                f"Part of the window did not read, so {label!r} may not be the only one" if found else
                f"No control in this window is labelled exactly {label!r}; text finds one by a part of its label",
                code=ErrorCode.TIMEOUT,
            )
        time.sleep(0.1)


def by_label(values: dict[str, object]) -> bool:
    return "title" in values and not {"element", "text", "identifier", "description"} & values.keys()


def targeted(mac: MacOS, app: str | int, values: dict[str, object], states: dict) -> None:
    state_id = values.pop("state_id", None)
    if state_id is not None:
        # The control found is the scope, and names its own window.
        values["element"] = held(mac, app, state_id, values.pop("window_id", None), states)
    elif by_label(values):
        values["element"] = labelled(mac, app, values)


def _validate_step(index: int, step: object) -> tuple[str, dict[str, object], object]:
    """Validate one `mac_steps` step dictionary before any step runs."""
    op = step.get("op") if isinstance(step, dict) else None
    if op not in STEP_OPS:
        raise MacOSError(
            f"steps[{index}] needs op, one of {', '.join(sorted(STEP_OPS))}", code=ErrorCode.BAD_REQUEST
        )
    expect = step.get("expect")
    if op == "expect":
        if expect is None:
            raise MacOSError(f"steps[{index}] is an expect step with no expect", code=ErrorCode.BAD_REQUEST)
        unknown = set(step) - {"op", "expect"}
        if unknown:
            raise MacOSError(
                f"steps[{index}] expect takes no {', '.join(sorted(unknown))}", code=ErrorCode.BAD_REQUEST
            )
        postcondition(expect)
        return op, {}, expect
    if op in ("goto", "state") and expect is not None:
        raise MacOSError(f"steps[{index}] {op} takes no expect", code=ErrorCode.BAD_REQUEST)
    allowed = (BY_VERB[op].arguments - {"after"}) if op == "goto" else (BY_VERB[op].arguments if op in BY_VERB else set())
    args = arguments({key: value for key, value in step.items() if key not in ("op", "expect")}, allowed)
    if op == "goto" and "screen" not in args:
        raise MacOSError(f"steps[{index}] goto needs screen", code=ErrorCode.BAD_REQUEST)
    if op == "set" and "value" not in args:
        raise MacOSError(f"steps[{index}] sets no value; nothing was sent", code=ErrorCode.BAD_REQUEST)
    if expect is not None:
        postcondition(expect)
    return op, args, expect


_INITIAL_STATE: AppState | None = None


def steps(
    mac: MacOS, app: str | int, values: dict[str, object], looks: dict[int, AppState],
) -> dict[str, object]:
    """Send a batch; ``looks`` gets the window as each step that names a
    control found it."""
    calls = []
    fills: set[int] = set()
    states: dict = {}
    if _INITIAL_STATE is not None:
        states[None] = _INITIAL_STATE
        if _INITIAL_STATE.window_id is not None:
            states[_INITIAL_STATE.window_id] = _INITIAL_STATE
    for index, step in enumerate(values["steps"]):
        op, args, expect = _validate_step(index, step)
        if op not in ACTION_STEP_OPS:
            raise MacOSError(
                f"steps[{index}] ({op}) runs through worker.batch", code=ErrorCode.BAD_REQUEST
            )
        if op == "expect":
            calls.append({"op": "expect", "condition": postcondition(expect)})
            continue
        state_id = args.pop("state_id", None)
        if state_id is not None:
            window_id = args.pop("window_id", None)
            match = held(mac, app, state_id, window_id, states)
            if index == 0:
                looks.setdefault(0, states[window_id])
            args["element"] = partial(
                still, mac, app, state_id, window_id, states[window_id], mac._element(match),
                partial(looks.__setitem__, index),
            )
        elif by_label(args):
            args["element"] = partial(labelled, mac, app, args.copy(), partial(looks.__setitem__, index))
            for name in ("title", "role", "window_id"):
                args.pop(name, None)
        if expect is not None:
            args["postcondition"] = postcondition(expect)
        if op == "set":
            # A form's fields in one call, each read back as `act` sets one.
            value = args.pop("value")
            op, key = {bool: ("toggle", "desired"), str: ("fill", "value")}.get(type(value), ("set", "value"))
            if op == "fill" and "\n" in value:
                op = "set"
            if op == "fill":
                fills.add(index)
            args[key] = value
        calls.append({"op": "menu_search" if op == "menu" else op, **args})
    result = mac.do.steps(calls, app=app)
    payload = result.to_json()
    summary = str(result)
    receipts = payload.get("receipts") or ()
    if any(idx < len(receipts) and isinstance(receipts[idx], Mapping) and receipts[idx].get("op") == "set" for idx in fills):
        summary = f"{_UNFOCUSED} {summary}"
    return {"steps": payload, "summary": summary}


def plain(value: object) -> object:
    # Plist dates and bytes and SQLite blobs reach JSON as text.
    return json.loads(json.dumps(value, default=str))


def data(mac: MacOS, values: dict[str, object]) -> dict[str, object]:
    action = values.pop("action", None)
    if action not in DATA:
        raise MacOSError(f"action is one of {', '.join(DATA)}", code=ErrorCode.BAD_REQUEST)
    return {"data": plain(getattr(mac.data, action)(**arguments(values, DATA[action])))}


def lasting(mac: MacOS, app: str | int, values: dict[str, object]) -> dict[str, object]:
    """How a route finds this call's control again, by the steadiest name it has."""
    state_id = values.pop("state_id", None)
    element = values.pop("element", None)
    window_id = values.pop("window_id", None)
    if state_id is not None:
        element = held(mac, app, state_id, window_id)
    elif element is None:
        chosen = {key: values.pop(key) for key in SELECTORS & values.keys()}
        element = labelled(mac, app, {**chosen, "window_id": window_id, "timeout": 0.001}) if by_label(chosen) else mac.ax.wait(app=app, window_id=window_id, timeout=0.0, **chosen)
    pid = int(mac.status(app)["app"]["pid"])
    found = locate(mac, pid, mac._element(element))
    if found is None:
        raise MacOSError(
            "Nothing names this control alone, nor its place inside a named one, so a route could not find it "
            "again; nothing was sent and the recording stays open",
            code=ErrorCode.ELEMENT_UNKNOWN,
        )
    return found.keywords()


# The recorder's verb for each tool a recording can hold.
RECORDED = {"press": "press", "click": "click", "key": "key", "type": "type", "set": "set", "menu": "menu_search"}


def record(
    mac: MacOS, recording: Recording, app: str | int, verb: str, values: dict[str, object], expect: object,
) -> dict[str, object]:
    """Send one action and save it as the recording's next step."""
    if verb not in RECORDED or set(values) & {"x", "y", "button", "clicks", "modifiers", "repeat"}:
        raise MacOSError(
            f"The recording {recording.name} holds mac_press, mac_click by id or label, mac_key, mac_type, "
            "mac_set and mac_menu, so this was not sent; save or cancel the recording first",
            code=ErrorCode.BAD_REQUEST,
        )
    if expect is None and verb not in ("type", "set"):
        raise MacOSError(
            "A recorded step needs expect, which replay checks after it; nothing was sent and "
            "the recording stays open",
            code=ErrorCode.BAD_REQUEST,
        )
    timeout = values.pop("timeout", None)
    try:
        checked = {} if expect is None else {"postcondition": condition(mac, expect, "expect", timeout)}
    except MacOSError as exc:
        raise annotated(exc, "Nothing was sent and the recording stays open") from None
    parameter = values.pop("parameter", None)
    if parameter is not None:
        values.pop("text" if verb == "type" else "value", None)
        checked["parameter"] = parameter
    if verb in ("press", "click", "set"):
        call = [values.pop("value")] if "value" in values else []
        checked.update(lasting(mac, app, values))
    else:
        call = [values.pop(name) for name in ("key", "text") if name in values]
        values.pop("window_id", None)
    receipt = getattr(recording.recorder, RECORDED[verb])(*call, **values, **checked)
    recording.steps += 1
    return {
        "receipt": receipt.to_json(),
        "summary": f"{receipt}; saved as step {recording.steps} of {recording.name}",
    }


def route(
    session: Session, mac: MacOS, agent_id: str, app: str | int, values: dict[str, object]
) -> dict[str, object]:
    action = values.get("action")
    watching = session.watches.get(agent_id)
    if action == "stop":
        if watching is None:
            raise MacOSError("No watch is open for this app; mac_route watch starts one", code=ErrorCode.BAD_REQUEST)
        del session.watches[agent_id]
        return {"watch": watching.handle.stop().to_json()}
    if watching is not None and action != "list":
        raise MacOSError(
            f"The person is doing {watching.name} by hand; mac_route stop ends the watch first",
            code=ErrorCode.BAD_REQUEST,
        )
    recording = session.recordings.get(agent_id)
    if action in ("save", "cancel"):
        if recording is None:
            raise MacOSError(
                "No recording is open for this app; mac_route record starts one",
                code=ErrorCode.BAD_REQUEST,
            )
        del session.recordings[agent_id]
        if action == "cancel":
            recording.drop(MacOSError("Cancelled", code=ErrorCode.BAD_REQUEST))
            return {"cancelled": recording.name}
        try:
            recording.context.__exit__(None, None, None)
        except MacOSError as exc:
            raise annotated(exc, f"{recording.name} was not saved, and its recording is closed") from exc
        return {"saved": recording.name, "steps": recording.steps}
    if recording is not None and action != "list":
        raise MacOSError(
            f"The recording {recording.name} is open; save or cancel it first",
            code=ErrorCode.BAD_REQUEST,
        )
    bundle = mac.status(app)["app"]["bundle_id"]
    if not isinstance(bundle, str):
        raise MacOSError("This app has no bundle identifier, so it keeps no routes", code=ErrorCode.BAD_REQUEST)
    name = values.get("name")
    if action == "list":
        return {"routes": mac.route.list(app=bundle)}
    if action == "run":
        result = mac.route.run(name, app=bundle, timeout=values.get("timeout"), inputs=values.get("inputs"))
        steps = next((flow.get("steps", ()) for flow in mac.route.list(app=bundle) if flow["name"] == name), ())
        reply: dict[str, object] = {
            "run": result.to_json(),
            "path": list(steps),
            "steps": [str(receipt) for receipt in result.steps_run],
        }
        if result.handoff is not None:
            reply["prompt"] = result.handoff.to_prompt()
        return reply
    if action == "watch":
        handle = mac.route.watch(
            name, app=bundle, entry=condition(mac, values.get("entry"), "entry"),
            goal=condition(mac, values.get("goal"), "goal"), timeout=values.get("timeout"),
        )
        session.watches[agent_id] = Watching(name, handle)
        threading.Thread(target=handle.wait, daemon=True).start()
        return {"watching": name, "app": bundle}
    if action == "record":
        context = mac.route.record(
            name, app=bundle, entry=condition(mac, values.get("entry"), "entry"),
            goal=condition(mac, values.get("goal"), "goal"), timeout=values.get("timeout"), inputs=values.get("inputs"),
        )
        try:
            recorder = context.__enter__()
        except MacOSError as exc:
            raise annotated(exc, "No recording started") from exc
        session.recordings[agent_id] = Recording(name, context, recorder)
        return {"recording": name, "app": bundle}
    raise MacOSError(f"Unknown route action: {action!r}", code=ErrorCode.BAD_REQUEST)


def run(session: Session, request: dict[str, object]) -> dict[str, object]:
    """Run one call; the reply's ``text`` is what the agent reads."""
    verb = request["verb"]
    tool = BY_VERB.get(verb)
    if tool is None:
        raise MacOSError(f"Unknown operation: {verb!r}", code=ErrorCode.BAD_REQUEST)
    app = request.get("app")
    if app is None and tool.app != "none":
        raise MacOSError("An explicit target app is required", code=ErrorCode.BAD_REQUEST)
    if tool.app == "screen" and app == EVERYTHING:
        app = None
    if isinstance(app, str) and app.isascii() and app.isdecimal():
        app = int(app)
    values = arguments(request.get("args") or {}, tool.arguments)
    if missing := [name for name in tool.required if name not in values]:
        raise MacOSError(f"{verb} needs {', '.join(missing)}", code=ErrorCode.BAD_REQUEST)
    if verb in ("steps", "goto"):
        values["after"] = request.get("after")
    agent_id = request["agent_id"]
    mac = session.macs.get(agent_id)
    if mac is None:
        mac = session.macs[agent_id] = MacOS(agent_id=agent_id)
        mac.before_input_store = ServicePictures()
    if isinstance(app, str) and verb in ON_ONE_PROCESS:
        # Found by name, an app is looked for among every running one, 15 ms
        # each time; an action asked for it five or six times.
        app = int(mac.status(app)["app"]["pid"])
    if verb == "route":
        reply = shown_route(route(session, mac, agent_id, app, values))
        if "run" in reply and not reply["failed"]:
            # Where the replay ended is what the agent came for.
            state = look(mac, app, None)
            reply["text"] += f"\n{state if isinstance(state, MacOSError) else state.text}"
        return reply
    sends = tool.acts or verb in ("steps", "script", "shortcut", "goto", "tour")
    if sends and agent_id in session.watches:
        raise MacOSError(
            f"The person is doing {session.watches[agent_id].name} by hand in this app; "
            "mac_route stop ends the watch first",
            code=ErrorCode.BAD_REQUEST,
        )
    if sends and agent_id in session.recordings:
        if not tool.acts:
            raise MacOSError(
                f"A recording takes one action per call; close the recording before {verb}",
                code=ErrorCode.BAD_REQUEST,
            )
        recording = session.recordings[agent_id]
        try:
            return observed(
                mac, app, values.get("window_id"), request.get("after") or "changes",
                lambda _states: record(mac, recording, app, verb, values, request.get("expect")),
                session=session,
            )
        except MacOSError as exc:
            if recording.recorder.failed:
                # A step that was sent and did not hold leaves nothing worth saving.
                del session.recordings[agent_id]
                recording.drop(exc)
                raise annotated(
                    exc, f"The recording {recording.name} ended without saving; mac_route record starts it again"
                ) from exc
            raise
    if "parameter" in values:
        raise MacOSError("parameter names an input while a route is recorded; no recording is open here",
                         code=ErrorCode.BAD_REQUEST)
    if tool.acts or verb == "wait":
        after = request.get("after") or "changes"
        return observed(
            mac, app, values.get("window_id"), after,
            lambda states: act(mac, app, verb, values, request.get("expect"), states),
            partial(learned, session, mac, app),
            session=session,
        )
    return READS[verb](session, mac, app, values)


def act(
    mac: MacOS, app: str | int, verb: str, values: dict[str, object], expect: object, states: dict,
) -> dict[str, object]:
    """Send one input, or wait, through `mac.do` where it has the verb."""
    if verb == "wait":
        condition = values.pop("for", None)
        if condition is None:
            changed = mac.wait_change(app, **values)
            return {"summary": f"changed after {changed['elapsed_ms'] / 1000:.2f}s", "wait": changed}
        receipt = mac.do.expect(replace(postcondition({**condition}, values.get("timeout")), app=app))
        return {"receipt": receipt.to_json(), "summary": f"{condition['state']} after {receipt.duration_s:.2f}s"}
    targeted(mac, app, values, states)
    do = getattr(mac.do, VERBS.get(verb, verb), None)
    if verb == "set":
        do = {bool: mac.do.toggle, str: mac.do.fill}.get(type(values["value"]), mac.do.set)
        if isinstance(values["value"], str) and "\n" in values["value"]:
            target = values.get("element")
            if target is None and not _role_is_text_area(values.get("role")) and hasattr(mac, "ax"):
                chosen = {key: values[key] for key in SELECTORS & values.keys()}
                if chosen:
                    target = mac.ax.wait(
                        app=app, window_id=values.get("window_id"),
                        timeout=float(values.get("timeout") or 5.0), **chosen,
                    )
            if _is_text_area(target) or _role_is_text_area(values.get("role")):
                # Lines go in as the area's value: typed, each would press Return, which sends in a chat.
                do = mac.do.set
                if values.get("element") is None and target is not None:
                    for key in (*SELECTORS, "window_id"):
                        values.pop(key, None)
                    values["element"] = target
        value = values.pop("value")
        if expect is not None:
            values["postcondition"] = postcondition(expect)
        try:
            return received(do(value, app=app, **values), checked=expect is not None)
        except MacOSError as exc:
            if do != mac.do.fill or exc.details.get("stage") != "field focus" or exc.details.get("reason") != "nothing_typed":
                raise
        # Fields of an app behind others often take no keyboard focus; agents
        # sent the same set again and again until its turns ran out.
        try:
            reply = received(mac.do.set(value, app=app, **values), checked=expect is not None)
        except MacOSError as exc:
            # WebKit takes the set and keeps its own text: the field is as it was.
            raise annotated(exc, _UNSETTABLE) from exc
        reply["summary"] = f"{_UNFOCUSED} {reply['summary']}"
        return reply
    if do is None:
        # A raw verb has no receipt; an expectation is then checked on its own.
        result = getattr(mac, verb)(app=app, **values)
        checked = f"; {mac.do.expect(replace(postcondition(expect), app=app))}" if expect is not None else ""
        return {"result": plain(result), "summary": f"{verb} sent{checked}"}
    if expect is not None:
        values["postcondition"] = postcondition(expect)
    return received(do(app=app, **values), checked=expect is not None)


def received(receipt: Receipt, *, checked: bool) -> dict[str, object]:
    """A finished input's reply. Unchecked, its receipt knows only that it
    was sent; what it did follows from the look after it."""
    summary = str(receipt) if checked else f"{receipt.op} sent in {receipt.duration_s:.2f}s"
    return {"receipt": receipt.to_json(), "summary": summary}


def _is_text_area(element: object) -> bool:
    return isinstance(element, Mapping) and element.get("role") == "AXTextArea"


def _role_is_text_area(role: object) -> bool:
    return isinstance(role, str) and role.casefold().replace(" ", "") in ("axtextarea", "textarea")


_UNSETTABLE = (
    "This field took no keyboard focus, so fill typed nothing, and setting its value through Accessibility did "
    "not take either. Typing into it needs the app in front"
)
_UNFOCUSED = (
    "This field took no keyboard focus, as fields of an app behind others often do, so its value was set "
    "through Accessibility instead, which some apps, native ones and web pages alike, never take into their own "
    "copy. Check that the app acts on the new text before relying on it; typing it needs the app in front."
)


# Verbs whose app stays the one process for the whole call. A tour starts the
# app again; launch, windows, script, sdef and route take one that may not run;
# see looks the app up once, and by its name warns of a second copy.
ON_ONE_PROCESS = frozenset(
    {tool.verb for tool in BY_VERB.values() if tool.acts} | {"wait", "state", "query", "menus", "steps", "goto"}
)


VERBS = {"menu": "menu_search"}


def _app_pid(mac: MacOS, app: str | int) -> int:
    """Resolve ``app`` to its pid without reparsing Info.plist when already a pid."""
    return app if isinstance(app, int) and not isinstance(app, bool) else int(mac.status(app)["app"]["pid"])


def observed(
    mac: MacOS, app: str | int, window_id: int | None, after: str,
    call: Callable[[dict], dict[str, object]],
    learn: Callable[[object, dict[str, object], object], None] = lambda _before, _reply, _after: None,
    *,
    session: Session | None = None,
) -> dict[str, object]:
    """Run ``call`` and add what changed in the app to its reply, or to the
    error it raises: a failed input may still have moved something. ``learn``
    is told of a finished one with the window before and after it."""
    if after == "none":
        reply = call({})
        return {**reply, "text": reply["summary"]}
    states: dict = {}
    before = look(mac, app, window_id)
    if isinstance(before, AppState):
        states[window_id] = before
    filming = Filming.of(mac, window_id, before) if after == "film" else None
    if filming is not None:
        filming.take("before")
    pid: int | None = None
    with contextlib.suppress(MacOSError):
        pid = _app_pid(mac, app)
    start_us = _safe_start_us(pid) if pid is not None else 0
    reused = False
    if session is not None and not session.single and pid is not None and start_us > 0:
        key = (pid, start_us)
        changes = session.observers.get(key)
        if changes is None:
            for stale_key in [k for k in session.observers if k[0] == pid]:
                session.observers.pop(stale_key).close()
            changes = AppChanges(_QUIET)
            changes.follow(pid)
            if changes.active:
                session.observers[key] = changes
                reused = True
        else:
            reused = True
            changes.arm()
    else:
        changes = AppChanges(_QUIET)
        if pid is not None:
            changes.follow(pid)
    try:
        try:
            reply = call(states)
        except Unpicked as exc:
            exc.changes = repick(before)
            raise
        except MacOSError as exc:
            settle(changes)
            exc.changes = report(mac, app, window_id, before, pixels=False)[0]
            raise
        if filming is not None:
            filming.take("just after")
        receipt = reply.get("receipt")
        verified = isinstance(receipt, Mapping) and receipt.get("verified") is True
        settle(changes, verified=verified)
    finally:
        if not reused:
            changes.close()
    if after == "see":
        now = look(mac, app, None)
        same = unchanged(before, now)
        picture, text = sent_picture(mac, app, moved=not same)
        if not same and isinstance(now, AppState) and (hint := picker_hint(now)) is not None:
            text = "\n".join(part for part in (f"{hint}.", text) if part)
    else:
        text, picture, now = report(mac, app, window_id, before)
    if filming is not None:
        filming.take("settled")
        picture = filming.sheet()
        text = "\n".join(part for part in (text, filming.told("Before, just after and once settled", picture)) if part)
    learn(before, reply, now)
    reply["text"] = "\n".join(part for part in (reply["summary"], text, _ignored(mac, reply) if "No change" in text else "") if part)
    if picture is not None:
        reply["image"] = picture
    return reply


_DROPPED = "This app is behind others, and macOS drops most clicks and drags there: use mac_press, mac_set or mac_key."
_NO_COMMANDS = (
    "An app behind others disables most document commands, and ignores their shortcuts too; "
    "one that saves by itself, as TextEdit does, saves a file it opened when that window is closed"
)


def _ignored(mac: MacOS, reply: Mapping[str, object]) -> str:
    """Why an input to an app that is not in front may have done nothing."""
    receipt, result = reply.get("receipt"), reply.get("result")
    if isinstance(result, dict):
        return _DROPPED if "scrolled" not in result and result.get("target_is_frontmost") is False else ""
    if not isinstance(receipt, dict) or receipt["op"] not in ("click", "key"):
        return ""
    if receipt["op"] == "key" and "cmd" not in str(receipt["request"].get("key")).lower():
        return ""
    if (receipt["target"]["app"] or {}).get("pid") == (mac.frontmost() or {}).get("pid"):
        return ""
    return _DROPPED if receipt["op"] == "click" else f"{_NO_COMMANDS}."


def unchanged(before: AppState | MacOSError, after: AppState | MacOSError) -> bool:
    """Whether two looks at the app show one window with every line alike."""
    return (
        isinstance(before, AppState) and isinstance(after, AppState)
        and before.window_id == after.window_id and dict(before.lines) == dict(after.lines)
    )


def look(mac: MacOS, app: str | int, window_id: int | None, *, diff: bool = True) -> AppState | MacOSError:
    try:
        return mac.state(app, window_id=window_id, diff=diff)
    except MacOSError as exc:
        return exc


def settle(changes: AppChanges, *, verified: bool = False) -> None:
    """Rest until the app stops reporting changes."""
    end = time.monotonic() + _BUSY
    first = 0.02 if verified else _FIRST_CHANGE
    if changes.rest(first, at_least=0):
        while time.monotonic() < end and changes.rest(_QUIET, at_least=0):
            pass


def report(
    mac: MacOS, app: str | int, window_id: int | None, before: AppState | MacOSError, *, pixels: bool = True,
) -> tuple[str, str | None, AppState | MacOSError]:
    """What changed in the app since ``before``, as this agent's newest look
    at it, a picture when only the pixels say so, and that look. ``pixels`` is False
    after a call that failed: no input of its own marks where to measure from."""
    after = look(mac, app, window_id)
    if window_id is not None and isinstance(after, MacOSError):
        after = look(mac, app, None)
    if isinstance(after, AppState) and after.window_id is not None and looked(mac, app, after.window_id):
        text = after.text
        same = isinstance(before, AppState) and dict(before.lines) == dict(after.lines)
    else:
        text = change_text(before, after, "this action")
        same = text.startswith("No change")
        glance(mac, app, after, text)
    text = brief(text, before)
    if not same:
        return text, None, after
    picture = None
    showing = after.window_id if isinstance(after, AppState) else None
    with contextlib.suppress(MacOSError):
        if pixels and mac.wait_change(app, window_id=showing, timeout=_FIRST_CHANGE, settle=_QUIET)["changed"]:
            picture = see(mac, app)
            text = "No control changed, but the picture did; it is attached."
    return "\n".join([text, *prompts()]), picture, after


def guide(session: Session, mac: MacOS, app: str | int) -> Guide:
    about = mac.status(app)["app"]
    held = session.guides.get((mac, about["pid"]))
    # macOS gives an ended app's pid to a later one.
    if held is None or held.bundle != str(about["bundle_id"]):
        held = session.guides[mac, about["pid"]] = Guide(mac, about["pid"])
    return held


def learned(
    session: Session, mac: MacOS, app: str | int, before: object, reply: dict[str, object], after: object, *, sure: bool = True,
) -> None:
    """Keep where a finished action led in the app's map. The action was sent,
    so nothing that fails here may make its reply look like a failure."""
    receipt = reply.get("receipt")
    if isinstance(before, AppState) and isinstance(after, AppState) and isinstance(receipt, dict):
        with contextlib.suppress(MacOSError, OSError):
            guide(session, mac, app).learn(before, receipt, after, sure=sure)


def brief(text: str, before: AppState | MacOSError) -> str:
    """``text`` with each long value cut to what this action changed in it:
    typing a word into a document need not send the document back."""
    was = before.lines if isinstance(before, AppState) else {}
    return "\n".join(_brief_line(line, was) for line in text.split("\n"))


def _brief_line(line: str, was: Mapping[int, str]) -> str:
    found = _VALUE.match(line)
    if found is None or found[1] is None or len(found[3]) <= _QUOTED:
        return line
    value = json.loads(found[3])
    earlier = _VALUE.match(was.get(int(found[2]), "").strip())
    old = json.loads(earlier[3]) if earlier is not None else None
    if old is None or old == value:
        shown = json.dumps(value[:_QUOTED], ensure_ascii=False)
        return f"{found[1]}{shown}… ({len(value):,} characters){found[4]}"
    start = len(os.path.commonprefix((old, value)))
    ending = len(os.path.commonprefix((old[start:][::-1], value[start:][::-1])))
    part = value[max(0, start - _AROUND):len(value) - max(0, ending - _AROUND)]
    gone = f", {len(old) - start - ending:,} characters replaced" if len(old) > start + ending else ""
    return (
        f"{found[1]}…{json.dumps(part, ensure_ascii=False)}… "
        f"(changed at character {start:,} of {len(value):,}{gone}){found[4]}"
    )


def looked(mac: MacOS, app: str | int, window_id: int) -> bool:
    """Whether this agent has read the whole of a window before."""
    place = mac._memory_place(_app_pid(mac, app))
    with Memory.locked(*place) as memory:
        return memory.window(str(window_id)).look is not None


def glance(mac: MacOS, app: str | int, state: AppState | MacOSError, text: str) -> None:
    """Count the controls ``text`` lists as seen, so their ids can be used:
    those that still read so in ``state``, whose marks they take."""
    if not isinstance(state, AppState) or state.window_id is None:
        return
    lines = {
        int(number): line for line, number in _SHOWN.findall(text)
        if state.lines.get(int(number), "").strip() == line.strip()
    }
    if lines:
        with Memory.locked(*mac._memory_place(_app_pid(mac, app))) as memory:
            memory.glance(str(state.window_id), lines, state.marks)


def see(mac: MacOS, app: str | int) -> str:
    return mac.see(app)["path"]


def sent_picture(mac: MacOS, app: str | int, *, moved: bool) -> tuple[str | None, str]:
    """A picture after input was sent, once the window drew what it did, with
    what to know about it, or why there is none: an action that closed its
    window leaves none, and its receipt must still come back.

    An app's controls change before its pixels do: a picture taken as Signal's
    controls showed five photos sent still had them waiting to be sent. So
    where the controls ``moved`` the picture waits longer for the window to
    look different, and says so when it never did."""
    drew = True
    try:
        mac.wait_change(app, timeout=_BUSY if moved else _FIRST_CHANGE, settle=_QUIET)
    except MacOSError as exc:
        # Measured from a picture taken before the input, or it proves nothing.
        drew = exc.code != ErrorCode.TIMEOUT.value or "baseline_reason" in exc.details
    try:
        picture = see(mac, app)
    except MacOSError as exc:
        return None, f"No picture after it: {str(exc).rstrip('.')}."
    if drew:
        return picture, ""
    return picture, (
        "Its controls changed, but the window looks as before: trust mac_state over this picture." if moved
        else "No change from before this action."
    )


@dataclass
class Filming:
    """Pictures of one window through an action, as one sheet: proof of what it
    did, where agents took a picture before it and another after, a turn each.
    Rendered past `MacOS.see`, whose pictures are the ones a later check for
    a change measures from."""

    mac: MacOS
    window: int
    folder: Path
    frames: list[tuple[str, Path]] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)

    @classmethod
    def of(cls, mac: MacOS, window_id: int | None, before: AppState | MacOSError) -> Filming:
        window = window_id if window_id is not None or not isinstance(before, AppState) else before.window_id
        if window is None:
            raise MacOSError("This window has no window_id to film; after see pictures it", code=ErrorCode.UNSUPPORTED_OP)
        return cls(mac, window, Path(tempfile.mkdtemp(prefix="macos-harness-film-")))

    def take(self, name: str) -> None:
        """Keep one frame, or name it as missed: an action that closes its own
        window, as Send or Save does, leaves nothing to picture after it, and
        its reply must still come back."""
        from .capture import write_png

        path = self.folder / f"{len(self.frames)}.png"
        try:
            write_png(self.mac._window_image(self.window, max_width=None, max_height=None).image, path)
        except MacOSError as exc:
            self.missed.append(f"{name} ({str(exc).rstrip('.')})")
            return
        self.frames.append((name, path))

    def sheet(self) -> str | None:
        from .tour import overview

        return str(overview(self.frames, self.folder)[0]) if self.frames else None

    def told(self, which: str, sheet: str | None) -> str:
        shown = f"{which}, on one sheet: {sheet}." if sheet is not None else ""
        gone = f"Not pictured: {', '.join(self.missed)}." if self.missed else ""
        return " ".join(part for part in (shown, gone) if part)


def prompts() -> list[str]:
    """The system prompts agent-screen flagged and still shows, which often
    explain why nothing moved."""
    # A prompt on his screen that no agent raised is his business alone.
    found = [each for each in client.system_prompts() if each["display"] or each["agent_app_pid"]]
    return [
        f"A system prompt is open: {each['owner']} {json.dumps(each['title'] or 'untitled')} "
        f"(window_id {each['window_id']}); mac_see of {EVERYTHING} with that window_id shows it."
        for each in found
    ]


def absolute(value: object, name: str) -> Path:
    """``value`` as a path, refused unless absolute: the worker's own folder is /."""
    path = Path(str(value))
    if not path.is_absolute():
        raise MacOSError(f"{name} takes an absolute path, not {value!r}; nothing was written", code=ErrorCode.BAD_REQUEST)
    return path


def read_window(session: Session, mac: MacOS, app: str | int | None, values: dict[str, object]) -> dict[str, object]:
    crop = values.get("crop")
    if crop is not None:
        values["crop"] = tuple(crop[name] for name in ("x", "y", "width", "height"))
    against = values.pop("against", None)
    if "path" in values:
        absolute(values["path"], "path")
    earlier = None if against is None else absolute(against, "against")
    seen = mac.see(app, **values)
    about = {key: seen[key] for key in ("path", "window_id", "title", "width", "height", "on_screen", "warning", "note", "changed") if key in seen}
    reply = {"see": seen, "image": seen["path"], "text": f"Pass this path as screenshot for x/y clicks.\n{json.dumps(about, ensure_ascii=False)}"}
    if against is not None:
        reply["text"] += "\n" + compared(earlier, Path(seen["path"]))
    return reply


def compared(earlier: Path, now: Path) -> str:
    """How this picture differs from ``earlier``, and the sheet that shows each
    place in both; the reply's picture stays the one clicks are measured on.
    Agents put two pictures side by side by eye."""
    from .tour import compare

    places, sheets = compare(earlier, now, Path(tempfile.mkdtemp(prefix="macos-harness-compare-")))
    if places is None:
        return f"The two pictures are of different sizes, so they are shown side by side: {sheets[0]}."
    if not places:
        return f"Same as {earlier}: no place differs by a visible shade."
    said = "; ".join(f"x {left}-{right}, y {top}-{bottom}" for left, top, right, bottom in places)
    return f"Where it differs from {earlier} ({len(places)}), in pixels of these pictures: {said}. Each shown in both, a sheet not to click on: {', '.join(map(str, sheets))}."


def read_whole(session: Session, mac: MacOS, app: str | int) -> dict[str, object]:
    """The window shown now pictured page by page to the end of what scrolls in
    it, put back where it was, with every line it said."""
    from . import tour

    state = mac.state(app)
    if state.window_id is None:
        raise MacOSError("This window has no window_id to picture", code=ErrorCode.UNSUPPORTED_OP)
    sheets, said = tour.whole(guide(session, mac, app), state.window_id)
    head = (
        f"Window {state.window_id} pictured to the end of what scrolls in it, then scrolled back; "
        f"pages, four on each sheet: {', '.join(map(str, sheets))}."
    )
    # A feed loads more once its end shows, after that end was pictured.
    now = look(mac, app, state.window_id)
    grown = [line for _, line in tour.words(Look.of(now))] if isinstance(now, AppState) else []
    late = [line for line in dict.fromkeys(grown) if line not in set(said)]
    more = [f"It loaded {len(late)} more lines once its end showed, not pictured; the first: {late[0]}"] if late else []
    text = "\n".join([head, *more, "Every line it said, in the order read:", *said])
    return {"sheets": [str(each) for each in sheets], "image": str(sheets[0]), "text": text}


_SCROLL_ROLES = ("AXScrollArea", "AXTable", "AXOutline", "AXList")
_SCROLL_OVERLAP = 0.1
_MAX_SCROLL_PAGES = 80
_STATE_LINE = re.compile(r"^( *)(\[\d+\] )(.*)$")


@dataclass(frozen=True)
class _Scrollable:
    point: tuple[float, float]
    above: int
    below: int
    step: int
    bar: object | None
    bar_value: float | None


def _bar_value(mac: object, element: object | None, bar: object | None) -> float | None:
    if isinstance(bar, _ScrollBar) and isinstance(bar.value, (int, float)) and not isinstance(bar.value, bool):
        return float(bar.value)
    if isinstance(mac, MacOS):
        if bar is not None and mac._is_ax_element(bar):
            raw = mac._copy_attribute(bar, "AXValue")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                return float(raw)
        if element is not None:
            pos = mac._scroll_position(element)
            if isinstance(pos, Mapping):
                vertical = pos.get("vertical")
                if isinstance(vertical, (int, float)) and not isinstance(vertical, bool):
                    return float(vertical)
    return None


def _set_scroll_bar(mac: object, bar: object | None, value: float) -> bool:
    """Set `AXScrollBar` `AXValue` directly when supported; True if it took."""
    if bar is None:
        return False
    clamped = min(1.0, max(0.0, float(value)))
    if isinstance(bar, _ScrollBar):
        bar.set_value(clamped)
        return True
    if isinstance(mac, MacOS) and mac._is_ax_element(bar):
        import ApplicationServices as AS

        if AS.AXUIElementSetAttributeValue(bar, "AXValue", clamped) != 0:
            return False
        read_back = mac._copy_attribute(bar, "AXValue")
        return isinstance(read_back, (int, float)) and abs(float(read_back) - clamped) <= 0.05
    return False


def _find_scrollable(mac: object, state: AppState) -> _Scrollable | None:
    """Locate the window's primary scrollable container (`AXScrollArea`,
    `AXTable`, `AXOutline`, `AXList`) and its vertical `AXScrollBar`."""
    nodes = state.nodes
    elements = mac._elements if isinstance(mac, MacOS) else {}
    best: tuple[float, _Scrollable | None] | None = None
    scroll_ancestors: list[int] = []
    for at, node in enumerate(nodes):
        depth = int(node["depth"])
        while scroll_ancestors and scroll_ancestors[-1] >= depth:
            scroll_ancestors.pop()
        role = node.get("role")
        frame = node.get("frame")
        if role not in _SCROLL_ROLES or not _area(frame):
            continue
        if role != "AXScrollArea" and scroll_ancestors:
            continue
        if role == "AXScrollArea":
            scroll_ancestors.append(depth)
        top, shown, width = float(frame["y"]), float(frame["height"]), float(frame["width"])
        element = elements.get(node.get("element_index"))
        bar = None
        if isinstance(mac, MacOS) and element is not None and mac._is_ax_element(element):
            bar = mac._copy_attribute(element, "AXVerticalScrollBar")
        tops, bottoms, inner = [], [], []
        inside = None
        for index in range(at + 1, len(nodes)):
            child = nodes[index]
            child_depth = int(child["depth"])
            if child_depth <= depth:
                break
            if bar is None and child.get("role") == "AXScrollBar":
                cframe = child.get("frame")
                vertical = (
                    child.get("orientation") == "AXVerticalOrientation"
                    or (isinstance(cframe, Mapping) and float(cframe.get("height", 0)) >= float(cframe.get("width", 0)))
                    or cframe is None
                )
                if vertical:
                    bar = elements.get(child.get("element_index"))
            if inside is not None and child_depth > inside:
                continue
            inside = child_depth if child.get("role") == "AXScrollArea" else None
            cframe = child.get("frame")
            if child.get("role") in ("AXScrollBar", "AXValueIndicator") or not _area(cframe):
                continue
            tops.append(float(cframe["y"]))
            bottoms.append(float(cframe["y"]) + float(cframe["height"]))
            if inside is not None:
                inner.append(cframe)
        size = shown * width
        if best is not None and size <= best[0]:
            continue
        above = round(top - min(tops, default=top))
        below = round(max(bottoms, default=top) - top - shown)
        above = above if above > 4 else 0
        below = below if below > 4 else 0
        page = max(1, int(shown * (1 - _SCROLL_OVERLAP)))
        stands = _bar_value(mac, element, bar)
        if not above and stands is not None and stands > 0.005:
            above = page
        if not below and stands is not None and stands < 0.995:
            below = page
        if not above and not below:
            best = size, None
            continue
        middle = top + shown / 2
        spots = [(float(frame["x"]) + width - inset, middle) for inset in (8.0, 24.0, width / 2)]
        spot = next(
            (s for s in spots if not any(
                h["x"] <= s[0] < h["x"] + h["width"] and h["y"] <= s[1] < h["y"] + h["height"] for h in inner
            )),
            spots[0],
        )
        best = size, _Scrollable(spot, above, below, 0 if not below else page, bar, stands)
    return None if best is None else best[1]


def _collect_state_page(
    text: str, seen: set[tuple[object, ...]], collected: list[tuple[int, str]],
) -> tuple[list[str], list[str]]:
    """Extract headers, unique folded control lines, and incomplete-tree notes."""
    headers: list[str] = []
    notes: list[str] = []
    ancestors: list[str] = []
    page_counts: Counter[tuple[str, ...]] = Counter()
    for index, raw in enumerate(text.splitlines()):
        match = _STATE_LINE.match(raw)
        if match is None:
            if index == 0 or raw.startswith("Focused: "):
                headers.append(raw)
            elif raw.startswith("[Tree incomplete:"):
                notes.append(raw)
            continue
        depth = len(match[1]) // 2
        body = match[3]
        del ancestors[depth:]
        key_part = "scrollBar" if body.startswith("scrollBar") else body
        ancestors.append(key_part)
        path = tuple(ancestors)
        occurrence = page_counts[path]
        page_counts[path] += 1
        dedup_key = (*path, occurrence)
        if dedup_key not in seen:
            seen.add(dedup_key)
            collected.append((depth, raw))
    return headers, notes


_SCROLL_LINE = re.compile(r"\[(\d+)\] (\w+)")


def _collected(depth: int, text: str) -> Line:
    """A line of a scrolled page as `project` reads one: its role and id are in its text."""
    said = _SCROLL_LINE.match(text)
    role = "" if said is None else f"AX{said[2][:1].upper()}{said[2][1:]}"
    return Line(-1 if said is None else int(said[1]), depth, text, text.lower(), {"role": role}, "")


def _commit_scroll_all_memory(
    mac: object,
    app: str | int,
    restored: AppState,
    all_lines: Mapping[int, str],
    all_marks: Mapping[int, str],
    shown_ids: set[int] | None,
) -> None:
    if not isinstance(mac, MacOS):
        return
    _, info = mac._resolve_app(app)
    place = mac._memory_place(int(info["pid"]))
    root = restored.nodes[0] if restored.nodes else {}
    window_key = (
        str(restored.window_id)
        if restored.window_id is not None
        else f"{root.get('role')}:{root.get('subrole', '')}:{root.get('title', '')}"
    )
    if shown_ids is None:
        _ = restored.text
        glance_lines = dict(all_lines)
    else:
        glance_lines = {eid: all_lines[eid] for eid in shown_ids if eid in all_lines}
    if not glance_lines:
        return
    from .state import Memory

    with Memory.locked(*place) as memory:
        memory.glance(window_key, glance_lines, all_marks)


def _scroll_all_controls(mac: MacOS, app: str | int, values: dict[str, object]) -> tuple[str, bool, bool]:
    """Headlessly scroll the window's primary scrollable container from top to
    bottom collecting every unique folded line with zero ScreenCaptureKit
    captures and zero pixel-settle waits, restoring the original `AXScrollBar`
    `AXValue` in `finally:`."""
    window_id = values.get("window_id")
    query = values.get("query")
    guard = mac._unheld_input(True) if isinstance(mac, MacOS) else contextlib.nullcontext()
    with guard:
        state = mac.state(app, window_id=window_id, diff=False)
        initial_first = state.first
        target_window = window_id if window_id is not None else state.window_id
        part = _find_scrollable(mac, state)
        if part is None:
            if query is not None:
                queried = mac.state(app, window_id=window_id, query=str(query))
                return queried.text, queried.complete, queried.first
            return state.text, state.complete, initial_first

        original_bar = part.bar
        original_value = part.bar_value
        last = part
        above = 0
        down = 0
        complete = state.complete
        seen: set[tuple[object, ...]] = set()
        collected: list[tuple[int, str]] = []
        all_lines: dict[int, str] = dict(state.lines)
        all_marks: dict[int, str] = dict(state.marks)
        initial_headers, notes = _collect_state_page(state._text, set(), [])

        def do_scroll(by: int, spot: tuple[float, float]) -> float | bool | None:
            sent = mac.scroll(
                by, app=app, window_id=target_window, x=spot[0], y=spot[1], coordinate_space="screen",
            )
            if not sent.get("scrolled"):
                return sent.get("scrolled")
            return float((sent.get("scroll_position") or {}).get("vertical", 0.0))

        try:
            if (original_value is not None and original_value > 0.005) or part.above > 0:
                if _set_scroll_bar(mac, original_bar, 0.0):
                    state = mac.state(app, window_id=target_window, diff=False)
                    complete = complete and state.complete
                    all_lines.update(state.lines)
                    all_marks.update(state.marks)
                    part = _find_scrollable(mac, state)
                up_steps = 0
                while part is not None and part.above > 0 and up_steps < _MAX_SCROLL_PAGES:
                    up_steps += 1
                    before, last = part, part
                    shift = do_scroll(part.above, part.point)
                    state = mac.state(app, window_id=target_window, diff=False)
                    complete = complete and state.complete
                    all_lines.update(state.lines)
                    all_marks.update(state.marks)
                    part = _find_scrollable(mac, state)
                    if shift is False or (shift is None and part is not None and part.above == before.above):
                        break
                    above += before.above

            _, page_notes = _collect_state_page(state._text, seen, collected)
            for note in page_notes:
                if note not in notes:
                    notes.append(note)

            whole = 0.0 if part is None else float(part.below)
            pages = 0
            while part is not None and part.step > 0 and pages < _MAX_SCROLL_PAGES:
                pages += 1
                before, last = part, part
                shift = do_scroll(-part.step, part.point)
                if shift is False and original_bar is not None and before.bar_value is not None and before.bar_value < 0.995:
                    next_val = min(1.0, before.bar_value + 0.25)
                    if _set_scroll_bar(mac, original_bar, next_val):
                        shift = next_val
                state = mac.state(app, window_id=target_window, diff=False)
                complete = complete and state.complete
                all_lines.update(state.lines)
                all_marks.update(state.marks)
                part = _find_scrollable(mac, state)
                _, page_notes = _collect_state_page(state._text, seen, collected)
                for note in page_notes:
                    if note not in notes:
                        notes.append(note)
                if shift is False or (shift is None and (part is None or part.above == before.above)):
                    break
                down += before.step
                if isinstance(shift, float) and down == before.step and shift > 0:
                    whole = max(whole, down / shift)
                bar_now = None if part is None else part.bar_value
                if down >= whole and (bar_now is None or bar_now >= 0.995):
                    break
        finally:
            restored = False
            if original_bar is not None and original_value is not None:
                with contextlib.suppress(MacOSError):
                    restored = _set_scroll_bar(mac, original_bar, original_value)
            if not restored and last is not None and (above or down):
                with contextlib.suppress(MacOSError):
                    do_scroll(above + down + last.step, last.point)
                    if above:
                        do_scroll(-above, last.point)

        restored_state = mac.state(app, window_id=target_window, diff=False)
        all_lines.update(restored_state.lines)
        all_marks.update(restored_state.marks)

        if query is not None:
            body, shown_ids = project([_collected(depth, raw.lstrip()) for depth, raw in collected], str(query))
            _commit_scroll_all_memory(mac, app, restored_state, all_lines, all_marks, shown_ids)
        else:
            _commit_scroll_all_memory(mac, app, restored_state, all_lines, all_marks, None)
            body = [raw for _, raw in collected]
        text = "\n".join([*initial_headers, *body, *notes])
        return text, complete, initial_first


def read_controls(session: Session, mac: MacOS, app: str | int, values: dict[str, object]) -> dict[str, object]:
    about = mac.status(app)["app"]
    # Both are said once: an agent that read them does not need them on every look.
    if (first := (mac, app) not in session.scriptable):
        session.scriptable[mac, app] = scriptable(about["path"])
    scroll_all = bool(values.pop("scroll_all", False))
    try:
        if scroll_all:
            state_text, complete, first_look = _scroll_all_controls(mac, app, values)
        else:
            state = mac.state(app, **values)
            state_text, complete, first_look = state.text, state.complete, state.first
            if (hint := picker_hint(state)) is not None:
                state_text += f"\n{hint}."
    except MacOSError as exc:
        hint = [f"{SCRIPTABLE}."] if session.scriptable[mac, app] else []
        if notes := [*hint, *flows(session, mac, about)]:
            raise annotated(exc, "\n".join(notes)) from exc
        raise
    said = []
    if not session.single or first_look:
        said = [f"{SCRIPTABLE}."] if first and session.scriptable[mac, app] else []
        said += flows(session, mac, about)
    return {"text": "\n".join([state_text, *said]), "complete": complete}


def find(session: Session, mac: MacOS, app: str | int, values: dict[str, object]) -> dict[str, object]:
    matches = mac.ax.query(app=app, **values)
    return listed({"matches": list(matches), "complete": matches.complete, "visited": matches.visited})


def listed(result: dict[str, object]) -> dict[str, object]:
    return {**result, "text": json.dumps(plain(result), ensure_ascii=False)}


def launch(session: Session, mac: MacOS, app: str, values: dict[str, object]) -> dict[str, object]:
    started = mac.launch(app, **values)
    windows = [
        {key: window[key] for key in ("window_id", "title") if key in window}
        for window in started.get("windows") or ()
    ]
    text = json.dumps(
        {"app": started["app"], "launched": started["launched"], "windows": windows}, ensure_ascii=False, default=str
    )
    return {"launch": plain(started), "text": "\n".join([text, *flows(session, mac, started["app"])])}


_TIER0_CACHE: dict[tuple[str, int], dict[str, object]] = {}
_SQLITE_SUFFIXES = (".sqlite", ".sqlite3", ".db")
_PRIVATE_BUNDLES = ("com.agilebits.", "com.1password.", "com.bitwarden.", "com.lastpass.", "org.keepassxc.", "com.apple.passwords")


def _extract_app_intents(bundle_dir: Path) -> list[str]:
    path = bundle_dir / "Contents/Resources/Metadata.appintents/extract.actionsdata"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    actions = payload.get("actions") if isinstance(payload, Mapping) else None
    items = actions.values() if isinstance(actions, Mapping) else (actions if isinstance(actions, Sequence) else ())
    intents: list[str] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        identifier = str(item.get("identifier") or "").strip()
        raw_title = item.get("title")
        title = ""
        match raw_title:
            case str():
                title = raw_title.strip()
            case Mapping():
                for key in ("defaultValue", "value", "key"):
                    candidate = raw_title.get(key)
                    if isinstance(candidate, str) and candidate.strip() and not candidate.endswith("_Title"):
                        title = candidate.strip()
                        break
        if identifier and title and title != identifier:
            intents.append(f"{identifier} ({title})")
        elif identifier or title:
            intents.append(identifier or title)
    return sorted(dict.fromkeys(intents))


def _find_sqlite_stores(roots: Sequence[Path], *, max_depth: int = 4, limit: int = 6) -> list[str]:
    home = str(Path.home())
    found: list[str] = []
    for root in roots:
        if not root.is_dir():
            continue
        base_parts = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            current = Path(dirpath)
            if len(current.parts) - base_parts >= max_depth:
                dirnames.clear()
            else:
                dirnames[:] = sorted(
                    d for d in dirnames if d not in ("Caches", "Cache", "Logs", " GPUCache", "Code Cache")
                )
            for filename in sorted(filenames):
                if filename.lower().endswith(_SQLITE_SUFFIXES):
                    full = str(current / filename)
                    shown = "~" + full[len(home):] if full.startswith(home + "/") else full
                    if shown not in found:
                        found.append(shown)
                        if len(found) >= limit:
                            return found
    return found


def tier0_capabilities(about: Mapping[str, object]) -> list[str]:
    """Compact 1-2 line Tier-0 capabilities summary for an app bundle, cached
    by `(bundle_path, mtime)`."""
    bundle = about.get("bundle_id")
    bundle_path = about.get("path")
    if not isinstance(bundle, str) or bundle.casefold().startswith(_PRIVATE_BUNDLES):
        return []
    schemes: list[str] = []
    has_sdef = False
    intents: list[str] = []
    has_bundle = isinstance(bundle_path, str) and bool(bundle_path)
    if has_bundle:
        bdir = Path(bundle_path)
        info_plist = bdir / "Contents/Info.plist"
        try:
            mtime = info_plist.stat().st_mtime_ns if info_plist.exists() else bdir.stat().st_mtime_ns
        except OSError:
            mtime = -1
        key = (str(bdir), mtime)
        cached = _TIER0_CACHE.get(key)
        if cached is None and mtime >= 0:
            info: dict[str, object] = {}
            with (
                contextlib.suppress(OSError, ValueError, plistlib.InvalidFileException),
                info_plist.open("rb") as handle,
            ):
                loaded = plistlib.load(handle)
                if isinstance(loaded, dict):
                    info = loaded
            raw_schemes = [
                str(scheme).strip()
                for entry in (info.get("CFBundleURLTypes") or ()) if isinstance(entry, Mapping)
                for scheme in (entry.get("CFBundleURLSchemes") or ())
                if isinstance(scheme, str) and scheme.strip()
            ]
            schemes = list(dict.fromkeys(raw_schemes))
            has_sdef = (
                bool(info.get("OSAScriptingDefinition"))
                or str(info.get("NSAppleScriptEnabled")).lower() in ("1", "true", "yes")
                or any((bdir / "Contents/Resources").glob("*.sdef"))
            )
            intents = _extract_app_intents(bdir)
            cached = {"schemes": schemes, "has_sdef": has_sdef, "intents": intents}
            _TIER0_CACHE[key] = cached
        elif cached is not None:
            schemes = list(cached["schemes"])
            has_sdef = bool(cached["has_sdef"])
            intents = list(cached["intents"])

    home = Path.home()
    roots = [
        home / "Library/Containers" / bundle / "Data/Library/Application Support",
        home / "Library/Application Support" / bundle,
    ]
    app_name = about.get("name")
    if has_bundle and isinstance(app_name, str) and app_name.strip():
        roots.append(home / "Library/Application Support" / app_name.strip())
    stores = _find_sqlite_stores(roots)

    parts: list[str] = []
    if has_sdef:
        parts.append("sdef (mac_sdef / mac_script)")
    if schemes:
        shown_schemes = ", ".join(f"{s}://" for s in schemes[:5])
        if len(schemes) > 5:
            shown_schemes += f" (+{len(schemes) - 5} more)"
        parts.append(f"URL schemes: {shown_schemes}")
    if intents:
        shown_intents = ", ".join(intents[:4])
        if len(intents) > 4:
            shown_intents += f" (+{len(intents) - 4} more)"
        parts.append(f"AppIntents ({len(intents)}): {shown_intents}")

    lines: list[str] = []
    if parts:
        lines.append(f"Tier-0 capabilities: {'; '.join(parts)}.")
    if stores:
        lines.append(f"SQLite stores (mac_data query_sqlite): {', '.join(stores)}.")
    return lines


def flows(session: Session, mac: MacOS, about: Mapping[str, object]) -> list[str]:
    """Lines naming the Tier-0 capabilities, known screens, and saved flows of
    the app ``about`` tells of, once to each agent."""
    bundle = about.get("bundle_id")
    if not isinstance(bundle, str) or (mac, bundle) in session.told:
        return []
    session.told.add((mac, bundle))
    tier0 = tier0_capabilities(about)
    saved = [
        f"- {flow['name']}: {', '.join(flow['steps'])}" for flow in mac.route.list(app=bundle) if "error" not in flow
    ]
    try:
        # By pid: two copies may share the bundle id.
        screens = ", ".join(guide(session, mac, about["pid"]).names())
    except MacOSError as exc:
        said = [str(exc)]
    else:
        said = [f'mac_goto shows any of these screens in one call, by its "screen": {screens}.'] if screens else []
    return [
        *tier0,
        *said,
        *(["Saved flows. mac_route run --name NAME does one whole and checks every step:", *saved] if saved else []),
    ]


def go(session: Session, mac: MacOS, app: str | int, values: dict[str, object]) -> dict[str, object]:
    """Show known screens, one after another, and print each whole, with
    pictures when asked. What every screen shows alike is printed once: an
    agent reading many pages came for what tells them apart."""
    way = guide(session, mac, app)
    limit = {key: values[key] for key in ("timeout",) if key in values}
    arrivals, taken = [], []
    # Each screen's first line and its window's lines, or what went wrong there.
    shown: list[tuple[str, list[str]]] = []
    for name in [values["screen"], *values.get("then", ())]:
        try:
            arrival = way.go(str(name), **limit)
        except MacOSError as exc:
            if "then" not in values:
                raise
            arrivals.append({"name": name, "ok": False, "why": str(exc)})
            shown.append((str(exc), []))
            continue
        # Whole: the page an agent went to, not how it differs from the last one it saw.
        state = look(mac, app, arrival.window_id, diff=False)
        arrivals.append(vars(arrival))
        front = next((each["window_id"] for each in mac.windows(way.pid) if each["on_screen"] and each["layer"] == 0), None)
        behind = f" Another window of the app covers it; the text below is this one's, read all the same, and other calls reach it with window_id {arrival.window_id}." if (
            arrival.ok and arrival.window_id != front and values.get("after") != "see"
        ) else ""
        shown.append((f"{arrived(arrival)}{behind}", str(state).split("\n")))
        if values.get("after") == "see" and arrival.window_id is not None:
            try:
                taken.append((arrival.name, Path(mac.see(app, window_id=arrival.window_id)["path"])))
            except MacOSError as exc:
                shown.append((f"No picture: {exc}", []))
    texts = once_each(shown)
    result: dict[str, object] = {"arrivals": arrivals, "failed": not all(each["ok"] for each in arrivals)}
    if len(taken) == 1:
        result["image"] = str(taken[0][1])
    elif taken:
        from .tour import overview

        sheets = [str(each) for each in overview(taken, Path(tempfile.mkdtemp(prefix="macos-harness-screens-")))]
        result["image"] = sheets[0]
        texts.append(f"Pictures, four screens on each: {', '.join(sheets)}.")
    return {**result, "text": "\n\n".join(texts)}


def once_each(shown: list[tuple[str, list[str]]]) -> list[str]:
    """Each screen's text, with the lines that two or more screens of one
    window and every one of them show alike printed once, first."""
    windows: dict[str, list[list[str]]] = {}
    for _, lines in shown:
        if lines:
            windows.setdefault(lines[0], []).append(lines)
    texts, alike = [], {}
    for header, read in windows.items():
        if len(read) > 1 and (common := set.intersection(*map(set, read[1:]), set(read[0][1:]))):
            alike[header] = common
            texts.append("\n".join([f"Every screen below in {header} shows these lines too:", *(line for line in read[0] if line in common)]))
    return texts + [
        "\n".join([first, *(line for line in lines if line not in alike.get(lines[0], ()))]) for first, lines in shown
    ]


def visit(session: Session, mac: MacOS, app: str | int, values: dict[str, object]) -> dict[str, object]:
    """Picture many screens in one call, and what changed since the last build."""
    from . import tour

    if values.pop("here", False):
        if values:
            raise MacOSError(f"here pictures the window shown now and takes no {', '.join(sorted(values))}", code=ErrorCode.BAD_REQUEST)
        return read_whole(session, mac, app)
    result = tour.run(guide(session, mac, app), **values)
    result["failed"] = bool(result["missed"])
    if result["sheets"]:
        result["image"] = result["sheets"][0]
    return result


def arrived(arrival: Arrival) -> str:
    if arrival.ok:
        note = f" But {arrival.why}." if arrival.why else ""
        return f"{arrival.name} in {arrival.seconds:.1f}s: {', '.join(arrival.steps) or 'it was already there'}.{note}"
    return f"Not at {arrival.name} ({', '.join(arrival.steps) or 'nothing was sent'}): {arrival.why.rstrip('.')}. The app now shows:"


def windows(session: Session, mac: MacOS, app: str | int | None, values: dict[str, object]) -> dict[str, object]:
    reply = listed({"windows": plain(mac.windows(app, **values))})
    if app is not None and not any(window["on_screen"] for window in reply["windows"]):
        # With no window to read, `mac_state` has none to name them under.
        reply["text"] = "\n".join([reply["text"], *flows(session, mac, mac.status(app)["app"])])
    return reply


# Newest moves to the front `who` tells of, and how old before marked stale.
_FRONT_MOVES = 10


def _front_guard_running(display_dir: Path) -> bool:
    if (display_dir / "front-guard-off").exists():
        return False
    probe = subprocess.run(
        ["/bin/launchctl", "print", f"gui/{os.getuid()}/dev.aktan.front-guard"],
        capture_output=True, text=True, check=False,
    )
    return probe.returncode == 0 and "state = running" in probe.stdout


def session_label(agent_id: str) -> str:
    """An agent id as omp writes it, its name then its session, shortened so
    that two sessions of one agent still read apart."""
    name, _, session = agent_id.rpartition(":")
    return f"{name}, session {session[-8:]}" if name else agent_id


def who(
    session: Session,
    mac: MacOS,
    app: None,
    values: dict[str, object],
    *,
    display_dir: Path | None = None,
    guard_running: Callable[[Path], bool] | None = None,
    active_agents: Callable[[], list[dict[str, object]]] | None = None,
) -> dict[str, object]:
    """Which agent session uses which app, which apps agent-display claimed
    for agents, and the newest apps that came forward and why, from the
    service's workers, agent-display's claims and the front guard's ledger;
    a file that is not there says nothing."""
    from .macos import _AGENT_DISPLAY

    folder = _AGENT_DISPLAY if display_dir is None else display_dir
    agents_fn = client.agents if active_agents is None else active_agents
    guard_fn = _front_guard_running if guard_running is None else guard_running
    lines = ["Agents with a warm worker on an app (agent, session: app):"]
    lines += sorted({f"- {session_label(str(each['agent']))}: {each['app']}" for each in agents_fn()}) or ["- none"]
    lines.append("Apps claimed for agents (app, pid, owner processes):")
    claimed = []
    with contextlib.suppress(OSError):
        for row in (folder / "claims").read_text(encoding="utf-8").splitlines():
            fields = row.split()
            if len(fields) != 6 or not fields[0].isdecimal():
                continue
            try:
                name = mac.status(int(fields[0]))["app"]["name"]
            except MacOSError:
                continue  # it ended
            claimed.append(f"- {name}, pid {fields[0]}, {'quitting' if fields[2] == 'quitting' else 'owners ' + fields[2]}")
    lines += claimed or ["- none"]
    lines.append("Newest apps that came forward, newest last:")
    if not guard_fn(folder):
        # What an earlier guard wrote says nothing about now.
        return {"text": "\n".join([*lines, "- not recorded: the front guard is not running"])}
    moves = []
    ledger = folder / "focus.jsonl"
    raw_rows: list[str] = []
    with contextlib.suppress(OSError):
        raw_rows = ledger.read_text(encoding="utf-8").splitlines()[-_FRONT_MOVES:]
    now = time.time()
    for row in raw_rows:
        with contextlib.suppress(ValueError, KeyError, TypeError):
            event = json.loads(row)
            ago = now - float(event["time"])
            by = f" by {event['session']}" if event.get("session") else ""
            # Only the program: a command line can carry a sign-in link or a script's text.
            command = f" ({Path(str(event['command']).split()[0]).name})" if str(event.get("command") or "").split() else ""
            moves.append(f"- {ago:.0f}s ago: {event['app']} {event['kind'].replace('_', ' ')}{by}{command}")
    lines += moves or ["- none recorded"]
    return {"text": "\n".join(lines)}


def ask(session: Session, mac: MacOS, app: str | int, values: dict[str, object]) -> dict[str, object]:
    handoff = mac.handoff(app=app, **values)
    return {"handoff": handoff.to_json(), "prompt": handoff.to_prompt(), "text": handoff.to_prompt()}


def script(session: Session, mac: MacOS, app: str | int, values: dict[str, object]) -> dict[str, object]:
    output = mac.script(**values)
    return {"output": output, "text": output or "The script printed nothing."}


def shortcut(session: Session, mac: MacOS, app: str | int | None, values: dict[str, object]) -> dict[str, object]:
    if "-" in (values.get("input") or ()):
        raise MacOSError(
            "input takes file paths; write the text to a file and pass its path", code=ErrorCode.BAD_REQUEST,
        )
    return listed({"data": plain(mac.data.run_shortcut(**values))})


def _compound_batch(
    session: Session, mac: MacOS, app: str | int, raw_steps: Sequence[Mapping[str, object]], after: str | None,
) -> dict[str, object]:
    """Execute a multi-screen compound plan mixing `goto`, `state`, and action
    sub-batches in one call, validating every step before sending the first and
    stopping at the first failure."""
    parsed = [_validate_step(index, step) for index, step in enumerate(raw_steps)]
    started = time.monotonic()
    before = look(mac, app, None)
    filming = Filming.of(mac, None, before) if after == "film" else None
    if filming is not None:
        filming.take("before")

    receipts: list[object] = []
    reads: list[dict[str, object]] = []
    arrivals: list[object] = []
    sections: list[str] = []
    stopped_at: int | None = None
    error: dict[str, object] | None = None
    strip: object = ()
    last_changes = ""

    index = 0
    total = len(raw_steps)
    while index < total:
        op, args, _expect = parsed[index]
        if op == "goto":
            try:
                moved = go(session, mac, app, dict(args))
            except MacOSError as exc:
                stopped_at, error = index, exc.to_json()
                sections.append(f"steps[{index}] goto: {exc}")
                break
            arrivals.extend(moved.get("arrivals") or ())
            sections.append(f"steps[{index}] goto:\n{moved['text']}")
            if moved.get("failed"):
                why = next((str(a.get("why") or "failed") for a in (moved.get("arrivals") or ()) if not a.get("ok")), "goto failed")
                stopped_at = index
                error = MacOSError(why, code=ErrorCode.ELEMENT_UNKNOWN).to_json()
                break
            index += 1
        elif op == "state":
            try:
                read_reply = read_controls(session, mac, app, dict(args))
            except MacOSError as exc:
                stopped_at, error = index, exc.to_json()
                sections.append(f"steps[{index}] state: {exc}")
                break
            reads.append({"step": index, "text": read_reply["text"], "complete": read_reply["complete"]})
            sections.append(f"steps[{index}] state:\n{read_reply['text']}")
            index += 1
        else:
            end = index + 1
            while end < total and parsed[end][0] in ACTION_STEP_OPS:
                end += 1
            seg_before = look(mac, app, None)
            looks: dict[int, AppState] = {}
            try:
                seg = steps(mac, app, {"steps": list(raw_steps[index:end])}, looks)
            except Unpicked as exc:
                named = exc.details.get("window_id")
                exc.changes = repick(seg_before if named is None else look(mac, app, named))
                if index == 0:
                    raise
                stopped_at = index
                error = exc.to_json()
                sections.append(f"steps[{index}]: {exc}" + (f"\n{exc.changes}" if exc.changes else ""))
                break
            except MacOSError as exc:
                stopped_at = index
                error = exc.to_json()
                sections.append(f"steps[{index}]: {exc}")
                break
            seg_state = look(mac, app, None)
            seg_receipts = seg["steps"]["receipts"]
            receipts.extend(seg_receipts)
            if isinstance(seg_state, AppState):
                looks[len(seg_receipts)] = seg_state
            for rel, receipt in enumerate(seg_receipts):
                if rel in looks and rel + 1 in looks:
                    learned(session, mac, app, looks[rel], {"receipt": receipt}, looks[rel + 1], sure=False)
            if isinstance(seg_state, AppState) and seg_state.window_id is not None and looked(mac, app, seg_state.window_id):
                str(seg_state)
            else:
                glance(mac, app, seg_state, seg["steps"]["changes"])
            last_changes = seg["steps"]["changes"]
            sections.append(f"steps[{index}:{end}]:\n{brief(seg['summary'], seg_before)}")
            if seg["steps"]["status"] != "done":
                rel_stop = int(seg["steps"]["stopped_at"] or 0)
                stopped_at = index + rel_stop
                error = seg["steps"]["error"]
                strip = seg["steps"].get("strip", ())
                break
            index = end

    elapsed = time.monotonic() - started
    failed = stopped_at is not None
    if not failed:
        headline = f"{total} steps done in {elapsed:.2f}s."
    else:
        rest = stopped_at + 1
        headline = (
            f"Stopped at steps[{stopped_at}] of {total} after {elapsed:.2f}s"
            + (f"; steps[{rest}:] were not sent." if rest < total else ".")
        )
    summary = headline if (after == "none" and not failed and not reads) else "\n\n".join([headline, *sections])
    text = "\n".join([summary, *(prompts() if failed else ())])
    steps_payload: dict[str, object] = {
        "status": "stopped" if failed else "done",
        "steps": total,
        "stopped_at": stopped_at,
        "error": error,
        "receipts": receipts,
        "reads": reads,
        "arrivals": arrivals,
        "changes": last_changes,
        "strip": strip,
        "duration_s": elapsed,
    }
    reply: dict[str, object] = {"steps": steps_payload, "summary": headline, "failed": failed, "text": text}
    if after == "see" and not failed:
        picture, why = sent_picture(mac, app, moved=not unchanged(before, look(mac, app, None)))
        reply["text"] = "\n".join(part for part in (reply["text"], why) if part)
        if picture is not None:
            reply["image"] = picture
    if filming is not None:
        filming.take("after")
        if (sheet := filming.sheet()) is not None:
            reply["image"] = sheet
        reply["text"] += f"\n{filming.told('Before and after', sheet)}"
    return reply


def batch(session: Session, mac: MacOS, app: str | int, values: dict[str, object]) -> dict[str, object]:
    raw_steps = values.get("steps")
    if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)) and any(
        isinstance(step, Mapping) and step.get("op") in ("goto", "state") for step in raw_steps
    ):
        return _compound_batch(session, mac, app, raw_steps, values.get("after"))
    after = values.pop("after", None)
    before = look(mac, app, None)
    filming = Filming.of(mac, None, before) if after == "film" else None
    if filming is not None:
        filming.take("before")
    looks: dict[int, AppState] = {}
    global _INITIAL_STATE
    prev_initial = _INITIAL_STATE
    _INITIAL_STATE = before if isinstance(before, AppState) else None
    try:
        result = steps(mac, app, values, looks)
    except Unpicked as exc:
        # The window the refused step named, which may not be the one in front.
        named = exc.details.get("window_id")
        exc.changes = repick(before if named is None else look(mac, app, named))
        raise
    finally:
        _INITIAL_STATE = prev_initial
    state = look(mac, app, None)
    receipts = result["steps"]["receipts"]
    if isinstance(state, AppState):
        looks[len(receipts)] = state
    for index, receipt in enumerate(receipts):
        if index in looks and index + 1 in looks:
            learned(session, mac, app, looks[index], {"receipt": receipt}, looks[index + 1], sure=False)
    if isinstance(state, AppState) and state.window_id is not None and looked(mac, app, state.window_id):
        # The changes it prints are the ones since that look, so this is the newest look now.
        str(state)
    else:
        glance(mac, app, state, result["steps"]["changes"])
    failed = result["steps"]["status"] != "done"
    summary = brief(result["summary"], before)
    if after == "none" and not failed:
        summary = summary.partition("\n")[0]
    text = "\n".join([summary, *(prompts() if failed else ())])
    reply = {**result, "failed": failed, "text": text}
    if after == "see" and not failed:
        picture, why = sent_picture(mac, app, moved=not unchanged(before, state))
        reply["text"] = "\n".join(part for part in (reply["text"], why) if part)
        if picture is not None:
            reply["image"] = picture
    if filming is not None:
        filming.take("after")
        if (sheet := filming.sheet()) is not None:
            reply["image"] = sheet
        reply["text"] += f"\n{filming.told('Before and after', sheet)}"
    return reply


READS = {
    "see": read_window,
    "state": read_controls,
    "query": find,
    "windows": windows,
    "launch": launch,
    "handoff": ask,
    "who": who,
    "script": script,
    "sdef": lambda session, mac, app, values: listed(mac.sdef(app)),
    "menus": lambda session, mac, app, values: listed({"matches": mac.menu_search(app=app, **values)}),
    "steps": batch,
    "goto": go,
    "tour": visit,
    "data": lambda session, mac, app, values: listed(data(mac, values)),
    "shortcut": shortcut,
}


def shown_route(reply: dict[str, object]) -> dict[str, object]:
    """A route's reply with the words the agent reads."""
    run = reply.get("run")
    if run is not None:
        failed = run["status"] not in ("done", "already")
        # One step can leave several receipts, so what was done is told by the route's own steps.
        path = f": {', '.join(reply['path'])}" if run["status"] == "done" else ""
        text = reply.get("prompt") or "\n".join(
            [f"Replay {run['status']}{path}." + (" Read the app with mac_state before acting, and replay only from the route's start." if failed else ""),
             *([*(reply.get("steps") or ()), json.dumps(run, ensure_ascii=False)] if failed else ())]
        )
        return {**reply, "failed": failed, "text": text}
    watch = reply.get("watch")
    if watch is not None:
        return {**reply, "failed": watch.get("status") == "unsaved", "text": json.dumps(watch, ensure_ascii=False)}
    if "watching" in reply:
        return {**reply, "text": (
            f"Watching {reply['watching']}: ask the person to do the task by hand at an easy pace and press "
            "Control-Option-Command-Period when done; the route is saved then. mac_route stop gives the result; "
            "calling it earlier ends the watch at once."
        )}
    if "recording" in reply:
        return {**reply, "text": (
            f"Recording {reply['recording']}: each action you now send to this app is saved as a step, "
            "until mac_route save."
        )}
    return listed(reply)


def interrupt(_signal: int, _frame: object) -> None:
    # The service cancels with SIGTERM; an interrupt lets MacOS close its private
    # helpers, which a second one must not cut short.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def _next(exc: MacOSError) -> str:
    """What the error leaves an agent to find out for itself."""
    if exc.code == ErrorCode.APP_NOT_FOUND.value:
        return ". mac_launch starts an app that is not running"
    if exc.details.get("disabled"):
        return f". {_NO_COMMANDS}"
    return ""


def answer(session: Session, line: str) -> dict[str, object]:
    try:
        with contextlib.redirect_stdout(sys.stderr):
            reply: dict[str, object] = {"ok": True, "result": run(session, json.loads(line))}
    except MacOSError as exc:
        receipt = exc.receipt.to_json() if isinstance(exc, OperationError) else None
        reply = {
            "ok": False, "error": exc.to_json(), "receipt": receipt,
            "text": "\n".join(part for part in (str(exc) + _next(exc), exc.changes) if part),
        }
    except Exception as exc:  # noqa: BLE001 - the process outlives any one call's failure
        message = f"{type(exc).__name__}: {exc}"
        reply = {"ok": False, "error": {"code": "internal", "message": message}, "text": message}
    if session.holding():
        reply["hold"] = True
    return reply


def once(line: str) -> int:
    """Answer one request in this process and print it, for a guest, which
    runs no service; the exit status says whether it worked."""
    request = json.loads(line)
    session = Session(single=True)
    if request["verb"] == "route" and request["args"].get("action") not in ("run", "list"):
        print("A route is recorded or watched on this Mac, or with mac.route.record in one --vm program: "
              "here each call is a process of its own")
        return 1
    try:
        reply = answer(session, line)
    finally:
        for observer in session.observers.values():
            observer.close()
        session.observers.clear()
        for mac in session.macs.values():
            mac.close()
    print(client.printed(reply))
    return 1 if client.failed(reply) else 0


def main() -> int:
    """Say ``ready``, then answer one request a line until stdin closes."""
    signal.signal(signal.SIGTERM, interrupt)
    session = Session()
    try:
        print(json.dumps({"ready": True}), flush=True)
        for line in sys.stdin:
            print(json.dumps(answer(session, line), separators=(",", ":"), default=str), flush=True)
    except KeyboardInterrupt:
        return 130
    finally:
        for observer in session.observers.values():
            observer.close()
        session.observers.clear()
        for mac in session.macs.values():
            mac.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
