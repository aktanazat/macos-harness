"""One long-lived process that every agent on this Mac shares.

It renders every screenshot, since macOS answers one capturing process per
executable (`capture._owns_capture`); it runs typed calls in warm workers, one
per agent and app (`worker`), with the next worker always loaded; and it keeps
each window's look before an agent's last input, so a wait in a later process
still measures from it.

``agent-screen serve`` starts it under launchd and stays its parent, so macOS
credits that app's Accessibility and Screen Recording grants to it and its
workers. The socket is the user's alone.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import objc

from . import capture
from ._paths import config_dir
from .client import RESTARTING, socket_path, system_prompts
from .errors import ErrorCode, MacOSError
from .tools import TOOLS

# A worker holds about 60 MB and a pointer helper process; with the next one
# always loaded, ending an idle one costs its agent nothing but that memory back.
_IDLE_SECONDS = 600.0
# How long a stopping service still tells late requests that they did not run.
_LAST_WORDS = 0.5
_TEMP_SCREENSHOT_AGE = 3600.0
# asyncio stops at 64 KB a line unless told more; a reply can carry a whole table or window.
_LINE = sys.maxsize
_PACKAGE = Path(__file__).parent


def _child_mtime(path: Path) -> float:
    with contextlib.suppress(OSError):
        return path.lstat().st_mtime
    return 0.0


def _clean_temp_screenshots(temp_dir: Path | None = None, *, max_age_s: float = _TEMP_SCREENSHOT_AGE) -> None:
    """Remove `$TMPDIR/macos-harness-*` temp screenshot directories and PNGs
    older than `max_age_s` (default 1 hour), leaving `macos-harness-state`,
    VM copies, and lock files untouched."""
    root = temp_dir if temp_dir is not None else Path(tempfile.gettempdir())
    cutoff = time.time() - max_age_s
    entries: list[Path] = []
    with contextlib.suppress(OSError):
        entries = list(root.iterdir())
    for entry in entries:
        name = entry.name
        if not name.startswith("macos-harness-") or name == "macos-harness-state" or name.startswith("macos-harness-copy-"):
            continue
        with contextlib.suppress(OSError):
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if entry.stat().st_mtime >= cutoff:
                    continue
                newest = max((_child_mtime(child) for child in entry.rglob("*")), default=0.0)
                if newest < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
            elif entry.is_file() and name.endswith((".png", ".png.json")) and entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)


def _log(message: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, file=sys.stderr, flush=True)


def _stamp() -> tuple[tuple[str, int, int], ...]:
    """The package's sources as they stand on disk."""
    return tuple(
        (path.name, info.st_mtime_ns, info.st_size)
        for path in sorted(_PACKAGE.glob("*.py")) for info in (path.stat(),)
    )


