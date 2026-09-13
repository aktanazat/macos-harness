"""Private Apple Passwords import and browser-binding workflow.

The catalog is deliberately nonsecret. The CSV values become versioned source
records in ``mem-secret`` and are only materialized into disposable active
credential bundles by the isolated worker after its browser proof succeeds.
"""

from __future__ import annotations

import base64
import csv
import fcntl
import hashlib
import io
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import urlsplit

from . import credentials

_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
DEFAULT_APPLE_CATALOG = _HOME / ".config" / "macos-harness" / "apple-passwords-catalog.json"
_APPLE_WORKER = (
    sys.executable,
    "-I",
    str(Path(__file__).with_name("_apple_passwords_worker.py")),
)
_APPLE_SOURCE_PREFIX = "MACOS_HARNESS_APPLE_SOURCE_V2_"
_APPLE_SOURCE_VALUE_PREFIX = "apple-passwords-source-v2:"
_HEADER = ("Title", "URL", "Username", "Password", "Notes", "OTPAuth")
_CATALOG_VERSION = 2
_SOURCE_VERSION = 2
_MAX_SHARD_ROWS = 32
_PRIVATE_FILE_MODE = 0o600
_FOREIGN_PERMISSIONS = stat.S_IRWXG | stat.S_IRWXO
_FOREIGN_WRITE = stat.S_IWGRP | stat.S_IWOTH
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NOTES_CONTROL = re.compile(r"[\x00-\x09\x0b-\x0c\x0e-\x1f\x7f]")
_CATALOG_ORIGIN = re.compile(
    r"(?P<scheme>https?)://"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
    r"(?::(?P<port>[0-9]{1,5}))?"
)
_REF = re.compile(r"apple-[0-9a-f]{40}")
_SOURCE_ENV = re.compile(r"MACOS_HARNESS_APPLE_SOURCE_V2_[0-9]{8}")
_MATCH_USERNAME_ENV = re.compile(r"MACOS_HARNESS_APPLE_MATCH_[0-9A-F]{32}")
_MAX_CATALOG_BYTES = 4 * 1024 * 1024
_VAULT_TIMEOUT_SECONDS = 45.0
_IMPORT_BATCH_TIMEOUT_SECONDS = 300.0
_LOCK_TIMEOUT_SECONDS = 30.0
_APPLE_LOCK = threading.Lock()

_State = Literal["imported", "bound"]


class _BatchRunner(Protocol):
    def __call__(
        self,
        command: list[str],
        *,
        job: bytearray,
        timeout: float,
        environment: Mapping[str, str],
    ) -> int: ...

@dataclass(frozen=True, slots=True)
class ImportedCredential:
    """One catalog row that is safe to list back to the caller."""

    ref: str
    title: str
    origins: tuple[str, ...]
    source_row: int
    source_shard: int
    has_totp: bool
    has_notes: bool
    state: _State

    def to_json(self) -> dict[str, object]:
        return {
            "ref": self.ref,
            "title": self.title,
            "origins": list(self.origins),
            "source_row": self.source_row,
            "source_shard": self.source_shard,
            "has_totp": self.has_totp,
            "has_notes": self.has_notes,
            "state": self.state,
        }

    def without_state(self) -> tuple[object, ...]:
        return (
            self.ref,
            self.title,
            self.origins,
            self.source_row,
            self.source_shard,
            self.has_totp,
            self.has_notes,
        )


@dataclass(frozen=True, slots=True)
class _AppleRow:
    """One parsed CSV row; sensitive members never appear in its repr."""

    ref: str
    title: str
    origin: str | None
    source_row: int
    source_shard: int
    username: str = field(repr=False)
    password: str = field(repr=False)
    url: str = field(repr=False)
    notes: str = field(repr=False)
    otpauth: str = field(repr=False)

    def source_entry(self) -> dict[str, str]:
        return {
            "ref": self.ref,
            "title": self.title,
            "url": self.url,
            "username": self.username,
            "password": self.password,
            "notes": self.notes,
            "otpauth": self.otpauth,
        }

    def catalog_entry(self, *, state: _State = "imported") -> ImportedCredential:
        return ImportedCredential(
            ref=self.ref,
            title=self.title,
            origins=() if self.origin is None else (self.origin,),
            source_row=self.source_row,
            source_shard=self.source_shard,
            has_totp=bool(self.otpauth),
            has_notes=bool(self.notes),
            state=state,
        )


