"""Talking to the shared service (`service.Service`) over its socket.

Kept free of PyObjC, so ``macos-harness call`` and ``mcp`` start in the time
Python does. A message is one JSON line; one that carries pixels says how many
``bytes`` follow it.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Self

from ._paths import config_dir
from .errors import ErrorCode, MacOSError

LABEL = "dev.aktan.mac-service"
# The code of a request the service turned away unrun because it is stopping.
RESTARTING = "service.restarting"
# launchd starts a job again within its ten second throttle.
_RESTART_SECONDS = 15.0
_GREETING_SECONDS = 5.0


def socket_path() -> Path:
    return config_dir() / "service.sock"


def _agent_plist() -> Path:
    return Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


class Connection:
    """One client's line to the service. Closing it cancels its open calls."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._stream = sock.makefile("rb")
        self._next = 0
        self._interrupted = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._stream.close()
        self._sock.close()

    def interrupt(self) -> None:
        """End the line while another thread waits on it."""
        self._interrupted = True
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)

    def send(self, message: dict[str, object], pixels: bytes = b"") -> int:
        self._next += 1
        head = {**message, "id": self._next}
        if pixels:
            head["bytes"] = len(pixels)
        self._sock.sendall(json.dumps(head, separators=(",", ":")).encode() + b"\n" + pixels)
        return self._next

    def receive(self) -> tuple[dict[str, object], bytes]:
        line = self._stream.readline()
        if not line.endswith(b"\n"):
            raise ConnectionResetError("the service closed the connection")
        reply = json.loads(line)
        size = reply.get("bytes", 0)
        pixels = self._stream.read(size) if size else b""
        if len(pixels) != size:
            raise ConnectionResetError("the service closed the connection")
        return reply, pixels

    def ask(self, message: dict[str, object], pixels: bytes = b"") -> tuple[dict[str, object], bytes]:
        self.send(message, pixels)
        return self.receive()


def connect() -> Connection | None:
    """A connection the service greeted, else None: one it never took up
    before stopping has read no request."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(str(socket_path()))
    except OSError:
        sock.close()
        return None
    connection = Connection(sock)
    try:
        # A running service greets within a millisecond; one that hangs must not hang its callers.
        sock.settimeout(_GREETING_SECONDS)
        connection.receive()
        sock.settimeout(None)
    except OSError:
        connection.close()
        return None
    return connection


def reach() -> Connection:
    """A connection, starting the installed service again when it is down."""
    found = connect()
    if found is not None:
        return found
    if not _agent_plist().exists():
        raise MacOSError(
            "The shared Mac service is not installed; run native/agent-screen/install.sh in the macos-harness checkout",
            code="service.missing",
        )
    domain = f"gui/{os.getuid()}"
    started = subprocess.run(
        ["/bin/launchctl", "kickstart", f"{domain}/{LABEL}"], capture_output=True, check=False
    )
    if started.returncode != 0:
        # Installed but not loaded, as before a first login after installing it.
        subprocess.run(
            ["/bin/launchctl", "bootstrap", domain, str(_agent_plist())], capture_output=True, check=False
        )
    end = time.monotonic() + _RESTART_SECONDS
    while time.monotonic() < end:
        found = connect()
        if found is not None:
            return found
        time.sleep(0.05)
    raise MacOSError(
        "The shared Mac service did not start; its log is ~/Library/Logs/agent-screen/service.log",
        code="service.down",
    )


def request(verb: str, app: str | None, agent_id: str, args: dict[str, object]) -> dict[str, object]:
    """One tool call as `worker.run` takes it."""
    args = dict(args)
    return {
        "verb": verb, "app": app, "agent_id": agent_id,
        "expect": args.pop("expect", None), "after": args.pop("after", None), "args": args,
    }


def call(
    verb: str, app: str | None, agent_id: str, args: dict[str, object],
    opened: Callable[[Connection], None] = lambda connection: None, host: int | None = None,
    *, reach_fn: Callable[[], Connection] | None = None,
) -> dict[str, object]:
    """Run one tool and return its reply; `worker.answer` shapes it. ``host``
    is the process that lives as long as the agent does, this one unless given.
    ``opened`` is handed the connection, whose `interrupt` cancels the call."""
    message = {"op": "tool", "host": host or os.getpid(), **request(verb, app, agent_id, args)}
    retried = False
    while True:
        connect_now = reach if reach_fn is None else reach_fn
        with connect_now() as connection:
            opened(connection)
            try:
                reply = connection.ask(message)[0]
            except ConnectionError as exc:
                if not connection._interrupted and not retried:
                    from .tools import BY_VERB

                    tool = BY_VERB.get(verb)
                    if tool is not None and tool.approval == "read":
                        retried = True
                        continue
                raise MacOSError(
                    f"The shared Mac service went away during {verb}. Whether input was sent is unknown; "
                    "read the app before trying again",
                    code="service.down",
                ) from exc
        if reply.get("ok") is True or reply["error"]["code"] != RESTARTING:
            return reply
        time.sleep(0.05)


def failed(reply: dict[str, object]) -> bool:
    return reply.get("ok") is not True or bool(reply["result"].get("failed"))


def shown(reply: dict[str, object]) -> tuple[str, str | None]:
    """What the agent reads of a reply: its text and its picture's path."""
    if reply.get("ok") is not True:
        return str(reply.get("text") or reply.get("error")), None
    result = reply["result"]
    return str(result["text"]), result.get("image")


