"""One Python execution surface for the browser, macOS, and local files."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from ._version import __version__
from .errors import ErrorCode, MacOSError

if TYPE_CHECKING:
    from .macos import MacOS


def _omp_agent() -> str | None:
    """The name omp's Mac tools give the agent whose shell this is, so its
    programs share the control ids those tools printed; None outside omp."""
    import os

    session, kept = os.environ.get("PI_SESSION_ID"), os.environ.get("PI_SESSION_FILE")
    if not session or not kept:
        return None
    # A helper's session is kept in a file of its name, the main one's in a dated one.
    name = Path(kept).stem
    return f"{'Main' if name.endswith(session) else name[:27]}:{session}"


@contextmanager
def _mac(agent_id: str | None) -> Iterator[MacOS]:
    """A `MacOS` for one command. Unnamed inside omp it goes by the agent's
    own name there; its programs read what `state` returns, so that stays whole."""
    import os

    from .macos import MacOS

    named = agent_id or os.environ.get("MACOS_HARNESS_AGENT_ID")
    with MacOS(agent_id=named or _omp_agent()) as mac:
        mac.whole_looks = not named
        yield mac


@contextmanager
def _namespace(
    program_args: Mapping[str, str] | None = None, *, agent_id: str | None = None
) -> Iterator[dict[str, object]]:
    import subprocess

    from .browser import BrowserHarness
    from .macos import ServicePictures
    from .receipts import equals, gone, present

    with _mac(agent_id) as mac:
        mac.before_input_store = ServicePictures()
        yield {
            "__name__": "__macos_harness__",
            "args": dict(program_args or {}),
            "browser": BrowserHarness(),
            "mac": mac,
            "Path": Path,
            "equals": equals,
            "gone": gone,
            "present": present,
            "subprocess": subprocess,
        }


# A call with the wrong arguments raises before its body runs, naming the
# method by qualified name: "MacOS.scroll() got an unexpected keyword ...".
_BAD_CALL = re.compile(r"(\w+)\.(\w+)\(\) ")
# Its unknown keyword, and the hint Python 3.13+ appends by spelling alone.
_UNKNOWN_KEYWORD = re.compile(r"unexpected keyword argument '(\w+)'(?:\. Did you mean '\w+'\?)?$")


def _mac_surfaces(namespace: Mapping[str, object]) -> dict[str, object]:
    """The preloaded `mac` and the namespaces programs call through it."""
    from .macos import MacOS

    mac = namespace.get("mac")
    if not isinstance(mac, MacOS):
        return {}
    return {"mac": mac, "mac.ax": mac.ax, "mac.do": mac.do, "mac.data": mac.data}


def _plain_signature(method: Callable[..., object]) -> str:
    """``method``'s parameters as a call spells them, unannotated."""
    import inspect

    signature = inspect.signature(method)
    return str(
        signature.replace(
            parameters=[
                parameter.replace(annotation=parameter.empty)
                for parameter in signature.parameters.values()
            ],
            return_annotation=signature.empty,
        )
    )


def _abbreviated(keyword: str, parameters: Iterable[str]) -> str | None:
    """The one parameter whose words' initials spell ``keyword``, as
    ``delta_y`` does ``dy``; Python's own hint goes by spelling and offers
    ``y``."""
    found = [
        name for name in parameters
        if "_" in name and "".join(word[:1] for word in name.split("_")) == keyword
    ]
    return found[0] if len(found) == 1 else None


def _explain_bad_call(exc: TypeError, namespace: Mapping[str, object]) -> None:
    """End a misused harness call's error with the method's real signature,
    and point an abbreviated keyword at the parameter it stands for."""
    import inspect

    call = _BAD_CALL.match(str(exc))
    if call is None or call[2].startswith("_"):
        return
    surfaces = {**_mac_surfaces(namespace), "browser": namespace.get("browser")}
    for label, surface in surfaces.items():
        if type(surface).__name__ != call[1]:
            continue
        method = getattr(surface, call[2], None)
        if not callable(method):
            return
        unknown = _UNKNOWN_KEYWORD.search(str(exc))
        if unknown is not None:
            meant = _abbreviated(unknown[1], inspect.signature(method).parameters)
            if meant is not None:
                exc.args = (f"{str(exc)[: unknown.end(1) + 1]}. Did you mean '{meant}'?",)
        exc.add_note(f"Signature: {label}.{call[2]}{_plain_signature(method)}")
        return


