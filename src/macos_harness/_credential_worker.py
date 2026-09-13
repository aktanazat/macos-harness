"""Isolated holder for one versioned credential bundle.

The broker launches this file through ``mem-secret run`` in isolated Python
mode. A closed job-v3 JSON object arrives on stdin. Values arrive only in one
stable environment variable named by that job.

The worker validates the complete job before it starts Ego. Ego attaches to one
exact existing agent-owned task space and tab, proves the allowed document and
every typed assignment, then opens a one-use FIFO. Only at that point does the
worker pop and validate the vault bundle. TOTP generation and Gmail or Messages access also
start at that point. Ego and GWS inherit an environment with every credential
variable removed.

The FIFO carries a JSON array of values in assignment order. It never carries a
seed or an unused login-bundle component. The browser child writes one closed
result-v1 object with the broker operation ID, state, action state, and an
author-time failure stage. It prints nothing.

Gmail automation accepts routine login codes only. It verifies the configured
mailbox and message policy, caps provider output, and collapses every
mailbox-derived refusal to ``gmail_unavailable``. It does not implement account
recovery.

Ego runs in a nested process group. The worker records its active Ego group and
kills it in the SIGTERM handler. The broker owns the outer process group and the
final deadline.

No sibling package import is allowed. ``python -I`` removes this directory from
``sys.path`` so every import below is from the standard library.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import plistlib
import pwd
import re
import signal
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.utils import getaddresses
from html.parser import HTMLParser
from pathlib import Path
from string import Template
from types import MappingProxyType


def _account_home() -> Path:
    """This account's home directory as the operating system records it.

    Deliberately not ``HOME`` and not `Path.home`, which reads ``HOME``
    first: this process receives a live secret and then executes helpers
    out of that directory, so an environment variable anyone upstream
    can set must not get to choose which binaries those are. The passwd
    database does not move when an environment variable does.
    """
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


_ACCOUNT_HOME = _account_home()
_MESSAGES_DB = _ACCOUNT_HOME / "Library" / "Messages" / "chat.db"

# --- bounds. The broker owns the outer process group. GWS commands and Ego
# work run in nested groups so this worker can stop each boundary before the
# broker reaps the outer group. The browser also watches a private liveness
# FIFO, which closes before local cancellation and stops a remote Ego helper
# that no longer belongs to the local process tree.
#
# The numbers below are this process's promise to finish first. The broker
# allows 45 seconds for a password or TOTP fill and 120 seconds for Gmail. No
# retry or sleep can repeat a fill after an uncertain action.
#
# Every non-system helper starts from an absolute account-owned path. GWS then
# runs a hard link to the reviewed native payload from a private directory, so
# a writable Homebrew launcher cannot change what this operation executes.
_GWS_DEFAULT_PROFILE = "personal"
_GWS_PROFILE_BINS = MappingProxyType(
    {
        "personal": _ACCOUNT_HOME / ".local" / "bin" / "gws-personal",
        "ucdavis": _ACCOUNT_HOME / ".local" / "bin" / "gws-ucd",
    }
)
_GWS_BIN = _GWS_PROFILE_BINS[_GWS_DEFAULT_PROFILE]
_GWS_GUARD_LIB = _ACCOUNT_HOME / ".local" / "bin" / "gws-guard-lib.sh"
_GWS_LAUNCHER_CANDIDATES = (Path("/opt/homebrew/bin/gws"), Path("/usr/local/bin/gws"))
_SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
_GWS_TIMEOUT_S = 10.0
_GMAIL_CANDIDATE_LIMIT = 4
_MESSAGES_CANDIDATE_LIMIT = 4
_MESSAGES_DB_TIMEOUT_S = 1.0
_MESSAGES_PROGRESS_OPCODES = 1_000

_EGO_BROWSER_BIN = _ACCOUNT_HOME / ".local" / "bin" / "ego-browser"
_EGO_TOOLKIT_PATH = _ACCOUNT_HOME / ".local" / "share" / "ego" / "skills" / "ego-browser" / "lib" / "ego-toolkit.js"
_BROWSER_TIMEOUT_S = 40.0
_REAP_TIMEOUT_S = 2.0

#: A job is a few hundred bytes of validated policy. Reading a pipe to
#: EOF is the one unbounded input this process has; this bounds it.
_MAX_JOB_BYTES = 64 * 1024
#: Runtime accepts one closed job version. Assignment, target, result, and vault
#: versions are checked independently before a value is resolved.
_JOB_VERSION = 3
_TARGET_VERSION = 1
_RESULT_VERSION = 1
_VAULT_BUNDLE_VERSION = 1
_VALUES_VERSION = 1
_MAX_ASSIGNMENTS = 4
_MAX_SPACE_NAME = 128
_MAX_TAB_ID = 128
_MAX_REVISION = 2_147_483_647
_MAX_AGE_SECONDS_CAP = 3600
_MAX_GWS_OUTPUT_BYTES = 1024 * 1024

#: A message may legitimately be stamped slightly in the future when the
_MAX_JS_SAFE_INTEGER = 9_007_199_254_740_991
#: sending server's clock leads this Mac's. Anything further ahead than
#: this is not a fresh code, it is a clock nobody should trust.
_CLOCK_SKEW_S = 60.0

#: The wall-clock ceiling on running one message's caller-authored
#: patterns. Pattern *syntax* is validated -- it must compile, and the
#: body pattern must carry a ``code`` group -- but no syntactic screen
#: proves a pattern matches in linear time, so the cost is bounded by a
#: real timer instead of by an argument. See `_bounded`.
_REGEX_TIMEOUT_S = 1.0

#: Ceilings on everything a caller-authored regex is ever run over, and
#: on the MIME tree walked to build it. The broker bounds the pattern;
#: these bound the subject.
_MAX_BODY_CHARS = 64 * 1024
_MAX_BODY_B64 = 4 * (_MAX_BODY_CHARS // 3 + 1)
_MAX_HEADER_CHARS = 1024
_MAX_MIME_PARTS = 64
_TEXT_MIME = ("text/plain", "text/html")
_MESSAGES_ATTRIBUTED_BODY_BYTES = 4 * _MAX_BODY_CHARS
_MESSAGES_ARCHIVE_OBJECT_LIMIT = 4096
_MESSAGES_ARCHIVE_DEPTH_LIMIT = 16
_MESSAGES_ARCHIVE_TYPE_LIMIT = 64
_MESSAGES_ARCHIVE_VALUE_LIMIT = 8192

#: A one-time code is short and alphanumeric. Anything else -- a
#: whitespace run, a control character, a whole captured paragraph -- is
#: a pattern that matched the wrong thing, and typing it into a live
#: login form is strictly worse than refusing.
_CODE = re.compile(r"[A-Za-z0-9-]{4,32}")
_MESSAGES_SERVICES = frozenset({"SMS", "iMessage"})
_MESSAGES_HANDLE_LIMIT = 254
_COREDATA_EPOCH_NS = 978_307_200 * 1_000_000_000

#: The exact shape of the policy digest a Gmail job carries: SHA-256, in
#: lower-case hex.
_DIGEST = re.compile(r"[0-9a-f]{64}")
_OPERATION_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
_REF = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_SECRET_ENV = re.compile(r"MACOS_HARNESS_CRED_[0-9A-F]{32}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_QUANTIFIED_GROUP = re.compile(r"\([^()]*[*+?|][^()]*\)\s*[*+{]")
_BACKREFERENCE = re.compile(r"\\[1-9]|\(\?P=")
_ORIGIN = re.compile(
    r"https://"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
    r"(?::(?P<port>[0-9]{1,5}))?"
)

#: The FIFO carries the ordered JSON value array in kernel memory. The result
#: file carries one bounded result-v1 object. The broker pre-creates that file
#: with mode 0600 and rejects every other result shape.
_FIFO_NAME = "fill"
_ALIVE_NAME = "alive"
_RESULT_NAME = "result"
_MAX_RESULT_BYTES = 512

_INPUT_TYPES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "username": ("text", "email", "tel"),
        "current_password": ("password",),
        "totp": ("text", "tel", "number"),
        "login_otp": ("text", "tel", "number"),
    }
)
_KIND_ROLES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "password": frozenset({"current_password"}),
        "totp": frozenset({"totp"}),
        "login_bundle": frozenset({"username", "current_password"}),
        "gmail_login_otp": frozenset({"login_otp"}),
        "messages_login_otp": frozenset({"login_otp"}),
    }
)
_TOTP_STEP_SECONDS = 30
_TOTP_DIGITS = 6
_EXIT_OK = 0
_EXIT_FAILED = 1

_STAGES = frozenset(
    {
        "bad_job",
        "not_authorized",
        "secret_missing",
        "bad_totp_secret",
        "unbounded_match",
        "gmail_unavailable",
        "messages_unavailable",
        "sink_failed",
        "sink_unavailable",
        "locate_space",
        "origin",
        "locate_field",
        "focus",
        "type_verify",
        "timeout_stage",
        "dialog_blocked",
        "handoff_passkey",
    }
)
_SINK_STAGES = frozenset(
    {
        "sink_failed",
        "locate_space",
        "origin",
        "locate_field",
        "focus",
        "type_verify",
        "timeout_stage",
        "dialog_blocked",
        "handoff_passkey",
    }
)
_GwsRunner = Callable[[list[str]], Mapping[str, object]]
_Resolver = Callable[[], list[str]]
_FillRunner = Callable[[Callable[[str, str], str], _Resolver], None]


class _WorkerError(Exception):
    """An internal, fixed-keyword failure reason.

    Never serialized, printed, or otherwise let out of this process --
    `main` catches every exception at the top and reports nothing but an
    exit code -- so unlike `credentials.CredentialError` this carries no
    redaction discipline of its own; it exists purely so `execute`'s
    internal control flow (and this module's own tests) can distinguish
    failure modes without ever risking a caller-visible message.
    """


class _Expired(Exception):
    """Raised in the main thread by `_bounded`'s timer, and caught there."""


@contextmanager
def _bounded(seconds: float) -> Iterator[None]:
    """Run the enclosed block under a real wall-clock ceiling.

    ``SIGALRM`` via `signal.setitimer` is the only bound that actually
    holds against a caller-authored pattern: CPython's regex engine
    checks for pending signals while it matches, so a pattern that has
    gone exponential is interrupted mid-match instead of after it
    finishes. Both facilities are main-thread-only, which is where the
    worker does its matching; anywhere else the timer cannot be armed
    and the block is refused rather than run unbounded.
    """

    def _fire(signum: int, frame: object) -> None:
        raise _Expired

    try:
        previous = signal.signal(signal.SIGALRM, _fire)
    except ValueError as exc:  # not the main thread: no timer, so no match
        raise _WorkerError("unbounded_match") from exc
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


# --- job parsing -------------------------------------------------------


def _read_job() -> str:
    """The job the broker wrote to this process's stdin, read to EOF.

    Straight off the descriptor: nothing in `sys` has to be intact for
    the one input this process takes to arrive exactly as it was sent.
    """
    chunks: list[bytes] = []
    total = 0
    while total < _MAX_JOB_BYTES:
        chunk = os.read(0, min(65536, _MAX_JOB_BYTES - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _WorkerError("bad_job") from exc


_JOB_KEYS = frozenset(
    {
        "version", "operation_id", "ref", "kind", "policy_revision",
        "secret_version", "policy_digest", "step", "assignments", "origins",
        "target", "source", "secret_env", "result_path",
    }
)
_TARGET_KEYS = frozenset({"version", "space_id", "space_name", "tab_id"})
_ASSIGNMENT_KEYS = frozenset({"role", "selector"})
_GMAIL_SOURCE_KEYS = frozenset(
    {"mailbox", "sender", "subject_regex", "body_regex", "max_age_seconds", "profile"}
)
_MESSAGES_SOURCE_KEYS = frozenset({"handle", "service", "body_regex", "max_age_seconds"})


def _is_exact_version(value: object, expected: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == expected


def _opaque(value: object, limit: int) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= limit and _CONTROL.search(value) is None


def _valid_origin(value: object) -> bool:
    if not _opaque(value, 255):
        return False
    matched = _ORIGIN.fullmatch(value)
    if matched is None:
        return False
    port = matched.group("port")
    if port is None:
        return True
    number = int(port)
    return 0 < number <= 65535 and number != 443


def _parse_job(raw: str) -> dict[str, object]:
    try:
        job = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _WorkerError("bad_job") from exc
    if not isinstance(job, dict):
        raise _WorkerError("bad_job")
    _validate_job(job)
    return job


def _validate_job(job: Mapping[str, object]) -> str:
    if set(job) != _JOB_KEYS or not _is_exact_version(job.get("version"), _JOB_VERSION):
        raise _WorkerError("bad_job")
    operation_id = job.get("operation_id")
    ref = job.get("ref")
    kind = job.get("kind")
    policy_revision = job.get("policy_revision")
    secret_version = job.get("secret_version")
    digest = job.get("policy_digest")
    step = job.get("step")
    secret_env = job.get("secret_env")
    result_path = job.get("result_path")
    if not isinstance(operation_id, str) or _OPERATION_ID.fullmatch(operation_id) is None:
        raise _WorkerError("bad_job")
    if not isinstance(ref, str) or _REF.fullmatch(ref) is None or not isinstance(kind, str) or kind not in _KIND_ROLES:
        raise _WorkerError("bad_job")
    for revision in (policy_revision, secret_version):
        if isinstance(revision, bool) or not isinstance(revision, int) or not 1 <= revision <= _MAX_REVISION:
            raise _WorkerError("bad_job")
    if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
        raise _WorkerError("bad_job")
    if isinstance(step, bool) or not isinstance(step, int) or step <= 0:
        raise _WorkerError("bad_job")
    if not isinstance(secret_env, str) or _SECRET_ENV.fullmatch(secret_env) is None:
        raise _WorkerError("bad_job")
    if not _opaque(result_path, 1024) or not os.path.isabs(result_path):
        raise _WorkerError("bad_job")

    target = job.get("target")
    if not isinstance(target, dict) or set(target) != _TARGET_KEYS or not _is_exact_version(target.get("version"), _TARGET_VERSION):
        raise _WorkerError("bad_job")
    space_id = target.get("space_id")
    if (
        isinstance(space_id, bool)
        or not isinstance(space_id, int)
        or not 1 <= space_id <= _MAX_JS_SAFE_INTEGER
    ):
        raise _WorkerError("bad_job")
    if not _opaque(target.get("space_name"), _MAX_SPACE_NAME) or not _opaque(target.get("tab_id"), _MAX_TAB_ID):
        raise _WorkerError("bad_job")
    origins = job.get("origins")
    if not isinstance(origins, list) or not origins or not all(
        _valid_origin(origin) for origin in origins
    ) or len(set(origins)) != len(origins):
        raise _WorkerError("bad_job")
    assignments = job.get("assignments")
    if not isinstance(assignments, list) or not 1 <= len(assignments) <= _MAX_ASSIGNMENTS:
        raise _WorkerError("bad_job")
    roles: list[str] = []
    selectors: list[str] = []
    for assignment in assignments:
        if not isinstance(assignment, dict) or set(assignment) != _ASSIGNMENT_KEYS:
            raise _WorkerError("bad_job")
        role = assignment.get("role")
        selector = assignment.get("selector")
        if not isinstance(role, str) or role not in _KIND_ROLES[kind] or not _opaque(selector, 256):
            raise _WorkerError("bad_job")
        if "*" in str(selector) or "," in str(selector):
            raise _WorkerError("bad_job")
        roles.append(str(role))
        selectors.append(str(selector))
    if len(set(selectors)) != len(selectors):
        raise _WorkerError("bad_job")
    if kind == "login_bundle":
        if len(set(roles)) != len(roles) or not frozenset(roles) <= _KIND_ROLES[str(kind)]:
            raise _WorkerError("bad_job")
    elif kind == "messages_login_otp":
        if step != 1 or roles != ["login_otp"]:
            raise _WorkerError("bad_job")
    elif not roles or frozenset(roles) != _KIND_ROLES[str(kind)]:
        raise _WorkerError("bad_job")
    source = job.get("source")
    if not isinstance(source, dict):
        raise _WorkerError("bad_job")
    if kind == "gmail_login_otp":
        if set(source) != _GMAIL_SOURCE_KEYS:
            raise _WorkerError("bad_job")
    elif kind == "messages_login_otp":
        if set(source) != _MESSAGES_SOURCE_KEYS:
            raise _WorkerError("bad_job")
    elif source:
        raise _WorkerError("bad_job")
    return str(kind)


def _report_result(
    job: Mapping[str, object] | None,
    *,
    state: str,
    acted: str,
    stage: str | None = None,
) -> None:
    if job is None or state not in {"filled", "failed"} or acted not in {"no", "yes"}:
        return
    operation_id = job.get("operation_id")
    path = job.get("result_path")
    if not isinstance(operation_id, str) or _OPERATION_ID.fullmatch(operation_id) is None:
        return
    if not isinstance(path, str) or not os.path.isabs(path):
        return
    payload: dict[str, object] = {
        "version": _RESULT_VERSION,
        "operation_id": operation_id,
        "state": state,
        "acted": acted,
    }
    if state == "failed":
        if stage not in _STAGES:
            return
        payload["stage"] = stage
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    try:
        handle = os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            os.close(handle)
            return
        os.write(handle, encoded)
        os.close(handle)
    except OSError:
        return


def _take_bundle(job: Mapping[str, object]) -> dict[str, object]:
    name = job.get("secret_env")
    if not isinstance(name, str):
        raise _WorkerError("bad_job")
    raw = os.environ.pop(name, None)
    if not raw:
        raise _WorkerError("secret_missing")
    try:
        bundle = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _WorkerError("not_authorized") from exc
    if not isinstance(bundle, dict) or set(bundle) != {
        "version", "policy_digest", "policy_revision", "secret_version", "values"
    }:
        raise _WorkerError("not_authorized")
    bundle_policy_revision = bundle.get("policy_revision")
    bundle_secret_version = bundle.get("secret_version")
    if (
        not _is_exact_version(bundle.get("version"), _VAULT_BUNDLE_VERSION)
        or isinstance(bundle_policy_revision, bool)
        or not isinstance(bundle_policy_revision, int)
        or isinstance(bundle_secret_version, bool)
        or not isinstance(bundle_secret_version, int)
        or bundle.get("policy_digest") != job.get("policy_digest")
        or bundle_policy_revision != job.get("policy_revision")
        or bundle_secret_version != job.get("secret_version")
    ):
        raise _WorkerError("not_authorized")
    values = bundle.get("values")
    if not isinstance(values, dict) or not _is_exact_version(values.get("version"), _VALUES_VERSION):
        raise _WorkerError("not_authorized")
    kind = job.get("kind")
    expected = {
        "password": {"version", "password"},
        "totp": {"version", "seed"},
        "login_bundle": {"version", "username", "password"},
        "gmail_login_otp": {"version"},
        "messages_login_otp": {"version"},
    }.get(str(kind))
    if expected is None or set(values) != expected:
        raise _WorkerError("not_authorized")
    if any(not isinstance(value, str) or not value for key, value in values.items() if key != "version"):
        raise _WorkerError("not_authorized")
    return values
def _hotp(key: bytes, counter: int, *, digits: int) -> str:
    """RFC 4226 HOTP: HMAC-SHA1 over the big-endian 8-byte counter, then
    the standard dynamic-truncation offset/mask, reduced mod ``10**digits``.
    """
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = (
        (digest[offset] & 0x7F) << 24
        | (digest[offset + 1] & 0xFF) << 16
        | (digest[offset + 2] & 0xFF) << 8
        | (digest[offset + 3] & 0xFF)
    )
    return str(binary % (10**digits)).zfill(digits)


def _base32_decode(secret: str) -> bytes:
    cleaned = re.sub(r"[\s-]", "", secret).upper()
    if not cleaned or not re.fullmatch(r"[A-Z2-7]+=*", cleaned):
        raise _WorkerError("bad_totp_secret")
    padded = cleaned + "=" * (-len(cleaned) % 8)
    try:
        return base64.b32decode(padded)
    except (binascii.Error, ValueError) as exc:
        raise _WorkerError("bad_totp_secret") from exc


def _totp_code(seed: str, *, now: float | None = None) -> str:
    """RFC 6238 TOTP: SHA-1, a fixed 30-second step from the Unix epoch,
    six digits. ``now`` is an injectable clock (seconds since the epoch)
    so this stays a pure function -- production leaves it at `None`
    (real wall-clock time); tests pin it to the RFC 6238 Appendix B
    vector timestamps.
    """
    key = _base32_decode(seed)
    when = time.time() if now is None else now
    counter = int(when // _TOTP_STEP_SECONDS)
    return _hotp(key, counter, digits=_TOTP_DIGITS)


# --- Gmail OTP: nothing in the vault; read live via gws, fully inside
# this process -- the broker never sees a message id, a From header, a
# subject, a body, or the extracted code, only this function's final
# resolved string. ---


def _trusted_executable(path: Path, *, stage: str = "gws_failed") -> Path:
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except OSError as exc:
        raise _WorkerError(stage) from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & (stat.S_IWGRP | stat.S_IWOTH)
        or not os.access(resolved, os.X_OK)
    ):
        raise _WorkerError(stage)
    return resolved


def _child_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("MACOS_HARNESS_CRED_")
    }


def _native_gws_source(
    *,
    launchers: tuple[Path, ...] = _GWS_LAUNCHER_CANDIDATES,
) -> Path:
    for launcher in launchers:
        try:
            resolved = launcher.resolve(strict=True)
            return _trusted_executable(resolved.parent / "bin" / "gws")
        except (OSError, _WorkerError):
            continue
    raise _WorkerError("gws_failed")


@contextmanager
def _pinned_gws_environment(
    *,
    launchers: tuple[Path, ...] = _GWS_LAUNCHER_CANDIDATES,
    guard_lib: Path = _GWS_GUARD_LIB,
) -> Iterator[Mapping[str, str]]:
    _trusted_executable(guard_lib)
    with tempfile.TemporaryDirectory(prefix="macos-harness-gws-bin-") as raw:
        directory = Path(raw)
        directory.chmod(0o700)
        destination = directory / "gws"
        try:
            os.link(_native_gws_source(launchers=launchers), destination)
        except OSError:
            raise _WorkerError("gws_failed") from None
        _trusted_executable(destination)
        environment = _child_env()
        environment.update(
            {
                "GWS_TEST_MODE": "1",
                "GWS_TEST_REAL": str(destination),
                "PATH": _SYSTEM_PATH,
            }
        )
        yield MappingProxyType(environment)

@dataclass(frozen=True, slots=True)
class _Gws:
    """Run one fixed Gmail wrapper with bounded output and lifetime."""

    binary: Path = _GWS_BIN
    timeout: float = _GWS_TIMEOUT_S
    profile: str = _GWS_DEFAULT_PROFILE
    environment: Mapping[str, str] | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        expected = _GWS_PROFILE_BINS.get(self.profile)
        if expected is None:
            raise _WorkerError("gws_failed")
        if self.binary in _GWS_PROFILE_BINS.values() and self.binary != expected:
            object.__setattr__(self, "binary", expected)

    def for_profile(self, profile: str) -> _Gws:
        expected = _GWS_PROFILE_BINS.get(profile)
        if expected is None:
            raise _WorkerError("gws_failed")
        binary = expected if self.binary in _GWS_PROFILE_BINS.values() else self.binary
        return _Gws(
            binary=binary,
            timeout=self.timeout,
            profile=profile,
            environment=self.environment,
        )

    def with_environment(self, environment: Mapping[str, str]) -> _Gws:
        return _Gws(
            binary=self.binary,
            timeout=self.timeout,
            profile=self.profile,
            environment=environment,
        )

    def __call__(self, args: list[str]) -> Mapping[str, object]:
        global _ACTIVE_GWS_PROCESS
        _trusted_executable(self.binary)
        try:
            with _defer_termination():
                process = subprocess.Popen(
                    [str(self.binary), *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=dict(self.environment) if self.environment is not None else _child_env(),
                    start_new_session=True,
                )
                _ACTIVE_GWS_PROCESS = process
        except OSError as exc:
            raise _WorkerError("gws_failed") from exc
        captured = bytearray()
        overflow = threading.Event()

        def drain() -> None:
            pipe = process.stdout
            if pipe is None:
                return
            while True:
                chunk = pipe.read(min(64 * 1024, _MAX_GWS_OUTPUT_BYTES + 1 - len(captured)))
                if not chunk:
                    return
                captured.extend(chunk)
                if len(captured) > _MAX_GWS_OUTPUT_BYTES:
                    overflow.set()
                    _kill_process_group(process.pid)
                    return

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            try:
                returncode = process.wait(timeout=self.timeout)
            except subprocess.TimeoutExpired as exc:
                _kill_process_group(process.pid)
                try:
                    process.wait(timeout=_REAP_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    pass
                reader.join(_REAP_TIMEOUT_S)
                raise _WorkerError("gws_failed") from exc
            reader.join(_REAP_TIMEOUT_S)
            if reader.is_alive():
                _kill_process_group(process.pid)
                try:
                    process.wait(timeout=_REAP_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    pass
                raise _WorkerError("gws_failed")
            _kill_process_group(process.pid)
            if returncode != 0 or overflow.is_set():
                raise _WorkerError("gws_failed")
            try:
                parsed = json.loads(captured.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise _WorkerError("gws_failed") from exc
            if not isinstance(parsed, Mapping):
                raise _WorkerError("gws_failed")
            return parsed
        finally:
            _ACTIVE_GWS_PROCESS = None


@dataclass(frozen=True, slots=True)
class _GmailPolicy:
    mailbox: str
    sender: str
    subject: re.Pattern[str]
    body: re.Pattern[str]
    max_age: int
    profile: str


def _gmail_policy(job: Mapping[str, object]) -> _GmailPolicy:
    source = job.get("source")
    if not isinstance(source, Mapping) or set(source) != _GMAIL_SOURCE_KEYS:
        raise _WorkerError("bad_job")
    mailbox = source.get("mailbox")
    sender = source.get("sender")
    subject_pattern = source.get("subject_regex")
    body_pattern = source.get("body_regex")
    max_age = source.get("max_age_seconds")
    profile = source.get("profile")
    if (
        not _opaque(mailbox, 254)
        or not _opaque(sender, 254)
        or not _opaque(subject_pattern, 512)
        or not _opaque(body_pattern, 512)
        or isinstance(max_age, bool)
        or not isinstance(max_age, int)
        or not 0 < max_age <= _MAX_AGE_SECONDS_CAP
        or not isinstance(profile, str)
        or profile not in _GWS_PROFILE_BINS
    ):
        raise _WorkerError("bad_job")
    try:
        subject_re = re.compile(str(subject_pattern))
        body_re = re.compile(str(body_pattern))
    except re.error as exc:
        raise _WorkerError("bad_job") from exc
    if set(body_re.groupindex) != {"code"} or body_re.groups != 1 or subject_re.groups != 0:
        raise _WorkerError("bad_job")
    return _GmailPolicy(
        mailbox=str(mailbox),
        sender=str(sender),
        subject=subject_re,
        body=body_re,
        max_age=max_age,
        profile=profile,
    )
def _gmail_header(payload: Mapping[str, object], name: str) -> str | None:
    headers = payload.get("headers")
    if not isinstance(headers, list):
        return None
    lowered = name.casefold()
    for header in headers:
        if isinstance(header, Mapping) and str(header.get("name", "")).casefold() == lowered:
            value = header.get("value")
            return value[:_MAX_HEADER_CHARS] if isinstance(value, str) else None
    return None


def _from_address(payload: Mapping[str, object]) -> str | None:
    """The single mailbox this message's ``From`` header actually claims.

    A Gmail ``from:`` search term matches display names and aliases, so
    it narrows the candidate set but proves nothing. This is the proof:
    the header is parsed, must name exactly one mailbox, and that
    mailbox must be the configured sender.
    """
    header = _gmail_header(payload, "From")
    if header is None:
        return None
    parsed = getaddresses([header])
    if len(parsed) != 1:
        return None
    address = parsed[0][1].strip().casefold()
    return address or None


def _decode_gmail_body(data: str) -> str | None:
    clipped = data[:_MAX_BODY_B64]
    padded = clipped + "=" * (-len(clipped) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError):
        return None
    return raw.decode("utf-8", errors="replace")


#: Element content a reader never sees, and the void elements that never
#: close. ``noscript`` is here because ego drives a browser with
#: scripting on, so its content is precisely what the reader does *not*
#: get.
_UNRENDERED_TAGS = frozenset({"script", "style", "head", "title", "template", "noscript"})
_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_WHITESPACE = re.compile(r"\s+")
_HIDDEN_STYLE = ("display:none", "visibility:hidden")


def _is_hidden(attrs: list[tuple[str, str | None]]) -> bool:
    """Whether this start tag hides its own subtree from the reader."""
    for name, value in attrs:
        lowered = name.lower()
        if lowered == "hidden":
            return True
        text = _WHITESPACE.sub("", value or "").lower()
        if lowered == "aria-hidden" and text == "true":
            return True
        if lowered == "style" and any(rule in text for rule in _HIDDEN_STYLE):
            return True
    return False


class _VisibleText(HTMLParser):
    """The text an HTML part actually shows a reader, and nothing else.

    A one-time-code email is markup, and markup carries text the
    recipient never sees: a decoy in a ``display:none`` div, another
    code in a ``<script>`` block or a ``<head>``, an ``aria-hidden``
    duplicate. Matching the raw source would let any of those be chosen
    over the real code, so the pattern runs over the rendered
    approximation instead -- entities resolved (``convert_charrefs``),
    unrendered and hidden subtrees dropped, tag boundaries treated as
    whitespace, and whitespace runs collapsed the way a browser
    collapses them.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._open: list[tuple[str, bool]] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._chunks.append(" ")
        if tag in _VOID_TAGS:
            return
        hidden = tag in _UNRENDERED_TAGS or _is_hidden(attrs)
        self._open.append((tag, hidden))
        self._hidden += hidden

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        # Close to the nearest matching open tag, the way a parser
        # recovers from markup that never closed what it opened.
        self._chunks.append(" ")
        for index in range(len(self._open) - 1, -1, -1):
            if self._open[index][0] == tag:
                self._hidden -= sum(hidden for _, hidden in self._open[index:])
                del self._open[index:]
                return

    def handle_data(self, data: str) -> None:
        if self._hidden == 0:
            self._chunks.append(data)

    def text(self) -> str:
        return _WHITESPACE.sub(" ", "".join(self._chunks)).strip()


def _visible_text(markup: str) -> str:
    parser = _VisibleText()
    parser.feed(markup)
    parser.close()
    return parser.text()


def _gmail_part_text(part: Mapping[str, object]) -> tuple[str, str] | None:
    """One inline text part as ``(mime, text)``, or `None`.

    Only ``text/plain`` and ``text/html`` bodies count, and only when
    they are the message itself: a part with a filename or an
    ``attachmentId`` is an attachment, and an attachment is never a
    place to look for a login code.
    """
    mime = part.get("mimeType")
    if mime not in _TEXT_MIME or part.get("filename"):
        return None
    body = part.get("body")
    if not isinstance(body, Mapping) or body.get("attachmentId"):
        return None
    data = body.get("data")
    if not isinstance(data, str) or not data:
        return None
    text = _decode_gmail_body(data)
    return None if text is None else (mime, text)


def _gmail_body_text(payload: Mapping[str, object]) -> str:
    """The message's readable text: ``text/plain``, or the *visible* text
    of ``text/html`` when there is no plain part at all.

    Bounded on every axis a hostile or merely enormous message could
    stretch -- parts walked, characters per flavour, base64 decoded --
    so the caller's regex always runs over a small, fixed-ceiling
    string.
    """
    texts: dict[str, list[str]] = {mime: [] for mime in _TEXT_MIME}
    sizes = dict.fromkeys(_TEXT_MIME, 0)
    queue: list[object] = [payload]
    cursor = 0
    while cursor < len(queue) and cursor < _MAX_MIME_PARTS:
        part = queue[cursor]
        cursor += 1
        if not isinstance(part, Mapping):
            continue
        found = _gmail_part_text(part)
        if found is not None:
            mime, text = found
            room = _MAX_BODY_CHARS - sizes[mime]
            if room > 0:
                texts[mime].append(text[:room])
                sizes[mime] += min(len(text), room)
        children = part.get("parts")
        if isinstance(children, list):
            queue.extend(children[:_MAX_MIME_PARTS])
    plain = "\n".join(texts["text/plain"])
    return plain or _visible_text("\n".join(texts["text/html"]))


def _gmail_candidate_code(
    payload: Mapping[str, object], policy: _GmailPolicy
) -> tuple[str | None, str]:
    """Return a code and a fixed, redacted matching stage."""
    subject = _gmail_header(payload, "Subject") or ""
    try:
        with _bounded(_REGEX_TIMEOUT_S):
            if policy.subject.search(subject) is None:
                return None, "gmail_subject"
            text = _gmail_body_text(payload)
            found: set[str] = set()
            for match in policy.body.finditer(text):
                code = match.group("code")
                if not isinstance(code, str) or _CODE.fullmatch(code) is None:
                    return None, "gmail_body"
                found.add(code)
                if len(found) > 1:
                    return None, "gmail_body"
    except _Expired:
        return None, "gmail_body"
    return (found.pop(), "") if found else (None, "gmail_body")


def _gmail_code(payload: Mapping[str, object], policy: _GmailPolicy) -> str | None:
    """The one code this message offers, or None if it offers anything else."""
    return _gmail_candidate_code(payload, policy)[0]

def _gmail_code_for(
    policy: _GmailPolicy,
    *,
    run_gws: _GwsRunner,
    now: float | None,
) -> str:
    """Resolve the newest code under one reviewed gws profile."""
    selected = run_gws
    if isinstance(run_gws, _Gws):
        selected = run_gws.for_profile(policy.profile)

    def call(args: list[str]) -> Mapping[str, object]:
        try:
            return selected(args)
        except _WorkerError as exc:
            if exc.args and exc.args[0] == "gws_failed":
                raise _WorkerError("gmail_authentication") from None
            raise

    profile = call(
        [
            "gmail",
            "users",
            "getProfile",
            "--params",
            json.dumps({"userId": "me"}),
            "--format",
            "json",
        ]
    )
    email = profile.get("emailAddress")
    if not isinstance(email, str):
        raise _WorkerError("gmail_authentication")
    if email.strip().casefold() != policy.mailbox.strip().casefold():
        raise _WorkerError("gmail_mailbox")

    listing = call(
        [
            "gmail",
            "users",
            "messages",
            "list",
            "--params",
            json.dumps(
                {
                    "userId": "me",
                    "q": f"from:{policy.sender}",
                    "maxResults": _GMAIL_CANDIDATE_LIMIT,
                }
            ),
            "--format",
            "json",
        ]
    )
    entries = listing.get("messages")
    if not isinstance(entries, list):
        raise _WorkerError("gmail_sender")
    ids = [
        entry["id"]
        for entry in entries[:_GMAIL_CANDIDATE_LIMIT]
        if isinstance(entry, Mapping) and isinstance(entry.get("id"), str)
    ]
    if not ids:
        raise _WorkerError("gmail_sender")

    now_s = time.time() if now is None else now
    wanted_sender = policy.sender.strip().casefold()
    best: tuple[int, str] | None = None
    furthest_failure: tuple[int, str] | None = None
    failure_rank = {
        "gmail_sender": 1,
        "gmail_age": 2,
        "gmail_subject": 3,
        "gmail_body": 4,
    }
    allowed_age = policy.max_age
    for message_id in ids:
        message = call(
            [
                "gmail",
                "users",
                "messages",
                "get",
                "--params",
                json.dumps({"userId": "me", "id": message_id, "format": "full"}),
                "--format",
                "json",
            ]
        )
        internal_date = message.get("internalDate")
        if isinstance(internal_date, bool) or not isinstance(internal_date, (str, int)):
            candidate_failure = "gmail_age"
        else:
            try:
                stamp_ms = int(internal_date)
            except (TypeError, ValueError):
                candidate_failure = "gmail_age"
            else:
                age = now_s - stamp_ms / 1000.0
                if not (-_CLOCK_SKEW_S <= age <= allowed_age):
                    candidate_failure = "gmail_age"
                else:
                    payload = message.get("payload")
                    if not isinstance(payload, Mapping):
                        candidate_failure = "gmail_body"
                    elif _from_address(payload) != wanted_sender:
                        candidate_failure = "gmail_sender"
                    else:
                        code, candidate_failure = _gmail_candidate_code(payload, policy)
                        if code is not None:
                            if best is None or stamp_ms > best[0]:
                                best = (stamp_ms, code)
                            continue
        rank = failure_rank[candidate_failure]
        if furthest_failure is None or rank > furthest_failure[0]:
            furthest_failure = (rank, candidate_failure)

    if best is None:
        raise _WorkerError(
            furthest_failure[1] if furthest_failure is not None else "gmail_sender"
        )
    return best[1]
@dataclass(frozen=True, slots=True)
class _MessagesPolicy:
    handle: str
    service: str
    body: re.Pattern[str]
    max_age: int


def _messages_policy(job: Mapping[str, object]) -> _MessagesPolicy:
    source = job.get("source")
    if not isinstance(source, Mapping) or set(source) != _MESSAGES_SOURCE_KEYS:
        raise _WorkerError("bad_job")
    handle = source.get("handle")
    service = source.get("service")
    body_pattern = source.get("body_regex")
    max_age = source.get("max_age_seconds")
    if (
        not _opaque(handle, _MESSAGES_HANDLE_LIMIT)
        or not isinstance(handle, str)
        or handle.strip() != handle
        or not isinstance(service, str)
        or service not in _MESSAGES_SERVICES
        or not _opaque(body_pattern, 512)
        or isinstance(max_age, bool)
        or not isinstance(max_age, int)
        or not 0 < max_age <= _MAX_AGE_SECONDS_CAP
    ):
        raise _WorkerError("bad_job")
    if _QUANTIFIED_GROUP.search(str(body_pattern)) or _BACKREFERENCE.search(str(body_pattern)):
        raise _WorkerError("bad_job")
    try:
        body = re.compile(str(body_pattern))
    except re.error as exc:
        raise _WorkerError("bad_job") from exc
    if set(body.groupindex) != {"code"} or body.groups != 1:
        raise _WorkerError("bad_job")
    return _MessagesPolicy(handle=handle, service=service, body=body, max_age=max_age)


@dataclass(frozen=True, slots=True)
class _MessagesArchiveObject:
    kind: str
    text: str | None = None


class _MessagesArchiveError(Exception):
    pass


class _MessagesTypedStream:
    """Bounded reader for the one legacy NSAttributedString envelope Messages writes."""

    _INTEGER_2 = 0x81
    _INTEGER_4 = 0x82
    _FLOAT = 0x83
    _NEW = 0x84
    _NIL = 0x85
    _END = 0x86
    _FIRST_REF = -110
    _ATTRIBUTED_CLASSES = frozenset({"NSAttributedString", "NSMutableAttributedString"})
    _STRING_CLASSES = frozenset({"NSString", "NSMutableString"})
    _OPAQUE_CLASSES = frozenset(
        {"NSDictionary", "NSMutableDictionary", "NSData", "NSMutableData", "NSNumber", "NSValue", "NSObject"}
    )

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._cursor = 0
        self._order = "big"
        self._strings: list[bytes] = []
        self._objects: list[str | _MessagesArchiveObject | None] = []
        self._values = 0

    def text(self) -> str:
        self._read_header()
        encoding, values = self._read_typed_values(0)
        if encoding != "@" or len(values) != 1:
            raise _MessagesArchiveError
        root = values[0]
        if not isinstance(root, _MessagesArchiveObject) or root.kind != "attributed" or root.text is None:
            raise _MessagesArchiveError
        if self._cursor != len(self._data):
            raise _MessagesArchiveError
        return root.text

    def _read_header(self) -> None:
        if self._read_integer(False) != 4 or self._read_integer(False) != 11:
            raise _MessagesArchiveError
        signature = self._read_exact(11)
        if signature == b"typedstream":
            self._order = "big"
        elif signature == b"streamtyped":
            self._order = "little"
        else:
            raise _MessagesArchiveError
        version = self._read_integer(False)
        if not 0 < version <= 10_000:
            raise _MessagesArchiveError

    def _read_exact(self, size: int) -> bytes:
        if size < 0 or size > len(self._data) - self._cursor:
            raise _MessagesArchiveError
        stop = self._cursor + size
        value = self._data[self._cursor:stop]
        self._cursor = stop
        return value

    def _read_head(self) -> int:
        return self._read_exact(1)[0]

    @staticmethod
    def _signed(value: int) -> int:
        return value - 256 if value >= 128 else value

    def _read_integer(self, signed: bool) -> int:
        return self._read_integer_head(signed, self._read_head())

    def _read_integer_head(self, signed: bool, head: int) -> int:
        signed_head = self._signed(head)
        if not -128 <= signed_head <= -111:
            return signed_head if signed else head
        if head == self._INTEGER_2:
            return int.from_bytes(self._read_exact(2), self._order, signed=signed)
        if head == self._INTEGER_4:
            return int.from_bytes(self._read_exact(4), self._order, signed=signed)
        raise _MessagesArchiveError

    def _append_string(self, value: bytes) -> None:
        if len(self._strings) >= _MESSAGES_ARCHIVE_OBJECT_LIMIT:
            raise _MessagesArchiveError
        self._strings.append(value)

    def _append_object(self, value: str | _MessagesArchiveObject | None) -> int:
        if len(self._objects) >= _MESSAGES_ARCHIVE_OBJECT_LIMIT:
            raise _MessagesArchiveError
        self._objects.append(value)
        return len(self._objects) - 1

    def _reference(self, table: list[object], value: int) -> object:
        index = value - self._FIRST_REF
        if value < self._FIRST_REF or not 0 <= index < len(table):
            raise _MessagesArchiveError
        item = table[index]
        if item is None:
            raise _MessagesArchiveError
        return item

    def _read_unshared_string(self) -> bytes | None:
        head = self._read_head()
        if head == self._NIL:
            return None
        size = self._read_integer_head(False, head)
        if size < 0 or size > _MESSAGES_ATTRIBUTED_BODY_BYTES:
            raise _MessagesArchiveError
        return self._read_exact(size)

    def _read_shared_string(self) -> bytes | None:
        head = self._read_head()
        if head == self._NIL:
            return None
        if head == self._NEW:
            value = self._read_unshared_string()
            if value is None:
                raise _MessagesArchiveError
            self._append_string(value)
            return value
        reference = self._read_integer_head(True, head)
        value = self._reference(self._strings, reference)
        if not isinstance(value, bytes):
            raise _MessagesArchiveError
        return value

    def _read_class(self, depth: int) -> str:
        if depth > _MESSAGES_ARCHIVE_DEPTH_LIMIT:
            raise _MessagesArchiveError
        head = self._read_head()
        classes: list[str] = []
        while head == self._NEW:
            raw_name = self._read_shared_string()
            if raw_name is None or len(raw_name) > _MESSAGES_ARCHIVE_TYPE_LIMIT:
                raise _MessagesArchiveError
            try:
                name = raw_name.decode("ascii")
            except UnicodeDecodeError as exc:
                raise _MessagesArchiveError from exc
            self._read_integer(True)
            classes.append(name)
            if len(classes) > _MESSAGES_ARCHIVE_DEPTH_LIMIT:
                raise _MessagesArchiveError
            head = self._read_head()
        referenced: str | None = None
        if head != self._NIL:
            value = self._reference(self._objects, self._read_integer_head(True, head))
            if not isinstance(value, str):
                raise _MessagesArchiveError
            referenced = value
        for name in classes:
            self._append_object(name)
        primary = classes[0] if classes else referenced
        if primary is None:
            raise _MessagesArchiveError
        return primary

    @staticmethod
    def _split_type_encodings(encoding: str) -> tuple[str, ...]:
        values: list[str] = []
        index = 0
        simple = frozenset("cCsSiIlLQqfd+*%:#@!")
        while index < len(encoding):
            start = index
            token = encoding[index]
            if token in simple:
                index += 1
            elif token in "[{":
                closing = "]" if token == "[" else "}"
                depth = 1
                index += 1
                while index < len(encoding) and depth:
                    current = encoding[index]
                    if current == token:
                        depth += 1
                    elif current == closing:
                        depth -= 1
                    index += 1
                if depth:
                    raise _MessagesArchiveError
            else:
                raise _MessagesArchiveError
            values.append(encoding[start:index])
            if len(values) > _MESSAGES_ARCHIVE_TYPE_LIMIT:
                raise _MessagesArchiveError
        if not values:
            raise _MessagesArchiveError
        return tuple(values)

    def _read_typed_values(self, depth: int) -> tuple[str, list[object]]:
        if depth > _MESSAGES_ARCHIVE_DEPTH_LIMIT:
            raise _MessagesArchiveError
        raw_encoding = self._read_shared_string()
        if raw_encoding is None or not 0 < len(raw_encoding) <= _MESSAGES_ARCHIVE_TYPE_LIMIT:
            raise _MessagesArchiveError
        try:
            encoding = raw_encoding.decode("ascii")
        except UnicodeDecodeError as exc:
            raise _MessagesArchiveError from exc
        values = [self._read_value(item, depth + 1) for item in self._split_type_encodings(encoding)]
        return encoding, values

    def _read_value(self, encoding: str, depth: int) -> object:
        if depth > _MESSAGES_ARCHIVE_DEPTH_LIMIT:
            raise _MessagesArchiveError
        self._values += 1
        if self._values > _MESSAGES_ARCHIVE_VALUE_LIMIT:
            raise _MessagesArchiveError
        if encoding in {"C", "c"}:
            value = self._read_head()
            return self._signed(value) if encoding == "c" else value
        if encoding in {"S", "I", "L", "Q"}:
            return self._read_integer(False)
        if encoding in {"s", "i", "l", "q"}:
            return self._read_integer(True)
        if encoding in {"f", "d"}:
            head = self._read_head()
            if head != self._FLOAT:
                return self._read_integer_head(True, head)
            width = 4 if encoding == "f" else 8
            return self._read_exact(width)
        if encoding == "+":
            raw = self._read_unshared_string()
            if raw is None or len(raw) > _MAX_BODY_CHARS:
                raise _MessagesArchiveError
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _MessagesArchiveError from exc
        if encoding == "*":
            return self._read_cstring()
        if encoding in {"%", ":"}:
            raw = self._read_shared_string()
            if raw is None:
                return None
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _MessagesArchiveError from exc
        if encoding == "#":
            return self._read_class(depth + 1)
        if encoding == "@":
            return self._read_object(depth + 1)
        if encoding == "!":
            return None
        if encoding.startswith("["):
            return self._read_array(encoding, depth + 1)
        if encoding.startswith("{"):
            return self._read_struct(encoding, depth + 1)
        raise _MessagesArchiveError

    def _read_cstring(self) -> str | None:
        head = self._read_head()
        if head == self._NIL:
            return None
        if head == self._NEW:
            raw = self._read_shared_string()
            if raw is None:
                raise _MessagesArchiveError
            try:
                value = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _MessagesArchiveError from exc
            self._append_object(value)
            return value
        value = self._reference(self._objects, self._read_integer_head(True, head))
        if not isinstance(value, str):
            raise _MessagesArchiveError
        return value

    def _read_array(self, encoding: str, depth: int) -> None:
        inner = encoding[1:-1]
        split = 0
        while split < len(inner) and inner[split].isdigit():
            split += 1
        if split == 0 or split == len(inner):
            raise _MessagesArchiveError
        count = int(inner[:split])
        element = inner[split:]
        if count > _MESSAGES_ARCHIVE_VALUE_LIMIT:
            raise _MessagesArchiveError
        if element in {"c", "C"}:
            self._read_exact(count)
            return
        for _ in range(count):
            self._read_value(element, depth + 1)

    def _read_struct(self, encoding: str, depth: int) -> None:
        inner = encoding[1:-1]
        fields = inner.split("=", 1)[-1]
        for item in self._split_type_encodings(fields):
            self._read_value(item, depth + 1)

    def _read_object(self, depth: int) -> _MessagesArchiveObject | None:
        if depth > _MESSAGES_ARCHIVE_DEPTH_LIMIT:
            raise _MessagesArchiveError
        head = self._read_head()
        if head == self._NIL:
            return None
        if head != self._NEW:
            value = self._reference(self._objects, self._read_integer_head(True, head))
            if not isinstance(value, _MessagesArchiveObject):
                raise _MessagesArchiveError
            return value
        index = self._append_object(None)
        class_name = self._read_class(depth + 1)
        if class_name in self._STRING_CLASSES:
            value = self._read_string_object(depth + 1)
        elif class_name in self._ATTRIBUTED_CLASSES:
            value = self._read_attributed_object(depth + 1)
        elif class_name in self._OPAQUE_CLASSES:
            self._skip_object_body(depth + 1)
            value = _MessagesArchiveObject("opaque")
        else:
            raise _MessagesArchiveError
        if self._read_head() != self._END:
            raise _MessagesArchiveError
        self._objects[index] = value
        return value

    def _read_string_object(self, depth: int) -> _MessagesArchiveObject:
        encoding, values = self._read_typed_values(depth + 1)
        if encoding != "+" or len(values) != 1 or not isinstance(values[0], str):
            raise _MessagesArchiveError
        text = values[0]
        if not 0 < len(text) <= _MAX_BODY_CHARS:
            raise _MessagesArchiveError
        return _MessagesArchiveObject("string", text)

    def _read_attributed_object(self, depth: int) -> _MessagesArchiveObject:
        encoding, values = self._read_typed_values(depth + 1)
        if encoding != "@" or len(values) != 1:
            raise _MessagesArchiveError
        string = values[0]
        if not isinstance(string, _MessagesArchiveObject) or string.kind != "string" or string.text is None:
            raise _MessagesArchiveError
        units = len(string.text.encode("utf-16-le")) // 2
        offset = 0
        references: set[int] = set()
        while offset < units:
            encoding, values = self._read_typed_values(depth + 1)
            if encoding not in {"is", "iI"} or len(values) != 2 or not all(isinstance(value, int) for value in values):
                raise _MessagesArchiveError
            reference, length = values
            if reference < 0 or length <= 0 or length > units - offset:
                raise _MessagesArchiveError
            if reference not in references:
                if len(references) >= _MESSAGES_ARCHIVE_OBJECT_LIMIT:
                    raise _MessagesArchiveError
                attribute_encoding, attributes = self._read_typed_values(depth + 1)
                if attribute_encoding != "@" or len(attributes) != 1:
                    raise _MessagesArchiveError
                attribute = attributes[0]
                if attribute is not None and (
                    not isinstance(attribute, _MessagesArchiveObject) or attribute.kind != "opaque"
                ):
                    raise _MessagesArchiveError
                references.add(reference)
            offset += length
        return _MessagesArchiveObject("attributed", string.text)

    def _skip_object_body(self, depth: int) -> None:
        while self._cursor < len(self._data) and self._data[self._cursor] != self._END:
            self._read_typed_values(depth + 1)
        if self._cursor >= len(self._data):
            raise _MessagesArchiveError


def _bounded_binary_plist(blob: bytes) -> bool:
    if len(blob) < 40 or not blob.startswith(b"bplist00"):
        return False
    trailer = blob[-32:]
    offset_size = trailer[6]
    reference_size = trailer[7]
    object_count = int.from_bytes(trailer[8:16], "big")
    top_object = int.from_bytes(trailer[16:24], "big")
    offset_table = int.from_bytes(trailer[24:32], "big")
    before_trailer = len(blob) - 32
    return (
        1 <= offset_size <= 8
        and 1 <= reference_size <= 8
        and 1 <= object_count <= _MESSAGES_ARCHIVE_OBJECT_LIMIT
        and 0 <= top_object < object_count
        and 8 <= offset_table < before_trailer
        and object_count <= (before_trailer - offset_table) // offset_size
    )


def _keyed_attributed_text(blob: bytes) -> str | None:
    if not _bounded_binary_plist(blob):
        return None
    try:
        archive = plistlib.loads(blob)
    except (TypeError, ValueError):
        return None
    if (
        not isinstance(archive, dict)
        or set(archive) != {"$archiver", "$version", "$objects", "$top"}
        or archive.get("$archiver") != "NSKeyedArchiver"
        or archive.get("$version") != 100_000
    ):
        return None
    objects = archive.get("$objects")
    top = archive.get("$top")
    if (
        not isinstance(objects, list)
        or not 1 <= len(objects) <= _MESSAGES_ARCHIVE_OBJECT_LIMIT
        or not isinstance(top, dict)
        or set(top) != {"root"}
    ):
        return None

    def object_for(value: object) -> object | None:
        if not isinstance(value, plistlib.UID):
            return None
        index = value.data
        if not isinstance(index, int) or not 0 <= index < len(objects):
            return None
        return objects[index]

    root = object_for(top.get("root"))
    if not isinstance(root, dict) or not {"$class", "NS.string"} <= set(root) or len(root) > 8:
        return None
    class_info = object_for(root.get("$class"))
    if not isinstance(class_info, dict) or class_info.get("$classname") not in {
        "NSAttributedString", "NSMutableAttributedString"
    }:
        return None
    classes = class_info.get("$classes")
    if not isinstance(classes, list) or not 1 <= len(classes) <= _MESSAGES_ARCHIVE_DEPTH_LIMIT:
        return None
    text = object_for(root.get("NS.string"))
    if not isinstance(text, str) or not 0 < len(text) <= _MAX_BODY_CHARS:
        return None
    return text


def _messages_attributed_text(value: object) -> str | None:
    if not isinstance(value, bytes) or not 0 < len(value) <= _MESSAGES_ATTRIBUTED_BODY_BYTES:
        return None
    if value.startswith(b"bplist00"):
        return _keyed_attributed_text(value)
    if value.startswith((b"\x04\x0btypedstream", b"\x04\x0bstreamtyped")):
        try:
            return _MessagesTypedStream(value).text()
        except _MessagesArchiveError:
            return None
    return None


_MESSAGES_ROW_IDS_QUERY = """
SELECT message.ROWID, message.date
FROM message
JOIN handle ON handle.ROWID = message.handle_id
WHERE handle.id COLLATE BINARY = ? COLLATE BINARY
  AND message.is_from_me = 0
  AND message.service COLLATE BINARY = ? COLLATE BINARY
  AND (handle.service IS NULL OR handle.service COLLATE BINARY = ? COLLATE BINARY)
  AND message.date >= ?
  AND message.date <= ?
ORDER BY message.date DESC, message.ROWID DESC
LIMIT ?
"""
_MESSAGES_BODY_QUERY = """
SELECT text, CASE WHEN text IS NULL THEN attributedBody ELSE NULL END
FROM message
WHERE ROWID = ?
"""


def _messages_snapshot(
    policy: _MessagesPolicy,
    *,
    now: float | None,
    database: Path,
) -> list[tuple[int, object, object]]:
    if now is None:
        now_ns = time.time_ns() - _COREDATA_EPOCH_NS
    else:
        if isinstance(now, bool) or not isinstance(now, (int, float)):
            raise _WorkerError("messages_unavailable")
        try:
            now_ns = int(float(now) * 1_000_000_000) - _COREDATA_EPOCH_NS
        except (OverflowError, ValueError):
            raise _WorkerError("messages_unavailable") from None
    lower = now_ns - policy.max_age * 1_000_000_000
    upper = now_ns + int(_CLOCK_SKEW_S * 1_000_000_000)
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            database.as_uri() + "?mode=ro",
            uri=True,
            timeout=_MESSAGES_DB_TIMEOUT_S,
            isolation_level=None,
        )
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MESSAGES_ATTRIBUTED_BODY_BYTES)
        connection.execute("PRAGMA temp_store = MEMORY")
        connection.execute("PRAGMA query_only = ON")
        connection.execute(f"PRAGMA busy_timeout = {int(_MESSAGES_DB_TIMEOUT_S * 1000)}")
        connection.execute("BEGIN")
        deadline = time.monotonic() + _MESSAGES_DB_TIMEOUT_S

        def expired() -> int:
            return int(time.monotonic() >= deadline)

        connection.set_progress_handler(expired, _MESSAGES_PROGRESS_OPCODES)
        identities = connection.execute(
            _MESSAGES_ROW_IDS_QUERY,
            (
                policy.handle,
                policy.service,
                policy.service,
                lower,
                upper,
                _MESSAGES_CANDIDATE_LIMIT + 1,
            ),
        ).fetchall()
        if len(identities) > _MESSAGES_CANDIDATE_LIMIT:
            raise _WorkerError("messages_unavailable")
        rows: list[tuple[int, object, object]] = []
        previous_date: int | None = None
        for identity in identities:
            if not isinstance(identity, tuple) or len(identity) != 2:
                raise _WorkerError("messages_unavailable")
            rowid, stamp = identity
            if type(rowid) is not int or type(stamp) is not int:
                raise _WorkerError("messages_unavailable")
            if previous_date is not None and stamp > previous_date:
                raise _WorkerError("messages_unavailable")
            previous_date = stamp
            body_rows = connection.execute(_MESSAGES_BODY_QUERY, (rowid,)).fetchall()
            if len(body_rows) != 1 or not isinstance(body_rows[0], tuple) or len(body_rows[0]) != 2:
                raise _WorkerError("messages_unavailable")
            text, attributed = body_rows[0]
            rows.append((stamp, text, attributed))
        return rows
    except (OSError, OverflowError, ValueError, sqlite3.Error):
        raise _WorkerError("messages_unavailable") from None
    finally:
        if connection is not None:
            try:
                connection.set_progress_handler(None, 0)
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            connection.close()


def _messages_row_text(text: object, attributed: object) -> str:
    if text is None:
        decoded = _messages_attributed_text(attributed)
        if decoded is None:
            raise _WorkerError("messages_unavailable")
        return decoded
    if not isinstance(text, str) or not 0 < len(text) <= _MAX_BODY_CHARS:
        raise _WorkerError("messages_unavailable")
    return text


def _messages_candidate_code(text: str, policy: _MessagesPolicy) -> str | None:
    found: set[str] = set()
    try:
        with _bounded(_REGEX_TIMEOUT_S):
            for match in policy.body.finditer(text):
                code = match.group("code")
                if not isinstance(code, str) or _CODE.fullmatch(code) is None:
                    raise _WorkerError("messages_unavailable")
                found.add(code)
                if len(found) > 1:
                    raise _WorkerError("messages_unavailable")
    except _Expired:
        raise _WorkerError("messages_unavailable") from None
    return next(iter(found), None)


def _messages_code_for(
    policy: _MessagesPolicy,
    *,
    now: float | None = None,
    database: Path = _MESSAGES_DB,
) -> str:
    rows = _messages_snapshot(policy, now=now, database=database)
    newest: int | None = None
    codes: set[str] = set()
    for stamp, raw_text, attributed in rows:
        text = _messages_row_text(raw_text, attributed)
        code = _messages_candidate_code(text, policy)
        if code is None:
            continue
        if newest is None:
            newest = stamp
        if stamp != newest:
            break
        codes.add(code)
        if len(codes) > 1:
            raise _WorkerError("messages_unavailable")
    if newest is None or len(codes) != 1:
        raise _WorkerError("messages_unavailable")
    return next(iter(codes))


def _run_messages(policy: _MessagesPolicy, now: float | None) -> str:
    return _messages_code_for(policy, now=now)


_MessagesRunner = Callable[[_MessagesPolicy, float | None], str]
_MESSAGES: _MessagesRunner = _run_messages

# --- browser sink: an ego-browser task space the caller already owns,
# entered but never created and never closed, and one trusted CDP
# insertion into each proven field on one proven document. The value
# crosses into the child through a one-use FIFO; the script text below
# names only that FIFO's path and the stage file's.

#: The browser side's own bounds, in milliseconds.
#:
#: Nothing here used to have a bound at all: the only ceiling was this
#: process's 40-second `_BROWSER_TIMEOUT_S`, so one ego helper call that
#: hung for fifteen seconds was invisible, unattributed, and spent out of
#: the whole fill's budget. ego's own CDP timeout is ~15s, several of its
#: helpers are documented as able to hang a caller indefinitely
#: (`ego-toolkit.js`: "Bounded pageInfo(): a wedged tab must not hang the
#: caller forever"), and helper calls issued while another is in flight
#: *queue behind it* -- so abandoning a stalled call cannot recover this
#: script's ability to do anything else. Exiting can. Every step
#: therefore races a timer and a blown bound exits immediately with the
#: ``timeout_stage`` stage, which turns a 15-to-40 second silent stall
#: into a bounded, named refusal the caller can act on.
#:
#: `_ARM_DEADLINE_MS` is tighter because arming is measured at 0-1ms
#: (`Page.bringToFront`, measured by the ego toolkit's own arm audit
#: after `Page.captureScreenshot` was found to stall multi-second-to-15s
#: about one call in five). Two seconds is a 2000x margin on a healthy
#: arm, and refusing at two seconds is strictly better than the fill it
#: replaces: a fill that had to wait fifteen seconds for a compositor
#: frame is one to run again deliberately, not one to finish blindly.
#:
#: `_SCRIPT_BUDGET_MS` is the whole script's share of
#: `_BROWSER_TIMEOUT_S`, kept well under it so the script always reports
#: its own stage before this process would otherwise SIGKILL it and have
#: nothing to report.
_STEP_DEADLINE_MS = 5000
_ARM_DEADLINE_MS = 2000
_SCRIPT_BUDGET_MS = 30000


_BROWSER_SCRIPT = Template(
    r"""'use strict';
(async () => {
  const TARGET = $target;
  const ASSIGNMENTS = $assignments;
  const ORIGINS = $origins;
  const TYPES = $types;
  const FIFO = $fifo;
  const ALIVE_FIFO = $alive;
  const RESULT = $result;
  const OPERATION_ID = $operation_id;
  const STEP_MS = $step_ms;
  const ARM_MS = $arm_ms;
  const BUDGET_MS = $budget_ms;

  // The script's own budget for the work it controls. Reset once, after
  // the handoff, because the handoff is the one wait whose length belongs
  // to somebody else: a Gmail code takes as long as Gmail takes, and
  // charging that to the browser side would refuse a healthy fill for
  // being slow somewhere this script has no say over. The worker's
  // `_BROWSER_TIMEOUT_S` and the broker's per-kind deadline are what
  // bound the whole thing.
  let deadline = Date.now() + BUDGET_MS;

  // `fs` first, before anything can fail: it is both how the value
  // arrives and how a refusal is named, and a refusal nobody can name is
  // exactly the failure this script exists to stop reporting.
  let fs = null;
  try {
    fs = typeof process.getBuiltinModule === 'function'
      ? process.getBuiltinModule('node:fs')
      : (await import('node:fs')).default;
  } catch { /* no stage channel; the exit status still says "refused" */ }

  // The stage file is the only thing this script ever tells the worker,
  // and it can only ever hold one of the keywords written into the source
  // below -- never a URL, a selector, a page's text, or a value. The
  // worker refuses any token that is not already one of its own
  // compiled-in stages, so this channel cannot be widened from the page
  // side even in principle.
  let acted = 'no';
  const report = (state, stage = null) => {
    const payload = { version: 1, operation_id: OPERATION_ID, state, acted };
    if (state === 'failed') payload.stage = stage;
    try { if (fs) fs.writeFileSync(RESULT, JSON.stringify(payload)); } catch { /* unnamed, then */ }
  };
  class Refusal extends Error {
    constructor (stage) { super('refused'); this.stage = stage; }
  }
  const fail = (stage) => { throw new Refusal(stage); };
  let aliveFd = null;
  const aliveByte = Buffer.alloc(1);
  const sleepCell = new Int32Array(new SharedArrayBuffer(4));
  try { aliveFd = fs.openSync(ALIVE_FIFO, fs.constants.O_RDONLY | fs.constants.O_NONBLOCK); } catch {}
  const workerAlive = () => {
    if (!fs || aliveFd === null) return false;
    try { return fs.readSync(aliveFd, aliveByte, 0, 1, null) !== 0; }
    catch (error) { return !!error && (error.code === 'EAGAIN' || error.code === 'EWOULDBLOCK'); }
  };
  const finish = (code) => {
    try { if (fs && aliveFd !== null) fs.closeSync(aliveFd); } catch {}
    process.exit(code);
  };

  // Every await in this script goes through here. Two jobs: give the
  // step a wall-clock ceiling, and give whatever it throws the name of
  // the stage it threw in, so no failure reaches the worker anonymous.
  // The extra no-op catch on the work promise is not decoration: once
  // the timer has won the race, the abandoned call's own rejection would
  // otherwise be an unhandled rejection printing a Node stack trace.
  const step = async (stage, ms, work) => {
    let timer = null;
    const running = (async () => {
      try {
        if (!workerAlive()) throw new Refusal('sink_failed');
        const result = await work();
        if (!workerAlive()) throw new Refusal('sink_failed');
        return result;
      } catch (error) {
        throw error instanceof Refusal ? error : new Refusal(stage);
      }
    })();
    running.catch(() => {});
    try {
      return await Promise.race([
        running,
        new Promise((_, reject) => {
          const left = Math.min(ms, deadline - Date.now());
          timer = setTimeout(() => reject(new Refusal('timeout_stage')), Math.max(0, left));
        }),
      ]);
    } finally {
      if (timer !== null) clearTimeout(timer);
    }
  };

  try {
    // The ego-browser wrapper injects an already-hardened T plus the raw
    // helpers into this scope. Capture them the way the wrapper itself
    // does -- typeof-guarded, so a helper this build never injected is
    // undefined instead of a ReferenceError -- and fall back to the
    // local toolkit only when there is no wrapper to inherit T from.
    const H = {
      js: typeof js === 'undefined' ? undefined : js,
      cdp: typeof cdp === 'undefined' ? undefined : cdp,
      pageInfo: typeof pageInfo === 'undefined' ? undefined : pageInfo,
      listTabs: typeof listTabs === 'undefined' ? undefined : listTabs,
      switchTab: typeof switchTab === 'undefined' ? undefined : switchTab,
      listTaskSpaces: typeof listTaskSpaces === 'undefined' ? undefined : listTaskSpaces,
      switchTaskSpace: typeof switchTaskSpace === 'undefined' ? undefined : switchTaskSpace,
      wait: typeof wait === 'undefined' ? undefined : wait,
    };
    if (!H.cdp || !H.pageInfo || !H.listTaskSpaces || !H.listTabs || !H.switchTaskSpace || !H.switchTab) {
      fail('locate_space');
    }
    let TK = typeof T === 'undefined' ? null : T;
    if (!TK || typeof TK.attachTarget !== 'function') {
      const mod = await step('locate_space', STEP_MS, () => import($toolkit));
      const init = mod && mod.default && mod.default.init;
      if (typeof init !== 'function') fail('locate_space');
      TK = init(H);
    }
    if (!TK || typeof TK.attachTarget !== 'function') fail('locate_space');
    const attached = await step('locate_space', STEP_MS, () => TK.attachTarget({
      spaceId: TARGET.space_id,
      spaceName: TARGET.space_name,
      tabId: TARGET.tab_id,
    }));
    if (!attached || attached.attached !== true || attached.spaceId !== TARGET.space_id ||
        attached.spaceName !== TARGET.space_name || attached.tabId !== TARGET.tab_id) {
      fail('locate_space');
    }

    // One pageInfo, for the one thing only pageInfo reports: whether a
    // native dialog is holding this renderer. Page script does not run
    // while one is up, so every check below would stall rather than
    // answer -- and clicking it away is not this harness's call, because
    // nothing here can read what it says. Its own stage, deliberately
    // separate from the passkey handoff: an alert is a page blocking
    // itself, not a physical authenticator only a person can satisfy,
    // and conflating the two would tell an operator to go press a button
    // that is not there.
    const info = await step('origin', STEP_MS, () => H.pageInfo());
    if (info && info.dialog) fail('dialog_blocked');

    // Identity of the document, not merely its origin: the main frame's
    // id plus its loaderId, both of which change on a real navigation
    // and differ between two tabs showing the same URL. One cheap CDP
    // query answers "is this still an allowed origin" and "is this still
    // the same document" together, so a reload of the same URL -- which
    // an origin comparison alone accepts -- is caught, and the two
    // rechecks that used to cost an ego helper call each now cost one
    // round trip each.
    const docKey = async (stage) => {
      const tree = await step(stage, STEP_MS, () => H.cdp('Page.getFrameTree', {}));
      const frame = tree && tree.frameTree && tree.frameTree.frame;
      if (!frame || !frame.id || typeof frame.url !== 'string') return null;
      let origin;
      try { origin = new URL(frame.url).origin; } catch { return null; }
      if (!ORIGINS.includes(origin)) return null;
      return frame.id + ':' + (frame.loaderId || '');
    };
    const opened = await docKey('origin');
    if (!opened) fail('origin');

    // Resolve every configured field to ONE remote object and hold those
    // objects for the rest of the fill. Every step after this -- the
    // shape check, the arm, the insertion, the readback -- is a call on
    // one of these objectIds, so a page that swaps a different element
    // in behind an identical selector cannot become the thing that
    // receives the value: the object held here is detached, and every
    // later check on it fails.
    const doc = await step('locate_field', STEP_MS, () => H.cdp('DOM.getDocument', { depth: 1 }));
    const rootId = doc && doc.root && doc.root.nodeId;
    if (!rootId) fail('locate_field');
    if (!Array.isArray(ASSIGNMENTS) || !Array.isArray(TYPES) || ASSIGNMENTS.length !== TYPES.length) {
      fail('locate_field');
    }
    const targets = [];
    for (let index = 0; index < ASSIGNMENTS.length; index += 1) {
      const selector = ASSIGNMENTS[index].selector;
      const hits = await step('locate_field', STEP_MS,
        () => H.cdp('DOM.querySelectorAll', { nodeId: rootId, selector }));
      if (!hits || !Array.isArray(hits.nodeIds) || hits.nodeIds.length !== 1) fail('locate_field');
      const resolved = await step('locate_field', STEP_MS,
        () => H.cdp('DOM.resolveNode', { nodeId: hits.nodeIds[0] }));
      const objectId = resolved && resolved.object && resolved.object.objectId;
      if (!objectId || !Array.isArray(TYPES[index])) fail('locate_field');
      targets.push({ objectId, types: TYPES[index], selector });
    }
    // One declaration, run against one object at a time, answering with
    // one small integer: 0 it is the field this entry was written for,
    // 1 it is not, 2 it is a field only a human can satisfy. It must be
    // an attached, enabled, writable, visible INPUT of an expected type;
    // a hidden or readonly field, a textarea, a contenteditable div, the
    // wrong input type, or an element detached since it was resolved is a
    // page that does not look like the one this entry was written for.
    // Armed, the field is additionally focused and cleared and has to end
    // up that way; unarmed, only the shape is judged, because focus can
    // only ever belong to one field and every field is armed in its turn.
    const CHECK = 'function (types, selector, arm) {' +
      'const el = this;' +
      'if (!el || el.nodeType !== 1 || el.tagName !== "INPUT" || !el.isConnected) return 1;' +
      'if (document.querySelectorAll(selector).length !== 1 || document.querySelector(selector) !== el) return 1;' +
      'if (el.disabled || el.readOnly) return 1;' +
      'const type = (el.getAttribute("type") || "text").toLowerCase();' +
      'if (!types.includes(type)) return 1;' +
      'const box = el.getBoundingClientRect();' +
      'if (box.width <= 0 || box.height <= 0) return 1;' +
      'const style = getComputedStyle(el);' +
      'let visible = style.visibility !== "hidden" && style.display !== "none" && Number(style.opacity) !== 0;' +
      'if (typeof el.checkVisibility === "function") {' +
        'try { visible = el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true, contentVisibilityAuto: true }); } catch { visible = false; }' +
      '}' +
      'if (!visible) return 1;' +
      'const left = Math.max(0, box.left); const top = Math.max(0, box.top);' +
      'const right = Math.min(window.innerWidth, box.right); const bottom = Math.min(window.innerHeight, box.bottom);' +
      'if (right <= left || bottom <= top) return 1;' +
      'const hit = document.elementFromPoint((left + right) / 2, (top + bottom) / 2);' +
      'let composed = hit === el || el.contains(hit);' +
      'for (let current = el; !composed; ) {' +
        'const root = current.getRootNode(); if (!(root instanceof ShadowRoot)) break;' +
        'current = root.host; composed = current === hit;' +
      '}' +
      'if (!composed) return 1;' +
      'const hint = (el.getAttribute("autocomplete") || "").toLowerCase();' +
      'if (hint.trim().split(/\\s+/).indexOf("webauthn") >= 0) return 2;' +
      'if (!arm) return 0;' +
      'el.focus({ preventScroll: false });' +
      'if (el.value !== "") { el.value = ""; el.dispatchEvent(new Event("input", { bubbles: true })); }' +
      'return document.activeElement === el && el.value === "" ? 0 : 1;' +
    '}';
    const check = async (target, arm) => {
      const done = await step('focus', STEP_MS, () => H.cdp('Runtime.callFunctionOn', {
        objectId: target.objectId,
        functionDeclaration: CHECK,
        arguments: [{ value: target.types }, { value: target.selector }, { value: arm }],
        returnByValue: true,
      }));
      if (!done || done.exceptionDetails || !done.result) return 1;
      return done.result.value === 0 || done.result.value === 2 ? done.result.value : 1;
    };
    for (const target of targets) {
      const verdict = await check(target, false);
      if (verdict === 2) fail('handoff_passkey');
      if (verdict !== 0) fail('locate_field');
    }

    // Force-arm this document: without a hit-tested compositor surface
    // the browser side can drop synthesized input and still report
    // success, which is the one failure mode a credential fill must
    // never report as done. Page.captureScreenshot used to arm it and
    // stalled; Page.bringToFront arms the compositor in about a
    // millisecond without activating the macOS app, and the default
    // background override is the measured fallback when CDP refuses it.
    // Bounded, because an arm that has to be waited for is not an arm --
    // and the readback below, not this, is what actually proves the
    // value landed.
    await step('focus', ARM_MS, async () => {
      try {
        await H.cdp('Page.bringToFront', {});
      } catch {
        await H.cdp('Emulation.setDefaultBackgroundColorOverride', {
          color: { r: 255, g: 255, b: 255, a: 1 },
        });
      }
    });

    // Collect the value only now, with every field already proven: a
    // refused fill never reads the FIFO at all. Reading it is what
    // releases the writer on the other end -- and what makes the worker
    // resolve the value in the first place, so a one-time code is
    // generated here rather than before any of the checks above.
    // Unlinking it right after makes the handoff single-use: a second
    // reader would find nothing to open. A handoff that carried nothing
    // is the sink's own failure, not a stage of the fill, so it is thrown
    // unnamed on purpose.
    if (!fs || !workerAlive()) throw new Refusal('sink_failed');
    const handoffFd = fs.openSync(FIFO, fs.constants.O_RDONLY | fs.constants.O_NONBLOCK);
    const chunks = [];
    const chunk = Buffer.alloc(4096);
    let total = 0;
    try {
      while (workerAlive()) {
        try {
          const count = fs.readSync(handoffFd, chunk, 0, chunk.length, null);
          if (count > 0) {
            total += count;
            if (total > 65536) throw new Error('oversized handoff');
            chunks.push(Buffer.from(chunk.subarray(0, count)));
          } else if (total > 0) {
            break;
          }
        } catch (error) {
          if (!error || (error.code !== 'EAGAIN' && error.code !== 'EWOULDBLOCK')) throw error;
        }
        Atomics.wait(sleepCell, 0, 0, 10);
      }
    } finally {
      fs.closeSync(handoffFd);
    }
    if (!workerAlive() || total === 0) throw new Refusal('sink_failed');
    const rawValues = Buffer.concat(chunks, total).toString('utf8');
    try { fs.unlinkSync(FIFO); } catch { /* the worker's own cleanup won the race */ }
    let values = null;
    try { values = JSON.parse(rawValues); } catch { throw new Error('bad handoff'); }
    if (!Array.isArray(values) || values.length !== targets.length ||
        values.some((value) => typeof value !== 'string' || value.length === 0)) {
      throw new Error('bad handoff');
    }

    // That read is the one wait whose length is somebody else's: a Gmail
    // code takes as long as the mailbox takes. The budget for the work
    // this script controls starts again here, so a slow provider cannot
    // make the browser side look like it timed out.
    deadline = Date.now() + BUDGET_MS;

    // Each field after the first waits on the one before it, so between
    // any two insertions the page can have moved on. The document is
    // reproven, and the field armed and reproven, immediately before each
    // insertion -- as tight as this gets without the browser offering an
    // atomic check-and-insert.
    //
    // The one gap left is between that check and the insertion itself:
    // focus lives in the page and the insertion is a browser-level call,
    // so they cannot be one turn. A page that moves focus in that window
    // gets the keystrokes instead, which the readback below then catches
    // -- the fill is refused rather than reported done, but the value did
    // land somewhere on an allowed origin. That residual is named in
    // SECURITY.md rather than papered over; closing it would mean giving
    // up trusted input for a scripted value assignment, which real login
    // forms treat differently.
    //
    // So the readback proves three things in one page turn, on the object
    // that was armed: it is still that object, it is still the focused
    // one, and it holds exactly this string. The value is passed as a
    // call argument, never spliced into evaluated source, and never
    // returned across CDP -- knowing the field holds it requires learning
    // nothing else about it.
    const LANDED = 'function (expected) {'
      + 'return this.isConnected && document.activeElement === this && this.value === expected;'
    + '}';
    for (let index = 0; index < targets.length; index += 1) {
      const target = targets[index];
      const value = values[index];
      if (await docKey('origin') !== opened) fail('origin');
      const verdict = await check(target, true);
      if (verdict === 2) fail('handoff_passkey');
      if (verdict !== 0) fail('focus');
      acted = 'yes';
      await step('type_verify', STEP_MS, () => H.cdp('Input.insertText', { text: value }));
      const landed = await step('type_verify', STEP_MS, () => H.cdp('Runtime.callFunctionOn', {
        objectId: target.objectId,
        functionDeclaration: LANDED,
        arguments: [{ value }],
        returnByValue: true,
      }));
      if (!landed || landed.exceptionDetails || !landed.result || landed.result.value !== true) fail('type_verify');
    }
    if (await docKey('origin') !== opened) fail('origin');
    report('filled');
    finish(0);
  } catch (error) {
    report('failed', error instanceof Refusal ? error.stage : 'sink_failed');
    finish(1);
  }
})();
"""
)


def _browser_script(job: Mapping[str, object], fifo: str, result: str, alive: str) -> str:
    assignments = job["assignments"]
    if not isinstance(assignments, list):
        raise _WorkerError("bad_job")
    types = [
        list(_INPUT_TYPES[str(assignment["role"])])
        for assignment in assignments
        if isinstance(assignment, Mapping)
    ]
    return _BROWSER_SCRIPT.substitute(
        target=json.dumps(job["target"]),
        assignments=json.dumps(assignments),
        origins=json.dumps(job["origins"]),
        types=json.dumps(types),
        toolkit=json.dumps(_EGO_TOOLKIT_PATH.as_uri()),
        fifo=json.dumps(fifo),
        alive=json.dumps(alive),
        result=json.dumps(result),
        operation_id=json.dumps(job["operation_id"]),
        step_ms=_STEP_DEADLINE_MS,
        arm_ms=_ARM_DEADLINE_MS,
        budget_ms=_SCRIPT_BUDGET_MS,
    )
@dataclass(slots=True)
class _Handoff:
    """Coordinate one FIFO without resolving policy work on a writer thread.

    Direct callers keep the old thread-local mode for simple transport
    tests. The production sink sets defer_resolution so the writer thread
    only opens the FIFO; the worker's main thread performs Gmail matching
    and therefore owns the signal-based regex deadline.
    """

    resolve: _Resolver
    defer_resolution: bool = False
    failure: _WorkerError | None = None
    ready: threading.Event = field(default_factory=threading.Event)
    provided: threading.Event = field(default_factory=threading.Event)
    handle: int | None = None
    payload: bytes | None = None
    aborted: bool = False

    def __call__(self, fifo: str) -> None:
        """Open the FIFO and write one value, or wait for main-thread data."""
        try:
            handle = os.open(fifo, os.O_WRONLY)
        except OSError:
            return
        self.handle = handle
        try:
            if self.defer_resolution:
                self.ready.set()
                self.provided.wait()
                payload = self.payload
                if self.aborted or payload is None:
                    return
            else:
                try:
                    payload = json.dumps(self.resolve(), separators=(",", ":")).encode()
                except _WorkerError as exc:
                    self.failure = exc
                    return
                except Exception:  # noqa: BLE001 - fixed stage boundary
                    self.failure = _WorkerError("sink_failed")
                    return
            while payload:
                payload = payload[os.write(handle, payload) :]
        except OSError:
            pass
        finally:
            try:
                os.close(handle)
            except OSError:
                pass
            self.handle = None

    def provide(self, value: list[str] | None) -> None:
        """Release a deferred writer with values or an intentional EOF."""
        if value is not None:
            self.payload = json.dumps(value, separators=(",", ":")).encode()
        self.provided.set()

    def abort(self) -> None:
        """Wake a deferred writer without letting it write a value."""
        self.aborted = True
        self.provided.set()


def _release(fifo: str, writer: threading.Thread, handoff: _Handoff | None = None) -> None:
    """Unblock and reap a handoff whose reader never came."""
    if handoff is not None:
        handoff.abort()
    unblock = -1
    if writer.is_alive() and (handoff is None or handoff.handle is None):
        try:
            unblock = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            unblock = -1
    writer.join(_REAP_TIMEOUT_S)
    if unblock >= 0:
        os.close(unblock)
    try:
        os.unlink(fifo)
    except OSError:
        pass

_ActiveProcess = subprocess.Popen[bytes] | subprocess.Popen[str]
_ACTIVE_EGO_PROCESS: _ActiveProcess | None = None
_ACTIVE_GWS_PROCESS: _ActiveProcess | None = None
_PROVIDER_STAGES = frozenset(
    {
        "bad_job", "not_authorized", "secret_missing", "bad_totp_secret", "unbounded_match",
        "gmail_unavailable", "messages_unavailable", "sink_unavailable",
    }
)


@contextmanager
def _defer_termination() -> Iterator[None]:
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _kill_process_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def _kill_child(process: subprocess.Popen[str]) -> None:
    _kill_process_group(process.pid)
    if process.stdin is not None and not process.stdin.closed:
        try:
            process.stdin.close()
        except OSError:
            pass
    try:
        process.wait(timeout=_REAP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return


def _kill_and_reap_active(process: _ActiveProcess) -> None:
    _kill_process_group(process.pid)
    try:
        process.wait()
    except OSError:
        pass


def _terminate_worker(_signum: int, _frame: object) -> None:
    for process in (_ACTIVE_GWS_PROCESS, _ACTIVE_EGO_PROCESS):
        if process is not None:
            _kill_and_reap_active(process)
    os._exit(143)

@dataclass(frozen=True, slots=True)
class _EgoBrowser:
    binary: Path = _EGO_BROWSER_BIN
    timeout: float = _BROWSER_TIMEOUT_S

    def __call__(self, make_script: Callable[[str, str], str], resolve: _Resolver) -> None:
        directory = tempfile.mkdtemp(prefix="macos-harness-cred-")
        fifo = os.path.join(directory, _FIFO_NAME)
        alive = os.path.join(directory, _ALIVE_NAME)
        alive_handle = -1
        def cancel_alive() -> None:
            nonlocal alive_handle
            if alive_handle >= 0:
                os.close(alive_handle)
                alive_handle = -1
        handoff = _Handoff(resolve, defer_resolution=True)
        writer = threading.Thread(target=handoff, args=(fifo,), daemon=True)
        try:
            os.mkfifo(fifo, 0o600)
            os.mkfifo(alive, 0o600)
            alive_handle = os.open(
                alive,
                os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC,
            )
            writer.start()
            spawn_error: _WorkerError | None = None
            try:
                self._spawn(make_script(fifo, alive), handoff, cancel_alive)
            except _WorkerError as exc:
                spawn_error = exc
            finally:
                _release(fifo, writer, handoff)
            if handoff.failure is not None:
                raise handoff.failure
            if spawn_error is not None:
                raise spawn_error
        except OSError as exc:
            raise _WorkerError("sink_unavailable") from exc
        finally:
            cancel_alive()
            try:
                os.unlink(alive)
            except OSError:
                pass
            try:
                os.rmdir(directory)
            except OSError:
                pass

    def _spawn(self, script: str, handoff: _Handoff, cancel_alive: Callable[[], None]) -> None:
        global _ACTIVE_EGO_PROCESS
        _trusted_executable(self.binary, stage="sink_unavailable")
        try:
            with _defer_termination():
                process = subprocess.Popen(
                    [str(self.binary), "nodejs"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    env=_child_env(),
                    start_new_session=True,
                )
                _ACTIVE_EGO_PROCESS = process
        except OSError as exc:
            raise _WorkerError("sink_unavailable") from exc
        try:
            if process.stdin is None:
                cancel_alive()
                _kill_child(process)
                raise _WorkerError("sink_unavailable")
            process.stdin.write(script)
            process.stdin.close()
            deadline = time.monotonic() + self.timeout
            handed_off = False
            while process.poll() is None:
                if not handed_off and handoff.ready.wait(0.01):
                    try:
                        value = handoff.resolve()
                    except _WorkerError as exc:
                        handoff.failure = exc
                        handoff.provide(None)
                    except Exception:  # noqa: BLE001 - redaction boundary for injected providers
                        handoff.failure = _WorkerError("sink_failed")
                        handoff.provide(None)
                    else:
                        handoff.provide(value)
                    handed_off = True
                    deadline = time.monotonic() + self.timeout
                elif time.monotonic() >= deadline:
                    cancel_alive()
                    _kill_child(process)
                    raise _WorkerError("timeout_stage") from None
                else:
                    time.sleep(0.005)
            if process.returncode != 0:
                raise _WorkerError("browser_reported")
        except BrokenPipeError:
            cancel_alive()
            _kill_child(process)
            raise _WorkerError("sink_failed") from None
        finally:
            _ACTIVE_EGO_PROCESS = None


_GWS: _GwsRunner = _Gws()
_FILL: _FillRunner = _EgoBrowser()


def execute(
    job: Mapping[str, object],
    *,
    run_gws: _GwsRunner = _GWS,
    run_messages: _MessagesRunner = _MESSAGES,
    run_ego_browser: _FillRunner = _FILL,
    now: float | None = None,
) -> None:
    kind = _validate_job(job)
    policy = _gmail_policy(job) if kind == "gmail_login_otp" else None
    messages_policy = _messages_policy(job) if kind == "messages_login_otp" else None
    assignments = job.get("assignments")
    if not isinstance(assignments, list):
        raise _WorkerError("bad_job")

    def resolve() -> list[str]:
        bundle = _take_bundle(job)
        if kind == "totp":
            seed = bundle.get("seed")
            if not isinstance(seed, str):
                raise _WorkerError("not_authorized")
            values = {"totp": _totp_code(seed, now=now)}
        elif kind == "gmail_login_otp":
            if policy is None:
                raise _WorkerError("bad_job")
            try:
                if isinstance(run_gws, _Gws) and run_gws.binary in _GWS_PROFILE_BINS.values():
                    with _pinned_gws_environment() as environment:
                        selected = run_gws.with_environment(environment)
                        code = _gmail_code_for(policy, run_gws=selected, now=now)
                else:
                    code = _gmail_code_for(policy, run_gws=run_gws, now=now)
            except _WorkerError:
                raise _WorkerError("gmail_unavailable") from None
            values = {"login_otp": code}
        elif kind == "messages_login_otp":
            if messages_policy is None:
                raise _WorkerError("bad_job")
            try:
                code = run_messages(messages_policy, now)
            except Exception:  # noqa: BLE001 - redaction boundary for the local message source
                raise _WorkerError("messages_unavailable") from None
            values = {"login_otp": code}
        elif kind == "password":
            password = bundle.get("password")
            if not isinstance(password, str):
                raise _WorkerError("not_authorized")
            values = {"current_password": password}
        else:
            username = bundle.get("username")
            password = bundle.get("password")
            if not isinstance(username, str) or not isinstance(password, str):
                raise _WorkerError("not_authorized")
            values = {"username": username, "current_password": password}
        result: list[str] = []
        for assignment in assignments:
            if not isinstance(assignment, Mapping):
                raise _WorkerError("bad_job")
            role = assignment.get("role")
            value = values.get(str(role))
            if value is None:
                raise _WorkerError("bad_job")
            result.append(value)
        return result

    result_path = job.get("result_path")
    if not isinstance(result_path, str):
        raise _WorkerError("bad_job")
    run_ego_browser(lambda fifo, alive: _browser_script(job, fifo, result_path, alive), resolve)


def _validate_enrollment_request(raw: str) -> None:
    try:
        request = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _WorkerError("bad_job") from exc
    keys = {"version", "kind", "policy_digest", "policy_revision", "secret_version", "secret_env"}
    if not isinstance(request, dict) or set(request) != keys or not _is_exact_version(request.get("version"), 1):
        raise _WorkerError("bad_job")
    kind = request.get("kind")
    digest = request.get("policy_digest")
    policy_revision = request.get("policy_revision")
    secret_version = request.get("secret_version")
    secret_env = request.get("secret_env")
    if not isinstance(kind, str) or kind not in _KIND_ROLES or not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
        raise _WorkerError("bad_job")
    if not isinstance(secret_env, str) or _SECRET_ENV.fullmatch(secret_env) is None:
        raise _WorkerError("bad_job")
    for revision in (policy_revision, secret_version):
        if isinstance(revision, bool) or not isinstance(revision, int) or not 1 <= revision <= _MAX_REVISION:
            raise _WorkerError("bad_job")
    raw_bundle = os.environ.pop(secret_env, None)
    if not raw_bundle:
        raise _WorkerError("not_authorized")
    try:
        bundle = json.loads(raw_bundle)
    except json.JSONDecodeError as exc:
        raise _WorkerError("not_authorized") from exc
    if not isinstance(bundle, dict) or set(bundle) != {
        "version", "policy_digest", "policy_revision", "secret_version", "values"
    } or not _is_exact_version(bundle.get("version"), _VAULT_BUNDLE_VERSION):
        raise _WorkerError("not_authorized")
    old_digest = bundle.get("policy_digest")
    old_policy = bundle.get("policy_revision")
    old_secret = bundle.get("secret_version")
    values = bundle.get("values")
    if not isinstance(old_digest, str) or _DIGEST.fullmatch(old_digest) is None:
        raise _WorkerError("not_authorized")
    for revision in (old_policy, old_secret):
        if isinstance(revision, bool) or not isinstance(revision, int) or not 1 <= revision <= _MAX_REVISION:
            raise _WorkerError("not_authorized")
    if not isinstance(values, dict) or not _is_exact_version(values.get("version"), _VALUES_VERSION):
        raise _WorkerError("not_authorized")
    allowed_value_keys = (
        {"version", "password"},
        {"version", "seed"},
        {"version", "username", "password"},
        {"version"},
    )
    if set(values) not in allowed_value_keys or any(
        not isinstance(value, str) or not value
        for key, value in values.items()
        if key != "version"
    ):
        raise _WorkerError("not_authorized")
    if (policy_revision, secret_version) <= (old_policy, old_secret):
        raise _WorkerError("not_authorized")


def main(*, run_gws: _GwsRunner = _GWS, run_ego_browser: _FillRunner = _FILL) -> int:
    signal.signal(signal.SIGTERM, _terminate_worker)
    job: dict[str, object] | None = None
    try:
        job = _parse_job(_read_job())
        execute(job, run_gws=run_gws, run_ego_browser=run_ego_browser)
    except _WorkerError as exc:
        stage = exc.args[0] if exc.args and isinstance(exc.args[0], str) else ""
        if stage in _PROVIDER_STAGES:
            _report_result(job, state="failed", acted="no", stage=stage)
        return _EXIT_FAILED
    except Exception:  # noqa: BLE001 - process boundary emits no exception text
        return _EXIT_FAILED
    return _EXIT_OK


def enrollment_guard_main() -> int:
    try:
        _validate_enrollment_request(_read_job())
    except (OSError, _WorkerError):
        return _EXIT_FAILED
    return _EXIT_OK


if __name__ == "__main__":
    if sys.argv[1:] == ["--validate-enrollment"]:
        sys.exit(enrollment_guard_main())
    if sys.argv[1:]:
        sys.exit(_EXIT_FAILED)
    sys.exit(main())
