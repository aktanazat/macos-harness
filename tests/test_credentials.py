from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from macos_harness import credentials

PASSWORD_MANIFEST = b'''
version = 2

[credentials.login]
kind = "password"
policy_revision = 1
secret_version = 1
origins = ["https://example.com"]

[[credentials.login.steps]]
[[credentials.login.steps.assignments]]
role = "current_password"
selector = "#password"
'''

FULL_MANIFEST = b'''
version = 2

[credentials.login]
kind = "password"
policy_revision = 1
secret_version = 2
origins = ["https://example.com"]

[[credentials.login.steps]]
[[credentials.login.steps.assignments]]
role = "current_password"
selector = "#password"

[credentials.bundle]
kind = "login_bundle"
policy_revision = 3
secret_version = 4
origins = ["https://example.com"]

[[credentials.bundle.steps]]
[[credentials.bundle.steps.assignments]]
role = "username"
selector = "input[type=email]"

[[credentials.bundle.steps]]
[[credentials.bundle.steps.assignments]]
role = "current_password"
selector = "input[type=password]"

[credentials.totp]
kind = "totp"
policy_revision = 1
secret_version = 1
origins = ["https://example.com"]

[[credentials.totp.steps]]
[[credentials.totp.steps.assignments]]
role = "totp"
selector = "#otp"

[credentials.mail]
kind = "gmail_login_otp"
policy_revision = 2
secret_version = 1
origins = ["https://example.com"]
mailbox = "me@example.com"
sender = "login@example.com"
subject_regex = "Your code"
body_regex = "Code: (?P<code>[0-9]{6})"
max_age_seconds = 300
profile = "personal"

[[credentials.mail.steps]]
[[credentials.mail.steps.assignments]]
role = "login_otp"
selector = "#code"
[credentials.messages]
kind = "messages_login_otp"
policy_revision = 2
secret_version = 1
origins = ["https://example.com"]
handle = "sender-id"
service = "SMS"
body_regex = "Code: (?P<code>[A-Z0-9]{4})"
max_age_seconds = 300

[[credentials.messages.steps]]
[[credentials.messages.steps.assignments]]
role = "login_otp"
selector = "#messages-code"
'''

V1_MANIFEST = b'''
version = 1

[credentials.login]
kind = "password"
origins = ["https://example.com"]
field = "#password"

[credentials.mail]
kind = "gmail_otp"
origins = ["https://example.com"]
field = "#code"
mailbox = "me@example.com"
sender = "login@example.com"
subject_regex = "Your code"
body_regex = "Code: (?P<code>[0-9]{6})"
max_age_seconds = 300
profile = "personal"
recovery_window_seconds = 86400
'''


def parse(raw: bytes = FULL_MANIFEST) -> credentials.CredentialManifest:
    return credentials.CredentialManifest._parse(raw)


def test_manifest_v2_parses_closed_typed_entries() -> None:
    manifest = parse()
    assert manifest.refs == ("bundle", "login", "mail", "messages", "totp")
    bundle = manifest.enrollment("bundle")
    assert bundle.kind == "login_bundle"
    assert bundle.policy_revision == 3
    assert bundle.secret_version == 4
    assert bundle.env.startswith("MACOS_HARNESS_CRED_")


def test_enrollment_payload_is_one_closed_versioned_bundle() -> None:
    enrollment = parse().enrollment("bundle")
    payload = json.loads(enrollment.payload({"username": "person@example.com", "password": "secret"}))
    assert payload == {
        "version": 1,
        "policy_digest": enrollment.policy_digest,
        "policy_revision": 3,
        "secret_version": 4,
        "values": {"version": 1, "username": "person@example.com", "password": "secret"},
    }
    with pytest.raises(credentials.CredentialError):
        enrollment.payload({"username": "person@example.com"})
    with pytest.raises(credentials.CredentialError):
        enrollment.payload({"username": "person@example.com", "password": "secret", "extra": "x"})
