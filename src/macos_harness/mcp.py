"""The typed Mac tools for any MCP client, over stdio.

A thin line to the shared service: this process holds no state of an app and
loads no PyObjC. One client is one agent for as long as it runs.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from . import client
from ._version import __version__
from .errors import MacOSError
from .tools import TOOLS

_PROTOCOL = "2025-06-18"
_BY_NAME = {tool.name: tool for tool in TOOLS}
_INSTRUCTIONS = (
    "Drive Mac apps in the background: mac_launch, then mac_state to read a window as text with ids, "
    "then act by state_id. Every action's result says what changed, so read again only when it does "
    "not say enough. Use mac_see for what text cannot show. Never sleep; use mac_wait or expect."
)


def _is_mutating(name: str | None) -> bool:
    tool = _BY_NAME.get(str(name or ""))
    return tool is None or tool.acts or tool.approval != "read"


@dataclass
class _AppLane:
    queue: deque[tuple[object, str | None, dict[str, object]]] = field(default_factory=deque)
    running: bool = False
    failed_mutation: str | None = None


def _image_mime_type(raw: bytes, path: Path) -> str:
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    ext = path.suffix.lower()
    if ext == ".webp":
        return "image/webp"
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    return "image/png"


class Server:
    def __init__(
        self,
        *,
        out: TextIO | None = None,
        call_fn: Callable[..., dict[str, object]] | None = None,
    ) -> None:
        self._agent = f"mcp:{os.getpid()}"
        self._out = out
        self._call_fn = call_fn
        self._writing = threading.Lock()
        self._lock = threading.Lock()
        self._open: dict[object, client.Connection] = {}
        self._cancelled: set[object] = set()
        self._lanes: dict[str, _AppLane] = {}

    def emit(self, message: Mapping[str, object]) -> None:
        stream = sys.stdout if self._out is None else self._out
        with self._writing:
            stream.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
            stream.flush()

    def call(self, number: object, name: str | None, arguments: dict[str, object]) -> bool:
        """Run one tool call and send its result; returns True when it failed."""
        with self._lock:
            if number in self._cancelled:
                return True
        tool = _BY_NAME.get(str(name or ""))
        try:
            if tool is None:
                raise MacOSError(f"Unknown tool {name}", code="bad_request")
            arguments = dict(arguments)
            app = arguments.pop("app", None)
            if tool.verb == "see" and "format" not in arguments:
                explicit_path = str(arguments.get("path") or "")
                if not explicit_path.lower().endswith(".png"):
                    arguments["format"] = "auto"
            invoke = client.call if self._call_fn is None else self._call_fn
            reply = invoke(
                tool.verb, app, self._agent, arguments, lambda connection: self.opened(number, connection)
            )
            text, picture = client.shown(reply)
            content: list[dict[str, object]] = [{"type": "text", "text": text}]
            if picture is not None:
                pic_path = Path(picture)
                raw = pic_path.read_bytes()
                data = base64.b64encode(raw).decode()
                content.append({"type": "image", "data": data, "mimeType": _image_mime_type(raw, pic_path)})
            result = {"content": content, "isError": client.failed(reply)}
        except (MacOSError, OSError, ValueError) as exc:
            result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        with self._lock:
            self._open.pop(number, None)
            cancelled = number in self._cancelled
        if not cancelled:
            self.emit({"id": number, "result": result})
        return bool(result.get("isError")) or cancelled

    def _enqueue(self, number: object, name: str | None, arguments: Mapping[str, object]) -> None:
        args = dict(arguments)
        lane_key = str(args.get("app") or "").casefold()
        start_worker = False
        with self._lock:
            self._cancelled.discard(number)
            lane = self._lanes.setdefault(lane_key, _AppLane())
            lane.queue.append((number, name, args))
            if not lane.running:
                lane.running = True
                start_worker = True
        if start_worker:
            threading.Thread(target=self._run_lane, args=(lane_key,), daemon=True).start()

    def _run_lane(self, lane_key: str) -> None:
        while True:
            with self._lock:
                lane = self._lanes[lane_key]
                if not lane.queue:
                    lane.running = False
                    lane.failed_mutation = None
                    return
                number, name, args = lane.queue.popleft()
                cancelled = number in self._cancelled
                abort_due_to = lane.failed_mutation if _is_mutating(name) else None
            if cancelled:
                continue
            if abort_due_to is not None:
                self.emit({
                    "id": number,
                    "result": {
                        "content": [{
                            "type": "text",
                            "text": (
                                f"Aborted {name}: earlier {abort_due_to} in the same in-flight burst failed; "
                                "nothing was sent."
                            ),
                        }],
                        "isError": True,
                    },
                })
                continue
            failed = self.call(number, name, args)
            if failed and _is_mutating(name):
                with self._lock:
                    if lane.queue and lane.failed_mutation is None:
                        lane.failed_mutation = str(name)

    def opened(self, number: object, connection: client.Connection) -> None:
        """Note a call's connection, ending it unused when its cancel came first."""
        with self._lock:
            self._open[number] = connection
            cancelled = number in self._cancelled
        if cancelled:
            connection.interrupt()

    def cancel(self, number: object) -> None:
        """Closing a call's connection ends it in the service; its result is dropped."""
        with self._lock:
            self._cancelled.add(number)
            connection = self._open.get(number)
        if connection is not None:
            connection.interrupt()

    def handle(self, message: Mapping[str, object]) -> None:
        number, method = message.get("id"), message.get("method")
        params = message.get("params") or {}
        if method == "initialize":
            name = str((params.get("clientInfo") or {}).get("name") or "mcp")
            self._agent = f"{name}:{os.getpid()}"
            self.emit({"id": number, "result": {
                "protocolVersion": params.get("protocolVersion") or _PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "macos-harness", "version": __version__},
                "instructions": _INSTRUCTIONS,
            }})
        elif method == "tools/list":
            self.emit({"id": number, "result": {"tools": [
                {"name": tool.name, "description": tool.description, "inputSchema": tool.schema(),
                 "annotations": {"title": tool.label, "readOnlyHint": tool.approval == "read"}}
                for tool in TOOLS
            ]}})
        elif method == "tools/call":
            self._enqueue(number, params.get("name"), params.get("arguments") or {})
        elif method == "notifications/cancelled":
            self.cancel(params.get("requestId"))
        elif method == "ping":
            self.emit({"id": number, "result": {}})
        elif number is not None:
            self.emit({"id": number, "error": {"code": -32601, "message": f"Unknown method {method}"}})


def serve_stdio() -> int:
    server = Server()
    for line in sys.stdin:
        if line.strip():
            server.handle(json.loads(line))
    return 0
