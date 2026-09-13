from __future__ import annotations

import io
import json
import os
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import IO

import pytest

from macos_harness import cli, credentials


class Broker:
    def check(self) -> Sequence[str]:
        return ("bundle", "login")

    def fill_native(self, ref: str, *, app: str) -> object:
        raise credentials.CredentialError("credential.unsupported_sink")


class Manifest:
    def __init__(self, enrollment: credentials.CredentialEnrollment) -> None:
        self.value = enrollment

    def enrollment(self, ref: str) -> credentials.CredentialEnrollment:
        assert ref == self.value.credential_ref
        return self.value


class Plan:
    def to_json(self) -> Mapping[str, object]:
        return {"state": "migration_planned", "manifest_version": 2, "toml": "version = 2\n"}


class ManifestLoader:
    def __init__(self, enrollment: credentials.CredentialEnrollment) -> None:
        self.manifest = Manifest(enrollment)

    def load(self) -> Manifest:
        return self.manifest

    def migration_plan(self) -> Plan:
        return Plan()


class CredentialModule:
    CredentialError = credentials.CredentialError

    def __init__(self, broker: Broker, enrollment: credentials.CredentialEnrollment) -> None:
        self.broker = broker
        self.CredentialBroker: Callable[[], Broker] = lambda: broker
        self.CredentialManifest = ManifestLoader(enrollment)
        self.enrollment_checks: list[credentials.CredentialEnrollment] = []
        self.revocations: list[credentials.CredentialEnrollment] = []

    @contextmanager
    def _vault_helper_environment(self) -> Iterator[dict[str, str]]:
        yield {
            "HOME": "/Users/test",
            "PATH": "/private/pinned:/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "en_US.UTF-8",
        }

    def _require_enrollment_not_revoked(
        self,
        enrollment: credentials.CredentialEnrollment,
    ) -> None:
        self.enrollment_checks.append(enrollment)

    def _record_revocation(self, enrollment: credentials.CredentialEnrollment) -> None:
        self.revocations.append(enrollment)

class FailedOwner(AbstractContextManager[None]):
    def __init__(self, code: str) -> None:
        self.code = code

    def __enter__(self) -> None:
        raise cli._CredentialCliError(self.code)

    def __exit__(self, *exc_info: object) -> None:
        return None


def failed_owner(code: str) -> FailedOwner:
    return FailedOwner(code)


class Producer:
    def __init__(self, names: bytes, status: int = 0) -> None:
        self._pipe = io.BytesIO(names)
        self.status = status

    @property
    def pipe(self) -> IO[bytes]:
        return self._pipe

    def finish(self) -> int:
        return self.status


class Spawner:
    def __init__(self, *, present: bool = False, guard_status: int = 0) -> None:
        self.present = present
        self.guard_status = guard_status
        self.calls: list[tuple[list[str], bytes | None]] = []
        self.stored_payload: bytes | None = None
        self.environments: list[Mapping[str, str]] = []

    def run(
        self,
        argv: list[str],
        *,
        payload: bytes | bytearray | None = None,
        stdin: IO[bytes] | None = None,
        environment: Mapping[str, str] = cli._ENROLL_CHILD_ENV,
        timeout: float,
    ) -> int:
        captured = bytes(payload) if payload is not None else None
        self.calls.append((argv, captured))
        self.environments.append(environment)
        if argv[0] == cli._GREP:
            return 0 if self.present else 1
        if "--validate-enrollment" in argv:
            return self.guard_status
        if argv[:2] == [cli._MEM_SECRET, "set"]:
            self.stored_payload = captured
            return 0
        if argv[:2] == [cli._MEM_SECRET, "rm"]:
            return 0
        raise AssertionError(argv)

    def spawn(
        self,
        argv: list[str],
        *,
        environment: Mapping[str, str] = cli._ENROLL_CHILD_ENV,
        timeout: float,
    ) -> Producer:
        self.environments.append(environment)
        assert argv == [cli._MEM_SECRET, "list"]
        names = b"MACOS_HARNESS_CRED_EXISTING\n" if self.present else b""
        return Producer(names)