def test_messages_manifest_is_digest_bound_and_requires_one_selector() -> None:
    enrollment = parse().enrollment("messages")
    payload = json.loads(enrollment.payload({}))
    assert enrollment.kind == "messages_login_otp"
    assert payload["values"] == {"version": 1}
    for old, new in (
        (b'handle = "sender-id"', b'handle = "sender-id!"'),
        (b'service = "SMS"', b'service = "iMessage"'),
        (b'body_regex = "Code: (?P<code>[A-Z0-9]{4})"', b'body_regex = "Token: (?P<code>[A-Z0-9]{4})"'),
        (b'max_age_seconds = 300', b'max_age_seconds = 301'),
    ):
        changed = parse(FULL_MANIFEST.replace(old, new)).enrollment("messages")
        assert changed.policy_digest != enrollment.policy_digest

    malformed = (
        FULL_MANIFEST.replace(b'handle = "sender-id"', b'handle = "sender-id"\nmailbox = "extra"'),
        FULL_MANIFEST.replace(b'service = "SMS"', b'service = "MMS"'),
        FULL_MANIFEST.replace(b'body_regex = "Code: (?P<code>[A-Z0-9]{4})"', b'body_regex = "Code: [A-Z0-9]{4}"'),
        FULL_MANIFEST.replace(b'body_regex = "Code: (?P<code>[A-Z0-9]{4})"', b'body_regex = "(?P<code>(A+)+)"'),
        FULL_MANIFEST.replace(
            b'selector = "#messages-code"',
            b'selector = "#messages-code"\n\n[[credentials.messages.steps.assignments]]\nrole = "login_otp"\nselector = "#messages-confirm"',
        ),
    )
    for raw in malformed:
        with pytest.raises(credentials.CredentialError):
            parse(raw)



def test_stable_ref_key_and_revision_bound_digest_block_rollback() -> None:
    first = parse(PASSWORD_MANIFEST).enrollment("login")
    changed = parse(PASSWORD_MANIFEST.replace(b"policy_revision = 1", b"policy_revision = 2")).enrollment("login")
    assert first.env == changed.env
    assert first.policy_digest != changed.policy_digest
    assert first.policy_revision < changed.policy_revision


def test_runtime_rejects_v1_and_unknown_document_keys() -> None:
    with pytest.raises(credentials.CredentialError) as old:
        parse(V1_MANIFEST)
    assert old.value.code == "credential.migration_required"
    with pytest.raises(credentials.CredentialError):
        parse(PASSWORD_MANIFEST + b"extra = true\n")


@pytest.mark.parametrize(
    "old,new",
    [
        (b"policy_revision = 1", b"policy_revision = 0"),
        (b"secret_version = 1", b"secret_version = true"),
        (b'role = "current_password"', b'role = "username"'),
        (b'selector = "#password"', b'selector = "*"'),
    ],
)
def test_manifest_rejects_invalid_revisions_roles_and_selectors(old: bytes, new: bytes) -> None:
    with pytest.raises(credentials.CredentialError):
        parse(PASSWORD_MANIFEST.replace(old, new))


def test_login_bundle_requires_each_role_once_and_unique_selectors() -> None:
    duplicate_role = FULL_MANIFEST.replace(
        b'role = "current_password"\nselector = "input[type=password]"',
        b'role = "username"\nselector = "input[type=password]"',
    )
    duplicate_selector = FULL_MANIFEST.replace(
        b'selector = "input[type=password]"',
        b'selector = "input[type=email]"',
    )
    for raw in (duplicate_role, duplicate_selector):
        with pytest.raises(credentials.CredentialError):
            parse(raw)


def test_recovery_email_policy_has_no_runtime_key() -> None:
    raw = FULL_MANIFEST.replace(
        b'profile = "personal"',
        b'profile = "personal"\nrecovery_window_seconds = 86400',
    )
    with pytest.raises(credentials.CredentialError):
        parse(raw)


def test_migration_plan_is_read_only_and_names_reenrollment() -> None:
    plan = credentials._migration_plan(V1_MANIFEST)
    payload = plan.to_json()
    assert payload["manifest_version"] == 2
    assert payload["requires_reenrollment"] == ["login", "mail"]
    assert payload["removed_recovery_automation"] == ["mail"]
    migrated = str(payload["toml"]).encode()
    parsed = parse(migrated)
    assert parsed.refs == ("login", "mail")
    assert b"recovery_window_seconds" not in migrated
    assert b'gmail_login_otp' in migrated


def test_target_preserves_spaces_and_punctuation_exactly() -> None:
    target = credentials.CredentialTarget(
        space_id=280,
        space_name="One Medical: acne consultation",
        tab_id="A1B2-C3",
    )
    assert target.to_json() == {
        "version": 1,
        "space_id": 280,
        "space_name": "One Medical: acne consultation",
        "tab_id": "A1B2-C3",
    }


