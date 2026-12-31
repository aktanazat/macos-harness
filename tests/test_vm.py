from __future__ import annotations

import base64
import contextlib
import fcntl
import io
import itertools
import json
import os
import plistlib
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pytest

from macos_harness import cli, vm, worker
from macos_harness.errors import ErrorCode, MacOSError

_CLONE = '  clone) mkdir -p "$TART_HOME/vms/$3" && cp "$TART_HOME/vms/$2/config.json" "$TART_HOME/vms/$3/" ;;\n'
# Holds the lock `tart run` holds on a VM's config.json, which is how tart
# itself tells a VM runs, then says so through the file named second.
_HOLDER = """\
import fcntl, signal, sys
config = open(sys.argv[1], "r+")
fcntl.lockf(config, fcntl.LOCK_EX)
with open(sys.argv[2], "w") as told:
    told.write("held")
signal.pause()
"""


@pytest.fixture(autouse=True)
def _own_guest_port(monkeypatch):
    """A guest port of this test's own: suites of other checkouts run at
    the same time and bind the real one, so a fake guest of theirs answered
    this test's host, and theirs refused to start."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        monkeypatch.setattr(vm, "GUEST_PORT", probe.getsockname()[1])


def _tart_homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tart: Path) -> None:
    """Point the harness and ``tart`` at folders under ``tmp_path``, with a
    base VM whose config holds a machine identifier and MAC address for
    clones to copy, and the host's DHCP records at ``tmp_path``."""
    monkeypatch.setenv("MACOS_HARNESS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv(vm.TART_ENV, str(tart))
    monkeypatch.setenv("TART_HOME", str(tmp_path / "tart-home"))
    monkeypatch.setattr(vm, "_LEASES", tmp_path / "dhcpd_leases")
    monkeypatch.setattr(vm, "_RESERVATIONS", tmp_path / "bootptab")
    base = tmp_path / "tart-home" / "vms" / vm.DEFAULT_BASE
    base.mkdir(parents=True)
    config = {"os": "darwin", "ecid": "the base's", "macAddress": "0e:0a:00:1b:02:30"}
    (base / "config.json").write_text(json.dumps(config), encoding="utf-8")


def _config(tmp_path: Path, name: str) -> Path:
    return tmp_path / "tart-home" / "vms" / name / "config.json"


def _lease(
    tmp_path: Path, name: str = "t1", address: str = "127.0.0.1", expires: float = 3600, mac: str | None = None
) -> None:
    """Lease ``address`` to VM ``name``'s MAC address, or to ``mac``, as the
    host's DHCP server writes it: without leading zeros, expiring
    ``expires`` seconds from now."""
    mac = mac or json.loads(_config(tmp_path, name).read_text(encoding="utf-8"))["macAddress"]
    hardware = ":".join(f"{int(part, 16):x}" for part in mac.split(":"))
    with (tmp_path / "dhcpd_leases").open("a", encoding="utf-8") as leases:
        leases.write(
            f"{{\n\tname=guest\n\tip_address={address}\n\thw_address=1,{hardware}\n"
            f"\tidentifier=1,{hardware}\n\tlease={int(time.time() + expires):#x}\n}}\n"
        )


def _holding(tmp_path: Path, name: str = "t1") -> tuple[list[str], Path]:
    """A command that holds VM ``name``'s run lock until killed, and the
    pipe it says so through once it does."""
    told = tmp_path / f"{name}-held-{uuid.uuid4().hex}"
    os.mkfifo(told)
    return [sys.executable, "-c", _HOLDER, str(_config(tmp_path, name)), str(told)], told


@contextlib.contextmanager
def _tart_running(tmp_path: Path, name: str = "t1"):
    """VM ``name`` running, as tart tells: a process holds its run lock."""
    command, told = _holding(tmp_path, name)
    holder = subprocess.Popen(command)
    try:
        assert told.read_text(encoding="utf-8") == "held"
        yield holder
    finally:
        holder.kill()
        holder.wait()


def _fake_tart(tmp_path: Path) -> Path:
    """A tart that logs each call to ``tart-calls``."""
    tart = tmp_path / "tart"
    tart.write_text(
        f"#!/bin/sh\necho \"$1\" >> '{tmp_path}/tart-calls'\ncase \"$1\" in\n"
        f'  list) echo \'[{{"Name":"{vm.DEFAULT_BASE}","State":"stopped"}}]\' ;;\n'
        f"{_CLONE}esac\n",
        encoding="utf-8",
    )
    tart.chmod(0o755)
    return tart


@pytest.fixture
def running_t1(tmp_path, monkeypatch):
    """A VM t1, running, with an address."""
    _tart_homes(tmp_path, monkeypatch, _fake_tart(tmp_path))
    vm.create("t1")
    _lease(tmp_path)
    with _tart_running(tmp_path):
        yield


def _guest_sending(relative: str, tmp_path: Path) -> threading.Thread:
    """A guest that answers one run with a file at ``relative``; the host
    may hang up as soon as it reads the file's name."""
    listener = socket.create_server(("127.0.0.1", vm.GUEST_PORT))
    made = tmp_path / "made.txt"
    made.write_bytes(b"from the guest")

    def answer() -> None:
        with listener, listener.accept()[0] as sock, contextlib.suppress(OSError):
            vm._take_run(vm._receive(sock), tmp_path / "requests", sock)
            vm._give_back(sock, 0, "", "", [(relative, made)])

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    return thread


@pytest.mark.parametrize("relative", ["../escape.txt", "/private/var/tmp/escape.txt"])
def test_run_refuses_a_guest_file_outside_the_vm_folder(tmp_path, running_t1, relative):
    guest = _guest_sending(relative, tmp_path)

    with pytest.raises(MacOSError, match="outside its folder"):
        vm.run("t1", ["-c", "pass"], None)

    guest.join(timeout=5)
    files = tmp_path / "home" / "vms" / "t1" / "files"
    assert not (files / relative).resolve().exists()


def _answered_run(sock: socket.socket, stdout: str) -> None:
    """End a run whose request was read, with ``stdout``."""
    vm._send(sock, {"ready": True})
    vm._send(sock, {"exit": 0, "files": []})
    vm._send_stream(sock, io.BytesIO(stdout.encode()))
    vm._send_stream(sock, io.BytesIO(b""))


def test_a_guest_runs_this_macs_harness_unless_told_to_run_its_own(running_t1, capsys):
    """A base built weeks before answered `call` with an import error: its harness had no such module yet."""
    asked: list[dict[str, object]] = []

    def answer(request, sock) -> None:
        asked.append(request)
        if request["op"] == "ping":
            vm._send(sock, {"version": "0.5.0", "address": "192.0.2.1", "sources": True})
        else:
            _answered_run(sock, "")

    with _guest_answering(answer):
        vm.run("t1", ["-c", "pass"], None)
        _started(["t1", "--no-source"], capsys)
        vm.run("t1", ["-c", "pass"], None)

    ours = vm._package_digest(vm._package_files(Path(vm.__file__).parents[1]))
    assert [request.get("source") for request in asked if request["op"] != "ping"] == [ours, None]


def test_a_run_that_waits_on_a_permission_says_what_the_guests_screen_asks(running_t1, monkeypatch, capsys):
    """A program that listed the guest's Documents hung ten minutes on a prompt nobody saw."""
    monkeypatch.setattr(vm, "_REPORT_SECONDS", 0.2)
    seen = threading.Event()

    def answer(request, sock) -> None:
        if "UserNotificationCenter" in str(request["argv"]):
            _answered_run(sock, "“python3.12” would like to access files in your Documents folder.\n")
            seen.set()
            return
        vm._send(sock, {"ready": True})
        assert seen.wait(30)
        vm._send(sock, {"exit": 0, "files": []})
        vm._send_stream(sock, io.BytesIO(b"listed\n"))
        vm._send_stream(sock, io.BytesIO(b""))

    with _guest_answering(answer):
        assert vm.run("t1", ["-c", "import os; print(os.listdir('Documents'))"], None) == 0

    said = capsys.readouterr()
    assert said.out == "listed\n"
    assert "t1's screen asks: “python3.12” would like to access files in your Documents folder." in said.err


def _checkout(root: Path, version: str) -> Path:
    package = root / "src" / "macos_harness"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text(f"VERSION = {version!r}\n", encoding="utf-8")
    return root


def _guest_copy(checkout: Path, sources: Path) -> Path:
    """What a guest holds after the host sends ``checkout`` for a run that
    names it."""
    package = vm._package_files(checkout / "src")
    digest = vm._package_digest(package)
    assert vm._held_source(digest, sources) is None
    with tempfile.TemporaryFile() as archive:
        vm._package_zip(package, archive)
        archive.seek(0)
        folder = vm._unpack_source(archive, digest, sources)
    assert vm._held_source(digest, sources) == folder
    return folder


def test_a_changed_checkout_reaches_the_guest_as_a_new_copy(tmp_path):
    sources = tmp_path / "sources"
    sources.mkdir()
    checkout = _checkout(tmp_path / "checkout", "one")
    first = _guest_copy(checkout, sources)
    _checkout(checkout, "two")

    second = _guest_copy(checkout, sources)

    assert second != first
    assert "two" in (second / "macos_harness" / "__init__.py").read_text(encoding="utf-8")


def test_a_bundled_agent_made_executable_reaches_the_guest_executable(tmp_path):
    sources = tmp_path / "sources"
    sources.mkdir()
    checkout = _checkout(tmp_path / "checkout", "one")
    agent = checkout / "src" / "macos_harness" / "bin" / "macos-harness-agent"
    agent.parent.mkdir()
    agent.write_text("#!/bin/sh\necho agent\n", encoding="utf-8")
    agent.chmod(0o644)
    _guest_copy(checkout, sources)
    agent.chmod(0o755)

    folder = _guest_copy(checkout, sources)

    copied = folder / "macos_harness" / "bin" / "macos-harness-agent"
    assert os.access(copied, os.X_OK)


def test_a_picture_from_an_earlier_call_reaches_the_guest_with_its_record(tmp_path):
    root = (tmp_path / "files").resolve()
    picture = root / "earlier" / "macos-harness-see.png"
    picture.parent.mkdir(parents=True)
    picture.write_bytes(b"png")
    Path(f"{picture}.json").write_text('{"scale": 2}', encoding="utf-8")
    requests = tmp_path / "requests"
    requests.mkdir()

    sent = vm._named_files(root, ["-c", f"mac.click(x=1, y=2, screenshot='{picture}')"])

    assert sorted(sent) == ["earlier/macos-harness-see.png", "earlier/macos-harness-see.png.json"]
    assert vm._landing(requests, "earlier/macos-harness-see.png") == (requests / "earlier" / "macos-harness-see.png").resolve()
    with pytest.raises(ValueError):
        vm._landing(requests, "../outside")


def test_a_warm_broker_that_fails_to_start_leaves_the_warm_broker_to_the_next_run(tmp_path, monkeypatch):
    """The warm lock stayed taken, so every later run in the guest went cold."""
    requests = tmp_path / "requests"
    requests.mkdir()
    warm = vm._Warm(requests)

    def no_process(*args, **kwargs):
        raise OSError("cannot start a process")

    monkeypatch.setattr(vm.subprocess, "Popen", no_process)
    request = {"op": vm._RUN_OP, "argv": ["-c", "pass"], "stdin": False, "files": str(tmp_path), "inputs": []}
    host, guest = socket.socketpair()
    with host, guest, pytest.raises(OSError, match="cannot start a process"):
        vm._run_forwarded(request, requests, warm, guest)

    assert warm.lock.acquire(blocking=False)


def test_a_broker_that_fails_to_start_leaves_no_pipe_open(tmp_path, monkeypatch):
    """Each failed start left two of the broker's pipe ends open in the guest
    server for good."""
    warm = vm._Warm(tmp_path)
    open_before = len(os.listdir("/dev/fd"))
    started = subprocess.Popen
    starts: list[object] = []

    def start(argv, **kwargs):
        starts.append(argv)
        if len(starts) == 2:
            raise OSError("cannot start a process")
        return started(["/bin/cat"], **kwargs)

    monkeypatch.setattr(vm.subprocess, "Popen", start)
    warm.channel({"SETTING": "one"})
    with pytest.raises(OSError, match="cannot start a process"):
        warm.channel({"SETTING": "two"})

    _, pipes = warm.channel({"SETTING": "two"})
    os.write(pipes[1], b"ping")
    assert os.read(pipes[0], 4) == b"ping"
    for fd in pipes:
        os.close(fd)

    assert len(os.listdir("/dev/fd")) == open_before


def _stdlib_guest(home: Path) -> socket.socket:
    """A guest that takes each run as the real guest does but runs it with
    plain Python, its home at ``home``, and sends back the files it wrote to
    its temporary folder; closing the returned listener stops it."""
    listener = socket.create_server(("127.0.0.1", vm.GUEST_PORT))
    requests = home / "requests"
    requests.mkdir(parents=True)

    def serve() -> None:
        while True:
            try:
                sock = listener.accept()[0]
            except OSError:
                return
            with sock:
                taken = vm._take_run(vm._receive(sock), requests, sock)
                work = requests / "work"
                work.mkdir(exist_ok=True)
                done = subprocess.run(
                    [sys.executable, "-"],
                    input=(taken.stdin or "").replace(taken.host_root, str(requests)),
                    capture_output=True, text=True, check=False,
                    env={**os.environ, "HOME": str(home), "TMPDIR": f"{work}/"},
                )
                vm._give_back(
                    sock, done.returncode, done.stdout, done.stderr,
                    vm._written(work, requests, set(taken.placed)),
                )
                for path in [*taken.placed, *work.iterdir()]:
                    path.unlink(missing_ok=True)

    threading.Thread(target=serve, daemon=True).start()
    return listener


@pytest.fixture
def guest_home(tmp_path, running_t1):
    home = tmp_path / "guest"
    with _stdlib_guest(home):
        yield home


def test_a_run_starts_no_tart_process(tmp_path, guest_home):
    """Each run started `tart ip` to find the guest."""
    (tmp_path / "tart-calls").unlink()

    printed = vm._guest_program("t1", "print('ran')")

    assert printed == "ran\n"
    assert not (tmp_path / "tart-calls").exists()


def test_a_run_never_reaches_the_address_of_a_vm_tart_does_not_run(tmp_path, monkeypatch):
    """A stopped VM's address, still leased to it, reached whatever guest
    answered there now, and ran the program in it."""
    _tart_homes(tmp_path, monkeypatch, _fake_tart(tmp_path))
    vm.create("t1")
    _lease(tmp_path)
    reached: list[object] = []

    with (
        _guest_answering(lambda request, sock: reached.append(request)),
        pytest.raises(MacOSError, match="'t1' is not running") as raised,
    ):
        _without_hanging(lambda: vm.run("t1", ["-c", "pass"], None))

    assert raised.value.code == "vm.unreachable"
    assert reached == []


def test_a_run_finds_the_guest_at_the_lease_that_lasts_longest(tmp_path, monkeypatch):
    """`tart ip` picks the lease for the VM's MAC address that expires last
    and skips expired ones; finding the address here must pick the same."""
    _tart_homes(tmp_path, monkeypatch, _fake_tart(tmp_path))
    vm.create("t1")
    _lease(tmp_path, address="127.0.0.9", expires=-60)
    _lease(tmp_path, address="127.0.0.1", expires=7200)
    _lease(tmp_path, address="127.0.0.8", expires=3600)
    _lease(tmp_path, address="127.0.0.7", expires=9000, mac="0e:0a:00:1b:02:31")
    home = tmp_path / "guest"

    with _tart_running(tmp_path), _stdlib_guest(home):
        assert _without_hanging(lambda: vm._guest_program("t1", "print('ran')")) == "ran\n"


def _seeing_guest(home: Path, *, sends_picture: bool = True) -> socket.socket:
    """A guest whose `see` saves a picture and its capture record where the
    real one does: at ``--path``, a path of the guest's own, kept under
    ``home``, else in its temporary folder; and prints the picture's path.
    Without ``sends_picture`` it prints no path. Closing the returned
    listener stops it."""
    listener = socket.create_server(("127.0.0.1", vm.GUEST_PORT))
    requests = home / "requests"
    requests.mkdir(parents=True)

    def serve() -> None:
        while True:
            try:
                sock = listener.accept()[0]
            except OSError:
                return
            with sock:
                taken = vm._take_run(vm._receive(sock), requests, sock)
                work = requests / "work"
                work.mkdir(exist_ok=True)
                argv = taken.argv
                picture = (
                    home / argv[argv.index("--path") + 1].lstrip("/")
                    if "--path" in argv
                    else work / "macos-harness-see.png"
                )
                picture.parent.mkdir(parents=True, exist_ok=True)
                picture.write_bytes(b"png")
                Path(f"{picture}.json").write_text('{"scale": 2}', encoding="utf-8")
                shown = {"path": str(picture).replace(str(requests), taken.host_root)} if sends_picture else {}
                vm._give_back(
                    sock, 0, json.dumps({**shown, "width": 2}, indent=2) + "\n", "",
                    vm._written(work, requests, set(taken.placed)),
                )

    threading.Thread(target=serve, daemon=True).start()
    return listener


@pytest.mark.parametrize("given", ["shots/calc.png", "{tmp}/shots/calc.png"])
def test_see_path_in_a_vm_saves_the_picture_on_this_mac(tmp_path, monkeypatch, capsys, running_t1, given):
    """The guest saved it at that path in the guest, and it never came back."""
    monkeypatch.chdir(tmp_path)
    saved = tmp_path / "shots" / "calc.png"

    with _seeing_guest(tmp_path / "guest"):
        assert cli.main(["--vm", "t1", "see", "Calculator", "--path", given.format(tmp=tmp_path)]) == 0

    assert saved.read_bytes() == b"png"
    assert Path(f"{saved}.json").read_text(encoding="utf-8") == '{"scale": 2}'
    assert json.loads(capsys.readouterr().out) == {"path": str(saved), "width": 2}


def test_see_path_in_a_vm_fails_when_the_guest_sends_no_picture(tmp_path, capsys, running_t1):
    with _seeing_guest(tmp_path / "guest", sends_picture=False):
        error = _vm_error(["--vm", "t1", "see", "Calculator", "--path", str(tmp_path / "calc.png")], capsys)

    assert error["code"] == "vm.guest_failed"
    assert error["message"] == "t1 did not send back the picture `see` took"
    assert not (tmp_path / "calc.png").exists()


def test_put_lands_a_folder_whole(tmp_path, guest_home):
    kit = tmp_path / "kit"
    kit.mkdir()
    (kit / "data.bin").write_bytes(os.urandom(3 * vm._CHUNK + 4096))
    (kit / "tool").write_text("#!/bin/sh\necho tool\n", encoding="utf-8")
    (kit / "tool").chmod(0o755)
    (kit / "link").symlink_to("data.bin")

    put = vm.put("t1", kit, to="~/landing")

    landed = guest_home / "landing" / "kit"
    assert put["path"] == str(landed)
    assert put["bytes"] > 3 * vm._CHUNK
    assert (landed / "data.bin").read_bytes() == (kit / "data.bin").read_bytes()
    assert os.access(landed / "tool", os.X_OK)
    assert os.readlink(landed / "link") == "data.bin"
    assert not list((tmp_path / "home" / "vms" / "t1" / "files").glob("put-*"))


def test_a_run_sends_the_guest_a_named_file_of_any_size(tmp_path, guest_home):
    """The files a run named were refused past 64 MiB in all."""
    big = tmp_path / "home" / "vms" / "t1" / "files" / "big.bin"
    big.parent.mkdir(parents=True, exist_ok=True)
    with big.open("wb") as out:
        out.truncate(65 << 20)

    printed = vm._guest_program("t1", f"import os; print(os.path.getsize({str(big.resolve())!r}))")

    assert int(printed) == 65 << 20


def test_a_run_brings_back_a_file_of_any_size(tmp_path, guest_home):
    """Files a run wrote past 64 MiB in all were left in the guest."""
    program = (
        "import os\n"
        "with open(os.path.join(os.environ['TMPDIR'], 'big.bin'), 'wb') as out:\n"
        "    out.truncate(65 << 20)\n"
    )

    reply = vm._run("t1", [], program)

    assert reply["files"] == ["work/big.bin"]
    assert (tmp_path / "home" / "vms" / "t1" / "files" / "work" / "big.bin").stat().st_size == 65 << 20


def test_a_message_past_256_mib_crosses(tmp_path):
    """A control message past 256 MiB was refused as too large."""
    host, guest = socket.socketpair()
    size = (1 << 28) + 1
    body = b"{}" + b" " * (size - 2)

    def send() -> None:
        with host:
            host.sendall(vm._FRAME.pack(size) + body)

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    with guest:
        assert vm._receive(guest) == {}
    sender.join(timeout=30)


def test_put_lands_a_file_itself_in_the_guest_home(tmp_path, guest_home):
    note = tmp_path / "deep" / "note.txt"
    note.parent.mkdir()
    note.write_text("hello", encoding="utf-8")

    put = vm.put("t1", note)

    assert put["path"] == str(guest_home / "note.txt")
    assert (guest_home / "note.txt").read_text(encoding="utf-8") == "hello"


def _signed_bundle(bundle: Path, entitlements: dict[str, object], work: Path) -> None:
    """A bundle whose executable prints what its own library returns, signed
    with the hardened runtime and ``entitlements``, as Xcode signs one."""
    frameworks = bundle / "Contents" / "Frameworks"
    executable = bundle / "Contents" / "MacOS" / bundle.stem
    frameworks.mkdir(parents=True)
    executable.parent.mkdir()
    source = work / bundle.stem
    source.mkdir()
    (source / "lib.c").write_text("int lib(void) { return 42; }\n", encoding="utf-8")
    (source / "main.c").write_text(
        '#include <stdio.h>\nint lib(void);\nint main(void) { printf("%d\\n", lib()); return 0; }\n',
        encoding="utf-8",
    )
    library = frameworks / "liblib.dylib"
    subprocess.run(
        ["clang", "-dynamiclib", "-o", str(library), "-install_name", "@rpath/liblib.dylib", str(source / "lib.c")],
        check=True,
    )
    subprocess.run(
        ["clang", "-o", str(executable), str(source / "main.c"), str(library),
         "-Wl,-rpath,@executable_path/../Frameworks"],
        check=True,
    )
    (bundle / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleExecutable": bundle.stem, "CFBundleIdentifier": f"test.{bundle.stem}"})
    )
    granted = source / "granted.entitlements"
    granted.write_bytes(plistlib.dumps(entitlements))
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(library)], check=True, capture_output=True)
    subprocess.run(
        ["/usr/bin/codesign", "--force", "--sign", "-", "--options", "runtime",
         "--entitlements", str(granted), str(bundle)],
        check=True, capture_output=True,
    )


