from __future__ import annotations

import base64
import json
import os
import plistlib
import re
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from macos_harness import _credential_worker as worker

OPERATION_ID = "123e4567-e89b-42d3-a456-426614174000"
SECRET_ENV = "MACOS_HARNESS_CRED_0123456789ABCDEF0123456789ABCDEF"


def job(
    *,
    kind: str = "password",
    assignments: list[dict[str, str]] | None = None,
    source: dict[str, object] | None = None,
    result_path: str = "/tmp/credential-result",
) -> dict[str, object]:
    if assignments is None:
        assignments = [{"role": "current_password", "selector": "#password"}]
    if source is None:
        source = {}
    return {
        "version": 3,
        "operation_id": OPERATION_ID,
        "ref": "login",
        "kind": kind,
        "policy_revision": 2,
        "secret_version": 3,
        "policy_digest": "a" * 64,
        "step": 1,
        "assignments": assignments,
        "origins": ["https://example.com"],
        "target": {
            "version": 1,
            "space_id": 280,
            "space_name": "One Medical login",
            "tab_id": "A1B2C3",
        },
        "source": source,
        "secret_env": SECRET_ENV,
        "result_path": result_path,
    }


def bundle(values: dict[str, object], *, digest: str = "a" * 64, policy: int = 2, secret: int = 3) -> str:
    return json.dumps(
        {
            "version": 1,
            "policy_digest": digest,
            "policy_revision": policy,
            "secret_version": secret,
            "values": {"version": 1, **values},
        },
        separators=(",", ":"),
    )


def test_job_v3_accepts_exact_target_and_assignment() -> None:
    payload = job()
    assert worker._parse_job(json.dumps(payload)) == payload
    assert worker._validate_job(payload) == "password"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update(version=2),
        lambda value: value.update(version=True),
        lambda value: value.update(extra=True),
        lambda value: value.update(operation_id="bad"),
        lambda value: value.update(policy_revision=0),
        lambda value: value.update(secret_version=True),
        lambda value: value.update(step=0),
        lambda value: value.update(secret_env="PATH"),
        lambda value: value.update(result_path="relative"),
        lambda value: value["target"].update(space_id=0),
        lambda value: value["target"].update(version=True),
        lambda value: value["target"].update(space_id=9_007_199_254_740_992),
        lambda value: value["target"].update(space_name="bad\nname"),
        lambda value: value["target"].update(tab_id=""),
        lambda value: value.update(origins=["ftp://example.com"]),
        lambda value: value.update(assignments=[]),
        lambda value: value.update(assignments=[{"role": "username", "selector": "#x"}]),
        lambda value: value.update(source={"unexpected": True}),
    ],
)
def test_job_v3_rejects_every_ambiguous_shape(mutate: Callable[[dict[str, object]], None]) -> None:
    payload = job()
    mutate(payload)
    with pytest.raises(worker._WorkerError, match="bad_job"):
        worker._validate_job(payload)


def test_login_bundle_allows_one_authored_step_role() -> None:
    payload = job(kind="login_bundle", assignments=[{"role": "username", "selector": "#email"}])
    assert worker._validate_job(payload) == "login_bundle"


def test_gmail_source_is_closed_and_recovery_key_is_rejected() -> None:
    source = {
        "mailbox": "me@example.com",
        "sender": "login@example.com",
        "subject_regex": "Your code",
        "body_regex": "Code: (?P<code>[0-9]{6})",
        "max_age_seconds": 300,
        "profile": "personal",
    }
    payload = job(
        kind="gmail_login_otp",
        assignments=[{"role": "login_otp", "selector": "#code"}],
        source=source,
    )
    assert worker._validate_job(payload) == "gmail_login_otp"
    source["recovery_window_seconds"] = 86400
    with pytest.raises(worker._WorkerError, match="bad_job"):
        worker._validate_job(payload)