@pytest.mark.parametrize(
    ("space_id", "space_name", "tab_id"),
    [
        (True, "name", "tab"),
        (0, "name", "tab"),
        (1, "bad\nname", "tab"),
        (1, "name", ""),
        (1, "name", "x" * 129),
    ],
)
def test_target_rejects_ambiguous_identity(space_id: int, space_name: str, tab_id: str) -> None:
    with pytest.raises(credentials.CredentialError) as raised:
        credentials.CredentialTarget(space_id=space_id, space_name=space_name, tab_id=tab_id)
    assert raised.value.code == "credential.target_invalid"


def test_browser_fill_is_always_a_typed_refusal() -> None:
    broker = credentials.CredentialBroker(_policy=lambda: parse())
    for ref in ("login", "bad/ref"):
        with pytest.raises(credentials.CredentialError) as raised:
            broker.fill_browser(
                ref,
                space_id=1,
                space_name="space",
                tab_id="tab",
                step=1,
            )
        assert raised.value.code == "credential.unsupported_sink"
        assert "Aside Apple Passwords" in str(raised.value)


def test_native_fill_is_always_a_typed_handoff() -> None:
    with pytest.raises(credentials.CredentialError) as raised:
        credentials.CredentialBroker(_policy=lambda: parse()).fill_native("login", app="Safari")
    assert raised.value.code == "credential.unsupported_sink"


def test_helper_integrity_rejects_group_writable_program(tmp_path: Path) -> None:
    helper = tmp_path / "helper"
    helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    helper.chmod(0o770)
    with pytest.raises(credentials.CredentialError) as raised:
        credentials._trusted_program(helper, executable=True)
    assert raised.value.code == "credential.worker_unavailable"