def _entitlements(code: Path) -> dict[str, object]:
    shown = subprocess.run(
        ["/usr/bin/codesign", "-d", "--entitlements", "-", "--xml", str(code)], capture_output=True, check=True
    )
    return plistlib.loads(shown.stdout)


def test_an_app_provisioned_elsewhere_is_resigned_to_run_without_profile_only_entitlements(tmp_path):
    entitlements = {"com.apple.application-identifier": "T.test.Probe", "com.apple.security.device.camera": True}
    app = tmp_path / "Probe.app"
    _signed_bundle(app / "Contents" / "Helpers" / "Core.app", entitlements, tmp_path)
    (app / "Contents" / "embedded.provisionprofile").write_bytes(b"profile")
    _signed_bundle(app, entitlements, tmp_path)

    dropped = vm._resign(app)

    assert dropped == ["com.apple.application-identifier"]
    assert not vm._profiles(app)
    for code in (app, app / "Contents" / "Helpers" / "Core.app"):
        assert _entitlements(code) == {"com.apple.security.device.camera": True}
        ran = subprocess.run([str(code / "Contents" / "MacOS" / code.stem)], capture_output=True, text=True, check=False)
        assert ran.stdout == "42\n", ran.stderr
    subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)], check=True)


def test_put_refuses_to_replace_a_build_running_in_the_guest(tmp_path, guest_home):
    running = guest_home / "C++ Lab (Beta).kit"
    running.mkdir()
    process = subprocess.Popen([str(running / "sleep"), "30"], executable="/bin/sleep")
    build = tmp_path / "C++ Lab (Beta).kit"
    build.mkdir()
    (build / "new").write_text("new build", encoding="utf-8")
    try:
        with pytest.raises(MacOSError, match="is running in the guest"):
            vm.put("t1", build)
    finally:
        process.kill()
        process.wait()

    assert running.is_dir()
    assert not (running / "new").exists()