def printed(reply: dict[str, object]) -> str:
    """A reply as a shell prints it."""
    text, picture = shown(reply)
    return text if picture is None or picture in text else f"{text}\nPicture: {picture}"


def status() -> dict[str, object]:
    """The shared service as it runs now, for ``doctor``."""
    connection = connect()
    if connection is None:
        return {"status": "not running" if _agent_plist().exists() else "not installed"}
    with connection:
        answer = connection.ask({"op": "status"})[0]
    if answer.get("ok") is not True:
        return {"status": "restarting"}
    return {
        "status": "active", "pid": answer["pid"], "workers": len(answer["workers"]),
        "new_code_waits_on": answer["new_code_waits_on"],
    }


def system_prompts() -> list[dict[str, object]]:
    """The windows of macOS's own prompts open now, as agent-screen lists them:
    ``window_id``, ``owner``, ``title``, ``since`` and whose each is. A list
    its writer left behind says nothing."""
    try:
        listed = json.loads(Path("~/.agent-display/popups.json").expanduser().read_text())
        os.kill(int(listed["companion_pid"]), 0)
        return list(listed["popups"])
    except (OSError, ValueError, KeyError, TypeError):
        return []


def agents() -> list[dict[str, object]]:
    """Each agent's warm worker in the service, with its app; none without a service."""
    connection = connect()
    if connection is None:
        return []
    with connection:
        answer = connection.ask({"op": "status"})[0]
    return list(answer.get("workers") or ()) if answer.get("ok") is True else []


def capture(request: dict[str, object]) -> tuple[dict[str, object], bytes] | None:
    """A picture the service renders, as its reply and raw BGRA rows, or None
    when there is no service to ask. A refusal raises as a local capture would."""
    connection = connect()
    if connection is None:
        return None
    with connection:
        try:
            reply, pixels = connection.ask({"op": "capture", **request})
        except (ConnectionError, ValueError):
            return None
    if reply.get("ok") is not True:
        error = reply["error"]
        if error["code"] == RESTARTING:
            return None
        raise MacOSError(error["message"], code=error.get("code", ErrorCode.AX_ERROR), details=error.get("details"))
    return reply, pixels


def hold(agent_id: str, window_id: int, picture: dict[str, object], pixels: bytes) -> None:
    """Keep the picture of a window an agent is about to change."""
    _tell({"op": "hold", "agent_id": agent_id, "window_id": window_id, "picture": picture}, pixels)


def held(agent_id: str, window_id: int) -> tuple[dict[str, object], bytes] | None:
    """Take back the picture `hold` kept, once."""
    answer = _tell({"op": "held", "agent_id": agent_id, "window_id": window_id})
    if answer is None or answer[0].get("picture") is None:
        return None
    return answer[0]["picture"], answer[1]


def _tell(message: dict[str, object], pixels: bytes = b"") -> tuple[dict[str, object], bytes] | None:
    """The service's answer, or None without one."""
    connection = connect()
    if connection is None:
        return None
    with connection:
        try:
            answer = connection.ask(message, pixels)
        except ConnectionError:
            return None
    return answer if answer[0].get("ok") is True else None
