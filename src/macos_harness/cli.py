"""One Python execution surface for native macOS apps and local files."""

from __future__ import annotations

import argparse
import code
import fcntl
import getpass
import json
import os
import pwd
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import IO, Protocol, TextIO

from ._version import __version__
from .macos import MacOS, MacOSError
from .telemetry import capture_cli
from .telemetry import run_cli as run_telemetry_cli


def _namespace() -> dict[str, object]:
    return {
        "__name__": "__macos_harness__",
        "mac": MacOS(),
        "Path": Path,
        "subprocess": subprocess,
    }

def _repl_banner(namespace: Mapping[str, object]) -> str:
    bindings = ", ".join(name for name in namespace if name != "__name__")
    return f"macos-harness: {bindings} are ready"


def _execute(code: str) -> int:
    if not code.strip():
        print("No Python code received on stdin", file=sys.stderr)
        return 2
    namespace = _namespace()
    exec(compile(code, "<macos-harness>", "exec"), namespace, namespace)  # noqa: S102
    return 0


def _skill_text() -> str:
    bundled = resources.files("macos_harness").joinpath("SKILL.md")
    if bundled.is_file():
        return bundled.read_text(encoding="utf-8")
    checkout = Path(__file__).resolve().parents[2] / "skills/macos-harness/SKILL.md"
    return checkout.read_text(encoding="utf-8")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="macos-harness",
        description="Execute Python with macOS and filesystem access.",
        epilog=(
            "Typical usage:\n  macos-harness <<'PY'\n  print(mac.see('Spotify'))\n  PY"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    subparsers = parser.add_subparsers(dest="command")
    doctor = subparsers.add_parser("doctor", help="check macOS permissions and runtime")
    doctor.add_argument(
        "--request", action="store_true", help="request missing global permissions"
    )
    subparsers.add_parser("apps", help="list running macOS applications")
    subparsers.add_parser("repl", help="start a persistent interactive Python session")
    subparsers.add_parser("skill", help="print the macOS Harness skill")
    telemetry = subparsers.add_parser(
        "telemetry", help="inspect or change telemetry (off by default)"
    )
    telemetry.add_argument("action", nargs="?", choices=("status", "enable", "disable"))
    see = subparsers.add_parser("see", help="capture a bounded application window")
    see.add_argument("app")
    see.add_argument("--max-width", type=int, default=1280)
    see.add_argument("--max-height", type=int, default=1280)
    see.add_argument("--no-pointer", action="store_true")
    state = subparsers.add_parser(
        "state", help="print an application's AX state as JSON"
    )
    state.add_argument("app")
    state.add_argument("--screenshot", action="store_true")
    state.add_argument("--max-depth", type=int, default=25)
    state.add_argument("--max-nodes", type=int, default=5000)
    state.add_argument("--include-menu-bar", action="store_true")
    credential = subparsers.add_parser(
        "credential", help="inspect, enroll, revoke, or migrate a credential"
    )
    credential_sub = credential.add_subparsers(dest="credential_command", required=True)
    credential_sub.add_parser("check", help="list configured credential refs")
    credential_fill_native = credential_sub.add_parser(
        "fill-native",
        help="refuse a native-app fill, and say which two paths do work",
    )
    credential_fill_native.add_argument("ref")
    credential_fill_native.add_argument("--app", required=True)
    credential_enroll = credential_sub.add_parser(
        "enroll",
        help="replace one versioned credential bundle from hidden TTY input",
    )
    credential_enroll.add_argument("ref")
    credential_revoke = credential_sub.add_parser(
        "revoke",
        help="delete one stable vault record before removing its manifest ref",
    )
    credential_revoke.add_argument("ref")
    credential_import_apple = credential_sub.add_parser(
        "import-apple", help="import an owner-private Apple Passwords CSV"
    )
    credential_import_apple.add_argument("--csv", required=True)
    credential_sub.add_parser("imported", help="list imported Apple Passwords metadata")
    credential_sub.add_parser(
        "migration-plan",
        help="print a read-only manifest-v1 to manifest-v2 conversion plan",
    )
    return parser


def _print_json_line(payload: Mapping[str, object], *, file: TextIO) -> None:
    print(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), file=file)