def _scripted_tart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: str = "exit 1") -> Path:
    """A VM t1, its files unlocked, under a tart whose `list` reports the
    state written to the returned folder's ``state`` file; whose `run`
    runs ``run``; and whose `stop` notes itself in ``events``."""
    fake = tmp_path / "fake-tart"
    fake.mkdir()
    (fake / "state").write_text("", encoding="utf-8")
    tart = fake / "tart"
    tart.write_text(
        "#!/bin/sh\n"
        f"here='{fake}'\n"
        'case "$1" in\n'
        '  list) state=$(cat "$here/state"); if [ -z "$state" ]; then echo "[]"; '
        "else printf '[{\"Name\":\"t1\",\"State\":\"%s\"}%s]\\n' \"$state\" \"$(cat \"$here/others\" 2>/dev/null)\"; fi ;;\n"
        f"  run) {run} ;;\n"
        '  stop) echo stop >> "$here/events" ;;\n'
        f"{_CLONE}esac\n",
        encoding="utf-8",
    )
    tart.chmod(0o755)
    _tart_homes(tmp_path, monkeypatch, tart)
    nvram = tmp_path / "tart-home" / "vms" / "t1" / "nvram.bin"
    nvram.parent.mkdir(parents=True)
    nvram.write_bytes(b"")
    vm.create("t1")
    return fake


