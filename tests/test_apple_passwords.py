from __future__ import annotations

import base64
import csv
import hashlib
import json
import stat
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from macos_harness import apple_passwords as apple
from macos_harness import cli, credentials

_HEADER = ("Title", "URL", "Username", "Password", "Notes", "OTPAuth")
_MATCH_ENV = "MACOS_HARNESS_APPLE_MATCH_" + "A" * 32


def _row(
    *,
    title: str = "Example account",
    url: str = "https://example.com/login?next=private",
    username: str = "member@example.com",
    password: str = "p" * 19,
    notes: str = "private note",
    otpauth: str = "",
) -> list[str]:
    return [title, url, username, password, notes, otpauth]


def _csv(path: Path, rows: list[list[str]], *, header: tuple[str, ...] = _HEADER) -> Path:
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)
    path.chmod(0o600)
    return path


def _accept_batch(_payload: bytearray) -> bool:
    return True


def _accept_bind(_job: dict[str, object]) -> bool:
    return True


def _broker(
    tmp_path: Path,
    *,
    batch: Callable[[bytearray], bool] = _accept_batch,
    bind_job: Callable[[dict[str, object]], bool] = _accept_bind,
    writer: Callable[[Path, bytes], None] = apple._atomic_write,
    publisher: Callable[[Path, Path], bool] = apple._publish_staged,
) -> apple._ApplePasswords:
    directory = tmp_path / "config"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    return apple._ApplePasswords(
        catalog_path=directory / "apple-passwords-catalog.json",
        manifest_path=directory / "credentials.toml",
        _batch=batch,
        _bind_job=bind_job,
        _write=writer,
        _publish=publisher,
    )


def _batch_recorder() -> tuple[Callable[[bytearray], bool], list[dict[str, object]]]:
    calls: list[dict[str, object]] = []

    def run(payload: bytearray) -> bool:
        calls.append(json.loads(bytes(payload)))
        return True

    return run, calls


def _decode_source(value: str) -> dict[str, object]:
    encoded = value.removeprefix("apple-passwords-source-v2:")
    raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    decoded = json.loads(raw)
    assert isinstance(decoded, dict)
    return decoded