#: This account's own home, from the password database. `HOME` is
#: inherited and freely editable, so resolving the vault binary through
#: it would let whatever launched this process decide what `mem-secret`
#: means.
_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)

_MEM_SECRET = str(_HOME / ".local" / "bin" / "mem-secret")
_WORKER = (sys.executable, "-I", str(Path(__file__).with_name("_credential_worker.py")))
_GREP = "/usr/bin/grep"
_ENROLLMENT_LOCK = threading.Lock()
_ENROLLMENT_LOCK_PATH = _HOME / ".config" / "macos-harness" / "credential-enrollment.lock"
_MEM_SECRET_TIMEOUT = 30.0
_ENROLLMENT_LOCK_TIMEOUT = 30.0
_REVOKE_FAILED = "credential.revoke_failed"
_ENROLL_FAILED = "credential.enroll_failed"
_CLI_MESSAGES: Mapping[str, str] = {
    _REVOKE_FAILED: "The vault refused credential revocation",
    _ENROLL_FAILED: "The vault refused the versioned enrollment",
}
_ENROLL_CHILD_ENV: Mapping[str, str] = {
    "HOME": str(_HOME),
    "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    "LANG": "en_US.UTF-8",
}


class _Receipt(Protocol):
    def to_json(self) -> Mapping[str, object]: ...


class _Broker(Protocol):
    def check(self) -> Sequence[str]: ...


    def fill_native(self, ref: str, *, app: str) -> _Receipt: ...


class _Enrollment(Protocol):
    credential_ref: str
    kind: str
    env: str
    policy_digest: str
    policy_revision: int
    secret_version: int

    def payload(self, values: Mapping[str, str]) -> bytearray: ...


class _Manifest(Protocol):
    def enrollment(self, ref: str) -> _Enrollment: ...


class _MigrationPlan(Protocol):
    def to_json(self) -> Mapping[str, object]: ...


class _ManifestLoader(Protocol):
    def load(self) -> _Manifest: ...

    def migration_plan(self) -> _MigrationPlan: ...



class _Credentials(Protocol):
    CredentialError: type[Exception]
    CredentialBroker: Callable[[], _Broker]
    CredentialManifest: _ManifestLoader

    def _vault_helper_environment(self) -> AbstractContextManager[dict[str, str]]: ...

    def _require_enrollment_not_revoked(self, enrollment: _Enrollment) -> None: ...

    def _record_revocation(self, enrollment: _Enrollment) -> None: ...


def _credentials() -> _Credentials:
    from . import credentials

    return credentials


class _ApplePasswords(Protocol):
    def import_csv(self, location: str) -> Mapping[str, object]: ...

    def imported(self) -> Mapping[str, object]: ...



def _apple_passwords() -> _ApplePasswords:
    from .apple_passwords import _ApplePasswords

    return _ApplePasswords()


