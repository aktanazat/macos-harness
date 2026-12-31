"""CI-safe CLI parsing and stdin error-output tests."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import ClassVar, Self

import pytest

from macos_harness import cli


def test_agent_is_not_a_recognized_subcommand() -> None:
    parser = cli._build_parser()
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["agent", "start"])
    assert excinfo.value.code == 2


def test_agent_build_is_not_a_recognized_subcommand_either() -> None:
    """No shim, no partial cutover: not even ``agent build`` survives."""
    parser = cli._build_parser()
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["agent", "build"])
    assert excinfo.value.code == 2


def test_every_other_subcommand_still_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MACOS_HARNESS_BACKEND", raising=False)
    parser = cli._build_parser()

    assert parser.parse_args(["doctor"]).command == "doctor"
    assert parser.parse_args(["apps"]).command == "apps"
    assert parser.parse_args(["repl"]).command == "repl"
    assert parser.parse_args(["skill"]).command == "skill"
    assert parser.parse_args(["telemetry", "status"]).command == "telemetry"
    assert parser.parse_args(["see", "Finder"]).command == "see"
    assert parser.parse_args(["state", "Finder"]).command == "state"


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["see", "TextEdit"], {"app": "TextEdit", "path": None, "window_index": 0}),
        (
            ["see", "4242", "--path", "/tmp/shot.png", "--window-index", "1"],
            {"app": 4242, "path": "/tmp/shot.png", "window_index": 1},
        ),
        (["see", "1Password"], {"app": "1Password"}),
        (["see", "--window-id", "77"], {"app": None, "window_id": 77}),
        (["state", "4242"], {"app": 4242}),
    ],
    ids=["name", "pid-path-window", "name-with-digits", "window-id", "state-pid"],
)
def test_see_and_state_read_a_pid_and_capture_options(argv, expected) -> None:
    """A shell caller often has only a pid, and wants the PNG where it can
    read it next; both used to need a stdin program."""
    args = vars(cli._build_parser().parse_args(argv))

    assert {key: args[key] for key in expected} == expected


def test_main_exits_with_argparse_error_for_a_stale_agent_invocation(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The real end-to-end entry point, not just the parser in isolation:
    a user typing the removed ``macos-harness agent ...`` invocation gets
    argparse's own usage error, never a branch that quietly does nothing
    or falls through to executing stdin as Python.
    """
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["agent", "status"])
    assert excinfo.value.code == 2
    assert "invalid choice: 'agent'" in capsys.readouterr().err


def test_version_flag_prints_version_and_exits_zero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.strip() == f"macos-harness {cli.__version__}"