def test_bundle_requires_exact_digest_revisions_and_kind_union(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = job()
    monkeypatch.setenv(SECRET_ENV, bundle({"password": "secret"}))
    assert worker._take_bundle(payload) == {"version": 1, "password": "secret"}
    assert SECRET_ENV not in os.environ

    for bad in (
        bundle({"password": "secret"}, digest="b" * 64),
        bundle({"password": "secret"}, policy=1),
        bundle({"password": "secret", "extra": "x"}),
        json.dumps({"version": 1}),
    ):
        monkeypatch.setenv(SECRET_ENV, bad)
        with pytest.raises(worker._WorkerError, match="not_authorized"):
            worker._take_bundle(payload)

def capture_browser(values: list[list[str]], scripts: list[str]) -> worker._FillRunner:
    def run(make_script: Callable[[str, str], str], resolve: worker._Resolver) -> None:
        assert SECRET_ENV in os.environ
        scripts.append(make_script("/tmp/fifo", "/tmp/alive"))
        values.append(resolve())
        assert SECRET_ENV not in os.environ

    return run


def test_password_secret_is_resolved_only_after_browser_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = job()
    monkeypatch.setenv(SECRET_ENV, bundle({"password": "secret"}))
    values: list[list[str]] = []
    scripts: list[str] = []
    worker.execute(payload, run_ego_browser=capture_browser(values, scripts))
    assert values == [["secret"]]
    assert "attachTarget" in scripts[0]
    assert "attached.attached !== true" in scripts[0]
    assert "TK.session" not in scripts[0]
    assert "One Medical login" in scripts[0]
    assert "A1B2C3" in scripts[0]


def test_login_bundle_selects_only_values_for_the_requested_step(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = job(
        kind="login_bundle",
        assignments=[{"role": "username", "selector": "#email"}],
    )
    monkeypatch.setenv(SECRET_ENV, bundle({"username": "me@example.com", "password": "secret"}))
    values: list[list[str]] = []
    worker.execute(payload, run_ego_browser=capture_browser(values, []))
    assert values == [["me@example.com"]]


def test_totp_seed_never_crosses_the_browser_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = job(kind="totp", assignments=[{"role": "totp", "selector": "#otp"}])
    monkeypatch.setenv(SECRET_ENV, bundle({"seed": "JBSWY3DPEHPK3PXP"}))
    values: list[list[str]] = []
    worker.execute(payload, run_ego_browser=capture_browser(values, []), now=0)
    assert len(values[0][0]) == 6
    assert values[0][0].isdigit()
    assert values[0][0] != "JBSWY3DPEHPK3PXP"


def gmail_source() -> dict[str, object]:
    return {
        "mailbox": "me@example.com",
        "sender": "login@example.com",
        "subject_regex": "Your code",
        "body_regex": "Code: (?P<code>[0-9]{6})",
        "max_age_seconds": 300,
        "profile": "personal",
    }


def gmail_runner(args: list[str]) -> Mapping[str, object]:
    if "getProfile" in args:
        return {"emailAddress": "me@example.com"}
    if "list" in args:
        return {"messages": [{"id": "message-1"}]}
    body = base64.urlsafe_b64encode(b"Code: 123456").decode().rstrip("=")
    return {
        "internalDate": "1000000",
        "payload": {
            "headers": [
                {"name": "From", "value": "Login <login@example.com>"},
                {"name": "Subject", "value": "Your code"},
            ],
            "mimeType": "text/plain",
            "body": {"data": body},
        },
    }


def test_gmail_login_code_uses_enrolled_empty_bundle_then_live_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = job(
        kind="gmail_login_otp",
        assignments=[{"role": "login_otp", "selector": "#code"}],
        source=gmail_source(),
    )
    monkeypatch.setenv(SECRET_ENV, bundle({}))
    values: list[list[str]] = []
    worker.execute(
        payload,
        run_gws=gmail_runner,
        run_ego_browser=capture_browser(values, []),
        now=1000,
    )
    assert values == [["123456"]]


def test_gmail_failures_collapse_to_one_external_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = job(
        kind="gmail_login_otp",
        assignments=[{"role": "login_otp", "selector": "#code"}],
        source=gmail_source(),
    )
    monkeypatch.setenv(SECRET_ENV, bundle({}))

    def failed(_args: list[str]) -> Mapping[str, object]:
        raise worker._WorkerError("gws_failed")

    def browser(_make_script: Callable[[str], str], resolve: worker._Resolver) -> None:
        resolve()

    with pytest.raises(worker._WorkerError, match="gmail_unavailable"):
        worker.execute(payload, run_gws=failed, run_ego_browser=browser)

_MESSAGES_NOW = 978_307_200 + 10_000
_MESSAGES_DATE = 10_000 * 1_000_000_000
_LEGACY_MESSAGES_ATTRIBUTED_BODY = base64.b64decode("BAtzdHJlYW10eXBlZIHoA4QBQISEhBJOU0F0dHJpYnV0ZWRTdHJpbmcAhIQITlNPYmplY3QAhZKEhIQITlNTdHJpbmcBlIQBKzJ4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh48JCAgIaEAmlJATCShISEDE5TRGljdGlvbmFyeQCUhAFpAZKElpYdX19rSU1NZXNzYWdlUGFydEF0dHJpYnV0ZU5hbWWGkoSEhAhOU051bWJlcgCEhAdOU1ZhbHVlAJSEASqEmZkAhoaG")


def messages_source(*, body_regex: str = "Code: (?P<code>[A-Z0-9]{4})") -> dict[str, object]:
    return {
        "handle": "sender-id",
        "service": "SMS",
        "body_regex": body_regex,
        "max_age_seconds": 300,
    }


def messages_policy(*, body_regex: str = "Code: (?P<code>[A-Z0-9]{4})") -> worker._MessagesPolicy:
    return worker._messages_policy(
        job(
            kind="messages_login_otp",
            assignments=[{"role": "login_otp", "selector": "#code"}],
            source=messages_source(body_regex=body_regex),
        )
    )


def messages_row(
    *,
    text: str | None = "Code: TEST",
    attributed: bytes | None = None,
    handle: str | None = "sender-id",
    handle_service: str | None = "SMS",
    service: str = "SMS",
    from_me: int = 0,
    date: int = _MESSAGES_DATE,
) -> dict[str, object]:
    return {
        "text": text,
        "attributed": attributed,
        "handle": handle,
        "handle_service": handle_service,
        "service": service,
        "from_me": from_me,
        "date": date,
    }


def messages_database(path: Path, rows: list[dict[str, object]]) -> Path:
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE handle (id TEXT, service TEXT);
            CREATE TABLE message (
                handle_id INTEGER,
                text TEXT,
                attributedBody BLOB,
                service TEXT,
                is_from_me INTEGER,
                date INTEGER
            );
            """
        )
        for row in rows:
            handle = connection.execute(
                "INSERT INTO handle (id, service) VALUES (?, ?)",
                (row["handle"], row["handle_service"]),
            )
            connection.execute(
                """
                INSERT INTO message (handle_id, text, attributedBody, service, is_from_me, date)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    handle.lastrowid,
                    row["text"],
                    row["attributed"],
                    row["service"],
                    row["from_me"],
                    row["date"],
                ),
            )
    return path


