"""Recorded or watched navigation, replayed through the existing operations."""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
import uuid
import weakref
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal, Protocol, TypeVar

from ._paths import config_dir
from .errors import ErrorCode, MacOSError
from .handoff import HandoffReason, HumanHandoff
from .macos import (
    _AX_SEARCH_ROLES,
    _SECURE_SUBROLE,
    _WINDOW_BUTTONS,
    _OwnedMatch,
    _role_filter,
)
from .ops import (
    _CONDITION_SECONDS,
    Operations,
    _Deadline,
    _has_control_character,
    _menu_steps,
    _ReceiptBuilder,
    _validate_fill_value,
    _validate_type_text,
)
from .receipts import (
    Acted,
    Equals,
    ErrorPayload,
    Executor,
    Gone,
    JSONValue,
    Observation,
    OperationError,
    Outcome,
    Postcondition,
    Present,
    Receipt,
    canonicalize,
)
from .state import DATA_ROLES

if TYPE_CHECKING:
    from .macos import _AppIdentity
    from .watch import RouteWatch


def _invalid(field: str, message: str) -> MacOSError:
    return MacOSError(f"Route {field}: {message}", code=ErrorCode.BAD_REQUEST,
                      details={"field": field})


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise _invalid(field, "requires a nonempty string")
    return value


def _inputs(values: Mapping[str, str] | None) -> dict[str, str]:
    if values is None:
        return {}
    if not isinstance(values, Mapping):
        raise _invalid("inputs", "requires a mapping of names to text")
    frozen = dict(values)
    for name, value in frozen.items():
        _text(name, "inputs.name")
        _validate_fill_value(value)
    return frozen


def _value(value: object) -> bool | float:
    if type(value) not in (bool, int, float):
        raise _invalid("value", "only boolean and numeric values can be recorded")
    if isinstance(value, float) and not math.isfinite(value):
        raise _invalid("value", "must be finite")
    return value