@pytest.fixture
def running_fake(tmp_path, monkeypatch):
    """`_scripted_tart`'s VM t1, running with an address, and the process
    whose run lock says it runs."""
    fake = _scripted_tart(tmp_path, monkeypatch)
    (fake / "state").write_text("running", encoding="utf-8")
    _lease(tmp_path)
    with _tart_running(tmp_path) as holder:
        yield fake, holder


def _stopped(fake: Path, holder: subprocess.Popen[bytes]) -> None:
    """Stop the VM ``holder`` runs, as tart lists and tells it."""
    holder.kill()
    holder.wait()
    (fake / "state").write_text("stopped", encoding="utf-8")


def _ecid(tmp_path: Path, name: str) -> str:
    """The machine identifier tart's config gives VM ``name``."""
    return json.loads((tmp_path / "tart-home" / "vms" / name / "config.json").read_text(encoding="utf-8"))["ecid"]


def test_each_vm_gets_a_machine_identifier_of_its_own(tmp_path, monkeypatch):
    """Clones kept the base's identifier, and none of them could resume
    while another ran."""
    _tart_homes(tmp_path, monkeypatch, _fake_tart(tmp_path))
    vm.create("t1")
    vm.create("t2")

    ids = [_ecid(tmp_path, name) for name in (vm.DEFAULT_BASE, "t1", "t2")]

    assert len(set(ids)) == 3
    for ecid in ids[1:]:
        assert list(plistlib.loads(base64.b64decode(ecid))) == ["ECID"]