def _hash_document(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


@pytest.mark.parametrize(
    "header",
    [
        _HEADER[:-1],
        ("Title", "URL", "Username", "Password", "Notes", "OTP"),
        ("URL", "Title", "Username", "Password", "Notes", "OTPAuth"),
    ],
)
def test_import_rejects_every_nonexact_header(tmp_path: Path, header: tuple[str, ...]) -> None:
    broker = _broker(tmp_path)
    location = _csv(tmp_path / "export.csv", [_row()], header=header)

    with pytest.raises(credentials.CredentialError) as raised:
        broker.import_csv(location)

    assert raised.value.code == "credential.apple_import_invalid"


def test_import_rejects_malformed_rows_controls_and_invalid_urls(tmp_path: Path) -> None:
    broker = _broker(tmp_path)
    malformed = tmp_path / "malformed.csv"
    malformed.write_text(",".join(_HEADER) + "\n\"unterminated", encoding="utf-8")
    malformed.chmod(0o600)
    with pytest.raises(credentials.CredentialError) as malformed_error:
        broker.import_csv(malformed)
    assert malformed_error.value.code == "credential.apple_import_invalid"

    for index, replacement in ((3, ""), (4, "note\x00"), (1, "ftp://example.com")):
        values = _row()
        values[index] = replacement
        location = _csv(tmp_path / f"invalid-{index}.csv", [values])
        with pytest.raises(credentials.CredentialError) as raised:
            broker.import_csv(location)
        assert raised.value.code == "credential.apple_import_invalid"


def test_import_rejects_nonprivate_csv(tmp_path: Path) -> None:
    broker = _broker(tmp_path)
    location = _csv(tmp_path / "export.csv", [_row()])
    location.chmod(0o644)

    with pytest.raises(credentials.CredentialError) as raised:
        broker.import_csv(location)

    assert raised.value.code == "credential.apple_import_invalid"


def test_import_preserves_quoted_source_fields_only_in_vault_payload(tmp_path: Path) -> None:
    batch, batches = _batch_recorder()
    broker = _broker(tmp_path, batch=batch)
    rows = [
        _row(
            title='Quoted, "account"',
            url="https://EXAMPLE.com/login?next=private",
            notes='note, with "quotes"',
            otpauth="otpauth://totp/example?secret=JBSWY3DPEHPK3PXP",
        )
    ]

    status = broker.import_csv(_csv(tmp_path / "export.csv", rows))

    assert status == {
        "state": "imported",
        "count": 1,
        "with_origin": 1,
        "without_origin": 0,
        "with_totp": 1,
    }
    first = batches[0]
    set_values = first["set"]
    assert isinstance(set_values, dict)
    stored = next(iter(set_values.values()))
    assert isinstance(stored, str)
    source = _decode_source(stored)
    entries = source["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)
    source = entries[0]
    expected = {
        "title": rows[0][0],
        "url": rows[0][1],
        "username": rows[0][2],
        "password": rows[0][3],
        "notes": rows[0][4],
        "otpauth": rows[0][5],
    }
    assert _hash_document({key: source[key] for key in expected}) == _hash_document(expected)

    catalog = broker.catalog_path.read_text(encoding="utf-8")
    assert "/login?next=private" not in catalog
    assert '"username"' not in catalog
    assert '"password"' not in catalog
    assert stat.S_IMODE(broker.catalog_path.stat().st_mode) == 0o600


def test_duplicate_pair_and_blank_url_have_distinct_private_catalog_entries(tmp_path: Path) -> None:
    broker = _broker(tmp_path)
    duplicate = _row(notes="")
    rows = [duplicate, list(duplicate), _row(title="Offline", url="", notes="")]

    broker.import_csv(_csv(tmp_path / "export.csv", rows))

    entries = broker.imported()["entries"]
    assert isinstance(entries, list)
    assert len(entries) == 3
    refs = [entry["ref"] for entry in entries if isinstance(entry, dict)]
    assert len(set(refs)) == 3
    blank = next(entry for entry in entries if isinstance(entry, dict) and entry["title"] == "Offline")
    assert blank["origins"] == []


def test_import_is_idempotent_for_the_same_nonsecret_catalog(tmp_path: Path) -> None:
    batch, batches = _batch_recorder()
    broker = _broker(tmp_path, batch=batch)
    location = _csv(tmp_path / "first.csv", [_row()])

    broker.import_csv(location)
    repeat = broker.import_csv(location)
    secret_variant = _csv(tmp_path / "secret-variant.csv", [_row(password="q" * 19, notes="changed")])
    catalog_variant = _csv(tmp_path / "catalog-variant.csv", [_row(title="Different account")])

    assert repeat["state"] == "already_imported"
    assert broker.import_csv(secret_variant)["state"] == "already_imported"
    assert len(batches) == 1
    with pytest.raises(credentials.CredentialError) as raised:
        broker.import_csv(catalog_variant)
    assert raised.value.code == "credential.apple_import_exists"


def test_catalog_publish_failure_removes_exact_new_source_names(tmp_path: Path) -> None:
    batch, batches = _batch_recorder()

    def fail_publish(location: Path, staged: Path) -> None:
        raise credentials.CredentialError(credentials._Code.APPLE_CATALOG_UNTRUSTED)

    broker = _broker(tmp_path, batch=batch, publisher=fail_publish)
    with pytest.raises(credentials.CredentialError) as raised:
        broker.import_csv(_csv(tmp_path / "export.csv", [_row()]))

    assert raised.value.code == "credential.apple_import_failed"
    assert len(batches) == 2
    first, rollback = batches
    first_set = first["set"]
    rollback_remove = rollback["remove"]
    assert isinstance(first_set, dict)
    assert isinstance(rollback_remove, list)
    assert rollback["set"] == {}
    assert set(rollback_remove) == set(first_set)
    assert not broker.catalog_path.exists()


def test_blank_origin_refuses_before_bind_worker_access(tmp_path: Path) -> None:
    attempted: list[dict[str, object]] = []

    def bind_job(job: dict[str, object]) -> bool:
        attempted.append(job)
        return True

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row(url="")]))
    entry = broker.imported()["entries"]
    assert isinstance(entry, list) and isinstance(entry[0], dict)

    with pytest.raises(credentials.CredentialError) as raised:
        broker.bind_browser(
            str(entry[0]["ref"]),
            space_id=1,
            space_name="task",
            tab_id="tab",
            username_selector="#username",
            password_selector="#password",
            totp_selector=None,
        )

    assert raised.value.code == "credential.apple_unbindable"
    assert attempted == []