def test_messages_source_is_closed_and_requires_one_selector() -> None:
    payload = job(
        kind="messages_login_otp",
        assignments=[{"role": "login_otp", "selector": "#code"}],
        source=messages_source(),
    )
    assert worker._validate_job(payload) == "messages_login_otp"
    payload["step"] = 2
    with pytest.raises(worker._WorkerError, match="bad_job"):
        worker._validate_job(payload)
    payload["step"] = 1
    payload["assignments"].append({"role": "login_otp", "selector": "#confirm"})
    with pytest.raises(worker._WorkerError, match="bad_job"):
        worker._validate_job(payload)

    payload = job(
        kind="messages_login_otp",
        assignments=[{"role": "login_otp", "selector": "#code"}],
        source=messages_source(),
    )
    source = payload["source"]
    assert isinstance(source, dict)
    source["mailbox"] = "extra"
    with pytest.raises(worker._WorkerError, match="bad_job"):
        worker._validate_job(payload)


@pytest.mark.parametrize(
    "row",
    [
        messages_row(handle="SENDER-ID"),
        messages_row(handle="sender-id!"),
        messages_row(handle=None),
        messages_row(handle_service="iMessage"),
        messages_row(service="iMessage"),
        messages_row(from_me=1),
        messages_row(date=_MESSAGES_DATE - 301 * 1_000_000_000),
        messages_row(date=_MESSAGES_DATE + 61 * 1_000_000_000),
    ],
)
def test_messages_query_requires_exact_identity_and_age(
    tmp_path: Path,
    row: dict[str, object],
) -> None:
    database = messages_database(tmp_path / "chat.db", [row])
    with pytest.raises(worker._WorkerError, match="messages_unavailable"):
        worker._messages_code_for(messages_policy(), now=_MESSAGES_NOW, database=database)


