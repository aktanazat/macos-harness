"""The typed Mac tools, declared once.

The service's workers check a call's arguments against this list, ``macos-harness
mcp`` serves it to MCP clients, and the service publishes it as ``tools.json``
in `config_dir`, where the omp extension reads it at startup. A tool is a verb
the worker runs (`worker.run`), named ``mac_<verb>``.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .receipts import JSONValue

Schema = dict[str, JSONValue]

_SELECTORS: Schema = {
    "text": {"type": "string", "description": "Any words of its label, as mac_state shows it."},
    "role": {"type": "string", "description": "Accessibility role, such as AXButton."},
    "title": {"type": "string", "description": "Its whole label, as mac_state shows it."},
    "identifier": {"type": "string", "description": "Accessibility identifier."},
    "description": {"type": "string", "description": "Exact accessibility description."},
}
SELECTORS = frozenset(_SELECTORS)
_CONDITION: Schema = {
    "type": "object",
    "properties": {
        "state": {"enum": ["present", "gone", "equals"]},
        **_SELECTORS,
        "title": {"type": "string", "description": "Exact AXTitle. A label mac_state shows may be a description instead, so prefer text."},
        "value": {"type": ["string", "number", "boolean"], "description": "Required for equals."},
        "attribute": {"type": "string", "description": "Attribute equals compares; default AXValue."},
        "loose": {"type": "boolean", "description": "Routes only: numbers and dates in the label may change."},
        "contains": {"type": "boolean", "description": "Routes only: the label is a part of a longer one."},
        "placeholder": {"type": "string", "description": "Routes only: a field's placeholder text."},
        "within": {"type": "object", "description": "Routes only: role and label of a control it lies inside."},
    },
    "required": ["state"],
    "additionalProperties": False,
}


_PARAMETER: Schema = {
    "type": "string", "description": "While recording a route: the input to use, saved by name in place of the text.",
}


def _condition(description: str) -> Schema:
    return {**_CONDITION, "description": description}


# Of a condition, what only a recorded step can take, and no wait.
_ROUTES_ONLY = frozenset({"loose", "contains", "placeholder", "within"})


def _awaited(description: str) -> Schema:
    properties = {name: about for name, about in _CONDITION["properties"].items() if name not in _ROUTES_ONLY}
    return {**_condition(description), "properties": properties}


_APP: Schema = {"type": "string", "minLength": 1, "description": "Running app name, bundle id, path, or process id."}
# An app a tool that can take the whole screen is given in place of one.
EVERYTHING = "screen"
_APP_OR_SCREEN: Schema = {**_APP, "description": f'{_APP["description"]} Or "{EVERYTHING}" for all of them.'}
_WINDOW: Schema = {"type": "integer", "exclusiveMinimum": 0, "description": "Window id belonging to the app."}
_TIMEOUT: Schema = {"type": "number", "exclusiveMinimum": 0, "description": "Deadline in seconds."}
_STATE_ID: Schema = {"type": "integer", "minimum": 0, "description": "An id from the last mac_state of this app."}
_ELEMENT: Schema = {"type": "object", "description": "An entire match returned by mac_query."}
_FILES: Schema = {
    "type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1,
    "description": "Absolute paths of existing files.",
}
_POINT: Schema = {
    "x": {"type": "number", "description": "X in the screenshot image."},
    "y": {"type": "number", "description": "Y in the screenshot image."},
    "screenshot": {
        "type": "string", "minLength": 1,
        "description": "PNG path from mac_see; unset, this agent's last picture of the app.",
    },
}
_BUTTON: Schema = {"enum": ["left", "right", "middle"]}
_CLICKS: Schema = {"type": "integer", "minimum": 1, "maximum": 3}
_MODIFIERS: Schema = {
    "type": "array", "items": {"enum": ["cmd", "shift", "option", "control"]},
    "description": "Keys held during it, as cmd or shift to select more rows. A text view ignores shift: drag there.",
}
_EXPECT = _condition("Checked in the app after the action.")
_AFTER: Schema = {
    "enum": ["changes", "see", "film", "none"],
    "description": "What comes back: what changed (default), a picture once the window has drawn it, what changed and a sheet of before, during and after, or nothing.",
}
_BOX: Schema = {
    "type": "object",
    "properties": {name: {"type": "number"} for name in ("x", "y", "width", "height")},
    "required": ["x", "y", "width", "height"],
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class Tool:
    """One verb: ``acts`` when it sends input, after which the reply says
    what changed; ``approval`` is what a client that asks first asks for."""

    verb: str
    label: str
    description: str
    properties: Schema
    required: tuple[str, ...] = ()
    approval: str = "read"
    acts: bool = False
    app: str = "required"  # required, screen (an app or `EVERYTHING`), or none
    _schema: Schema = field(init=False, repr=False, compare=False, default_factory=dict)

    @property
    def name(self) -> str:
        return f"mac_{self.verb}"

    @property
    def arguments(self) -> frozenset[str]:
        """What the verb itself takes, without what the worker reads."""
        return frozenset(self.properties) - {"expect", "after"}

    def schema(self) -> Schema:
        if not self._schema:
            properties: Schema = {} if self.app == "none" else {"app": _APP_OR_SCREEN if self.app == "screen" else _APP}
            required = ([] if self.app == "none" else ["app"]) + list(self.required)
            properties.update(self.properties)
            if self.acts:
                properties.update(expect=_EXPECT, after=_AFTER)
            self._schema.update(
                type="object", properties=properties, required=required, additionalProperties=False
            )
        return self._schema

    def usage(self) -> str:
        """How a shell calls it, as omp's tool commands read their arguments:
        required plain values in order, then the options agents need (`SHOWN`)."""
        schema = self.schema()
        properties, required = schema["properties"], schema["required"]
        words = [self.name]
        for name in required:
            kind = properties[name].get("type")
            words.append(f"-j '{{\"{name}\":[…]}}'" if kind in ("array", "object") else name.upper())
        return " ".join([*words, SHOWN[self.verb]]).rstrip()

    def to_json(self) -> dict[str, JSONValue]:
        # The usage leads the description's one line, which omp shows for a tool
        # command: agents spent a fifth of their Mac turns on `--help` without it.
        return {
            "name": self.name, "verb": self.verb, "label": self.label,
            "description": f"{self.description} Shell: {self.usage()}",
            "approval": self.approval, "acts": self.acts, "app": self.app, "inputSchema": self.schema(),
        }


def _acting(verb: str, label: str, description: str, properties: Schema, *required: str) -> Tool:
    return Tool(verb, label, description, properties, required, approval="write", acts=True)


_STEP: Schema = {
    "type": "object",
    "properties": {
        "op": {"enum": [
            "press", "click", "type", "key", "set", "menu", "paste", "open_files", "choose_files", "expect", "goto",
            "state",
        ]},
        "value": {"type": ["string", "number", "boolean"], "description": "set: as mac_set takes it."},
        **_SELECTORS, **_POINT,
        "state_id": _STATE_ID, "window_id": _WINDOW, "element": _ELEMENT, "button": _BUTTON,
        "clicks": _CLICKS, "modifiers": _MODIFIERS, "key": {"type": "string", "minLength": 1},
        "html": {"type": "string"}, "rtf": {"type": "string"}, "tsv": {"type": "string"},
        "files": _FILES, "timeout": _TIMEOUT,
        "screen": {"type": "string", "minLength": 1, "description": "goto: target screen name."},
        "then": {
            "type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1,
            "description": "goto: more screens shown in turn.",
        },
        "query": {"type": "string", "minLength": 1, "description": "state: only lines mentioning this text."},
        "diff": {"type": "boolean", "description": "state: default true; false prints the whole window."},
        "scroll_all": {"type": "boolean", "description": "state: headlessly scroll top to bottom and restore."},
        "expect": _condition("Holds after this step; an expect step waits for it."),
    },
    "required": ["op"],
    "additionalProperties": False,
}

TOOLS: tuple[Tool, ...] = (
    Tool("see", "See app", "Capture a Mac app window, or a display, without activating it; against an earlier picture, say what differs.", {
        "window_index": {"type": "integer", "minimum": 0},
        "window_id": _WINDOW,
        "display": {"type": "integer", "minimum": 0, "description": "Capture this display instead; 0 is the main one."},
        "crop": {**_BOX, "description": "Crop in window points, not screenshot pixels."},
        "zoom": {"type": "number", "exclusiveMinimum": 0, "description": "Pixels per window point."},
        "max_width": {"type": "integer", "exclusiveMinimum": 0},
        "after_change": {"type": "boolean", "description": "Wait until the window changed and held still."},
        "path": {"type": "string", "minLength": 1, "description": "Write the image here instead of a temporary file."},
        "format": {"enum": ["auto", "webp", "jpeg", "png"], "description": "Image encoding format (default auto: hardware WebP/JPEG q=82 for MCP, PNG for explicit .png paths)."},
        "against": {"type": "string", "minLength": 1, "description": "An earlier picture's path: say where this one differs."},
        "timeout": _TIMEOUT,
    }, app="screen"),
    Tool("state", "Read app", "Read Mac app window controls as compact text.", {
        "query": {"type": "string", "minLength": 1, "description": "Only lines mentioning this text, with their ancestors."},
        "window_id": _WINDOW,
        "diff": {"type": "boolean", "description": "Default true; false prints the whole window, as after context loss."},
        "scroll_all": {"type": "boolean", "description": "Headlessly scroll top to bottom, read every unique line, and restore scroll."},
    }),
    Tool("query", "Find controls", "Query native Accessibility controls in a Mac app.", {
        **_SELECTORS,
        "limit": {"type": "integer", "exclusiveMinimum": 0, "description": "Unset returns every match."},
        "visible_only": {"type": "boolean", "description": "Default true."},
    }),
    Tool("windows", "List windows", "List a Mac app's windows, or every window on screen.", {
        "all_layers": {"type": "boolean", "description": "Include menus, panels and system prompts."},
    }, app="screen"),
    Tool("launch", "Launch app", "Start a Mac app on the agents' screen without activating it.", {
        "timeout": _TIMEOUT,
        "window": {"type": "boolean", "description": "Default true; false for an app that shows no window."},
    }, approval="write"),
    _acting("press", "Press control", "Press a Mac app control by state_id or selector.", {
        **_SELECTORS, "state_id": _STATE_ID, "window_id": _WINDOW, "timeout": _TIMEOUT,
    }),
    _acting("click", "Click app", "Click a Mac app control by state_id, element, or x/y.", {
        **_POINT, "element": _ELEMENT, "state_id": _STATE_ID, "window_id": _WINDOW, "button": _BUTTON,
        "clicks": _CLICKS, "modifiers": _MODIFIERS, "timeout": _TIMEOUT,
    }),
    _acting("hover", "Hover", "Move the mouse over a Mac app control without clicking.", {
        **_POINT, "element": _ELEMENT, "state_id": _STATE_ID, "window_id": _WINDOW,
    }),
    _acting("drag", "Drag", "Drag from one point to another in a Mac app window.", {
        "from_x": {"type": "number"}, "from_y": {"type": "number"},
        "to_x": {"type": "number"}, "to_y": {"type": "number"},
        "screenshot": _POINT["screenshot"], "window_id": _WINDOW, "button": _BUTTON, "modifiers": _MODIFIERS,
    }, "from_x", "from_y", "to_x", "to_y"),
    _acting("scroll", "Scroll", "Scroll a Mac app window, at a point or its middle.", {
        "delta_y": {"type": "integer", "description": "Negative scrolls down."},
        "delta_x": {"type": "integer"}, "unit": {"enum": ["pixel", "line"]},
        **_POINT, "window_id": _WINDOW,
    }, "delta_y"),
    _acting("type", "Type in app", "Type text into a Mac app; secrets need explicit allowance.", {
        "text": {"type": "string"}, "window_id": _WINDOW, "timeout": _TIMEOUT, "parameter": _PARAMETER,
    }, "text"),
    _acting("key", "Send key", "Send a key or shortcut (e.g. cmd+n) to a Mac app.", {
        "key": {"type": "string", "minLength": 1},
        "repeat": {"type": "integer", "minimum": 1, "description": "Times to press it; default 1."},
        "window_id": _WINDOW, "timeout": _TIMEOUT,
    }, "key"),
    _acting("set", "Set control", "Set a text field, checkbox, or slider in a Mac app.", {
        "value": {
            "type": ["string", "number", "boolean"],
            "description": "Text replaces a field's text, true/false a checkbox, a number a slider.",
        },
        **_SELECTORS, "state_id": _STATE_ID, "window_id": _WINDOW, "timeout": _TIMEOUT, "parameter": _PARAMETER,
    }, "value"),
    Tool("wait", "Wait for app", "Wait for a control to appear, go or change, or for any change.", {
        "for": _awaited("Unset, waits until the window looks different and has settled."),
        "window_id": _WINDOW, "timeout": _TIMEOUT, "after": _AFTER,
    }, acts=False),
    Tool("menus", "Search menus", "Search a Mac app menu bar by item text or path.", {
        "text": {"type": "string", "minLength": 1, "description": "Words of the item title or its menu path."},
        "limit": {"type": "integer", "exclusiveMinimum": 0, "description": "Unset returns every match."},
    }, ("text",)),
    _acting("menu", "Choose menu item", "Choose the matching menu bar item in a Mac app.", {
        "text": {"type": "string", "minLength": 1, "description": "Words of the item title or its menu path."},
        "timeout": _TIMEOUT,
    }, "text"),
    _acting("paste", "Paste in app", "Paste text, HTML/TSV, or files into a frontmost Mac app.", {
        "text": {"type": "string"}, "html": {"type": "string"}, "rtf": {"type": "string"},
        "tsv": {"type": "string", "description": "Tab-separated rows for spreadsheets."},
        "files": _FILES, "window_id": _WINDOW, "timeout": _TIMEOUT,
    }),
    _acting("open_files", "Open files", "Open files in a running Mac app without activating it.", {
        "files": _FILES, "timeout": _TIMEOUT,
    }, "files"),
    _acting("choose_files", "Choose files", "Choose files, of one folder, in the file picker a Mac app shows, and press its Open.", {
        "files": _FILES, "timeout": _TIMEOUT,
    }, "files"),
    Tool("steps", "Run steps", "Run an ordered batch of mac_* actions, goto, and state; stop on failure.", {
        "steps": {"type": "array", "items": _STEP, "minItems": 1}, "after": _AFTER,
    }, ("steps",), approval="write"),
    Tool("goto", "Go to screen", "Show a screen of a Mac app by its name, in one call.", {
        "screen": {
            "type": "string", "minLength": 1,
            "description": "Its name, or a part of it, such as Settings > Vocabulary. One it does not know lists all.",
        },
        "then": {
            "type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1,
            "description": "More screens, each shown in turn and printed.",
        },
        "timeout": {**_TIMEOUT, "description": "Seconds each screen may take."},
        "after": {"enum": ["changes", "see", "none"], "description": "see pictures each screen too."},
    }, ("screen",), approval="write"),
    Tool("tour", "Tour screens", "Picture many screens of a Mac app and say what changed since the last build, or here one window to its end.", {
        "screens": {
            "type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1,
            "description": "Names as mac_goto takes them; unset, every known screen.",
        },
        "looks": {
            "type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1,
            "description": "Such as light and dark, when the app lists them. Starts the app again for each.",
        },
        "against": {
            "type": "string", "minLength": 1,
            "description": "An earlier tour's folder; unset, the newest of another build; none compares with nothing.",
        },
        "here": {
            "type": "boolean",
            "description": "Only the window shown now: a picture a page to the end of what scrolls, every line, then put back.",
        },
    }, approval="write"),
    Tool("script", "Run script", "Run AppleScript or JXA in a Mac app and return stdout.", {
        "source": {"type": "string", "minLength": 1},
        "language": {"enum": ["AppleScript", "JavaScript"], "description": "Default AppleScript."},
        "timeout": {**_TIMEOUT, "description": "Seconds before it is stopped; unset, it runs until it ends."},
    }, ("source",), approval="exec"),
    Tool("route", "Saved route", "Record, watch, list, or replay saved Mac app UI routes.", {
        "action": {"enum": ["record", "save", "cancel", "run", "list", "watch", "stop"]},
        "name": {
            "type": "string", "pattern": "^[a-z0-9-]{1,64}$",
            "description": "For record, watch and run: lowercase letters, digits and hyphens.",
        },
        "entry": _condition("record or watch: true now, before the first step."),
        "goal": _condition("record or watch: true once the route is done, and false now."),
        "inputs": {
            "type": "object", "additionalProperties": {"type": "string"},
            "description": "record and run: text for each input by name; never secrets.",
        },
        "timeout": {**_TIMEOUT, "description": "Seconds for a whole replay, watch or recording; unset, no limit."},
    }, ("action",), approval="write"),
    Tool("sdef", "Scripting dictionary", "List a Mac app scripting dictionary without launching it.", {}),
    Tool("data", "Read Mac data", "Read Spotlight, file_info, defaults, sqlite, or wait_file.", {
        "action": {"enum": ["find_files", "file_info", "shortcuts", "read_defaults", "query_sqlite", "wait_file"]},
        "query": {"type": "string", "description": "find_files: raw Spotlight query."},
        "name": {"type": "string", "description": "find_files: part of the file name."},
        "kind": {"type": "string", "description": "find_files: a content type, such as com.adobe.pdf."},
        "content": {"type": "string", "description": "find_files: text inside the file."},
        "onlyin": {"type": "array", "items": {"type": "string"}, "description": "find_files: folders to search."},
        "limit": {"type": "integer", "exclusiveMinimum": 0},
        "path": {"type": "string", "description": "file_info, query_sqlite, wait_file."},
        "domain": {"type": "string", "description": "read_defaults: a bundle id; -g is the global one."},
        "key": {"type": "string"}, "current_host": {"type": "boolean"},
        "sql": {"type": "string", "description": "query_sqlite: one read statement."},
        "params": {"type": "array", "items": {"type": ["string", "number", "boolean"]}},
        "immutable": {"type": "boolean", "description": "Read a store no app has open without its lock."},
        "contains": {"type": "string", "description": "wait_file: text the file must hold."},
        "since": {"type": "number", "description": "wait_file: epoch seconds it must be written after."},
        "timeout": _TIMEOUT,
    }, ("action",), app="none"),
    Tool("shortcut", "Run shortcut", "Run a named macOS Shortcut without opening Shortcuts.", {
        "name": {"type": "string", "minLength": 1},
        "input": {"type": "array", "items": {"type": "string", "minLength": 1}, "description": "Input file paths."},
        "output": {"type": "string", "minLength": 1, "description": "Where its result goes; else stdout."},
        "output_type": {"type": "string"}, "timeout": _TIMEOUT,
    }, ("name",), approval="exec", app="none"),
    Tool("who", "Who uses which app", "Say which agent session uses which app, and which apps came forward lately and why.", {}, app="none"),
    Tool("handoff", "Ask for sign-in", "Return a human-only auth/recovery handoff for a Mac app.", {
        "reason": {"enum": ["authentication_required", "account_recovery_required"]},
    }, ("reason",)),
)
# The options each tool's one line shows, within the 200 bytes omp shows
# of it: those agents reach for, so that none costs a `--help` turn. Each line
# goes into every session that has the Mac tools, so the rest stay in --help.
_AFTER_SHOWN = "[--after see|film]"
SHOWN = {
    "see": "[--window-id N] [--path ABS] [--against PNG] [--display N] [--zoom N]",
    "state": "[--query TEXT] [--window-id N] [--no-diff] [--scroll-all]",
    "query": "[--text TEXT] [--role AXRole] [--limit N]",
    "windows": "[--all-layers]",
    "launch": "[--no-window]",
    "press": f"[--state-id N] [--title TEXT] [--text TEXT] [--window-id N] {_AFTER_SHOWN}",
    "click": f"[--state-id N] [--x N --y N] [--window-id N] {_AFTER_SHOWN}",
    "hover": "[--state-id N] [--x N --y N]",
    "drag": "[--window-id N]",
    "scroll": "[--x N --y N] [--window-id N]",
    "type": f"[--window-id N] {_AFTER_SHOWN}",
    "key": f"[--repeat N] [--window-id N] {_AFTER_SHOWN}",
    "set": f"[--state-id N] [--title TEXT] [--window-id N] {_AFTER_SHOWN}",
    "wait": "[--for.state present|gone --for.text TEXT] [--timeout N]",
    "menus": "",
    "menu": _AFTER_SHOWN,
    "paste": "[--text TEXT] [--tsv TEXT]",
    "open_files": "",
    "choose_files": "",
    "steps": _AFTER_SHOWN,
    "goto": "[--then SCREEN]... [--after see]",
    "tour": "[--screens NAME]... [--looks NAME]... [--here]",
    "script": "[--language JavaScript]",
    "route": "[--name NAME]",
    "sdef": "",
    "data": "[--query TEXT] [--path ABS]",
    "shortcut": "[--input PATH]...",
    "who": "",
    "handoff": "",
}
BY_VERB = {tool.verb: tool for tool in TOOLS}
