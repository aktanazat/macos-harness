from __future__ import annotations

import base64
import hashlib
import json

import pytest

from macos_harness import _apple_passwords_worker as worker

_REF = "apple-" + "a" * 40
_SHARD = 0
_SOURCE_ENV = "MACOS_HARNESS_APPLE_SOURCE_V2_00000000"
_LOGIN_ENV = "MACOS_HARNESS_CRED_" + hashlib.sha256(_REF.encode()).hexdigest()[:32].upper()
_TOTP_ENV = "MACOS_HARNESS_CRED_" + hashlib.sha256(f"{_REF}.totp".encode()).hexdigest()[:32].upper()
_DIGEST = "a" * 64
_MATCH_ENV = "MACOS_HARNESS_APPLE_MATCH_" + "A" * 32


def _job(
    *,
    include_totp: bool = False,
    active_totp_only: bool = False,
    staged: bool = False,
    match_username_env: str | None = None,
) -> dict[str, object]:
    assignments = [
        {"role": "username", "selector": "#username"},
        {"role": "current_password", "selector": "#password"},
    ]
    if staged:
        assignments = assignments[:1]
    active: list[dict[str, object]] = [
        {
            "env": _LOGIN_ENV,
            "kind": "login_bundle",
            "policy_digest": _DIGEST,
            "policy_revision": 1,
            "secret_version": 1,
        }
    ]
    if include_totp:
        assignments.append({"role": "totp", "selector": "#code"})
        active.append(
            {
                "env": _TOTP_ENV,
                "kind": "totp",
                "policy_digest": "b" * 64,
                "policy_revision": 1,
                "secret_version": 1,
            }
        )
    if active_totp_only:
        active = active[1:]
    return {
        "version": 1,
        "ref": _REF,
        "target": {
            "version": 1,
            "space_id": 9,
            "space_name": "existing task",
            "tab_id": "existing-tab",
        },
        "origins": ["https://example.com"],
        "assignments": assignments,
        "staged": staged,
        "source_env": _SOURCE_ENV,
        "source_shard": _SHARD,
        "match_username_env": match_username_env,
        "active": active,
    }

