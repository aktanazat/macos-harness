"""Disposable macOS virtual machines, so agent work stays off the host's desktop.

The host clones, starts, suspends, snapshots, resets and deletes guests with
tart (https://github.com/cirruslabs/tart), headless. Inside a guest,
`macos-harness vm serve` runs from the guest's Terminal, which holds the
guest's Accessibility and Screen Recording grants, and runs each program the
host forwards with the guest's own harness, or with the copy of a host checkout
the host sends it. Files a forwarded program writes to its temporary directory,
such as `mac.see` pictures, come back to the host.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import enum
import fcntl
import hashlib
import io
import ipaddress
import json
import os
import plistlib
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import BinaryIO, NamedTuple, TypedDict

from ._paths import config_dir
from ._version import __version__
from .errors import ErrorCode, MacOSError
from .spare import ENV as SPARE_ENV

TART_ENV = "MACOS_HARNESS_TART"
DEFAULT_BASE = "macos-harness-base"
GUEST_PORT = 47821
GUEST_AGENT_LABEL = "com.github.macos-harness.vm-guest"

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}")
_SNAPSHOT = ".snapshot."
_RUN_FLAGS = (
    "--no-graphics", "--no-clipboard", "--no-audio", "--no-usb-accessories", "--suspendable"
)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_SOURCES_KEPT = 3
# How often a wait for a guest or for tart says what it waits for; how
# often a wait for a reply looks whether the VM still runs; how long one
# try to connect to a guest lasts, 16 times the slowest of 300 connections
# to a running guest on a loaded host, so a try whose packet a starting
# guest dropped is made again soon; and how soon a failed try is made
# again, which costs a file read and a packet on the VM's own network.
# None of them ends a wait.
_REPORT_SECONDS = 10.0
_RETRY_SECONDS = 1.0
_CONNECT_SECONDS = 0.25
_POLL_SECONDS = 0.05
_LOCK_RETRY_SECONDS = 0.1
# Where `tart ip` looks for a VM's address: a DHCP reservation for its MAC
# address, else the leases the host's DHCP server handed out.
_RESERVATIONS = Path("/etc/bootptab")
_LEASES = Path("/var/db/dhcpd_leases")
# <sys/fcntl.h> struct flock: l_start, l_len, l_pid, l_type, l_whence.
_FLOCK = struct.Struct("qqihh")
# sysctl names CTL_KERN, KERN_PROC, KERN_PROC_PID; the struct kinfo_proc
# they return opens with the process's start time, a struct timeval.
_KERN_PROC_PID = (1, 14, 1)
_TIMEVAL = struct.Struct("qi")
# Every message is frames, each a 4-byte big-endian length and that many
# bytes. A control message is one frame of JSON; a stream is frames of raw
# bytes, up to `_CHUNK` each, ended by an empty frame, so a file or an
# output of any size crosses without either side holding it whole.
_FRAME = struct.Struct(">I")
_CHUNK = 1 << 20
# The guest op that takes a run as streams; a guest that answers it as an
# unknown op runs a harness from before streams.
_RUN_OP = "stream_run"
# `sync_volume_np` flags from <unistd.h>: write through the disk's cache,
# and return only once the writes are done.
_SYNC_VOLUME_FULLSYNC = 0x01
_SYNC_VOLUME_WAIT = 0x02


class VM(TypedDict):
    name: str
    state: str
    base: str
    snapshots: list[str]


class Guest(TypedDict):
    name: str
    version: str
    address: str
    source: str | None


class _Record(TypedDict):
    base: str
    source: str | None
    # Whether its runs send no harness, so the guest runs the one installed there.
    own_harness: bool


class _Ran(TypedDict):
    exit: int
    stdout: str
    stderr: str
    files: list[str]


class Put(TypedDict):
    name: str
    path: str
    bytes: int
    resigned: bool
    dropped_entitlements: list[str]


_LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
    "LaunchServices.framework/Support/lsregister"
)
_PUT_FINISH = """\
import hashlib, json, shutil, subprocess
from pathlib import Path
archive = Path({archive!r})
folder = Path({folder!r}).expanduser()
target = folder / {item!r}
unpacked = folder / ("." + {token!r})
try:
    digest = hashlib.sha256()
    with archive.open("rb") as packed:
        for block in iter(lambda: packed.read(1 << 20), b""):
            digest.update(block)
    if digest.hexdigest() != {digest!r}:
        raise SystemExit("the copy arrived damaged; run `vm put` again")
    listed = subprocess.run(
        ["/bin/ps", "-axww", "-o", "command="], capture_output=True, text=True, check=True
    ).stdout
    if any(line.startswith(str(target) + "/") for line in listed.splitlines()):
        raise SystemExit(f"{{target.name}} is running in the guest; quit it first")
    folder.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(
        ["/usr/bin/ditto", "-x", "-k", str(archive), str(unpacked)], capture_output=True, text=True
    )
    if done.returncode:
        raise SystemExit(f"unpacking failed: {{done.stderr.strip()}}")
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    else:
        target.unlink(missing_ok=True)
    (unpacked / {item!r}).rename(target)
    if target.suffix == ".app":
        subprocess.run([{lsregister!r}, "-f", str(target)], check=True)
    print(json.dumps({{"path": str(target)}}))
finally:
    shutil.rmtree(unpacked, ignore_errors=True)
"""


def _tart_path() -> str:
    found = os.environ.get(TART_ENV) or shutil.which("tart")
    if not found:
        raise MacOSError(
            f"tart is not installed: put it on PATH or name it in {TART_ENV}",
            code=ErrorCode.UNSUPPORTED_OP,
        )
    return found


def _tart_env() -> dict[str, str]:
    # Without this, `tart clone` deletes cached restore images and OCI
    # layers whenever it judges the disk too full for the clone.
    return {**os.environ, "TART_NO_AUTO_PRUNE": "1"}


def _tart(*args: str) -> str:
    done = subprocess.run(
        [_tart_path(), *args], capture_output=True, text=True, env=_tart_env(), check=False
    )
    if done.returncode:
        raise MacOSError(
            f"tart {args[0]} failed: {(done.stderr or done.stdout).strip()}",
            code="vm.tart_failed",
            details={"args": list(args), "exit": done.returncode},
        )
    return done.stdout


def _check_name(value: str, what: str) -> str:
    if not _NAME.fullmatch(value):
        raise MacOSError(
            f"{what} {value!r} must be letters, digits and dashes, starting with a letter or digit",
            code=ErrorCode.BAD_REQUEST,
        )
    return value


def _home(name: str) -> Path:
    return config_dir() / "vms" / name


def _tart_vms() -> dict[str, str]:
    """Every tart VM on this Mac, with its state."""
    return {vm["Name"]: vm["State"] for vm in json.loads(_tart("list", "--format", "json"))}


def _tart_folder(name: str) -> Path:
    return Path(os.environ.get("TART_HOME") or Path.home() / ".tart") / "vms" / name


def _record(name: str) -> _Record:
    """What `create` and `start` noted about ``name``; refuses a VM `create`
    did not make."""
    _check_name(name, "VM name")
    try:
        saved = json.loads((_home(name) / "vm.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise MacOSError(
            f"no VM named {name!r} was made with `macos-harness vm create`",
            code=ErrorCode.BAD_REQUEST,
        ) from None
    return {
        "base": saved["base"], "source": saved.get("source"), "own_harness": saved.get("own_harness") is True,
    }


def _save(name: str, record: _Record) -> None:
    (_home(name) / "vm.json").write_text(json.dumps(record), encoding="utf-8")


def _base(name: str) -> str:
    """The VM ``name`` was cloned from; refuses a VM `create` did not make."""
    return _record(name)["base"]


def _snapshot_name(name: str, label: str) -> str:
    return name + _SNAPSHOT + _check_name(label, "snapshot label")


def _describe(name: str, tart: Mapping[str, str]) -> VM:
    prefix = name + _SNAPSHOT
    return {
        "name": name,
        "state": tart.get(name, "missing"),
        "base": _base(name),
        "snapshots": sorted(vm[len(prefix):] for vm in tart if vm.startswith(prefix)),
    }


def list_vms() -> list[VM]:
    """The VMs `create` made, each with its state, base and snapshot labels."""
    names = sorted(record.parent.name for record in (config_dir() / "vms").glob("*/vm.json"))
    tart = _tart_vms()
    return [_describe(name, tart) for name in names]


def _refuse_running(source: str, vms: Mapping[str, str]) -> None:
    """A running VM's disk copies torn, so ``source`` must be stopped."""
    if vms.get(source) == "running":
        raise MacOSError(
            f"{source!r} is running; stop it before copying its disk", code=ErrorCode.BAD_REQUEST
        )