def _runs(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (OSError, OverflowError):
        return False
    return pid > 0


def _error(message: str, code: str) -> dict[str, object]:
    return {"ok": False, "error": {"code": code, "message": message}, "receipt": None, "text": message}


# How long a call runs before the service looks for a prompt that holds it up.
_PROMPT_SECONDS = 5.0
# What macOS calls this service in its prompts: the app that started it.
_ASKS_AS = "agent-screen"
# The process that shows permission prompts; passwords are asked by others, and are nobody's business here.
_PROMPTER = "UserNotificationCenter"


def _guarded(request: dict[str, object]) -> bool:
    """Whether a call reads other apps' files or scripts them, and waits for nothing else."""
    if request.get("verb") == "data":
        return not str((request.get("args") or {}).get("action")).startswith("wait")
    return request.get("verb") in ("script", "shortcut")


class _NeedsPermission(Exception):
    """macOS asks the person whether a call may go on."""


# Seconds a cancelled worker gets to put things back; a tour cut short starts
# the app again as it was, which takes a quit and a launch.
_CLOSING = 2.0
_CLOSING_TOUR = 20.0


class Worker:
    """One `worker` process and the pipe to it."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.held = False
        self.closing = _CLOSING

    @classmethod
    async def start(cls) -> Worker:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "macos_harness.worker",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=_LINE,
        )
        worker = cls(process)
        if not await process.stdout.readline():
            raise MacOSError(f"A Mac worker did not start (exit {await process.wait()})", code="service.worker")
        return worker

    async def ask(self, request: dict[str, object]) -> dict[str, object]:
        self.closing = _CLOSING_TOUR if request.get("verb") == "tour" else _CLOSING
        self.process.stdin.write(json.dumps(request, separators=(",", ":")).encode() + b"\n")
        await self.process.stdin.drain()
        line = await self.process.stdout.readline()
        if not line:
            raise ConnectionResetError(f"exit {await self.process.wait()}")
        # Python writes Infinity and NaN, which are not JSON to other clients.
        reply = json.loads(line, parse_constant=str)
        self.held = reply.get("hold") is True
        return reply

    async def end(self) -> None:
        """Let it close its helpers, then make sure it is gone."""
        with contextlib.suppress(ProcessLookupError):
            self.process.terminate()
        try:
            await asyncio.wait_for(self.process.wait(), self.closing)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                self.process.kill()
            await self.process.wait()


@dataclass
class Lane:
    """One agent's calls on one app: they run in the order they came."""

    turn: asyncio.Lock = field(default_factory=asyncio.Lock)
    worker: Worker | None = None
    waiting: int = 0
    used: float = field(default_factory=time.monotonic)
    # The process whose agent calls here.
    host: int = 0

    def holding(self) -> bool:
        """Whether a route recording or watch lives in the worker and its
        agent is still there to finish it."""
        return self.worker is not None and self.worker.held and _runs(self.host)


class Service:
    def __init__(self) -> None:
        self.lanes: dict[tuple[str, str], Lane] = {}
        self.pictures: dict[tuple[str, int], tuple[dict[str, object], bytes, float]] = {}
        self.calls: set[asyncio.Task[None]] = set()
        self.spare: asyncio.Task[Worker] | None = None
        self.ending: set[asyncio.Task[None]] = set()
        self.loaded = _stamp()
        self.over = asyncio.Event()
        self.catalogs: dict[int | None, capture.WindowCatalog] = {}
        self._catalogs_lock = threading.Lock()

    # --- workers --------------------------------------------------------

    def load_spare(self) -> None:
        self.spare = asyncio.create_task(Worker.start())

    async def next_worker(self) -> Worker:
        """The loaded worker, with another one loading in its place. A caller
        cancelled while it loads leaves it to be ended, never forgotten."""
        coming = self.spare or asyncio.create_task(Worker.start())
        self.load_spare()
        try:
            return await asyncio.shield(coming)
        except asyncio.CancelledError:
            self.discard(coming)
            raise

    def discard(self, coming: asyncio.Task[Worker]) -> None:
        async def end() -> None:
            with contextlib.suppress(MacOSError):
                await (await coming).end()

        ending = asyncio.create_task(end())
        self.ending.add(ending)
        ending.add_done_callback(self.ending.discard)

    async def tool(self, request: dict[str, object]) -> dict[str, object]:
        key = (str(request.get("agent_id")), str(request.get("app") or "").casefold())
        lane = self.lanes.setdefault(key, Lane())
        lane.waiting += 1
        lane.host = int(request.get("host") or 0)
        try:
            async with lane.turn:
                if lane.worker is None or lane.worker.process.returncode is not None:
                    lane.worker = await self.next_worker()
                worker = lane.worker
                try:
                    return await self.asked(worker, request)
                except (ConnectionError, ValueError) as exc:
                    # Its pipe may still hold part of this reply, which the next call would take for its own.
                    lane.worker = None
                    await worker.end()
                    return _error(
                        f"The worker for this app ended during {request.get('verb')} ({exc}). Whether input was "
                        "sent is unknown; read the app before trying again.", "service.worker",
                    )
                except _NeedsPermission as exc:
                    lane.worker = None
                    await worker.end()
                    return _error(str(exc), "service.permission")
                except asyncio.CancelledError:
                    lane.worker = None
                    await asyncio.shield(worker.end())
                    raise
        finally:
            lane.waiting -= 1
            lane.used = time.monotonic()

    async def asked(self, worker: Worker, request: dict[str, object]) -> dict[str, object]:
        """The worker's reply. A call macOS holds up to ask whether this
        service may do it never replies, and its agent cannot see the prompt:
        one still running once such a prompt is open ends with what it asks."""
        began = time.time()
        asking = asyncio.create_task(worker.ask(request))
        try:
            while not (await asyncio.wait({asking}, timeout=_PROMPT_SECONDS))[0]:
                # A prompt from before the call holds up only what reads files or scripts apps.
                since = 0.0 if _guarded(request) else began
                for prompt in system_prompts():
                    if prompt["owner"] != _PROMPTER or prompt["since"] < since:
                        continue
                    said = await self.prompt(prompt["window_id"])
                    if f"“{_ASKS_AS}”" in said and not asking.done():
                        raise _NeedsPermission(
                            f"macOS holds up this {request.get('verb')} call until its prompt is answered, so the "
                            "call was stopped. Whether to allow it is the person's; the prompt stays open. Call "
                            f"again once it is answered.\n{said}"
                        )
            return asking.result()
        finally:
            if not asking.done():
                asking.cancel()
                with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                    await asking

    async def prompt(self, window_id: int) -> str:
        """What the permission prompt in ``window_id`` says, with its buttons."""
        worker = await self.next_worker()
        try:
            reply = await worker.ask({
                "op": "tool", "verb": "state", "app": _PROMPTER, "agent_id": "macos-harness:prompt",
                "args": {"window_id": window_id, "diff": False},
            })
        except (ConnectionError, ValueError):
            return ""
        finally:
            await worker.end()
        return str(reply["result"]["text"]) if reply.get("ok") is True else ""

    async def retire_idle(self) -> None:
        """End workers, and forget pictures, that nobody has used for a while."""
        while True:
            await asyncio.sleep(_IDLE_SECONDS / 10)
            old = time.monotonic() - _IDLE_SECONDS
            for key, lane in list(self.lanes.items()):
                if lane.waiting or lane.used > old or lane.holding():
                    continue
                del self.lanes[key]
                if lane.worker is not None:
                    await lane.worker.end()
            with self._catalogs_lock:
                self.catalogs.clear()
            await asyncio.to_thread(_clean_temp_screenshots)
            self.renew()
            self.pictures = {key: held for key, held in self.pictures.items() if held[2] > old}

    # --- pictures -------------------------------------------------------

    def render(self, request: dict[str, object]) -> tuple[dict[str, object], bytes]:
        """Take one picture; runs on a thread of its own."""
        with self._catalogs_lock:
            catalog = self.catalogs.setdefault(request.get("window_id"), capture.WindowCatalog())
        with objc.autorelease_pool():
            return capture.to_wire(capture.render(request, catalog))

    # --- clients --------------------------------------------------------

    async def answer(self, request: dict[str, object], pixels: bytes) -> tuple[dict[str, object], bytes]:
        match request.get("op"):
            case "tool":
                return await self.tool(request), b""
            case "capture":
                try:
                    head, rows = await asyncio.to_thread(self.render, request)
                except MacOSError as exc:
                    return {"ok": False, "error": exc.to_json()}, b""
                return {"ok": True, **head}, rows
            case "hold":
                self.pictures[str(request["agent_id"]), int(request["window_id"])] = (
                    request["picture"], pixels, time.monotonic()
                )
                return {"ok": True}, b""
            case "held":
                found = self.pictures.pop((str(request["agent_id"]), int(request["window_id"])), None)
                return ({"ok": True, "picture": None}, b"") if found is None else (
                    {"ok": True, "picture": found[0]}, found[1]
                )
            case "status":
                return {
                    "ok": True, "pid": os.getpid(), "calls": len(self.calls),
                    "new_code_waits_on": self.holders() if self.loaded != _stamp() else [],
                    "workers": [
                        {"agent": agent, "app": app, "pid": lane.worker.process.pid}
                        for (agent, app), lane in self.lanes.items() if lane.worker is not None
                    ],
                }, b""
        return _error(f"Unknown request {request.get('op')!r}", ErrorCode.BAD_REQUEST), b""

    async def serve_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Greet one client, so it knows its requests are read, and answer each
        as soon as it is done. A client that goes away takes its open calls
        with it."""
        writer.write(json.dumps({"service": os.getpid()}).encode() + b"\n")
        mine: dict[object, asyncio.Task[None]] = {}

        async def respond(request: dict[str, object], pixels: bytes) -> None:
            try:
                if self.over.is_set():
                    reply, rows = _error("The service is restarting; this did not run", RESTARTING), b""
                else:
                    reply, rows = await self.answer(request, pixels)
            except (KeyError, TypeError, ValueError) as exc:
                reply, rows = _error(f"{type(exc).__name__}: {exc}", ErrorCode.BAD_REQUEST), b""
            except MacOSError as exc:
                reply, rows = _error(str(exc), exc.code), b""
            except Exception as exc:  # noqa: BLE001 - an unanswered request hangs its client
                _log(f"{request.get('op')}: {type(exc).__name__}: {exc}")
                reply, rows = _error(f"{type(exc).__name__}: {exc}", "internal"), b""
            head = {**reply, "id": request.get("id")}
            if rows:
                head["bytes"] = len(rows)
            # One write, so two replies never interleave.
            writer.write(json.dumps(head, separators=(",", ":")).encode() + b"\n" + rows)
            await writer.drain()

        try:
            while line := await reader.readline():
                request = json.loads(line)
                pixels = await reader.readexactly(size) if (size := request.get("bytes", 0)) else b""
                if request.get("op") == "cancel":
                    if task := mine.get(request.get("target")):
                        task.cancel()
                    continue
                task = asyncio.create_task(respond(request, pixels))
                number = request.get("id")
                mine[number] = task
                if not self.over.is_set():
                    self.calls.add(task)
                    task.add_done_callback(self.finished)
                task.add_done_callback(lambda _done, number=number: mine.pop(number, None))
        except (ConnectionError, ValueError, asyncio.IncompleteReadError):
            pass
        finally:
            for task in list(mine.values()):
                task.cancel()
            writer.close()
            self.renew()

    def finished(self, call: asyncio.Task[None]) -> None:
        self.calls.discard(call)
        self.renew()

    def renew(self) -> None:
        """Stop between calls once the harness's code changed on disk; launchd
        starts the new code. While any call runs, or a route is being recorded or
        watched, which lives in its worker, the loaded code goes on serving."""
        if not self.calls and not self.holders() and self.loaded != _stamp():
            self.over.set()

    def holders(self) -> list[str]:
        return [f"{agent} in {app}" for (agent, app), lane in self.lanes.items() if lane.holding()]

    async def run(self) -> int:
        path = socket_path()
        path.unlink(missing_ok=True)
        old = os.umask(0o077)
        try:
            server = await asyncio.start_unix_server(self.serve_client, path, limit=_LINE)
        finally:
            os.umask(old)
        listed = config_dir() / "tools.json"
        fresh = listed.with_suffix(".tmp")
        fresh.write_text(json.dumps([tool.to_json() for tool in TOOLS]))
        fresh.replace(listed)
        self.load_spare()
        idle = asyncio.create_task(self.retire_idle())
        loop = asyncio.get_running_loop()
        for number in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(number, self.over.set)
        _log(f"listening on {path}")
        await self.over.wait()
        while self.calls:
            _log(f"finishing {len(self.calls)} calls")
            await asyncio.wait(list(self.calls))
        await asyncio.sleep(_LAST_WORDS)
        server.close()
        path.unlink(missing_ok=True)
        idle.cancel()
        workers = [lane.worker for lane in self.lanes.values() if lane.worker is not None]
        if self.spare is not None:
            with contextlib.suppress(MacOSError):
                workers.append(await self.spare)
        await asyncio.gather(*(worker.end() for worker in workers), *self.ending)
        return 0


def _end_with_parent(loop: asyncio.AbstractEventLoop, over: asyncio.Event) -> None:
    """Stop once stdin closes: agent-screen holds its other end, so the
    service never outlives the app whose grants it runs on."""
    os.set_blocking(0, False)

    def readable() -> None:
        if not os.read(0, 4096):
            loop.remove_reader(0)
            over.set()

    loop.add_reader(0, readable)


def serve(*, with_parent: bool) -> int:
    """Run until told to stop, or until the harness's code changed on disk;
    launchd then starts the new code."""
    directory = config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    lock = os.open(directory / "service.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _log("another service is already running")
        return 1
    if not capture._owns_capture():
        _log("another process of this Python renders screenshots; using screencapture until it exits")

    async def main() -> int:
        service = Service()
        if with_parent:
            _end_with_parent(asyncio.get_running_loop(), service.over)
        return await service.run()

    return asyncio.run(main())
