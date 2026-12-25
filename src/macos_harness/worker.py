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
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from . import client
from ._ax_changes import AppChanges
from .errors import ErrorCode, MacOSError
from .macos import MacOS, ServicePictures
from .maps import Arrival, Guide, Look
from .receipts import (
    OperationError,
    Receipt,
    equals,
    gone,
    present,
)
from .routes import _Recorder
from .state import AppState, Memory
from .steps import change_text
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
STEP_OPS = {"press", "click", "type", "key", "set", "menu", "paste", "open_files", "expect"}
SCRIPTABLE = "This app is scriptable: prefer one mac_script to a series of clicks"
# An input's first visible effect came within 62 ms in 360 trials (`ops`), and a
# sheet or view that animates in follows within a quarter second. An app that
# then keeps changing, as a playing video does, is read after a second.
_FIRST_CHANGE = 0.25
_QUIET = 0.1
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


def still(
    mac: MacOS, app: str | int, state_id: int, window_id: object, start: AppState, element: object,
    seen: Callable[[AppState], None] = lambda _state: None,
) -> object:
    """The control a batch's step names, on that step's turn: by the rule for
    any id, or as the very ``element`` it named when the batch began. A keypad's
    display changes with each key, which leaves its other keys what they were."""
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


def steps(
    mac: MacOS, app: str | int, values: dict[str, object], looks: dict[int, AppState],
) -> dict[str, object]:
    """Send a batch; ``looks`` gets the window as each step that names a
    control found it."""
    calls = []
    states: dict = {}
    for index, step in enumerate(values["steps"]):
        op = step.get("op") if isinstance(step, dict) else None
        if op not in STEP_OPS:
            raise MacOSError(
                f"steps[{index}] needs op, one of {', '.join(sorted(STEP_OPS))}", code=ErrorCode.BAD_REQUEST
            )
        expect = step.get("expect")
        if op == "expect":
            if expect is None:
                raise MacOSError(f"steps[{index}] is an expect step with no expect", code=ErrorCode.BAD_REQUEST)
            calls.append({"op": "expect", "condition": postcondition(expect)})
            continue
        args = arguments({key: value for key, value in step.items() if key not in ("op", "expect")}, BY_VERB[op].arguments if op in BY_VERB else set())
        state_id = args.pop("state_id", None)
        if state_id is not None:
            window_id = args.pop("window_id", None)
            match = held(mac, app, state_id, window_id, states)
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
            if "value" not in args:
                raise MacOSError(f"steps[{index}] sets no value; nothing was sent", code=ErrorCode.BAD_REQUEST)
            value = args.pop("value")
            op, key = {bool: ("toggle", "desired"), str: ("fill", "value")}.get(type(value), ("set", "value"))
            if op == "fill" and "\n" in value:
                op = "set"
            args[key] = value
        calls.append({"op": "menu_search" if op == "menu" else op, **args})
    result = mac.do.steps(calls, app=app)
    return {"steps": result.to_json(), "summary": str(result)}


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
        return {"receipt": receipt.to_json(), "summary": str(receipt)}
    targeted(mac, app, values, states)
    do = getattr(mac.do, VERBS.get(verb, verb), None)
    if verb == "set":
        do = {bool: mac.do.toggle, str: mac.do.fill}.get(type(values["value"]), mac.do.set)
        if isinstance(values["value"], str) and "\n" in values["value"] and _is_text_area(values.get("element")):
            # Lines go in as the area's value: typed, each would press Return, which sends in a chat.
            do = mac.do.set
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
    return isinstance(element, dict) and element.get("role") == "AXTextArea"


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