def create(name: str, *, base: str = DEFAULT_BASE) -> VM:
    """Clone ``base`` into a new stopped VM ``name`` with a machine
    identifier of its own. The clone shares the base's disk blocks until
    either writes them."""
    _check_name(name, "VM name")
    vms = _tart_vms()
    if name in vms or _home(name).exists():
        raise MacOSError(f"a VM named {name!r} already exists", code=ErrorCode.BAD_REQUEST)
    _refuse_running(base, vms)
    home = _home(name)
    home.mkdir(parents=True)
    _save(name, {"base": base, "source": None, "own_harness": False})
    try:
        _tart("clone", base, name)
    except BaseException:
        shutil.rmtree(home)
        raise
    _give_machine_id(name)
    return _describe(name, _tart_vms())


def _machine_id(name: str) -> object:
    """The machine identifier tart's config gives ``name``, None without
    one."""
    try:
        config = json.loads((_tart_folder(name) / "config.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    return config.get("ecid")


def _give_machine_id(name: str, ecid: object = None) -> None:
    """Give ``name`` machine identifier ``ecid``, a new one when None: a
    tart clone keeps its source's, and a VM's saved memory cannot be
    restored while another VM with its identifier runs."""
    if ecid is None:
        # What VZMacMachineIdentifier().dataRepresentation holds.
        number = secrets.randbits(62) | 1 << 62
        ecid = base64.b64encode(plistlib.dumps({"ECID": number}, fmt=plistlib.FMT_BINARY)).decode()
    path = _tart_folder(name) / "config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["ecid"] = ecid
    path.write_text(json.dumps(config), encoding="utf-8")


def _twins_running(name: str, vms: Mapping[str, str]) -> list[str]:
    """The running tart VMs that share ``name``'s machine identifier."""
    own = _machine_id(name)
    return sorted(
        other for other, state in vms.items()
        if state == "running" and other != name and _machine_id(other) == own
    )


def _is_checkout(folder: Path) -> bool:
    return (folder / "src" / "macos_harness" / "__init__.py").is_file()


def _checked_source(source: str | os.PathLike[str]) -> str:
    found = Path(source).expanduser().resolve()
    if not _is_checkout(found):
        raise MacOSError(
            f"{found} is not a macos-harness checkout: it has no src/macos_harness",
            code=ErrorCode.BAD_REQUEST,
        )
    return str(found)


class Source(enum.Enum):
    """What `start` does about the harness a VM's runs send when it is given
    no checkout: keep what the VM has, or let the guest run its own."""

    KEEP = "keep"
    NONE = "none"


def start(
    name: str, *, source: str | os.PathLike[str] | Source = Source.KEEP, timeout: float | None = None
) -> Guest:
    """Boot ``name`` without a window, or resume it if suspended, and return
    once its guest harness answers. With ``source``, a macos-harness checkout
    on this Mac, every later `run` sends the guest that checkout's code as it
    stands then, and the guest runs it in place of its installed harness.
    With `Source.NONE`, the guest runs its own; with `Source.KEEP`, the VM
    keeps what an earlier start gave it, or, given nothing yet, runs this
    Mac's harness, which the one its base was built with may trail. It waits as long as the guest
    takes, saying on stderr what it waits for every `_REPORT_SECONDS`, and
    fails at once when the tart process it started exits or tart lists the
    VM as no longer running; with ``timeout``, it also fails after that
    many seconds."""
    record = _record(name)
    if source is Source.NONE:
        record["source"], record["own_harness"] = None, True
    elif source is not Source.KEEP:
        record["source"], record["own_harness"] = _checked_source(source), False
    elif record["source"] is not None and not _is_checkout(Path(record["source"])):
        # Runs would send the guest an empty package, and it would run its own.
        raise MacOSError(
            f"{name}'s checkout {record['source']} has no src/macos_harness any more; "
            "start it with another --source, or --no-source to run the guest's own harness",
            code=ErrorCode.BAD_REQUEST,
        )
    vms = _tart_vms()
    state = vms.get(name)
    if state == "suspended" and (twins := _twins_running(name, vms)):
        # The Virtualization framework refuses that restore, and tart's
        # failed try rewrites the VM's NVRAM, so it never resumes again.
        raise MacOSError(
            f"{name!r} cannot resume while {', '.join(twins)} runs: they share a machine "
            f"identifier, so its saved memory cannot be restored now; suspend or stop "
            f"{twins[0]} first",
            code=ErrorCode.BAD_REQUEST,
            details={"running": twins},
        )
    run = None
    if state != "running":
        _report(f"{'resuming' if state == 'suspended' else 'booting'} {name}")
        log = _home(name) / "tart.log"
        with log.open("ab") as output:
            written = output.tell()
            process = subprocess.Popen(
                [_tart_path(), "run", *_RUN_FLAGS, name],
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                env=_tart_env(), start_new_session=True,
            )
        run = _TartRun(process, log, written)
    waiting = _Waiting(name, timeout, run)
    while True:
        try:
            reply = _call(name, {"op": "ping"}, waiting, "answer")
            break
        except OSError as exc:
            # A guest still starting may drop the connection it accepted.
            waiting.check("answer", str(exc) or type(exc).__name__)
            waiting.pause()
    if record["source"] is not None and reply.get("sources") is not True:
        raise MacOSError(
            f"{name!r} runs a harness too old to take a source; rebuild its base",
            code=ErrorCode.UNSUPPORTED_OP,
        )
    _save(name, record)
    return {
        "name": name,
        "version": str(reply["version"]),
        "address": str(reply["address"]),
        "source": record["source"],
    }


class _TartRun(NamedTuple):
    """A `tart run` that `start` began, and where in ``log`` its output
    begins."""

    process: subprocess.Popen[bytes]
    log: Path
    written: int

    def stopped(self, name: str) -> MacOSError:
        """The error for this run having exited before the guest answered,
        with what it wrote."""
        with self.log.open("rb") as output:
            output.seek(self.written)
            said = output.read().decode("utf-8", "replace").strip()
        status = self.process.returncode
        return MacOSError(
            f"tart stopped {name!r} while it started (exit {status})"
            + (f": {said}" if said else f"; see {self.log}"),
            code="vm.tart_failed",
            details={"exit": status, "log": str(self.log)},
        )


class _Waiting:
    """A wait on ``name``'s guest that lasts as long as the guest takes.
    `check` fails at once on a real signal: the `tart run` it watches
    exited, or, with none to watch, no tart process runs the VM. It also
    fails once a caller's ``timeout`` passed, and says on stderr every
    `_REPORT_SECONDS` what the wait is for. `pause` waits `_POLL_SECONDS`,
    and the watched run's exit ends it at once."""

    def __init__(self, name: str, timeout: float | None, run: _TartRun | None = None) -> None:
        self.name, self.timeout, self.run = name, timeout, run
        self.started = self.reported = time.monotonic()

    def check(self, what: str, why: str) -> None:
        if self.run is not None:
            if self.run.process.poll() is not None:
                raise self.run.stopped(self.name)
        elif _running_as(self.name) is None and (state := _tart_vms().get(self.name)) != "running":
            raise MacOSError(
                f"{self.name!r} is not running: tart lists it {state or 'missing'}",
                code="vm.unreachable",
            )
        now = time.monotonic()
        if self.timeout is not None and now - self.started > self.timeout:
            raise MacOSError(
                f"{self.name!r} did not {what} within {self.timeout:g}s", code=ErrorCode.TIMEOUT
            )
        if now - self.reported >= _REPORT_SECONDS:
            _report(f"waiting for {self.name} to {what} ({now - self.started:.0f}s): {why}")
            self.reported = now

    def pause(self) -> None:
        if self.run is None:
            time.sleep(_POLL_SECONDS)
            return
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.run.process.wait(timeout=_POLL_SECONDS)
        if self.run.process.returncode is not None:
            raise self.run.stopped(self.name)


def suspend(name: str) -> None:
    """Save ``name``'s memory to disk and stop it; the next `start` resumes
    it where it was in a few seconds instead of booting."""
    _base(name)
    if _tart_vms().get(name) != "running":
        raise MacOSError(f"{name!r} is not running", code=ErrorCode.BAD_REQUEST)
    _tart("suspend", name)
    _wait_released(name)


def _wait_released(name: str) -> None:
    """Return once the tart process that ran ``name`` let go of its files;
    tart reports a VM stopped or suspended before it does, and a `tart run`
    started meanwhile fails to lock them. It waits as long as tart takes,
    saying so on stderr every `_REPORT_SECONDS`, and fails when tart lists
    the VM running again, which would hold the files on."""
    started = reported = time.monotonic()
    while True:
        with (_tart_folder(name) / "nvram.bin").open("rb") as nvram:
            try:
                fcntl.flock(nvram, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                return
        now = time.monotonic()
        if now - reported >= _REPORT_SECONDS:
            if _tart_vms().get(name) == "running":
                raise MacOSError(
                    f"{name!r} is running again, so tart holds its files", code="vm.tart_failed"
                )
            _report(f"tart still holds {name}'s files {now - started:.0f}s after stopping it")
            reported = now
        time.sleep(_LOCK_RETRY_SECONDS)


def _report(text: str) -> None:
    print(f"macos-harness vm: {text}", file=sys.stderr, flush=True)


def stop(name: str, *, timeout: float | None = None, flush: bool = True) -> None:
    """Power ``name`` off. tart cuts the guest's power instead of shutting
    macOS down, so a running guest first flushes its disk, and the power is
    cut only once it says the flush finished, however long that takes,
    saying on stderr every `_REPORT_SECONDS` what it waits for. It fails
    and leaves the VM running when the guest's connection fails or tart
    lists the VM as no longer running, or with ``timeout`` once that many
    seconds pass. Without ``flush``, the power is cut at once, losing the
    writes the guest had not put on its disk. A suspended VM loses the
    memory it saved."""
    _base(name)
    state = _tart_vms().get(name)
    if state == "running" and flush:
        try:
            _flush(name, timeout)
        except MacOSError as exc:
            if exc.code == "vm.unreachable":
                raise
            raise MacOSError(
                f"{exc}; it is still running. `macos-harness vm stop {name} --no-flush` cuts "
                "its power without the flush, losing what the guest had not written to its disk",
                code=exc.code,
                details=exc.details,
            ) from None
    elif state not in ("running", "suspended"):
        return
    _power_off(name)


def _flush(name: str, timeout: float | None) -> None:
    """Return once ``name``'s guest says it wrote its disk's dirty buffers."""
    try:
        flushed = _call(name, {"op": "sync"}, _Waiting(name, timeout), "flush its disk")
    except OSError as exc:
        raise MacOSError(
            f"{name}'s connection failed while it flushed its disk ({exc})", code="vm.guest_failed"
        ) from None
    if flushed.get("synced") is not True:
        raise MacOSError(f"{name} did not say its disk was flushed", code="vm.guest_failed")


def _power_off(name: str) -> None:
    _tart("stop", name)
    _wait_released(name)


def _copy_vm(source: str, target: str) -> None:
    """Make tart VM ``target`` an APFS clone of stopped or suspended VM
    ``source``, saved memory and network identity included."""
    origin, copy = _tart_folder(source), _tart_folder(target)
    files = [str(path) for path in origin.iterdir() if path.is_file()]
    partial = copy.parent.parent / f"macos-harness-copy-{uuid.uuid4().hex}"
    partial.mkdir()
    done = subprocess.run(
        ["/bin/cp", "-c", *files, str(partial)], capture_output=True, text=True, check=False
    )
    if done.returncode:
        shutil.rmtree(partial, ignore_errors=True)
        raise MacOSError(
            f"copying {source!r} to {target!r} failed: {done.stderr.strip()}",
            code="vm.tart_failed",
        )
    shutil.rmtree(copy, ignore_errors=True)
    partial.rename(copy)


def snapshot(name: str, label: str) -> VM:
    """Keep ``name`` as snapshot ``label``, replacing one of that label. A
    running VM is suspended for the copy and resumed, so the snapshot keeps
    its open apps and memory and `reset` returns to them in seconds."""
    _base(name)
    target = _snapshot_name(name, label)
    running = _tart_vms().get(name) == "running"
    if running:
        suspend(name)
    _copy_vm(name, target)
    if running:
        start(name)
    return _describe(name, _tart_vms())


def reset(name: str, *, to: str | None = None) -> VM:
    """Put ``name`` back to snapshot ``to``, or to its base when ``to`` is
    None. A VM that was running runs again afterward: from the snapshot's
    saved memory when it has one, else from a boot."""
    record = _record(name)
    origin = _snapshot_name(name, to) if to is not None else record["base"]
    vms = _tart_vms()
    if origin not in vms:
        raise MacOSError(f"{name!r} has no snapshot {to!r}", code=ErrorCode.BAD_REQUEST)
    if to is None:
        _refuse_running(origin, vms)
    running = vms.get(name) == "running"
    if vms.get(name) in ("running", "suspended"):
        _power_off(name)
    if to is None:
        own = _machine_id(name)
        _tart("clone", origin, name, "--overwrite")
        # The VM keeps its identity, unless it only ever had the base's.
        _give_machine_id(name, None if own in (None, _machine_id(origin)) else own)
    else:
        _copy_vm(origin, name)
    if running:
        start(name)
    return _describe(name, _tart_vms())


def delete(name: str) -> None:
    """Stop ``name`` and delete it, its snapshots, and the files its
    programs sent back. Its disk goes too, so it is not flushed first."""
    _base(name)
    if _tart_vms().get(name) in ("running", "suspended"):
        _power_off(name)
    prefix = name + _SNAPSHOT
    for vm in _tart_vms():
        if vm == name or vm.startswith(prefix):
            _tart("delete", vm)
    shutil.rmtree(_home(name))


def _exactly(sock: socket.socket, count: int) -> bytes:
    buffer = bytearray()
    while len(buffer) < count:
        chunk = sock.recv(min(count - len(buffer), _CHUNK))
        if not chunk:
            raise ConnectionError("the other side closed the connection")
        buffer += chunk
    return bytes(buffer)


def _send(sock: socket.socket, payload: Mapping[str, object]) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode()
    sock.sendall(_FRAME.pack(len(data)) + data)


def _receive(sock: socket.socket) -> dict[str, object]:
    (length,) = _FRAME.unpack(_exactly(sock, _FRAME.size))
    try:
        message = json.loads(_exactly(sock, length))
    except ValueError as exc:
        raise ConnectionError(f"a message was not JSON: {exc}") from None
    if not isinstance(message, dict):
        raise ConnectionError("a message was not a JSON object")
    return message


def _send_stream(sock: socket.socket, source: BinaryIO) -> None:
    """Send everything ``source`` reads, a frame a chunk, then the empty
    frame that ends the stream."""
    while chunk := source.read(_CHUNK):
        sock.sendall(_FRAME.pack(len(chunk)) + chunk)
    sock.sendall(_FRAME.pack(0))


def _receive_stream(sock: socket.socket, sink: BinaryIO) -> None:
    """Write one stream's frames to ``sink`` until the empty frame that
    ends it."""
    while length := _FRAME.unpack(_exactly(sock, _FRAME.size))[0]:
        sink.write(_exactly(sock, length))


def _running_as(name: str) -> str | None:
    """Which `tart run` runs ``name`` now, as its pid and start time, None
    when none does. tart's own test of running is whether a process holds
    the lock `tart run` takes on the VM's config.json; the start time tells
    apart a later run that was given the same pid."""
    try:
        fd = os.open(_tart_folder(name) / "config.json", os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        held = fcntl.fcntl(fd, fcntl.F_GETLK, _FLOCK.pack(0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET))
    finally:
        os.close(fd)
    _, _, pid, kind, _ = _FLOCK.unpack(held)
    if kind == fcntl.F_UNLCK:
        return None
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 4)(*_KERN_PROC_PID, pid)
    size = ctypes.c_size_t(0)
    if libc.sysctl(mib, len(mib), None, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), f"reading process {pid} failed")
    process = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, len(mib), process, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), f"reading process {pid} failed")
    if size.value < _TIMEVAL.size:
        return None  # it exited after the lock was read
    seconds, microseconds = _TIMEVAL.unpack_from(process.raw)
    return f"{pid}@{seconds}.{microseconds:06d}"