def _error(code: credentials._Code) -> credentials.CredentialError:
    return credentials.CredentialError(code)


def _source_env(source_shard: int) -> str:
    if source_shard < 0:
        raise _error(credentials._Code.APPLE_IMPORT_INVALID)
    return _APPLE_SOURCE_PREFIX + f"{source_shard:08d}"
def _shard_value(rows: tuple[_AppleRow, ...], source_shard: int) -> str:
    entries = [row.source_entry() for row in rows if row.source_shard == source_shard]
    if not 1 <= len(entries) <= _MAX_SHARD_ROWS:
        raise _error(credentials._Code.APPLE_IMPORT_INVALID)
    encoded = json.dumps(
        {"version": _SOURCE_VERSION, "source_shard": source_shard, "entries": entries},
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return _APPLE_SOURCE_VALUE_PREFIX + base64.urlsafe_b64encode(encoded).decode("ascii").rstrip("=")


def _reference(title: str, origin: str | None, source_row: int) -> str:
    material = json.dumps(
        {
            "version": _SOURCE_VERSION,
            "title": title,
            "origin": origin,
            "source_row": source_row,
        },
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return "apple-" + hashlib.sha256(material).hexdigest()[:40]

def _require_catalog_origin(value: object) -> str:
    if not isinstance(value, str) or not value or value.strip() != value or _CONTROL.search(value):
        raise ValueError
    matched = _CATALOG_ORIGIN.fullmatch(value)
    if matched is None:
        raise ValueError
    port = matched.group("port")
    if port is not None:
        number = int(port)
        default_port = 443 if matched.group("scheme") == "https" else 80
        if not 0 < number <= 65535 or number == default_port:
            raise ValueError
    return value


def _normalize_origin(value: str) -> str | None:
    if value == "":
        return None
    if value.strip() != value:
        raise ValueError
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError
        if parsed.username is not None or parsed.password is not None:
            raise ValueError
        host = parsed.hostname
        port = parsed.port
        if host is None:
            raise ValueError
        ascii_host = host.encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError):
        raise ValueError from None
    default_port = 443 if scheme == "https" else 80
    suffix = "" if port is None or port == default_port else f":{port}"
    return _require_catalog_origin(f"{scheme}://{ascii_host}{suffix}")

def _read_csv(location: str | Path) -> tuple[_AppleRow, ...]:
    if not isinstance(location, (str, Path)) or _CONTROL.search(os.fspath(location)) is not None:
        raise _error(credentials._Code.APPLE_IMPORT_INVALID)
    try:
        handle = os.open(
            location,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
        )
    except OSError:
        raise _error(credentials._Code.APPLE_IMPORT_INVALID) from None
    try:
        info = os.fstat(handle)
        mode = stat.S_IMODE(info.st_mode)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or not mode & stat.S_IRUSR
            or mode & _FOREIGN_PERMISSIONS
        ):
            raise _error(credentials._Code.APPLE_IMPORT_INVALID)
        rows: list[_AppleRow] = []
        refs: set[str] = set()
        with os.fdopen(handle, "rb", closefd=True) as binary:
            handle = -1
            with io.TextIOWrapper(binary, encoding="utf-8-sig", newline="") as text:
                reader = csv.reader(text, strict=True)
                try:
                    header = tuple(next(reader))
                except StopIteration:
                    raise _error(credentials._Code.APPLE_IMPORT_INVALID) from None
                if header != _HEADER:
                    raise _error(credentials._Code.APPLE_IMPORT_INVALID)
                for ordinal, values in enumerate(reader):
                    if len(values) != len(_HEADER):
                        raise _error(credentials._Code.APPLE_IMPORT_INVALID)
                    title, url, username, password, notes, otpauth = values
                    if any(_CONTROL.search(value) for value in (title, url, username, password, otpauth)) or _NOTES_CONTROL.search(notes):
                        raise _error(credentials._Code.APPLE_IMPORT_INVALID)
                    if not password:
                        raise _error(credentials._Code.APPLE_IMPORT_INVALID)
                    try:
                        origin = _normalize_origin(url)
                    except ValueError:
                        raise _error(credentials._Code.APPLE_IMPORT_INVALID) from None
                    ref = _reference(title, origin, reader.line_num)
                    if ref in refs:
                        raise _error(credentials._Code.APPLE_IMPORT_INVALID)
                    refs.add(ref)
                    rows.append(
                        _AppleRow(
                            ref=ref,
                            title=title,
                            origin=origin,
                            source_row=reader.line_num,
                            source_shard=ordinal // _MAX_SHARD_ROWS,
                            username=username,
                            password=password,
                            url=url,
                            notes=notes,
                            otpauth=otpauth,
                        )
                    )
        return tuple(rows)
    except (OSError, UnicodeError, csv.Error, ValueError):
        raise _error(credentials._Code.APPLE_IMPORT_INVALID) from None
    finally:
        if handle >= 0:
            try:
                os.close(handle)
            except OSError:
                pass