def _number(value: object, field: str) -> float:
    if type(value) not in (int, float):
        raise _invalid(field, "requires a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise _invalid(field, "must be finite")
    return value


def _count(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise _invalid(field, "requires a whole number, 0 or more")
    return value


def _keys(value: object, keys: set[str], field: str) -> dict[str, JSONValue]:
    if not isinstance(value, dict) or value.keys() != keys:
        raise _invalid(field, "has missing or unsupported fields")
    return value


def _names(name: str, app: str) -> None:
    if not isinstance(name, str) or re.fullmatch(r"[a-z0-9-]{1,64}", name) is None:
        raise _invalid("name", "use 1–64 lowercase letters, digits or hyphens")
    if not isinstance(app, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}", app) is None:
        raise _invalid("app", "requires an exact bundle identifier")


# What changes in a label from one run to the next while it still names the
# same control: numbers with their separators ("3", "10:42", "12/21/26"),
# month and weekday names, AM/PM and the days named relative to today. A
# run of them, as "Dec 21, 2026, 10:42 AM", reads as one.
_VARYING = re.compile(
    r"\d+(?:[.,:/-]\d+)*|\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?"
    r"|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|mon(?:day)?"
    r"|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?"
    r"|sun(?:day)?|today|yesterday|tomorrow|am|pm)\b\.?",
    re.IGNORECASE,
)
_VARYING_RUN = re.compile(r"#(?:[\s,]*#)+")


def _loosened(label: str) -> str:
    """``label`` with what may change between runs, numbers and dates, read
    as ``#``: "Inbox (3)" and "Inbox (12)" both read "Inbox (#)"."""
    return _VARYING_RUN.sub("#", _VARYING.sub("#", label))


_Field = Literal["title", "identifier", "description", "placeholder"]
_FIELDS: tuple[_Field, ...] = ("title", "identifier", "description", "placeholder")


@dataclass(frozen=True, slots=True)
class _Locator:
    """How a route finds one control: its role and a label, exactly or with
    its numbers and dates free to change (``loose``) or as a part of a longer
    label (``contains``), or instead of a label its ``position``, the index
    among the controls of its role inside ``within`` and how many there were.
    ``within`` is a control the target lies inside, found the same way. A
    field's placeholder text names it when nothing else does. Every way finds
    exactly one control or none: a route never acts on one of several."""

    role: str
    field: _Field | None = None
    # A label, or the input a run supplies it as, bound before it is used.
    value: str | _Input | None = None
    loose: bool = False
    within: _Locator | None = None
    position: tuple[int, int] | None = None
    contains: bool = False

    def __post_init__(self) -> None:
        if self.loose and isinstance(self.value, _Input):
            raise _invalid("target.loose", "cannot free the numbers in a label that an input names")

    @property
    def exact(self) -> bool:
        """Whether the operations' own exact search finds it, as every
        route target did before flexible matching: a whole title,
        identifier or description, which is all that search reads."""
        return (not self.loose and not self.contains and self.within is None and self.position is None
                and self.field != "placeholder")

    def query(self) -> dict[str, str]:
        """The operations' selector for an `exact` locator."""
        if not self.exact or self.field is None or self.value is None:
            raise _invalid("target", "only an exact label is one search")
        return {"role": self.role, self.field: self.value}

    def keywords(self) -> dict[str, object]:
        """This target as the recorder's verbs take it."""
        found: dict[str, object] = {"role": self.role, "loose": self.loose, "contains": self.contains,
                                    "within": self.within}
        if self.position is not None:
            found["index"] = self.position[0]
        elif self.field is not None:
            found[self.field] = self.value
        return found

    def to_json(self) -> dict[str, JSONValue]:
        data: dict[str, JSONValue] = {"role": self.role}
        if self.field is not None:
            data.update(field=self.field, value=_text_json(self.value))
        if self.loose:
            data["loose"] = True
        if self.contains:
            data["contains"] = True
        if self.within is not None:
            data["within"] = self.within.to_json()
        if self.position is not None:
            data["position"] = {"index": self.position[0], "of": self.position[1]}
        return data

    def labels(self, node: Mapping[str, JSONValue]) -> bool:
        """Whether ``node``, one control of an app's tree, carries this label."""
        label = node.get(self.field) if self.field is not None else None
        if not isinstance(label, str) or self.value is None:
            return False
        label, value = (_loosened(label), _loosened(self.value)) if self.loose else (label, self.value)
        return value in label if self.contains else label == value


def _locator(role: str, title: str | None, identifier: str | None, description: str | None, *,
             placeholder: str | None = None, loose: bool = False, contains: bool = False,
             within: Mapping[str, object] | _Locator | None = None) -> _Locator:
    _text(role, "target.role")
    selected = [(field, value) for field, value in zip(_FIELDS, (title, identifier, description, placeholder),
                                                       strict=True)
                if value is not None]
    if len(selected) != 1:
        raise _invalid("target", "requires exactly one title, identifier, description or placeholder")
    for flag, given in (("loose", loose), ("contains", contains)):
        if not isinstance(given, bool):
            raise _invalid("target." + flag, "requires a boolean")
    field, value = selected[0]
    label = value if isinstance(value, _Input) else _text(value, "target.value")
    return _Locator(role, field, label, loose, _within(within), contains=contains)


def _within(value: Mapping[str, object] | _Locator | None) -> _Locator | None:
    """The control a target lies inside, given as the same keywords a
    target takes: ``{"role": "group", "title": "Account"}``."""
    if value is None or isinstance(value, _Locator):
        return value
    if not isinstance(value, Mapping) or not set(value) <= {"role", *_FIELDS, "loose", "contains", "within"}:
        raise _invalid("within", "requires a role and one title, identifier, description or placeholder, "
                       "as {'role': 'group', 'title': 'Account'}")
    return _locator(value.get("role"), value.get("title"), value.get("identifier"),  # type: ignore[arg-type]
                    value.get("description"), placeholder=value.get("placeholder"),  # type: ignore[arg-type]
                    loose=value.get("loose", False), contains=value.get("contains", False),  # type: ignore[arg-type]
                    within=value.get("within"))  # type: ignore[arg-type]


def _load_locator(value: object, field: str = "target") -> _Locator:
    if not isinstance(value, dict) or "role" not in value or not set(value) <= {
            "role", "field", "value", "loose", "contains", "within", "position"}:
        raise _invalid(field, "has missing or unsupported fields")
    role = _text(value["role"], field + ".role")
    within = _load_locator(value["within"], field + ".within") if "within" in value else None
    if "position" in value:
        if within is None or set(value) & {"field", "value", "loose", "contains"}:
            raise _invalid(field + ".position", "counts controls inside within, in place of a label")
        place = _keys(value["position"], {"index", "of"}, field + ".position")
        index, of = _count(place["index"], field + ".position.index"), _count(place["of"], field + ".position.of")
        if index >= of:
            raise _invalid(field + ".position", "index must be below of")
        return _Locator(role, within=within, position=(index, of))
    if not {"field", "value"} <= set(value) or value["field"] not in _FIELDS:
        raise _invalid(field + ".field", "requires an identity field")
    for flag in ("loose", "contains"):
        if value.get(flag, True) is not True:
            raise _invalid(f"{field}.{flag}", "is saved only as true")
    return _Locator(role, value["field"], _text_value(value["value"], field + ".value"),
                    "loose" in value, within, contains="contains" in value)


@dataclass(frozen=True, slots=True)
class _Check:
    """A condition a route checks in its own app: that a control is
    present, gone, or reads ``value`` from ``attribute``."""

    kind: Literal["present", "gone", "equals"]
    target: _Locator
    timeout: float | None = None
    interval: float = 0.1
    visible_only: bool = True
    attribute: str | None = None
    value: JSONValue | _Input = None

    def postcondition(self, app: int) -> Postcondition:
        """This check as the operations' own condition, for an `exact` target."""
        args = {**self.target.query(), "app": app, "timeout": self.timeout,
                "interval": self.interval, "visible_only": self.visible_only}
        if self.kind == "present":
            return Present(**args)
        if self.kind == "gone":
            return Gone(**args)
        return Equals(**args, attribute=self.attribute or "AXValue", value=self.value)

    def to_json(self) -> dict[str, JSONValue]:
        data: dict[str, JSONValue] = {"kind": self.kind, "target": self.target.to_json(),
                                      "timeout": self.timeout, "interval": self.interval,
                                      "visible_only": self.visible_only}
        if self.kind == "equals":
            data.update(attribute=self.attribute, value=_text_json(self.value)
                        if isinstance(self.value, _Input) else self.value)
        return data


def _check(kind: Literal["present", "gone", "equals"], target: _Locator, *, timeout: float | None,
           interval: float, visible_only: bool, attribute: str | None = None,
           value: JSONValue = None) -> _Check:
    if timeout is not None:
        _number(timeout, "condition.timeout")
        if timeout < 0 or (kind == "gone" and timeout == 0):
            raise _invalid("condition.timeout", "must be positive, or 0 for one look at a present control")
    if _number(interval, "condition.interval") <= 0:
        raise _invalid("condition.interval", "must be positive")
    if not isinstance(visible_only, bool):
        raise _invalid("condition.visible_only", "requires a boolean")
    if kind == "equals":
        _text(attribute, "condition.attribute")
        # Text is what a pop up button or field reads; an input names the
        # text a run chose, so the goal checks that very choice.
        if isinstance(value, dict):
            value = _text_value(value, "condition.value")
        elif not isinstance(value, (str, _Input)):
            value = _value(value)
    return _Check(kind, target, timeout, interval, visible_only, attribute, value)


def _condition(condition: Postcondition | _Check, app: str) -> _Check:
    """A route condition from the operations' own exact one, scoped to the
    route's app, or from one a route's builders made."""
    if isinstance(condition, _Check):
        return condition
    if not isinstance(condition, Postcondition):
        raise _invalid("condition", "requires present, gone or equals")
    if (condition.app not in (None, app) or condition.apps is not None or condition.all_apps
            or condition.text is not None or condition.search_key is not None
            or condition.direction != "next" or condition.immediate_descendants_only):
        raise _invalid("condition", "requires an exact target in the route's app")
    target = _locator(condition.role, condition.title, condition.identifier, condition.description)
    kind: Literal["present", "gone", "equals"] = (
        "equals" if isinstance(condition, Equals) else "gone" if isinstance(condition, Gone) else "present")
    return _check(kind, target, timeout=condition.timeout, interval=condition.interval,
                  visible_only=condition.visible_only,
                  attribute=condition.attribute if isinstance(condition, Equals) else None,
                  value=condition.value if isinstance(condition, Equals) else None)


def _load_condition(value: object) -> _Check:
    if not isinstance(value, dict):
        raise _invalid("condition", "requires an object")
    kind = value.get("kind")
    if kind not in ("present", "gone", "equals"):
        raise _invalid("condition.kind", "requires present, gone or equals")
    fields = {"kind", "target", "timeout", "interval", "visible_only"}
    data = _keys(value, fields | ({"attribute", "value"} if kind == "equals" else set()), "condition")
    return _check(kind, _load_locator(data["target"], "condition.target"), timeout=data["timeout"],
                  interval=data["interval"], visible_only=data["visible_only"],
                  attribute=data.get("attribute"), value=data.get("value"))


def _present(target: _Locator, *, visible_only: bool = True) -> _Check:
    return _Check("present", target, visible_only=visible_only)


def _focused(target: _Locator) -> _Check:
    return _Check("equals", target, attribute="AXFocused", value=True)


@dataclass(frozen=True, slots=True)
class _Input:
    """Text a run supplies under ``name``; the route holds only the name."""

    name: str


def _text_value(value: object, field: str) -> str | _Input:
    """Saved text, or the name of the input that supplies it."""
    if isinstance(value, dict):
        return _Input(_text(_keys(value, {"input"}, field)["input"], field + ".input"))
    return _text(value, field)


def _text_json(value: str | _Input) -> JSONValue:
    return {"input": value.name} if isinstance(value, _Input) else value


@dataclass(frozen=True, slots=True)
class _Press:
    target: _Locator
    postcondition: _Check
    verb: ClassVar[str] = "press"


@dataclass(frozen=True, slots=True)
class _Click:
    """A click at the center of the control, for one that ignores AXPress."""

    target: _Locator
    postcondition: _Check
    verb: ClassVar[str] = "click"


@dataclass(frozen=True, slots=True)
class _Reveal:
    """Scroll the control into view; the reveal confirms it itself."""

    target: _Locator
    postcondition: None = None
    verb: ClassVar[str] = "reveal"


@dataclass(frozen=True, slots=True)
class _Set:
    """Converge an attribute: a boolean or number, or text, which on a pop
    up button is the title of the item to choose."""

    target: _Locator
    value: bool | float | str | _Input
    attribute: str
    postcondition: _Check | None
    verb: ClassVar[str] = "set"


@dataclass(frozen=True, slots=True)
class _Toggle:
    target: _Locator
    value: bool
    attribute: str
    postcondition: _Check | None
    verb: ClassVar[str] = "toggle"


@dataclass(frozen=True, slots=True)
class _Key:
    key: str
    postcondition: _Check
    verb: ClassVar[str] = "key"


@dataclass(frozen=True, slots=True)
class _Fill:
    target: _Locator
    parameter: str
    postcondition: _Check | None
    verb: ClassVar[str] = "fill"


@dataclass(frozen=True, slots=True)
class _Type:
    text: str | _Input
    postcondition: _Check | None
    verb: ClassVar[str] = "type"


@dataclass(frozen=True, slots=True)
class _Menu:
    path: str
    postcondition: _Check
    verb: ClassVar[str] = "menu"


@dataclass(frozen=True, slots=True)
class _MenuSearch:
    text: str
    postcondition: _Check
    verb: ClassVar[str] = "menu_search"


@dataclass(frozen=True, slots=True)
class _StatusItem:
    path: str | None
    name: str | None
    postcondition: _Check
    verb: ClassVar[str] = "status_item"


@dataclass(frozen=True, slots=True)
class _Window:
    """Close, minimize or zoom the one window ``target`` finds."""

    action: str
    target: _Locator
    postcondition: _Check | None
    verb: ClassVar[str] = "window"


@dataclass(frozen=True, slots=True)
class _Secret:
    target: _Locator
    postcondition: None = None
    verb: ClassVar[str] = "secret"


_Step = (_Press | _Click | _Reveal | _Set | _Toggle | _Key | _Fill | _Type | _Menu | _MenuSearch
         | _StatusItem | _Window | _Secret)
_Targeted = _Press | _Click | _Reveal | _Set | _Toggle | _Fill | _Window | _Secret
# Verbs whose saved step must say what to check after it.
_CHECKED = {"press", "click", "key", "menu", "menu_search", "status_item"}


def _step_json(step: _Step) -> dict[str, JSONValue]:
    data: dict[str, JSONValue] = {"verb": step.verb,
        "expect": None if step.postcondition is None else step.postcondition.to_json()}
    match step:
        case _Key(key=key):
            data["key"] = key
        case _Type(text=_Input() as text):
            data["parameter"] = text.name
        case _Type(text=text):
            data["text"] = text
        case _Menu(path=path):
            data["path"] = path
        case _MenuSearch(text=text):
            data["text"] = text
        case _StatusItem(path=path, name=name):
            data.update(path=path, name=name)
        case _:
            data["target"] = step.target.to_json()
    match step:
        case _Set(value=_Input() as value):
            data.update(parameter=value.name, attribute=step.attribute)
        case _Set() | _Toggle():
            data.update(value=step.value, attribute=step.attribute)
        case _Fill(parameter=parameter):
            data["parameter"] = parameter
        case _Window(action=action):
            data["action"] = action
    return data


def _load_step(value: object) -> _Step:
    if not isinstance(value, dict):
        raise _invalid("step", "requires an object")
    verb = value.get("verb")

    def fields(*names: str) -> dict[str, JSONValue]:
        data = _keys(value, {"verb", "expect", *names}, "step")
        if verb in _CHECKED and data["expect"] is None:
            raise _invalid("step.expect", f"a {verb} step needs a check")
        return data

    def expect(data: Mapping[str, JSONValue]) -> _Check | None:
        return None if data["expect"] is None else _load_condition(data["expect"])

    match verb:
        case "press" | "click":
            data = fields("target")
            return (_Press if verb == "press" else _Click)(_load_locator(data["target"]), _load_condition(data["expect"]))
        case "key":
            data = fields("key")
            return _Key(_text(data["key"], "key"), _load_condition(data["expect"]))
        case "menu":
            data = fields("path")
            return _Menu(_text(data["path"], "path"), _load_condition(data["expect"]))
        case "menu_search":
            data = fields("text")
            return _MenuSearch(_text(data["text"], "text"), _load_condition(data["expect"]))
        case "status_item":
            data = fields("path", "name")
            path, name = (None if data[key] is None else _text(data[key], key) for key in ("path", "name"))
            return _StatusItem(path, name, _load_condition(data["expect"]))
        case "set" | "toggle":
            given = "parameter" if verb == "set" and "parameter" in value else "value"
            data = fields("target", given, "attribute")
            target = _load_locator(data["target"])
            attribute = _text(data["attribute"], "attribute")
            if verb == "toggle":
                if not isinstance(data["value"], bool):
                    raise _invalid("value", "toggle requires a boolean")
                return _Toggle(target, data["value"], attribute, expect(data))
            return _Set(target, _set_value(data, given), attribute, expect(data))
        case "fill":
            data = fields("target", "parameter")
            return _Fill(_load_locator(data["target"]), _text(data["parameter"], "parameter"), expect(data))
        case "type":
            given = "parameter" if "parameter" in value else "text"
            data = fields(given)
            text = _Input(_text(data[given], "parameter")) if given == "parameter" else _text(data[given], "text")
            return _Type(text, expect(data))
        case "reveal" | "secret":
            data = fields("target")
            if data["expect"] is not None:
                raise _invalid("step.expect", f"a {verb} step checks nothing")
            return (_Reveal if verb == "reveal" else _Secret)(_load_locator(data["target"]))
        case "window":
            data = fields("target", "action")
            if data["action"] not in _WINDOW_BUTTONS:
                raise _invalid("action", f"requires one of {', '.join(_WINDOW_BUTTONS)}")
            return _Window(data["action"], _load_locator(data["target"]), expect(data))
        case _:
            raise _invalid("step.verb", "only press, click, reveal, set, toggle, key, fill, type, menu, "
                           "menu_search, status_item, window and secret are supported")


def _set_value(data: Mapping[str, JSONValue], given: str) -> bool | float | str | _Input:
    """A saved set step's value: an input's name, text, a boolean or a number."""
    match given, data[given]:
        case "parameter", name:
            return _Input(_text(name, "parameter"))
        case _, str() as text:
            return _text(text, "value")
        case _, value:
            return _value(value)


_Bindable = TypeVar("_Bindable", _Locator, _Check, _Press, _Click, _Reveal, _Set, _Toggle, _Key, _Fill, _Type,
                     _Menu, _MenuSearch, _StatusItem, _Window, _Secret)


def _parameters(part: object) -> set[str]:
    """The inputs a step, check or target takes its text from."""
    match part:
        case _Fill(parameter=name) | _Type(text=_Input(name=name)) | _Set(value=_Input(name=name)):
            found = {name}
        case _Locator(value=_Input(name=name)) | _Check(value=_Input(name=name)):
            found = {name}
        case _:
            found = set()
    if is_dataclass(part):
        for field in fields(part):
            inner = getattr(part, field.name)
            if isinstance(inner, (_Locator, _Check)):
                found |= _parameters(inner)
    return found


def _bound(part: _Bindable, inputs: Mapping[str, str]) -> _Bindable:
    """``part`` with each label an input names replaced by that input's text,
    which must say something: an empty one is a part of every label."""
    changes: dict[str, object] = {}
    if isinstance(part, (_Locator, _Check)) and isinstance(part.value, _Input):
        text = changes["value"] = inputs[part.value.name]
        if isinstance(part, _Locator) and not text.strip():
            raise _invalid("inputs", f"{part.value.name} names a control, so it cannot be empty")
    for field in fields(part):
        inner = getattr(part, field.name)
        if isinstance(inner, (_Locator, _Check)):
            changes[field.name] = _bound(inner, inputs)
    return replace(part, **changes) if changes else part


def _told(step: Mapping[str, JSONValue]) -> str:
    """One saved step in words: press "Projects", fill "Title" <project>.
    Text to type is told by its length: a person may have typed it, and
    every agent reads this."""
    def said(value: JSONValue) -> str:
        return f"<{value['input']}>" if isinstance(value, Mapping) else json.dumps(value, ensure_ascii=False)

    def given(value: JSONValue) -> str:
        return f"({len(value)} characters)" if isinstance(value, str) else said(value)

    target = step.get("target")
    parts = [str(step["verb"]).replace("_", " "), step.get("action")]
    if isinstance(target, Mapping):
        parts.append(said(target["value"]))
    parts += [step.get("key"), said(step["path"]) if step.get("path") else None]
    # A menu search names its item in the field a typed step keeps its text in.
    parts += [
        (said if step["verb"] == "menu_search" else given)(step[key])
        for key in ("text", "value") if step.get(key) is not None
    ]
    if step.get("parameter"):
        parts.append(f"<{step['parameter']}>")
    return " ".join(str(part) for part in parts if part)


@dataclass(frozen=True, slots=True)
class _Route:
    name: str
    app: str
    app_name: str
    recorded_at: str
    version: str | None
    build: str | None
    entry: _Check
    goal: _Check
    steps: tuple[_Step, ...]

    @property
    def parameters(self) -> tuple[str, ...]:
        return tuple(sorted(set().union(*(_parameters(part) for part in (self.entry, self.goal, *self.steps)))))

    def bound(self, inputs: Mapping[str, str]) -> _Route:
        """This route with its labels' inputs filled in."""
        return replace(self, entry=_bound(self.entry, inputs), goal=_bound(self.goal, inputs),
                       steps=tuple(_bound(step, inputs) for step in self.steps))

    def to_json(self) -> dict[str, JSONValue]:
        return {"schema": 1, "name": self.name, "app": self.app,
                "recorded": {"at": self.recorded_at, "app_name": self.app_name,
                             "version": self.version, "build": self.build},
                "entry": self.entry.to_json(), "goal": self.goal.to_json(),
                "steps": [_step_json(step) for step in self.steps]}


def _load_route(value: object, name: str, app: str) -> _Route:
    data = _keys(value, {"schema", "name", "app", "recorded", "entry", "goal", "steps"}, "definition")
    if (not isinstance(data["schema"], int) or isinstance(data["schema"], bool)) or data["schema"] != 1:
        raise _invalid("schema", "unsupported schema version")
    if data["name"] != name or data["app"] != app:
        raise _invalid("definition", "name and app must match the requested file")
    recorded = _keys(data["recorded"], {"at", "app_name", "version", "build"}, "recorded")
    for field in ("version", "build"):
        if recorded[field] is not None and not isinstance(recorded[field], str):
            raise _invalid("recorded." + field, "requires a string or null")
    at = _text(recorded["at"], "recorded.at")
    if datetime.fromisoformat(at).tzinfo is None:
        raise _invalid("recorded.at", "requires a timezone")
    steps = data["steps"]
    if not isinstance(steps, list) or not steps:
        raise _invalid("steps", "requires at least one step")
    return _Route(name, app, _text(recorded["app_name"], "recorded.app_name"), at,
                  recorded["version"], recorded["build"],
                  _load_condition(data["entry"]), _load_condition(data["goal"]),
                  tuple(_load_step(step) for step in steps))


class _Tree:
    """One walk of an app's accessibility tree, as `MacOS.get_app_state`
    hands it out: its nodes in document order, each with its depth."""

    def __init__(self, nodes: Sequence[Mapping[str, JSONValue]], complete: bool) -> None:
        self.nodes = nodes
        self.complete = complete
        self.parents: list[int | None] = []
        open_: list[int] = []
        for index, node in enumerate(nodes):
            while open_ and nodes[open_[-1]]["depth"] >= node["depth"]:  # type: ignore[operator]
                open_.pop()
            self.parents.append(open_[-1] if open_ else None)
            open_.append(index)

    def inside(self, index: int) -> range:
        """The nodes under ``index``."""
        depth = self.nodes[index]["depth"]
        end = index + 1
        while end < len(self.nodes) and self.nodes[end]["depth"] > depth:  # type: ignore[operator]
            end += 1
        return range(index + 1, end)

    def shown(self, index: int) -> bool:
        """Whether the control has a frame on screen inside every scroll
        area and window that holds it, as a search of visible controls
        finds it. An open menu, which has a size, floats over its window;
        a closed one has none."""
        frame = self.nodes[index].get("frame")
        if not _area(frame):
            return False
        at = self.parents[index]
        while at is not None:
            node = self.nodes[at]
            if node.get("role") == "AXMenu":
                return _area(node.get("frame"))
            if node.get("role") in ("AXScrollArea", "AXWindow") and not _overlap(frame, node.get("frame")):
                return False
            at = self.parents[at]
        return True

    def in_data(self, at: int) -> bool:
        """Whether node ``at`` is, or sits in, a row or cell, whose place and
        numbers belong to the data shown now."""
        index: int | None = at
        while index is not None:
            if self.nodes[index].get("role") in DATA_ROLES:
                return True
            index = self.parents[index]
        return False

    def find(self, target: _Locator, role_of: Callable[[str], str | None]) -> list[int]:
        """Every node ``target`` names: inside any node its ``within``
        names, of its role, and with its label or at its position. A
        position counts inside one control, so two that ``within`` names
        leave it naming nothing."""
        scopes = ([range(len(self.nodes))] if target.within is None
                  else [self.inside(index) for index in self.find(target.within, role_of)])
        if target.position is not None and len(scopes) != 1:
            return []
        role = role_of(target.role)
        found: set[int] = set()
        for scope in scopes:
            kind = [index for index in scope if role is None or self.nodes[index].get("role") == role]
            if target.position is None:
                found.update(index for index in kind if target.labels(self.nodes[index]))
            elif len(kind) == target.position[1]:
                found.add(kind[target.position[0]])
        return sorted(found)


def _area(frame: object) -> bool:
    return (isinstance(frame, Mapping) and isinstance(frame.get("width"), (int, float))
            and isinstance(frame.get("height"), (int, float)) and frame["width"] > 0 and frame["height"] > 0)


def _overlap(frame: Mapping[str, float], outer: object) -> bool:
    if not isinstance(outer, Mapping) or not _area(outer):
        return True
    return (frame["x"] < outer["x"] + outer["width"] and outer["x"] < frame["x"] + frame["width"]
            and frame["y"] < outer["y"] + outer["height"] and outer["y"] < frame["y"] + frame["height"])


def _ax_role(search_key: Callable[[str | None, str | None], str], role: str) -> str | None:
    """The AX role a match of ``role`` carries, as the operations read it:
    "button" is "AXButton"; "any" is every role."""
    key = search_key(None, role)
    return _role_filter(key) or _AX_SEARCH_ROLES.get(key)


def _roles(target: _Locator) -> Iterator[str]:
    while target is not None:
        yield target.role
        target = target.within


def _secure_set(step: _Step, value: object) -> bool:
    """Whether a set step types text, which a secure field never takes from a route."""
    return isinstance(step, _Set) and isinstance(value, str)


class _RouteHost(Protocol):
    do: Operations
    def _process_identity(self, query: str | int) -> _AppIdentity: ...
    def _same_process(self, expected: _AppIdentity) -> bool: ...
    def _bundle_version(self, path: str | None) -> tuple[str | None, str | None]: ...
    def _ensure_accessibility(self) -> None: ...
    def handoff(self, *, reason: HandoffReason | str, app: str | int) -> HumanHandoff: ...


@dataclass(frozen=True, slots=True)
class RouteResult:
    """A run stops at the first divergence and retains its failing receipt;
    at a secret step it stops for the person, with the handoff to show them."""

    name: str
    run_id: str
    status: Literal["done", "already", "planned", "diverged", "invalid", "handoff"]
    steps_run: tuple[Receipt, ...]
    duration_s: float
    at: str | None = None
    error: ErrorPayload | None = None
    check: Receipt | None = None
    recorded_version: tuple[str | None, str | None] = (None, None)
    current_version: tuple[str | None, str | None] = (None, None)
    handoff: HumanHandoff | None = None

    def to_json(self) -> dict[str, JSONValue]:
        return {"name": self.name, "run_id": self.run_id, "status": self.status,
                "steps_run": [receipt.to_json() for receipt in self.steps_run],
                "duration_s": self.duration_s, "at": self.at, "error": self.error,
                "check": None if self.check is None else self.check.to_json(),
                "handoff": None if self.handoff is None else self.handoff.to_json(),
                "app_version": {"source": "on_disk_bundle",
                    "recorded": {"version": self.recorded_version[0], "build": self.recorded_version[1]},
                    "current": {"version": self.current_version[0], "build": self.current_version[1]}}}


class _NeedsPerson(Exception):
    """A step stopped before acting where only the person may go on: a
    secure field. ``check`` found it."""

    def __init__(self, check: Receipt) -> None:
        super().__init__("secure field")
        self.check = check


class Routes:
    """``mac.route``: explicit recording, watching the person, private files
    and sequential replay."""

    def __init__(self, host: _RouteHost) -> None:
        self._host_ref = weakref.ref(host)

    @property
    def _host(self) -> _RouteHost:
        host = self._host_ref()
        if host is None:
            raise MacOSError("This route surface's MacOS instance is no longer available",
                             code=ErrorCode.UNSUPPORTED_OP)
        return host

    # --- conditions a caller builds -------------------------------------

    @staticmethod
    def input(name: str) -> _Input:
        """A label that a run's input ``name`` supplies, for a target or a
        condition: ``title=mac.route.input("project")``. The route saves
        only the name."""
        return _Input(_text(name, "input"))

    def present(self, *, role: str, title: str | None = None, identifier: str | None = None,
                description: str | None = None, loose: bool = False, contains: bool = False,
                placeholder: str | None = None, within: Mapping[str, object] | None = None,
                timeout: float | None = None, interval: float = 0.1, visible_only: bool = True) -> _Check:
        """A route condition met by exactly one control: ``present`` with
        ``loose`` to let numbers and dates in its label change, ``contains``
        to match a part of it, and ``within`` to name a control it lies inside."""
        target = _locator(role, title, identifier, description, placeholder=placeholder, loose=loose,
                          contains=contains, within=within)
        return _check("present", target, timeout=timeout, interval=interval, visible_only=visible_only)

    def gone(self, *, role: str, title: str | None = None, identifier: str | None = None,
             description: str | None = None, loose: bool = False, contains: bool = False,
             placeholder: str | None = None, within: Mapping[str, object] | None = None,
             timeout: float | None = None, interval: float = 0.1, visible_only: bool = True) -> _Check:
        """A route condition met once no control matches, as `present` finds them."""
        target = _locator(role, title, identifier, description, placeholder=placeholder, loose=loose,
                          contains=contains, within=within)
        return _check("gone", target, timeout=timeout, interval=interval, visible_only=visible_only)

    def equals(self, value: bool | float | str | _Input, *, role: str, title: str | None = None,
               identifier: str | None = None, description: str | None = None, loose: bool = False,
               contains: bool = False, placeholder: str | None = None,
               within: Mapping[str, object] | None = None, attribute: str = "AXValue",
               timeout: float | None = None, interval: float = 0.1, visible_only: bool = True) -> _Check:
        """A route condition met once the one control `present` finds reads
        ``value``: a boolean, number or text, or `input` text a run supplies."""
        target = _locator(role, title, identifier, description, placeholder=placeholder, loose=loose,
                          contains=contains, within=within)
        return _check("equals", target, timeout=timeout, interval=interval, visible_only=visible_only,
                      attribute=attribute, value=value)

    # --- files ----------------------------------------------------------

    def _path(self, name: str, app: str) -> Path:
        _names(name, app)
        return config_dir() / "routes" / app / (name + ".json")

    def _load(self, name: str, app: str) -> _Route:
        path = self._path(name, app)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "r", encoding="utf-8") as source:
            text = source.read()
        return _load_route(json.loads(text), name, app)

    def _save(self, route: _Route) -> Path:
        path = self._path(route.name, route.app)
        text = json.dumps(route.to_json(), ensure_ascii=False, allow_nan=False, indent=2) + "\n"
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.parent.parent.chmod(0o700)
        path.parent.chmod(0o700)
        fd, temporary = tempfile.mkstemp(prefix="." + route.name + ".", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as destination:
                destination.write(text)
                destination.flush()
                os.fsync(destination.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return path

    def list(self, *, app: str) -> list[dict[str, JSONValue]]:
        """List saved definitions without observing the app or replaying
        them. A file that does not load is listed by its name with the
        ``error`` that stopped it."""
        directory = self._path("list", app).parent
        result: list[dict[str, JSONValue]] = []
        for path in sorted(directory.glob("*.json")):
            try:
                route = self._load(path.stem, app)
            except (MacOSError, OSError, ValueError, TypeError, OverflowError) as exc:
                error = exc if isinstance(exc, MacOSError) else _invalid("file", str(exc))
                result.append({"name": path.stem, "app": app, "error": error.to_json()})
                continue
            saved = route.to_json()
            result.append({"name": route.name, "app": route.app, "steps": [_told(step) for step in saved["steps"]],
                           "inputs": list(route.parameters), "recorded": saved["recorded"]})
        return result

    # --- the app ----------------------------------------------------------

    def _bind(self, app: str) -> _AppIdentity:
        identity = self._host._process_identity(app)
        if identity.bundle_id != app:
            raise _invalid("app", "the running app's bundle identifier does not match")
        return identity

    def _check_identity(self, identity: _AppIdentity) -> None:
        if not self._host._same_process(identity):
            raise MacOSError("The route's app exited or was replaced; stopped",
                             code=ErrorCode.APP_NOT_FOUND,
                             details={"pid": identity.pid, "reason": "process_changed"})

    def _role_of(self, role: str) -> str | None:
        return _ax_role(self._host.do._host.ax._search_key, role)

    def _tree(self, pid: int, *, enhance: bool) -> _Tree:
        state = self._host.do._host.get_app_state(pid, include_values=False, include_actions=False,
                                                  include_settable=False, enhance=enhance)
        return _Tree(state["nodes"], bool(state["coverage"]["complete"]))

    def _find(self, target: _Locator, pid: int, timeout: float, *, shown: bool) -> Mapping[str, JSONValue]:
        """The one control ``target`` names in ``pid`` now, as a match the
        operations act on: by their own exact search, else from walks of
        the app's tree, again each ``interval`` until it shows. Several
        controls refuse at once; none past ``timeout``."""
        ops = self._host.do
        if target.exact:
            return ops._host.ax_wait(app=pid, search_key=ops._host.ax._search_key(None, target.role),
                                     **{target.field: target.value}, visible_only=shown,
                                     timeout=timeout, actionable=True)
        deadline = _Deadline(timeout, ops._monotonic)
        while True:
            tree = self._tree(pid, enhance=True)
            found = [index for index in tree.find(target, self._role_of) if not shown or tree.shown(index)]
            if len(found) > 1:
                raise MacOSError(f"The route's target matches {len(found)} controls; it acts on one only",
                                 code=ErrorCode.BAD_REQUEST,
                                 details={"target": target.to_json(), "count": len(found)})
            if found:
                return _OwnedMatch({**tree.nodes[found[0]], "pid": pid}, ops._host)
            if deadline.exhausted():
                raise MacOSError("No control matches the route's target"
                                 + ("; a position also needs as many controls of its role as when "
                                    "recorded" if target.position is not None else ""),
                                 code=ErrorCode.TIMEOUT,
                                 details={"target": target.to_json(), "timeout": timeout,
                                          "complete": tree.complete})
            ops._sleep(min(0.1, deadline.remaining()))

    def _window_id(self, target: _Locator, pid: int, timeout: float) -> int:
        """The window server's id for the one window ``target`` finds: the
        one of the app's windows at that window's frame. A window still
        opening reads two frames for a moment, so both are read again
        each tenth of a second until they agree."""
        ops = self._host.do
        deadline = _Deadline(timeout, ops._monotonic)
        while True:
            window = self._find(target, pid, deadline.remaining(), shown=False)
            frame = window.get("frame")
            ids = [entry["window_id"] for entry in ops._host.windows(pid)
                   if isinstance(frame, Mapping) and all(
                       abs(frame[key] - entry["bounds"][key]) < 1 for key in ("x", "y", "width", "height"))]
            if len(ids) == 1:
                return int(ids[0])
            if len(ids) > 1 or deadline.exhausted():
                raise MacOSError(f"{len(ids)} of the app's windows sit where the route's window is; "
                                 "it acts on one only", code=ErrorCode.ELEMENT_UNKNOWN,
                                 details={"target": target.to_json(), "count": len(ids)})
            ops._sleep(min(0.1, deadline.remaining()))

    def _validate_check(self, check: _Check) -> None:
        for role in _roles(check.target):
            self._host.do._host.ax._search_key(None, role)

    def _validate_step(self, step: _Step) -> None:
        ops = self._host.do
        match step:
            case _Key(key=key):
                ops._host._validate_key(key)
            case _Type(text=str() as text):
                _validate_type_text(text)
                if _has_control_character(text):
                    raise _invalid("text", "a type step holds printable text; keys are key steps")
            case _Menu(path=path):
                _menu_steps(path, least=2)
            case _StatusItem(path=path, name=name):
                if path is not None:
                    _menu_steps(path, least=1)
                if name is not None and not name.strip():
                    raise _invalid("name", "names a status item by its title or description")
            case _MenuSearch(text=text):
                if not re.sub(r"[\s>]+", "", text):
                    raise _invalid("text", "search the menus for some words")
            case _Set(value=str() as value):
                _validate_type_text(value)
        if isinstance(step, _Targeted):
            for role in _roles(step.target):
                ops._host.ax._search_key(None, role)
        if step.postcondition is not None:
            self._validate_check(step.postcondition)

    # --- checks -----------------------------------------------------------

    def _expect(self, check: _Check, identity: _AppIdentity, deadline: _Deadline,
                *, probe: bool = False) -> Receipt:
        self._check_identity(identity)
        deadline.check_dispatch()
        timeout = deadline.timeout()
        if check.timeout is not None:
            timeout = check.timeout if timeout is None else min(timeout, check.timeout)
        if probe:
            once = check.interval if check.kind == "gone" else 0.0
            timeout = once if timeout is None else min(timeout, once)
        if check.target.exact:
            receipt = self._host.do.expect(
                _Check(check.kind, check.target, timeout, check.interval, check.visible_only,
                       check.attribute, check.value).postcondition(identity.pid))
        else:
            receipt = self._observe(check, identity.pid, _CONDITION_SECONDS if timeout is None else timeout)
        self._check_identity(identity)
        return receipt

    def _probe(self, check: _Check, identity: _AppIdentity, deadline: _Deadline) -> Receipt:
        """One look at whether ``check`` already holds, looked again only
        while the app's tree was too slow to search whole, as an app just
        launched or woken is: a cut-short search proves nothing either
        way, and the run must not act on it nor give up on it."""
        ops = self._host.do
        patience = _Deadline(deadline.timeout() or _CONDITION_SECONDS, ops._monotonic)
        while True:
            try:
                return self._expect(check, identity, deadline, probe=True)
            except OperationError as exc:
                observed = exc.receipt.observed
                cut_short = isinstance(observed, Mapping) and observed.get("reason") == "incomplete_search"
                if not cut_short or patience.exhausted() or deadline.exhausted():
                    raise
            ops._sleep(min(check.interval, patience.remaining()))

    def _observe(self, check: _Check, pid: int, timeout: float) -> Receipt:
        """`Operations.expect` for a check the operations' exact search
        cannot make, read from walks of the app's tree, with the same
        receipt: met, or unmet, or unobservable when the walk was cut
        short or several controls matched."""
        ops = self._host.do
        host = ops._host
        deadline = _Deadline(timeout, ops._monotonic)
        builder = _ReceiptBuilder(op="expect", host=host, backend=host._backend, executor=Executor.PYTHON,
                                  request={"op": "expect", "condition": check.to_json()}, once=None,
                                  deadline=deadline, wall_clock=ops._wall_clock)
        state, reason, observed, error = Observation.UNOBSERVABLE, "observation_refused", None, None
        with ops._dispatch_lock:
            try:
                _, info = host._resolve_app(pid)
                builder.bind_app(info)
                state, reason, observed, error = self._watch_tree(check, pid, deadline)
            except MacOSError as exc:
                error = exc.to_json()
            met = state is Observation.MET
            return ops._finish(builder.build(
                outcome=Outcome.DONE if met else Outcome.FAILED, acted=Acted.NO, changed=None,
                verified=met, observed=observed if met else {"state": state.value, "reason": reason},
                error=error))

    def _watch_tree(self, check: _Check, pid: int, deadline: _Deadline,
                    ) -> tuple[Observation, str | None, JSONValue, ErrorPayload | None]:
        """Walk the app until ``check`` holds or the deadline passes: its
        state, the reason it did not hold, what it found, and the error."""
        ops = self._host.do
        empty = 0
        while True:
            tree = self._tree(pid, enhance=False)
            found = [index for index in tree.find(check.target, self._role_of)
                     if not check.visible_only or tree.shown(index)]
            if len(found) > 1:
                return Observation.UNOBSERVABLE, "ambiguous_match", None, MacOSError(
                    f"The route's condition matches {len(found)} controls", code=ErrorCode.BAD_REQUEST,
                    details={"count": len(found)}).to_json()
            empty = empty + 1 if not found and tree.complete else 0
            summary = None if not found else {
                key: tree.nodes[found[0]].get(key) for key in ("role", "title", "description", "identifier")}
            if check.kind == "present" and found:
                return Observation.MET, None, summary, None
            if check.kind == "gone" and empty >= 2:
                return Observation.MET, None, None, None
            if check.kind == "equals" and found:
                reading = ops._host.get(tree.nodes[found[0]]["element_index"], check.attribute)
                if canonicalize(reading) == canonicalize(check.value):
                    return Observation.MET, None, summary, None
            if deadline.exhausted():
                state, reason = (
                    (Observation.UNOBSERVABLE, "incomplete_search") if not tree.complete
                    else (Observation.UNOBSERVABLE, "absence_unconfirmed") if check.kind == "gone" and empty
                    else (Observation.UNMET, {"present": "searched_and_absent", "gone": "still_present",
                                              "equals": "value_differs" if found else "searched_and_absent"}
                          [check.kind]))
                return state, reason, None, MacOSError(
                    "The route's condition did not hold in time", code=ErrorCode.TIMEOUT,
                    details={"timeout": deadline.timeout(), "complete": tree.complete}).to_json()
            ops._sleep(min(check.interval, deadline.remaining()))

    # --- steps -------------------------------------------------------------

    def _secure(self, step: _Step, identity: _AppIdentity, deadline: _Deadline,
                inputs: Mapping[str, str]) -> Receipt | None:
        """The check that found a secret step's field, or a field a set
        step would type text into, when it is secure; None when the step
        goes on."""
        if isinstance(step, _Secret):
            return self._expect(_present(step.target), identity, deadline)
        if not _secure_set(step, self._resolve(step, inputs)) or self._role_of(step.target.role) == "AXPopUpButton":
            return None
        match = self._find(step.target, identity.pid, deadline.timeout() or _CONDITION_SECONDS, shown=True)
        if match.get("subrole") != _SECURE_SUBROLE:
            return None
        return self._expect(_present(step.target), identity, deadline)

    @staticmethod
    def _resolve(step: _Step, inputs: Mapping[str, str]) -> object:
        value = step.value if isinstance(step, (_Set, _Toggle)) else step.text if isinstance(step, _Type) else None
        return inputs[value.name] if isinstance(value, _Input) else value

    def _dispatch(self, step: _Step, identity: _AppIdentity, deadline: _Deadline, token: str,
                  inputs: Mapping[str, str], receipts: list[Receipt], *, patient: bool) -> None:
        """Send ``step`` through the operations. Each receipt, a failed
        one too, goes on ``receipts``; ``patient`` sends an operation again
        each time the person at this Mac kept it from sending anything,
        while the route's time lasts."""
        ops = self._host.do
        pid = identity.pid
        check = step.postcondition
        # Whether the operation itself checks the step's condition: only one
        # the operations' exact search can make, and not a pop up choice.
        handed = check is not None and check.target.exact
        args: dict[str, object] = {"app": pid, "postcondition": check.postcondition(pid) if handed else None}
        timeout = deadline.timeout()
        if timeout is not None:
            # A route with no deadline leaves each step its verb's own.
            args["timeout"] = timeout
        budget = _CONDITION_SECONDS if timeout is None else timeout

        def send(call: Callable[[], Receipt]) -> Receipt:
            while True:
                self._check_identity(identity)
                deadline.check_dispatch()
                try:
                    receipt = call()
                except OperationError as exc:
                    if (patient and exc.receipt.acted is Acted.NO
                            and exc.details.get("reason") == "person_active" and not deadline.exhausted()):
                        continue
                    receipts.append(exc.receipt)
                    raise
                receipts.append(receipt)
                if receipt.outcome not in (Outcome.DONE, Outcome.ALREADY):
                    raise _invalid("step", "operation did not confirm its effect")
                return receipt

        value = self._resolve(step, inputs)
        match step:
            case _Key(key=key):
                last = send(lambda: ops.key(key, **args, once=token))
            case _Type():
                last = send(lambda: ops.type(value, **args, once=token))
            case _Menu(path=path):
                last = send(lambda: ops.menu(path, **args, once=token))
            case _MenuSearch(text=text):
                last = send(lambda: ops.menu_search(text, **args, once=token))
            case _StatusItem(path=path, name=name):
                last = send(lambda: ops.status_item(path, name=name, **args, once=token))
            case _Window(action=action, target=target):
                window_id = self._window_id(target, pid, budget)
                last = send(lambda: ops.window(action, window_id=window_id, **args, once=token))
            case _Reveal(target=target):
                element = self._find(target, pid, budget, shown=False)
                del args["postcondition"]
                last = send(lambda: ops.reveal(element, **args, once=token))
            case _Click(target=target):
                element = self._find(target, pid, budget, shown=True)
                last = send(lambda: ops.click(element=element, **args, once=token))
            case _Press(target=target) if not target.exact:
                element = self._find(target, pid, budget, shown=True)
                last = send(lambda: ops.press(element=element, **args, once=token))
            case _Press(target=target):
                last = send(lambda: ops.press(**target.query(), **args, once=token))
            case _Fill(target=target, parameter=parameter):
                where = self._aim(target, pid, budget)
                last = send(lambda: ops.fill(inputs[parameter], **where, **args, once=token))
            case _Toggle(target=target):
                where = self._aim(target, pid, budget)
                last = send(lambda: ops.toggle(step.value, attribute=step.attribute, **where, **args))
            case _Set(target=target) if isinstance(value, str) and self._role_of(target.role) == "AXPopUpButton":
                last = self._choose(target, value, identity, deadline, token, budget, send)
                handed = False
            case _Set(target=target):
                where = self._aim(target, pid, budget)
                last = send(lambda: ops.set(value, attribute=step.attribute, **where, **args))
        if check is not None and not handed:
            last = send(lambda: self._expect(check, identity, deadline))
        if check is not None and not last.verified:
            raise _invalid("step", "operation did not confirm its recorded effect")

    def _aim(self, target: _Locator, pid: int, budget: float) -> dict[str, object]:
        """How set, toggle and fill find ``target``: by their own exact
        search, else at the one control the route finds."""
        return target.query() if target.exact else {"element": self._find(target, pid, budget, shown=True)}

    def _choose(self, popup: _Locator, title: str, identity: _AppIdentity, deadline: _Deadline,
                token: str, budget: float, send: Callable[[Callable[[], Receipt]], Receipt]) -> Receipt:
        """Choose ``title`` in a pop up button as a person does: open it,
        then press the item of that title in its own menu, unless it
        already reads ``title``."""
        ops = self._host.do
        pid = identity.pid
        chosen = _Check("equals", popup, attribute="AXValue", value=title)
        try:
            already = self._expect(chosen, identity, deadline, probe=True)
        except OperationError as exc:
            observed = exc.receipt.observed
            if not isinstance(observed, Mapping) or observed.get("state") != Observation.UNMET:
                raise
        else:
            return send(lambda: already)
        element = self._find(popup, pid, budget, shown=True)
        send(lambda: ops.press(element=element, app=pid, once=token + ":open"))
        item = self._find(_Locator("AXMenuItem", "title", title, within=popup), pid, budget, shown=True)
        confirm = chosen.postcondition(pid) if popup.exact else None
        last = send(lambda: ops.press(element=item, app=pid, postcondition=confirm, once=token + ":choose"))
        return last if popup.exact else send(lambda: self._expect(chosen, identity, deadline))

    # --- recording, watching, running -----------------------------------

    @contextmanager
    def record(self, name: str, *, app: str, entry: Postcondition | _Check,
               goal: Postcondition | _Check, timeout: float | None = None,
               inputs: Mapping[str, str] | None = None) -> Iterator[_Recorder]:
        """Record explicit calls; fill steps, and type and set steps given a
        ``parameter``, save input names, never supplied text."""
        ops = self._host.do
        ops._check_owner()
        self._path(name, app)
        values = _inputs(inputs)
        entry, goal = _condition(entry, app), _condition(goal, app)
        self._validate_check(entry)
        self._validate_check(goal)
        deadline = _Deadline(timeout, ops._monotonic)
        for needed in _parameters(entry) | _parameters(goal):
            if needed not in values:
                raise _invalid("inputs", "the entry and goal name inputs the recording must be given")
        with ops._dispatch_lock:
            identity = self._bind(app)
            self._expect(_bound(entry, values), identity, deadline)
            version, build = self._host._bundle_version(identity.path)
            recorder = _Recorder(self, app, identity, deadline, values)
            try:
                yield recorder
                if recorder._failed or not recorder._steps:
                    raise _invalid("recording", "a failed or empty recording cannot be saved")
                recorder.check = self._expect(_bound(goal, values), identity, deadline)
                route = _Route(name, app, identity.name,
                    datetime.fromtimestamp(ops._wall_clock(), UTC).isoformat(timespec="milliseconds"),
                    version, build, entry, goal, tuple(recorder._steps))
                recorder.path = self._save(route)
            finally:
                recorder._active = False
                values.clear()

    def watch(self, name: str, *, app: str, entry: Postcondition | _Check, goal: Postcondition | _Check,
              timeout: float | None = None) -> RouteWatch:
        """Watch the person at this Mac do the task once and save it as ``name``.

        Returns at once. The watch ends at Control-Option-Command-Period,
        at ``stop()``, or after ``timeout`` seconds when given, and saves the route once
        ``goal`` holds. Typed text is saved as typed, except in a secure
        text field: the route holds a secret step there and never its text.
        """
        from .watch import watch

        return watch(self, name, app=app, entry=_condition(entry, app), goal=_condition(goal, app),
                     timeout=timeout)

    def run(self, name: str, *, app: str, timeout: float | None = None,
            dry_run: bool = False, inputs: Mapping[str, str] | None = None) -> RouteResult:
        """Replay once. Input-bearing routes always run; a prior goal is not this input's result."""
        ops = self._host.do
        ops._check_owner()
        deadline = _Deadline(timeout, ops._monotonic)
        run_id = uuid.uuid4().hex
        receipts: list[Receipt] = []
        try:
            route = self._load(name, app)
            values = _inputs(inputs)
            if values.keys() != set(route.parameters):
                raise _invalid("inputs", "must supply exactly the recorded parameter names")
            for condition in (route.entry, route.goal):
                self._validate_check(condition)
            for step in route.steps:
                self._validate_step(step)
            route = route.bound(values)
        except (MacOSError, OSError, ValueError, TypeError, OverflowError) as exc:
            error = exc if isinstance(exc, MacOSError) else _invalid("file", str(exc))
            return RouteResult(name, run_id, "invalid", (), deadline.elapsed(), error=error.to_json())
        versions = {"recorded_version": (route.version, route.build), "current_version": (None, None)}
        at = "app"
        check = None
        with ops._dispatch_lock:
            try:
                identity = self._bind(app)
                versions["current_version"] = self._host._bundle_version(identity.path)
                if not values:
                    at = "goal"
                    try:
                        check = self._probe(route.goal, identity, deadline)
                    except OperationError as exc:
                        # Only a completed search or comparison proves the goal unmet.
                        observed = exc.receipt.observed
                        unmet = (isinstance(observed, Mapping)
                            and observed.get("state") == Observation.UNMET)
                        if not unmet:
                            raise
                    else:
                        return RouteResult(name, run_id, "planned" if dry_run else "already", (), deadline.elapsed(),
                                           check=check, **versions)
                at = "entry"
                check = self._expect(route.entry, identity, deadline)
                if dry_run:
                    first = route.steps[0]
                    if isinstance(first, _Targeted):
                        at = "steps[0]"
                        check = self._expect(_present(first.target, visible_only=not isinstance(
                            first, (_Reveal, _Window))), identity, deadline)
                    return RouteResult(name, run_id, "planned", (), deadline.elapsed(),
                                       check=check, **versions)
                for index, step in enumerate(route.steps):
                    at = f"steps[{index}]"
                    secure = self._secure(step, identity, deadline, values)
                    if secure is not None:
                        return RouteResult(name, run_id, "handoff", tuple(receipts), deadline.elapsed(),
                            at=at, check=secure, **versions, handoff=self._host.handoff(
                                reason=HandoffReason.AUTHENTICATION_REQUIRED, app=identity.pid))
                    self._dispatch(step, identity, deadline, f"route:{app}:{name}:{run_id}:{index}",
                                   values, receipts, patient=True)
                at = "goal"
                check = self._expect(route.goal, identity, deadline)
                return RouteResult(name, run_id, "done", tuple(receipts), deadline.elapsed(),
                                   check=check, **versions)
            except MacOSError as exc:
                if isinstance(exc, OperationError) and exc.receipt.op == "expect":
                    check = exc.receipt
                return RouteResult(name, run_id, "diverged", tuple(receipts), deadline.elapsed(),
                                   at=at, error=exc.to_json(), check=check, **versions)


_Within = Mapping[str, object] | None


class _Recorder:
    def __init__(self, routes: Routes, app: str, identity: _AppIdentity, deadline: _Deadline,
                 inputs: dict[str, str]) -> None:
        self._routes = routes
        self._app = app
        self._identity = identity
        self._deadline = deadline
        self._inputs = inputs
        self._run_id = uuid.uuid4().hex
        self._steps: list[_Step] = []
        self._receipts: list[Receipt] = []
        self._failed = False
        self._active = True
        self._thread_id = threading.get_ident()
        self.path: Path | None = None
        self.check: Receipt | None = None

    @property
    def receipts(self) -> tuple[Receipt, ...]:
        return tuple(self._receipts)

    @property
    def failed(self) -> bool:
        """Whether a step that was sent did not hold, which ends the recording."""
        return self._failed

    def _begin(self) -> None:
        self._routes._host.do._check_owner()
        if threading.get_ident() != self._thread_id:
            raise _invalid("recording", "must stay on its with-block thread")
        if not self._active or self._failed:
            raise _invalid("recording", "is closed or has failed")

    def _apply(self, saved: _Step) -> Receipt:
        """Send ``saved`` with its inputs filled in, and keep it as given."""
        routes = self._routes
        routes._validate_step(saved)
        for name in _parameters(saved):
            if name not in self._inputs:
                raise _invalid("inputs", f"{saved.verb} requires a supplied parameter")
        step = _bound(saved, self._inputs)
        if routes._secure(step, self._identity, self._deadline, self._inputs) is not None:
            raise _invalid("target", "a secure field's text never goes in a route; watch the person "
                           "type it, and the route stops there for them")
        sent: list[Receipt] = []
        self._failed = True
        try:
            routes._dispatch(step, self._identity, self._deadline,
                             f"record:{self._app}:{self._run_id}:{len(self._steps)}", self._inputs, sent,
                             patient=False)
        except MacOSError:
            self._failed = any(receipt.acted is not Acted.NO for receipt in sent)
            raise
        finally:
            self._receipts.extend(sent)
        self._steps.append(saved)
        self._failed = False
        return sent[-1]

    def _target(self, role: str, title: str | None, identifier: str | None, description: str | None,
                loose: bool, within: _Within, index: int | None, placeholder: str | None,
                contains: bool) -> _Locator:
        """A target by its label, or by its ``index`` among the controls of
        its role inside ``within``, which the route saves with how many
        there are now."""
        if index is None:
            named = _locator(role, title, identifier, description, placeholder=placeholder, loose=loose,
                             contains=contains, within=within)
            if loose:
                tree = self._routes._tree(self._identity.pid, enhance=True)
                if any(tree.in_data(at) for at in tree.find(named, self._routes._role_of)):
                    raise _invalid("target.loose", "frees the numbers in a row's label, which say which row it is")
            return named
        _text(role, "target.role")
        scope = _within(within)
        if scope is None or loose or contains or (title, identifier, description, placeholder) != (None,) * 4:
            raise _invalid("index", "counts controls of the role inside within=, in place of a label")
        _count(index, "index")
        routes = self._routes
        tree = routes._tree(self._identity.pid, enhance=True)
        scopes = tree.find(_bound(scope, self._inputs), routes._role_of)
        if len(scopes) != 1:
            raise _invalid("within", f"matches {len(scopes)} controls; it must match one")
        role_ax = routes._role_of(role)
        count = sum(1 for at in tree.inside(scopes[0])
                    if role_ax is None or tree.nodes[at].get("role") == role_ax)
        if index >= count:
            raise _invalid("index", f"there are {count} controls of that role inside within=")
        at = [at for at in tree.inside(scopes[0]) if role_ax is None or tree.nodes[at].get("role") == role_ax][index]
        if tree.in_data(at):
            raise _invalid("index", "counts rows of data, whose places hold other data later; name it by a label")
        return _Locator(role, within=scope, position=(index, count))

    def _expectation(self, postcondition: Postcondition | _Check | None) -> _Check | None:
        return None if postcondition is None else _condition(postcondition, self._app)

    def press(self, *, role: str, postcondition: Postcondition | _Check, title: str | None = None,
              identifier: str | None = None, description: str | None = None, loose: bool = False,
              contains: bool = False, placeholder: str | None = None, within: _Within = None,
              index: int | None = None) -> Receipt:
        self._begin()
        target = self._target(role, title, identifier, description, loose, within, index, placeholder, contains)
        return self._apply(_Press(target, _condition(postcondition, self._app)))

    def click(self, *, role: str, postcondition: Postcondition | _Check, title: str | None = None,
              identifier: str | None = None, description: str | None = None, loose: bool = False,
              contains: bool = False, placeholder: str | None = None, within: _Within = None,
              index: int | None = None) -> Receipt:
        """Click the center of the control, for one that ignores a press."""
        self._begin()
        target = self._target(role, title, identifier, description, loose, within, index, placeholder, contains)
        return self._apply(_Click(target, _condition(postcondition, self._app)))

    def reveal(self, *, role: str, title: str | None = None, identifier: str | None = None,
               description: str | None = None, loose: bool = False, contains: bool = False,
               placeholder: str | None = None, within: _Within = None, index: int | None = None) -> Receipt:
        """Scroll the control into view."""
        self._begin()
        return self._apply(_Reveal(self._target(role, title, identifier, description, loose, within, index,
                                                placeholder, contains)))

    def set(self, value: bool | float | str | None = None, *, role: str, title: str | None = None,
            identifier: str | None = None, description: str | None = None,
            attribute: str = "AXValue", postcondition: Postcondition | _Check | None = None,
            parameter: str | None = None, loose: bool = False, contains: bool = False,
            placeholder: str | None = None, within: _Within = None, index: int | None = None) -> Receipt:
        """Converge ``attribute`` to ``value``, a boolean, number or text, or
        to the text supplied as input ``parameter``. Text on a pop up button
        chooses the item of that title."""
        self._begin()
        if (value is None) == (parameter is None):
            raise _invalid("value", "set takes a value or a parameter")
        desired = _Input(_text(parameter, "parameter")) if parameter is not None else (
            _text(value, "value") if isinstance(value, str) else _value(value))
        target = self._target(role, title, identifier, description, loose, within, index, placeholder, contains)
        return self._apply(_Set(target, desired, _text(attribute, "attribute"), self._expectation(postcondition)))

    def toggle(self, desired: bool, *, role: str, title: str | None = None,
               identifier: str | None = None, description: str | None = None,
               attribute: str = "AXValue", postcondition: Postcondition | _Check | None = None,
               loose: bool = False, contains: bool = False, placeholder: str | None = None,
               within: _Within = None, index: int | None = None) -> Receipt:
        self._begin()
        if not isinstance(desired, bool):
            raise _invalid("value", "toggle requires a boolean")
        target = self._target(role, title, identifier, description, loose, within, index, placeholder, contains)
        return self._apply(_Toggle(target, desired, _text(attribute, "attribute"), self._expectation(postcondition)))

    def fill(self, parameter: str, *, role: str = "text field", title: str | None = None,
             identifier: str | None = None, description: str | None = None,
             postcondition: Postcondition | _Check | None = None, loose: bool = False, contains: bool = False,
             placeholder: str | None = None, within: _Within = None, index: int | None = None) -> Receipt:
        self._begin()
        target = self._target(role, title, identifier, description, loose, within, index, placeholder, contains)
        return self._apply(_Fill(target, _text(parameter, "parameter"), self._expectation(postcondition)))

    def key(self, key: str, *, postcondition: Postcondition | _Check) -> Receipt:
        self._begin()
        return self._apply(_Key(_text(key, "key"), _condition(postcondition, self._app)))

    def type(self, text: str | None = None, *, parameter: str | None = None,
             postcondition: Postcondition | _Check | None = None) -> Receipt:
        """Type ``text`` into the focused field, or the text supplied as
        input ``parameter``."""
        self._begin()
        if (text is None) == (parameter is None):
            raise _invalid("text", "type takes text or a parameter")
        typed = _Input(_text(parameter, "parameter")) if parameter is not None else _text(text, "text")
        return self._apply(_Type(typed, self._expectation(postcondition)))

    def menu(self, path: str, *, postcondition: Postcondition | _Check) -> Receipt:
        self._begin()
        return self._apply(_Menu(_text(path, "path"), _condition(postcondition, self._app)))

    def menu_search(self, text: str, *, postcondition: Postcondition | _Check) -> Receipt:
        """Choose the one menu item that best matches ``text``, as
        `Operations.menu_search` does."""
        self._begin()
        return self._apply(_MenuSearch(_text(text, "text"), _condition(postcondition, self._app)))

    def status_item(self, path: str | None = None, *, name: str | None = None,
                    postcondition: Postcondition | _Check) -> Receipt:
        """Press the app's status item, or the item ``path`` names in its menu."""
        self._begin()
        return self._apply(_StatusItem(path, name, _condition(postcondition, self._app)))

    def window(self, action: str, *, title: str | None = None, identifier: str | None = None,
               description: str | None = None, loose: bool = False,
               postcondition: Postcondition | _Check | None = None) -> Receipt:
        """Close, minimize or zoom the one window of that title, identifier or description."""
        self._begin()
        if action not in _WINDOW_BUTTONS:
            raise _invalid("action", f"requires one of {', '.join(_WINDOW_BUTTONS)}")
        return self._apply(_Window(action, _locator("AXWindow", title, identifier, description, loose=loose),
                                   self._expectation(postcondition)))