def test_outer_timeout_drains_the_nested_ego_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "nested.pid"
    program = """
import signal
import subprocess
import sys
import time
from macos_harness import _credential_worker as worker

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    start_new_session=True,
)
with open(sys.argv[1], "w", encoding="ascii") as stream:
    stream.write(str(child.pid))
worker._ACTIVE_EGO_PROCESS = child
signal.signal(signal.SIGTERM, worker._terminate_worker)
time.sleep(60)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", program, str(pid_file)],
        start_new_session=True,
    )
    deadline = time.monotonic() + 5
    nested_pid: int | None = None
    while nested_pid is None and time.monotonic() < deadline:
        if pid_file.exists():
            written = pid_file.read_text(encoding="ascii")
            if written:
                nested_pid = int(written)
                break
        time.sleep(0.01)
    assert nested_pid is not None
    credentials._kill_session(process)
    assert process.poll() is not None

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(nested_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.01)
    else:
        os.killpg(nested_pid, 9)
        pytest.fail("the nested Ego process group survived the broker timeout")


def test_migration_accepts_original_gmail_shape_and_defaults_profile() -> None:
    historical = V1_MANIFEST.replace(b'profile = "personal"\n', b'').replace(
        b'recovery_window_seconds = 86400\n', b''
    )
    plan = credentials._migration_plan(historical)
    assert 'profile = "personal"' in plan.toml
    assert plan.removed_recovery_automation == ()
    assert parse(plan.toml.encode()).refs == ("login", "mail")


def test_migration_preserves_four_repeated_v1_fields() -> None:
    legacy = (
        b'version = 1\n'
        b'[credentials.login]\n'
        b'kind = "password"\n'
        b'origins = ["https://example.com"]\n'
        b'field = ["#one", "#two", "#three", "#four"]\n'
    )
    plan = credentials._migration_plan(legacy)
    migrated = parse(plan.toml.encode())._require("login")
    assert [assignment.selector for assignment in migrated.steps[0].assignments] == [
        "#one",
        "#two",
        "#three",
        "#four",
    ]


@pytest.mark.parametrize(
    "raw",
    [
        PASSWORD_MANIFEST.replace(b'kind = "password"', b'kind = ["password"]'),
        PASSWORD_MANIFEST.replace(b'role = "current_password"', b'role = []'),
        PASSWORD_MANIFEST.replace(b'version = 2', b'version = true'),
    ],
)
def test_malformed_manifest_types_return_fixed_errors(raw: bytes) -> None:
    with pytest.raises(credentials.CredentialError) as raised:
        parse(raw)
    assert raised.value.code == "credential.manifest_invalid"


def test_migration_rejects_boolean_version() -> None:
    with pytest.raises(credentials.CredentialError) as raised:
        credentials._migration_plan(V1_MANIFEST.replace(b"version = 1", b"version = true"))
    assert raised.value.code == "credential.manifest_invalid"


def test_target_rejects_space_ids_outside_javascript_safe_integer() -> None:
    with pytest.raises(credentials.CredentialError) as raised:
        credentials.CredentialTarget(
            space_id=9_007_199_254_740_992,
            space_name="space",
            tab_id="tab",
        )
    assert raised.value.code == "credential.target_invalid"



def test_outer_cleanup_kills_members_after_session_leader_exits(tmp_path: Path) -> None:
    pid_file = tmp_path / "residual.pid"
    program = '''
import subprocess
import sys
import time
child = subprocess.Popen([
    sys.executable,
    "-c",
    "import signal,time; signal.signal(signal.SIGTERM, lambda *_: None); time.sleep(60)",
])
with open(sys.argv[1], "w", encoding="ascii") as stream:
    stream.write(str(child.pid))
time.sleep(60)
'''
    process = subprocess.Popen(
        [sys.executable, "-c", program, str(pid_file)],
        start_new_session=True,
    )
    deadline = time.monotonic() + 5
    nested_pid: int | None = None
    while nested_pid is None and time.monotonic() < deadline:
        if pid_file.exists():
            written = pid_file.read_text(encoding="ascii")
            if written:
                nested_pid = int(written)
                break
        time.sleep(0.01)
    assert nested_pid is not None
    credentials._kill_session(process)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(nested_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.01)
    else:
        os.kill(nested_pid, 9)
        pytest.fail("a residual outer-group child survived cleanup")




def test_keyboard_interrupt_kills_detached_worker_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "nested.pid"
    source = (
        "import subprocess,sys,time\n"
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])\n"
        "open(sys.argv[1],'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )

    def interrupt(
        _process: subprocess.Popen[bytes],
        _job: bytes,
        _timeout: float,
    ) -> None:
        deadline = time.monotonic() + 2
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        credentials._run_process(
            [sys.executable, "-c", source, str(pid_file)],
            job=b"",
            timeout=10,
            environment=os.environ,
            _communicate=interrupt,
        )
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
        pytest.fail("detached worker descendant survived KeyboardInterrupt")


def test_local_state_keys_tokens_and_persists_authority(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    lock = tmp_path / "state.lock"
    first = credentials._CredentialState(path, lock, _new_key=lambda size: b"k" * size)
    token = first.authorization("login", "a" * 64, 2, 3)
    second = credentials._CredentialState(path, lock, _new_key=lambda size: b"z" * size)
    assert second.authorization("login", "a" * 64, 2, 3) == token
    other = credentials._CredentialState(
        tmp_path / "other.json",
        tmp_path / "other.lock",
        _new_key=lambda size: b"z" * size,
    )
    assert other.authorization("login", "a" * 64, 2, 3) != token
    assert path.stat().st_mode & 0o777 == 0o600


def test_revocation_floor_survives_store_replay(tmp_path: Path) -> None:
    state = credentials._CredentialState(
        tmp_path / "state.json",
        tmp_path / "state.lock",
        _new_key=lambda size: b"k" * size,
    )
    state.revoke("login", 2, 3)
    with pytest.raises(credentials.CredentialError, match="not enrolled"):
        state.authorization("login", "a" * 64, 2, 3)
    with pytest.raises(credentials.CredentialError, match="not enrolled"):
        state.require_enrollable("login", 2, 3)
    assert len(state.authorization("login", "a" * 64, 2, 4)) == 64


def test_vault_runtime_pins_sops_and_age_in_private_directory(tmp_path: Path) -> None:
    brew = tmp_path / "brew"
    brew.mkdir()
    sources: dict[str, Path] = {}
    for name in ("sops", "age"):
        source = brew / name
        source.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
        source.chmod(0o700)
        sources[name] = source
    with credentials._vault_helper_environment(
        directories=(brew,),
        required_programs=(),
    ) as environment:
        pinned_root = Path(environment["PATH"].split(":", 1)[0])
        assert pinned_root.stat().st_mode & 0o777 == 0o700
        for name, source in sources.items():
            assert (pinned_root / name).stat().st_ino == source.stat().st_ino

    assert not pinned_root.exists()
