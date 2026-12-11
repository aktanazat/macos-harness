from __future__ import annotations

import os
import plistlib
import sqlite3
import subprocess
import sys
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path

import pytest

import macos_harness.data as data_module
from macos_harness.data import AppData
from macos_harness.errors import ErrorCode, MacOSError


def _files(folder: Path) -> dict[str, int]:
    return {path.name: path.stat().st_size for path in folder.iterdir()}


def test_query_sqlite_refuses_attach_and_leaves_a_pending_log_in_place(tmp_path: Path) -> None:
    store = tmp_path / "app.sqlite"
    writer = (
        "import os, sqlite3, sys\n"
        "w = sqlite3.connect(sys.argv[1])\n"
        "w.execute('pragma journal_mode=wal')\n"
        "w.execute('pragma wal_autocheckpoint=0')\n"
        "w.execute('create table t(x)')\n"
        "w.executemany('insert into t values (?)', [(i,) for i in range(500)])\n"
        "w.commit()\n"
        "os._exit(0)\n"
    )
    subprocess.run([sys.executable, "-c", writer, str(store)], check=True)
    before = _files(tmp_path)

    with pytest.raises(MacOSError, match="not authorized") as refused:
        AppData().query_sqlite(store, f"attach 'file:{store}?mode=rw' as w")
    assert refused.value.code == ErrorCode.BAD_REQUEST

    assert _files(tmp_path) == before
    assert AppData().query_sqlite(store, "select count(*) as n from t") == [{"n": 500}]


def test_query_sqlite_makes_no_files_beside_a_closed_store(tmp_path: Path) -> None:
    store = tmp_path / "app.sqlite"
    with sqlite3.connect(store) as connection:
        connection.execute("pragma journal_mode=wal")
        connection.execute("create table t(x)")
        connection.execute("insert into t values (1)")
    connection.close()

    rows = AppData().query_sqlite(store, "select x from t")

    assert rows == [{"x": 1}]
    assert sorted(_files(tmp_path)) == ["app.sqlite"]


def test_run_shortcut_answers_at_once_while_the_caller_reads_an_open_pipe() -> None:
    reader, writer = os.pipe()
    saved = os.dup(0)
    os.dup2(reader, 0)
    try:
        with pytest.raises(MacOSError) as refused:
            AppData().run_shortcut("macos-harness test 0b6e no such shortcut", timeout=3)
    finally:
        os.dup2(saved, 0)
        for descriptor in (saved, reader, writer):
            os.close(descriptor)

    assert refused.value.code != ErrorCode.TIMEOUT


def test_read_defaults_reads_an_empty_readable_container_domain_as_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    domain = "org.macos-harness.test.empty"
    preferences = tmp_path / "Library/Containers" / domain / "Data/Library/Preferences"
    preferences.mkdir(parents=True)
    (preferences / f"{domain}.plist").write_bytes(plistlib.dumps({}))
    monkeypatch.setenv("HOME", str(tmp_path))

    assert AppData().read_defaults(domain, "RichText") is None


def _outlasting(stdout: bytes):
    """`subprocess.run` for a command that runs past any timeout given it."""

    def run(command, **options):
        if options.get("timeout") is not None:
            raise subprocess.TimeoutExpired(command, options["timeout"])
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr=b"")

    return run


def test_run_shortcut_runs_until_the_shortcut_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shortcut was stopped at 60 s unless the caller passed a longer
    timeout."""
    monkeypatch.setattr(data_module.subprocess, "run", _outlasting(b"done"))

    ran = AppData().run_shortcut("Export Everything")

    assert (ran["exit_status"], ran["stdout"]) == (0, "done")


def test_shortcuts_lists_however_long_the_listing_takes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Listing shortcuts was stopped at 30 s."""
    monkeypatch.setattr(data_module.subprocess, "run", _outlasting(b"Export Everything (ABC-123)\n"))

    assert AppData().shortcuts() == [{"name": "Export Everything", "id": "ABC-123"}]


def test_read_defaults_reads_however_long_defaults_takes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reading a preference domain was stopped at 30 s."""
    monkeypatch.setattr(data_module.subprocess, "run", _outlasting(plistlib.dumps({"RichText": 1})))

    assert AppData().read_defaults("com.apple.TextEdit", "RichText") == 1


class _Spotlight:
    """`NSMetadataQuery` over ``count`` indexed files, done gathering at
    once."""

    count = 0

    @classmethod
    def alloc(cls) -> _Spotlight:
        return cls()

    def init(self) -> _Spotlight:
        return self

    def setPredicate_(self, predicate: object) -> None:
        pass

    def setSearchScopes_(self, scopes: object) -> None:
        pass

    def startQuery(self) -> bool:
        return True

    def isGathering(self) -> bool:
        return False

    def stopQuery(self) -> None:
        pass

    def resultCount(self) -> int:
        return self.count

    def resultAtIndex_(self, index: int) -> _Indexed:
        return _Indexed(f"/Users/demo/report-{index}.pdf")


class _Indexed:
    def __init__(self, path: str) -> None:
        self.path = path

    def valueForAttribute_(self, name: str) -> str:
        return self.path


def test_find_files_returns_every_match_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Spotlight results stopped at 1,000 paths unless the caller asked
    for more."""
    monkeypatch.setattr(data_module, "NSMetadataQuery", type("_Many", (_Spotlight,), {"count": 1_500}))

    found = AppData().find_files(name="report")

    assert (len(found["paths"]), found["total"]) == (1_500, 1_500)


def test_find_files_waits_for_spotlight_however_long_it_takes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A query was given up after 10 s unless the caller passed a longer
    timeout. Here Spotlight answers only once any finite wait has ended."""

    class _Late(Future):
        def result(self, timeout: float | None = None):
            if timeout is not None:
                raise FutureTimeout
            return super().result()

    monkeypatch.setattr(data_module, "NSMetadataQuery", type("_Few", (_Spotlight,), {"count": 3}))
    monkeypatch.setattr(data_module, "Future", _Late)

    assert AppData().find_files(name="report")["total"] == 3