def test_bind_writes_active_before_manifest_and_retries_after_manifest_failure(tmp_path: Path) -> None:
    events: list[str] = []

    def bind_job(_job: dict[str, object]) -> bool:
        events.append("active")
        return True

    class Writer:
        fail_manifest = True

        def __call__(self, location: Path, data: bytes) -> None:
            events.append("manifest")
            if self.fail_manifest and location == broker.manifest_path:
                raise credentials.CredentialError(credentials._Code.APPLE_BIND_FAILED)
            apple._atomic_write(location, data)

    writer = Writer()
    broker = _broker(tmp_path, bind_job=bind_job, writer=writer)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row()]))
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)
    ref = str(entries[0]["ref"])

    with pytest.raises(credentials.CredentialError) as raised:
        broker.bind_browser(
            ref,
            space_id=1,
            space_name="task",
            tab_id="tab",
            username_selector="#username",
            password_selector="#password",
            totp_selector=None,
        )
    assert raised.value.code == "credential.apple_bind_failed"
    assert events == ["active", "manifest"]
    assert not broker.manifest_path.exists()

    writer.fail_manifest = False
    result = broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#username",
        password_selector="#password",
        totp_selector=None,
    )
    assert result == {"state": "bound", "totp_bound": False}
    assert events == ["active", "manifest", "active", "manifest", "manifest"]
    manifest = credentials.CredentialManifest._parse(broker.manifest_path.read_bytes())
    assert manifest.refs == (ref,)
    listed = broker.imported()["entries"]
    assert isinstance(listed, list) and isinstance(listed[0], dict)
    assert listed[0]["state"] == "bound"


def test_rebind_requires_explicit_flag_and_bound_catalog_state(tmp_path: Path) -> None:
    jobs: list[dict[str, object]] = []

    def bind_job(job: dict[str, object]) -> bool:
        jobs.append(job)
        return True

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row()]))
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)
    ref = str(entries[0]["ref"])

    with pytest.raises(credentials.CredentialError) as unbound:
        broker.bind_browser(
            ref,
            space_id=1,
            space_name="task",
            tab_id="tab",
            username_selector="#first",
            password_selector="#password",
            totp_selector=None,
            rebind=True,
        )
    assert unbound.value.code == "credential.apple_bind_failed"
    assert jobs == []

    broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#first",
        password_selector="#password",
        totp_selector=None,
    )
    assert len(jobs) == 1

    with pytest.raises(credentials.CredentialError) as default:
        broker.bind_browser(
            ref,
            space_id=1,
            space_name="task",
            tab_id="tab",
            username_selector="#current",
            password_selector="#password",
            totp_selector=None,
        )
    assert default.value.code == "credential.apple_bind_failed"
    assert len(jobs) == 1
    manifest = credentials.CredentialManifest._parse(broker.manifest_path.read_bytes())
    assert manifest._require(ref).steps[0].assignments[0].selector == "#first"


def test_bound_entry_refuses_missing_source_policy_before_worker_access(tmp_path: Path) -> None:
    jobs: list[dict[str, object]] = []

    def bind_job(job: dict[str, object]) -> bool:
        jobs.append(job)
        return True

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row()]))
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)
    ref = str(entries[0]["ref"])
    broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#first",
        password_selector="#password",
        totp_selector=None,
    )
    broker.manifest_path.unlink()
    jobs.clear()

    for rebind in (False, True):
        with pytest.raises(credentials.CredentialError) as raised:
            broker.bind_browser(
                ref,
                space_id=1,
                space_name="task",
                tab_id="tab",
                username_selector="#current",
                password_selector="#password",
                totp_selector=None,
                rebind=rebind,
            )
        assert raised.value.code == "credential.apple_bind_failed"
    assert jobs == []