def _nearness(missing: str, name: str) -> float:
    """How likely ``name`` is the call ``missing`` meant: a name one word
    apart from it ranks just below the same name, and any other by how
    alike the two are spelled."""
    import difflib

    if missing.startswith(f"{name}_") or name.startswith(f"{missing}_"):
        return 0.95
    return difflib.SequenceMatcher(None, missing, name).ratio()


def _call_text(label: str, surface: object, name: str) -> str:
    """``label.name``, with its parameters when it is a method; a property
    is named without being read."""
    import inspect

    raw = inspect.getattr_static(surface, name)
    if inspect.isfunction(raw) or isinstance(raw, (staticmethod, classmethod)):
        return f"{label}.{name}{_plain_signature(getattr(surface, name))}"
    return f"{label}.{name}"


def _point_at_nearest(exc: AttributeError, namespace: Mapping[str, object]) -> None:
    """End an error for a name `mac`, `mac.ax` or `mac.do` lacks with the
    nearest calls across all three, as they are called."""
    surfaces = _mac_surfaces(namespace)
    owner = next((label for label, surface in surfaces.items() if exc.obj is surface), None)
    if owner is None or not exc.name:
        return
    ranked = sorted(
        (-_nearness(exc.name, name), label != owner, label, name)
        for label, surface in surfaces.items()
        for name in dir(surface)
        if not name.startswith("_")
    )
    nearest = [
        _call_text(label, surfaces[label], name)
        for score, _elsewhere, label, name in ranked
        if -score >= 0.6
    ]
    if nearest:
        exc.add_note("Nearest calls:\n" + "\n".join(f"  {call}" for call in nearest))


def _execute(
    code: str,
    *,
    filename: str = "<macos-harness>",
    program_args: Mapping[str, str] | None = None,
    agent_id: str | None = None,
) -> int:
    if not code.strip():
        print("No Python code received on stdin", file=sys.stderr)
        return 2
    with _namespace(program_args, agent_id=agent_id) as namespace:
        try:
            exec(compile(code, filename, "exec"), namespace, namespace)  # noqa: S102
        except TypeError as exc:
            _explain_bad_call(exc, namespace)
            raise
        except AttributeError as exc:
            _point_at_nearest(exc, namespace)
            raise
    return 0


def _skill_text(reference: str | None) -> str:
    from importlib import resources

    root = resources.files("macos_harness").joinpath("skill")
    if not root.joinpath("SKILL.md").is_file():
        root = Path(__file__).resolve().parents[2] / "skills/macos-harness"
    if reference is None:
        return root.joinpath("SKILL.md").read_text(encoding="utf-8")
    references = root.joinpath("references")
    page = references.joinpath(f"{reference.removesuffix('.md')}.md")
    if not page.is_file():
        names = sorted(item.name.removesuffix(".md") for item in references.iterdir())
        raise MacOSError(
            f"no skill reference {reference!r}; choose one of: {', '.join(names)}",
            code=ErrorCode.BAD_REQUEST,
        )
    return page.read_text(encoding="utf-8")


def _app_query(value: str) -> str | int:
    """An app argument as `MacOS` reads it: all digits is a pid."""
    return int(value) if value.isascii() and value.isdigit() else value


def _program_arg(value: str) -> tuple[str, str]:
    """One ``--arg NAME=VALUE`` of `run`; the value may hold ``=`` too."""
    name, separator, text = value.partition("=")
    if not separator or not name:
        raise argparse.ArgumentTypeError(f"expected NAME=VALUE, got {value!r}")
    return name, text


def _for_guest(argv: Iterable[str], command: str | None) -> list[str]:
    """``argv`` without what only this Mac reads: ``--vm NAME``; before
    ``command``, ``--timeout SECONDS``; and after it, `see`'s ``--path
    FILE``, whose file this Mac saves. Each is spaced or joined by ``=``,
    the last two shortened as argparse lets them be."""
    kept: list[str] = []
    skip = False
    before_command = True
    for token in argv:
        flag = token.partition("=")[0]
        host_only = "--timeout" if before_command else "--path" if command == "see" else None
        if skip:
            skip = False
        elif flag == "--vm" or (host_only and len(flag) > 2 and host_only.startswith(flag)):
            skip = "=" not in token
        else:
            before_command = before_command and token != command
            kept.append(token)
    return kept