def _mac(text: str) -> tuple[int, ...] | None:
    """A MAC address written as six hex numbers, as tart and bootpd write
    them, the latter without leading zeros."""
    parts = text.split(":")
    if len(parts) != 6 or not all(re.fullmatch(r"[0-9A-Fa-f]{1,2}", part) for part in parts):
        return None
    return tuple(int(part, 16) for part in parts)


def _ipv4(text: str) -> str | None:
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        return None


def _reserved(mac: tuple[int, ...]) -> list[str]:
    """The addresses /etc/bootptab reserves for ``mac``."""
    try:
        lines = _RESERVATIONS.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    found = []
    for line in lines:
        fields = line.split()
        if line.startswith("#") or len(fields) < 4 or fields[1] != "1" or _mac(fields[2]) != mac:
            continue
        if (address := _ipv4(fields[3])) is not None:
            found.append(address)
    return found


def _leased(mac: tuple[int, ...]) -> list[tuple[int, str]]:
    """The unexpired leases the host's DHCP server gave ``mac``, each as
    when it expires and its address."""
    try:
        text = _LEASES.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    found = []
    for block in re.findall(r"^\{\n(.*?)^\}$", text, re.MULTILINE | re.DOTALL):
        fields = dict(line.strip().partition("=")[::2] for line in block.splitlines())
        kind, _, hardware = fields.get("hw_address", "").partition(",")
        address = _ipv4(fields.get("ip_address", ""))
        expires = fields.get("lease", "")
        if kind != "1" or _mac(hardware) != mac or address is None:
            continue
        if re.fullmatch(r"0x[0-9a-fA-F]+", expires) and int(expires, 16) > time.time():
            found.append((int(expires, 16), address))
    return found