def _require_catalog_file(location: Path, info: os.stat_result) -> None:
    try:
        parent = os.stat(location.parent)
    except OSError:
        raise _error(credentials._Code.APPLE_CATALOG_UNTRUSTED) from None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != _PRIVATE_FILE_MODE
        or not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != os.getuid()
        or stat.S_IMODE(parent.st_mode) & _FOREIGN_WRITE
    ):
        raise _error(credentials._Code.APPLE_CATALOG_UNTRUSTED)


def _catalog_entry(raw: object) -> ImportedCredential:
    if not isinstance(raw, dict) or set(raw) != {
        "ref",
        "title",
        "origins",
        "source_row",
        "source_shard",
        "has_totp",
        "has_notes",
        "state",
    }:
        raise _error(credentials._Code.APPLE_CATALOG_INVALID)
    ref = raw.get("ref")
    title = raw.get("title")
    origins = raw.get("origins")
    source_row = raw.get("source_row")
    source_shard = raw.get("source_shard")
    has_totp = raw.get("has_totp")
    has_notes = raw.get("has_notes")
    state = raw.get("state")
    if (
        not isinstance(ref, str)
        or _REF.fullmatch(ref) is None
        or not isinstance(title, str)
        or _CONTROL.search(title) is not None
        or isinstance(source_row, bool)
        or not isinstance(source_row, int)
        or source_row < 2
        or isinstance(source_shard, bool)
        or not isinstance(source_shard, int)
        or source_shard < 0
        or not isinstance(has_totp, bool)
        or not isinstance(has_notes, bool)
        or not isinstance(origins, list)
        or len(origins) > 1
    ):
        raise _error(credentials._Code.APPLE_CATALOG_INVALID)
    try:
        checked_origins = tuple(_require_catalog_origin(origin) for origin in origins)
    except ValueError:
        raise _error(credentials._Code.APPLE_CATALOG_INVALID) from None
    if state == "imported":
        checked_state: _State = "imported"
    elif state == "bound":
        checked_state = "bound"
    else:
        raise _error(credentials._Code.APPLE_CATALOG_INVALID)
    return ImportedCredential(
        ref=ref,
        title=title,
        origins=checked_origins,
        source_row=source_row,
        source_shard=source_shard,
        has_totp=has_totp,
        has_notes=has_notes,
        state=checked_state,
    )


def _load_catalog(location: Path) -> tuple[ImportedCredential, ...] | None:
    try:
        handle = os.open(
            location,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
        )
    except FileNotFoundError:
        return None
    except OSError:
        raise _error(credentials._Code.APPLE_CATALOG_UNTRUSTED) from None
    try:
        _require_catalog_file(location, os.fstat(handle))
        with os.fdopen(handle, "rb", closefd=True) as stream:
            handle = -1
            raw = stream.read(_MAX_CATALOG_BYTES + 1)
        if len(raw) > _MAX_CATALOG_BYTES:
            raise _error(credentials._Code.APPLE_CATALOG_INVALID)
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _error(credentials._Code.APPLE_CATALOG_INVALID) from None
        if (
            not isinstance(document, dict)
            or set(document) != {"version", "entries"}
            or document.get("version") != _CATALOG_VERSION
            or not isinstance(document.get("entries"), list)
        ):
            raise _error(credentials._Code.APPLE_CATALOG_INVALID)
        entries = tuple(_catalog_entry(value) for value in document["entries"])
        if len({entry.ref for entry in entries}) != len(entries):
            raise _error(credentials._Code.APPLE_CATALOG_INVALID)
        if len({entry.source_row for entry in entries}) != len(entries):
            raise _error(credentials._Code.APPLE_CATALOG_INVALID)
        return entries
    except OSError:
        raise _error(credentials._Code.APPLE_CATALOG_INVALID) from None
    finally:
        if handle >= 0:
            try:
                os.close(handle)
            except OSError:
                pass