def test_messages_query_prefers_the_newest_unambiguous_candidate(tmp_path: Path) -> None:
    database = messages_database(
        tmp_path / "chat.db",
        [
            messages_row(text="Code: NEW1", date=_MESSAGES_DATE),
            messages_row(text="Code: OLD1", date=_MESSAGES_DATE - 1),
        ],
    )
    assert worker._messages_code_for(messages_policy(), now=_MESSAGES_NOW, database=database) == "NEW1"
def test_messages_query_uses_the_live_wal_snapshot(tmp_path: Path) -> None:
    database = messages_database(tmp_path / "chat.db", [])
    writer = sqlite3.connect(database)
    try:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        handle = writer.execute("INSERT INTO handle (id, service) VALUES (?, ?)", ("sender-id", "SMS"))
        writer.execute(
            """
            INSERT INTO message (handle_id, text, attributedBody, service, is_from_me, date)
            VALUES (?, ?, NULL, ?, 0, ?)
            """,
            (handle.lastrowid, "Code: TEST", "SMS", _MESSAGES_DATE),
        )
        writer.commit()
        assert database.with_name(database.name + "-wal").exists()
        assert isinstance(
            worker._messages_code_for(messages_policy(), now=_MESSAGES_NOW, database=database),
            str,
        )
    finally:
        writer.close()


def test_messages_query_enforces_age_edges_units_and_candidate_cap(tmp_path: Path) -> None:
    lower = messages_database(
        tmp_path / "lower.db",
        [messages_row(date=_MESSAGES_DATE - 300 * 1_000_000_000)],
    )
    upper = messages_database(
        tmp_path / "upper.db",
        [messages_row(date=_MESSAGES_DATE + 60 * 1_000_000_000)],
    )
    for database in (lower, upper):
        assert isinstance(
            worker._messages_code_for(messages_policy(), now=_MESSAGES_NOW, database=database),
            str,
        )

    wrong_units = messages_database(tmp_path / "wrong-units.db", [messages_row(date=10_000)])
    overflow = messages_database(
        tmp_path / "overflow.db",
        [messages_row(text="no matching value", date=_MESSAGES_DATE - index) for index in range(5)],
    )
    for database in (wrong_units, overflow):
        with pytest.raises(worker._WorkerError, match="messages_unavailable"):
            worker._messages_code_for(messages_policy(), now=_MESSAGES_NOW, database=database)


@pytest.mark.parametrize(
    "rows",
    [
        [
            messages_row(text="Code: NEW1", date=_MESSAGES_DATE),
            messages_row(text="Code: NEW2", date=_MESSAGES_DATE),
        ],
        [
            messages_row(text="Code: NEW1 Code: NEW2", date=_MESSAGES_DATE),
            messages_row(text="Code: OLD1", date=_MESSAGES_DATE - 1),
        ],
    ],
)
def test_messages_ambiguity_never_falls_back(
    tmp_path: Path,
    rows: list[dict[str, object]],
) -> None:
    database = messages_database(tmp_path / "chat.db", rows)
    with pytest.raises(worker._WorkerError, match="messages_unavailable"):
        worker._messages_code_for(messages_policy(), now=_MESSAGES_NOW, database=database)
def test_messages_requires_a_match_but_allows_identical_repeats(tmp_path: Path) -> None:
    no_match = messages_database(tmp_path / "no-match.db", [messages_row(text="no matching value")])
    with pytest.raises(worker._WorkerError, match="messages_unavailable"):
        worker._messages_code_for(messages_policy(), now=_MESSAGES_NOW, database=no_match)

    repeated = messages_database(
        tmp_path / "repeated.db",
        [messages_row(text="Code: TEST Code: TEST")],
    )
    assert isinstance(
        worker._messages_code_for(messages_policy(), now=_MESSAGES_NOW, database=repeated),
        str,
    )