def test_reset_to_the_base_keeps_the_vms_own_machine_identifier(tmp_path, monkeypatch):
    _tart_homes(tmp_path, monkeypatch, _fake_tart(tmp_path))
    vm.create("t1")
    own = _ecid(tmp_path, "t1")

    vm.reset("t1")

    assert _ecid(tmp_path, "t1") == own != _ecid(tmp_path, vm.DEFAULT_BASE)


def test_a_suspended_vm_does_not_resume_while_a_vm_with_its_machine_identifier_runs(tmp_path, monkeypatch):
    """Resuming then failed in tart and left the VM unable to resume."""
    fake = _scripted_tart(tmp_path, monkeypatch, f"touch '{tmp_path}/ran'")
    twin = tmp_path / "tart-home" / "vms" / "twin"
    twin.mkdir()
    (twin / "config.json").write_text(json.dumps({"ecid": _ecid(tmp_path, "t1")}), encoding="utf-8")
    (fake / "state").write_text("suspended", encoding="utf-8")
    (fake / "others").write_text(',{"Name":"twin","State":"running"}', encoding="utf-8")

    with pytest.raises(MacOSError, match="'t1' cannot resume while twin runs") as raised:
        _without_hanging(lambda: vm.start("t1"))

    assert raised.value.code == ErrorCode.BAD_REQUEST
    assert not (tmp_path / "ran").exists()


def _jumping_clock(monkeypatch: pytest.MonkeyPatch, at=None) -> None:
    """Make each reading of the monotonic clock 100 s later than the one
    before, and at each reading number ``at`` maps, call what it maps to."""
    readings = itertools.count()

    def monotonic() -> float:
        reading = next(readings)
        if at is not None and reading in at:
            at[reading]()
        return reading * 100.0

    monkeypatch.setattr(vm.time, "monotonic", monotonic)