def test_rebind_replaces_only_source_login_policy_and_preserves_unrelated(tmp_path: Path) -> None:
    jobs: list[dict[str, object]] = []

    def bind_job(job: dict[str, object]) -> bool:
        jobs.append(job)
        return True

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row()]))
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)
    ref = str(entries[0]["ref"])
    broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#first",
        password_selector="#password",
        totp_selector=None,
    )

    unrelated = credentials.CredentialManifest._parse(
        b'''version = 2

[credentials.unrelated]
kind = "password"
policy_revision = 1
secret_version = 1
origins = ["https://other.example"]

[[credentials.unrelated.steps]]
[[credentials.unrelated.steps.assignments]]
role = "current_password"
selector = "#other-password"
'''
    )._require("unrelated")
    manifest_entries = apple._load_manifest_entries(broker.manifest_path)
    manifest_entries["unrelated"] = unrelated
    apple._atomic_write(broker.manifest_path, apple._render_manifest(manifest_entries))
    before = broker.imported()["entries"]
    assert isinstance(before, list) and isinstance(before[0], dict)
    jobs.clear()

    result = broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#current",
        password_selector="#password",
        totp_selector=None,
        canonical_www=True,
        rebind=True,
    )

    assert result == {"state": "bound", "totp_bound": False}
    assert len(jobs) == 1
    assert jobs[0]["origins"] == ["https://www.example.com"]
    active = jobs[0]["active"]
    assert isinstance(active, list)
    assert [item["kind"] for item in active if isinstance(item, dict)] == ["login_bundle"]
    manifest = credentials.CredentialManifest._parse(broker.manifest_path.read_bytes())
    login = manifest._require(ref)
    assert login.origins == ("https://www.example.com",)
    assert login.steps[0].assignments[0].selector == "#current"
    assert manifest._require("unrelated") == unrelated
    assert broker.imported()["entries"] == before


def test_rebind_materializes_active_before_manifest_and_recovers_after_write_failure(
    tmp_path: Path,
) -> None:
    events: list[str] = []

    def bind_job(_job: dict[str, object]) -> bool:
        events.append("active")
        return True

    class Writer:
        fail_manifest = False

        def __call__(self, location: Path, data: bytes) -> None:
            if location == broker.manifest_path:
                events.append("manifest")
                if self.fail_manifest:
                    raise credentials.CredentialError(credentials._Code.APPLE_BIND_FAILED)
            else:
                events.append("catalog")
            apple._atomic_write(location, data)

    writer = Writer()
    broker = _broker(tmp_path, bind_job=bind_job, writer=writer)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row()]))
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)
    ref = str(entries[0]["ref"])
    broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#first",
        password_selector="#password",
        totp_selector=None,
    )
    before_manifest = broker.manifest_path.read_bytes()
    before_catalog = broker.imported()["entries"]
    events.clear()
    writer.fail_manifest = True

    with pytest.raises(credentials.CredentialError) as failed:
        broker.bind_browser(
            ref,
            space_id=1,
            space_name="task",
            tab_id="tab",
            username_selector="#current",
            password_selector="#password",
            totp_selector=None,
            rebind=True,
        )

    assert failed.value.code == "credential.apple_bind_failed"
    assert events == ["active", "manifest"]
    assert broker.manifest_path.read_bytes() == before_manifest
    assert broker.imported()["entries"] == before_catalog

    writer.fail_manifest = False
    result = broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#current",
        password_selector="#password",
        totp_selector=None,
        rebind=True,
    )

    assert result == {"state": "bound", "totp_bound": False}
    assert events == ["active", "manifest", "active", "manifest"]
    manifest = credentials.CredentialManifest._parse(broker.manifest_path.read_bytes())
    assert manifest._require(ref).steps[0].assignments[0].selector == "#current"


def test_rebind_preserves_staged_and_totp_boundaries(tmp_path: Path) -> None:
    jobs: list[dict[str, object]] = []
    seed = base64.b32encode(b"synthetic-key").decode("ascii")

    def bind_job(job: dict[str, object]) -> bool:
        jobs.append(job)
        return True

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(
        _csv(
            tmp_path / "export.csv",
            [_row(otpauth=f"otpauth://totp/example?secret={seed}")],
        )
    )
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)
    ref = str(entries[0]["ref"])
    broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#first",
        password_selector="#password",
        totp_selector=None,
        staged=True,
    )
    jobs.clear()

    broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#current",
        password_selector="#password",
        totp_selector=None,
        staged=True,
        rebind=True,
    )

    assert jobs[0]["staged"] is True
    assert jobs[0]["assignments"] == [{"role": "username", "selector": "#current"}]
    manifest = credentials.CredentialManifest._parse(broker.manifest_path.read_bytes())
    assert [assignment.role for step in manifest._require(ref).steps for assignment in step.assignments] == [
        "username",
        "current_password",
    ]

    with pytest.raises(credentials.CredentialError) as staged_totp:
        broker.bind_browser(
            ref,
            space_id=1,
            space_name="task",
            tab_id="tab",
            username_selector="#current",
            password_selector="#password",
            totp_selector="#totp",
            staged=True,
            rebind=True,
        )
    assert staged_totp.value.code == "credential.apple_unbindable"
    assert len(jobs) == 1