def test_messages_runtime_regex_bound_interrupts_pathological_pattern() -> None:
    policy = worker._MessagesPolicy(
        handle="sender-id",
        service="SMS",
        body=re.compile(r"(?P<code>TEST)A*A*A*A*A*A*Z"),
        max_age=300,
    )
    started = time.monotonic()
    with pytest.raises(worker._WorkerError, match="messages_unavailable"):
        worker._messages_candidate_code("TEST" + "A" * (worker._MAX_BODY_CHARS - 4), policy)
    assert time.monotonic() - started < 2


def test_messages_decodes_bounded_os_style_attributed_body(tmp_path: Path) -> None:
    database = messages_database(
        tmp_path / "chat.db",
        [messages_row(text=None, attributed=_LEGACY_MESSAGES_ATTRIBUTED_BODY)],
    )
    value = worker._messages_code_for(
        messages_policy(body_regex="(?P<code>x{4})"),
        now=_MESSAGES_NOW,
        database=database,
    )
    assert isinstance(value, str)
    keyed = plistlib.dumps(
        {
            "$archiver": "NSKeyedArchiver",
            "$version": 100_000,
            "$objects": [
                "$null",
                {"$class": plistlib.UID(3), "NS.string": plistlib.UID(2)},
                "xxxx",
                {"$classname": "NSAttributedString", "$classes": ["NSAttributedString", "NSObject"]},
            ],
            "$top": {"root": plistlib.UID(1)},
        },
        fmt=plistlib.FMT_BINARY,
    )
    assert worker._messages_attributed_text(keyed) is not None
    excessive_wire_objects = bytearray(keyed)
    excessive_wire_objects[-24:-16] = (worker._MESSAGES_ARCHIVE_OBJECT_LIMIT + 1).to_bytes(8, "big")
    assert worker._messages_attributed_text(bytes(excessive_wire_objects)) is None
    assert worker._messages_attributed_text(b"x" * (worker._MESSAGES_ATTRIBUTED_BODY_BYTES + 1)) is None
    with pytest.raises(worker._WorkerError, match="messages_unavailable"):
        worker._messages_row_text("x" * (worker._MAX_BODY_CHARS + 1), None)
def test_messages_attributed_decoder_rejects_invalid_envelopes() -> None:
    legacy = _LEGACY_MESSAGES_ATTRIBUTED_BODY
    forward_reference = bytearray(legacy)
    root = forward_reference.index(b"\x84\x01@") + 3
    forward_reference[root] = 0x92
    unknown_class = legacy.replace(b"NSAttributedString", b"XXAttributedString", 1)
    for value in (
        legacy[:-1],
        bytes(forward_reference),
        unknown_class,
        b"bplist00" + legacy,
    ):
        assert worker._messages_attributed_text(value) is None
    assert worker._messages_row_text("plain", b"not-an-archive") == "plain"


def test_messages_resolution_waits_for_browser_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = job(
        kind="messages_login_otp",
        assignments=[{"role": "login_otp", "selector": "#code"}],
        source=messages_source(),
    )
    monkeypatch.setenv(SECRET_ENV, bundle({}))
    calls: list[str] = []

    def source(_policy: worker._MessagesPolicy, _now: float | None) -> str:
        calls.append("messages")
        return "TEST"

    def refuse(_make_script: Callable[[str, str], str], _resolve: worker._Resolver) -> None:
        raise worker._WorkerError("locate_field")

    with pytest.raises(worker._WorkerError, match="locate_field"):
        worker.execute(payload, run_messages=source, run_ego_browser=refuse)
    assert calls == []
    assert SECRET_ENV in os.environ