def _forward_to_vm(
    parser: argparse.ArgumentParser, args: argparse.Namespace, argv: list[str], program: str | None
) -> int:
    """Run this invocation inside VM ``args.vm`` instead of on this Mac;
    ``program`` is `run`'s file, read here because the guest cannot."""
    from . import client, vm

    forwarded = _for_guest(argv, args.command)
    stdin = program
    if args.command == "run":
        after_run = forwarded.index("run") + 1
        file_at = next(
            at for at in range(after_run, len(forwarded)) if Path(forwarded[at]) == args.file
        )
        forwarded[file_at] = "/dev/stdin"
    elif args.command is None and args.code is None:
        if sys.stdin.isatty():
            parser.print_help()
            return 2
        stdin = sys.stdin.read()
    elif args.command == "call":
        # A guest runs no service. Sent as a program, the call takes the guest's warm process.
        agent, arguments = _tool_call(args)
        request = client.request(args.tool.removeprefix("mac_"), args.app, agent, arguments)
        forwarded = [*(["--json-errors"] if args.json_errors else []), "--agent-id", agent]
        stdin = f"from macos_harness import worker\nraise SystemExit(worker.once({json.dumps(json.dumps(request))}))\n"
    elif args.command == "see" and args.path is not None:
        return vm.see(args.vm, forwarded, args.path, timeout=args.vm_timeout)
    return vm.run(args.vm, forwarded, stdin, timeout=args.vm_timeout)


def _run_vm(args: argparse.Namespace) -> int:
    from . import vm

    action = args.vm_action
    if action == "serve":
        return vm.serve()
    result: object
    if action == "list":
        result = vm.list_vms()
    elif action == "create":
        result = vm.create(args.name, base=args.base or vm.DEFAULT_BASE)
    elif action == "start":
        source = vm.Source.NONE if args.no_source else args.source or vm.Source.KEEP
        result = vm.start(args.name, source=source, timeout=args.timeout)
    elif action == "suspend":
        vm.suspend(args.name)
        result = {"name": args.name, "state": "suspended"}
    elif action == "stop":
        vm.stop(args.name, timeout=args.timeout, flush=not args.no_flush)
        result = {"name": args.name, "state": "stopped"}
    elif action == "snapshot":
        result = vm.snapshot(args.name, args.label)
    elif action == "reset":
        result = vm.reset(args.name, to=args.to)
    elif action == "put":
        result = vm.put(args.name, args.path, to=args.to, timeout=args.timeout)
    elif action == "delete":
        vm.delete(args.name)
        result = {"name": args.name, "deleted": True}
    else:
        result = {"launch_agent": str(vm.install_guest())}
    print(json.dumps(result, indent=2))
    return 0


def _tool_call(args: argparse.Namespace) -> tuple[str, dict[str, object]]:
    """The agent that makes a `call`, and its tool's arguments. A shell
    outside omp without ``--agent-id`` is one agent for as long as it lives."""
    import os

    text = sys.stdin.read() if args.args == "-" else args.args
    try:
        arguments = json.loads(text)
    except ValueError as exc:
        raise MacOSError(f"args must be JSON: {exc}", code=ErrorCode.BAD_REQUEST) from None
    if not isinstance(arguments, dict):
        raise MacOSError("args must be a JSON object", code=ErrorCode.BAD_REQUEST)
    agent = args.agent_id or os.environ.get("MACOS_HARNESS_AGENT_ID") or _omp_agent() or f"shell:{os.getppid()}"
    return agent, arguments


def _call_tool(args: argparse.Namespace) -> int:
    """Run one typed tool in the shared service and print what it says."""
    import os

    from . import client

    agent, arguments = _tool_call(args)
    reply = client.call(args.tool.removeprefix("mac_"), args.app, agent, arguments, host=os.getppid())
    print(client.printed(reply))
    return 1 if client.failed(reply) else 0