def _skill(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    status = cli.main(["skill", *args])
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def test_skill_prints_every_reference_the_card_names(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    _status, card, _err = _skill([], capsys)
    listed = card.split("## References", 1)[1]
    names = set(re.findall(r"^- `([a-z-]+)`:", listed, re.MULTILINE))
    names |= set(re.findall(r"references/([a-z-]+)\.md", card))

    unprintable = [name for name in sorted(names) if _skill([name], capsys)[0] != 0]

    assert len(names) >= 9
    assert unprintable == []


def test_skill_names_the_real_references_for_an_unknown_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    status, out, err = _skill(["native"], capsys)

    assert status == 1
    assert out == ""
    assert "no skill reference 'native'" in err
    assert "native-backend" in err


def test_skill_card_stays_within_its_size_budget(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Agents reread the card after every compaction; detail belongs in a reference."""
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    _status, card, _err = _skill([], capsys)

    assert len(card.encode("utf-8")) <= 3500


def test_stdin_json_errors_preserves_operation_receipt() -> None:
    program = """\
from macos_harness import Acted, Executor, OperationError, Outcome, Receipt

print("before failure")
raise OperationError.from_receipt(Receipt(
    op="press",
    outcome=Outcome.FAILED,
    acted=Acted.NO,
    backend="python",
    executor=Executor.PYTHON,
    request={"target": "Save"},
    changed=False,
    verified=False,
    duration_s=0.25,
    error={
        "code": "ax.error",
        "message": "search is incomplete",
        "details": {
            "candidates": [{"element_index": 11}, {"element_index": 12}],
            "complete": False,
        },
    },
))
"""
    result = subprocess.run(
        [sys.executable, "-m", "macos_harness.cli", "--json-errors"],
        input=program, text=True, capture_output=True, timeout=10, check=False,
        env={**os.environ, "DO_NOT_TRACK": "1", "MACOS_HARNESS_BACKEND": "python"},
    )

    assert result.returncode == 1
    assert result.stdout == "before failure\n"
    payload = json.loads(result.stderr)
    error = {
        "code": "ax.error",
        "message": "search is incomplete",
        "details": {
            "candidates": [{"element_index": 11}, {"element_index": 12}],
            "complete": False,
        },
    }
    assert {key: payload[key] for key in error} == error
    receipt = payload["receipt"]
    assert receipt["op"] == "press"
    assert receipt["outcome"] == "failed"
    assert receipt["acted"] == "no"
    assert receipt["request"] == {"target": "Save"}
    assert receipt["changed"] is False
    assert receipt["verified"] is False
    assert receipt["error"] == error


def _stdin_stderr_lines(program: str) -> list[str]:
    """Run ``program`` as a harness stdin program that fails, and return
    the lines of its error output."""
    result = subprocess.run(
        [sys.executable, "-m", "macos_harness.cli"],
        input=program, text=True, capture_output=True, timeout=10, check=False,
        env={**os.environ, "DO_NOT_TRACK": "1", "MACOS_HARNESS_BACKEND": "python"},
    )
    assert result.returncode == 1
    return result.stderr.splitlines()


@pytest.mark.parametrize(
    ("program", "error", "signature"),
    (
        pytest.param(
            'mac.scroll(dy=-300, app="Finder")\n',
            "TypeError: MacOS.scroll() got an unexpected keyword argument 'dy'",
            "Signature: mac.scroll(delta_y, delta_x=0, *, app=None, window_id=None, "
            "screenshot=None, unit='pixel', x=None, y=None, coordinate_space='screenshot')",
            id="mac",
        ),
        pytest.param(
            'mac.ax.get(3, attribute="AXValue")\n',
            "TypeError: Accessibility.get() got an unexpected keyword argument 'attribute'",
            "Signature: mac.ax.get(element_index, attributes='AXValue')",
            id="mac.ax",
        ),
    ),
)
def test_stdin_misused_call_shows_the_real_signature(program, error, signature) -> None:
    """A call with a wrong keyword fails before it does anything; the error
    ends with the method's real signature so the retry can be right."""
    *_, raised, shown = _stdin_stderr_lines(program)
    # Python 3.13 adds a "Did you mean ...?" hint to the TypeError.
    assert raised.startswith(error)
    assert shown == signature


@pytest.mark.parametrize(
    ("program", "error"),
    (
        pytest.param(
            'mac.scroll(dy=-300, app="Finder")\n',
            "TypeError: MacOS.scroll() got an unexpected keyword argument 'dy'. "
            "Did you mean 'delta_y'?",
            id="one-parameter-matches",
        ),
        pytest.param(
            "mac.see(wi=1)\n",
            "TypeError: MacOS.see() got an unexpected keyword argument 'wi'",
            id="window_index-and-window_id-tie",
        ),
    ),
)
def test_stdin_abbreviated_keyword_is_pointed_at_the_parameter_it_means(program, error) -> None:
    """Python hints a wrong keyword by spelling, so ``dy`` was told ``y``;
    the hint now names the one parameter whose initials the keyword spells,
    and guesses nothing when two parameters share them."""
    *_, raised, _signature = _stdin_stderr_lines(program)

    assert raised == error


@pytest.mark.parametrize(
    ("program", "nearest"),
    (
        pytest.param(
            'mac.ax.get_attributes(3, ["AXTitle"])\n',
            [
                "mac.get_attributes(element_index, attributes)",
                "mac.ax.get(element_index, attributes='AXValue')",
                "mac.get(element_index, attribute='AXValue', *, missing_ok=False)",
            ],
            id="same-name-then-own-namespace",
        ),
        pytest.param(
            'mac.ax.windows("Finder")\n',
            [
                "mac.windows(app=None, *, all_layers=False)",
                (
                    "mac.do.window(action, *, app, window_id=None, window_index=0, "
                    "timeout=5.0, postcondition=None, once=None, dry_run=False)"
                ),
                "mac.diff_windows(before, after)",
            ],
            id="other-namespace",
        ),
        pytest.param('mac.ax.route.list(app="Finder")\n', ["mac.route"], id="not-a-method"),
    ),
)
def test_stdin_unknown_name_lists_the_nearest_calls(program, nearest) -> None:
    """A name `mac.ax` lacks used to end the run on a bare AttributeError;
    the error now lists the nearest calls across `mac`, `mac.ax`, and
    `mac.do`, as they are called, so the retry can be right."""
    lines = _stdin_stderr_lines(program)
    listed = lines.index("Nearest calls:")

    assert lines[listed - 1].startswith("AttributeError: 'Accessibility' object has no attribute")
    assert [line.strip() for line in lines[listed + 1 :]] == nearest


def test_a_step_loads_no_module_only_a_rarer_call_needs() -> None:
    """Every stdin step pays for each module it loads: the REPL, the
    nearest-call hint, the cross-app sweep, the bundle versions and
    `mac.route` cost a step 5ms of about 130 when loaded up front."""
    program = (
        "import sys\n"
        "rare = {'code', 'concurrent.futures', 'difflib', 'macos_harness.routes', 'plistlib'}\n"
        "print(sorted(rare & set(sys.modules)))\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "macos_harness.cli"],
        input=program, text=True, capture_output=True, timeout=10, check=False,
        env={**os.environ, "DO_NOT_TRACK": "1", "MACOS_HARNESS_BACKEND": "python"},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "[]\n"


def _harness(*argv: str) -> subprocess.CompletedProcess[str]:
    """``macos-harness`` with ``argv``, in its own process."""
    return subprocess.run(
        [sys.executable, "-m", "macos_harness.cli", *argv],
        text=True, capture_output=True, timeout=10, check=False,
        env={**os.environ, "DO_NOT_TRACK": "1", "MACOS_HARNESS_BACKEND": "python"},
    )


def test_run_gives_a_saved_program_its_args(tmp_path: Path) -> None:
    """Agents edited saved programs 77 times to change a pid or a label
    between runs; `run` hands each `--arg` to the program as a string."""
    flow = tmp_path / "flow.py"
    flow.write_text("import json\nprint(json.dumps(args, sort_keys=True))\n", encoding="utf-8")

    result = _harness(
        "run", str(flow),
        "--arg", "pid=123", "--arg", "label=Save as", "--arg", "query=a=b", "--arg", "note=",
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "label": "Save as", "note": "", "pid": "123", "query": "a=b",
    }


@pytest.mark.parametrize(
    ("program", "arguments", "complaint"),
    [
        ("print('ran')\n", ["--arg", "pid"], "expected NAME=VALUE, got 'pid'"),
        ("print('ran')\n", ["--arg", "=123"], "expected NAME=VALUE, got '=123'"),
        ("print('ran')\n", ["--arg", "pid=1", "--arg", "pid=2"], "give each --arg name once"),
        (None, [], "cannot read"),
        ("\n", [], "holds no Python code"),
    ],
    ids=["no-equals", "no-name", "name-twice", "missing-file", "empty-file"],
)
def test_run_refuses_a_bad_invocation_before_running(tmp_path: Path, program, arguments, complaint) -> None:
    flow = tmp_path / "flow.py"
    if program is not None:
        flow.write_text(program, encoding="utf-8")

    result = _harness("run", str(flow), *arguments)

    assert result.returncode == 2
    assert complaint in result.stderr
    assert result.stdout == ""


_STOP = "from macos_harness import ErrorCode, MacOSError\nraise MacOSError('stop', code=ErrorCode.TIMEOUT)\n"


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["--json-errors", "run", "FLOW"], "timeout"),
        (["run", "FLOW", "--json-errors"], "timeout"),
        (["-c", _STOP, "--json-errors"], "timeout"),
        (["skill", "no-such-page", "--json-errors"], "bad_request"),
    ],
    ids=["before-run", "after-the-file", "after-c-code", "after-another-subcommand"],
)
def test_json_errors_go_to_stderr_wherever_the_flag_goes(tmp_path: Path, argv, code) -> None:
    """Agents put the flag after `see` and were told it was unrecognized."""
    flow = tmp_path / "flow.py"
    flow.write_text(_STOP, encoding="utf-8")

    result = _harness(*[str(flow) if part == "FLOW" else part for part in argv])

    assert result.returncode == 1
    assert json.loads(result.stderr.splitlines()[-1])["code"] == code


def test_c_runs_one_line_with_the_stdin_namespace() -> None:
    """`-c` was "invalid choice", so agents wrapped one-liners in
    subprocess calls that piped them to stdin."""
    result = _harness("-c", "print(args, Path.__name__, present.__name__)")

    assert result.returncode == 0, result.stderr
    assert result.stdout == "{} Path present\n"


@pytest.mark.parametrize("options", [[], ["--json-errors", "--agent-id", "ann"]], ids=["alone", "after options"])
def test_a_dash_runs_the_program_on_stdin_as_python_reads_it(options: list[str]) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "macos_harness.cli", *options, "-"],
        input="print('ran')", text=True, capture_output=True, timeout=30, check=False,
    )

    assert (result.returncode, result.stdout) == (0, "ran\n"), result.stderr


