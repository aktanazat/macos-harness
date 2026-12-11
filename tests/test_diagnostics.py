"""Diagnostic contracts at the existing in-memory OS boundary."""

from __future__ import annotations

import json
import sys
from datetime import datetime

import pytest
from test_macos import _focus_ax, _Refused
from test_ops import FakeHost, _exit_script, _flood_script
from test_receipts import _make_receipt

from macos_harness import (
    Acted,
    ErrorCode,
    MacOSError,
    OperationError,
    Outcome,
    diagnostics,
    present,
)
from macos_harness import macos as macos_module
from macos_harness.macos import MacOS
from macos_harness.ops import Operations


class InspectionHost(FakeHost, MacOS):
    _focus_sample = MacOS._focus_sample
    _remember_element = MacOS._remember_element

    def __init__(self) -> None:
        super().__init__()
        self.do = Operations(self)
        self._element_seq = 0
        self.root, self.field, self.button, self.sheet = object(), object(), object(), object()
        self.enhanced = False
        self.data = {
            self.root: {"AXRole": "AXApplication", "AXChildren": [self.field, self.button, self.sheet],
                        "AXFocusedUIElement": self.field},
            self.field: {"AXRole": "AXTextField", "AXIdentifier": "name", "AXValue": "private text",
                         "AXNumberOfCharacters": 12, "AXSelectedTextRange": [0, 4]},
            self.button: {"AXRole": "AXButton", "AXTitle": "Save as", "AXIdentifier": "save-as", "AXEnabled": False},
            self.sheet: {"AXRole": "AXSheet", "AXTitle": "Confirm"},
        }

    def _application_element(self, pid: int, *, enhance: bool = True) -> object:
        self.enhanced |= enhance
        return self.root

    def windows(self, app: str | int | None = None) -> list[dict[str, object]]:
        return [{"window_id": 7, "title": "Draft", "bounds": {"x": 0, "y": 0, "width": 300, "height": 200}}]

    def capture_screenshot(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("Tests must never request a desktop screenshot")


@pytest.fixture
def inspection(monkeypatch: pytest.MonkeyPatch):
    host = InspectionHost()
    requested = _focus_ax(monkeypatch, host, host.data, batch=False, focused=host.field)
    return host, requested


def test_default_inspection_never_acquires_values_or_enhances_accessibility(inspection) -> None:
    host, requested = inspection

    state = host.inspect("Demo")

    assert state["blocked"] is True
    assert state["dialogs"][0]["title"] == "Confirm"
    assert state["nodes"][2]["enabled"] is False
    assert host.enhanced is False
    assert not {"AXValue", "AXNumberOfCharacters", "AXSelectedTextRange"} & set(requested)
    assert "value" not in state["focus"]["focused"]


@pytest.mark.parametrize(
    "identity",
    [
        {"AXSubrole": "AXSecureTextField"},
        {"AXRole": "AXSecureTextField"},
        {"AXSubrole": _Refused(macos_module.AS.kAXErrorCannotComplete)},
    ],
    ids=["secure-subrole", "secure-role", "refused-identity"],
)
def test_value_inspection_never_reads_a_secure_or_unidentified_fields_content(inspection, identity) -> None:
    host, _requested = inspection
    host.data[host.field].update(identity)
    # Only this field has a value. Other nodes need no value reads for this contract.
    original = macos_module.AS.AXUIElementCopyAttributeValue
    field_requests: list[str] = []

    def observe(element, name, output):
        if element is host.field:
            field_requests.append(name)
        return original(element, name, output)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(macos_module.AS, "AXUIElementCopyAttributeValue", observe)
        state = host.inspect("Demo", include_values=True)

    assert "value" not in state["nodes"][1]
    assert not {"AXValue", "AXNumberOfCharacters", "AXSelectedTextRange"} & set(field_requests)
    assert state["coverage"]["read_cut"] is isinstance(identity.get("AXSubrole"), _Refused)


def test_partial_inspection_does_not_claim_that_no_dialog_blocks_the_app(inspection) -> None:
    host, _requested = inspection

    partial = host.inspect("Demo", max_nodes=2)
    complete = host.inspect("Demo")

    assert partial["blocked"] is None
    assert partial["coverage"]["node_cut"] is True
    assert complete["blocked"] is True


def _hang_labels(host: InspectionHost, count: int) -> None:
    """``count`` more labels side by side under the app."""
    labels = [object() for _ in range(count)]
    host.data[host.root]["AXChildren"] = [*host.data[host.root]["AXChildren"], *labels]
    host.data.update({label: {"AXRole": "AXStaticText"} for label in labels})


def _hang_groups(host: InspectionHost, count: int) -> None:
    """Groups nested ``count`` levels deep under the app."""
    groups = [object() for _ in range(count)]
    host.data[host.root]["AXChildren"] = [*host.data[host.root]["AXChildren"], groups[0]]
    host.data.update(
        {group: {"AXRole": "AXGroup", "AXChildren": groups[index + 1 : index + 2]}
         for index, group in enumerate(groups)}
    )


@pytest.mark.parametrize(
    ("grow", "asked"),
    [
        (lambda host: _hang_labels(host, 5001), {}),
        (lambda host: _hang_groups(host, 30), {}),
        (lambda host: _hang_labels(host, 5001), {"max_nodes": 6000}),
        (lambda host: _hang_groups(host, 30), {"max_depth": 40}),
    ],
    ids=["nodes", "depth", "nodes-asked-past-5000", "depth-asked-past-25"],
)
def test_inspection_walks_the_whole_tree_unless_bounded(inspection, grow, asked) -> None:
    """`inspect` stopped at 300 nodes and depth 12 by default, and at 5,000
    and 25 even when asked for more; it walks what it is asked to, all of
    the tree unless bounded."""
    host, _requested = inspection
    grow(host)

    state = host.inspect("Demo", **asked)

    assert state["coverage"]["complete"] is True


def test_inspection_names_every_dialog(inspection) -> None:
    """Inspection listed eight of the dialogs it found."""
    host, _requested = inspection
    sheets = [object() for _ in range(9)]
    host.data[host.root]["AXChildren"] = [*host.data[host.root]["AXChildren"], *sheets]
    host.data.update({sheet: {"AXRole": "AXSheet", "AXTitle": f"Confirm {index}"} for index, sheet in enumerate(sheets)})

    state = host.inspect("Demo")

    assert len(state["dialogs"]) == 10


def test_failed_search_inspection_shows_every_current_control_of_its_role(inspection) -> None:
    """A failed receipt's inspection listed eight of the controls of the
    role it looked for."""
    host, _requested = inspection
    buttons = [object() for _ in range(9)]
    host.data[host.root]["AXChildren"] = [*host.data[host.root]["AXChildren"], *buttons]
    host.data.update({button: {"AXRole": "AXButton", "AXTitle": f"Option {index}"} for index, button in enumerate(buttons)})
    host.press_results.append(MacOSError("No matching control", code=ErrorCode.TIMEOUT))
    with pytest.raises(OperationError) as failure:
        host.do.press(app="Demo", role="button", identifier="missing")

    state = host.inspect(failure.value.receipt)

    assert len(state["nearby"]) == 10


def test_failed_search_inspection_shows_current_controls_without_retrying_the_action(inspection) -> None:
    host, _requested = inspection
    host.press_results.append(MacOSError("No matching control", code=ErrorCode.TIMEOUT))
    with pytest.raises(OperationError, match="No matching control") as failure:
        host.do.press(app="Demo", role="button", identifier="missing")
    receipt = failure.value.receipt

    state = host.inspect(receipt)

    assert [(node["identifier"], node["enabled"]) for node in state["nearby"]] == [("save-as", False)]
    assert receipt.error["code"] == ErrorCode.TIMEOUT
    assert host.do.history() == (receipt,)


@pytest.mark.parametrize("role", ["button", "any"])
def test_failed_expectation_retains_its_app_for_diagnostics(inspection, role) -> None:
    host, _requested = inspection
    host.wait_results.append(MacOSError("No matching control", code=ErrorCode.TIMEOUT))
    with pytest.raises(OperationError, match="No matching control") as failure:
        host.do.expect(present(app="Demo", role=role, identifier="missing", timeout=0))
    receipt = failure.value.receipt

    state = host.inspect(receipt)

    assert state["process"]["pid"] == 41
    assert state["process"]["launched_at"] == 1000.0
    identifiers = [node.get("identifier") for node in state["nearby"]]
    assert identifiers == (["save-as"] if role == "button" else [None, "name", "save-as", None])
    assert receipt.error["code"] == ErrorCode.TIMEOUT
    assert host.do.history() == (receipt,)


def test_window_comparison_refuses_a_reused_pid_with_another_launch_identity() -> None:
    before = {"app": {"pid": 41}, "process": {"launched_at": 1000.0}, "windows": [{"window_id": 7}]}
    after = {**before, "process": {"launched_at": 2000.0}}

    with pytest.raises(MacOSError, match="different app processes") as failure:
        MacOS.diff_windows(before, after)

    assert failure.value.code == ErrorCode.BAD_REQUEST


def test_log_interval_and_row_cap_apply_after_second_rounded_collection(monkeypatch) -> None:
    events = [
        {"timestamp": "2026-09-14 10:00:00.200000+0000", "processID": 41, "eventMessage": "too early"},
        {"timestamp": "2026-09-14 10:00:00.300000+0000", "processID": 41, "eventMessage": "first", "eventType": "activityCreateEvent"},
        {"timestamp": "2026-09-14 10:00:00.700000+0000", "processID": 41, "eventMessage": "second", "eventType": "logEvent"},
        {"timestamp": "2026-09-14 10:00:00.800000+0000", "processID": 41, "eventMessage": "too late"},
        {"count": 4, "finished": 1},
    ]
    source = _exit_script(stdout="\n".join(json.dumps(event) for event in events).encode())
    read_command = diagnostics._read_command

    def emit(_command, *, timeout, max_bytes):
        return read_command([sys.executable, "-c", source], timeout=timeout, max_bytes=max_bytes)

    monkeypatch.setattr(diagnostics, "_read_command", emit)
    host = InspectionHost()
    result = host.logs(("2026-09-14T10:00:00.250+00:00", "2026-09-14T10:00:00.750+00:00"), app=41, limit=1)

    assert [row["eventMessage"] for row in result["rows"]] == ["first"]
    assert result["coverage"]["matching_rows"] == 2
    assert result["coverage"]["query_finished"] is True
    assert result["status"] == "partial"
    assert result["truncated"] is True


def test_diagnostic_output_is_bounded_while_the_real_child_is_drained() -> None:
    result = diagnostics._read_command([sys.executable, "-c", _flood_script(65536)], timeout=2, max_bytes=1024)

    assert len(result.stdout) + len(result.stderr) == 1024
    assert result.truncated is True
    assert result.error is None
    assert result.returncode is not None


_INTERVAL = ("2026-09-14T10:00:00.250+00:00", "2026-09-14T10:00:00.750+00:00")


def _events_script(count: int, message: str) -> str:
    """A `log show` printing ``count`` events of pid 41 inside `_INTERVAL`,
    then its closing summary."""
    event = {"timestamp": "2026-09-14 10:00:00.300000+0000", "processID": 41, "eventMessage": message}
    summary = {"count": count, "finished": 1}
    return (
        "import sys\n"
        f"sys.stdout.write({json.dumps(event) + chr(10)!r} * {count})\n"
        f"sys.stdout.write({json.dumps(summary) + chr(10)!r})\n"
    )


def _command_runs(monkeypatch, script: str) -> None:
    """Make the diagnostic command the Python ``script``."""
    read_command = diagnostics._read_command

    def run(_command, *, timeout, max_bytes):
        return read_command([sys.executable, "-c", script], timeout=timeout, max_bytes=max_bytes)

    monkeypatch.setattr(diagnostics, "_read_command", run)


def test_logs_return_every_matching_row_by_default(monkeypatch) -> None:
    """Logs stopped at 200 rows unless the caller asked for more."""
    _command_runs(monkeypatch, _events_script(250, "tick"))

    result = InspectionHost().logs(_INTERVAL, app=41)

    assert len(result["rows"]) == 250
    assert (result["status"], result["truncated"]) == ("ok", False)


def test_logs_keep_a_long_message_whole(monkeypatch) -> None:
    """Messages were cut at 4,000 characters."""
    _command_runs(monkeypatch, _events_script(1, "m" * 5_000))

    result = InspectionHost().logs(_INTERVAL, app=41)

    assert result["rows"][0]["eventMessage"] == "m" * 5_000


def test_logs_read_past_a_mebibyte_by_default(monkeypatch) -> None:
    """`log show` was stopped after 1 MiB of output."""
    _command_runs(monkeypatch, _events_script(400, "m" * 3_000))

    result = InspectionHost().logs(_INTERVAL, app=41, limit=1_000)

    assert len(result["rows"]) == 400
    assert result["truncated"] is False


def test_logs_take_a_byte_bound_of_any_size(monkeypatch) -> None:
    """A byte bound past 8 MiB was refused."""
    _command_runs(monkeypatch, _events_script(3, "tick"))

    result = InspectionHost().logs(_INTERVAL, app=41, max_bytes=16 * 1024 * 1024)

    assert (result["status"], len(result["rows"])) == ("ok", 3)


def test_logs_take_a_row_limit_of_any_size(monkeypatch) -> None:
    """A row limit past 2,000 was refused."""
    _command_runs(monkeypatch, _events_script(3, "tick"))

    result = InspectionHost().logs(_INTERVAL, app=41, limit=2_500)

    assert (result["status"], len(result["rows"])) == ("ok", 3)


def test_logs_keep_all_of_stderr(monkeypatch) -> None:
    """`log show`'s stderr was cut at 2,000 characters."""
    _command_runs(monkeypatch, _events_script(1, "tick") + "sys.stderr.write('e' * 3000)\n")

    result = InspectionHost().logs(_INTERVAL, app=41)

    assert result["stderr"] == "e" * 3_000


def test_logs_wait_for_log_show_however_long_it_runs(monkeypatch) -> None:
    """`log show` was stopped at 5 s unless the caller passed a longer
    timeout. Each clock reading here is 10 s after the last."""
    _command_runs(monkeypatch, _events_script(3, "tick"))
    readings = iter(range(0, 10**9, 10))
    monkeypatch.setattr(diagnostics.time, "monotonic", lambda: float(next(readings)))

    result = InspectionHost().logs(_INTERVAL, app=41)

    assert (result["status"], len(result["rows"])) == ("ok", 3)


def _graph_script(lines: list[str], *, stderr: str = "") -> str:
    """A `sample` printing a call graph of ``lines``."""
    graph = "Call graph:\n" + "\n".join(lines) + "\nTotal number in stack\n"
    return f"import sys\nsys.stdout.write({graph!r})\nsys.stderr.write({stderr!r})\n"


def test_sample_takes_any_whole_number_of_seconds(monkeypatch) -> None:
    """A sample longer than five seconds was refused."""
    _command_runs(monkeypatch, _graph_script(["  1 main"]))

    result = diagnostics.collect_sample(41, duration=6)

    assert (result["status"], result["duration_s"]) == ("ok", 6)


def test_sample_keeps_every_line_of_the_call_graph_whole(monkeypatch) -> None:
    """The call graph was cut at 160 lines and each line at 1,000
    characters."""
    lines = [f"  {index} frame" for index in range(200)] + ["  wide " + "w" * 1_500]
    _command_runs(monkeypatch, _graph_script(lines))

    result = diagnostics.collect_sample(41)

    assert result["call_graph"] == "\n".join(lines).strip()
    assert (result["status"], result["truncated"]) == ("ok", False)


def test_sample_keeps_all_of_stderr(monkeypatch) -> None:
    """`sample`'s stderr was cut at 2,000 characters."""
    _command_runs(monkeypatch, _graph_script(["  1 main"], stderr="e" * 3_000))

    result = diagnostics.collect_sample(41)

    assert result["stderr"] == "e" * 3_000


def test_sample_reads_past_a_mebibyte_and_however_long_it_runs(monkeypatch) -> None:
    """`sample` was stopped at 5 s and after 1 MiB of output unless the
    caller raised them. Each clock reading here is 10 s after the last."""
    lines = [f"  {index} " + "f" * 3_000 for index in range(400)]
    _command_runs(monkeypatch, (
        "import sys\n"
        "sys.stdout.write('Call graph:\\n')\n"
        "for index in range(400):\n"
        "    sys.stdout.write(f'  {index} ' + 'f' * 3000 + '\\n')\n"
        "sys.stdout.write('Total number in stack\\n')\n"
    ))
    readings = iter(range(0, 10**9, 10))
    monkeypatch.setattr(diagnostics.time, "monotonic", lambda: float(next(readings)))

    result = diagnostics.collect_sample(41)

    assert result["call_graph"] == "\n".join(lines).strip()
    assert result["status"] == "ok"


def test_status_observes_a_kernel_process_without_an_appkit_record(monkeypatch) -> None:
    class RunningApplications:
        @staticmethod
        def runningApplicationWithProcessIdentifier_(pid: int):
            return None

    monkeypatch.setattr(macos_module, "NSRunningApplication", RunningApplications)
    monkeypatch.setattr(macos_module, "_process_start_time", lambda pid: 1000.0)
    mac = MacOS()

    status = mac.status(41)

    assert status["process"]["state"] == "running"
    assert status["app"]["bundle_id"] is None


def test_diagnostic_deadline_kills_and_reaps_a_silent_child() -> None:
    result = diagnostics._read_command([sys.executable, "-c", "import signal; signal.pause()"], timeout=0.05, max_bytes=1024)

    assert result.error["code"] == ErrorCode.TIMEOUT
    assert result.returncode is not None


@pytest.mark.parametrize("shape", ["empty-stack", "missing-termination", "populated-stack"])
def test_crash_lookup_preserves_optional_fields_and_excludes_another_incarnation(tmp_path, shape) -> None:
    body = {
        "pid": 98517, "captureTime": "2026-09-13 19:03:44.7509 -0700",
        "procLaunch": "2026-09-13 19:03:44.7479 -0700", "faultingThread": 0,
        "threads": [{"frames": []}], "usedImages": [{"name": "Demo", "path": "/private/not-exported"}],
        "exception": {"type": "EXC_CRASH", "signal": "SIGKILL", "rawCodes": [0, 0]},
    }
    if shape != "missing-termination":
        body["termination"] = {"namespace": "CODESIGNING", "code": 4, "indicator": "Launch Constraint Violation"}
    if shape == "populated-stack":
        body["threads"][0]["frames"] = [{"symbol": "applyChange", "imageIndex": 0} for _ in range(12)]
    header = json.dumps({"app_name": "Demo"}) + "\n"
    (tmp_path / "current.ips").write_text(header + json.dumps(body))
    old = {**body, "procLaunch": "2026-09-13 19:03:43.7479 -0700"}
    (tmp_path / "earlier.ips").write_text(header + json.dumps(old))
    receipt = _make_receipt(
        started_at="2026-09-13T19:03:44.700-07:00", finished_at="2026-09-13T19:03:44.800-07:00",
        process={"pid": 98517, "launched_at": datetime.fromisoformat("2026-09-13T19:03:44.7479-07:00").timestamp()},
    )

    result = diagnostics.collect_crashes(receipt, 98517, directories=[tmp_path])

    assert [row["file"] for row in result["rows"]] == ["current.ips"]
    report = result["rows"][0]
    assert report["identity_match"] == "pid_launch_and_time"
    assert report["termination"] == body.get("termination", {})
    assert report["frames"] == ([{"symbol": "applyChange", "image": "Demo"}] * 12 if shape == "populated-stack" else [])


def _crash(directory, name: str, *, captured: str = "2026-09-13 19:03:44.7509 -0700", **fields: object) -> None:
    """A crash report of pid 98517 captured inside `_crash_receipt`'s interval."""
    body = {
        "pid": 98517, "captureTime": captured, "procLaunch": "2026-09-13 19:03:44.7479 -0700",
        "faultingThread": 0, "threads": [{"frames": []}], "usedImages": [],
        "exception": {"type": "EXC_CRASH", "signal": "SIGKILL"}, **fields,
    }
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(json.dumps({"app_name": "Demo"}) + "\n" + json.dumps(body))


def _crash_receipt():
    return _make_receipt(
        started_at="2026-09-13T19:03:44.700-07:00", finished_at="2026-09-13T19:03:44.800-07:00",
        process={"pid": 98517, "launched_at": datetime.fromisoformat("2026-09-13T19:03:44.7479-07:00").timestamp()},
    )


def test_crash_lookup_returns_every_report_by_default(tmp_path) -> None:
    """A lookup returned three reports unless the caller asked for more."""
    for index in range(5):
        _crash(tmp_path, f"crash-{index}.ips", captured=f"2026-09-13 19:03:44.7{index + 1} -0700")

    result = diagnostics.collect_crashes(_crash_receipt(), 98517, directories=[tmp_path])

    assert len(result["rows"]) == 5
    assert (result["status"], result["truncated"]) == ("ok", False)


def test_crash_lookup_reads_past_128_files(tmp_path) -> None:
    """A lookup stopped after 128 directory entries."""
    others = tmp_path / "others"
    others.mkdir()
    for index in range(128):
        (others / f"note-{index}.txt").write_text("not a report")
    _crash(tmp_path / "reports", "current.ips")

    result = diagnostics.collect_crashes(_crash_receipt(), 98517, directories=[others, tmp_path / "reports"])

    assert [row["file"] for row in result["rows"]] == ["current.ips"]


@pytest.mark.parametrize("bound", [{"limit": 25}, {"max_files": 600}], ids=["reports-past-20", "files-past-512"])
def test_crash_lookup_takes_limits_of_any_size(tmp_path, bound) -> None:
    """A report limit past 20 or a file limit past 512 was refused."""
    _crash(tmp_path, "current.ips")

    result = diagnostics.collect_crashes(_crash_receipt(), 98517, directories=[tmp_path], **bound)

    assert [row["file"] for row in result["rows"]] == ["current.ips"]


def test_crash_lookup_reads_a_report_past_2_mib(tmp_path) -> None:
    """A report over 2 MiB was skipped unread."""
    _crash(tmp_path, "big.ips", padding="x" * (3 * 1024 * 1024))

    result = diagnostics.collect_crashes(_crash_receipt(), 98517, directories=[tmp_path])

    assert [row["file"] for row in result["rows"]] == ["big.ips"]


def test_crash_lookup_reads_past_8_mib_in_all(tmp_path) -> None:
    """A lookup stopped once it had read 8 MiB of reports."""
    for index in range(5):
        _crash(tmp_path, f"crash-{index}.ips", captured=f"2026-09-13 19:03:44.7{index + 1} -0700",
               padding="x" * (1900 * 1024))

    result = diagnostics.collect_crashes(_crash_receipt(), 98517, directories=[tmp_path])

    assert len(result["rows"]) == 5


def test_crash_lookup_keeps_fields_and_image_names_whole(tmp_path) -> None:
    """Exception and termination fields were cut at 500 characters and
    image names at 200."""
    kind = "EXC_" + "K" * 600
    image = "D" * 300
    _crash(tmp_path, "current.ips", exception={"type": kind, "signal": "SIGKILL"},
           threads=[{"frames": [{"symbol": "main", "imageIndex": 0}]}], usedImages=[{"name": image}])

    report = diagnostics.collect_crashes(_crash_receipt(), 98517, directories=[tmp_path])["rows"][0]

    assert report["exception"]["type"] == kind
    assert report["frames"] == [{"symbol": "main", "image": image}]


def test_explanation_does_not_replace_the_action_error_with_a_diagnostic_failure() -> None:
    error = MacOSError("The app refused the action", code=ErrorCode.AX_ERROR).to_json()
    receipt = _make_receipt(outcome=Outcome.FAILED, acted=Acted.UNKNOWN, verified=False,
                            error=error, process={"pid": 41, "launched_at": 1000.0, "state": "unknown"})
    log_failure = {"kind": "logs", "pid": 41, "status": "failed", "error": {"code": "timeout"}}

    explanation = MacOS.explain(receipt, log_failure)

    assert explanation["receipt"] == receipt.to_json()
    assert explanation["receipt"]["error"] == error
    assert explanation["input_may_have_happened"] is True
    assert explanation["findings"][0]["kind"] == "diagnostic.incomplete"


def test_explanation_retains_the_limits_of_a_partial_inspection(inspection) -> None:
    host, _requested = inspection
    partial = host.inspect("Demo", max_nodes=2)
    receipt = _make_receipt(process=partial["process"], target={"app": {"pid": 41}})

    explanation = MacOS.explain(receipt, partial)

    finding = next(item for item in explanation["findings"] if item["kind"] == "diagnostic.incomplete")
    assert finding["source"] == "inspection"
    assert finding["coverage"] == partial["coverage"]
    assert finding["ax_status"] == "partial"
    assert explanation["receipt"] == receipt.to_json()


@pytest.mark.parametrize("kind", ["reused-pid", "old-interval"])
def test_explanation_refuses_evidence_from_another_action(kind) -> None:
    receipt = _make_receipt(process={"pid": 41, "launched_at": 1000.0})
    evidence = {"pid": 41, "process": {"pid": 41, "launched_at": 2000.0}} if kind == "reused-pid" else {
        "pid": 41, "requested": {"start": "2026-09-13T10:00:00+00:00", "end": "2026-09-13T10:01:00+00:00"},
    }

    with pytest.raises(MacOSError, match="another process incarnation|outside the action interval") as failure:
        MacOS.explain(receipt, evidence)

    assert failure.value.code == ErrorCode.BAD_REQUEST


def test_diff_follows_a_control_whose_snapshot_index_was_reallocated(inspection) -> None:
    host, _requested = inspection
    before = host.inspect("Demo")
    banner = object()
    host.data[banner] = {"AXRole": "AXStaticText", "AXTitle": "Saved"}
    # A new first child renumbers every control after it, and the sheet is gone.
    host.data[host.root]["AXChildren"] = [banner, host.field, host.button]
    host.data[host.button].update({"AXTitle": "Save", "AXEnabled": True})
    after = host.inspect("Demo")
    save = [next(node for node in state["nodes"] if node.get("identifier") == "save-as")
            for state in (before, after)]

    result = MacOS.diff(before, after)

    assert save[0]["element_index"] != save[1]["element_index"]
    assert save[0]["ref"] == save[1]["ref"]
    assert result["status"] == "complete"
    assert result["changed"] == [{
        "ref": save[1]["ref"], "role": "AXButton",
        "fields": {"enabled": {"before": False, "after": True},
                   "title": {"before": "Save as", "after": "Save"}},
        "element_index": {"before": save[0]["element_index"], "after": save[1]["element_index"]},
    }]
    assert [row["title"] for row in result["added"]] == ["Saved"]
    assert [row["title"] for row in result["removed"]] == ["Confirm"]
    assert result["unproven"] == {"appeared": [], "missing": []}


def test_diff_does_not_claim_a_control_appeared_when_the_earlier_walk_stopped_short(inspection) -> None:
    host, _requested = inspection
    before = host.inspect("Demo", max_nodes=2)
    after = host.inspect("Demo")

    result = MacOS.diff(before, after)

    assert before["coverage"]["node_cut"] is True
    assert result["status"] == "partial"
    assert result["added"] == []
    assert [row["role"] for row in result["unproven"]["appeared"]] == ["AXButton", "AXSheet"]
    assert result["unproven"]["missing"] == []
    assert result["coverage"] == {"before": before["coverage"], "after": after["coverage"]}


def test_diff_never_reports_a_value_the_other_snapshot_was_not_allowed_to_read(inspection) -> None:
    host, _requested = inspection
    before = host.inspect("Demo", include_values=True)
    host.data[host.field]["AXValue"] = "different text"
    host.data[host.button]["AXEnabled"] = True
    after = host.inspect("Demo")

    result = MacOS.diff(before, after)

    assert before["nodes"][1]["value"] == "private text"
    assert "value" not in after["nodes"][1]
    assert [row["fields"] for row in result["changed"]] == [{"enabled": {"before": False, "after": True}}]


@pytest.mark.parametrize("kind", ["other-session", "broken-chain", "relaunched-app"])
def test_diff_refuses_snapshots_whose_refs_were_never_matched(inspection, monkeypatch, kind) -> None:
    host, _requested = inspection
    before = host.inspect("Demo")
    if kind == "other-session":
        # Another instance of the same app, wound forward until its own
        # sequence numbers line up with this one's by coincidence.
        host = InspectionHost()
        _focus_ax(monkeypatch, host, host.data, batch=False, focused=host.field)
        host.inspect("Demo")
    elif kind == "broken-chain":
        host.inspect("Demo")
    else:
        host.identity = host.identity._replace(launched_at=2000.0)
    after = host.inspect("Demo")

    with pytest.raises(MacOSError, match="one app process|different observation sessions|not consecutive") as failure:
        MacOS.diff(before, after)

    assert failure.value.code == ErrorCode.BAD_REQUEST