def test_messages_provider_failures_collapse_after_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = job(
        kind="messages_login_otp",
        assignments=[{"role": "login_otp", "selector": "#code"}],
        source=messages_source(),
    )
    monkeypatch.setenv(SECRET_ENV, bundle({}))

    def failed(_policy: worker._MessagesPolicy, _now: float | None) -> str:
        raise worker._WorkerError("database_failure")

    with pytest.raises(worker._WorkerError, match="messages_unavailable"):
        worker.execute(
            payload,
            run_messages=failed,
            run_ego_browser=capture_browser([], []),
        )


def test_messages_resolution_follows_the_existing_browser_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = job(
        kind="messages_login_otp",
        assignments=[{"role": "login_otp", "selector": "#code"}],
        source=messages_source(),
    )
    monkeypatch.setenv(SECRET_ENV, bundle({}))
    values: list[list[str]] = []
    scripts: list[str] = []
    calls: list[str] = []

    def source(_policy: worker._MessagesPolicy, _now: float | None) -> str:
        calls.append("messages")
        return "TEST"

    worker.execute(
        payload,
        run_messages=source,
        run_ego_browser=capture_browser(values, scripts),
    )
    assert calls == ["messages"]
    assert len(values) == 1
    script = scripts[0]
    assert script.index("attachTarget") < script.index("const opened")
    assert script.index("const opened") < script.index("document.querySelectorAll(selector)")
    assert script.index("document.querySelectorAll(selector)") < script.index("fs.openSync(FIFO")
    assert "checkVisibility" in script
    assert "elementFromPoint" in script
    assert script.index("document.querySelectorAll(selector)") < script.index("Page.bringToFront")
    assert script.index("Page.bringToFront") < script.index("fs.openSync(FIFO")
    assert script.index("fs.openSync(FIFO") < script.index("const verdict = await check(target, true)")
    assert script.index("const verdict = await check(target, true)") < script.index("Input.insertText")
    assert script.index("Input.insertText") < script.index("functionDeclaration: LANDED")

def make_executable(path: Path, source: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + source, encoding="utf-8")
    path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return path


def test_gws_bounds_stdout_and_discards_stderr(tmp_path: Path) -> None:
    valid = make_executable(
        tmp_path / "valid",
        "import sys\nsys.stderr.write('private')\nprint('{\"ok\":true}')\n",
    )
    assert worker._Gws(binary=valid)([]) == {"ok": True}

    large = make_executable(
        tmp_path / "large",
        "print('x' * (1024 * 1024 + 1))\n",
    )
    with pytest.raises(worker._WorkerError, match="gws_failed"):
        worker._Gws(binary=large, timeout=5)([])


def test_browser_result_channel_is_closed_and_versioned(tmp_path: Path) -> None:
    result = tmp_path / "result"
    result.write_text("", encoding="ascii")
    result.chmod(0o600)
    payload = job(result_path=str(result))
    worker._report_result(payload, state="failed", acted="yes", stage="type_verify")
    assert json.loads(result.read_text(encoding="ascii")) == {
        "version": 1,
        "operation_id": OPERATION_ID,
        "state": "failed",
        "acted": "yes",
        "stage": "type_verify",
    }
    before = result.read_text(encoding="ascii")
    worker._report_result(payload, state="failed", acted="yes", stage="gmail_body")
    assert result.read_text(encoding="ascii") == before


def test_enrollment_guard_requires_strict_monotonic_advance(monkeypatch: pytest.MonkeyPatch) -> None:
    request = {
        "version": 1,
        "kind": "password",
        "policy_digest": "b" * 64,
        "policy_revision": 3,
        "secret_version": 1,
        "secret_env": SECRET_ENV,
    }
    monkeypatch.setenv(SECRET_ENV, bundle({"password": "old"}, policy=2, secret=9))
    worker._validate_enrollment_request(json.dumps(request))

    request["policy_revision"] = 2
    request["secret_version"] = 9
    monkeypatch.setenv(SECRET_ENV, bundle({"password": "old"}, policy=2, secret=9))
    with pytest.raises(worker._WorkerError, match="not_authorized"):
        worker._validate_enrollment_request(json.dumps(request))