def test_c_with_a_subcommand_is_refused_before_running() -> None:
    result = _harness("-c", "print('ran')", "skill")

    assert result.returncode == 2
    assert "drop -c or skill" in result.stderr
    assert result.stdout == ""


class _FakeMac:
    """`MacOS` as the `apps` and `state` commands use it."""

    asked: ClassVar[dict[str, object]] = {}

    def __init__(self, *, agent_id: str | None = None) -> None:
        self.agent_id = agent_id

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def list_apps(self) -> list[dict[str, object]]:
        return [
            {"name": "Finder", "bundle_id": "com.apple.finder", "pid": 501, "path": "/System/Finder.app"},
            {"name": "Safari", "bundle_id": "com.apple.Safari", "pid": 502, "path": "/Applications/Safari.app"},
            {"name": "node", "bundle_id": None, "pid": 503, "path": None},
        ]

    def get_app_state(self, app: object, **budget: object) -> dict[str, object]:
        _FakeMac.asked = {"app": app, **budget}
        cut = budget["max_nodes"] is not None
        return {"nodes": [], "coverage": {"complete": not cut, "node_cut": cut}}

    def menu_search(
        self, text: str, *, app: object, limit: int | None, refresh: bool
    ) -> list[dict[str, object]]:
        return [{"path": f"Window > {text} {index}"} for index in range(12)][:limit]