class Secrets:
    def __init__(self, values: Mapping[str, str]) -> None:
        self.values = dict(values)
        self.labels: tuple[str, ...] | None = None

    def read(self, labels: tuple[str, ...]) -> dict[str, str]:
        self.labels = labels
        return dict(self.values)


def enrollment(kind: str = "password") -> credentials.CredentialEnrollment:
    return credentials.CredentialEnrollment(
        credential_ref="login",
        kind=kind,  # type: ignore[arg-type]
        env="MACOS_HARNESS_CRED_0123456789ABCDEF0123456789ABCDEF",
        policy_digest="a" * 64,
        policy_revision=2,
        secret_version=3,
    )


def make_cli(
    *,
    kind: str = "password",
    values: Mapping[str, str] | None = None,
    present: bool = False,
    guard_status: int = 0,
) -> tuple[cli._CredentialCli, Spawner, Broker, Secrets]:
    item = enrollment(kind)
    spawner = Spawner(present=present, guard_status=guard_status)
    broker = Broker()
    secrets = Secrets(values or ({"password": "secret"} if kind == "password" else {}))
    command = cli._CredentialCli(
        credentials=CredentialModule(broker, item),
        spawner=spawner,
        secrets=secrets,
    )
    return command, spawner, broker, secrets


def parse(*args: str):  # type: ignore[no-untyped-def]
    return cli._build_parser().parse_args(["credential", *args])


def test_browser_credential_commands_are_not_parseable() -> None:
    commands = (
        (
            "fill-browser",
            "login",
            "--space-id",
            "280",
            "--space-name",
            "One Medical login",
            "--tab-id",
            "A1B2",
            "--step",
            "1",
        ),
        (
            "bind-browser",
            "login",
            "--space-id",
            "280",
            "--space-name",
            "One Medical login",
            "--tab-id",
            "A1B2",
            "--username-selector",
            "#username",
            "--password-selector",
            "#password",
        ),
    )
    for command in commands:
        with pytest.raises(SystemExit):
            parse(*command)


def test_removed_clipboard_and_observed_commands_are_not_parseable() -> None:
    with pytest.raises(SystemExit):
        parse("enroll", "login", "--clipboard")
    with pytest.raises(SystemExit):
        parse("enroll-observed")


def test_check_and_migration_plan_emit_json(capsys: pytest.CaptureFixture[str]) -> None:
    command, _, _, _ = make_cli()
    assert command.run(parse("check")) == 0
    assert json.loads(capsys.readouterr().out) == {"state": "checked", "refs": ["bundle", "login"]}
    assert command.run(parse("migration-plan")) == 0
    assert json.loads(capsys.readouterr().out)["manifest_version"] == 2




def test_initial_enrollment_writes_one_closed_bundle_and_wipes_cli_copy(capsys: pytest.CaptureFixture[str]) -> None:
    command, spawner, _, secrets = make_cli(values={"password": "s3cr3t-value"})
    assert command.run(parse("enroll", "login")) == 0
    assert isinstance(command.credentials, CredentialModule)
    assert command.credentials.enrollment_checks == [enrollment(), enrollment()]
    assert spawner.environments
    assert all(item["PATH"].startswith("/private/pinned:") for item in spawner.environments)
    assert secrets.labels == ("password",)
    assert spawner.stored_payload is not None
    payload = json.loads(spawner.stored_payload)
    assert payload["version"] == 1
    assert payload["policy_revision"] == 2
    assert payload["secret_version"] == 3
    assert payload["values"] == {"version": 1, "password": "s3cr3t-value"}
    assert "s3cr3t-value" not in capsys.readouterr().out


def test_existing_enrollment_is_guarded_before_one_replacement() -> None:
    command, spawner, _, _ = make_cli(present=True)
    assert command.run(parse("enroll", "login")) == 0
    argv = [call[0] for call in spawner.calls]
    guard_index = next(index for index, value in enumerate(argv) if "--validate-enrollment" in value)
    set_index = next(index for index, value in enumerate(argv) if value[:2] == [cli._MEM_SECRET, "set"])
    assert guard_index < set_index
    guard = json.loads(spawner.calls[guard_index][1] or b"{}")
    assert guard == {
        "version": 1,
        "kind": "password",
        "policy_digest": "a" * 64,
        "policy_revision": 2,
        "secret_version": 3,
        "secret_env": enrollment().env,
    }