def test_browser_script_reports_acted_before_insertion_and_never_embeds_values() -> None:
    payload = job()
    script = worker._browser_script(payload, "/tmp/fifo", "/tmp/result", "/tmp/alive")
    assert "acted = 'yes'" in script
    assert script.index("acted = 'yes'") < script.index("Input.insertText")
    assert "secret" not in script
    assert "useOrCreateTaskSpace" not in script
    assert "ALIVE_FIFO" in script
    assert "workerAlive()" in script



def test_alive_fifo_reports_worker_cancellation(tmp_path: Path) -> None:
    fifo = tmp_path / "alive"
    os.mkfifo(fifo, 0o600)
    writer = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(BlockingIOError):
            os.read(reader, 1)
        os.close(writer)
        writer = -1
        assert os.read(reader, 1) == b""
    finally:
        if writer >= 0:
            os.close(writer)
        os.close(reader)



def test_bundle_rejects_boolean_protocol_and_revision_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = job()
    for key in ("version", "policy_revision", "secret_version"):
        stored = json.loads(bundle({"password": "secret"}))
        stored[key] = True
        monkeypatch.setenv(SECRET_ENV, json.dumps(stored))
        with pytest.raises(worker._WorkerError, match="not_authorized"):
            worker._take_bundle(payload)
    stored = json.loads(bundle({"password": "secret"}))
    stored["values"]["version"] = True
    monkeypatch.setenv(SECRET_ENV, json.dumps(stored))
    with pytest.raises(worker._WorkerError, match="not_authorized"):
        worker._take_bundle(payload)


def test_pre_spawn_sink_failure_reports_no_action(tmp_path: Path) -> None:
    result = tmp_path / "result"
    result.write_text("{}", encoding="ascii")
    result.chmod(0o600)
    payload = job(result_path=str(result))
    worker._report_result(payload, state="failed", acted="no", stage="sink_unavailable")
    assert json.loads(result.read_text(encoding="ascii")) == {
        "version": 1,
        "operation_id": OPERATION_ID,
        "state": "failed",
        "acted": "no",
        "stage": "sink_unavailable",
    }
    assert "sink_unavailable" in worker._PROVIDER_STAGES


def test_gws_timeout_kills_its_complete_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "gws-child.pid"
    source = (
        "import subprocess,sys,time\n"
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])\n"
        "open(sys.argv[1],'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    executable = make_executable(tmp_path / "gws-tree", source)
    with pytest.raises(worker._WorkerError, match="gws_failed"):
        worker._Gws(binary=executable, timeout=1.0)([str(pid_file)])
    deadline = time.monotonic() + 2
    nested_pid: int | None = None
    while nested_pid is None and time.monotonic() < deadline:
        if pid_file.exists():
            written = pid_file.read_text()
            if written:
                nested_pid = int(written)
                break
        time.sleep(0.01)
    assert nested_pid is not None
    while time.monotonic() < deadline:
        try:
            os.kill(nested_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.01)
    else:
        os.kill(nested_pid, 9)
        pytest.fail("GWS child survived its timeout")


def test_gws_runtime_pins_native_payload_in_private_directory(tmp_path: Path) -> None:
    package = tmp_path / "cli"
    (package / "bin").mkdir(parents=True)
    native = make_executable(package / "bin" / "gws", "print('{}')\n")
    launcher = make_executable(package / "run.js", "print('{}')\n")
    guard = make_executable(tmp_path / "gws-guard-lib.sh", "")
    with worker._pinned_gws_environment(
        launchers=(launcher,),
        guard_lib=guard,
    ) as environment:
        pinned = Path(environment["GWS_TEST_REAL"])
        pinned_parent = pinned.parent
        assert pinned.stat().st_ino == native.stat().st_ino
        assert stat.S_IMODE(pinned_parent.stat().st_mode) == 0o700
        assert environment["PATH"] == worker._SYSTEM_PATH
        runner = worker._Gws(environment=environment).for_profile("ucdavis")
        assert runner.environment is environment

    assert not pinned_parent.exists()


def test_active_child_cleanup_reaps_direct_leader() -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    worker._kill_and_reap_active(process)
    assert process.returncode is not None
    with pytest.raises(ChildProcessError):
        os.waitpid(process.pid, os.WNOHANG)