@pytest.fixture
def fake_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    monkeypatch.setattr("macos_harness.macos.MacOS", _FakeMac)


@pytest.mark.parametrize(
    ("argv", "pids"),
    [(["apps", "SAFARI"], [502]), (["apps", "com.apple"], [501, 502]), (["apps"], [501, 502, 503])],
    ids=["name-any-case", "bundle-id", "all"],
)
def test_apps_prints_one_line_per_app_whose_name_or_bundle_id_matches(
    fake_mac, capsys: pytest.CaptureFixture[str], argv, pids
) -> None:
    """Each `apps` call printed every app indented, 28K characters."""
    assert cli.main(argv) == 0

    lines = capsys.readouterr().out.splitlines()
    assert [json.loads(line)["pid"] for line in lines] == pids


def test_apps_with_no_match_says_so(fake_mac, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["apps", "Xcode"]) == 1

    out, err = capsys.readouterr()
    assert out == ""
    assert "contains 'Xcode'" in err


def test_tree_reads_the_whole_tree_unless_bounded(fake_mac, capsys: pytest.CaptureFixture[str]) -> None:
    """`state` stopped at 400 nodes and depth 25 by default; a bound given
    still cuts it, and says where."""
    assert cli.main(["tree", "Finder"]) == 0
    assert (_FakeMac.asked["max_nodes"], _FakeMac.asked["max_depth"]) == (None, None)
    assert capsys.readouterr().err == ""

    assert cli.main(["tree", "Finder", "--max-nodes", "5"]) == 0
    assert "--max-nodes 5" in capsys.readouterr().err