def test_failed_monotonic_guard_never_replaces_the_record(capsys: pytest.CaptureFixture[str]) -> None:
    command, spawner, _, _ = make_cli(present=True, guard_status=1)
    assert command.run(parse("enroll", "login")) == 1
    assert spawner.stored_payload is None
    assert json.loads(capsys.readouterr().err)["error"] == "credential.enroll_failed"


def test_login_bundle_reads_username_and_password_as_one_revision() -> None:
    command, spawner, _, secrets = make_cli(
        kind="login_bundle",
        values={"username": "person@example.com", "password": "secret"},
    )
    assert command.run(parse("enroll", "login")) == 0
    assert secrets.labels == ("username", "password")
    assert json.loads(spawner.stored_payload or b"{}")["values"] == {
        "version": 1,
        "username": "person@example.com",
        "password": "secret",
    }


@pytest.mark.parametrize("kind", ("gmail_login_otp", "messages_login_otp"))
def test_login_code_enrollment_has_no_operator_authored_value(kind: str) -> None:
    command, spawner, _, secrets = make_cli(kind=kind, values={})
    assert command.run(parse("enroll", "login")) == 0
    assert secrets.labels == ()
    assert json.loads(spawner.stored_payload or b"{}")["values"] == {"version": 1}




def test_console_secret_reads_one_raw_value_or_one_closed_json_bundle() -> None:
    single_stream = io.TextIOWrapper(io.BytesIO(b"secret"), encoding="utf-8")
    assert cli._ConsoleSecret(single_stream).read(("password",)) == {"password": "secret"}

    bundle_stream = io.TextIOWrapper(
        io.BytesIO(b'{"username":"person@example.com","password":"secret"}'),
        encoding="utf-8",
    )
    assert cli._ConsoleSecret(bundle_stream).read(("username", "password")) == {
        "username": "person@example.com",
        "password": "secret",
    }


def test_console_secret_rejects_extra_bundle_keys() -> None:
    stream = io.TextIOWrapper(
        io.BytesIO(b'{"username":"person@example.com","password":"secret","extra":"x"}'),
        encoding="utf-8",
    )
    with pytest.raises(cli._CredentialCliError):
        cli._ConsoleSecret(stream).read(("username", "password"))


def test_revoke_deletes_stable_record_before_manifest_removal(capsys: pytest.CaptureFixture[str]) -> None:
    command, spawner, _, _ = make_cli()
    assert command.run(parse("revoke", "login")) == 0
    assert isinstance(command.credentials, CredentialModule)
    assert command.credentials.revocations == [enrollment()]
    assert spawner.environments[0]["PATH"].startswith("/private/pinned:")
    revoke_calls = [argv for argv, _payload in spawner.calls if argv[:2] == [cli._MEM_SECRET, "rm"]]
    assert revoke_calls == [[cli._MEM_SECRET, "rm", enrollment().env]]
    assert json.loads(capsys.readouterr().out) == {
        "state": "revoked",
        "credential_ref": "login",
    }


def test_revoke_lock_failure_uses_revoke_error_contract(
    capsys: pytest.CaptureFixture[str],
) -> None:
    original, spawner, _, secrets = make_cli()
    command = cli._CredentialCli(
        credentials=original.credentials,
        spawner=spawner,
        secrets=secrets,
        owner=failed_owner,
    )
    assert command.run(parse("revoke", "login")) == 1
    assert json.loads(capsys.readouterr().err)["error"] == "credential.revoke_failed"
    assert spawner.calls == []


def test_lifecycle_timeout_kills_helper_descendants(tmp_path: Path) -> None:
    pid_file = tmp_path / "descendant.pid"
    source = (
        "import subprocess,sys,time\n"
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])\n"
        "open(sys.argv[1],'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    status = cli._Subprocesses().run(
        [sys.executable, "-c", source, str(pid_file)],
        timeout=1.0,
    )
    assert status is None
    nested_pid = int(pid_file.read_text(encoding="ascii"))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(nested_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.01)
    else:
        os.kill(nested_pid, 9)
        pytest.fail("credential lifecycle descendant survived timeout")