def _address(name: str) -> str:
    """``name``'s address, found as `tart ip` finds it but without its
    process: the reservation for the VM's MAC address, else its unexpired
    lease that lasts longest. The lease is read afresh each time, so it is
    never older than the host's DHCP server's own record."""
    config = json.loads((_tart_folder(name) / "config.json").read_text(encoding="utf-8"))
    mac = _mac(str(config.get("macAddress")))
    if mac is None:
        raise MacOSError(f"tart's config for {name} has no MAC address", code="vm.tart_failed")
    reserved = _reserved(mac)
    if len(reserved) > 1:
        raise MacOSError(
            f"{_RESERVATIONS} reserves more than one address for {name}: {', '.join(reserved)}",
            code=ErrorCode.BAD_REQUEST,
        )
    if reserved:
        return reserved[0]
    leased = _leased(mac)
    if not leased:
        raise ConnectionError(f"no address is leased to {name} yet")
    return max(leased)[1]


def _accepted_in(name: str) -> str | None:
    """The tart run, as `_running_as` names it, in which ``name``'s guest
    last accepted a connection."""
    try:
        return (_home(name) / "accepted").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _note_accepted(name: str, run: str) -> None:
    if _accepted_in(name) != run:
        noted = _home(name) / f".accepted-{uuid.uuid4().hex}"
        noted.write_text(run, encoding="utf-8")
        noted.replace(_home(name) / "accepted")


def _connect(name: str, waiting: _Waiting, what: str) -> socket.socket:
    """A connection to ``name``'s guest once it accepts one, trying again
    `_POLL_SECONDS` after each failed try until ``waiting`` ends; its reads
    wait as long as they take. An address is used only while the same tart
    process runs the VM from before it is looked up until the connection is
    made: no other VM then holds the VM's MAC address, since `tart run`
    gives a VM a new one when a running VM has it, nor its lease.

    A guest whose `vm serve` is gone looks like one still starting: a
    guest drops or refuses a connection to a port nothing listens on, at
    one time one, at another the other, both while it starts and after.
    What tells them apart is what came before in the same run: a guest
    that accepted a connection since this tart process started the VM had
    its server up, so two tries in a row it refuses or leaves unanswered,
    the second to rule out a dropped packet, fail at once; in a run whose
    guest accepted none yet, the guest is taken to be starting, after
    `vm start` or a raw `tart run`, and the wait goes on."""
    doubted = False
    while True:
        run = _running_as(name)
        try:
            if run is None:
                raise ConnectionError(f"tart has not started {name} yet")
            sock = socket.create_connection((_address(name), GUEST_PORT), timeout=_CONNECT_SECONDS)
        except (ConnectionRefusedError, TimeoutError) as exc:
            served = run == _accepted_in(name)
            if served and doubted:
                raise _server_gone(name) from None
            doubted = served
            waiting.check(what, f"{exc}: the guest is still starting, or `vm serve` does not run in it")
            waiting.pause()
            continue
        except OSError as exc:
            doubted = False
            waiting.check(what, str(exc) or type(exc).__name__)
            waiting.pause()
            continue
        if _running_as(name) != run:
            sock.close()
            waiting.check(what, f"tart restarted {name}")
            continue
        _note_accepted(name, run)
        sock.settimeout(None)
        # tart cuts a guest's power without closing its connections;
        # keepalive notices the missing guest instead of waiting forever.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, 15)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        return sock