def test_rebind_leaves_an_unrequested_totp_policy_untouched(tmp_path: Path) -> None:
    jobs: list[dict[str, object]] = []
    seed = base64.b32encode(b"synthetic-key").decode("ascii")

    def bind_job(job: dict[str, object]) -> bool:
        jobs.append(job)
        return True

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(
        _csv(
            tmp_path / "export.csv",
            [_row(otpauth=f"otpauth://totp/example?secret={seed}")],
        )
    )
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)
    ref = str(entries[0]["ref"])
    broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#first",
        password_selector="#password",
        totp_selector="#first-totp",
    )
    original = credentials.CredentialManifest._parse(broker.manifest_path.read_bytes())
    original_totp = original._require(f"{ref}.totp")
    jobs.clear()

    broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#current",
        password_selector="#password",
        totp_selector=None,
        rebind=True,
    )

    active = jobs[0]["active"]
    assert isinstance(active, list)
    assert [item["kind"] for item in active if isinstance(item, dict)] == ["login_bundle"]
    refreshed = credentials.CredentialManifest._parse(broker.manifest_path.read_bytes())
    assert refreshed._require(f"{ref}.totp") == original_totp


def test_staged_bind_publishes_two_steps_after_username_only_proof(tmp_path: Path) -> None:
    jobs: list[dict[str, object]] = []

    def bind_job(job: dict[str, object]) -> bool:
        jobs.append(job)
        return True

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row()]))
    before = broker.imported()["entries"]
    assert isinstance(before, list) and isinstance(before[0], dict)
    ref = str(before[0]["ref"])
    catalog_origins = before[0]["origins"]

    result = broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#username",
        password_selector="#password",
        totp_selector=None,
        staged=True,
    )

    assert result == {"state": "bound", "totp_bound": False}
    assert len(jobs) == 1
    assert jobs[0]["staged"] is True
    assert jobs[0]["assignments"] == [{"role": "username", "selector": "#username"}]
    assert jobs[0]["origins"] == catalog_origins
    manifest = credentials.CredentialManifest._parse(broker.manifest_path.read_bytes())
    login = manifest._require(ref)
    assert [[assignment.role for assignment in step.assignments] for step in login.steps] == [
        ["username"],
        ["current_password"],
    ]
    assert login.origins == tuple(catalog_origins)
    after = broker.imported()["entries"]
    assert isinstance(after, list) and isinstance(after[0], dict)
    assert after[0]["origins"] == catalog_origins


def test_staged_bind_failure_does_not_publish_manifest_or_catalog_state(tmp_path: Path) -> None:
    attempts: list[dict[str, object]] = []

    def bind_job(job: dict[str, object]) -> bool:
        attempts.append(job)
        return False

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row()]))
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)

    with pytest.raises(credentials.CredentialError) as raised:
        broker.bind_browser(
            str(entries[0]["ref"]),
            space_id=1,
            space_name="task",
            tab_id="tab",
            username_selector="#username",
            password_selector="#password",
            totp_selector=None,
            staged=True,
        )

    assert raised.value.code == "credential.apple_bind_failed"
    assert len(attempts) == 1
    assert attempts[0]["assignments"] == [{"role": "username", "selector": "#username"}]
    assert not broker.manifest_path.exists()
    listed = broker.imported()["entries"]
    assert isinstance(listed, list) and isinstance(listed[0], dict)
    assert listed[0]["state"] == "imported"

