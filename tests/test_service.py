"""The shared service, spoken to over its real socket by real clients.

Each test starts ``macos-harness serve`` in a home of its own and uses tools
that touch no app, so none needs a permission or a window.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
import Quartz

import macos_harness
from macos_harness import capture, client, worker
from macos_harness import service as service_module
from macos_harness.errors import ErrorCode, MacOSError
from macos_harness.state import AppState, Read, build_lines


@dataclass
class Running:
    process: subprocess.Popen[bytes]
    home: Path
    env: dict[str, str]

    def wait_for(self, condition: Callable[[], bool], what: str) -> None:
        end = time.monotonic() + 30
        while not condition():
            assert self.process.poll() is None or what.startswith("exit"), f"the service ended before {what}"
            assert time.monotonic() < end, f"no {what} in 30 s"
            time.sleep(0.01)

    def status(self) -> dict[str, object]:
        with client.connect() as line:
            return line.ask({"op": "status"})[0]


def _start(home: Path, env: dict[str, str]) -> Running:
    process = subprocess.Popen(
        [sys.executable, "-m", "macos_harness.cli", "serve", "--with-parent"], stdin=subprocess.PIPE, env=env,
    )
    running = Running(process, home, env)
    running.wait_for((home / "service.sock").exists, "socket")
    return running


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    # A socket's path holds 104 bytes; pytest's own folders are longer.
    path = Path(tempfile.mkdtemp(prefix="mhs", dir="/private/tmp"))
    monkeypatch.setenv("MACOS_HARNESS_HOME", str(path))
    yield path
    shutil.rmtree(path)


@pytest.fixture
def service(home: Path) -> Iterator[Running]:
    running = _start(home, dict(os.environ))
    yield running
    running.process.stdin.close()
    assert running.process.wait(timeout=30) == 0


def _wait_file(line: client.Connection, path: Path, agent: str) -> int:
    return line.send({
        "op": "tool", "verb": "data", "app": None, "agent_id": agent,
        "args": {"action": "wait_file", "path": str(path), "timeout": 25},
    })


def _info(line: client.Connection, path: Path, agent: str) -> dict[str, object]:
    return line.ask({
        "op": "tool", "verb": "data", "app": None, "agent_id": agent,
        "args": {"action": "wait_file", "path": str(path), "timeout": 5},
    })[0]


def test_a_call_that_waits_holds_up_only_its_own_agent(service: Running, tmp_path: Path) -> None:
    late, there = tmp_path / "late", tmp_path / "there"
    there.touch()
    with client.connect() as slow, client.connect() as quick:
        _wait_file(slow, late, "slow")
        assert _info(quick, there, "quick")["ok"] is True
        late.touch()
        assert slow.receive()[0]["ok"] is True


def test_calls_of_one_agent_on_one_app_finish_in_the_order_sent(service: Running, tmp_path: Path) -> None:
    late, there = tmp_path / "late", tmp_path / "there"
    there.touch()
    with client.connect() as line:
        first = _wait_file(line, late, "one")
        second = _wait_file(line, there, "one")
        late.touch()
        assert [line.receive()[0]["id"], line.receive()[0]["id"]] == [first, second]


def test_a_client_that_leaves_takes_its_call_with_it_and_the_next_call_works(
    service: Running, tmp_path: Path
) -> None:
    there = tmp_path / "there"
    there.touch()
    with client.connect() as line:
        _wait_file(line, tmp_path / "never", "one")
        service.wait_for(lambda: bool(service.status()["workers"]), "worker")
        worker = service.status()["workers"][0]["pid"]
    service.wait_for(lambda: not _alive(worker), "end of the cancelled worker")
    with client.connect() as line:
        assert _info(line, there, "one")["ok"] is True


def test_a_worker_that_died_between_calls_is_replaced_without_a_word(service: Running, tmp_path: Path) -> None:
    there = tmp_path / "there"
    there.touch()
    with client.connect() as line:
        assert _info(line, there, "one")["ok"] is True
        worker = service.status()["workers"][0]["pid"]
        os.kill(worker, signal.SIGKILL)
        service.wait_for(lambda: not _alive(worker), "end of the idle worker")
        assert _info(line, there, "one")["ok"] is True


def test_a_very_large_reply_arrives_whole_and_the_next_one_is_its_own(service: Running, tmp_path: Path) -> None:
    store, there = tmp_path / "big.db", tmp_path / "there"
    there.touch()
    with sqlite3.connect(store) as made:
        made.execute("create table t as select replace(hex(zeroblob(18000000)), '00', 'ab') as x")
    made.close()
    with client.connect() as line:
        big = line.ask({"op": "tool", "verb": "data", "app": None, "agent_id": "one", "args": {
            "action": "query_sqlite", "path": str(store), "sql": "select x from t",
        }})[0]
        assert len(big["result"]["data"][0]["x"]) == 36_000_000
        assert str(there) in _info(line, there, "one")["result"]["text"]


def test_a_number_json_cannot_write_reaches_every_client_as_text(service: Running, tmp_path: Path) -> None:
    store = tmp_path / "s.db"
    sqlite3.connect(store).close()

    def refuse(token: str) -> None:
        raise AssertionError(f"{token} is not JSON")

    with client.connect() as line:
        line.send({"op": "tool", "verb": "data", "app": None, "agent_id": "one", "args": {
            "action": "query_sqlite", "path": str(store), "sql": "select 1e999 as x",
        }})
        reply = json.loads(line._stream.readline(), parse_constant=refuse)
    assert reply["result"]["data"] == [{"x": "Infinity"}]


def test_cancelling_while_workers_load_leaves_none_behind(service: Running, tmp_path: Path) -> None:
    for agent in ("a", "b", "c"):
        with client.connect() as line:
            _wait_file(line, tmp_path / "never", agent)
    service.wait_for(lambda: service.status()["calls"] == 1, "end of the cancelled calls")
    service.wait_for(lambda: len(_children(service.process.pid)) == 1, "only the spare worker")


def test_an_mcp_cancel_that_comes_first_stops_the_call_before_it_is_sent(home: Path) -> None:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(home / "service.sock"))
    listener.listen()
    with listener, subprocess.Popen(
        [sys.executable, "-m", "macos_harness.cli", "mcp"], env=dict(os.environ),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as mcp:
        for message in (
            {"id": 1, "method": "tools/call", "params": {"name": "mac_key", "arguments": {"app": "X", "key": "a"}}},
            {"method": "notifications/cancelled", "params": {"requestId": 1}},
            {"id": 2, "method": "ping"},
        ):
            mcp.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        mcp.stdin.flush()
        assert json.loads(mcp.stdout.readline())["id"] == 2
        taken, _ = listener.accept()
        with taken:
            taken.sendall(b'{"service": 1}\n')
            assert taken.recv(4096) == b""
        mcp.stdin.close()


def test_a_worker_that_dies_is_reported_and_replaced(service: Running, tmp_path: Path) -> None:
    there = tmp_path / "there"
    there.touch()
    with client.connect() as line:
        _wait_file(line, tmp_path / "never", "one")
        service.wait_for(lambda: bool(service.status()["workers"]), "worker")
        os.kill(service.status()["workers"][0]["pid"], signal.SIGKILL)
        reply = line.receive()[0]
        assert (reply["ok"], reply["error"]["code"]) == (False, "service.worker")
        assert _info(line, there, "one")["ok"] is True


def test_the_service_and_its_workers_end_with_the_app_that_started_it(home: Path, tmp_path: Path) -> None:
    there = tmp_path / "there"
    there.touch()
    running = _start(home, dict(os.environ))
    with client.connect() as line:
        _info(line, there, "one")
    worker = running.status()["workers"][0]["pid"]
    running.process.stdin.close()
    assert running.process.wait(timeout=30) == 0
    assert not _alive(worker)
    assert client.connect() is None


def test_new_code_on_disk_waits_for_running_calls_and_refuses_late_ones_unrun(home: Path, tmp_path: Path) -> None:
    late = tmp_path / "late"
    source = tmp_path / "code/macos_harness"
    shutil.copytree(Path(macos_harness.__file__).parent, source)
    running = _start(home, {**os.environ, "PYTHONPATH": str(source.parent)})
    with client.connect() as busy, client.connect() as other:
        _wait_file(busy, late, "busy")
        (source / "worker.py").write_text((source / "worker.py").read_text() + "\n")
        assert other.ask({"op": "status"})[0]["ok"] is True
        late.touch()
        assert busy.receive()[0]["ok"] is True
        assert other.ask({"op": "status"})[0]["error"]["code"] == client.RESTARTING
    running.process.stdin.close()
    assert running.process.wait(timeout=30) == 0


def test_a_call_running_when_the_service_is_told_to_stop_still_gets_its_reply(home: Path, tmp_path: Path) -> None:
    late = tmp_path / "late"
    running = _start(home, dict(os.environ))
    with client.connect() as line:
        _wait_file(line, late, "one")
        running.wait_for(lambda: bool(running.status()["workers"]), "worker")
        running.process.send_signal(signal.SIGTERM)
        running.wait_for(lambda: client.status()["status"] == "restarting", "restarting status")
        assert (home / "service.sock").exists()
        with client.connect() as late_client:
            refused = late_client.ask({"op": "status"})[0]
            assert refused["error"]["code"] == client.RESTARTING
        late.touch()
        assert line.receive()[0]["ok"] is True
    running.wait_for(lambda: not (home / "service.sock").exists(), "closed socket after drain")
    assert running.process.wait(timeout=30) == 0


@pytest.mark.parametrize("agent_lives", [True, False], ids=["while its agent runs", "not once its agent is gone"])
def test_new_code_waits_for_an_open_recording(home: Path, tmp_path: Path, agent_lives: bool) -> None:
    source = tmp_path / "code/macos_harness"
    shutil.copytree(Path(macos_harness.__file__).parent, source)
    held = (source / "worker.py").read_text().replace("if session.holding():", "if True:")
    (source / "worker.py").write_text(held)
    running = _start(home, {**os.environ, "PYTHONPATH": str(source.parent)})
    gone = subprocess.Popen(["/usr/bin/true"])
    gone.wait()
    with client.connect() as line:
        line.ask({"op": "tool", "verb": "data", "app": None, "agent_id": "one", "args": {"action": "shortcuts"},
                  "host": os.getpid() if agent_lives else gone.pid})
    (source / "tools.py").write_text((source / "tools.py").read_text() + "\n")
    if agent_lives:
        assert running.status()["new_code_waits_on"] == ["one in "]
        assert running.status()["new_code_waits_on"] == ["one in "]
    else:
        client.status()
        running.wait_for(lambda: running.process.poll() is not None, "exit for the new code")
    running.process.stdin.close()
    assert running.process.wait(timeout=30) == 0


def test_a_second_service_leaves_the_first_one_answering(service: Running) -> None:
    second = subprocess.run(
        [sys.executable, "-m", "macos_harness.cli", "serve"], env=service.env, capture_output=True, timeout=30,
        check=False,
    )
    assert second.returncode == 1
    assert service.status()["pid"] == service.process.pid


def test_an_mcp_client_lists_and_calls_the_tools(service: Running, tmp_path: Path) -> None:
    there = tmp_path / "there"
    there.touch()
    messages = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "t"}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
    ]
    call = {"id": 3, "method": "tools/call", "params": {
        "name": "mac_data", "arguments": {"action": "wait_file", "path": str(there)},
    }}
    with subprocess.Popen(
        [sys.executable, "-m", "macos_harness.cli", "mcp"], env=service.env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as mcp:
        for message in (*messages, call):
            mcp.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        mcp.stdin.flush()
        hello, tools, result = (json.loads(mcp.stdout.readline()) for _ in range(3))
        mcp.stdin.close()
    assert hello["result"]["protocolVersion"] == "2025-06-18"
    assert {"mac_state", "mac_press", "mac_launch", "mac_scroll"} <= {t["name"] for t in tools["result"]["tools"]}
    assert result["result"]["isError"] is False
    assert str(there) in result["result"]["content"][0]["text"]


def test_a_picture_from_before_an_input_goes_to_that_agents_next_wait_once(service: Running) -> None:
    client.hold("one", 7, {"taken": 1.5}, b"pixels")
    assert client.held("two", 7) is None
    assert client.held("one", 7) == ({"taken": 1.5}, b"pixels")
    assert client.held("one", 7) is None


def test_a_tool_error_reaches_the_shell_as_text_and_a_failing_exit(service: Running) -> None:
    ran = subprocess.run(
        [sys.executable, "-m", "macos_harness.cli", "call", "press", "NoSuchApp", '{"nonsense": 1}'],
        env=service.env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert ran.returncode == 1
    assert "Unknown arguments: nonsense. It takes " in ran.stdout
    assert "state_id" in ran.stdout


def test_a_picture_crosses_to_another_process_with_the_same_pixels() -> None:
    rows = bytes(
        channel for pixel in range(6) for channel in (pixel * 40, 255 - pixel * 40, pixel * 20, 255)
    )
    fields = {"width": 3, "height": 2, "bounds": {"x": 1.0, "y": 2.0, "width": 3.0, "height": 2.0},
              "on_screen": True, "captured_at": 5.0}
    taken = capture.from_wire(fields, rows)
    assert (Quartz.CGImageGetWidth(taken.image), Quartz.CGImageGetHeight(taken.image)) == (3, 2)
    assert capture.to_wire(taken) == (fields, rows)


_DOCUMENT = "\n".join(f"line {n}" for n in range(200))


@pytest.mark.parametrize(
    ("before", "after", "shown"),
    [
        pytest.param(
            _DOCUMENT, _DOCUMENT.replace("line 5\n", "line 5\nnew words\n", 1),
            r'line 5\nnew words\nline 6', id="only the words typed, with a little around them",
        ),
        pytest.param(None, _DOCUMENT, r'line 0\nline 1\n', id="the start of a text it had not seen"),
        pytest.param("short", "shorter", '= "shorter"', id="a short value whole"),
    ],
)
def test_an_actions_reply_quotes_what_changed_in_a_long_text_not_the_text(
    before: str | None, after: str, shown: str
) -> None:
    def line(value: str) -> str:
        return f"[7] textArea = {json.dumps(value)}"

    state = MacOSError("no window") if before is None else AppState(
        "", {}, complete=True, lines={7: line(before)}, seen={}, shows=(), on_show=None,
        owner=lambda _id: None, latest=lambda: Read({}, {}, True), marks={}, known={},
    )
    text = worker.brief("~" + line(after), state)
    assert shown in text
    assert len(text) < 400


def test_only_prompts_that_agents_raised_or_hid_are_told_to_agents(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """His own keychain prompt names a bank; agents have no business reading it."""
    monkeypatch.setenv("HOME", str(home))
    folder = home / ".agent-display"
    folder.mkdir()
    his = {"window_id": 9, "owner": "SecurityAgent", "title": "chase.com", "display": None, "agent_app_pid": None}
    hidden = {**his, "window_id": 10, "title": "", "display": "Agents"}
    raised = {**his, "window_id": 11, "title": "Allow?", "agent_app_pid": 5}
    (folder / "popups.json").write_text(json.dumps({"companion_pid": os.getpid(), "popups": [his, hidden, raised]}))
    told = "\n".join(worker.prompts())
    assert ("chase.com" in told, "window_id 10" in told, "window_id 11" in told) == (False, True, True)


class _Keypad:
    """An app read as `worker` reads one: a display, and buttons that are the
    same objects until ``rebuilt``, in one unnamed group or in rows of a table."""

    def __init__(self, *, rows: bool = False) -> None:
        self.shown, self.rows, self.elements = "0", rows, {name: object() for name in ("7", "8")}
        self.ids: dict[str, int] = {}
        self.seen: dict[int, str] = {}
        self.known: dict[int, str] = {}

    def nodes(self) -> list[dict[str, object]]:
        holder = [{"depth": 1, "role": "AXRow" if self.rows else "AXGroup"}]
        return [{"depth": 0, "role": "AXWindow", "title": "Keypad"}, *holder,
                {"depth": 2, "role": "AXStaticText", "description": "Display", "value": self.shown},
                *({"depth": 2, "role": "AXButton", "title": name} for name in self.elements)]

    def state(self, app: str, window_id: int | None = None) -> AppState:
        lines, _outside, _next, _slots = build_lines(self.nodes(), self.ids, len(self.ids) + 1, None, {}, "1")
        read, marks = {line.id: line.text for line in lines}, {line.id: line.mark for line in lines}
        return AppState("", {line.id: line.node for line in lines}, complete=True, lines=read, seen=self.seen,
                        shows=(), on_show=None, owner=lambda _id: None, latest=lambda: Read(read, marks, True),
                        marks=marks, known=self.known)

    def look(self) -> int:
        """Print the window; the id of its 7."""
        now = self.state("")
        self.seen, self.known = dict(now.lines), dict(now.marks)
        return next(number for number, line in now.lines.items() if '"7"' in line)

    def _element(self, match: dict[str, object]) -> object:
        return self.elements[match["title"]]


@pytest.mark.parametrize(("rows", "rebuilt", "found"), [
    pytest.param(False, False, True, id="the display changed"),
    pytest.param(False, True, False, id="another button took its place"),
    pytest.param(True, False, False, id="its table row changed"),
])
def test_a_batchs_id_holds_through_its_own_changes_only_for_the_same_control(
    rows: bool, rebuilt: bool, found: bool
) -> None:
    """Every keypad batch stopped at its second key: the display had changed."""
    app = _Keypad(rows=rows)
    seven = app.look()
    start = app.state("")
    held = app._element(start[seven])
    app.shown = "7"
    if rebuilt:
        app.elements["7"] = object()
    if found:
        assert worker.still(app, "Keypad", seven, None, start, held)["title"] == "7"
    else:
        with pytest.raises(MacOSError, match="since your last look"):
            worker.still(app, "Keypad", seven, None, start, held)


class _Window:
    """An app whose window holds ``controls``, and reads whole or not."""

    def __init__(self, *controls: dict[str, object], complete: bool = True) -> None:
        self.controls, self.complete = controls, complete

    def state(self, app: str, window_id: int | None = None, query: str | None = None) -> AppState:
        nodes = [{"depth": 0, "role": "AXWindow", "title": "Mail"}, *({"depth": 1, **node} for node in self.controls)]
        lines, _outside, _next, _slots = build_lines(nodes, {}, 1, None, {}, "1")
        read, marks = {line.id: line.text for line in lines}, {line.id: line.mark for line in lines}
        # As the real reader's, the matches lack the subrole a line may be labelled by.
        matches = {line.id: {key: value for key, value in line.node.items() if key != "subrole"} for line in lines}
        return AppState("", matches, complete=self.complete, lines=read, seen={},
                        shows=(), on_show=None, owner=lambda _id: None, latest=lambda: Read(read, marks, True),
                        marks=marks, known={})


_DELETE = {"role": "AXButton", "title": "Delete"}


@pytest.mark.parametrize(("control", "label"), [
    pytest.param(_DELETE, "Delete", id="title"),
    pytest.param({"role": "AXButton", "description": "Delete"}, "Delete", id="description"),
    pytest.param({"role": "AXButton", "subrole": "AXCloseButton"}, "CloseButton", id="kind of button"),
])
def test_any_label_the_state_shows_names_its_control(control: dict[str, object], label: str) -> None:
    window = _Window(control, {"role": "AXButton", "title": "Other"}, {"role": "AXStaticText", "value": label})
    found = worker.labelled(window, "Mail", {"title": label, "timeout": 0.01})
    assert found["role"] == "AXButton" and found.get("title") != "Other"


@pytest.mark.parametrize(("window", "refusal"), [
    pytest.param(_Window(_DELETE, {"role": "AXButton", "description": "Delete"}), "2 controls", id="two share it"),
    pytest.param(_Window(_DELETE, complete=False), "did not read", id="part of the window did not read"),
    pytest.param(_Window({"role": "AXButton", "title": "Delete All"}), "labelled exactly", id="only part of a label"),
])
def test_a_label_is_refused_unless_one_control_is_known_to_have_it(window: _Window, refusal: str) -> None:
    with pytest.raises(MacOSError, match=refusal):
        worker.labelled(window, "Mail", {"title": "Delete", "timeout": 0.01})


@pytest.mark.parametrize(("op", "key", "front", "hint"), [
    pytest.param("key", "cmd+s", 2, "saves a file it opened when that window is closed", id="shortcut behind"),
    pytest.param("key", "cmd+s", 1, None, id="shortcut in front"),
    pytest.param("key", "down", 2, None, id="plain key"),
    pytest.param("click", None, 2, "drops most clicks", id="click behind"),
    pytest.param("press", None, 2, None, id="press works behind"),
])
def test_an_input_macos_ignores_behind_other_apps_says_so(op: str, key: str | None, front: int, hint: str | None) -> None:
    """Agents tried ten ways to save after cmd+s silently did nothing."""
    mac = SimpleNamespace(frontmost=lambda: {"pid": front})
    said = worker._ignored(mac, {"receipt": {"op": op, "request": {"key": key}, "target": {"app": {"pid": 1}}}})
    assert (hint in said) if hint else said == ""


def test_an_apps_saved_flows_are_named_to_each_agent_once() -> None:
    """Agents did a saved flow by hand in every timed run: nothing said it existed."""
    saved = [{"name": "open-project", "steps": ['press "Projects"', "press <project>"]},
             {"name": "tasks-today", "steps": ['press "Tasks"']},
             {"name": "torn", "error": {"code": "bad_request"}}]
    session = worker.Session()
    first, second = (type("Agent", (), {
        "route": SimpleNamespace(list=lambda app: saved),
        "status": lambda self, app: {"app": {"pid": 7, "bundle_id": app, "path": None, "name": "App"}},
        "_bundle_info": lambda self, path: {},
    })() for _ in range(2))
    app = {"pid": 7, "bundle_id": "com.example.app"}
    told = worker.flows(session, first, app)
    assert told[1:] == ['- open-project: press "Projects", press <project>', '- tasks-today: press "Tasks"']
    assert worker.flows(session, first, app) == []
    assert worker.flows(session, second, app) == told


@pytest.mark.parametrize("on_screen", [False, True])
def test_an_app_with_no_window_open_still_names_its_saved_flows(on_screen: bool) -> None:
    """The flow that opens an app's window was never used: only a read window named the flows."""
    agent = type("Agent", (), {
        "route": SimpleNamespace(list=lambda app: [{"name": "open-main-window", "steps": ['status item "Open"']}]),
        "status": lambda self, app: {"app": {"pid": 7, "bundle_id": "com.example.app", "path": None, "name": "App"}},
        "_bundle_info": lambda self, path: {},
        "windows": lambda self, app: [{"window_id": 1, "title": "Main", "on_screen": on_screen}],
        "state": lambda self, app: (_ for _ in ()).throw(MacOSError("no window", code=ErrorCode.UNSUPPORTED_OP)),
    })()
    listed = worker.windows(worker.Session(), agent, "App", {})["text"]
    assert ("open-main-window" in listed) is not on_screen

    with pytest.raises(MacOSError, match="(?s)no window.*open-main-window"):
        worker.read_controls(worker.Session(), agent, "App", {})


