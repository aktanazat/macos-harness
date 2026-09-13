"""Static contracts shared by the Python and native macOS backends."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Literal, NotRequired, Protocol, TypeAlias, TypedDict

from .receipts import JSONValue

JSONObject: TypeAlias = dict[str, JSONValue]
WireJSONValue: TypeAlias = (
    None
    | bool
    | int
    | float
    | str
    | Sequence["WireJSONValue"]
    | Mapping[str, "WireJSONValue"]
)
WireJSONObject: TypeAlias = Mapping[str, WireJSONValue]


class AXUIElement(Protocol):
    """Opaque, hashable PyObjC ``AXUIElementRef`` proxy."""

    def __hash__(self) -> int: ...


class AXOpaqueValue(Protocol):
    """Opaque, hashable Core Foundation value accepted by an AX operation."""

    def __hash__(self) -> int: ...


AXValueInput: TypeAlias = (
    JSONValue | bytes | tuple["AXValueInput", ...] | AXOpaqueValue
)


class CGEvent(Protocol):
    """Opaque PyObjC ``CGEventRef`` proxy."""

    def __hash__(self) -> int: ...


class BundleURL(Protocol):
    def path(self) -> str | None: ...


class RunningApplication(Protocol):
    def localizedName(self) -> str | None: ...

    def bundleIdentifier(self) -> str | None: ...

    def bundleURL(self) -> BundleURL | None: ...

    def processIdentifier(self) -> int: ...

    def isTerminated(self) -> bool: ...


class AppInfo(TypedDict):
    name: str
    bundle_id: str | None
    pid: int
    path: str | None


class NativePing(TypedDict):
    protocol: int
    agent_version: str
    pid: int
    trusted: bool
    uptime_s: float


class PermissionInfo(TypedDict):
    accessibility: bool
    screen_recording: bool | None
    post_events: bool | None
    automation: str


class DoctorInfo(TypedDict):
    platform: Literal["macOS"]
    permissions: PermissionInfo
    input_monitoring_required: Literal[False]


class AXQueryParams(TypedDict, total=False):
    app_pid: int
    search_key: str
    text: str | None
    visible_only: bool
    limit: int
    direction: str
    immediate_descendants_only: bool
    attributes: list[str]
    include_actions: bool
    max_nodes: int
    reset_elements: bool
    messaging_timeout: float | None
    enhance: bool


class _AXFields(TypedDict, total=False):
    depth: int
    subrole: JSONValue
    role_description: JSONValue
    title: JSONValue
    description: JSONValue
    help: JSONValue
    identifier: JSONValue
    dom_identifier: JSONValue
    url: JSONValue
    value: JSONValue
    placeholder: JSONValue
    enabled: JSONValue
    focused: JSONValue
    selected: JSONValue
    hidden: JSONValue
    position: JSONValue
    size: JSONValue
    frame: Bounds
    attributes: JSONObject
    actions: list[str]
    settable: list[str]
    app: AppInfo


class AXNode(_AXFields):
    element_index: int
    role: JSONValue


class NativeAXMatch(_AXFields):
    handle: int
    role: JSONValue


class Bounds(TypedDict):
    x: float
    y: float
    width: float
    height: float


class WindowInfo(TypedDict):
    window_id: int
    title: str
    bounds: Bounds
    on_screen: bool
    alpha: float


class Point(TypedDict):
    x: float
    y: float


class PointerInfo(TypedDict, total=False):
    screen: Point
    image: Point
    inside: bool
    visible: bool


class FocusInfo(TypedDict):
    frontmost: AppInfo | None
    target_is_frontmost: bool


class ScreenshotInfo(TypedDict):
    path: str
    app: AppInfo
    pid: int
    window_id: int
    width: int
    height: int
    bounds: Bounds
    scale_x: float
    scale_y: float
    raw_width: NotRequired[int]
    raw_height: NotRequired[int]
    virtual_pointer: NotRequired[PointerInfo | None]
    focus: NotRequired[FocusInfo]


class AppState(TypedDict):
    app: AppInfo
    nodes: list[AXNode]
    text: str
    windows: list[WindowInfo]
    screenshot: ScreenshotInfo | None
    screenshot_error: NotRequired[str]


class AppStateOptions(TypedDict, total=False):
    screenshot: bool
    max_depth: int
    max_nodes: int
    window_index: int
    include_menu_bar: bool
    extra_attributes: Iterable[str]
    include_actions: bool
    include_settable: bool