def _guest_answering(answer) -> socket.socket:
    """A guest on the guest port that hands each request it takes, with its
    connection, to ``answer``; closing the returned listener stops it."""
    listener = socket.create_server(("127.0.0.1", vm.GUEST_PORT))

    def take(sock: socket.socket) -> None:
        with sock, contextlib.suppress(OSError):
            answer(vm._receive(sock), sock)

    def serve() -> None:
        while True:
            try:
                sock = listener.accept()[0]
            except OSError:
                return
            threading.Thread(target=take, args=(sock,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return listener


def _without_hanging(call):
    """``call``'s result, run in a thread so a wait that never ends fails
    the test instead of hanging it."""
    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            outcome["value"] = call()
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(60)
    assert not thread.is_alive(), "still waiting"
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def _started(argv: list[str], capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    """What `macos-harness vm start` printed for ``argv`` after `vm start`."""
    assert cli.main(["vm", "start", *argv]) == 0
    return json.loads(capsys.readouterr().out)


@pytest.fixture
def answering_vm(running_fake):
    """A running VM t1 whose guest answers each ping."""

    def answer(request, sock) -> None:
        vm._send(sock, {"version": "9", "address": "192.0.2.1", "sources": True})

    with _guest_answering(answer):
        yield


def test_start_without_a_source_keeps_the_one_the_vm_was_given(tmp_path, capsys, answering_vm):
    """A bare start dropped the checkout, so later runs quietly used the
    guest's installed harness."""
    checkout = _checkout(tmp_path / "checkout", "one")
    _started(["t1", "--source", str(checkout)], capsys)

    assert _started(["t1"], capsys)["source"] == str(checkout)


def test_start_with_no_source_drops_the_one_the_vm_was_given(tmp_path, capsys, answering_vm):
    checkout = _checkout(tmp_path / "checkout", "one")
    _started(["t1", "--source", str(checkout)], capsys)

    assert _started(["t1", "--no-source"], capsys)["source"] is None
    assert _started(["t1"], capsys)["source"] is None


def test_start_refuses_to_keep_a_checkout_that_is_gone(tmp_path, capsys, answering_vm):
    """Runs would have sent the guest an empty package, which runs its own harness."""
    checkout = _checkout(tmp_path / "checkout", "one")
    _started(["t1", "--source", str(checkout)], capsys)
    shutil.rmtree(checkout)

    with pytest.raises(MacOSError, match="has no src/macos_harness any more.*--no-source"):
        vm.start("t1")


def test_start_fails_at_once_with_what_tart_said_when_its_run_exits(tmp_path, monkeypatch):
    fake = _scripted_tart(tmp_path, monkeypatch, 'echo "Error: t1 is locked by another tart" >&2; exit 1')
    (fake / "state").write_text("stopped", encoding="utf-8")
    # Far longer than the test may take: only the exit itself can end the wait.
    monkeypatch.setattr(vm, "_POLL_SECONDS", 3600.0)

    with pytest.raises(MacOSError, match="exit 1.*locked by another tart") as raised:
        _without_hanging(lambda: vm.start("t1"))

    assert raised.value.code == "vm.tart_failed"


def test_start_waits_past_300s_for_a_slow_guest_and_says_what_it_waits_for(tmp_path, monkeypatch, capsys):
    """A guest that had not answered 300 s after starting was given up."""
    fake = _scripted_tart(tmp_path, monkeypatch, f"echo $$ > '{tmp_path}/run.pid'; exec sh '{tmp_path}/run.sh'")
    (fake / "state").write_text("stopped", encoding="utf-8")
    holding, told = _holding(tmp_path)
    (tmp_path / "run.sh").write_text(f"exec {shlex.join(holding)}\n", encoding="utf-8")
    # The run takes its lock before the first look, and leases the guest an
    # address only after five.
    _jumping_clock(monkeypatch, at={1: told.read_text, 6: lambda: _lease(tmp_path)})
    pings: list[object] = []

    def answer(request, sock) -> None:
        pings.append(request["op"])
        vm._send(sock, {"version": "9", "address": "192.0.2.1", "sources": True})

    try:
        with _guest_answering(answer):
            guest = vm.start("t1")
    finally:
        with contextlib.suppress(OSError, ValueError):
            os.kill(int((tmp_path / "run.pid").read_text(encoding="utf-8")), 9)

    assert guest["address"] == "192.0.2.1"
    assert pings == ["ping"]
    said = capsys.readouterr().err
    assert "macos-harness vm: booting t1" in said
    assert "waiting for t1 to answer (500s): no address is leased to t1 yet" in said


def test_start_fails_at_once_when_the_vm_stops_running(tmp_path, monkeypatch, running_fake):
    fake, holder = running_fake
    monkeypatch.setattr(vm.time, "sleep", lambda seconds: _stopped(fake, holder))

    with pytest.raises(MacOSError, match="tart lists it stopped") as raised:
        _without_hanging(lambda: vm.start("t1"))

    assert raised.value.code == "vm.unreachable"


def test_put_waits_for_the_guest_to_accept_and_says_so(tmp_path, monkeypatch, capsys, running_fake):
    """A run or put that the guest refused failed at once."""
    _jumping_clock(monkeypatch)
    home = tmp_path / "guest"
    listeners: list[socket.socket] = []
    pauses: list[float] = []

    def pause(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 3:
            listeners.append(_stdlib_guest(home))

    monkeypatch.setattr(vm.time, "sleep", pause)
    note = tmp_path / "note.txt"
    note.write_text("hello", encoding="utf-8")

    try:
        put = vm.put("t1", note)
    finally:
        for listener in listeners:
            listener.close()

    assert put["path"] == str(home / "note.txt")
    assert (home / "note.txt").read_text(encoding="utf-8") == "hello"
    assert len(pauses) == 3
    # A second between refused tries made a guest that came up wait up to
    # that long for the next.
    assert max(pauses) <= 0.05
    said = capsys.readouterr().err
    assert "waiting for t1 to accept a connection (300s): [Errno 61] Connection refused" in said


def test_a_run_fails_at_once_when_tart_lists_the_vm_stopped(tmp_path, monkeypatch):
    fake = _scripted_tart(tmp_path, monkeypatch)
    (fake / "state").write_text("stopped", encoding="utf-8")
    _lease(tmp_path)

    def pause(seconds: float) -> None:
        raise AssertionError("waited for a VM that is not running")

    monkeypatch.setattr(vm.time, "sleep", pause)

    with pytest.raises(MacOSError, match="'t1' is not running: tart lists it stopped") as raised:
        _without_hanging(lambda: vm.run("t1", ["-c", "pass"], None))

    assert raised.value.code == "vm.unreachable"


def _vm_error(argv: list[str], capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    """The JSON error `macos-harness --json-errors` printed for ``argv``."""
    assert _without_hanging(lambda: cli.main(["--json-errors", *argv])) == 1
    return json.loads(capsys.readouterr().err.splitlines()[-1])


def test_a_vm_run_gives_up_waiting_for_the_guest_at_its_timeout(monkeypatch, capsys, running_fake):
    """A --vm run took no timeout, so a guest that never accepted held it
    until the caller's own deadline killed it."""
    _jumping_clock(monkeypatch)

    error = _vm_error(["--vm", "t1", "--timeout", "250", "-c", "pass"], capsys)

    assert error["code"] == ErrorCode.TIMEOUT
    assert "did not accept a connection within 250s" in error["message"]


@pytest.mark.parametrize(
    ("argv", "guest_argv"),
    [
        (["--vm", "t1", "--timeout", "5", "-c", "pass"], ["-c", "pass"]),
        (["--timeout=5", "--vm=t1", "-c", "pass"], ["-c", "pass"]),
        (["--vm", "t1", "--time", "5", "apps"], ["apps"]),
        (["--vm", "t1", "--timeout", "5", "shortcuts", "Tidy", "--timeout", "7"], ["shortcuts", "Tidy", "--timeout", "7"]),
    ],
)
def test_a_vm_run_sends_the_guest_its_command_without_the_hosts_options(argv, guest_argv, capsys, running_fake):
    sent: list[object] = []

    with _guest_answering(lambda request, sock: sent.append(request["argv"])):
        _vm_error(argv, capsys)

    assert sent == [["--json-errors", *guest_argv]]


def test_a_typed_tool_runs_in_the_guest_as_its_agents_program(monkeypatch):
    """`call` refused --vm, so agents testing an app in a guest had none of the typed tools."""
    ran: list[tuple[list[str], str]] = []
    monkeypatch.setattr(vm, "run", lambda name, argv, stdin, timeout: ran.append((argv, stdin)) or 0)
    asked: list[dict[str, object]] = []
    monkeypatch.setattr(worker, "once", lambda line: asked.append(json.loads(line)) or 0)

    text = "it's \"quoted\"\nand two lines"
    cli.main(["--vm", "t1", "--agent-id", "a1", "call", "mac_type", "Notes", json.dumps({"text": text, "after": "see"})])

    (argv, program), = ran
    with pytest.raises(SystemExit, match="0"):
        exec(program, {})  # noqa: S102 - the program is what a guest would run
    assert argv == ["--agent-id", "a1"]
    assert asked == [
        {"verb": "type", "app": "Notes", "agent_id": "a1", "expect": None, "after": "see", "args": {"text": text}}
    ]


def test_the_guide_is_shown_without_asking_the_guest(monkeypatch, capsys):
    """Agents read it with --vm before their first call and got a traceback: a checkout is sent without it."""
    monkeypatch.setattr(vm, "run", lambda *_args, **_options: pytest.fail("asked the guest"))

    assert cli.main(["--vm", "t1", "skill", "vm"]) == 0
    assert capsys.readouterr().out.startswith("# Disposable VMs")


def test_timeout_without_a_vm_is_refused(capsys):
    with pytest.raises(SystemExit) as exited:
        cli.main(["--timeout", "5", "-c", "pass"])

    assert exited.value.code == 2
    assert "--timeout bounds a --vm run" in capsys.readouterr().err


def test_a_run_fails_at_once_when_the_guests_server_is_gone(capsys, running_fake):
    """A guest that had answered in this run and then stopped serving held
    the run until the caller's deadline, as if it were still starting."""
    with _guest_answering(lambda request, sock: vm._send(sock, {"version": "9", "address": "192.0.2.1"})):
        vm.start("t1")

    error = _vm_error(["--vm", "t1", "-c", "pass"], capsys)

    assert error["code"] == "vm.guest_failed"
    assert "`macos-harness vm stop t1 --no-flush`, then `macos-harness vm start t1`" in error["message"]


def _unanswered(monkeypatch: pytest.MonkeyPatch, tries: int | None = None) -> None:
    """Leave the next ``tries`` connections, or all, unanswered, as a guest
    drops a connection to a port nothing listens on."""
    connect = socket.create_connection
    left = itertools.count(tries, -1) if tries is not None else itertools.repeat(1)

    def create_connection(*args, **kwargs):
        if next(left) > 0:
            raise TimeoutError("timed out")
        return connect(*args, **kwargs)

    monkeypatch.setattr(vm.socket, "create_connection", create_connection)


def test_a_run_fails_at_once_when_the_guests_server_is_gone_unanswered(monkeypatch, capsys, running_fake):
    """A guest drops connections to a port nothing listens on as often as
    it refuses them; those runs waited for the caller's deadline."""
    with _guest_answering(lambda request, sock: vm._send(sock, {"version": "9", "address": "192.0.2.1"})):
        vm.start("t1")
    _unanswered(monkeypatch)

    error = _vm_error(["--vm", "t1", "-c", "pass"], capsys)

    assert error["code"] == "vm.guest_failed"
    assert "`macos-harness vm stop t1 --no-flush`, then `macos-harness vm start t1`" in error["message"]


def test_a_run_tries_again_after_one_unanswered_connection(tmp_path, monkeypatch, running_fake):
    """A guest that dropped one packet still serves; one unanswered try is
    no proof its server is gone."""
    home = tmp_path / "guest"
    with _stdlib_guest(home):
        vm._guest_program("t1", "print('first')")
        _unanswered(monkeypatch, tries=1)

        printed = _without_hanging(lambda: vm._guest_program("t1", "print('ran')"))

    assert printed == "ran\n"


def test_a_run_waits_for_a_guest_still_starting_in_a_new_run(tmp_path, monkeypatch, running_fake):
    """The guest answered in the VM's run before; tart runs it anew, as a
    raw `tart run` does, and its server is not up yet: that is a guest still
    starting, not one whose server is gone."""
    fake, holder = running_fake
    with _guest_answering(lambda request, sock: vm._send(sock, {"version": "9", "address": "192.0.2.1"})):
        vm.start("t1")
    _stopped(fake, holder)
    (fake / "state").write_text("running", encoding="utf-8")
    home = tmp_path / "guest"
    listeners: list[socket.socket] = []

    def pause(seconds: float) -> None:
        if not listeners:
            listeners.append(_stdlib_guest(home))

    monkeypatch.setattr(vm.time, "sleep", pause)

    try:
        with _tart_running(tmp_path):
            printed = _without_hanging(lambda: vm._guest_program("t1", "print('ran')"))
    finally:
        for listener in listeners:
            listener.close()

    assert printed == "ran\n"


def test_stop_cuts_power_only_once_the_guest_says_its_disk_is_flushed(tmp_path, monkeypatch, capsys, running_fake):
    """A flush not finished 30 s after stop asked for it had its power cut."""
    fake, _ = running_fake
    monkeypatch.setattr(vm, "_RETRY_SECONDS", 0.01)
    flushed = threading.Event()
    _jumping_clock(monkeypatch, at={4: flushed.set})

    def answer(request, sock) -> None:
        flushed.wait()
        with (fake / "events").open("a", encoding="utf-8") as events:
            events.write(f"{request['op']} done\n")
        vm._send(sock, {"synced": True})

    with _guest_answering(answer):
        _without_hanging(lambda: vm.stop("t1"))

    assert (fake / "events").read_text(encoding="utf-8").splitlines() == ["sync done", "stop"]
    assert "waiting for t1 to flush its disk (300s): no reply yet" in capsys.readouterr().err


def test_stop_fails_and_leaves_the_vm_running_when_the_flush_connection_drops(running_fake):
    fake, _ = running_fake

    with (
        _guest_answering(lambda request, sock: sock.close()),
        pytest.raises(MacOSError, match="connection failed while it flushed its disk.*stop t1 --no-flush") as raised,
    ):
        _without_hanging(lambda: vm.stop("t1"))

    assert raised.value.code == "vm.guest_failed"
    assert not (fake / "events").exists()


def test_stop_fails_at_once_when_the_vm_dies_during_the_flush(monkeypatch, running_fake):
    fake, holder = running_fake
    monkeypatch.setattr(vm, "_RETRY_SECONDS", 0.01)
    released = threading.Event()

    def answer(request, sock) -> None:
        _stopped(fake, holder)
        released.wait()

    try:
        with _guest_answering(answer), pytest.raises(MacOSError, match="tart lists it stopped") as raised:
            _without_hanging(lambda: vm.stop("t1"))
    finally:
        released.set()

    assert raised.value.code == "vm.unreachable"
    assert not (fake / "events").exists()


def test_stop_gives_up_waiting_for_the_flush_at_the_callers_timeout(monkeypatch, running_fake):
    fake, _ = running_fake
    monkeypatch.setattr(vm, "_RETRY_SECONDS", 0.01)
    _jumping_clock(monkeypatch)
    released = threading.Event()

    try:
        with (
            _guest_answering(lambda request, sock: released.wait()),
            pytest.raises(MacOSError, match="did not flush its disk within 250s.*stop t1 --no-flush") as raised,
        ):
            _without_hanging(lambda: vm.stop("t1", timeout=250))
    finally:
        released.set()

    assert raised.value.code == ErrorCode.TIMEOUT
    assert not (fake / "events").exists()


def test_stop_no_flush_cuts_the_power_of_a_guest_that_does_not_answer(capsys, running_fake):
    """Only `vm delete` or a raw `tart stop` powered off such a guest."""
    fake, _ = running_fake

    assert _without_hanging(lambda: cli.main(["vm", "stop", "t1", "--no-flush"])) == 0

    assert (fake / "events").read_text(encoding="utf-8").splitlines() == ["stop"]
    assert json.loads(capsys.readouterr().out) == {"name": "t1", "state": "stopped"}


def _held_files(tmp_path: Path):
    """t1's nvram, locked as the tart process running it locks it."""
    holder = (tmp_path / "tart-home" / "vms" / "t1" / "nvram.bin").open("rb")
    fcntl.flock(holder, fcntl.LOCK_EX)
    return holder


def test_stop_waits_past_30s_for_tart_to_let_go_and_says_so(tmp_path, monkeypatch, capsys):
    """tart holding a VM's files 30 s after stopping it was given up on."""
    fake = _scripted_tart(tmp_path, monkeypatch)
    (fake / "state").write_text("suspended", encoding="utf-8")
    holder = _held_files(tmp_path)
    clock = itertools.count(0, 100)
    monkeypatch.setattr(vm.time, "monotonic", lambda: next(clock))
    waits: list[float] = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 3:
            holder.close()

    monkeypatch.setattr(vm.time, "sleep", sleep)

    vm.stop("t1")

    assert len(waits) == 3
    assert "macos-harness vm: tart still holds t1's files 300s after stopping it" in capsys.readouterr().err


def test_suspend_fails_when_tart_lists_the_vm_running_again_while_it_waits(tmp_path, monkeypatch):
    fake = _scripted_tart(tmp_path, monkeypatch)
    (fake / "state").write_text("running", encoding="utf-8")
    holder = _held_files(tmp_path)
    clock = itertools.count(0, 100)
    monkeypatch.setattr(vm.time, "monotonic", lambda: next(clock))

    try:
        with pytest.raises(MacOSError, match="running again") as raised:
            vm.suspend("t1")
    finally:
        holder.close()

    assert raised.value.code == "vm.tart_failed"