def _children(pid: int) -> list[str]:
    return subprocess.run(["/usr/bin/pgrep", "-P", str(pid)], capture_output=True, text=True, check=False).stdout.split()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class _Field:
    """An app whose text field takes focus or not, and whose value can be set."""

    def __init__(self, failure: dict[str, object], *, settable: bool = True) -> None:
        self.failure, self.value, self.settable = failure, None, settable
        receipt = SimpleNamespace(op="set", duration_s=0.01, to_json=lambda: {"op": "set"})
        field = self

        def fill(value: str, *, app: str, element: object) -> None:
            raise MacOSError("fill could not confirm field focus within its deadline", details=field.failure)

        def put(value: str, *, app: str, element: object) -> SimpleNamespace:
            if not field.settable:
                raise MacOSError("AXValue did not converge to the requested value after set")
            field.value = value
            return receipt

        self.do = SimpleNamespace(fill=fill, set=put, toggle=None)


@pytest.mark.parametrize(("failure", "set_instead"), [
    pytest.param({"stage": "field focus", "reason": "nothing_typed"}, True, id="took no focus"),
    pytest.param({"stage": "text readback"}, False, id="typed but read back otherwise"),
    pytest.param({"stage": "field focus"}, False, id="something may have been typed"),
])
def test_a_field_that_takes_no_focus_gets_its_value_set_instead(failure: dict[str, object], set_instead: bool) -> None:
    """Cua bench: 55 sets failed on focus in apps behind others, each retried blindly, 12.6 s lost a time."""
    mac = _Field(failure)
    values = {"value": "LHP-C17", "element": {"role": "AXTextField"}}
    if set_instead:
        reply = worker.act(mac, "Chat", "set", values, None, {})
        assert mac.value == "LHP-C17" and "set through Accessibility" in reply["summary"]
        # A click is what macOS drops in an app behind others, the very case here.
        assert "mac_click" not in reply["summary"]
    else:
        with pytest.raises(MacOSError, match="field focus"):
            worker.act(mac, "Chat", "set", values, None, {})
        assert mac.value is None