def _source(*, include_totp: bool = False, kind: str = "totp") -> str:
    seed = base64.b32encode(b"synthetic-key").decode("ascii")
    entry = {
        "ref": _REF,
        "title": "Example",
        "url": "https://example.com/login?private=yes",
        "username": "member@example.com",
        "password": "p" * 19,
        "notes": "note",
        "otpauth": f"otpauth://{kind}/example?secret={seed}" if include_totp else "",
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps({"version": 2, "source_shard": _SHARD, "entries": [entry]}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return "apple-passwords-source-v2:" + encoded

def test_bind_proves_exact_origin_and_selectors_before_vault_materialization() -> None:
    events: list[str] = []

    def probe(job: object) -> bool:
        assert isinstance(job, dict)
        events.append("probe")
        return True

    def materialize(job: object) -> bool:
        assert isinstance(job, dict)
        events.append("vault")
        return True

    assert worker._bind_job(_job(), probe=probe, materialize=materialize)
    assert events == ["probe", "vault"]

    script = worker._probe_script(_job())
    assert "attachTarget" in script
    assert "DOM.querySelectorAll" in script
    assert "nodeIds.length !== 1" in script
    assert "new URL(frame.url).origin" in script
    assert _SOURCE_ENV not in script


def test_staged_bind_proves_only_username_before_source_materialization() -> None:
    events: list[str] = []

    def probe(job: object) -> bool:
        assert isinstance(job, dict)
        assert job["staged"] is True
        assert job["assignments"] == [{"role": "username", "selector": "#username"}]
        events.append("probe")
        return True

    def materialize(job: object) -> bool:
        assert isinstance(job, dict)
        events.append("source")
        return True

    assert worker._bind_job(_job(staged=True), probe=probe, materialize=materialize)
    assert events == ["probe", "source"]


    script = worker._probe_script(_job(staged=True))
    assert "#username" in script
    assert "#password" not in script
def test_staged_bind_does_not_materialize_when_first_step_proof_fails() -> None:
    events: list[str] = []

    def probe(job: object) -> bool:
        assert isinstance(job, dict)
        events.append("probe")
        return False

    def materialize(job: object) -> bool:
        assert isinstance(job, dict)
        events.append("source")
        return True

    assert not worker._bind_job(_job(staged=True), probe=probe, materialize=materialize)
    assert events == ["probe"]

@pytest.mark.parametrize(
    "mutate",
    [
        lambda job: job.update(origins=["https://example.com:443"]),
        lambda job: job.update(origins=["http://example.com"]),
        lambda job: job.update(origins=["ftp://example.com"]),
        lambda job: job["assignments"].__setitem__(0, {"role": "username", "selector": "*"}),
        lambda job: job["assignments"].append({"role": "totp", "selector": "#code"}),
        lambda job: job.update(source_env="PATH"),
        lambda job: job.pop("staged"),
        lambda job: job.update(staged=True),
    ],
)
def test_bind_job_rejects_ambiguous_policy_before_probe(mutate: object) -> None:
    job = _job()
    assert callable(mutate)
    mutate(job)
    with pytest.raises(worker._Refusal):
        worker._validate_job(job)


def test_incremental_totp_binding_accepts_a_totp_only_active_batch() -> None:
    job = _job(include_totp=True, active_totp_only=True)
    checked = worker._validate_job(job)
    assert checked["active"] == job["active"]


def test_materialization_splits_login_and_totp_bundles_without_returning_source() -> None:
    request = worker._materialized_request(_job(include_totp=True), _source(include_totp=True))
    payload = json.loads(request)

    assert set(payload) == {"version", "set", "remove"}
    assert payload["remove"] == []
    set_values = payload["set"]
    assert isinstance(set_values, dict)
    assert set(set_values) == {_LOGIN_ENV, _TOTP_ENV}
    login = json.loads(set_values[_LOGIN_ENV])
    totp = json.loads(set_values[_TOTP_ENV])
    assert set(login["values"]) == {"version", "username", "password"}
    assert set(totp["values"]) == {"version", "seed"}
    assert _SOURCE_ENV not in json.dumps(payload)


def test_materialization_requires_exact_private_username_match() -> None:
    job = _job(match_username_env=_MATCH_ENV)

    request = worker._materialized_request(job, _source(), "member@example.com")
    assert json.loads(request)["version"] == 1

    with pytest.raises(worker._Refusal):
        worker._materialized_request(job, _source(), "different@example.com")


@pytest.mark.parametrize(
    "value",
    ["", "APPLE_MATCH_" + "A" * 32, "MACOS_HARNESS_APPLE_MATCH_short", True],
)
def test_job_rejects_invalid_private_username_match_env(value: object) -> None:
    job = _job()
    job["match_username_env"] = value

    with pytest.raises(worker._Refusal):
        worker._validate_job(job)

def test_pipe_materialization_uses_names_only_and_one_deadline() -> None:
    calls: list[list[str]] = []
    waits: list[float] = []

    class Pipe:
        def __init__(self) -> None:
            self.data = bytearray()
            self.closed = False

        def write(self, value: bytes) -> int:
            self.data.extend(value)
            return len(value)

        def close(self) -> None:
            self.closed = True

    class Process:
        def __init__(self, args: list[str]) -> None:
            self.args = args
            self.pid = 100 + len(calls)
            self.returncode = 0
            self.stdin = Pipe() if args[1] == "run" else None
            self.stdout = Pipe() if args[1] == "run" else None

        def wait(self, timeout: float | None = None) -> int:
            assert timeout is not None
            waits.append(timeout)
            return 0

    def popen(args: list[str], **_kwargs: object) -> Process:
        calls.append(args)
        return Process(args)

    times = iter([100.0, 105.0, 110.0])
    assert worker._pipe_materialization(
        _job(match_username_env=_MATCH_ENV),
        resolve_trusted=lambda path, *, executable: path,
        build_environment=dict,
        spawn=popen,
        monotonic=lambda: next(times),
    )
    assert calls[0][1:5] == ["run", _SOURCE_ENV, _MATCH_ENV, "--"]
    assert calls[1][1:] == ["batch"]
    assert waits == [35.0, 30.0]
    assert "member@example.com" not in json.dumps(calls)
    assert worker._ACTIVE_PRODUCER is None
    assert worker._ACTIVE_CONSUMER is None


def test_sigterm_kills_both_active_vault_groups() -> None:
    consumer = object()
    producer = object()
    killed: list[object] = []

    def exit_worker(code: int) -> None:
        raise SystemExit(code)

    with pytest.raises(SystemExit) as raised:
        worker._terminate_worker(
            15,
            None,
            processes=(consumer, producer),
            kill=killed.append,
            exit_worker=exit_worker,
        )

    assert raised.value.code == 143
    assert killed == [consumer, producer]


def test_materialization_refuses_invalid_otpauth_without_output() -> None:
    bad = _source(include_totp=True, kind="hotp")
    with pytest.raises(worker._Refusal):
        worker._materialized_request(_job(include_totp=True), bad)