def observed(
    mac: MacOS, app: str | int, window_id: int | None, after: str,
    call: Callable[[dict], dict[str, object]],
    learn: Callable[[object, dict[str, object], object], None] = lambda _before, _reply, _after: None,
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
    with AppChanges(_QUIET) as changes:
        with contextlib.suppress(MacOSError):
            changes.follow(int(mac.status(app)["app"]["pid"]))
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
        settle(changes)
    if after == "see":
        picture, text = sent_picture(mac, app)
        now = look(mac, app, None)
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


def look(mac: MacOS, app: str | int, window_id: int | None, *, diff: bool = True) -> AppState | MacOSError:
    try:
        return mac.state(app, window_id=window_id, diff=diff)
    except MacOSError as exc:
        return exc


def settle(changes: AppChanges) -> None:
    """Rest until the app stops reporting changes."""
    end = time.monotonic() + _BUSY
    if changes.rest(_FIRST_CHANGE, at_least=0):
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
    place = mac._memory_place(int(mac.status(app)["app"]["pid"]))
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
        with Memory.locked(*mac._memory_place(int(mac.status(app)["app"]["pid"]))) as memory:
            memory.glance(str(state.window_id), lines, state.marks)


def see(mac: MacOS, app: str | int) -> str:
    return mac.see(app)["path"]


def sent_picture(mac: MacOS, app: str | int) -> tuple[str | None, str]:
    """A picture after input was sent, or why there is none: an action that
    closed its window leaves none, and its receipt must still come back."""
    try:
        return see(mac, app), ""
    except MacOSError as exc:
        return None, f"No picture after it: {str(exc).rstrip('.')}."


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
    explain why nothing moved. A list its writer left behind says nothing."""
    try:
        listed = json.loads(Path("~/.agent-display/popups.json").expanduser().read_text())
        os.kill(int(listed["companion_pid"]), 0)
        # A prompt on his screen that no agent raised is his business alone.
        found = [each for each in listed["popups"] if each["display"] or each["agent_app_pid"]]
    except (OSError, ValueError, KeyError, TypeError):
        return []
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


def read_controls(session: Session, mac: MacOS, app: str | int, values: dict[str, object]) -> dict[str, object]:
    about = mac.status(app)["app"]
    # Both are said once: an agent that read them does not need them on every look.
    if (first := (mac, app) not in session.scriptable):
        session.scriptable[mac, app] = scriptable(about["path"])
    try:
        state = mac.state(app, **values)
    except MacOSError as exc:
        hint = [f"{SCRIPTABLE}."] if session.scriptable[mac, app] else []
        if notes := [*hint, *flows(session, mac, about)]:
            raise annotated(exc, "\n".join(notes)) from exc
        raise
    said = []
    if not session.single or state.first:
        said = [f"{SCRIPTABLE}."] if first and session.scriptable[mac, app] else []
        said += flows(session, mac, about)
    return {"text": "\n".join([state.text, *said]), "complete": state.complete}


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


def flows(session: Session, mac: MacOS, about: Mapping[str, object]) -> list[str]:
    """Lines naming the known screens and saved flows of the app ``about``
    tells of, once to each agent: one nobody names is one no agent looks for."""
    bundle = about.get("bundle_id")
    if not isinstance(bundle, str) or (mac, bundle) in session.told:
        return []
    session.told.add((mac, bundle))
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


# Newest moves to the front `who` tells of.
_FRONT_MOVES = 10


def session_label(agent_id: str) -> str:
    """An agent id as omp writes it, its name then its session, shortened so
    that two sessions of one agent still read apart."""
    name, _, session = agent_id.rpartition(":")
    return f"{name}, session {session[-8:]}" if name else agent_id


def who(session: Session, mac: MacOS, app: None, values: dict[str, object]) -> dict[str, object]:
    """Which agent session uses which app, which apps agent-display claimed
    for agents, and the newest apps that came forward and why, from the
    service's workers, agent-display's claims and the front guard's ledger;
    a file that is not there says nothing."""
    from .macos import _AGENT_DISPLAY

    lines = ["Agents with a warm worker on an app (agent, session: app):"]
    lines += sorted({f"- {session_label(str(each['agent']))}: {each['app']}" for each in client.agents()}) or ["- none"]
    lines.append("Apps claimed for agents (app, pid, owner processes):")
    claimed = []
    with contextlib.suppress(OSError):
        for row in (_AGENT_DISPLAY / "claims").read_text(encoding="utf-8").splitlines():
            fields = row.split()
            if len(fields) != 6 or not fields[0].isdecimal():
                continue
            try:
                name = mac.status(int(fields[0]))["app"]["name"]
            except MacOSError:
                continue  # it ended
            claimed.append(f"- {name}, pid {fields[0]}, {'quitting' if fields[2] == 'quitting' else 'owners ' + fields[2]}")
    lines += claimed or ["- none"]
    moves = []
    with contextlib.suppress(OSError):
        for row in (_AGENT_DISPLAY / "focus.jsonl").read_text(encoding="utf-8").splitlines()[-_FRONT_MOVES:]:
            with contextlib.suppress(ValueError, KeyError, TypeError):
                event = json.loads(row)
                ago = time.time() - float(event["time"])
                by = f" by {event['session']}" if event.get("session") else ""
                # Only the program: a command line can carry a sign-in link or a script's text.
                command = f" ({Path(str(event['command']).split()[0]).name})" if str(event.get("command") or "").split() else ""
                moves.append(f"- {ago:.0f}s ago: {event['app']} {event['kind'].replace('_', ' ')}{by}{command}")
    lines.append("Newest apps that came forward, newest last:")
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


def batch(session: Session, mac: MacOS, app: str | int, values: dict[str, object]) -> dict[str, object]:
    after = values.pop("after", None)
    before = look(mac, app, None)
    filming = Filming.of(mac, None, before) if after == "film" else None
    if filming is not None:
        filming.take("before")
    looks: dict[int, AppState] = {}
    try:
        result = steps(mac, app, values, looks)
    except Unpicked as exc:
        # The window the refused step named, which may not be the one in front.
        named = exc.details.get("window_id")
        exc.changes = repick(before if named is None else look(mac, app, named))
        raise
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
        picture, why = sent_picture(mac, app)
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
        for mac in session.macs.values():
            mac.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
