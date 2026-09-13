"""Versioned credential policy and the broker that launches one isolated fill.

This module never reads a credential value. It validates the fixed owner-only
manifest, binds each ref to a policy digest and one stable per-ref vault name,
and sends a closed job-v3 object to the isolated worker through stdin.

Manifest version 2 supports password, TOTP, login-bundle, and routine Gmail or
Messages login-code entries. Policy and secret revisions are positive and part of the
digest. Enrollment replaces one closed vault bundle under an owner-only lock.
A later step in a multi-step login must present the opaque bundle-revision token
returned by the first step.

A browser target is the exact existing Ego space ID, opaque corroborating name,
and tab ID. The broker does not create, claim, lease, hand off, rename, or close
browser state. It creates one private result file, launches mem-secret and the
worker under a reconstructed environment, and reports only a fixed error code,
operation ID, and `acted = no | yes | unknown` for fill attempts.

Runtime accepts only manifest v2. The separate migration planner reads trusted
v1 policy and returns v2 TOML without changing the manifest, vault, provider, or
browser. Removing a manifest entry does not delete its stable vault record;
call the explicit revoke command before removing a ref.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import hmac
import json
import os
import pwd
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar, Literal, NoReturn, Protocol

from .errors import MacOSError

__all__ = [
    "DEFAULT_CREDENTIAL_MANIFEST",
    "CredentialBroker",
    "CredentialEnrollment",
    "CredentialError",
    "CredentialManifest",
    "CredentialMigrationPlan",
    "CredentialReceipt",
    "CredentialTarget",
]

#: This account's home directory, straight from the password database.
#: `Path.home()` and `expanduser` consult `HOME` first, so an inherited
#: or rewritten environment could otherwise move both the policy file
#: below and the vault binary this module launches.
_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)

#: The only manifest this release reads. Nothing takes a path argument,
#: so this is the whole answer to "which policy is in force".
DEFAULT_CREDENTIAL_MANIFEST = _HOME / ".config" / "macos-harness" / "credentials.toml"
_STATE_PATH = _HOME / ".config" / "macos-harness" / "credential-state.json"
_STATE_LOCK_PATH = _HOME / ".config" / "macos-harness" / "credential-state.lock"
_STATE_VERSION = 1
_STATE_MAX_BYTES = 64 * 1024
_STATE_MAX_REFS = 4096

#: The manifest is opened without following a final symlink, and without
#: blocking on a fifo standing in for it -- `_require_trusted` then
#: refuses anything that is not a plain private file of this user's.
_MANIFEST_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_MANIFEST_MODE = 0o600
_FOREIGN_WRITE = stat.S_IWGRP | stat.S_IWOTH

#: Runtime policy, worker job, target, result, and vault formats are strict.
#: Older policy is inspectable only through the migration planner.
_MANIFEST_VERSION = 2
_JOB_VERSION = 3
_TARGET_VERSION = 1
_RESULT_VERSION = 1
_VAULT_BUNDLE_VERSION = 1
_VALUES_VERSION = 1

#: Both halves of the fill command are absolute and resolved, and the
#: interpreter is isolated (`-I` implies `-E` and `-s`, and keeps the
#: script's own directory off `sys.path`): once mem-secret has injected a
#: value into that child, no caller-controlled `PATH`, `PYTHONPATH`, or
#: working directory gets a say in what runs there.
_MEM_SECRET = str(_HOME / ".local" / "bin" / "mem-secret")
_BREW_BIN_DIRECTORIES = (Path("/opt/homebrew/bin"), Path("/usr/local/bin"))
_WORKER = (
    sys.executable,
    "-I",
    str(Path(__file__).with_name("_credential_worker.py").resolve()),
)

#: The whole environment a fill runs in, built here rather than
#: inherited.
#:
#: `-I` and absolute paths settle what *this* process's child executes,
#: but they say nothing about what the pinned helpers below it resolve,
#: and both of them read the environment to decide:
#:
#: * ``mem-secret`` takes its vault root from ``ENGRAM_ROOT``, falling
#:   back to ``$HOME/memory``, and its vault directory from
#:   ``ENGRAM_SECRETS_DIR``. An inherited value for either points the
#:   vault at a store somebody else wrote, so what mem-secret injects
#:   under this entry's derived name is a value nobody enrolled -- and
#:   the fill types it into a real login form.
#: * the pinned ``ego-browser`` wrapper resolves the real CLI under
#:   ``$HOME`` (measured: ``HOME=/tmp/attacker`` makes it look for
#:   ``/tmp/attacker/.local/share/ego/...``). Under a writable ``HOME``
#:   that is an attacker-chosen program being handed the path of the FIFO
#:   the value is about to cross.
#: * ``SOPS_AGE_KEY*`` short-circuits mem-secret's own key discovery, and
#:   ``GOOGLE_WORKSPACE_CLI_CREDENTIALS_FILE`` points ``gws`` at an
#:   arbitrary OAuth identity -- which would be reading one-time codes
#:   out of somebody else's mailbox.
#:
#: So the child gets a reconstructed environment of reviewed variables
#: only: this uid's real home from the password database, a fixed PATH
#: containing just the directories the pinned helpers live in, and a
#: UTF-8 locale so text handling does not depend on the caller's. An
#: allowlist rather than a denylist, because the next variable one of
#: these helpers learns to read will not be in any denylist written
#: today. A Gmail entry whose ``gws`` credentials are reachable only
#: through an environment pointer has to be configured on disk instead;
#: that is the cost of not letting a caller choose the identity a
#: one-time code is read under.
_CHILD_ENV: Mapping[str, str] = MappingProxyType(
    {
        "HOME": str(_HOME),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
    }
)
#: One stable per-ref vault name. The encrypted record itself binds policy,
#: revisions, kind, and values, so a reverted manifest cannot recover an old key.
_ENV_PREFIX = "MACOS_HARNESS_CRED_"
_ENV_DIGEST_LENGTH = 32

_VAULT_TIMEOUT_SECONDS = 45.0
_GMAIL_TIMEOUT_SECONDS = 120.0
_MESSAGES_TIMEOUT_SECONDS = _GMAIL_TIMEOUT_SECONDS
_REAP_TIMEOUT_SECONDS = 2.0
_TERMINATION_GRACE_SECONDS = 0.5

_MAX_SELECTOR = 256
_MAX_STEPS = 2
_MAX_ASSIGNMENTS = 4
_MAX_SPACE_NAME = 128
_MAX_TAB_ID = 128
_MAX_ORIGIN = 255
_MAX_EMAIL = 254
_MAX_HANDLE = 254
_MAX_PATTERN = 512
_MIN_MAX_AGE_SECONDS = 1
_MAX_MAX_AGE_SECONDS = 3600
_MAX_REVISION = 2_147_483_647

_MAX_JS_SAFE_INTEGER = 9_007_199_254_740_991
_REF_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_VAULT_ENV_NAME = re.compile(r"MACOS_HARNESS_CRED_[0-9A-F]{32}")
_POLICY_DIGEST = re.compile(r"[0-9a-f]{64}")
_EMAIL_ADDRESS = re.compile(
    r"[A-Za-z0-9._%+-]{1,64}@[a-z0-9][a-z0-9.-]{0,251}\.[a-z]{2,24}"
)
_ORIGIN = re.compile(
    r"https://"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
    r"(?::(?P<port>[0-9]{1,5}))?"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
def _is_exact_version(value: object, expected: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == expected
_OPERATION_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
_QUANTIFIED_GROUP = re.compile(r"\([^()]*[*+?|][^()]*\)\s*[*+{]")
_BACKREFERENCE = re.compile(r"\\[1-9]|\(\?P=")

_DOCUMENT_KEYS = frozenset({"version", "credentials"})
_COMMON_KEYS = frozenset(
    {"kind", "policy_revision", "secret_version", "origins", "steps"}
)
_STEP_KEYS = frozenset({"assignments"})
_ASSIGNMENT_KEYS = frozenset({"role", "selector"})
_KIND_KEYS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "password": frozenset(),
        "totp": frozenset(),
        "login_bundle": frozenset(),
        "gmail_login_otp": frozenset(
            {
                "mailbox",
                "sender",
                "subject_regex",
                "body_regex",
                "max_age_seconds",
                "profile",
            }
        ),
        "messages_login_otp": frozenset(
            {"handle", "service", "body_regex", "max_age_seconds"}
        ),
    }
)

_Kind = Literal[
    "password", "totp", "login_bundle", "gmail_login_otp", "messages_login_otp"
]
_Role = Literal["username", "current_password", "totp", "login_otp"]
_Provider = Literal["mem-secret", "gmail", "messages"]
_GwsProfile = Literal["personal", "ucdavis"]
_MessagesService = Literal["SMS", "iMessage"]
_GWS_PROFILES = frozenset({"personal", "ucdavis"})
_MESSAGES_SERVICES = frozenset({"SMS", "iMessage"})
_PROVIDERS = frozenset({"mem-secret", "gmail", "messages"})
_KIND_ROLE: Mapping[_Kind, frozenset[_Role]] = MappingProxyType(
    {
        "password": frozenset({"current_password"}),
        "totp": frozenset({"totp"}),
        "login_bundle": frozenset({"username", "current_password"}),
        "gmail_login_otp": frozenset({"login_otp"}),
        "messages_login_otp": frozenset({"login_otp"}),
    }
)


class _Code(StrEnum):
    MANIFEST_MISSING = "credential.manifest_missing"
    MANIFEST_UNTRUSTED = "credential.manifest_untrusted"
    MANIFEST_UNREADABLE = "credential.manifest_unreadable"
    MANIFEST_INVALID = "credential.manifest_invalid"
    MIGRATION_REQUIRED = "credential.migration_required"
    REF_INVALID = "credential.ref_invalid"
    REF_UNKNOWN = "credential.ref_unknown"
    TARGET_INVALID = "credential.target_invalid"
    REVISION_CHANGED = "credential.revision_changed"
    WORKER_UNAVAILABLE = "credential.worker_unavailable"
    FILL_FAILED = "credential.fill_failed"
    FILL_BAD_JOB = "credential.fill_failed/bad_job"
    FILL_NOT_AUTHORIZED = "credential.fill_failed/not_authorized"
    FILL_SECRET_MISSING = "credential.fill_failed/secret_missing"
    FILL_OTP_FETCH = "credential.fill_failed/otp_fetch"
    FILL_GMAIL_UNAVAILABLE = "credential.fill_failed/gmail_unavailable"
    FILL_MESSAGES_UNAVAILABLE = "credential.fill_failed/messages_unavailable"
    FILL_SINK = "credential.fill_failed/sink"
    FILL_LOCATE_SPACE = "credential.fill_failed/locate_space"
    FILL_ORIGIN = "credential.fill_failed/origin"
    FILL_LOCATE_FIELD = "credential.fill_failed/locate_field"
    FILL_FOCUS = "credential.fill_failed/focus"
    FILL_TYPE_VERIFY = "credential.fill_failed/type_verify"
    FILL_TIMEOUT_STAGE = "credential.fill_failed/timeout_stage"
    FILL_DIALOG_BLOCKED = "credential.fill_failed/dialog_blocked"
    HANDOFF_PASSKEY = "credential.handoff_required/passkey"
    APPLE_IMPORT_INVALID = "credential.apple_import_invalid"
    APPLE_IMPORT_EXISTS = "credential.apple_import_exists"
    APPLE_IMPORT_FAILED = "credential.apple_import_failed"
    APPLE_CATALOG_INVALID = "credential.apple_catalog_invalid"
    APPLE_CATALOG_UNTRUSTED = "credential.apple_catalog_untrusted"
    APPLE_BIND_FAILED = "credential.apple_bind_failed"
    APPLE_UNBINDABLE = "credential.apple_unbindable"
    UNSUPPORTED_SINK = "credential.unsupported_sink"
    TIMEOUT = "credential.timeout"
    UNAVAILABLE = "credential.unavailable"


_MESSAGES: Mapping[str, str] = MappingProxyType(
    {
        _Code.MANIFEST_MISSING: "No credential manifest is configured",
        _Code.MANIFEST_UNTRUSTED: "The credential manifest is not private to this user",
        _Code.MANIFEST_UNREADABLE: "The credential manifest cannot be read",
        _Code.MANIFEST_INVALID: "The credential manifest is not valid",
        _Code.MIGRATION_REQUIRED: "Credential manifest version 1 requires credential migration-plan and re-enrollment",
        _Code.REF_INVALID: "The credential ref is malformed",
        _Code.REF_UNKNOWN: "No credential is configured for that ref",
        _Code.TARGET_INVALID: "The fill target is malformed",
        _Code.REVISION_CHANGED: "The credential bundle revision changed between login steps",
        _Code.WORKER_UNAVAILABLE: "The credential worker could not be started",
        _Code.FILL_FAILED: "The credential fill did not complete",
        _Code.FILL_BAD_JOB: "The credential fill did not complete: the worker refused the job",
        _Code.FILL_NOT_AUTHORIZED: "The credential fill did not complete: this policy revision is not enrolled",
        _Code.FILL_SECRET_MISSING: "The credential fill did not complete: the vault holds no current value",
        _Code.FILL_OTP_FETCH: "The credential fill did not complete: no one-time code could be obtained",
        _Code.FILL_GMAIL_UNAVAILABLE: "The credential fill did not complete: the approved Gmail login-code source was unavailable",
        _Code.FILL_MESSAGES_UNAVAILABLE: "The credential fill did not complete: the approved Messages login-code source was unavailable",
        _Code.FILL_SINK: "The credential fill did not complete: the browser sink could not be run",
        _Code.FILL_LOCATE_SPACE: "The credential fill did not complete: the exact browser target was refused",
        _Code.FILL_ORIGIN: "The credential fill did not complete: the page is not an allowed origin",
        _Code.FILL_LOCATE_FIELD: "The credential fill did not complete: a configured field was not found exactly once",
        _Code.FILL_FOCUS: "The credential fill did not complete: a configured field could not be focused and cleared",
        _Code.FILL_TYPE_VERIFY: "The credential fill did not complete: the field did not hold what was typed",
        _Code.FILL_TIMEOUT_STAGE: "The credential fill did not complete: one browser stage exceeded its bound",
        _Code.FILL_DIALOG_BLOCKED: "The credential fill did not complete: a dialog is blocking the page and a human must answer it",
        _Code.HANDOFF_PASSKEY: "That field expects a passkey or platform authenticator, which only the human at this Mac can satisfy",
        _Code.APPLE_IMPORT_INVALID: "The Apple Passwords export is not valid for import",
        _Code.APPLE_IMPORT_EXISTS: "A different Apple Passwords import is already present",
        _Code.APPLE_IMPORT_FAILED: "The Apple Passwords import could not be stored",
        _Code.APPLE_CATALOG_INVALID: "The Apple Passwords import catalog is not valid",
        _Code.APPLE_CATALOG_UNTRUSTED: "The Apple Passwords import catalog is not private to this user",
        _Code.APPLE_BIND_FAILED: "The Apple Passwords credential could not be bound",
        _Code.APPLE_UNBINDABLE: "This Apple Passwords entry cannot be bound to a browser form",
        _Code.UNSUPPORTED_SINK: (
            "macOS Harness does not fill credentials. Use Aside Apple Passwords for web "
            "pages, system AutoFill for native apps, or hand presence-gated steps to the human"
        ),
        _Code.TIMEOUT: "The credential fill exceeded its time bound",
        _Code.UNAVAILABLE: "The credential broker is unavailable",
    }
)

_STAGE_CODES: Mapping[str, _Code] = MappingProxyType(
    {
        "bad_job": _Code.FILL_BAD_JOB,
        "not_authorized": _Code.FILL_NOT_AUTHORIZED,
        "secret_missing": _Code.FILL_SECRET_MISSING,
        "bad_totp_secret": _Code.FILL_OTP_FETCH,
        "unbounded_match": _Code.FILL_OTP_FETCH,
        "gmail_unavailable": _Code.FILL_GMAIL_UNAVAILABLE,
        "messages_unavailable": _Code.FILL_MESSAGES_UNAVAILABLE,
        "sink_failed": _Code.FILL_SINK,
        "sink_unavailable": _Code.FILL_SINK,
        "locate_space": _Code.FILL_LOCATE_SPACE,
        "origin": _Code.FILL_ORIGIN,
        "locate_field": _Code.FILL_LOCATE_FIELD,
        "focus": _Code.FILL_FOCUS,
        "type_verify": _Code.FILL_TYPE_VERIFY,
        "timeout_stage": _Code.FILL_TIMEOUT_STAGE,
        "dialog_blocked": _Code.FILL_DIALOG_BLOCKED,
        "handoff_passkey": _Code.HANDOFF_PASSKEY,
    }
)
_RESULT_NAME = "result"
_MAX_RESULT_BYTES = 512
_Acted = Literal["no", "yes", "unknown"]


class CredentialError(MacOSError):
    """A redacted failure with retry-safety state for one fill attempt."""

    def __init__(
        self,
        code: str = _Code.UNAVAILABLE,
        *,
        operation_id: str | None = None,
        acted: _Acted = "unknown",
    ) -> None:
        fixed = code if isinstance(code, str) and code in _MESSAGES else _Code.UNAVAILABLE.value
        if operation_id is not None and _OPERATION_ID.fullmatch(operation_id) is None:
            operation_id = None
        if acted not in {"no", "yes", "unknown"}:
            acted = "unknown"
        self.operation_id = operation_id
        self.acted: _Acted = acted
        super().__init__(_MESSAGES[fixed], code=fixed)

    def to_json(self) -> dict[str, str]:
        payload = {"state": "failed", "error": self.code}
        if self.operation_id is not None:
            payload["operation_id"] = self.operation_id
            payload["acted"] = self.acted
        return payload


@dataclass(frozen=True, slots=True)
class _StateSnapshot:
    token_key: bytes
    revocations: dict[str, tuple[int, int]]


class _CredentialStateProtocol(Protocol):
    def authorization(
        self,
        ref: str,
        policy_digest: str,
        policy_revision: int,
        secret_version: int,
    ) -> str: ...

    def require_enrollable(self, ref: str, policy_revision: int, secret_version: int) -> None: ...

    def revoke(self, ref: str, policy_revision: int, secret_version: int) -> None: ...


class _CredentialState:
    """Local authority for revocation floors and opaque receipt tokens."""

    __slots__ = ("_new_key", "_thread_lock", "lock_path", "path")

    def __init__(
        self,
        path: Path = _STATE_PATH,
        lock_path: Path = _STATE_LOCK_PATH,
        *,
        _new_key: Callable[[int], bytes] = secrets.token_bytes,
    ) -> None:
        self.path = path
        self.lock_path = lock_path
        self._new_key = _new_key
        self._thread_lock = threading.Lock()

    def authorization(
        self,
        ref: str,
        policy_digest: str,
        policy_revision: int,
        secret_version: int,
    ) -> str:
        with self._locked():
            snapshot, exists = self._read()
            self._require_newer(snapshot, ref, policy_revision, secret_version)
            if not exists:
                self._write(snapshot)
            material = b"credential-bundle-revision-v2\0" + bytes.fromhex(policy_digest)
            return hmac.new(snapshot.token_key, material, hashlib.sha256).hexdigest()

    def require_enrollable(self, ref: str, policy_revision: int, secret_version: int) -> None:
        with self._locked():
            snapshot, _ = self._read()
            self._require_newer(snapshot, ref, policy_revision, secret_version)

    def revoke(self, ref: str, policy_revision: int, secret_version: int) -> None:
        pair = (policy_revision, secret_version)
        with self._locked():
            snapshot, exists = self._read()
            current = snapshot.revocations.get(ref)
            if exists and current is not None and current >= pair:
                return
            snapshot.revocations[ref] = pair if current is None else max(current, pair)
            self._write(snapshot)

    @staticmethod
    def _require_newer(
        snapshot: _StateSnapshot,
        ref: str,
        policy_revision: int,
        secret_version: int,
    ) -> None:
        floor = snapshot.revocations.get(ref)
        if floor is not None and (policy_revision, secret_version) <= floor:
            raise CredentialError(_Code.FILL_NOT_AUTHORIZED)

    def _trusted_parent(self) -> None:
        try:
            info = self.path.parent.stat()
        except OSError:
            raise CredentialError(_Code.UNAVAILABLE) from None
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & _FOREIGN_WRITE
        ):
            raise CredentialError(_Code.UNAVAILABLE)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self._trusted_parent()
        with self._thread_lock:
            handle: int | None = None
            try:
                handle = os.open(
                    self.lock_path,
                    os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
                    0o600,
                )
                info = os.fstat(handle)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                ):
                    raise OSError("untrusted credential state lock")
                fcntl.flock(handle, fcntl.LOCK_EX)
            except BaseException as exc:
                if handle is not None:
                    os.close(handle)
                if isinstance(exc, OSError):
                    raise CredentialError(_Code.UNAVAILABLE) from None
                raise
            try:
                yield
            finally:
                try:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                finally:
                    os.close(handle)

    def _read(self) -> tuple[_StateSnapshot, bool]:
        try:
            handle = os.open(
                self.path,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            )
        except FileNotFoundError:
            return _StateSnapshot(self._new_key(32), {}), False
        except OSError:
            raise CredentialError(_Code.UNAVAILABLE) from None
        try:
            info = os.fstat(handle)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise CredentialError(_Code.UNAVAILABLE)
            with os.fdopen(handle, "rb", closefd=False) as stream:
                raw = stream.read(_STATE_MAX_BYTES + 1)
        finally:
            os.close(handle)
        if len(raw) > _STATE_MAX_BYTES:
            raise CredentialError(_Code.UNAVAILABLE)
        try:
            payload = json.loads(raw.decode("ascii"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise CredentialError(_Code.UNAVAILABLE) from None
        if not isinstance(payload, dict) or set(payload) != {"version", "token_key", "revocations"}:
            raise CredentialError(_Code.UNAVAILABLE)
        if not _is_exact_version(payload.get("version"), _STATE_VERSION):
            raise CredentialError(_Code.UNAVAILABLE)
        token_key = payload.get("token_key")
        revocations = payload.get("revocations")
        if (
            not isinstance(token_key, str)
            or _POLICY_DIGEST.fullmatch(token_key) is None
            or not isinstance(revocations, dict)
            or len(revocations) > _STATE_MAX_REFS
        ):
            raise CredentialError(_Code.UNAVAILABLE)
        parsed: dict[str, tuple[int, int]] = {}
        for ref, raw_pair in revocations.items():
            if (
                not isinstance(ref, str)
                or _REF_NAME.fullmatch(ref) is None
                or not isinstance(raw_pair, list)
                or len(raw_pair) != 2
                or any(isinstance(item, bool) or not isinstance(item, int) for item in raw_pair)
                or any(not 1 <= item <= _MAX_REVISION for item in raw_pair)
            ):
                raise CredentialError(_Code.UNAVAILABLE)
            parsed[ref] = (raw_pair[0], raw_pair[1])
        return _StateSnapshot(bytes.fromhex(token_key), parsed), True

    def _write(self, snapshot: _StateSnapshot) -> None:
        payload = json.dumps(
            {
                "version": _STATE_VERSION,
                "token_key": snapshot.token_key.hex(),
                "revocations": {
                    ref: list(pair) for ref, pair in sorted(snapshot.revocations.items())
                },
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
        temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        handle: int | None = None
        try:
            handle = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
                0o600,
            )
            view = memoryview(payload)
            while view:
                written = os.write(handle, view)
                view = view[written:]
            os.fsync(handle)
            os.close(handle)
            handle = None
            os.replace(temporary, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except BaseException as exc:
            if handle is not None:
                os.close(handle)
            try:
                os.unlink(temporary)
            except OSError:
                pass
            if isinstance(exc, OSError):
                raise CredentialError(_Code.UNAVAILABLE) from None
            raise


_STATE = _CredentialState()


@dataclass(frozen=True, slots=True, kw_only=True)
class CredentialTarget:
    """One exact existing Ego task space and browser tab."""

    space_id: int
    space_name: str
    tab_id: str
    version: Literal[1] = field(default=1, init=False)

    def __post_init__(self) -> None:
        if (
            isinstance(self.space_id, bool)
            or not isinstance(self.space_id, int)
            or not 1 <= self.space_id <= _MAX_JS_SAFE_INTEGER
        ):
            raise CredentialError(_Code.TARGET_INVALID)
        _require_opaque(self.space_name, limit=_MAX_SPACE_NAME, code=_Code.TARGET_INVALID)
        _require_opaque(self.tab_id, limit=_MAX_TAB_ID, code=_Code.TARGET_INVALID)
    def to_json(self) -> dict[str, str | int]:
        return {
            "version": self.version,
            "space_id": self.space_id,
            "space_name": self.space_name,
            "tab_id": self.tab_id,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class CredentialReceipt:
    """Versioned proof that one exact fill attempt requested insertion."""

    operation_id: str
    credential_ref: str
    provider: _Provider
    step: int
    bundle_revision: str
    schema_version: Literal[1] = field(default=1, init=False)
    sink: Literal["browser"] = field(default="browser", init=False)
    state: Literal["filled"] = field(default="filled", init=False)
    acted: Literal["yes"] = field(default="yes", init=False)

    def __post_init__(self) -> None:
        if _OPERATION_ID.fullmatch(self.operation_id) is None:
            raise ValueError("operation_id must be a canonical UUID4")
        if _REF_NAME.fullmatch(self.credential_ref) is None:
            raise ValueError("credential_ref must be a configured credential ref")
        if _POLICY_DIGEST.fullmatch(self.bundle_revision) is None:
            raise ValueError("bundle_revision must be an opaque SHA-256 token")
        if (
            self.provider not in _PROVIDERS
            or isinstance(self.step, bool)
            or not isinstance(self.step, int)
            or self.step <= 0
        ):
            raise ValueError("receipt fields are invalid")

    def to_json(self) -> dict[str, str | int]:
        return {
            "schema_version": self.schema_version,
            "operation_id": self.operation_id,
            "bundle_revision": self.bundle_revision,
            "state": self.state,
            "acted": self.acted,
            "credential_ref": self.credential_ref,
            "provider": self.provider,
            "sink": self.sink,
            "step": self.step,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class CredentialEnrollment:
    """The stable vault record one manifest revision must replace atomically."""

    credential_ref: str
    kind: _Kind
    env: str
    policy_digest: str
    policy_revision: int
    secret_version: int

    def __post_init__(self) -> None:
        if _REF_NAME.fullmatch(self.credential_ref) is None or self.kind not in _KIND_ROLE:
            raise ValueError("enrollment identity is invalid")
        if _VAULT_ENV_NAME.fullmatch(self.env) is None or _POLICY_DIGEST.fullmatch(self.policy_digest) is None:
            raise ValueError("enrollment binding is invalid")
        for revision in (self.policy_revision, self.secret_version):
            if isinstance(revision, bool) or not isinstance(revision, int) or not 1 <= revision <= _MAX_REVISION:
                raise ValueError("enrollment revision is invalid")
    def payload(self, values: Mapping[str, str]) -> bytearray:
        expected = {
            "password": {"password"},
            "totp": {"seed"},
            "login_bundle": {"username", "password"},
            "gmail_login_otp": set(),
            "messages_login_otp": set(),
        }[self.kind]
        if set(values) != expected or any(not isinstance(value, str) or not value for value in values.values()):
            raise CredentialError(_Code.MANIFEST_INVALID)
        inner: dict[str, str | int] = {"version": _VALUES_VERSION, **values}
        outer = {
            "version": _VAULT_BUNDLE_VERSION,
            "policy_digest": self.policy_digest,
            "policy_revision": self.policy_revision,
            "secret_version": self.secret_version,
            "values": inner,
        }
        return bytearray(json.dumps(outer, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _require_enrollment_not_revoked(
    enrollment: CredentialEnrollment,
    *,
    state: _CredentialStateProtocol = _STATE,
) -> None:
    state.require_enrollable(
        enrollment.credential_ref,
        enrollment.policy_revision,
        enrollment.secret_version,
    )


def _record_revocation(
    enrollment: CredentialEnrollment,
    *,
    state: _CredentialStateProtocol = _STATE,
) -> None:
    state.revoke(
        enrollment.credential_ref,
        enrollment.policy_revision,
        enrollment.secret_version,
    )


def _require_opaque(value: object, *, limit: int, code: _Code) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= limit or _CONTROL.search(value):
        raise CredentialError(code)
    return value
def _require_line(value: object, *, limit: int) -> str:
    """One nonempty, bounded, control-character-free line of text."""
    if not isinstance(value, str) or not 0 < len(value) <= limit:
        raise CredentialError(_Code.MANIFEST_INVALID)
    if _CONTROL.search(value) is not None:
        raise CredentialError(_Code.MANIFEST_INVALID)
    return value


def _require_trimmed(value: object, *, limit: int) -> str:
    """`_require_line` that also refuses surrounding whitespace.

    Padding is never meaningful in an origin, selector, or address, and
    two spellings of one value that differ only by padding are exactly
    the kind of ambiguity this manifest exists to rule out.
    """
    text = _require_line(value, limit=limit)
    if text.strip() != text:
        raise CredentialError(_Code.MANIFEST_INVALID)
    return text


def _require_selector(value: object) -> str:
    """One field selector that can only ever mean one field.

    A `*` or a `,` would let the selector match a set of fields, and a
    fill with more than one candidate field is ambiguous by construction
    -- there is no safe way to pick.
    """
    selector = _require_trimmed(value, limit=_MAX_SELECTOR)
    if "*" in selector or "," in selector:
        raise CredentialError(_Code.MANIFEST_INVALID)
    return selector


@dataclass(frozen=True, slots=True)
class _Assignment:
    role: _Role
    selector: str

    def to_json(self) -> dict[str, str]:
        return {"role": self.role, "selector": self.selector}


@dataclass(frozen=True, slots=True)
class _Step:
    assignments: tuple[_Assignment, ...]

    def to_json(self) -> list[dict[str, str]]:
        return [assignment.to_json() for assignment in self.assignments]


def _require_role(value: object) -> _Role:
    if isinstance(value, str) and value in {"username", "current_password", "totp", "login_otp"}:
        return value  # type: ignore[return-value]
    raise CredentialError(_Code.MANIFEST_INVALID)


def _parse_steps(kind: _Kind, value: object) -> tuple[_Step, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_STEPS:
        raise CredentialError(_Code.MANIFEST_INVALID)
    steps: list[_Step] = []
    all_assignments: list[_Assignment] = []
    for raw_step in value:
        if not isinstance(raw_step, dict) or set(raw_step) != _STEP_KEYS:
            raise CredentialError(_Code.MANIFEST_INVALID)
        raw_assignments = raw_step.get("assignments")
        if not isinstance(raw_assignments, list) or not 1 <= len(raw_assignments) <= _MAX_ASSIGNMENTS:
            raise CredentialError(_Code.MANIFEST_INVALID)
        assignments: list[_Assignment] = []
        for raw in raw_assignments:
            if not isinstance(raw, dict) or set(raw) != _ASSIGNMENT_KEYS:
                raise CredentialError(_Code.MANIFEST_INVALID)
            assignment = _Assignment(
                role=_require_role(raw.get("role")),
                selector=_require_selector(raw.get("selector")),
            )
            assignments.append(assignment)
            all_assignments.append(assignment)
        steps.append(_Step(tuple(assignments)))
    roles = [assignment.role for assignment in all_assignments]
    selectors = [assignment.selector for assignment in all_assignments]
    if len(set(selectors)) != len(selectors):
        raise CredentialError(_Code.MANIFEST_INVALID)
    if kind == "login_bundle":
        if frozenset(roles) != _KIND_ROLE[kind] or len(roles) != 2:
            raise CredentialError(_Code.MANIFEST_INVALID)
    elif kind == "messages_login_otp":
        if len(steps) != 1 or roles != ["login_otp"]:
            raise CredentialError(_Code.MANIFEST_INVALID)
    elif len(steps) != 1 or not roles or frozenset(roles) != _KIND_ROLE[kind]:
        raise CredentialError(_Code.MANIFEST_INVALID)
    return tuple(steps)
def _require_origin(value: object) -> str:
    origin = _require_trimmed(value, limit=_MAX_ORIGIN)
    matched = _ORIGIN.fullmatch(origin)
    if matched is None:
        raise CredentialError(_Code.MANIFEST_INVALID)
    port = matched.group("port")
    if port is not None:
        number = int(port)
        if not 0 < number <= 65535 or number == 443:
            raise CredentialError(_Code.MANIFEST_INVALID)
    return origin


def _require_origins(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise CredentialError(_Code.MANIFEST_INVALID)
    origins = tuple(_require_origin(item) for item in value)
    if len(set(origins)) != len(origins):
        raise CredentialError(_Code.MANIFEST_INVALID)
    return origins


def _require_email(value: object) -> str:
    address = _require_trimmed(value, limit=_MAX_EMAIL)
    if _EMAIL_ADDRESS.fullmatch(address) is None:
        raise CredentialError(_Code.MANIFEST_INVALID)
    return address
def _require_messages_handle(value: object) -> str:
    return _require_trimmed(value, limit=_MAX_HANDLE)


def _require_messages_service(value: object) -> _MessagesService:
    if not isinstance(value, str) or value not in _MESSAGES_SERVICES:
        raise CredentialError(_Code.MANIFEST_INVALID)
    return value  # type: ignore[return-value]


def _require_pattern(value: object, *, code_group: bool) -> str:
    """One bounded, compilable regex with an exact capture-group shape.

    A body pattern must capture the code in exactly one group named
    `code`, so extraction is unambiguous; a subject pattern is a filter
    and must capture nothing at all. Both are screened for the
    pathological shapes in `_QUANTIFIED_GROUP`/`_BACKREFERENCE` before
    they are ever compiled, and the worker that runs them holds a
    wall-clock bound over the match itself.
    """
    pattern = _require_line(value, limit=_MAX_PATTERN)
    if (
        _QUANTIFIED_GROUP.search(pattern) is not None
        or _BACKREFERENCE.search(pattern) is not None
    ):
        raise CredentialError(_Code.MANIFEST_INVALID)
    try:
        compiled = re.compile(pattern)
    except re.error:
        raise CredentialError(_Code.MANIFEST_INVALID) from None
    expected = {"code"} if code_group else set()
    if set(compiled.groupindex) != expected or compiled.groups != len(expected):
        raise CredentialError(_Code.MANIFEST_INVALID)
    return pattern


def _require_ref(value: object) -> str:
    if not isinstance(value, str) or _REF_NAME.fullmatch(value) is None:
        raise CredentialError(_Code.REF_INVALID)
    return value


def _require_kind(value: object) -> _Kind:
    if isinstance(value, str) and value in {
        "password", "totp", "login_bundle", "gmail_login_otp", "messages_login_otp"
    }:
        return value  # type: ignore[return-value]
    raise CredentialError(_Code.MANIFEST_INVALID)


def _require_revision(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= _MAX_REVISION:
        raise CredentialError(_Code.MANIFEST_INVALID)
    return value


def _require_profile(value: object) -> _GwsProfile:
    if not isinstance(value, str) or value not in _GWS_PROFILES:
        raise CredentialError(_Code.MANIFEST_INVALID)
    return value  # type: ignore[return-value]


def _policy_digest(
    *,
    ref: str,
    kind: _Kind,
    policy_revision: int,
    secret_version: int,
    origins: tuple[str, ...],
    steps: tuple[_Step, ...],
    source: Mapping[str, object],
) -> str:
    policy = json.dumps(
        {
            "ref": ref,
            "kind": kind,
            "policy_revision": policy_revision,
            "secret_version": secret_version,
            "origins": sorted(origins),
            "steps": [step.to_json() for step in steps],
            "source": dict(source),
        },
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(policy.encode("utf-8")).hexdigest()


def _vault_env(ref: str) -> str:
    digest = hashlib.sha256(ref.encode("ascii")).hexdigest()
    return _ENV_PREFIX + digest[:_ENV_DIGEST_LENGTH].upper()


class _Source(Protocol):
    provider: ClassVar[_Provider]
    timeout_seconds: ClassVar[float]

    def source_policy(self) -> dict[str, object]: ...


class _VaultSource:
    __slots__ = ()
    provider: ClassVar[_Provider] = "mem-secret"
    timeout_seconds: ClassVar[float] = _VAULT_TIMEOUT_SECONDS

    def source_policy(self) -> dict[str, object]:
        return {}


_VAULT_SOURCE = _VaultSource()


@dataclass(frozen=True, slots=True, kw_only=True)
class _GmailSource:
    provider: ClassVar[_Provider] = "gmail"
    timeout_seconds: ClassVar[float] = _GMAIL_TIMEOUT_SECONDS
    mailbox: str
    sender: str
    subject_regex: str
    body_regex: str
    max_age_seconds: int
    profile: _GwsProfile

    def source_policy(self) -> dict[str, object]:
        return {
            "mailbox": self.mailbox,
            "sender": self.sender,
            "subject_regex": self.subject_regex,
            "body_regex": self.body_regex,
            "max_age_seconds": self.max_age_seconds,
            "profile": self.profile,
        }
@dataclass(frozen=True, slots=True, kw_only=True)
class _MessagesSource:
    provider: ClassVar[_Provider] = "messages"
    timeout_seconds: ClassVar[float] = _MESSAGES_TIMEOUT_SECONDS
    handle: str
    service: _MessagesService
    body_regex: str
    max_age_seconds: int

    def source_policy(self) -> dict[str, object]:
        return {
            "handle": self.handle,
            "service": self.service,
            "body_regex": self.body_regex,
            "max_age_seconds": self.max_age_seconds,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class _Entry:
    ref: str
    kind: _Kind
    policy_revision: int
    secret_version: int
    origins: tuple[str, ...]
    steps: tuple[_Step, ...]
    source: _Source
    policy_digest: str

    @property
    def env(self) -> str:
        return _vault_env(self.ref)


    def step(self, number: int) -> _Step:
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= len(self.steps):
            raise CredentialError(_Code.TARGET_INVALID)
        return self.steps[number - 1]

    def enrollment(self) -> CredentialEnrollment:
        return CredentialEnrollment(
            credential_ref=self.ref,
            kind=self.kind,
            env=self.env,
            policy_digest=self.policy_digest,
            policy_revision=self.policy_revision,
            secret_version=self.secret_version,
        )
def _parse_gmail(table: Mapping[str, object]) -> _GmailSource:
    max_age = table.get("max_age_seconds")
    if isinstance(max_age, bool) or not isinstance(max_age, int):
        raise CredentialError(_Code.MANIFEST_INVALID)
    if not _MIN_MAX_AGE_SECONDS <= max_age <= _MAX_MAX_AGE_SECONDS:
        raise CredentialError(_Code.MANIFEST_INVALID)
    return _GmailSource(
        mailbox=_require_email(table.get("mailbox")),
        sender=_require_email(table.get("sender")),
        subject_regex=_require_pattern(table.get("subject_regex"), code_group=False),
        body_regex=_require_pattern(table.get("body_regex"), code_group=True),
        max_age_seconds=max_age,
        profile=_require_profile(table.get("profile")),
    )
def _parse_messages(table: Mapping[str, object]) -> _MessagesSource:
    max_age = table.get("max_age_seconds")
    if isinstance(max_age, bool) or not isinstance(max_age, int):
        raise CredentialError(_Code.MANIFEST_INVALID)
    if not _MIN_MAX_AGE_SECONDS <= max_age <= _MAX_MAX_AGE_SECONDS:
        raise CredentialError(_Code.MANIFEST_INVALID)
    return _MessagesSource(
        handle=_require_messages_handle(table.get("handle")),
        service=_require_messages_service(table.get("service")),
        body_regex=_require_pattern(table.get("body_regex"), code_group=True),
        max_age_seconds=max_age,
    )


def _parse_entry(ref: str, table: Mapping[str, object]) -> _Entry:
    kind = _require_kind(table.get("kind"))
    if set(table) != (_COMMON_KEYS | _KIND_KEYS[kind]):
        raise CredentialError(_Code.MANIFEST_INVALID)
    policy_revision = _require_revision(table.get("policy_revision"))
    secret_version = _require_revision(table.get("secret_version"))
    origins = _require_origins(table.get("origins"))
    steps = _parse_steps(kind, table.get("steps"))
    if kind == "gmail_login_otp":
        source: _Source = _parse_gmail(table)
    elif kind == "messages_login_otp":
        source = _parse_messages(table)
    else:
        source = _VAULT_SOURCE
    digest = _policy_digest(
        ref=ref,
        kind=kind,
        policy_revision=policy_revision,
        secret_version=secret_version,
        origins=origins,
        steps=steps,
        source=source.source_policy(),
    )
    return _Entry(
        ref=ref,
        kind=kind,
        policy_revision=policy_revision,
        secret_version=secret_version,
        origins=origins,
        steps=steps,
        source=source,
        policy_digest=digest,
    )


def _parse_document(document: Mapping[str, object]) -> dict[str, _Entry]:
    if set(document) != _DOCUMENT_KEYS:
        raise CredentialError(_Code.MANIFEST_INVALID)
    if _is_exact_version(document.get("version"), 1):
        raise CredentialError(_Code.MIGRATION_REQUIRED)
    if not _is_exact_version(document.get("version"), _MANIFEST_VERSION):
        raise CredentialError(_Code.MANIFEST_INVALID)
    credentials = document.get("credentials")
    if not isinstance(credentials, dict):
        raise CredentialError(_Code.MANIFEST_INVALID)
    entries: dict[str, _Entry] = {}
    for ref, table in credentials.items():
        if not isinstance(ref, str) or _REF_NAME.fullmatch(ref) is None or not isinstance(table, dict):
            raise CredentialError(_Code.MANIFEST_INVALID)
        entries[ref] = _parse_entry(ref, table)
    return entries
def _require_trusted(location: Path, info: os.stat_result) -> None:
    """Refuse a manifest that is not this user's own private file.

    Another uid's file, a group- or world-accessible one, a directory or
    device standing in for it, or a file inside a directory someone else
    can write could all have been substituted or read by another process
    -- so none of them is policy this harness will act on. `os.stat` on
    the parent is the only path-based check left, and it is the directory
    the already-open file was found in.
    """
    uid = os.getuid()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
        raise CredentialError(_Code.MANIFEST_UNTRUSTED)
    if stat.S_IMODE(info.st_mode) != _MANIFEST_MODE:
        raise CredentialError(_Code.MANIFEST_UNTRUSTED)
    parent = os.stat(location.parent)
    if parent.st_uid != uid or stat.S_IMODE(parent.st_mode) & _FOREIGN_WRITE:
        raise CredentialError(_Code.MANIFEST_UNTRUSTED)


def _read_trusted(location: Path) -> bytes:
    """The manifest's bytes, read from a descriptor proven to be its own.

    Ownership and mode are checked with `fstat` on the open descriptor
    rather than `stat` on the path, so what is validated and what is read
    are the same file even if the path is replaced in between.
    """
    try:
        handle = os.open(location, _MANIFEST_FLAGS)
    except (FileNotFoundError, NotADirectoryError):
        raise CredentialError(_Code.MANIFEST_MISSING) from None
    except OSError as exc:
        # A symlink at the final component is exactly the substitution
        # `O_NOFOLLOW` exists to refuse; anything else is ordinary I/O.
        raise CredentialError(
            _Code.MANIFEST_UNTRUSTED
            if exc.errno == errno.ELOOP
            else _Code.MANIFEST_UNREADABLE
        ) from None
    try:
        _require_trusted(location, os.fstat(handle))
        with open(handle, "rb", closefd=False) as stream:
            return stream.read()
    except OSError:
        raise CredentialError(_Code.MANIFEST_UNREADABLE) from None
    finally:
        os.close(handle)


class CredentialManifest:
    """The parsed, validated, entirely nonsecret credential policy file.

    Entries stay private. The only things this exposes are the ref names
    a caller already knows (`refs`) and, for one ref at a time, the
    `CredentialEnrollment` an enrollment has to write -- a derived vault
    name, and the policy marker when policy rather than an operator
    decides the value. Both are nonsecret, and both are what `mem-secret
    set` needs. No accessor returns an entry's origins, selectors,
    mailbox, or patterns, so a manifest cannot be read back out through
    this object.
    """

    __slots__ = ("_entries",)

    def __init__(self, entries: Mapping[str, _Entry]) -> None:
        """Wrap already-parsed entries; callers use `load` instead."""
        self._entries: Mapping[str, _Entry] = MappingProxyType(dict(entries))

    @classmethod
    def load(cls) -> CredentialManifest:
        """Read and fully validate the fixed manifest, or raise.

        Takes no path: `DEFAULT_CREDENTIAL_MANIFEST` is the only policy
        file this harness will ever act on, so there is no argument here
        through which a caller could substitute another one.
        """
        return cls._parse(_read_trusted(DEFAULT_CREDENTIAL_MANIFEST))

    @classmethod
    def migration_plan(cls) -> CredentialMigrationPlan:
        """Inspect trusted manifest v1 and return v2 text without writing anything."""
        return _migration_plan(_read_trusted(DEFAULT_CREDENTIAL_MANIFEST))

    @classmethod
    def _parse(cls, raw: bytes) -> CredentialManifest:
        """Validate manifest bytes `_read_trusted` has already vouched for."""
        try:
            document = tomllib.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError):
            raise CredentialError(_Code.MANIFEST_INVALID) from None
        return cls(_parse_document(document))

    @property
    def refs(self) -> tuple[str, ...]:
        """Every configured ref, sorted, and nothing else about them."""
        return tuple(sorted(self._entries))

    def enrollment(self, ref: str) -> CredentialEnrollment:
        """What enrolling `ref` has to write into the vault.

        Raises `CredentialError` for a malformed or unconfigured ref.
        """
        entry = self._require(ref)
        return entry.enrollment()

    def _require(self, ref: str) -> _Entry:
        entry = self._entries.get(_require_ref(ref))
        if entry is None:
            raise CredentialError(_Code.REF_UNKNOWN)
        return entry

    def __repr__(self) -> str:
        return f"CredentialManifest({len(self._entries)} refs)"


@dataclass(frozen=True, slots=True, kw_only=True)
class CredentialMigrationPlan:
    """A read-only manifest-v1 to manifest-v2 conversion plan."""

    toml: str
    requires_reenrollment: tuple[str, ...]
    removed_recovery_automation: tuple[str, ...]

    def to_json(self) -> dict[str, object]:
        return {
            "state": "migration_planned",
            "manifest_version": _MANIFEST_VERSION,
            "toml": self.toml,
            "requires_reenrollment": list(self.requires_reenrollment),
            "removed_recovery_automation": list(self.removed_recovery_automation),
        }


def _toml_basic(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _render_v2_entry(ref: str, entry: _Entry) -> list[str]:
    prefix = f'credentials.{_toml_basic(ref)}'
    lines = [
        f"[{prefix}]",
        f'kind = "{entry.kind}"',
        f"policy_revision = {entry.policy_revision}",
        f"secret_version = {entry.secret_version}",
        "origins = [" + ", ".join(_toml_basic(origin) for origin in entry.origins) + "]",
    ]
    for key, value in entry.source.source_policy().items():
        encoded = _toml_basic(value) if isinstance(value, str) else str(value)
        lines.append(f"{key} = {encoded}")
    for step in entry.steps:
        lines.append("")
        lines.append(f"[[{prefix}.steps]]")
        for assignment in step.assignments:
            lines.append(f"[[{prefix}.steps.assignments]]")
            lines.append(f'role = "{assignment.role}"')
            lines.append(f"selector = {_toml_basic(assignment.selector)}")
    return lines


def _migration_plan(raw: bytes) -> CredentialMigrationPlan:
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise CredentialError(_Code.MANIFEST_INVALID) from None
    if set(document) != _DOCUMENT_KEYS or not _is_exact_version(document.get("version"), 1):
        raise CredentialError(_Code.MANIFEST_INVALID)
    tables = document.get("credentials")
    if not isinstance(tables, dict):
        raise CredentialError(_Code.MANIFEST_INVALID)
    entries: dict[str, _Entry] = {}
    removed: list[str] = []
    v1_common = frozenset({"kind", "origins", "field"})
    v1_gmail_required = frozenset(
        {"mailbox", "sender", "subject_regex", "body_regex", "max_age_seconds"}
    )
    v1_gmail_optional = frozenset({"profile", "recovery_window_seconds"})
    roles = {"password": "current_password", "totp": "totp", "gmail_otp": "login_otp"}
    for ref, old in tables.items():
        if not isinstance(ref, str) or _REF_NAME.fullmatch(ref) is None or not isinstance(old, dict):
            raise CredentialError(_Code.MANIFEST_INVALID)
        old_kind = old.get("kind")
        if not isinstance(old_kind, str) or old_kind not in roles:
            raise CredentialError(_Code.MANIFEST_INVALID)
        keys = set(old)
        required = v1_common | (v1_gmail_required if old_kind == "gmail_otp" else frozenset())
        allowed = required | (v1_gmail_optional if old_kind == "gmail_otp" else frozenset())
        if not required <= keys or not keys <= allowed:
            raise CredentialError(_Code.MANIFEST_INVALID)
        raw_field = old.get("field")
        match raw_field:
            case str():
                fields = [raw_field]
            case list() if 1 <= len(raw_field) <= _MAX_ASSIGNMENTS:
                fields = raw_field
            case _:
                raise CredentialError(_Code.MANIFEST_INVALID)
        role = roles[old_kind]
        new_kind = "gmail_login_otp" if old_kind == "gmail_otp" else old_kind
        table: dict[str, object] = {
            "kind": new_kind,
            "policy_revision": 1,
            "secret_version": 1,
            "origins": old.get("origins"),
            "steps": [
                {
                    "assignments": [
                        {"role": role, "selector": selector}
                        for selector in fields
                    ]
                }
            ],
        }
        if old_kind == "gmail_otp":
            for key in ("mailbox", "sender", "subject_regex", "body_regex", "max_age_seconds"):
                table[key] = old.get(key)
            table["profile"] = old.get("profile", "personal")
            if "recovery_window_seconds" in old:
                removed.append(ref)
        entries[ref] = _parse_entry(ref, table)
    lines = ["version = 2"]
    for ref in sorted(entries):
        lines.append("")
        lines.extend(_render_v2_entry(ref, entries[ref]))
    return CredentialMigrationPlan(
        toml="\n".join(lines) + "\n",
        requires_reenrollment=tuple(sorted(entries)),
        removed_recovery_automation=tuple(sorted(removed)),
    )
class _WorkerRunner(Protocol):
    """Spawn one worker, feed it job on stdin, and return its exit status.

    Raises OSError when the process cannot be started at all and
    subprocess.TimeoutExpired when it outlives timeout; the broker
    maps both, and anything else, to a fixed code.
    """

    def __call__(self, command: list[str], *, job: bytes, timeout: float) -> int: ...


class _PolicyLoader(Protocol):
    """Return the policy in force right now, or raise CredentialError."""

    def __call__(self) -> CredentialManifest: ...


def _trusted_program(path: Path, *, executable: bool) -> Path:
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except OSError:
        raise CredentialError(_Code.WORKER_UNAVAILABLE) from None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & _FOREIGN_WRITE
        or (executable and not os.access(resolved, os.X_OK))
    ):
        raise CredentialError(_Code.WORKER_UNAVAILABLE)
    return resolved


def _trusted_brew_program(
    name: str,
    *,
    directories: tuple[Path, ...] = _BREW_BIN_DIRECTORIES,
) -> Path:
    for directory in directories:
        try:
            return _trusted_program(directory / name, executable=True)
        except CredentialError:
            continue
    raise CredentialError(_Code.WORKER_UNAVAILABLE)


@contextmanager
def _vault_helper_environment(
    *,
    directories: tuple[Path, ...] = _BREW_BIN_DIRECTORIES,
    required_programs: tuple[tuple[Path, bool], ...] = (
        (Path(_MEM_SECRET), True),
        (Path(_WORKER[-1]), False),
    ),
) -> Iterator[dict[str, str]]:
    """Pin admitted vault helpers for one credential process tree."""
    for path, executable in required_programs:
        _trusted_program(path, executable=executable)
    with tempfile.TemporaryDirectory(prefix="macos-harness-vault-bin-") as raw:
        directory = Path(raw)
        directory.chmod(0o700)
        for name in ("sops", "age"):
            source = _trusted_brew_program(name, directories=directories)
            destination = directory / name
            try:
                os.link(source, destination)
            except OSError:
                raise CredentialError(_Code.WORKER_UNAVAILABLE) from None
            _trusted_program(destination, executable=True)
        environment = dict(_CHILD_ENV)
        environment["PATH"] = f"{directory}:/usr/bin:/bin:/usr/sbin:/sbin"
        yield environment

def _kill_session(process: subprocess.Popen[bytes]) -> None:
    """Ask the worker to kill its nested Ego session, then kill the outer group."""
    try:
        group = os.getpgid(process.pid)
        os.killpg(group, signal.SIGTERM)
    except OSError:
        process.kill()
        group = None
    try:
        process.wait(timeout=_TERMINATION_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    if group is not None:
        try:
            os.killpg(group, signal.SIGKILL)
        except OSError:
            if process.poll() is None:
                process.kill()
    elif process.poll() is None:
        process.kill()
    if process.poll() is None:
        try:
            process.wait(timeout=_REAP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class _WorkerCommunicationError(Exception):
    """A worker started, but its result channel failed."""


def _communicate_worker(
    process: subprocess.Popen[bytes],
    job: bytes,
    timeout: float,
) -> None:
    process.communicate(input=job, timeout=timeout)


def _run_process(
    command: list[str],
    *,
    job: bytes,
    timeout: float,
    environment: Mapping[str, str],
    _communicate: Callable[[subprocess.Popen[bytes], bytes, float], None] = _communicate_worker,
) -> int:
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=dict(environment),
        start_new_session=True,
    )
    try:
        _communicate(process, job, timeout)
    except subprocess.TimeoutExpired:
        _kill_session(process)
        raise
    except BaseException as exc:
        _kill_session(process)
        if isinstance(exc, OSError):
            raise _WorkerCommunicationError from exc
        raise
    return process.returncode


def _run_worker(command: list[str], *, job: bytes, timeout: float) -> int:
    if command[:2] != _command_prefix():
        return _run_process(command, job=job, timeout=timeout, environment=_CHILD_ENV)
    with _vault_helper_environment() as environment:
        return _run_process(command, job=job, timeout=timeout, environment=environment)

@dataclass(frozen=True, slots=True)
class _WorkerResult:
    state: Literal["filled", "failed"]
    acted: Literal["no", "yes"]
    stage: str | None


def _read_result(path: str, operation_id: str) -> _WorkerResult | None:
    try:
        with open(path, "rb") as stream:
            raw = stream.read(_MAX_RESULT_BYTES + 1)
        if len(raw) > _MAX_RESULT_BYTES:
            return None
        payload = json.loads(raw.decode("ascii"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not _is_exact_version(payload.get("version"), _RESULT_VERSION):
        return None
    if payload.get("operation_id") != operation_id:
        return None
    state = payload.get("state")
    acted = payload.get("acted")
    if state == "filled" and set(payload) == {"version", "operation_id", "state", "acted"} and acted == "yes":
        return _WorkerResult("filled", "yes", None)
    if state != "failed" or set(payload) != {"version", "operation_id", "state", "acted", "stage"}:
        return None
    stage = payload.get("stage")
    if acted not in {"no", "yes"} or not isinstance(stage, str) or stage not in _STAGE_CODES:
        return None
    return _WorkerResult("failed", acted, stage)  # type: ignore[arg-type]


def _command_prefix() -> list[str]:
    return [_MEM_SECRET, "run"]


def _command(entry: _Entry) -> list[str]:
    return [*_command_prefix(), entry.env, "--", *_WORKER]


def _job(
    entry: _Entry,
    *,
    target: CredentialTarget,
    step: int,
    operation_id: str,
    result_path: str,
) -> dict[str, object]:
    selected = entry.step(step)
    return {
        "version": _JOB_VERSION,
        "operation_id": operation_id,
        "ref": entry.ref,
        "kind": entry.kind,
        "policy_revision": entry.policy_revision,
        "secret_version": entry.secret_version,
        "policy_digest": entry.policy_digest,
        "step": step,
        "assignments": selected.to_json(),
        "origins": list(entry.origins),
        "target": target.to_json(),
        "source": entry.source.source_policy(),
        "secret_env": entry.env,
        "result_path": result_path,
    }


class CredentialBroker:
    """Expose policy checks and typed refusals for unsupported UI sinks."""

    __slots__ = ("_policy", "_run", "_state")

    def __init__(
        self,
        *,
        _run: _WorkerRunner = _run_worker,
        _policy: _PolicyLoader = CredentialManifest.load,
        _state: _CredentialStateProtocol = _STATE,
    ) -> None:
        self._run = _run
        self._policy = _policy
        self._state = _state

    def check(self) -> tuple[str, ...]:
        return self._policy().refs

    def fill_browser(
        self,
        ref: str,
        *,
        space_id: int,
        space_name: str,
        tab_id: str,
        step: int,
        bundle_revision: str | None = None,
    ) -> NoReturn:
        raise CredentialError(_Code.UNSUPPORTED_SINK)

    def fill_native(self, ref: str, *, app: str) -> NoReturn:
        raise CredentialError(_Code.UNSUPPORTED_SINK)

    def _invoke(
        self,
        command: list[str],
        job: bytes,
        timeout: float,
        operation_id: str,
    ) -> int:
        try:
            return self._run(command, job=job, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise CredentialError(
                _Code.TIMEOUT,
                operation_id=operation_id,
                acted="unknown",
            ) from None
        except OSError:
            raise CredentialError(
                _Code.WORKER_UNAVAILABLE,
                operation_id=operation_id,
                acted="no",
            ) from None
        except CredentialError as exc:
            raise CredentialError(
                exc.code,
                operation_id=operation_id,
                acted="no",
            ) from None
        except Exception:  # noqa: BLE001 - redaction boundary for injected runners
            raise CredentialError(
                _Code.UNAVAILABLE,
                operation_id=operation_id,
                acted="unknown",
            ) from None