def test_username_match_env_is_worker_bound_before_publish(tmp_path: Path) -> None:
    attempts: list[dict[str, object]] = []

    def bind_job(job: dict[str, object]) -> bool:
        attempts.append(job)
        return False

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row()]))
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)
    before = entries.copy()

    with pytest.raises(credentials.CredentialError) as raised:
        broker.bind_browser(
            str(entries[0]["ref"]),
            space_id=1,
            space_name="task",
            tab_id="tab",
            username_selector="#username",
            password_selector="#password",
            totp_selector=None,
            staged=True,
            match_username_env=_MATCH_ENV,
        )

    assert raised.value.code == "credential.apple_bind_failed"
    assert attempts[0]["match_username_env"] == _MATCH_ENV
    assert not broker.manifest_path.exists()
    assert broker.imported()["entries"] == before


def test_invalid_username_match_env_refuses_before_worker_access(tmp_path: Path) -> None:
    attempts: list[dict[str, object]] = []
    broker = _broker(tmp_path, bind_job=lambda job: attempts.append(job) is None)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row()]))
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)

    with pytest.raises(credentials.CredentialError) as raised:
        broker.bind_browser(
            str(entries[0]["ref"]),
            space_id=1,
            space_name="task",
            tab_id="tab",
            username_selector="#username",
            password_selector="#password",
            totp_selector=None,
            staged=True,
            match_username_env="invalid",
        )

    assert raised.value.code == "credential.apple_bind_failed"
    assert attempts == []

def test_legacy_v1_manifest_is_never_overwritten(tmp_path: Path) -> None:
    attempted: list[dict[str, object]] = []

    def bind_job(job: dict[str, object]) -> bool:
        attempted.append(job)
        return True

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row()]))
    original = b'''version = 1

[credentials.legacy]
kind = "password"
origins = ["https://example.com"]
field = "#password"
'''
    broker.manifest_path.write_bytes(original)
    broker.manifest_path.chmod(0o600)
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)

    with pytest.raises(credentials.CredentialError) as raised:
        broker.bind_browser(
            str(entries[0]["ref"]),
            space_id=1,
            space_name="task",
            tab_id="tab",
            username_selector="#username",
            password_selector="#password",
            totp_selector=None,
        )

    assert raised.value.code == "credential.migration_required"
    assert broker.manifest_path.read_bytes() == original
    assert attempted == []


def test_import_failure_and_cli_status_never_print_source_values(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    broker = _broker(tmp_path)
    marker = "x" * 41
    invalid = _csv(tmp_path / "invalid.csv", [_row(title=marker, url="ftp://example.com")])
    with pytest.raises(credentials.CredentialError) as raised:
        broker.import_csv(invalid)
    assert marker not in str(raised.value)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    class FakeApplePasswords:
        def import_csv(self, location: str) -> dict[str, object]:
            assert location == "/private/export.csv"
            return {"state": "imported", "count": 1, "with_origin": 1, "without_origin": 0, "with_totp": 0}

    args = cli._build_parser().parse_args(["credential", "import-apple", "--csv", "/private/export.csv"])
    command = cli._CredentialCli(
        credentials=object(),
        spawner=object(),
        secrets=object(),
        apple_passwords=FakeApplePasswords,
    )
    assert command.run(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "imported"
    assert marker not in json.dumps(payload)


def test_import_normalizes_http_default_origin_port_but_refuses_binding(tmp_path: Path) -> None:
    attempted: list[dict[str, object]] = []

    def bind_job(job: dict[str, object]) -> bool:
        attempted.append(job)
        return True

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row(url="http://example.com:80/login")]))

    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)
    assert entries[0]["origins"] == ["http://example.com"]
    ref = str(entries[0]["ref"])
    with pytest.raises(credentials.CredentialError) as raised:
        broker.bind_browser(
            ref,
            space_id=1,
            space_name="task",
            tab_id="tab",
            username_selector="#username",
            password_selector="#password",
            totp_selector=None,
        )
    assert raised.value.code == "credential.apple_unbindable"
    assert attempted == []
    assert not broker.manifest_path.exists()
