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
from collections.abc import Mapping
from pathlib import Path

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


class Server:
    def __init__(self) -> None:
        self._agent = f"mcp:{os.getpid()}"
        self._writing = threading.Lock()
        self._open: dict[object, client.Connection] = {}
        self._cancelled: set[object] = set()

    def emit(self, message: Mapping[str, object]) -> None:
        with self._writing:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    def call(self, number: object, name: str, arguments: dict[str, object]) -> None:
        """Run one tool call and send its result, on a thread of its own."""
        tool = _BY_NAME.get(name)
        try:
            if tool is None:
                raise MacOSError(f"Unknown tool {name}", code="bad_request")
            arguments = dict(arguments)
            app = arguments.pop("app", None)
            reply = client.call(
                tool.verb, app, self._agent, arguments, lambda connection: self.opened(number, connection)
            )
            text, picture = client.shown(reply)
            content: list[dict[str, object]] = [{"type": "text", "text": text}]
            if picture is not None:
                data = base64.b64encode(Path(picture).read_bytes()).decode()
                content.append({"type": "image", "data": data, "mimeType": "image/png"})
            result = {"content": content, "isError": client.failed(reply)}
        except (MacOSError, OSError, ValueError) as exc:
            result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        self._open.pop(number, None)
        if number not in self._cancelled:
            self.emit({"id": number, "result": result})

    def opened(self, number: object, connection: client.Connection) -> None:
        """Note a call's connection, ending it unused when its cancel came first."""
        self._open[number] = connection
        if number in self._cancelled:
            connection.interrupt()

    def cancel(self, number: object) -> None:
        """Closing a call's connection ends it in the service; its result is dropped."""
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
            self._cancelled.discard(number)
            threading.Thread(
                target=self.call, args=(number, params.get("name"), params.get("arguments") or {}), daemon=True,
            ).start()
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