def test_a_field_that_takes_neither_focus_nor_a_set_value_says_both() -> None:
    """In Safari a web field that drops focus also keeps its text through a set; the agent read only the set's error."""
    mac = _Field({"stage": "field focus", "reason": "nothing_typed"}, settable=False)
    with pytest.raises(MacOSError, match="AXValue did not converge.*took no keyboard focus.*did not take either"):
        worker.act(mac, "Safari", "set", {"value": "C-17", "element": {"role": "AXTextField"}}, None, {})


def test_a_picture_goes_where_the_agent_asks() -> None:
    """Agents passed a path to mac_see, were refused, and copied the picture in another call."""
    taken: dict[str, object] = {}

    def see(app: str, **how: object) -> dict[str, object]:
        taken.update(how)
        return {"path": how["path"], "window_id": 3}

    values = worker.arguments({"path": "/private/var/tmp/shot.png"}, set(worker.BY_VERB["see"].arguments))
    reply = worker.read_window(worker.Session(), SimpleNamespace(see=see), "Mail", values)

    assert taken["path"] == reply["image"] == "/private/var/tmp/shot.png"


def test_who_says_which_session_uses_which_app_and_what_came_forward(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Agents asked by hand which session took the front; the guard, the claims and the service each knew a part."""
    import macos_harness.macos as macos_module

    monkeypatch.setattr(macos_module, "_AGENT_DISPLAY", tmp_path)
    monkeypatch.setattr(client, "agents", lambda: [
        {"agent": "Main:019b5d2a-aaaa", "app": "safari", "pid": 9}, {"agent": "Main:019b5d2a-bbbb", "app": "safari", "pid": 8},
    ])
    (tmp_path / "claims").write_text("41 1797815560147408 900 1 1 222\n42 1797815560147409 quitting 1 1 -\n")
    now = time.time()
    (tmp_path / "focus.jsonl").write_text(
        json.dumps({"time": now - 99, "kind": "his", "app": "Notes", "pid": 40}) + "\n"
        + "".join(json.dumps({"time": now - 50 + n, "kind": "kept_behind", "app": "Mail", "pid": 39}) + "\n" for n in range(9))
        + json.dumps({"time": now - 5, "kind": "gave_back", "app": "Safari", "pid": 41, "session": "omp · tmp",
                      "command": "/usr/bin/open https://accounts.example.com/magic?token=sk_live_SECRET"})
        + "\n{torn\n"
    )
    names = {41: "Safari"}

    def status(app: int) -> dict[str, object]:
        if app not in names:
            raise MacOSError("gone")
        return {"app": {"name": names[app]}}

    text = worker.who(worker.Session(), SimpleNamespace(status=status), None, {}, guard_running=lambda _dir: True)["text"]

    assert "- Main, session d2a-aaaa: safari" in text and "- Main, session d2a-bbbb: safari" in text
    assert "- Safari, pid 41, owners 900" in text and "pid 42" not in text
    assert "Safari gave back by omp · tmp (open)" in text and "SECRET" not in text
    assert "Mail kept behind" in text and "Notes" not in text  # the newest ten moves only


def test_who_with_nothing_written_yet_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import macos_harness.macos as macos_module

    monkeypatch.setattr(macos_module, "_AGENT_DISPLAY", tmp_path / "missing")
    monkeypatch.setattr(client, "agents", list)
    mac = SimpleNamespace(status=lambda app: {})
    text = worker.who(worker.Session(), mac, None, {}, guard_running=lambda _dir: True)["text"]
    assert text.count("- none") == 3


def test_a_picture_is_never_written_to_a_path_that_is_not_absolute() -> None:
    """The worker's folder is /: shot.png became /shot.png, shots/shot.png an internal error."""
    mac = SimpleNamespace(see=lambda app, **how: pytest.fail("pictured"))
    with pytest.raises(MacOSError, match="absolute path"):
        worker.read_window(worker.Session(), mac, "Mail", {"path": "shots/shot.png"})


@pytest.mark.parametrize("selector", [{"text": "Notes"}, {"identifier": "notes_area"}])
def test_multiline_mac_set_by_text_or_identifier_uses_direct_set_on_text_area(selector: dict[str, str]) -> None:
    called: list[tuple[str, str]] = []
    receipt = SimpleNamespace(op="set", duration_s=0.01, to_json=lambda: {"op": "set"})
    ax = SimpleNamespace(
        wait=lambda **kwargs: {"element_index": 3, "role": "AXTextArea", "pid": 7, **selector},
    )
    do = SimpleNamespace(
        fill=lambda value, **kwargs: called.append(("fill", value)) or receipt,
        set=lambda value, **kwargs: called.append(("set", value)) or receipt,
        toggle=None,
    )
    mac = SimpleNamespace(ax=ax, do=do)

    worker.act(mac, "Notes", "set", {"value": "first\nsecond", **selector}, None, {})

    assert called == [("set", "first\nsecond")]


def test_still_verifies_direct_ax_attributes_without_rewalking_window_state() -> None:
    app = _Keypad(rows=False)
    app._elements = {}  # type: ignore[attr-defined]
    seven = app.look()
    start = replace_window_id(app.state(""), 12)
    held_el = app._element(start[seven])
    state_walks = 0
    orig_state = app.state

    def counted_state(target: str, window_id: int | None = None) -> AppState:
        nonlocal state_walks
        state_walks += 1
        return replace_window_id(orig_state(target, window_id), 12)

    app.state = counted_state  # type: ignore[method-assign]
    app._is_ax_element = lambda el: el is held_el  # type: ignore[attr-defined]
    app._element_window_id = lambda el: 12  # type: ignore[attr-defined]
    attrs = {"AXRole": "AXButton", "AXTitle": "7", "AXDescription": None, "AXIdentifier": None, "AXEnabled": True}
    app._copy_attributes = lambda el, names, *, checked=False: attrs  # type: ignore[attr-defined]

    found = worker.still(app, "Keypad", seven, None, start, held_el)
    assert found["title"] == "7" and state_walks == 0

    attrs["AXTitle"] = "Clear"
    app.shown = "7"
    app.elements["7"] = object()
    with pytest.raises(MacOSError, match="since your last look"):
        worker.still(app, "Keypad", seven, None, start, held_el)
    assert state_walks == 1


def replace_window_id(state: AppState, window_id: int) -> AppState:
    return AppState(
        "", state._matches, complete=state.complete, lines=state.lines, seen=state._seen,
        shows=state._shows, on_show=None, owner=state._owner, latest=state._latest,
        window_id=window_id, marks=state.marks, known=state._known, nodes=state.nodes,
    )


def test_compound_steps_runs_goto_actions_and_scroll_all_state_in_one_call(tmp_path: Path) -> None:
    from test_tour import _Drawn

    mac = _Drawn(tmp_path)
    mac.long["tasks"] = 300.0
    mac.offset = 45.0
    bar_sets: list[float] = []

    class _Bar:
        value = 0.225

        def set_value(self, value: float) -> None:
            self.value = value
            bar_sets.append(value)
            mac.offset = value * 200.0

    bar = _Bar()
    orig_tree = mac._snapshot_tree

    def with_bar(root: int, **how: object):
        snap = orig_tree(root, **how)
        if mac.long.get(mac.now):
            snap.nodes.append({
                "depth": 2, "role": "AXScrollBar", "orientation": "AXVerticalOrientation",
                "value": bar.value, "element_index": mac._remember_element(bar),
            })
        return snap

    mac._snapshot_tree = with_bar  # type: ignore[method-assign]
    mac._window_image = lambda *args, **kwargs: pytest.fail("ScreenCaptureKit called during headless scroll_all")  # type: ignore[method-assign]
    pressed: list[str] = []
    receipt = SimpleNamespace(op="press", duration_s=0.01, to_json=lambda: {"op": "press", "outcome": "done"})
    mac.do.steps = lambda calls, app: (  # type: ignore[attr-defined]
        pressed.extend(str(c["op"]) for c in calls),
        SimpleNamespace(
            ok=True,
            to_json=lambda: {"status": "done", "steps": len(calls), "stopped_at": None, "error": None,
                             "receipts": [receipt.to_json() for _ in calls], "changes": "Changed", "strip": (), "duration_s": 0.01},
            __str__=lambda: f"{len(calls)} steps done in 0.01s.\nChanged",
        ),
    )[1]

    reply = worker.batch(worker.Session(), mac, "House", {
        "steps": [
            {"op": "goto", "screen": "Tasks"},
            {"op": "state", "scroll_all": True},
            {"op": "press", "title": "People"},
            {"op": "state", "query": "first"},
        ],
    })

    assert reply["failed"] is False
    assert reply["steps"]["status"] == "done"
    assert len(reply["steps"]["reads"]) == 2
    assert pressed == ["press"]
    assert 'button "first"' in reply["steps"]["reads"][0]["text"]
    assert 'button "last"' in reply["steps"]["reads"][0]["text"]
    assert bar.value == pytest.approx(0.225)
    assert bar_sets[-1] == pytest.approx(0.225)
    # Virtualized controls read across scrolled pages must remain valid in Memory.seen.
    import re
    scroll_text = reply["steps"]["reads"][0]["text"]
    first_id = int(re.search(r"\[(\d+)\]\s+button \"first\"", scroll_text).group(1))  # type: ignore[union-attr]
    last_id = int(re.search(r"\[(\d+)\]\s+button \"last\"", scroll_text).group(1))  # type: ignore[union-attr]
    mac.now = "tasks"
    bar.set_value(0.0)
    assert mac.state("House", diff=False)[first_id]["title"] == "first"
    bar.set_value(1.0)
    assert mac.state("House", diff=False)[last_id]["title"] == "last"


def test_tier0_bundle_discovery_reports_sdef_url_schemes_app_intents_and_sqlite_stores_on_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import plistlib

    monkeypatch.setenv("HOME", str(tmp_path))
    bundle = tmp_path / "Acme.app"
    (bundle / "Contents/Resources/Metadata.appintents").mkdir(parents=True)
    with (bundle / "Contents/Info.plist").open("wb") as handle:
        plistlib.dump({
            "CFBundleIdentifier": "com.acme.studio",
            "OSAScriptingDefinition": "Acme.sdef",
            "CFBundleURLTypes": [{"CFBundleURLSchemes": ["acme", "acme-x"]}],
        }, handle)
    (bundle / "Contents/Resources/Metadata.appintents/extract.actionsdata").write_text(json.dumps({
        "actions": {
            "CreateProjectIntent": {"identifier": "CreateProjectIntent", "title": {"key": "Create Project"}},
        }
    }))
    support = tmp_path / "Library/Application Support/Acme"
    support.mkdir(parents=True)
    (support / "projects.sqlite").write_bytes(b"")

    app_info = {"pid": 77, "bundle_id": "com.acme.studio", "name": "Acme", "path": str(bundle)}
    mac = type("AcmeMac", (), {
        "launch": lambda self, app, **values: {"app": app_info, "launched": True, "windows": [{"window_id": 1, "title": "Main"}]},
        "route": SimpleNamespace(list=lambda app: []),
        "status": lambda self, app: {"app": app_info},
        "_bundle_info": lambda self, path: {},
    })()

    reply = worker.launch(worker.Session(), mac, "Acme", {})

    assert "Tier-0 capabilities:" in reply["text"]
    assert "sdef" in reply["text"]
    assert "acme://" in reply["text"]
    assert "CreateProjectIntent (Create Project)" in reply["text"]
    assert "~/Library/Application Support/Acme/projects.sqlite" in reply["text"]


def test_read_only_client_call_retries_once_on_connection_error_while_mutating_call_does_not() -> None:
    attempts: list[str] = []

    class _FlakyConn:
        _interrupted = False

        def __enter__(self):
            return self

        def __exit__(self, *exc_info: object) -> None:
            return None

        def ask(self, message: dict[str, object]) -> tuple[dict[str, object], bytes]:
            attempts.append(str(message["verb"]))
            if len(attempts) == 1:
                raise ConnectionResetError("dropped")
            return {"ok": True, "result": {"text": "recovered"}}, b""

    reply = client.call("state", "Notes", "agent", {}, reach_fn=_FlakyConn)
    assert reply["ok"] is True and attempts == ["state", "state"]

    attempts.clear()
    with pytest.raises(MacOSError, match="went away during press"):
        client.call("press", "Notes", "agent", {"title": "Save"}, reach_fn=_FlakyConn)
    assert attempts == ["press"]


def test_mcp_serializes_per_app_lane_and_aborts_queued_mutations_after_burst_failure() -> None:
    import io
    import threading as _threading

    from macos_harness import mcp as mcp_module

    started_press = _threading.Event()
    release_press = _threading.Event()
    dispatched: list[tuple[str, str | None]] = []

    def fake_call(verb: str, app: str | None, agent_id: str, args: dict[str, object], opened=None) -> dict[str, object]:
        dispatched.append((verb, app))
        if verb == "press" and app == "Notes":
            started_press.set()
            release_press.wait(timeout=5)
            return {"ok": False, "error": {"code": "element_unknown", "message": "button gone"}, "text": "button gone"}
        return {"ok": True, "result": {"text": f"{verb}:{app}"}}

    out = io.StringIO()
    server = mcp_module.Server(out=out, call_fn=fake_call)

    server.handle({"id": 1, "method": "tools/call", "params": {"name": "mac_press", "arguments": {"app": "Notes", "title": "Send"}}})
    assert started_press.wait(timeout=5)
    server.handle({"id": 2, "method": "tools/call", "params": {"name": "mac_type", "arguments": {"app": "Notes", "text": "hi"}}})
    server.handle({"id": 3, "method": "tools/call", "params": {"name": "mac_state", "arguments": {"app": "Notes"}}})
    server.handle({"id": 4, "method": "tools/call", "params": {"name": "mac_press", "arguments": {"app": "Safari", "title": "Go"}}})
    release_press.set()

    deadline = time.monotonic() + 5
    while len(out.getvalue().splitlines()) < 4 and time.monotonic() < deadline:
        time.sleep(0.01)

    replies = {msg["id"]: msg["result"] for msg in (json.loads(line) for line in out.getvalue().splitlines())}
    assert replies[1]["isError"] is True
    assert replies[2]["isError"] is True and "Aborted mac_type" in replies[2]["content"][0]["text"]
    assert replies[3]["isError"] is False and replies[3]["content"][0]["text"] == "state:Notes"
    assert replies[4]["isError"] is False and replies[4]["content"][0]["text"] == "press:Safari"
    assert ("type", "Notes") not in dispatched

    # Next turn after burst drained: mutating calls on Notes run normally again.
    server.handle({"id": 5, "method": "tools/call", "params": {"name": "mac_key", "arguments": {"app": "Notes", "key": "escape"}}})
    deadline = time.monotonic() + 5
    while len(out.getvalue().splitlines()) < 5 and time.monotonic() < deadline:
        time.sleep(0.01)
    fifth = json.loads(out.getvalue().splitlines()[-1])
    assert fifth["id"] == 5 and fifth["result"]["isError"] is False


def test_who_leaves_out_what_an_earlier_front_guard_wrote_once_it_is_off(tmp_path: Path) -> None:
    """Days after the guard was turned off, every answer still listed ten apps it had seen come forward."""
    (tmp_path / "focus.jsonl").write_text(
        json.dumps({"time": time.time() - 5, "kind": "gave_back", "app": "Safari", "pid": 41}) + "\n"
    )
    mac = SimpleNamespace(status=lambda app: {})

    def said(on: bool) -> str:
        return worker.who(
            worker.Session(), mac, None, {}, display_dir=tmp_path, guard_running=lambda _dir: on, active_agents=list,
        )["text"]

    assert "Safari gave back" in said(on=True)
    assert "Safari" not in said(on=False) and "the front guard is not running" in said(on=False)


def test_clean_temp_screenshots_removes_expired_screenshot_dirs_and_preserves_state(tmp_path: Path) -> None:
    from macos_harness.service import _clean_temp_screenshots

    old = time.time() - 7200
    expired_dir = tmp_path / "macos-harness-steps-abc"
    expired_dir.mkdir()
    expired_file = expired_dir / "steps-0-before.png"
    expired_file.write_bytes(b"png")
    dangling = expired_dir / "dangling-link"
    dangling.symlink_to(tmp_path / "missing-target")
    os.utime(dangling, (old, old), follow_symlinks=False)
    os.utime(expired_file, (old, old))
    os.utime(expired_dir, (old, old))

    fresh_dir = tmp_path / "macos-harness-film-xyz"
    fresh_dir.mkdir()
    (fresh_dir / "0.png").write_bytes(b"png")

    state_dir = tmp_path / "macos-harness-state"
    state_dir.mkdir()
    os.utime(state_dir, (old, old))

    lock_file = tmp_path / "macos-harness-input-42.lock"
    lock_file.write_bytes(b"")
    os.utime(lock_file, (old, old))

    expired_png = tmp_path / "macos-harness-old.png"
    expired_png.write_bytes(b"png")
    os.utime(expired_png, (old, old))

    _clean_temp_screenshots(tmp_path, max_age_s=3600.0)

    assert not expired_dir.exists()
    assert not expired_png.exists()
    assert fresh_dir.exists()
    assert state_dir.exists()
    assert lock_file.exists()
    # Non-existent temp_dir must not raise UnboundLocalError.
    _clean_temp_screenshots(tmp_path / "does-not-exist", max_age_s=3600.0)


@pytest.mark.parametrize(("verb", "args", "asks", "opened", "stopped"), [
    pytest.param("state", {}, "“agent-screen” would like to access your Photo Library.", 1.0, True, id="raised by the call"),
    pytest.param("data", {"action": "query_sqlite"}, "“agent-screen” would like to access your Photo Library.", -60.0, True, id="open from an earlier read"),
    pytest.param("data", {"action": "wait_file"}, "“agent-screen” would like to access your Photo Library.", -60.0, False, id="open while a file is awaited"),
    pytest.param("state", {}, "“zoom.us” would like to access the microphone.", 1.0, False, id="another app's"),
])
def test_a_call_that_macos_holds_up_for_a_permission_ends_with_what_it_asks(
    verb: str, args: dict[str, str], asks: str, opened: float, stopped: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read of the Photos library hung for good behind a prompt no agent could see."""
    monkeypatch.setattr(service_module, "_PROMPT_SECONDS", 0.01)
    monkeypatch.setattr(service_module, "system_prompts", lambda: [
        {"window_id": 5, "owner": "UserNotificationCenter", "since": time.time() + opened},
        {"window_id": 6, "owner": "SecurityAgent", "since": time.time() + opened},
    ])
    read: list[int] = []

    async def prompt(_self: object, window_id: int) -> str:
        read.append(window_id)
        return asks

    monkeypatch.setattr(service_module.Service, "prompt", prompt)

    class Held:
        async def ask(self, _request: dict[str, object]) -> dict[str, object]:
            await asyncio.sleep(0.2)
            return {"ok": True}

    call = service_module.Service().asked(Held(), {"verb": verb, "args": args})
    if stopped:
        with pytest.raises(service_module._NeedsPermission, match="Photo Library"):
            asyncio.run(call)
    else:
        assert asyncio.run(call) == {"ok": True}
    assert 6 not in read, "a password prompt is the person's alone"