def _catalog_document(entries: tuple[ImportedCredential, ...]) -> bytes:
    return json.dumps(
        {
            "version": _CATALOG_VERSION,
            "entries": [entry.to_json() for entry in entries],
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _private_parent(location: Path) -> None:
    try:
        location.mkdir(parents=True, mode=0o700, exist_ok=True)
        info = location.stat()
    except OSError:
        raise _error(credentials._Code.APPLE_CATALOG_UNTRUSTED) from None
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & _FOREIGN_WRITE
    ):
        raise _error(credentials._Code.APPLE_CATALOG_UNTRUSTED)


def _write_all(handle: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(handle, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _stage_document(location: Path, data: bytes) -> Path:
    _private_parent(location.parent)
    handle = -1
    staged = ""
    try:
        handle, staged = tempfile.mkstemp(prefix=f".{location.name}.", dir=location.parent)
        os.fchmod(handle, _PRIVATE_FILE_MODE)
        _write_all(handle, data)
        os.fsync(handle)
        os.close(handle)
        handle = -1
        return Path(staged)
    except OSError:
        raise _error(credentials._Code.APPLE_CATALOG_UNTRUSTED) from None
    finally:
        if handle >= 0:
            try:
                os.close(handle)
            except OSError:
                pass
        if staged and handle >= 0:
            try:
                os.unlink(staged)
            except OSError:
                pass


def _publish_staged(location: Path, staged: Path) -> bool:
    try:
        os.replace(staged, location)
    except OSError:
        raise _error(credentials._Code.APPLE_CATALOG_UNTRUSTED) from None
    try:
        directory = os.open(location.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        os.fsync(directory)
    except OSError:
        return False
    finally:
        try:
            os.close(directory)
        except OSError:
            pass
    return True

def _atomic_write(location: Path, data: bytes) -> None:
    staged = _stage_document(location, data)
    try:
        _publish_staged(location, staged)
    finally:
        try:
            staged.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


@contextmanager
def _locked(location: Path, *, failure_code: credentials._Code) -> Iterator[None]:
    _private_parent(location.parent)
    lock_path = location.with_name("apple-passwords.lock")
    with _APPLE_LOCK:
        handle = -1
        try:
            handle = os.open(
                lock_path,
                os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW,
                _PRIVATE_FILE_MODE,
            )
            info = os.fstat(handle)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != _PRIVATE_FILE_MODE
            ):
                raise _error(failure_code)
            deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise _error(failure_code)
                    time.sleep(0.01)
                except OSError:
                    raise _error(failure_code) from None
                else:
                    break
            yield
        except OSError:
            raise _error(failure_code) from None
        finally:
            if handle >= 0:
                try:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(handle)
                except OSError:
                    pass

def _clear(value: bytearray) -> None:
    value[:] = b"\0" * len(value)


def _batch_payload(
    set_values: dict[str, str],
    remove: tuple[str, ...],
) -> bytearray:
    return bytearray(
        json.dumps(
            {
                "version": 1,
                "set": set_values,
                "remove": list(remove),
            },
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    )


def _run_batch(
    payload: bytearray,
    *,
    _environment: Mapping[str, str] | None = None,
    _run: _BatchRunner = credentials._run_process,
) -> bool:
    try:
        if _environment is not None:
            return _run(
                [credentials._MEM_SECRET, "batch"],
                job=payload,
                timeout=_IMPORT_BATCH_TIMEOUT_SECONDS,
                environment=_environment,
            ) == 0
        with credentials._vault_helper_environment(
            required_programs=((Path(credentials._MEM_SECRET), True),),
        ) as environment:
            return _run(
                [credentials._MEM_SECRET, "batch"],
                job=payload,
                timeout=_IMPORT_BATCH_TIMEOUT_SECONDS,
                environment=environment,
            ) == 0
    except (credentials.CredentialError, OSError, subprocess.TimeoutExpired):
        return False


def _load_manifest_entries(location: Path) -> dict[str, credentials._Entry]:
    try:
        raw = credentials._read_trusted(location)
    except credentials.CredentialError as exc:
        if exc.code == credentials._Code.MANIFEST_MISSING:
            return {}
        raise
    return dict(credentials.CredentialManifest._parse(raw)._entries)


def _render_manifest(entries: dict[str, credentials._Entry]) -> bytes:
    lines = ["version = 2"]
    for ref in sorted(entries):
        lines.append("")
        lines.extend(credentials._render_v2_entry(ref, entries[ref]))
    rendered = ("\n".join(lines) + "\n").encode("utf-8")
    credentials.CredentialManifest._parse(rendered)
    return rendered


def _selector(value: str) -> str:
    try:
        return credentials._require_selector(value)
    except credentials.CredentialError:
        raise _error(credentials._Code.APPLE_BIND_FAILED) from None


def _binding_origins(
    item: ImportedCredential,
    *,
    canonical_www: bool,
) -> tuple[str, ...]:
    if not item.origins or any(not origin.startswith("https://") for origin in item.origins):
        raise _error(credentials._Code.APPLE_UNBINDABLE)
    if not canonical_www:
        return item.origins
    if len(item.origins) != 1:
        raise _error(credentials._Code.APPLE_UNBINDABLE)
    imported = item.origins[0]
    try:
        parsed = urlsplit(imported)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise _error(credentials._Code.APPLE_UNBINDABLE) from None
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or host is None
        or host.startswith("www.")
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise _error(credentials._Code.APPLE_UNBINDABLE)
    candidate = f"https://www.{host}" + ("" if port is None else f":{port}")
    try:
        return (credentials._require_origin(candidate),)
    except credentials.CredentialError:
        raise _error(credentials._Code.APPLE_UNBINDABLE) from None


def _login_entry(
    item: ImportedCredential,
    *,
    username_selector: str,
    password_selector: str,
    origins: tuple[str, ...],
    staged: bool,
) -> credentials._Entry:
    username = credentials._Assignment(role="username", selector=username_selector)
    password = credentials._Assignment(role="current_password", selector=password_selector)
    steps = (
        (credentials._Step((username,)), credentials._Step((password,)))
        if staged
        else (credentials._Step((username, password)),)
    )
    digest = credentials._policy_digest(
        ref=item.ref,
        kind="login_bundle",
        policy_revision=1,
        secret_version=1,
        origins=origins,
        steps=steps,
        source={},
    )
    return credentials._Entry(
        ref=item.ref,
        kind="login_bundle",
        policy_revision=1,
        secret_version=1,
        origins=origins,
        steps=steps,
        source=credentials._VAULT_SOURCE,
        policy_digest=digest,
    )


def _totp_ref(ref: str) -> str:
    return f"{ref}.totp"


def _totp_entry(
    item: ImportedCredential,
    *,
    selector: str,
    origins: tuple[str, ...],
) -> credentials._Entry:
    ref = _totp_ref(item.ref)
    steps = (credentials._Step((credentials._Assignment(role="totp", selector=selector),)),)
    digest = credentials._policy_digest(
        ref=ref,
        kind="totp",
        policy_revision=1,
        secret_version=1,
        origins=origins,
        steps=steps,
        source={},
    )
    return credentials._Entry(
        ref=ref,
        kind="totp",
        policy_revision=1,
        secret_version=1,
        origins=origins,
        steps=steps,
        source=credentials._VAULT_SOURCE,
        policy_digest=digest,
    )


def _active_spec(entry: credentials._Entry) -> dict[str, object]:
    return {
        "env": entry.env,
        "kind": entry.kind,
        "policy_digest": entry.policy_digest,
        "policy_revision": entry.policy_revision,
        "secret_version": entry.secret_version,
    }


def _is_source_owned_active_entry(
    item: ImportedCredential,
    entry: credentials._Entry | None,
    *,
    kind: Literal["login_bundle", "totp"],
) -> bool:
    if entry is None:
        return False
    expected_ref = item.ref if kind == "login_bundle" else _totp_ref(item.ref)
    if (
        entry.ref != expected_ref
        or entry.kind != kind
        or entry.policy_revision != 1
        or entry.secret_version != 1
        or entry.source != credentials._VAULT_SOURCE
    ):
        return False
    if entry.origins == item.origins:
        return True
    try:
        return entry.origins == _binding_origins(item, canonical_www=True)
    except credentials.CredentialError:
        return False


def _run_bind_job(job: dict[str, object]) -> bool:
    try:
        encoded = json.dumps(job, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        with credentials._vault_helper_environment(
            required_programs=(
                (Path(credentials._MEM_SECRET), True),
                (Path(_APPLE_WORKER[-1]), False),
            ),
        ) as environment:
            return (
                credentials._run_process(
                    list(_APPLE_WORKER),
                    job=encoded,
                    timeout=_VAULT_TIMEOUT_SECONDS,
                    environment=environment,
                )
                == 0
            )
    except (credentials.CredentialError, OSError, subprocess.TimeoutExpired):
        return False


class _ApplePasswords:
    """CLI-only owner of imported Apple Passwords source records."""

    __slots__ = ("_batch", "_bind_job", "_publish", "_write", "catalog_path", "manifest_path")

    def __init__(
        self,
        *,
        catalog_path: Path = DEFAULT_APPLE_CATALOG,
        manifest_path: Path = credentials.DEFAULT_CREDENTIAL_MANIFEST,
        _batch: Callable[[bytearray], bool] = _run_batch,
        _bind_job: Callable[[dict[str, object]], bool] = _run_bind_job,
        _write: Callable[[Path, bytes], None] = _atomic_write,
        _publish: Callable[[Path, Path], bool] = _publish_staged,
    ) -> None:
        self.catalog_path = catalog_path
        self.manifest_path = manifest_path
        self._batch = _batch
        self._bind_job = _bind_job
        self._write = _write
        self._publish = _publish

    def import_csv(self, location: str | Path) -> dict[str, object]:
        with _locked(
            self.catalog_path,
            failure_code=credentials._Code.APPLE_IMPORT_FAILED,
        ):
            return self._import_csv(location)

    def _import_csv(self, location: str | Path) -> dict[str, object]:
        rows = _read_csv(location)
        staged_entries = tuple(row.catalog_entry() for row in rows)
        existing = _load_catalog(self.catalog_path)
        if existing is not None:
            if tuple(entry.without_state() for entry in existing) == tuple(
                entry.without_state() for entry in staged_entries
            ):
                return self._import_status(existing, "already_imported")
            raise _error(credentials._Code.APPLE_IMPORT_EXISTS)

        source_values = {
            _source_env(source_shard): _shard_value(rows, source_shard)
            for source_shard in sorted({row.source_shard for row in rows})
        }
        if len(source_values) != len({row.source_shard for row in rows}):
            raise _error(credentials._Code.APPLE_IMPORT_INVALID)
        staged = _stage_document(self.catalog_path, _catalog_document(staged_entries))
        request = _batch_payload(source_values, ())
        published = False
        durable = False
        try:
            if not self._batch(request):
                raise _error(credentials._Code.APPLE_IMPORT_FAILED)
            try:
                durable = self._publish(self.catalog_path, staged)
                published = True
            except credentials.CredentialError:
                rollback = _batch_payload({}, tuple(source_values))
                try:
                    self._batch(rollback)
                finally:
                    _clear(rollback)
                raise _error(credentials._Code.APPLE_IMPORT_FAILED) from None
        finally:
            _clear(request)
            source_values.clear()
            if not published:
                try:
                    staged.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
        return self._import_status(
            staged_entries,
            "imported" if durable else "imported_unconfirmed",
        )

    def imported(self) -> dict[str, object]:
        entries = _load_catalog(self.catalog_path)
        if entries is None:
            return {"state": "imported", "entries": []}
        return {"state": "imported", "entries": [entry.to_json() for entry in entries]}

    def bind_browser(
        self,
        ref: str,
        *,
        space_id: int,
        space_name: str,
        tab_id: str,
        username_selector: str,
        password_selector: str,
        totp_selector: str | None,
        staged: bool = False,
        canonical_www: bool = False,
        rebind: bool = False,
        match_username_env: str | None = None,
    ) -> dict[str, object]:
        with _locked(
            self.catalog_path,
            failure_code=credentials._Code.APPLE_BIND_FAILED,
        ):
            return self._bind_browser(
                ref,
                space_id=space_id,
                space_name=space_name,
                tab_id=tab_id,
                username_selector=username_selector,
                password_selector=password_selector,
                totp_selector=totp_selector,
                staged=staged,
                canonical_www=canonical_www,
                rebind=rebind,
                match_username_env=match_username_env,
            )

    def _bind_browser(
        self,
        ref: str,
        *,
        space_id: int,
        space_name: str,
        tab_id: str,
        username_selector: str,
        password_selector: str,
        totp_selector: str | None,
        staged: bool,
        canonical_www: bool,
        rebind: bool,
        match_username_env: str | None,
    ) -> dict[str, object]:
        if not isinstance(ref, str) or _REF.fullmatch(ref) is None:
            raise _error(credentials._Code.REF_INVALID)
        if (
            not isinstance(staged, bool)
            or not isinstance(canonical_www, bool)
            or not isinstance(rebind, bool)
            or (
                match_username_env is not None
                and (
                    not isinstance(match_username_env, str)
                    or _MATCH_USERNAME_ENV.fullmatch(match_username_env) is None
                )
            )
        ):
            raise _error(credentials._Code.APPLE_BIND_FAILED)
        catalog = _load_catalog(self.catalog_path)
        if catalog is None:
            raise _error(credentials._Code.REF_UNKNOWN)
        item = next((entry for entry in catalog if entry.ref == ref), None)
        if item is None:
            raise _error(credentials._Code.REF_UNKNOWN)
        if rebind and item.state != "bound":
            raise _error(credentials._Code.APPLE_BIND_FAILED)
        if item.state == "bound" and not rebind:
            raise _error(credentials._Code.APPLE_BIND_FAILED)
        active_origins = _binding_origins(item, canonical_www=canonical_www)
        target = credentials.CredentialTarget(
            space_id=space_id,
            space_name=space_name,
            tab_id=tab_id,
        )
        checked_username = _selector(username_selector)
        checked_password = _selector(password_selector)
        if staged and totp_selector is not None:
            raise _error(credentials._Code.APPLE_UNBINDABLE)
        if totp_selector is None:
            checked_totp = None
        elif not item.has_totp:
            raise _error(credentials._Code.APPLE_UNBINDABLE)
        else:
            checked_totp = _selector(totp_selector)

        entries = _load_manifest_entries(self.manifest_path)
        login = _login_entry(
            item,
            username_selector=checked_username,
            password_selector=checked_password,
            origins=active_origins,
            staged=staged,
        )
        desired = [login]
        if checked_totp is not None:
            desired.append(_totp_entry(item, selector=checked_totp, origins=active_origins))

        changed = False
        active: list[credentials._Entry] = []
        if rebind:
            for entry in desired:
                kind: Literal["login_bundle", "totp"] = (
                    "login_bundle" if entry.ref == item.ref else "totp"
                )
                existing = entries.get(entry.ref)
                if not _is_source_owned_active_entry(item, existing, kind=kind):
                    raise _error(credentials._Code.APPLE_BIND_FAILED)
                if existing != entry:
                    entries[entry.ref] = entry
                    changed = True
                active.append(entry)
        else:
            for entry in desired:
                existing = entries.get(entry.ref)
                if existing is None:
                    entries[entry.ref] = entry
                    changed = True
                    active.append(entry)
                elif existing != entry:
                    raise _error(credentials._Code.APPLE_BIND_FAILED)
                elif item.state == "imported":
                    active.append(entry)

            if not active and not changed:
                active.append(login)

        manifest = _render_manifest(entries) if changed else None
        assignments = [{"role": "username", "selector": checked_username}]
        if not staged:
            assignments.append({"role": "current_password", "selector": checked_password})
        if checked_totp is not None:
            assignments.append({"role": "totp", "selector": checked_totp})
        job = {
            "version": 1,
            "ref": item.ref,
            "target": target.to_json(),
            "origins": list(active_origins),
            "assignments": assignments,
            "staged": staged,
            "source_env": _source_env(item.source_shard),
            "source_shard": item.source_shard,
            "match_username_env": match_username_env,
            "active": [_active_spec(entry) for entry in active],
        }
        if not self._bind_job(job):
            raise _error(credentials._Code.APPLE_BIND_FAILED)
        if manifest is not None:
            self._write(self.manifest_path, manifest)
        if item.state != "bound":
            updated = tuple(
                replace(entry, state="bound") if entry.ref == item.ref else entry
                for entry in catalog
            )
            self._write(self.catalog_path, _catalog_document(updated))
        return {"state": "bound", "totp_bound": checked_totp is not None}

    @staticmethod
    def _import_status(entries: tuple[ImportedCredential, ...], state: str) -> dict[str, object]:
        return {
            "state": state,
            "count": len(entries),
            "with_origin": sum(bool(entry.origins) for entry in entries),
            "without_origin": sum(not entry.origins for entry in entries),
            "with_totp": sum(entry.has_totp for entry in entries),
        }
