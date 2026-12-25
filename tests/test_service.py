"""The shared service, spoken to over its real socket by real clients.

Each test starts ``macos-harness serve`` in a home of its own and uses tools
that touch no app, so none needs a permission or a window.
"""

from __future__ import annotations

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
        running.wait_for(lambda: not (home / "service.sock").exists(), "closed socket")
        time.sleep(1)
        late.touch()
        assert line.receive()[0]["ok"] is True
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


def test_a_picture_is_never_written_to_a_path_that_is_not_absolute() -> None:
    """The worker's folder is /: shot.png became /shot.png, shots/shot.png an internal error."""
    mac = SimpleNamespace(see=lambda app, **how: pytest.fail("pictured"))
    with pytest.raises(MacOSError, match="absolute path"):
        worker.read_window(worker.Session(), mac, "Mail", {"path": "shots/shot.png"})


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

    text = worker.who(worker.Session(), SimpleNamespace(status=status), None, {})["text"]

    assert "- Main, session d2a-aaaa: safari" in text and "- Main, session d2a-bbbb: safari" in text
    assert "- Safari, pid 41, owners 900" in text and "pid 42" not in text
    assert "Safari gave back by omp · tmp (open)" in text and "SECRET" not in text
    assert "Mail kept behind" in text and "Notes" not in text  # the newest ten moves only


def test_who_with_nothing_written_yet_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import macos_harness.macos as macos_module

    monkeypatch.setattr(macos_module, "_AGENT_DISPLAY", tmp_path / "missing")
    monkeypatch.setattr(client, "agents", list)
    text = worker.who(worker.Session(), SimpleNamespace(status=lambda app: {}), None, {})["text"]
    assert text.count("- none") == 3
