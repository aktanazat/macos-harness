"""Isolated browser proof and source-to-active credential materialization.

The normal mode receives only nonsecret binding policy. It proves the exact Ego
space, tab, origin, and selectors before starting ``mem-secret run``. The
materialize mode receives the decrypted source record only through that nested
command and writes its derived batch request only to a pipe connected directly
to ``mem-secret batch``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import pwd
import re
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, urlsplit

_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
_MEM_SECRET = _HOME / ".local" / "bin" / "mem-secret"
_EGO_BROWSER = _HOME / ".local" / "bin" / "ego-browser"
_EGO_TOOLKIT = _HOME / ".local" / "share" / "ego" / "skills" / "ego-browser" / "lib" / "ego-toolkit.js"
_SOURCE_PREFIX = "apple-passwords-source-v2:"
_SOURCE_ENV = re.compile(r"MACOS_HARNESS_APPLE_SOURCE_V2_[0-9]{8}")
_MATCH_USERNAME_ENV = re.compile(r"MACOS_HARNESS_APPLE_MATCH_[0-9A-F]{32}")
_REF = re.compile(r"apple-[0-9a-f]{40}")
_ACTIVE_ENV = re.compile(r"MACOS_HARNESS_CRED_[0-9A-F]{32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_REF_ORIGIN = re.compile(
    r"https://"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
    r"(?::(?P<port>[0-9]{1,5}))?"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NOTES_CONTROL = re.compile(r"[\x00-\x09\x0b-\x0c\x0e-\x1f\x7f]")
_B32 = re.compile(r"[A-Z2-7]+=*")
_MAX_JOB_BYTES = 64 * 1024
_MAX_SELECTOR = 256
_MAX_SPACE_NAME = 128
_MAX_TAB_ID = 128
_MAX_JS_SAFE_INTEGER = 9_007_199_254_740_991
_MAX_REVISION = 2_147_483_647
_TIMEOUT_SECONDS = 40.0
_REAP_TIMEOUT_SECONDS = 2.0

_ActiveProcess = subprocess.Popen[bytes]
_ACTIVE_PRODUCER: _ActiveProcess | None = None
_ACTIVE_CONSUMER: _ActiveProcess | None = None

_INPUT_TYPES: Mapping[str, tuple[str, ...]] = {
    "username": ("text", "email", "tel"),
    "current_password": ("password",),
    "totp": ("text", "tel", "number"),
}
_JOB_KEYS = frozenset(
    {
        "version",
        "ref",
        "target",
        "origins",
        "assignments",
        "staged",
        "source_env",
        "source_shard",
        "match_username_env",
        "active",
    }
)
_TARGET_KEYS = frozenset({"version", "space_id", "space_name", "tab_id"})
_ASSIGNMENT_KEYS = frozenset({"role", "selector"})
_ACTIVE_KEYS = frozenset({"env", "kind", "policy_digest", "policy_revision", "secret_version"})
_SOURCE_ENTRY_KEYS = frozenset({"ref", "title", "url", "username", "password", "notes", "otpauth"})


class _Refusal(Exception):
    """A fixed internal failure that never leaves this process as text."""


def _exact(value: object, expected: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == expected


def _opaque(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and _CONTROL.search(value) is None


def _valid_origin(value: object) -> bool:
    if not _opaque(value, 255):
        return False
    matched = _REF_ORIGIN.fullmatch(value)
    if matched is None:
        return False
    port = matched.group("port")
    if port is None:
        return True
    number = int(port)
    return 0 < number <= 65535 and number != 443


def _source_name(source_shard: int) -> str:
    if source_shard < 0:
        raise _Refusal
    return "MACOS_HARNESS_APPLE_SOURCE_V2_" + f"{source_shard:08d}"


def _active_name(ref: str) -> str:
    digest = hashlib.sha256(ref.encode("ascii")).hexdigest()
    return "MACOS_HARNESS_CRED_" + digest[:32].upper()


def _validate_job(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict) or set(raw) != _JOB_KEYS or not _exact(raw.get("version"), 1):
        raise _Refusal
    ref = raw.get("ref")
    if not isinstance(ref, str) or _REF.fullmatch(ref) is None:
        raise _Refusal
    target = raw.get("target")
    if not isinstance(target, dict) or set(target) != _TARGET_KEYS or not _exact(target.get("version"), 1):
        raise _Refusal
    space_id = target.get("space_id")
    if (
        isinstance(space_id, bool)
        or not isinstance(space_id, int)
        or not 1 <= space_id <= _MAX_JS_SAFE_INTEGER
        or not _opaque(target.get("space_name"), _MAX_SPACE_NAME)
        or not _opaque(target.get("tab_id"), _MAX_TAB_ID)
    ):
        raise _Refusal
    origins = raw.get("origins")
    if (
        not isinstance(origins, list)
        or not origins
        or not all(_valid_origin(origin) for origin in origins)
        or len(set(origins)) != len(origins)
    ):
        raise _Refusal
    staged = raw.get("staged")
    if not isinstance(staged, bool):
        raise _Refusal
    assignments = raw.get("assignments")
    if not isinstance(assignments, list) or len(assignments) not in {1, 2, 3}:
        raise _Refusal
    roles: list[str] = []
    selectors: list[str] = []
    for assignment in assignments:
        if not isinstance(assignment, dict) or set(assignment) != _ASSIGNMENT_KEYS:
            raise _Refusal
        role = assignment.get("role")
        selector = assignment.get("selector")
        if (
            not isinstance(role, str)
            or role not in _INPUT_TYPES
            or not _opaque(selector, _MAX_SELECTOR)
            or selector.strip() != selector
            or "*" in selector
            or "," in selector
        ):
            raise _Refusal
        roles.append(role)
        selectors.append(selector)
    if len(set(selectors)) != len(selectors):
        raise _Refusal
    if staged:
        if roles != ["username"]:
            raise _Refusal
    else:
        expected_roles = {"username", "current_password"}
        if len(assignments) == 3:
            expected_roles.add("totp")
        if set(roles) != expected_roles:
            raise _Refusal
    source_env = raw.get("source_env")
    source_shard = raw.get("source_shard")
    if (
        not isinstance(source_env, str)
        or _SOURCE_ENV.fullmatch(source_env) is None
        or isinstance(source_shard, bool)
        or not isinstance(source_shard, int)
        or source_env != _source_name(source_shard)
    ):
        raise _Refusal
    match_username_env = raw.get("match_username_env")
    if match_username_env is not None and (
        not isinstance(match_username_env, str)
        or _MATCH_USERNAME_ENV.fullmatch(match_username_env) is None
    ):
        raise _Refusal
    active = raw.get("active")
    if not isinstance(active, list) or not 1 <= len(active) <= 2:
        raise _Refusal
    kinds: set[str] = set()
    envs: set[str] = set()
    for item in active:
        if not isinstance(item, dict) or set(item) != _ACTIVE_KEYS:
            raise _Refusal
        env = item.get("env")
        kind = item.get("kind")
        digest = item.get("policy_digest")
        policy_revision = item.get("policy_revision")
        secret_version = item.get("secret_version")
        if (
            not isinstance(env, str)
            or _ACTIVE_ENV.fullmatch(env) is None
            or not isinstance(kind, str)
            or kind not in {"login_bundle", "totp"}
            or not isinstance(digest, str)
            or _DIGEST.fullmatch(digest) is None
            or isinstance(policy_revision, bool)
            or not isinstance(policy_revision, int)
            or isinstance(secret_version, bool)
            or not isinstance(secret_version, int)
            or not 1 <= policy_revision <= _MAX_REVISION
            or not 1 <= secret_version <= _MAX_REVISION
        ):
            raise _Refusal
        active_ref = ref if kind == "login_bundle" else f"{ref}.totp"
        if env != _active_name(active_ref):
            raise _Refusal
        kinds.add(kind)
        envs.add(env)
    if len(kinds) != len(active) or len(envs) != len(active):
        raise _Refusal
    if staged:
        if kinds != {"login_bundle"}:
            raise _Refusal
    elif ("totp" in expected_roles) != ("totp" in kinds):
        raise _Refusal
    return raw


def _read_job() -> dict[str, object]:
    data = sys.stdin.buffer.read(_MAX_JOB_BYTES + 1)
    if len(data) > _MAX_JOB_BYTES:
        raise _Refusal
    try:
        decoded = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _Refusal from None
    return _validate_job(decoded)


def _trusted(path: Path, *, executable: bool) -> Path:
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except OSError:
        raise _Refusal from None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & (stat.S_IWGRP | stat.S_IWOTH)
        or (executable and not os.access(resolved, os.X_OK))
    ):
        raise _Refusal
    return resolved


def _helper_environment() -> dict[str, str]:
    path = os.environ.get("PATH")
    if not path:
        raise _Refusal
    return {
        "HOME": str(_HOME),
        "PATH": path,
        "LANG": "en_US.UTF-8",
    }


def _browser_environment() -> dict[str, str]:
    return {
        "HOME": str(_HOME),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
    }


def _kill(process: subprocess.Popen[object]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        process.wait(timeout=_REAP_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        pass


@contextmanager
def _defer_termination() -> Iterator[None]:
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _terminate_worker(
    _signum: int,
    _frame: object,
    *,
    processes: tuple[_ActiveProcess | None, _ActiveProcess | None] | None = None,
    kill: Callable[[subprocess.Popen[object]], None] = _kill,
    exit_worker: Callable[[int], object] = os._exit,
) -> None:
    active = processes if processes is not None else (_ACTIVE_CONSUMER, _ACTIVE_PRODUCER)
    for process in active:
        if process is not None:
            kill(process)
    exit_worker(143)


_PROBE_SCRIPT = Template(
    r"""'use strict';