def _server_gone(name: str) -> MacOSError:
    return MacOSError(
        f"{name}'s guest refused or left unanswered two connections in a row, though it "
        "accepted one since tart started it, so `macos-harness vm serve` no longer runs in "
        "the guest: its Terminal window closed, its user logged out, or it stopped. Restart it: "
        f"`macos-harness vm stop {name} --no-flush`, then `macos-harness vm start {name}`",
        code="vm.guest_failed",
    )


def _answer(name: str, reply: dict[str, object]) -> dict[str, object]:
    """``reply``, unless the guest answered with an error."""
    if "error" not in reply:
        return reply
    if reply["error"] == f"unknown op {_RUN_OP!r}":
        raise MacOSError(
            f"{name} runs a harness too old to stream a run; update the harness in it "
            "(`macos-harness skill vm`, The base)",
            code=ErrorCode.UNSUPPORTED_OP,
        )
    raise MacOSError(f"{name}: {reply['error']}", code="vm.guest_failed")


def _call(name: str, request: Mapping[str, object], waiting: _Waiting, what: str) -> dict[str, object]:
    """Send ``request`` once the guest accepts a connection and return its
    reply, however long it takes to come, unless ``waiting`` ends first."""
    with _connect(name, waiting, what) as sock:
        _send(sock, request)
        while not select.select([sock], [], [], _RETRY_SECONDS)[0]:
            waiting.check(what, "no reply yet")
        return _answer(name, _receive(sock))


def _ran(name: str, reply: Mapping[str, object]) -> tuple[int, list[str]]:
    """``reply`` as a finished run's exit status and the files it sends
    back, refused unless it has that shape: the guest is not trusted."""
    status, files = reply.get("exit"), reply.get("files")
    if isinstance(status, int) and isinstance(files, list) and all(isinstance(path, str) for path in files):
        return status, files
    raise MacOSError(f"{name} sent a malformed reply", code="vm.guest_failed")


def run(name: str, argv: Sequence[str], stdin: str | None, *, timeout: float | None = None) -> int:
    """Run ``macos-harness`` with ``argv`` inside ``name``, print what it
    printed, and return its exit status. Files it wrote to its temporary
    directory land under this VM's folder on the host, and the paths it
    printed are rewritten to match; host paths under that folder in
    ``argv`` or ``stdin`` reach the guest as its own. It waits as long as
    the guest takes to accept the run, failing at once when tart lists the
    VM as not running, or with ``timeout`` once that many seconds pass."""
    reply = _run(name, argv, stdin, timeout=timeout)
    sys.stdout.write(reply["stdout"])
    sys.stderr.write(reply["stderr"])
    return reply["exit"]


def see(name: str, argv: Sequence[str], path: str | os.PathLike[str], *, timeout: float | None = None) -> int:
    """Run `see` with ``argv`` inside ``name`` and save the picture it
    took, with its capture record, at ``path`` on this Mac, as `see --path`
    does here: given to the guest, ``path`` would name a file in the guest
    that never comes back. Prints what `see` printed, with ``path`` as the
    picture's, and returns its exit status."""
    reply = _run(name, argv, None, timeout=timeout)
    sys.stderr.write(reply["stderr"])
    if reply["exit"]:
        sys.stdout.write(reply["stdout"])
        return reply["exit"]
    root = (_home(name) / "files").resolve()
    lost = MacOSError(f"{name} did not send back the picture `see` took", code="vm.guest_failed")
    try:
        shown = json.loads(reply["stdout"])
        taken = Path(shown["path"])
    except (ValueError, TypeError, KeyError):
        raise lost from None
    if not taken.is_relative_to(root) or taken.relative_to(root).as_posix() not in reply["files"]:
        raise lost
    target = Path(path).expanduser().resolve()
    record = Path(f"{taken}.json")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(taken, target)
        if record.is_file():
            shutil.move(record, f"{target}.json")
    except OSError as exc:
        raise MacOSError(
            f"cannot save the picture at {target}: {exc.strerror or exc}; it is at {taken}",
            code=ErrorCode.BAD_REQUEST,
        ) from None
    shown["path"] = str(target)
    print(json.dumps(shown, indent=2, ensure_ascii=False))
    return 0


# What a prompt of macOS's says on the guest's screen; it stays up, and what
# asked for the permission waits, until someone answers.
_PROMPT = """
try:
    for node in mac.state("UserNotificationCenter").nodes:
        if node.get("role") == "AXStaticText" and node.get("value"): print(node["value"])
except Exception: pass
"""


def _await_run(name: str, sock: socket.socket) -> None:
    """Rest until the guest's run ends. One that takes long may wait on a
    permission macOS asks for on the guest's own screen, where nobody looks,
    so say on stderr what it asks."""
    wait, told = _REPORT_SECONDS, set[str]()
    while not select.select([sock], [], [], wait)[0]:
        wait *= 2
        try:
            asked = " ".join(_run(name, ["-c", _PROMPT], None, answer_within=_REPORT_SECONDS)["stdout"].split())
        except MacOSError:
            continue
        if asked and asked not in told:
            told.add(asked)
            _report(
                f"{name}'s screen asks: {asked} The run may be waiting for the answer: "
                f"macos-harness --vm {name} call state UserNotificationCenter shows its buttons, and press takes one"
            )