class _CredentialCliError(Exception):
    """A CLI-local redacted enrollment failure."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    def to_json(self) -> Mapping[str, object]:
        return {"state": "failed", "error": self.code}


class _Producer(Protocol):
    """A child whose stdout another child drains, and that must be reaped."""

    @property
    def pipe(self) -> IO[bytes] | None: ...

    def finish(self) -> int | None: ...


class _Spawner(Protocol):
    """The two process primitives credential enrollment needs.

    Injected instead of reached for through the `subprocess` module, so a
    test observes the argv, redirections, and deadlines this module
    actually asks the operating system for. Neither call raises and
    neither returns child output: a vault that cannot start, hangs, or
    exits nonzero becomes one redacted code, never a traceback quoting
    whatever it printed.
    """

    def run(
        self,
        argv: list[str],
        *,
        payload: bytes | bytearray | None = None,
        stdin: IO[bytes] | None = None,
        environment: Mapping[str, str] = _ENROLL_CHILD_ENV,
        timeout: float,
    ) -> int | None: ...

    def spawn(
        self,
        argv: list[str],
        *,
        environment: Mapping[str, str] = _ENROLL_CHILD_ENV,
        timeout: float,
    ) -> _Producer | None: ...


def _kill_credential_session(process: subprocess.Popen[bytes]) -> None:
    from .credentials import _kill_session

    _kill_session(process)


@dataclass(frozen=True, slots=True)
class _Child:
    """One live producer, bounded at both ends."""

    process: subprocess.Popen[bytes]
    timeout: float
    cleanup: Callable[[subprocess.Popen[bytes]], None]

    @property
    def pipe(self) -> IO[bytes] | None:
        return self.process.stdout

    def finish(self) -> int | None:
        if self.process.stdout is not None:
            self.process.stdout.close()
        try:
            return self.process.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            self.cleanup(self.process)
            return None
        except BaseException:
            self.cleanup(self.process)
            raise


class _Subprocesses:
    """Run each credential lifecycle command in one owned process group."""

    def __init__(
        self,
        cleanup: Callable[[subprocess.Popen[bytes]], None] = _kill_credential_session,
    ) -> None:
        self.cleanup = cleanup

    def run(
        self,
        argv: list[str],
        *,
        payload: bytes | bytearray | None = None,
        stdin: IO[bytes] | None = None,
        environment: Mapping[str, str] = _ENROLL_CHILD_ENV,
        timeout: float,
    ) -> int | None:
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE if payload is not None else stdin,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=dict(environment),
                start_new_session=True,
            )
        except OSError:
            return None
        try:
            process.communicate(input=payload, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            self.cleanup(process)
            return None
        except BaseException:
            self.cleanup(process)
            raise
        return process.returncode

    def spawn(
        self,
        argv: list[str],
        *,
        environment: Mapping[str, str] = _ENROLL_CHILD_ENV,
        timeout: float,
    ) -> _Child | None:
        try:
            process = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=dict(environment),
                start_new_session=True,
            )
        except OSError:
            return None
        return _Child(process, timeout, self.cleanup)

_MAX_ENROLLMENT_INPUT = 64 * 1024
_SECRET_LABELS: Mapping[str, tuple[str, ...]] = {
    "password": ("password",),
    "totp": ("seed",),
    "login_bundle": ("username", "password"),
    "gmail_login_otp": (),
    "messages_login_otp": (),
}


class _SecretSource(Protocol):
    def read(self, labels: tuple[str, ...]) -> dict[str, str]: ...


@dataclass(frozen=True, slots=True)
class _ConsoleSecret:
    stdin: TextIO
    prompt: Callable[[str], str] = getpass.getpass

    def read(self, labels: tuple[str, ...]) -> dict[str, str]:
        if not labels:
            return {}
        if self.stdin.isatty():
            values = {
                label: self.prompt(f"{label.replace('_', ' ').title()} (input hidden): ")
                for label in labels
            }
        else:
            raw = self.stdin.buffer.read(_MAX_ENROLLMENT_INPUT + 1)
            if len(raw) > _MAX_ENROLLMENT_INPUT:
                raise _CredentialCliError(_ENROLL_FAILED)
            try:
                if len(labels) == 1:
                    values = {labels[0]: raw.decode("utf-8")}
                else:
                    parsed = json.loads(raw.decode("utf-8"))
                    if not isinstance(parsed, dict) or set(parsed) != set(labels):
                        raise _CredentialCliError(_ENROLL_FAILED)
                    values = parsed
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise _CredentialCliError(_ENROLL_FAILED) from None
        if any(not isinstance(value, str) or not value for value in values.values()):
            raise _CredentialCliError(_ENROLL_FAILED)
        return values


@contextmanager
def _enrollment_owner(failure_code: str) -> Iterator[None]:
    handle: int | None = None
    with _ENROLLMENT_LOCK:
        try:
            handle = os.open(
                _ENROLLMENT_LOCK_PATH,
                os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
                0o600,
            )
            info = os.fstat(handle)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise OSError("untrusted enrollment lock")
            deadline = time.monotonic() + _ENROLLMENT_LOCK_TIMEOUT
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise OSError("enrollment lock timeout") from None
                    time.sleep(min(0.05, remaining))
        except OSError as exc:
            if handle is not None:
                os.close(handle)
            raise _CredentialCliError(failure_code) from exc
        try:
            yield
        finally:
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                os.close(handle)


def _require_stored(status: int | None) -> None:
    if status != 0:
        raise _CredentialCliError(_ENROLL_FAILED)


@dataclass(frozen=True, slots=True, kw_only=True)
class _CredentialCli:
    credentials: _Credentials
    spawner: _Spawner
    secrets: _SecretSource
    apple_passwords: Callable[[], _ApplePasswords] = field(
        default=_apple_passwords,
        repr=False,
        compare=False,
    )
    owner: Callable[[str], AbstractContextManager[None]] = field(
        default=_enrollment_owner,
        repr=False,
        compare=False,
    )

    def run(self, args: argparse.Namespace) -> int:
        try:
            if args.credential_command == "check":
                refs = list(self.credentials.CredentialBroker().check())
                _print_json_line({"state": "checked", "refs": refs}, file=sys.stdout)
                return 0
            if args.credential_command == "import-apple":
                _print_json_line(self.apple_passwords().import_csv(args.csv), file=sys.stdout)
                return 0
            if args.credential_command == "imported":
                _print_json_line(self.apple_passwords().imported(), file=sys.stdout)
                return 0
            if args.credential_command == "migration-plan":
                plan = self.credentials.CredentialManifest.migration_plan()
                _print_json_line(plan.to_json(), file=sys.stdout)
                return 0
            if args.credential_command == "fill-native":
                self.credentials.CredentialBroker().fill_native(args.ref, app=args.app)
                return 1
            if args.credential_command == "enroll":
                return self._enroll(args.ref)
            if args.credential_command == "revoke":
                return self._revoke(args.ref)
            raise _CredentialCliError(_ENROLL_FAILED)
        except (self.credentials.CredentialError, _CredentialCliError) as exc:
            payload = dict(exc.to_json())
            payload["message"] = _CLI_MESSAGES.get(exc.code) or str(exc)
            _print_json_line(payload, file=sys.stderr)
            return 1

    def _revoke(self, ref: str) -> int:
        enrollment = self.credentials.CredentialManifest.load().enrollment(ref)
        with self.credentials._vault_helper_environment() as environment, self.owner(_REVOKE_FAILED):
            self.credentials._record_revocation(enrollment)
            status = self.spawner.run(
                [_MEM_SECRET, "rm", enrollment.env],
                environment=environment,
                timeout=_MEM_SECRET_TIMEOUT,
            )
        if status != 0:
            raise _CredentialCliError(_REVOKE_FAILED)
        _print_json_line(
            {"state": "revoked", "credential_ref": ref},
            file=sys.stdout,
        )
        return 0

    def _enroll(self, ref: str) -> int:
        enrollment = self.credentials.CredentialManifest.load().enrollment(ref)
        self.credentials._require_enrollment_not_revoked(enrollment)
        labels = _SECRET_LABELS.get(enrollment.kind)
        if labels is None:
            raise _CredentialCliError(_ENROLL_FAILED)
        values = self.secrets.read(labels)
        payload = enrollment.payload(values)
        try:
            with self.credentials._vault_helper_environment() as environment, self.owner(_ENROLL_FAILED):
                self.credentials._require_enrollment_not_revoked(enrollment)
                if self._present(enrollment.env, environment=environment):
                    guard = json.dumps(
                        {
                            "version": 1,
                            "kind": enrollment.kind,
                            "policy_digest": enrollment.policy_digest,
                            "policy_revision": enrollment.policy_revision,
                            "secret_version": enrollment.secret_version,
                            "secret_env": enrollment.env,
                        },
                        separators=(",", ":"),
                    ).encode("ascii")
                    _require_stored(
                        self.spawner.run(
                            [
                                _MEM_SECRET,
                                "run",
                                enrollment.env,
                                "--",
                                *_WORKER,
                                "--validate-enrollment",
                            ],
                            payload=guard,
                            environment=environment,
                            timeout=_MEM_SECRET_TIMEOUT,
                        )
                    )
                self._store(enrollment.env, payload, environment=environment)
        finally:
            for index in range(len(payload)):
                payload[index] = 0
        _print_json_line(
            {
                "state": "enrolled",
                "credential_ref": ref,
                "policy_revision": enrollment.policy_revision,
                "secret_version": enrollment.secret_version,
            },
            file=sys.stdout,
        )
        return 0

    def _present(self, env: str, *, environment: Mapping[str, str]) -> bool:
        producer = self.spawner.spawn(
            [_MEM_SECRET, "list"],
            environment=environment,
            timeout=_MEM_SECRET_TIMEOUT,
        )
        if producer is None or producer.pipe is None:
            raise _CredentialCliError(_ENROLL_FAILED)
        try:
            found = self.spawner.run(
                [_GREP, "-F", "-x", "--", env],
                stdin=producer.pipe,
                environment=environment,
                timeout=_MEM_SECRET_TIMEOUT,
            )
        finally:
            produced = producer.finish()
        if produced != 0 or found not in {0, 1}:
            raise _CredentialCliError(_ENROLL_FAILED)
        return found == 0

    def _store(
        self,
        env: str,
        value: bytearray,
        *,
        environment: Mapping[str, str],
    ) -> None:
        _require_stored(
            self.spawner.run(
                [_MEM_SECRET, "set", env],
                payload=value,
                environment=environment,
                timeout=_MEM_SECRET_TIMEOUT,
            )
        )

def _credential_cli() -> _CredentialCli:
    return _CredentialCli(
        credentials=_credentials(),
        spawner=_Subprocesses(),
        secrets=_ConsoleSecret(sys.stdin),
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "telemetry":
        return run_telemetry_cli([args.action] if args.action else [])

    started = time.monotonic()
    result: int | None = None
    try:
        if args.command == "doctor":
            mac = MacOS()
            if args.request:
                mac.request_permissions()
            print(json.dumps(mac.doctor(), indent=2))
            result = 0
            return result
        if args.command == "apps":
            print(json.dumps(MacOS().list_apps(), indent=2))
            result = 0
            return result
        if args.command == "skill":
            print(_skill_text(), end="")
            result = 0
            return result
        if args.command == "repl":
            namespace = _namespace()
            code.interact(
                banner=_repl_banner(namespace),
                local=namespace,
                exitmsg="",
            )
            result = 0
            return result
        if args.command == "see":
            result = MacOS().see(
                args.app,
                max_width=args.max_width,
                max_height=args.max_height,
                show_pointer=not args.no_pointer,
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            result = 0
            return result
        if args.command == "state":
            state = MacOS().get_app_state(
                args.app,
                screenshot=args.screenshot,
                max_depth=args.max_depth,
                max_nodes=args.max_nodes,
                include_menu_bar=args.include_menu_bar,
            )
            print(json.dumps(state, indent=2, ensure_ascii=False))
            result = 0
            return result
        if args.command == "credential":
            result = _credential_cli().run(args)
            return result
        if args.command is None:
            if sys.stdin.isatty():
                parser.print_help()
                result = 2
                return result
            result = _execute(sys.stdin.read())
            return result
        parser.error(f"unknown command: {args.command}")
    except (MacOSError, RuntimeError) as exc:
        print(f"macos-harness: {exc}", file=sys.stderr)
        result = 1
        return result
    finally:
        capture_cli(args.command or "python", result == 0, time.monotonic() - started)


if __name__ == "__main__":
    raise SystemExit(main())