(async () => {
  const TARGET = $target;
  const ORIGINS = $origins;
  const ASSIGNMENTS = $assignments;
  const TYPES = $types;
  try {
    const H = {
      cdp: typeof cdp === 'undefined' ? undefined : cdp,
      pageInfo: typeof pageInfo === 'undefined' ? undefined : pageInfo,
      listTabs: typeof listTabs === 'undefined' ? undefined : listTabs,
      switchTab: typeof switchTab === 'undefined' ? undefined : switchTab,
      listTaskSpaces: typeof listTaskSpaces === 'undefined' ? undefined : listTaskSpaces,
      switchTaskSpace: typeof switchTaskSpace === 'undefined' ? undefined : switchTaskSpace,
    };
    if (!H.cdp || !H.pageInfo || !H.listTaskSpaces || !H.listTabs || !H.switchTaskSpace || !H.switchTab) {
      process.exit(1);
    }
    let TK = typeof T === 'undefined' ? null : T;
    if (!TK || typeof TK.attachTarget !== 'function') {
      const mod = await import($toolkit);
      if (!mod || !mod.default || typeof mod.default.init !== 'function') process.exit(1);
      TK = mod.default.init(H);
    }
    const attached = await TK.attachTarget({
      spaceId: TARGET.space_id,
      spaceName: TARGET.space_name,
      tabId: TARGET.tab_id,
    });
    if (!attached || attached.attached !== true || attached.spaceId !== TARGET.space_id ||
        attached.spaceName !== TARGET.space_name || attached.tabId !== TARGET.tab_id) process.exit(1);
    const info = await H.pageInfo();
    if (info && info.dialog) process.exit(1);
    const tree = await H.cdp('Page.getFrameTree', {});
    const frame = tree && tree.frameTree && tree.frameTree.frame;
    if (!frame || typeof frame.url !== 'string') process.exit(1);
    let origin;
    try { origin = new URL(frame.url).origin; } catch { process.exit(1); }
    if (!ORIGINS.includes(origin)) process.exit(1);
    const document = await H.cdp('DOM.getDocument', { depth: 1 });
    const rootId = document && document.root && document.root.nodeId;
    if (!rootId) process.exit(1);
    const CHECK = 'function (types) {' +
      'const el = this;' +
      'if (!el || el.nodeType !== 1 || el.tagName !== "INPUT" || !el.isConnected) return false;' +
      'if (el.disabled || el.readOnly) return false;' +
      'const type = (el.getAttribute("type") || "text").toLowerCase();' +
      'if (!types.includes(type)) return false;' +
      'const box = el.getBoundingClientRect();' +
      'if (box.width <= 0 || box.height <= 0) return false;' +
      'const style = getComputedStyle(el);' +
      'return style.visibility !== "hidden" && style.display !== "none" && Number(style.opacity) !== 0;' +
    '}';
    for (let index = 0; index < ASSIGNMENTS.length; index += 1) {
      const hits = await H.cdp('DOM.querySelectorAll', {
        nodeId: rootId,
        selector: ASSIGNMENTS[index].selector,
      });
      if (!hits || !Array.isArray(hits.nodeIds) || hits.nodeIds.length !== 1) process.exit(1);
      const resolved = await H.cdp('DOM.resolveNode', { nodeId: hits.nodeIds[0] });
      const objectId = resolved && resolved.object && resolved.object.objectId;
      if (!objectId) process.exit(1);
      const checked = await H.cdp('Runtime.callFunctionOn', {
        objectId,
        functionDeclaration: CHECK,
        arguments: [{ value: TYPES[index] }],
        returnByValue: true,
      });
      if (!checked || checked.exceptionDetails || !checked.result || checked.result.value !== true) process.exit(1);
    }
    process.exit(0);
  } catch {
    process.exit(1);
  }
})();
"""
)


def _probe_script(job: Mapping[str, object]) -> str:
    target = job.get("target")
    origins = job.get("origins")
    assignments = job.get("assignments")
    if not isinstance(target, dict) or not isinstance(origins, list) or not isinstance(assignments, list):
        raise _Refusal
    types = [list(_INPUT_TYPES[str(assignment["role"])]) for assignment in assignments if isinstance(assignment, dict)]
    if len(types) != len(assignments):
        raise _Refusal
    return _PROBE_SCRIPT.substitute(
        target=json.dumps(target, separators=(",", ":"), ensure_ascii=True),
        origins=json.dumps(origins, separators=(",", ":"), ensure_ascii=True),
        assignments=json.dumps(assignments, separators=(",", ":"), ensure_ascii=True),
        types=json.dumps(types, separators=(",", ":"), ensure_ascii=True),
        toolkit=json.dumps(_EGO_TOOLKIT.as_uri()),
    )


def _probe(job: Mapping[str, object]) -> bool:
    try:
        binary = _trusted(_EGO_BROWSER, executable=True)
        _trusted(_EGO_TOOLKIT, executable=False)
        process = subprocess.Popen(
            [str(binary), "nodejs"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            env=_browser_environment(),
            start_new_session=True,
        )
    except (OSError, _Refusal):
        return False
    try:
        process.communicate(input=_probe_script(job), timeout=_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        _kill(process)
        return False
    return process.returncode == 0


def _decode_source(value: object, *, ref: str, source_shard: int) -> dict[str, str]:
    if not isinstance(value, str) or not value.startswith(_SOURCE_PREFIX):
        raise _Refusal
    encoded = value[len(_SOURCE_PREFIX) :]
    if not encoded or re.fullmatch(r"[A-Za-z0-9_-]+", encoded) is None:
        raise _Refusal
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        source = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError):
        raise _Refusal from None
    if (
        not isinstance(source, dict)
        or set(source) != {"version", "source_shard", "entries"}
        or not _exact(source.get("version"), 2)
        or source.get("source_shard") != source_shard
        or not isinstance(source.get("entries"), list)
    ):
        raise _Refusal
    entries = source["entries"]
    if not 1 <= len(entries) <= 32:
        raise _Refusal
    matches: list[dict[str, object]] = []
    refs: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != _SOURCE_ENTRY_KEYS:
            raise _Refusal
        entry_ref = entry.get("ref")
        if not isinstance(entry_ref, str) or _REF.fullmatch(entry_ref) is None or entry_ref in refs:
            raise _Refusal
        refs.add(entry_ref)
        if entry_ref == ref:
            matches.append(entry)
    if len(matches) != 1:
        raise _Refusal
    selected = matches[0]
    values = {key: selected[key] for key in _SOURCE_ENTRY_KEYS if key != "ref"}
    if any(
        not isinstance(item, str) or (_NOTES_CONTROL.search(item) if key == "notes" else _CONTROL.search(item)) is not None
        for key, item in values.items()
    ):
        raise _Refusal
    return {key: str(item) for key, item in values.items()}

def _totp_seed(uri: str) -> str:
    try:
        parsed = urlsplit(uri)
        if parsed.scheme.lower() != "otpauth" or parsed.netloc.lower() != "totp":
            raise ValueError
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=16)
        secret = query.get("secret")
        if secret is None or len(secret) != 1 or not secret[0]:
            raise ValueError
        if query.get("algorithm", ["SHA1"]) != ["SHA1"]:
            raise ValueError
        if query.get("digits", ["6"]) != ["6"] or query.get("period", ["30"]) != ["30"]:
            raise ValueError
        cleaned = re.sub(r"[\s-]", "", secret[0]).upper()
        if _B32.fullmatch(cleaned) is None:
            raise ValueError
        base64.b32decode(cleaned + "=" * (-len(cleaned) % 8), casefold=False)
    except (binascii.Error, ValueError):
        raise _Refusal from None
    return cleaned


def _materialized_request(
    job: Mapping[str, object],
    source_value: object,
    match_username_value: object = None,
) -> bytearray:
    ref = job.get("ref")
    source_shard = job.get("source_shard")
    if not isinstance(ref, str) or not isinstance(source_shard, int):
        raise _Refusal
    source = _decode_source(source_value, ref=ref, source_shard=source_shard)
    match_username_env = job.get("match_username_env")
    if match_username_env is not None and (
        not isinstance(match_username_env, str)
        or not isinstance(match_username_value, str)
        or not match_username_value
        or len(match_username_value) > 1024
        or _CONTROL.search(match_username_value) is not None
        or not hmac.compare_digest(
            source["username"].encode("utf-8"),
            match_username_value.encode("utf-8"),
        )
    ):
        raise _Refusal
    active = job.get("active")
    if not isinstance(active, list):
        raise _Refusal
    values: dict[str, str] = {}
    for item in active:
        if not isinstance(item, dict):
            raise _Refusal
        env = item.get("env")
        kind = item.get("kind")
        digest = item.get("policy_digest")
        policy_revision = item.get("policy_revision")
        secret_version = item.get("secret_version")
        if not isinstance(env, str) or not isinstance(kind, str) or not isinstance(digest, str):
            raise _Refusal
        if kind == "login_bundle":
            username = source["username"]
            password = source["password"]
            if not username or not password:
                raise _Refusal
            inner: dict[str, str | int] = {"version": 1, "username": username, "password": password}
        elif kind == "totp":
            seed = _totp_seed(source["otpauth"])
            inner = {"version": 1, "seed": seed}
        else:
            raise _Refusal
        values[env] = json.dumps(
            {
                "version": 1,
                "policy_digest": digest,
                "policy_revision": policy_revision,
                "secret_version": secret_version,
                "values": inner,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        )
    return bytearray(
        json.dumps(
            {"version": 1, "set": values, "remove": []},
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    )


def _pipe_materialization(
    job: Mapping[str, object],
    *,
    resolve_trusted: Callable[..., Path] = _trusted,
    build_environment: Callable[[], dict[str, str]] = _helper_environment,
    spawn: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    monotonic: Callable[[], float] = time.monotonic,
) -> bool:
    global _ACTIVE_CONSUMER, _ACTIVE_PRODUCER
    source_env = job.get("source_env")
    if not isinstance(source_env, str):
        return False
    producer: subprocess.Popen[bytes] | None = None
    consumer: subprocess.Popen[bytes] | None = None
    deadline = monotonic() + _TIMEOUT_SECONDS
    try:
        mem_secret = resolve_trusted(_MEM_SECRET, executable=True)
        worker = resolve_trusted(Path(__file__), executable=False)
        environment = build_environment()
        encoded = json.dumps(job, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        source_names = [source_env]
        match_username_env = job.get("match_username_env")
        if isinstance(match_username_env, str):
            source_names.append(match_username_env)
        with _defer_termination():
            producer = spawn(
                [
                    str(mem_secret),
                    "run",
                    *source_names,
                    "--",
                    sys.executable,
                    "-I",
                    str(worker),
                    "--materialize",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=environment,
                start_new_session=True,
            )
            _ACTIVE_PRODUCER = producer
        if producer.stdout is None or producer.stdin is None:
            raise _Refusal
        with _defer_termination():
            consumer = spawn(
                [str(mem_secret), "batch"],
                stdin=producer.stdout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=environment,
                start_new_session=True,
            )
            _ACTIVE_CONSUMER = consumer
        producer.stdout.close()
        producer.stdin.write(encoded)
        producer.stdin.close()
        producer.wait(timeout=max(0.0, deadline - monotonic()))
        consumer.wait(timeout=max(0.0, deadline - monotonic()))
    except (OSError, _Refusal, subprocess.TimeoutExpired):
        if consumer is not None:
            _kill(consumer)
        if producer is not None:
            _kill(producer)
        return False
    finally:
        with _defer_termination():
            _ACTIVE_CONSUMER = None
            _ACTIVE_PRODUCER = None
    return producer.returncode == 0 and consumer.returncode == 0

def _bind_job(
    job: Mapping[str, object],
    *,
    probe: Callable[[Mapping[str, object]], bool] = _probe,
    materialize: Callable[[Mapping[str, object]], bool] = _pipe_materialization,
) -> bool:
    checked = _validate_job(job)
    if not probe(checked):
        return False
    return materialize(checked)


def _materialize_main() -> int:
    try:
        if not stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode):
            return 1
        job = _read_job()
        source_env = job.get("source_env")
        if not isinstance(source_env, str):
            return 1
        source = os.environ.pop(source_env, None)
        match_username_env = job.get("match_username_env")
        match_username = (
            os.environ.pop(match_username_env, None)
            if isinstance(match_username_env, str)
            else None
        )
        request = _materialized_request(job, source, match_username)
        try:
            view = memoryview(request)
            while view:
                count = os.write(sys.stdout.fileno(), view)
                if count <= 0:
                    return 1
                view = view[count:]
        finally:
            request[:] = b"\0" * len(request)
    except (_Refusal, OSError):
        return 1
    return 0


def main() -> int:
    signal.signal(signal.SIGTERM, _terminate_worker)
    if sys.argv[1:] == ["--materialize"]:
        return _materialize_main()
    if sys.argv[1:]:
        return 1
    try:
        return 0 if _bind_job(_read_job()) else 1
    except _Refusal:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