def test_menus_prints_every_match_by_default(fake_mac, capsys: pytest.CaptureFixture[str]) -> None:
    """`menus APP TEXT` printed the ten best matches."""
    assert cli.main(["menus", "Finder", "Untitled"]) == 0

    assert len(capsys.readouterr().out.splitlines()) == 12


class _FakeData:
    """`AppData` as the `files` and `shortcuts` commands use it: 1,500
    indexed files, and a shortcut that runs past any timeout given it."""

    def find_files(self, query: object = None, *, limit: int | None, **terms: object) -> dict[str, object]:
        paths = [f"/Users/demo/report-{index}.pdf" for index in range(1_500)]
        return {"query": "", "paths": paths[:limit], "total": len(paths), "seconds": 0.0}

    def run_shortcut(self, name: str, *, timeout: float | None, **options: object) -> dict[str, object]:
        if timeout is not None:
            raise cli.MacOSError(f"Shortcut {name!r} was still running", code="timeout")
        return {"name": name, "exit_status": 0}


def test_files_prints_every_match_by_default(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """`files` printed 1,000 paths and asked for a larger --limit."""
    monkeypatch.setattr("macos_harness.data.AppData", _FakeData)

    assert cli.main(["files", "--name", "report"]) == 0

    out, err = capsys.readouterr()
    assert (len(out.splitlines()), err) == (1_500, "")


def test_shortcuts_runs_a_shortcut_until_it_ends(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """`shortcuts NAME` stopped the shortcut at 60 s."""
    monkeypatch.setattr("macos_harness.data.AppData", _FakeData)

    assert cli.main(["shortcuts", "Export Everything"]) == 0

    assert json.loads(capsys.readouterr().out)["exit_status"] == 0


def test_stdin_unknown_name_lists_every_near_call() -> None:
    """The error listed the three nearest calls, though more were as near."""
    lines = _stdin_stderr_lines('mac.ax.wait_for("Save")\n')
    listed = lines.index("Nearest calls:")

    called = {line.strip().split("(")[0] for line in lines[listed + 1 :]}
    assert called == {"mac.ax.wait", "mac.wait_for_window", "mac.ax.wait_gone", "mac.data.wait_file", "mac.ax_wait_gone"}


def test_run_traceback_names_the_saved_file_and_line(tmp_path: Path) -> None:
    flow = tmp_path / "flow.py"
    flow.write_text("x = 1\nraise ValueError('stop')\n", encoding="utf-8")

    result = _harness("run", str(flow))

    assert result.returncode == 1
    assert f'File "{flow}", line 2' in result.stderr


@pytest.mark.parametrize(
    ("ending", "status", "raised"),
    [
        ("", 0, None),
        ("mac = None", 0, None),
        ("raise RuntimeError('stop')", 1, None),
        ("raise KeyboardInterrupt('stop')", None, KeyboardInterrupt),
        ("raise SystemExit('stop')", None, SystemExit),
        ("raise TypeError('stop')", None, TypeError),
    ],
)
def test_stdin_return_reaps_the_original_mac_even_when_retained_or_rebound(
    monkeypatch, pointer_children, ending, status, raised,
) -> None:
    retained = []
    monkeypatch.setenv("MACOS_HARNESS_BACKEND", "python")
    monkeypatch.setattr(sys, "_macos_harness_retained", retained, raising=False)
    program = (
        "import sys\n"
        "sys._macos_harness_retained.append(mac)\n"
        "mac.move(10, 20, coordinate_space='screen')\n"
        + ending
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(program))
    if raised is None:
        assert cli.main([]) == status
    else:
        with pytest.raises(raised):
            cli.main([])

    assert len(retained) == 1
    assert pointer_children[0].returncode == 0


@pytest.mark.parametrize("ending", ["", "raise SystemExit('stop')"])
def test_repl_return_reaps_its_retained_mac(monkeypatch, pointer_children, ending) -> None:
    retained = []
    monkeypatch.setenv("MACOS_HARNESS_BACKEND", "python")
    monkeypatch.setattr(sys, "_macos_harness_retained", retained, raising=False)
    program = (
        "import sys\n"
        "sys._macos_harness_retained.append(mac)\n"
        "mac.move(10, 20, coordinate_space='screen')\n"
        "mac = None\n"
        + ending
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(program))
    if ending:
        with pytest.raises(SystemExit, match="stop"):
            cli.main(["repl"])
    else:
        assert cli.main(["repl"]) == 0

    assert len(retained) == 1
    assert pointer_children[0].returncode == 0




def test_each_tools_one_line_shows_how_to_call_it_within_what_omp_shows() -> None:
    """A fifth of agents' Mac turns were `mac_<tool> --help`: the line omp shows said what a tool does, not how."""
    from macos_harness.tools import SHOWN, TOOLS

    assert set(SHOWN) == {tool.verb for tool in TOOLS}
    for tool in TOOLS:
        line = tool.to_json()["description"]
        call = line.partition(" Shell: ")[2].split(" [")[0].split()
        schema = tool.schema()
        # omp cuts what it shows of a tool command at 200 bytes.
        assert len(line.encode()) <= 200, tool.name
        assert call[0] == tool.name
        plain = [word for word in call[1:] if not word.startswith(("'", "-j"))]
        wanted = [name.upper() for name in schema["required"] if schema["properties"][name].get("type") not in ("array", "object")]
        assert plain == wanted, tool.name
        for flag in re.findall(r"--(?:no-)?([a-z][a-z-]*)", line.partition(" Shell: ")[2]):
            assert flag.replace("-", "_") in schema["properties"], (tool.name, flag)


@pytest.mark.parametrize(("tool", "option"), [
    ("mac_see", "--path"), ("mac_see", "--against"), ("mac_tour", "--here"), ("mac_press", "film"), ("mac_steps", "film"),
])
def test_the_new_options_are_found_without_help(tool: str, option: str) -> None:
    from macos_harness.tools import TOOLS

    assert option in next(each for each in TOOLS if each.name == tool).to_json()["description"]


def test_goto_offers_no_film() -> None:
    """goto takes pictures of its own with after see; film would do nothing there."""
    from macos_harness.tools import BY_VERB

    assert "film" not in BY_VERB["goto"].schema()["properties"]["after"]["enum"]


@pytest.mark.parametrize(("kept", "agent"), [
    ("2026-12-31T08-03-27-255Z_01a2cb20-1597-758c-9d34-2963778ed2d8.jsonl", "Main"),
    ("2026-12-31T08-03-27-255Z_01a2cb20/InstallerFix.jsonl", "InstallerFix"),
])
def test_a_program_in_an_omp_shell_goes_by_the_name_its_mac_tools_use(monkeypatch, kept: str, agent: str) -> None:
    """An id `mac_state` printed was unknown to the next `macos-harness run`, which numbered the window anew."""
    monkeypatch.setenv("PI_SESSION_ID", "01a2cb20-1597-758c-9d34-2963778ed2d8")
    monkeypatch.setenv("PI_SESSION_FILE", f"/sessions/{kept}")

    ran = subprocess.run(
        [sys.executable, "-m", "macos_harness.cli", "-c",
         "print(mac._overlay.agent_id, mac.whole_looks)"],
        capture_output=True, text=True, check=True,
    )

    assert ran.stdout.split() == [f"{agent}:01a2cb20-1597-758c-9d34-2963778ed2d8", "True"]