def _saved_program(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> tuple[str, dict[str, str]]:
    """`run`'s program and its ``args``; a bad invocation exits 2 before
    anything runs."""
    program_args = dict(args.program_args)
    if len(program_args) < len(args.program_args):
        parser.error("give each --arg name once")
    try:
        program = args.file.read_text(encoding="utf-8")
    except OSError as exc:
        parser.error(f"cannot read {args.file}: {exc.strerror or exc}")
    if not program.strip():
        parser.error(f"{args.file} holds no Python code")
    return program, program_args


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="macos-harness",
        description="Execute Python with browser, macOS, and filesystem access.",
        epilog=(
            "Typical usage:\n  macos-harness <<'PY'\n  print(mac.see('Spotify'))\n  PY\n"
            "  macos-harness -c 'print(mac.windows())'"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "--json-errors",
        action="store_true",
        help="write execution errors as JSON to stderr",
    )
    parser.add_argument("-c", dest="code", metavar="CODE", help="run CODE instead of stdin")
    parser.add_argument("--agent-id", help="name this agent's colored virtual pointer")
    parser.add_argument(
        "--vm", metavar="NAME", help="run inside the disposable VM NAME; see `macos-harness vm`"
    )
    parser.add_argument(
        "--timeout",
        dest="vm_timeout",
        type=float,
        metavar="SECONDS",
        help="with --vm: fail after waiting this many seconds for the guest to accept; "
        "unset, wait until it does or its server is gone",
    )
    errors = argparse.ArgumentParser(add_help=False)
    errors.add_argument(
        "--json-errors",
        action="store_true",
        default=argparse.SUPPRESS,
        help="write errors as JSON to stderr",
    )
    errors.add_argument(
        "--agent-id", default=argparse.SUPPRESS,
        help="name this agent's colored virtual pointer",
    )
    subparsers = parser.add_subparsers(dest="command")
    doctor = subparsers.add_parser(
        "doctor", parents=[errors], help="check macOS permissions and runtime"
    )
    doctor.add_argument(
        "--request", action="store_true", help="request missing global permissions"
    )
    apps = subparsers.add_parser(
        "apps", parents=[errors], help="list running macOS applications, one per line"
    )
    apps.add_argument(
        "name", nargs="?", help="only apps whose name or bundle ID contains this, any case"
    )
    subparsers.add_parser(
        "repl", parents=[errors], help="start a persistent interactive Python session"
    )
    skill = subparsers.add_parser(
        "skill", parents=[errors], help="print the macOS Harness skill card or one reference"
    )
    skill.add_argument("reference", nargs="?", help="a reference name, such as signatures")
    telemetry = subparsers.add_parser(
        "telemetry", help="inspect or change telemetry (off by default)"
    )
    telemetry.add_argument("action", nargs="?", choices=("status", "enable", "disable"))
    allow = subparsers.add_parser(
        "allow-secret-input",
        help="run only on the owner's explicit word: let text go to a password manager or password field",
    )
    allow.add_argument("--minutes", type=float, help="allow for this many minutes from now")
    allow.add_argument("--off", action="store_true", help="end the allowance")
    see = subparsers.add_parser(
        "see", parents=[errors], help="capture an app's window, or any window by --window-id"
    )
    see.add_argument(
        "app", nargs="?", type=_app_query, help="an app name, bundle ID, path, or pid"
    )
    see.add_argument("--path", help="write the PNG here instead of a temporary file")
    see.add_argument("--window-index", type=int, default=0)
    see.add_argument(
        "--window-id", type=int, help="any window, panel, or menu from mac.windows()"
    )
    see.add_argument("--max-width", type=int, default=1280)
    see.add_argument("--max-height", type=int, default=1280)
    see.add_argument(
        "--crop", type=float, nargs=4, metavar=("X", "Y", "WIDTH", "HEIGHT"),
        help="capture only this part of the window, in window points",
    )
    see.add_argument(
        "--zoom", type=float, default=1.0,
        help="draw the picture at this many times the screen's pixels per point",
    )
    see.add_argument(
        "--pointer", action="store_true", help="draw the virtual pointer onto the image"
    )
    state = subparsers.add_parser(
        "state", parents=[errors], help="print an app's window as compact text, a line per control"
    )
    state.add_argument("app", type=_app_query)
    state.add_argument("--query", help="only the lines that mention this, with their ancestors")
    state.add_argument("--window-id", type=int)
    tree = subparsers.add_parser(
        "tree", parents=[errors], help="print an application's whole AX tree as JSON, often very long"
    )
    tree.add_argument("app", type=_app_query)
    tree.add_argument("--screenshot", action="store_true")
    tree.add_argument("--max-depth", type=int, help="stop the walk this deep; unset reads the whole tree")
    tree.add_argument("--max-nodes", type=int, help="stop the walk at this many nodes; unset reads them all")
    tree.add_argument("--include-menu-bar", action="store_true")
    call = subparsers.add_parser(
        "call", parents=[errors],
        help="run one typed tool in the shared service; its reply says what changed",
    )
    call.add_argument("tool", help="a tool from `macos-harness tools`, as press or mac_press")
    call.add_argument("app", nargs="?", help="an app name, bundle ID, path, or pid")
    call.add_argument("args", nargs="?", default="{}", help="the tool's other arguments as JSON, or - for stdin")
    subparsers.add_parser("tools", help="list the typed tools and their arguments as JSON")
    subparsers.add_parser("mcp", help="serve the typed tools to an MCP client over stdio")
    serve = subparsers.add_parser("serve", help="run the shared service; launchd starts it")
    serve.add_argument("--with-parent", action="store_true", help="stop when stdin closes")
    sdef = subparsers.add_parser(
        "sdef", parents=[errors],
        help="print an app's AppleScript dictionary as JSON: its commands and classes",
    )
    sdef.add_argument("app", type=_app_query, help="an app name, bundle ID, path, or pid")
    menus = subparsers.add_parser(
        "menus", parents=[errors],
        help="print an app's menu index as JSON, or the items best matching TEXT one per line",
    )
    menus.add_argument("app", type=_app_query, help="a running app's name, bundle ID, or pid")
    menus.add_argument("text", nargs="?", help="only the best matches for this text")
    menus.add_argument("--limit", type=int, help="how many matches TEXT returns; unset, every match")
    menus.add_argument(
        "--refresh", action="store_true", help="read the menus again instead of the cached index"
    )
    run = subparsers.add_parser(
        "run",
        parents=[errors],
        help="run a saved program; each --arg NAME=VALUE lands in its `args` dict",
    )
    run.add_argument("file", type=Path, help="a Python program, run like one on stdin")
    run.add_argument(
        "--arg",
        action="append",
        default=[],
        type=_program_arg,
        dest="program_args",
        metavar="NAME=VALUE",
        help="a string the program reads as args[NAME]; repeat for more",
    )
    files = subparsers.add_parser(
        "files", parents=[errors], help="find files through Spotlight, one path per line"
    )
    files.add_argument("query", nargs="?", help="a raw mdfind query")
    files.add_argument("--name", help="part of the file name, any case")
    files.add_argument("--kind", help="a content type, such as com.adobe.pdf or public.image")
    files.add_argument("--content", help="a word in the file's text")
    files.add_argument("--onlyin", action="append", help="search only this folder; repeat for more")
    files.add_argument("--limit", type=int, help="list at most this many paths; unset, every match")
    file_info = subparsers.add_parser(
        "file-info", parents=[errors], help="print one file's Spotlight metadata as JSON"
    )
    file_info.add_argument("path")
    photos = subparsers.add_parser(
        "photos", parents=[errors],
        help="list photos of the Photos library by date and person, picture them on sheets, or copy them out",
    )
    photos.add_argument("name", nargs="*", help="only these, as IMG_4284")
    photos.add_argument("--since", help="taken on or after this local date or time, as 2026-12-29")
    photos.add_argument("--until", help="taken on or before this date, or before this time")
    photos.add_argument("--person", help="with a face Photos knows by this name")
    photos.add_argument("--sheet", type=Path, help="picture them, named, eight to a PNG, here and numbered beside it")
    photos.add_argument("--export", type=Path, metavar="DIR", help="copy them into this folder, from iCloud where need be")
    photos.add_argument("--jpeg", action="store_true", help="with --export: HEIC becomes JPEG")
    shortcuts = subparsers.add_parser(
        "shortcuts", parents=[errors],
        help="list shortcuts as JSON lines, or run one by name with no window",
    )
    shortcuts.add_argument("name", nargs="?", help="the shortcut to run")
    shortcuts.add_argument("--input", action="append", help="an input file; repeat for more")
    shortcuts.add_argument("--output", help="write the shortcut's result here")
    shortcuts.add_argument("--output-type", help="the result's content type")
    shortcuts.add_argument("--timeout", type=float, help="stop the shortcut after this many seconds")
    subparsers.add_parser(
        "spare",
        help="as this shell's coprocess, keep a loaded process ready for its next step",
    )
    vm = subparsers.add_parser(
        "vm", help="create, start, snapshot, reset and delete disposable macOS VMs"
    )
    vm_actions = vm.add_subparsers(dest="vm_action", required=True)
    vm_actions.add_parser("list", help="the VMs `vm create` made, with their snapshots")
    vm_create = vm_actions.add_parser("create", help="clone the base VM into a new stopped VM")
    vm_create.add_argument("name")
    vm_create.add_argument(
        "--from", dest="base", help="the tart VM to clone in place of the prepared base"
    )
    vm_start = vm_actions.add_parser(
        "start", help="boot a VM without a window, or resume a suspended one"
    )
    vm_start.add_argument("name")
    vm_sources = vm_start.add_mutually_exclusive_group()
    vm_sources.add_argument(
        "--source",
        type=Path,
        metavar="CHECKOUT",
        help="a macos-harness checkout whose code each --vm call sends the guest to run; "
        "unset, the VM keeps the one it was given",
    )
    vm_sources.add_argument(
        "--no-source", action="store_true", help="send no checkout: the guest runs its own harness"
    )
    vm_start.add_argument(
        "--timeout",
        type=float,
        help="fail after this many seconds; unset, wait until the guest answers or tart stops the VM",
    )
    vm_actions.add_parser(
        "suspend", help="save a VM's memory and stop it; `start` resumes it in seconds"
    ).add_argument("name")
    vm_stop = vm_actions.add_parser("stop", help="shut a VM down once its guest flushed its disk")
    vm_stop.add_argument("name")
    vm_stop.add_argument(
        "--timeout",
        type=float,
        help="fail, leaving the VM running, after this many seconds; unset, wait until the flush finishes",
    )
    vm_stop.add_argument(
        "--no-flush",
        action="store_true",
        help="cut the power without asking the guest to flush its disk, as for a guest that does not answer",
    )
    vm_snapshot = vm_actions.add_parser(
        "snapshot", help="keep a VM, with its memory when running, under a label"
    )
    vm_snapshot.add_argument("name")
    vm_snapshot.add_argument("label")
    vm_reset = vm_actions.add_parser("reset", help="put a VM back to a snapshot or its base")
    vm_reset.add_argument("name")
    vm_reset.add_argument("--to", metavar="LABEL", help="a snapshot label; the base without it")
    vm_put = vm_actions.add_parser(
        "put", help="copy a file or folder, such as an app, from this Mac into a running VM"
    )
    vm_put.add_argument("name")
    vm_put.add_argument("path", type=Path)
    vm_put.add_argument(
        "--to",
        metavar="FOLDER",
        help="the guest folder it lands in; /Applications for an app, the guest's home otherwise",
    )
    vm_put.add_argument(
        "--timeout",
        type=float,
        help="fail after waiting this many seconds for the guest to accept; unset, wait until it does",
    )
    vm_actions.add_parser("delete", help="delete a VM and its snapshots").add_argument("name")
    vm_actions.add_parser("serve", help="inside a guest: run programs the host forwards")
    vm_actions.add_parser(
        "install-guest", help="inside a guest: start `vm serve` from Terminal at every login"
    )
    return parser


def _print_json_line(payload: Mapping[str, object], *, file: TextIO) -> None:
    print(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), file=file)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    options = raw_argv[:-1]
    if raw_argv[-1:] == ["-"] and all(
        option in ("--agent-id", "--vm", "--timeout", "--json-errors") or before in ("--agent-id", "--vm", "--timeout")
        for before, option in zip(["", *options], options, strict=False)
    ):
        # As python reads it: the program is on stdin, which is the default here.
        raw_argv = options
    if argv is None:
        from .spare import run_in_spare

        status = run_in_spare(raw_argv)
        if status is not None:
            return status
    parser = _build_parser()
    args = parser.parse_args(raw_argv)
    if args.code is not None and args.command is not None:
        parser.error(f"-c runs CODE in place of a command; drop -c or {args.command}")
    if args.vm is not None and args.command in (
        "repl", "spare", "telemetry", "vm", "allow-secret-input", "mcp", "serve", "tools",
    ):
        parser.error(f"{args.command} runs only on this Mac; drop --vm")
    if args.vm_timeout is not None and args.vm is None:
        parser.error("--timeout bounds a --vm run's wait for its guest; add --vm NAME or drop it")
    if args.command == "telemetry":
        from .telemetry import run_cli as run_telemetry_cli

        return run_telemetry_cli([args.action] if args.action else [])
    if args.command == "allow-secret-input":
        from .macos import allow_secret_input

        if args.off == (args.minutes is not None) or (args.minutes is not None and args.minutes <= 0):
            parser.error("give --minutes N (more than 0) or --off")
        print(json.dumps(allow_secret_input(None if args.off else args.minutes)))
        return 0
    if args.command == "serve":
        from .service import serve

        return serve(with_parent=args.with_parent)
    if args.command == "mcp":
        from .mcp import serve_stdio

        return serve_stdio()
    if args.command == "tools":
        from .tools import TOOLS

        print(json.dumps([tool.to_json() for tool in TOOLS], indent=2))
        return 0
    if args.command == "spare":
        from .spare import serve_shell

        return serve_shell()
    saved = _saved_program(parser, args) if args.command == "run" else None

    started = time.monotonic()
    result: int | None = None
    try:
        # The guide is one text on both Macs, and a guest is sent the code without it.
        if args.vm is not None and args.command != "skill":
            result = _forward_to_vm(parser, args, raw_argv, saved[0] if saved else None)
            return result
        if args.command == "vm":
            result = _run_vm(args)
            return result
        if saved is not None:
            program, program_args = saved
            result = _execute(
                program, filename=str(args.file), program_args=program_args, agent_id=args.agent_id
            )
            return result
        if args.command == "call":
            result = _call_tool(args)
            return result
        if args.command == "doctor":
            from .client import status as service_status
            from .macos import MacOS
            from .spare import status as spare_status

            with MacOS(agent_id=args.agent_id) as mac:
                if args.request:
                    mac.request_permissions()
                print(json.dumps({
                    **mac.doctor(), "service": service_status(), "spare": spare_status(),
                }, indent=2))
            result = 0
            return result
        if args.command == "apps":
            with _mac(args.agent_id) as mac:
                apps = mac.list_apps()
            if args.name is not None:
                needle = args.name.casefold()
                apps = [
                    app for app in apps
                    if needle in app["name"].casefold() or needle in (app["bundle_id"] or "").casefold()
                ]
                if not apps:
                    raise MacOSError(
                        f"No running app's name or bundle ID contains {args.name!r}",
                        code=ErrorCode.APP_NOT_FOUND,
                    )
            for app in apps:
                _print_json_line(app, file=sys.stdout)
            result = 0
            return result
        if args.command == "skill":
            print(_skill_text(args.reference), end="")
            result = 0
            return result
        if args.command == "repl":
            import code

            with _namespace(agent_id=args.agent_id) as namespace:
                code.interact(
                    banner=(
                        "macos-harness: mac.see/key/type/click/ax/script, browser, "
                        "Path, and subprocess are ready"
                    ),
                    local=namespace,
                    exitmsg="",
                )
            result = 0
            return result
        if args.command == "see":
            with _mac(args.agent_id) as mac:
                result = mac.see(
                    args.app,
                    window_index=args.window_index,
                    window_id=args.window_id,
                    path=args.path,
                    max_width=args.max_width,
                    max_height=args.max_height,
                    crop=tuple(args.crop) if args.crop else None,
                    zoom=args.zoom,
                    show_pointer=args.pointer,
                )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            result = 0
            return result
        if args.command == "state":
            with _mac(args.agent_id) as mac:
                print(mac.state(args.app, query=args.query, window_id=args.window_id))
            result = 0
            return result
        if args.command == "tree":
            with _mac(args.agent_id) as mac:
                state = mac.get_app_state(
                    args.app,
                    screenshot=args.screenshot,
                    max_depth=args.max_depth,
                    max_nodes=args.max_nodes,
                    include_menu_bar=args.include_menu_bar,
                )
            print(json.dumps(state, indent=2, ensure_ascii=False))
            coverage = state["coverage"]
            if not coverage["complete"]:
                given = " or ".join(
                    f"--{flag} {value}"
                    for flag, value in (("max-nodes", args.max_nodes), ("max-depth", args.max_depth))
                    if value is not None
                )
                print(
                    f"macos-harness: the tree stopped at {given}; raise it to read further"
                    if given and (coverage.get("node_cut") or coverage.get("depth_cut"))
                    else "macos-harness: part of the tree did not answer, so it is incomplete",
                    file=sys.stderr,
                )
            result = 0
            return result
        if args.command == "sdef":
            with _mac(args.agent_id) as mac:
                found = mac.sdef(args.app)
            print(json.dumps(found, indent=2, ensure_ascii=False))
            result = 0
            return result
        if args.command == "menus":
            with _mac(args.agent_id) as mac:
                if args.text is None:
                    print(json.dumps(
                        mac.menu_index(args.app, refresh=args.refresh), indent=2, ensure_ascii=False
                    ))
                else:
                    for item in mac.menu_search(
                        args.text, app=args.app, limit=args.limit, refresh=args.refresh
                    ):
                        _print_json_line(item, file=sys.stdout)
            result = 0
            return result
        if args.command == "files":
            from .data import AppData

            found = AppData().find_files(
                args.query, name=args.name, kind=args.kind, content=args.content,
                onlyin=args.onlyin, limit=args.limit,
            )
            for path in found["paths"]:
                print(path)
            if found["total"] > len(found["paths"]):
                print(
                    f"macos-harness: {found['total']} files matched; raise --limit to list more",
                    file=sys.stderr,
                )
            result = 0
            return result
        if args.command == "file-info":
            from .data import AppData

            print(json.dumps(AppData().file_info(args.path), indent=2, ensure_ascii=False))
            result = 0
            return result
        if args.command == "photos":
            from .photos import Photos, sheets

            library = Photos()
            shown = library.find(since=args.since, until=args.until, person=args.person, names=args.name)
            synced = library.last_sync()
            print(f"{len(shown)} found; last synced with iCloud {synced:%Y-%m-%d %H:%M}" if synced else f"{len(shown)} found")
            for photo in shown:
                print(photo)
            for path in sheets(shown, args.sheet.expanduser()) if args.sheet else ():
                print(path)
            for path in library.export(shown, args.export, jpeg=args.jpeg) if args.export else ():
                print(path)
            result = 0
            return result
        if args.command == "shortcuts":
            from .data import AppData

            if args.name is None:
                for shortcut in AppData().shortcuts():
                    _print_json_line(shortcut, file=sys.stdout)
            else:
                ran = AppData().run_shortcut(
                    args.name, input=args.input, output=args.output,
                    output_type=args.output_type, timeout=args.timeout,
                )
                print(json.dumps(ran, indent=2, ensure_ascii=False))
            result = 0
            return result
        if args.command is None:
            if args.code is not None:
                result = _execute(args.code, filename="<-c>", agent_id=args.agent_id)
                return result
            if sys.stdin.isatty():
                parser.print_help()
                result = 2
                return result
            result = _execute(sys.stdin.read(), agent_id=args.agent_id)
            return result
        parser.error(f"unknown command: {args.command}")
    except (MacOSError, RuntimeError) as exc:
        if args.json_errors and isinstance(exc, MacOSError):
            from .receipts import OperationError

            payload = exc.to_json()
            if isinstance(exc, OperationError):
                payload["receipt"] = exc.receipt.to_json()
            _print_json_line(payload, file=sys.stderr)
        else:
            print(f"macos-harness: {exc}", file=sys.stderr)
        result = 1
        return result
    finally:
        from .telemetry import capture_cli

        capture_cli(args.command or "python", result == 0, time.monotonic() - started)


if __name__ == "__main__":
    raise SystemExit(main())