def _run(
    name: str, argv: Sequence[str], stdin: str | None, *, timeout: float | None = None,
    answer_within: float | None = None,
) -> _Ran:
    """One run: the request, then stdin, the files ``argv`` and ``stdin``
    name, and the package when the guest lacks it, each as a stream; back
    come the exit status, stdout, stderr and each file the run wrote, each
    a stream too, the files written straight to disk. It takes as long as
    the guest does, or fails once ``answer_within`` seconds bring nothing."""
    record = _record(name)
    files = _home(name) / "files"
    files.mkdir(exist_ok=True)
    root = files.resolve()
    inputs = _named_files(root, [*argv, stdin or ""])
    request: dict[str, object] = {
        "op": _RUN_OP,
        "argv": list(argv),
        "stdin": stdin is not None,
        "files": str(root),
        "inputs": list(inputs),
    }
    package = None if record["own_harness"] else _package_files(
        Path(__file__).resolve().parents[1] if record["source"] is None else Path(record["source"]) / "src"
    )
    if package is not None:
        request["source"] = _package_digest(package)
    stdout, stderr = io.BytesIO(), io.BytesIO()
    try:
        with _connect(name, _Waiting(name, timeout), "accept a connection") as sock:
            sock.settimeout(answer_within)
            _send(sock, request)
            ready = _answer(name, _receive(sock))
            if stdin is not None:
                _send_stream(sock, io.BytesIO(stdin.encode()))
            for path in inputs.values():
                with path.open("rb") as data:
                    _send_stream(sock, data)
            if package is not None and ready.get("need_source") is True:
                with tempfile.TemporaryFile() as archive:
                    _package_zip(package, archive)
                    archive.seek(0)
                    _send_stream(sock, archive)
            if answer_within is None:
                _await_run(name, sock)
            status, sent = _ran(name, _answer(name, _receive(sock)))
            _receive_stream(sock, stdout)
            _receive_stream(sock, stderr)
            for relative in sent:
                target = (root / relative).resolve()
                if not target.is_relative_to(root) or target == root:
                    raise MacOSError(
                        f"{name} sent a file outside its folder: {relative!r}", code="vm.guest_failed"
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("wb") as out:
                    _receive_stream(sock, out)
    except OSError as exc:
        raise MacOSError(f"{name}'s connection failed ({exc})", code="vm.unreachable") from None
    return {
        "exit": status,
        "stdout": stdout.getvalue().decode("utf-8", "replace"),
        "stderr": stderr.getvalue().decode("utf-8", "replace"),
        "files": sent,
    }


def _guest_program(name: str, program: str, *, timeout: float | None = None) -> str:
    """Run ``program`` with the guest's harness and return what it printed;
    a failure raises with what it wrote to stderr."""
    reply = _run(name, [], program, timeout=timeout)
    if reply["exit"]:
        last = (reply["stderr"].strip().splitlines() or ["no error output"])[-1]
        raise MacOSError(f"{name}: {last}", code="vm.guest_failed")
    return reply["stdout"]


def put(
    name: str, path: str | os.PathLike[str], *, to: str | None = None, timeout: float | None = None
) -> Put:
    """Copy ``path``, a file or folder on this Mac such as an app, into
    ``name``'s folder ``to``: /Applications for an app and the guest's home
    for anything else when None. It replaces what has its name there, and
    an app is registered so `mac.launch` finds it by name. An app whose
    provisioning profile leaves out the guest would not launch there, so its
    copy is signed ad hoc without the entitlements only a profile grants.
    ``timeout`` bounds each wait for the guest to accept a connection."""
    _record(name)
    source = Path(path).expanduser().resolve()
    if not source.exists():
        raise MacOSError(f"{source} does not exist", code=ErrorCode.BAD_REQUEST)
    folder = to if to is not None else "/Applications" if source.suffix == ".app" else "~"
    if not folder.startswith(("/", "~")):
        raise MacOSError(
            f"--to {folder!r} must be an absolute guest path or start with ~",
            code=ErrorCode.BAD_REQUEST,
        )
    token = f"put-{uuid.uuid4().hex}"
    staging = _home(name) / "files" / token
    staging.mkdir(parents=True)
    try:
        payload, dropped = source, None
        profiles = _profiles(source) if source.suffix == ".app" and source.is_dir() else []
        if profiles and not all(_provisions(profile, _guest_udid(name, timeout)) for profile in profiles):
            payload = staging / source.name
            subprocess.run(["/bin/cp", "-cR", str(source), str(payload)], check=True)
            dropped = _resign(payload)
        archive = staging / "archive.zip"
        # ditto keeps an app's symlinks, modes and signature; zipfile does not.
        # --keepParent names a folder's own top level, but a file's parent.
        keep = ["--keepParent"] if payload.is_dir() else []
        done = subprocess.run(
            ["/usr/bin/ditto", "-c", "-k", "--sequesterRsrc", *keep, str(payload), str(archive)],
            capture_output=True, text=True, check=False,
        )
        if done.returncode:
            raise MacOSError(f"packing {source} failed: {done.stderr.strip()}", code=ErrorCode.BAD_REQUEST)
        digest = hashlib.sha256()
        with archive.open("rb") as packed:
            for block in iter(lambda: packed.read(_CHUNK), b""):
                digest.update(block)
        # The program names the archive, so the run streams it to the guest.
        finish = _PUT_FINISH.format(
            archive=str(archive.resolve()), token=token, digest=digest.hexdigest(), folder=folder,
            item=source.name, lsregister=_LSREGISTER,
        )
        landed = json.loads(_guest_program(name, finish, timeout=timeout))
        size = archive.stat().st_size
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {
        "name": name,
        "path": str(landed["path"]),
        "bytes": size,
        "resigned": dropped is not None,
        "dropped_entitlements": dropped or [],
    }


_GUEST_UDID = """\
import json, subprocess
shown = subprocess.run(
    ["/usr/sbin/system_profiler", "-json", "SPHardwareDataType"], capture_output=True, check=True
)
print(json.loads(shown.stdout)["SPHardwareDataType"][0]["provisioning_UDID"])
"""


def _guest_udid(name: str, timeout: float | None) -> str:
    """The device id a provisioning profile must list for ``name``."""
    return _guest_program(name, _GUEST_UDID, timeout=timeout).strip()


def _profiles(app: Path) -> list[Path]:
    return [
        Path(folder) / "embedded.provisionprofile"
        for folder, _, files in os.walk(app)
        if "embedded.provisionprofile" in files
    ]


def _provisions(profile: Path, udid: str) -> bool:
    """Whether ``profile`` lets code it signs run on device ``udid``."""
    done = subprocess.run(
        ["/usr/bin/security", "cms", "-D", "-i", str(profile)], capture_output=True, check=False
    )
    if done.returncode:
        return False
    found = plistlib.loads(done.stdout)
    return found.get("ProvisionsAllDevices") is True or udid in found.get("ProvisionedDevices", [])


_BUNDLES = frozenset({".app", ".appex", ".bundle", ".framework", ".plugin", ".systemextension", ".xpc"})
_MACHO = frozenset({b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe"})


def _resign(app: Path) -> list[str]:
    """Sign ``app`` and the code inside it ad hoc, deepest first, without
    its profiles and the entitlements only a profile grants; returns the
    entitlements it dropped."""
    code: list[Path] = []
    for folder, dirs, files in os.walk(app):
        here = Path(folder)
        code += [here / d for d in dirs if Path(d).suffix in _BUNDLES and not (here / d).is_symlink()]
        for file in files:
            path = here / file
            if file == "embedded.provisionprofile":
                path.unlink()
            elif not path.is_symlink():
                with path.open("rb") as head:
                    if head.read(4) in _MACHO:
                        code.append(path)
    dropped: set[str] = set()
    for item in [*sorted(code, key=lambda item: len(item.parts), reverse=True), app]:
        dropped |= _sign_ad_hoc(item)
    return sorted(dropped)


def _sign_ad_hoc(item: Path) -> set[str]:
    shown = subprocess.run(
        ["/usr/bin/codesign", "-d", "--entitlements", "-", "--xml", str(item)],
        capture_output=True, check=False,
    )
    entitlements = plistlib.loads(shown.stdout) if shown.stdout.strip() else {}
    kept = {key: value for key, value in entitlements.items() if key.startswith("com.apple.security.")}
    # No hardened runtime: ad hoc code has no team ID, so library validation
    # would refuse the app's own frameworks.
    with tempfile.NamedTemporaryFile(suffix=".entitlements") as granted:
        granted.write(plistlib.dumps(kept))
        granted.flush()
        done = subprocess.run(
            ["/usr/bin/codesign", "--force", "--sign", "-", "--entitlements", granted.name, str(item)],
            capture_output=True, text=True, check=False,
        )
    if done.returncode:
        raise MacOSError(f"signing {item} failed: {done.stderr.strip()}", code=ErrorCode.BAD_REQUEST)
    return set(entitlements) - set(kept)


def _named_files(root: Path, texts: Sequence[str]) -> dict[str, Path]:
    """The files under ``root`` that ``texts`` name, each picture with the
    capture record beside it, by their path under ``root``; the guest keeps
    nothing between runs."""
    named: dict[str, Path] = {}
    for text in texts:
        for found in re.finditer(re.escape(str(root)) + r"/([^\s'\"]+)", text):
            for relative in (found[1], f"{found[1]}.json"):
                path = (root / relative).resolve()
                if path.is_relative_to(root) and path.is_file() and relative not in named:
                    named[relative] = path
    return named


def _package_files(root: Path) -> dict[str, Path]:
    """The files of the package in ``root``, by their path in a zip."""
    return {
        path.relative_to(root).as_posix(): path
        for path in sorted((root / "macos_harness").rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


def _package_digest(package: Mapping[str, Path]) -> str:
    stamps = [
        (name, stat.st_mtime_ns, stat.st_size, stat.st_mode)
        for name, path in package.items()
        for stat in (path.stat(),)
    ]
    return hashlib.sha256(repr(stamps).encode()).hexdigest()


def _package_zip(package: Mapping[str, Path], out: BinaryIO) -> None:
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, path in package.items():
            archive.write(path, name)


def _guest_home() -> Path:
    return config_dir() / "vm-guest"


def install_guest() -> Path:
    """Inside a guest: start `vm serve` from Terminal at every login, and
    now. Returns the launch agent's path."""
    _refuse_host("install-guest")
    home = _guest_home()
    home.mkdir(parents=True, exist_ok=True)
    command = home / "serve.command"
    command.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -m macos_harness.cli vm serve\n",
        encoding="utf-8",
    )
    command.chmod(0o755)
    agent = Path.home() / "Library" / "LaunchAgents" / f"{GUEST_AGENT_LABEL}.plist"
    agent.parent.mkdir(parents=True, exist_ok=True)
    opener = ["/usr/bin/open", "-g", "-a", "Terminal", str(command)]
    with agent.open("wb") as handle:
        plistlib.dump({"Label": GUEST_AGENT_LABEL, "ProgramArguments": opener, "RunAtLoad": True}, handle)
    subprocess.run(opener, check=True)
    return agent


def _refuse_host(command: str) -> None:
    """`vm serve` runs any program its gateway sends; on a Mac that is not a
    VM, the gateway is a router."""
    done = subprocess.run(
        ["/usr/sbin/sysctl", "-n", "kern.hv_vmm_present"], capture_output=True, text=True, check=False
    )
    if done.stdout.strip() != "1":
        raise MacOSError(
            f"`vm {command}` runs only inside a guest; this Mac is not a virtual machine",
            code=ErrorCode.BAD_REQUEST,
        )


def _gateway() -> str | None:
    done = subprocess.run(
        ["/sbin/route", "-n", "get", "default"], capture_output=True, text=True, check=False
    )
    found = re.search(r"gateway: (\S+)", done.stdout)
    return found[1] if found else None


def _source_digest(request: Mapping[str, object]) -> str | None:
    """The package the host names for ``request``, None for the installed one."""
    digest = request.get("source")
    if digest is None:
        return None
    if not (isinstance(digest, str) and _DIGEST.fullmatch(digest)):
        raise ValueError("a source is a sha256 digest")
    return digest


def _held_source(digest: str, sources: Path) -> Path | None:
    """The folder holding package ``digest``, when the guest has it."""
    folder = sources / digest
    if not folder.is_dir():
        return None
    os.utime(folder)
    return folder


def _unpack_source(archive: BinaryIO, digest: str, sources: Path) -> Path:
    """Unpack package ``digest`` from ``archive``; the guest keeps the newest
    `_SOURCES_KEPT` and is sent an older one again when a run names it."""
    folder = sources / digest
    unpacking = sources / f"{digest}.{uuid.uuid4().hex}"
    with zipfile.ZipFile(archive) as packed:
        for member in packed.infolist():
            # extract() ignores stored modes; the bundled agent must stay executable.
            Path(packed.extract(member, unpacking)).chmod(member.external_attr >> 16 & 0o777)
    try:
        unpacking.rename(folder)
    except OSError:
        shutil.rmtree(unpacking)
    kept = sorted(
        (path for path in sources.iterdir() if _DIGEST.fullmatch(path.name)),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for stale in kept[_SOURCES_KEPT:]:
        shutil.rmtree(stale, ignore_errors=True)
    return folder


class _Warm:
    """One `macos-harness spare` broker the guest's runs share, one run at a
    time, so a run skips loading the harness. Its runs share one temporary
    directory, which a spare fixes when it loads."""

    def __init__(self, requests: Path) -> None:
        self.lock = threading.Lock()
        self.folder = requests / "warm"
        self._broker: subprocess.Popen[bytes] | None = None
        self._pipes = (-1, -1)
        self._env: dict[str, str] = {}

    def channel(self, env: Mapping[str, str]) -> tuple[dict[str, str], tuple[int, int]]:
        """``env`` with the broker's pipes named, and those pipes; a broker
        that died or loaded other settings is replaced."""
        broker = self._broker
        if broker is None or broker.poll() is not None or env != self._env:
            if broker is not None:
                broker.kill()
                broker.wait()
                for fd in self._pipes:
                    os.close(fd)
                self._broker, self._pipes = None, (-1, -1)
            replies, its_replies = os.pipe()
            its_requests, requests = os.pipe()
            try:
                self._broker = subprocess.Popen(
                    [sys.executable, "-m", "macos_harness.cli", "spare"],
                    stdin=its_requests, stdout=its_replies, env=dict(env),
                )
            except BaseException:
                os.close(replies)
                os.close(requests)
                raise
            finally:
                os.close(its_requests)
                os.close(its_replies)
            self._pipes = (replies, requests)
            self._env = dict(env)
        return {**env, SPARE_ENV: f"{self._pipes[0]},{self._pipes[1]}"}, self._pipes


class _Taken(NamedTuple):
    """A run the guest took from the host: its argv, its stdin text, the
    host's files folder its paths name, the files the host sent (placed
    where those paths now point), and the package to run, None for the
    installed one."""

    argv: list[str]
    stdin: str | None
    host_root: str
    placed: list[Path]
    package: Path | None


def _take_run(request: Mapping[str, object], requests: Path, host: socket.socket) -> _Taken:
    """Validate a run, tell the host whether the guest lacks its package,
    then take its stdin, the files it names, and the package if asked, each
    a stream, the files written straight where the run's paths name them."""
    host_root, argv, stdin, inputs = (
        request.get("files"), request.get("argv"), request.get("stdin"), request.get("inputs")
    )
    if not (
        isinstance(host_root, str)
        and isinstance(argv, list)
        and all(isinstance(arg, str) for arg in argv)
        and isinstance(stdin, bool)
        and isinstance(inputs, list)
        and all(isinstance(relative, str) for relative in inputs)
    ):
        raise ValueError("a run needs files, argv, stdin and inputs")
    sources = requests.parent / "sources"
    digest = _source_digest(request)
    package = None if digest is None else _held_source(digest, sources)
    _send(host, {"ready": True, "need_source": digest is not None and package is None})
    text = None
    if stdin:
        received = io.BytesIO()
        _receive_stream(host, received)
        text = received.getvalue().decode()
    placed: list[Path] = []
    try:
        for relative in inputs:
            target = _landing(requests, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            placed.append(target)
            with target.open("wb") as out:
                _receive_stream(host, out)
        if digest is not None and package is None:
            with tempfile.TemporaryFile() as archive:
                _receive_stream(host, archive)
                archive.seek(0)
                package = _unpack_source(archive, digest, sources)
    except BaseException:
        for path in placed:
            path.unlink(missing_ok=True)
        raise
    return _Taken(argv, text, host_root, placed, package)


def _give_back(host: socket.socket, status: int, stdout: str, stderr: str, files: Sequence[tuple[str, Path]]) -> None:
    """Send a finished run back: its exit status and the names of the files
    it wrote, then stdout, stderr and each file, a stream each."""
    _send(host, {"exit": status, "files": [relative for relative, _ in files]})
    _send_stream(host, io.BytesIO(stdout.encode()))
    _send_stream(host, io.BytesIO(stderr.encode()))
    for _, path in files:
        with path.open("rb") as data:
            _send_stream(host, data)


def _run_forwarded(request: Mapping[str, object], requests: Path, warm: _Warm, host: socket.socket) -> None:
    taken = _take_run(request, requests, host)
    argv, stdin, placed = taken.argv, taken.stdin, list(taken.placed)
    env = dict(os.environ)
    if taken.package is not None:
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(taken.package), env.get("PYTHONPATH"))))
    if stdin is not None and "/dev/stdin" in argv:
        program = requests / f"{uuid.uuid4().hex}.py"
        program.write_text(stdin, encoding="utf-8")
        placed.append(program)
        argv = [str(program) if arg == "/dev/stdin" else arg for arg in argv]
        stdin = None
    pipes: tuple[int, ...] = ()
    shared = warm.lock.acquire(blocking=False)
    work = warm.folder if shared else requests / uuid.uuid4().hex
    try:
        # Inside the try: a broker that fails to start must still give
        # back the lock, or every later run goes cold.
        if shared:
            env, pipes = warm.channel({**env, "TMPDIR": f"{work}/"})
        else:
            env["TMPDIR"] = f"{work}/"
        work.mkdir(exist_ok=True)
        _give_back(host, *_ran_in(work, requests, taken.host_root, argv, stdin, env, pipes, host, set(placed)))
    finally:
        shutil.rmtree(work, ignore_errors=True)
        for path in placed:
            path.unlink(missing_ok=True)
        if shared:
            warm.lock.release()


def _landing(requests: Path, relative: str) -> Path:
    """Where a file the host sent lands: where the run's rewritten paths
    name it, never outside the run's folder."""
    target = (requests / relative).resolve()
    if not target.is_relative_to(requests.resolve()) or target == requests.resolve():
        raise ValueError(f"an input outside the run's folder: {relative!r}")
    return target


def _hung_up(host: socket.socket) -> bool:
    """Whether the host closed its readable connection; a host sends
    nothing after its request."""
    try:
        return host.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


def _ran_in(
    work: Path,
    requests: Path,
    host_root: str,
    argv: Sequence[str],
    stdin: str | None,
    env: Mapping[str, str],
    pipes: tuple[int, ...],
    host: socket.socket,
    placed: set[Path],
) -> tuple[int, str, str, list[tuple[str, Path]]]:
    """Run the harness CLI with ``argv`` in ``work``; return its exit status,
    what it printed with guest paths turned back into the host's, and each
    file it wrote there, by its path under ``requests``."""
    def inward(text: str) -> str:
        return text.replace(host_root, str(requests))

    def outward(text: str) -> str:
        return text.replace(str(requests), host_root)

    process = subprocess.Popen(
        [sys.executable, "-m", "macos_harness.cli", *(inward(arg) for arg in argv)],
        stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env, pass_fds=pipes, start_new_session=True,
    )
    output: list[str] = []
    finished, finishing = os.pipe()

    def read() -> None:
        try:
            output.extend(process.communicate(inward(stdin) if stdin is not None else None))
        finally:
            os.close(finishing)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        if host in select.select([host, finished], [], [])[0] and _hung_up(host):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
    finally:
        reader.join()
        os.close(finished)
    stdout, stderr = output
    return process.returncode, outward(stdout), outward(stderr), _written(work, requests, placed)


def _written(work: Path, requests: Path, placed: set[Path]) -> list[tuple[str, Path]]:
    """Each file a run wrote in ``work``, by its path under ``requests``;
    the files the host sent are not sent back."""
    return [
        (path.relative_to(requests).as_posix(), path)
        for path in sorted(work.rglob("*"))
        if not path.is_symlink() and path.is_file() and path.resolve() not in placed
    ]


def _flush_disk() -> None:
    """Inside a guest: write every dirty buffer of its writable volumes to
    its disk and return once they are there. sync(2) only starts the writes,
    so each volume is synced through `sync_volume_np`, which waits."""
    libc = ctypes.CDLL(None, use_errno=True)
    for volume in _writable_volumes():
        if libc.sync_volume_np(os.fsencode(volume), _SYNC_VOLUME_FULLSYNC | _SYNC_VOLUME_WAIT):
            raise OSError(ctypes.get_errno(), f"flushing {volume} failed: {os.strerror(ctypes.get_errno())}")


def _writable_volumes() -> list[str]:
    """Where each disk volume `mount` lists as writable is mounted."""
    shown = subprocess.run(["/sbin/mount"], capture_output=True, text=True, check=True).stdout
    return [
        found[2]
        for found in re.finditer(r"^(/dev/disk\S+) on (.+) \(([^)]*)\)$", shown, re.MULTILINE)
        if "read-only" not in found[3].split(", ")
    ]


def serve(port: int = GUEST_PORT) -> int:
    """Inside a guest: answer the host until killed. Only the guest's
    default gateway, which is the host, is answered."""
    _refuse_host("serve")
    requests = _guest_home() / "requests"
    shutil.rmtree(requests, ignore_errors=True)
    requests.mkdir(parents=True)
    (requests.parent / "sources").mkdir(exist_ok=True)
    warm = _Warm(requests)
    # A guest left without input sleeps its display within minutes, which
    # locks the screen and leaves Screen Recording no display to capture.
    subprocess.Popen(
        ["/usr/bin/caffeinate", "-d", "-i", "-w", str(os.getpid())],
        stdin=subprocess.DEVNULL, start_new_session=True,
    )

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            if self.client_address[0] != _gateway():
                return
            sock: socket.socket = self.request
            request = _receive(sock)
            reply: Mapping[str, object]
            try:
                if request.get("op") == "ping":
                    reply = {
                        "version": __version__,
                        "address": sock.getsockname()[0],
                        "sources": True,
                    }
                elif request.get("op") == "sync":
                    _flush_disk()
                    reply = {"synced": True}
                elif request.get("op") == _RUN_OP:
                    _run_forwarded(request, requests, warm, sock)
                    return
                else:
                    reply = {"error": f"unknown op {request.get('op')!r}"}
            except Exception as exc:  # noqa: BLE001
                reply = {"error": f"{type(exc).__name__}: {exc}"}
            with contextlib.suppress(OSError):
                _send(sock, reply)

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    with Server(("0.0.0.0", port), Handler) as server:
        print(f"macos-harness {__version__} serving the host on port {port}", flush=True)
        server.serve_forever()
    return 0