@pytest.mark.parametrize(
    ("url", "active_origin"),
    [
        ("https://example.com/login", "https://www.example.com"),
        ("https://example.com:8443/login", "https://www.example.com:8443"),
        ("https://login.example.com/login", "https://www.login.example.com"),
    ],
)
def test_canonical_www_binds_only_the_exact_live_origin(
    tmp_path: Path,
    url: str,
    active_origin: str,
) -> None:
    jobs: list[dict[str, object]] = []

    def bind_job(job: dict[str, object]) -> bool:
        jobs.append(job)
        return True

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row(url=url)]))
    before = broker.imported()["entries"]
    assert isinstance(before, list) and isinstance(before[0], dict)
    ref = str(before[0]["ref"])
    catalog_origins = before[0]["origins"]

    result = broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#username",
        password_selector="#password",
        totp_selector=None,
        canonical_www=True,
    )

    assert result == {"state": "bound", "totp_bound": False}
    assert jobs[0]["origins"] == [active_origin]
    manifest = credentials.CredentialManifest._parse(broker.manifest_path.read_bytes())
    assert manifest._require(ref).origins == (active_origin,)
    after = broker.imported()["entries"]
    assert isinstance(after, list) and isinstance(after[0], dict)
    assert after[0]["origins"] == catalog_origins


@pytest.mark.parametrize(
    "origin",
    [
        "http://example.com",
        "https://www.example.com",
        "https://example.com:443",
        "https://example.com/login",
        "https://example.com?next=login",
        "https://www.login.example.com",
    ],
)
def test_canonical_www_refuses_every_nonexact_origin_change(origin: str) -> None:
    item = apple.ImportedCredential(
        ref="apple-" + "a" * 40,
        title="Example",
        origins=(origin,),
        source_row=1,
        source_shard=0,
        has_totp=False,
        has_notes=False,
        state="imported",
    )

    with pytest.raises(credentials.CredentialError) as raised:
        apple._binding_origins(item, canonical_www=True)

    assert raised.value.code == "credential.apple_unbindable"

def test_canonical_www_refuses_an_already_www_catalog_origin_before_worker_access(
    tmp_path: Path,
) -> None:
    attempts: list[dict[str, object]] = []

    def bind_job(job: dict[str, object]) -> bool:
        attempts.append(job)
        return True

    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(_csv(tmp_path / "export.csv", [_row(url="https://www.example.com/login")]))
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)

    with pytest.raises(credentials.CredentialError) as raised:
        broker.bind_browser(
            str(entries[0]["ref"]),
            space_id=1,
            space_name="task",
            tab_id="tab",
            username_selector="#username",
            password_selector="#password",
            totp_selector=None,
            canonical_www=True,
        )

    assert raised.value.code == "credential.apple_unbindable"
    assert attempts == []
    assert not broker.manifest_path.exists()

def test_bind_with_totp_selector_creates_separate_active_totp_ref(tmp_path: Path) -> None:
    jobs: list[dict[str, object]] = []

    def bind_job(job: dict[str, object]) -> bool:
        jobs.append(job)
        return True

    seed = base64.b32encode(b"synthetic-key").decode("ascii")
    broker = _broker(tmp_path, bind_job=bind_job)
    broker.import_csv(
        _csv(
            tmp_path / "export.csv",
            [_row(otpauth=f"otpauth://totp/example?secret={seed}")],
        )
    )
    entries = broker.imported()["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)
    ref = str(entries[0]["ref"])

    result = broker.bind_browser(
        ref,
        space_id=1,
        space_name="task",
        tab_id="tab",
        username_selector="#username",
        password_selector="#password",
        totp_selector="#totp",
    )

    assert result == {"state": "bound", "totp_bound": True}
    assert len(jobs) == 1
    active = jobs[0]["active"]
    assert isinstance(active, list)
    assert {item["kind"] for item in active if isinstance(item, dict)} == {"login_bundle", "totp"}
    manifest = credentials.CredentialManifest._parse(broker.manifest_path.read_bytes())
    assert manifest.refs == (ref, f"{ref}.totp")
    assert jobs[0]["staged"] is False
    assert jobs[0]["assignments"] == [
        {"role": "username", "selector": "#username"},
        {"role": "current_password", "selector": "#password"},
        {"role": "totp", "selector": "#totp"},
    ]
    assert len(manifest._require(ref).steps) == 1
def test_postreplace_catalog_sync_failure_keeps_source_batch_for_retry(tmp_path: Path) -> None:
    batch, batches = _batch_recorder()

    def publish_without_sync(location: Path, staged: Path) -> bool:
        staged.replace(location)
        return False

    broker = _broker(tmp_path, batch=batch, publisher=publish_without_sync)
    location = _csv(tmp_path / "export.csv", [_row()])

    status = broker.import_csv(location)
    retry = broker.import_csv(location)

    assert status["state"] == "imported_unconfirmed"
    assert broker.catalog_path.exists()
    assert retry["state"] == "already_imported"
    assert len(batches) == 1
def test_refs_depend_only_on_published_catalog_fields(tmp_path: Path) -> None:
    baseline = _csv(tmp_path / "baseline.csv", [_row()])
    private_variant = _csv(
        tmp_path / "private-variant.csv",
        [_row(username="other@example.com", password="q" * 19, notes="other", otpauth="otpauth://totp/example?secret=JBSWY3DPEHPK3PXP")],
    )
    different_origin = _csv(tmp_path / "different-origin.csv", [_row(url="https://other.example/login")])
    different_row = _csv(tmp_path / "different-row.csv", [_row(title="filler"), _row()])

    baseline_ref = apple._read_csv(baseline)[0].ref
    assert apple._read_csv(private_variant)[0].ref == baseline_ref
    assert apple._read_csv(different_origin)[0].ref != baseline_ref
    assert apple._read_csv(different_row)[1].ref != baseline_ref


def test_existing_credential_policy_remains_https_only() -> None:
    raw = b"\n".join(
        [
            b"version = 2",
            b"",
            b"[credentials.login]",
            b'kind = "password"',
            b"policy_revision = 1",
            b"secret_version = 1",
            b'origins = ["http://example.com"]',
            b"",
            b"[[credentials.login.steps]]",
            b"[[credentials.login.steps.assignments]]",
            b'role = "current_password"',
            b'selector = "#password"',
            b"",
        ]
    )
    with pytest.raises(credentials.CredentialError) as raised:
        credentials.CredentialManifest._parse(raw)
    assert raised.value.code == "credential.manifest_invalid"
def test_import_preserves_quoted_multiline_notes_in_source_bundle(tmp_path: Path) -> None:
    batch, batches = _batch_recorder()
    notes = "first line\r\nsecond line"
    broker = _broker(tmp_path, batch=batch)
    broker.import_csv(_csv(tmp_path / "notes.csv", [_row(notes=notes)]))

    set_values = batches[0]["set"]
    assert isinstance(set_values, dict)
    source = _decode_source(str(next(iter(set_values.values()))))
    assert source["entries"][0]["notes"] == notes


@pytest.mark.parametrize("notes", ["bad\x00note", "bad\x0bnote"])
def test_import_rejects_nonnewline_note_controls(tmp_path: Path, notes: str) -> None:
    broker = _broker(tmp_path)
    with pytest.raises(credentials.CredentialError) as raised:
        broker.import_csv(_csv(tmp_path / "bad-notes.csv", [_row(notes=notes)]))
    assert raised.value.code == "credential.apple_import_invalid"
def test_import_batch_uses_long_timeout_while_bind_timeout_stays_short() -> None:
    timeouts: list[float] = []

    def run(
        command: list[str],
        *,
        job: bytearray,
        timeout: float,
        environment: Mapping[str, str],
    ) -> int:
        assert command == [credentials._MEM_SECRET, "batch"]
        assert job == bytearray(b"{}")
        assert environment == {}
        timeouts.append(timeout)
        return 0

    assert apple._run_batch(bytearray(b"{}"), _environment={}, _run=run)
    assert timeouts == [300.0]
    assert apple._VAULT_TIMEOUT_SECONDS == 45.0
def test_import_splits_sources_at_32_rows_and_batches_469_rows(tmp_path: Path) -> None:
    batch, batches = _batch_recorder()
    broker = _broker(tmp_path, batch=batch)
    rows = [_row(title=f"Account {index}") for index in range(33)]
    broker.import_csv(_csv(tmp_path / "split.csv", rows))
    assert len(batches[0]["set"]) == 2
    entries = broker.imported()["entries"]
    assert [entry["source_shard"] for entry in entries if isinstance(entry, dict)].count(0) == 32
    assert [entry["source_shard"] for entry in entries if isinstance(entry, dict)].count(1) == 1

    batch_469, batches_469 = _batch_recorder()
    (tmp_path / "many").mkdir()
    broker_469 = _broker(tmp_path / "many", batch=batch_469)
    many = [_row(title=f"Many {index}") for index in range(469)]
    broker_469.import_csv(_csv(tmp_path / "many.csv", many))
    assert len(batches_469[0]["set"]) == 15
